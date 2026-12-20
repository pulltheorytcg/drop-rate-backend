"""Reconcile SQL coverage with published metadata without fetching R2 objects.

Publication counts are stored source printing references, including future
releases. They are not distinct card names, inventory, or measured valuations.
Only public aggregate fields leave this module; private manifest keys do not.
"""
import asyncio
import logging
import os
from datetime import datetime, timezone

from .database_capacity import check_database_capacity
from . import r2_first_cardmarket, r2_first_service

log = logging.getLogger(__name__)

# Fresh guides per storage-file catalogue generation: the freshness rule of
# r2_first_cardmarket.READ_SQL; the manifest is matched to the publication in
# Python. One sequential pass over the guide table (about 3 s cold on the live
# database, 1 Dec 2026), inside the caller's 45-second statement budget.
GUIDE_COUNTS_SQL = """select system_code,source_manifest_sha256,count(*)::int as guides,
 count(*) filter(where market_value_minor>=100)::int as at_100
 from tcg.r2_first_cardmarket_guides
 where expires_at>now() and observed_at>now()-interval '7 days'
 group by system_code,source_manifest_sha256"""


PICTURES_FLAG = "TCG_CATALOGUE_PICTURE_COVERAGE_ENABLED"
# Link-built picture counts never change for one catalogue file: counted once per file.
_link_counts: dict[str, int] = {}
MAX_LINK_COUNTS = 16


def pictures_enabled() -> bool:
    return os.getenv(PICTURES_FLAG, "false").strip().lower() in {"1", "true", "yes"}


def picture_coverage(publications, counts):
    """Released printings the catalogue view shows a picture for, per storage-file source.

    ``counts`` maps a manifest to the measured count; a missing or None entry is
    "not measured", never zero. An additive block: no earlier block changes.
    """
    lines = []
    for publication in publications:
        if not publication.get('active', False):
            continue
        system, provider = publication['system_code'], publication['provider']
        released = publication.get('released_record_count', publication['record_count'])
        rule = r2_first_service.picture_rule(system, provider)
        feed, basis = ((rule[0], 'LINK_BUILT_FROM_STORED_ID') if rule else
                       ('YGOPRODECK_COPY', 'COPY_HELD_IN_OUR_STORAGE')
                       if (system, provider) == ('YUGIOH', 'ygoprodeck') else
                       ('ON_DEMAND_COPY', 'ONE_CARD_COPIED_WHEN_OPENED')
                       if provider == 'sportscardchecklist' else ('NONE', None))
        line = {'provider': provider, 'system_code': system, 'language': publication['language'],
                'picture_feed': feed, 'basis': basis, 'released': released,
                'with_picture': None, 'without_picture': None, 'status': 'NOT_MEASURED', 'reason': None}
        found = (counts or {}).get(publication.get('manifest_sha256'))
        if feed == 'NONE':
            line.update(with_picture=0, without_picture=released, status='NO_PICTURE_SOURCE')
        elif feed == 'ON_DEMAND_COPY':
            line['reason'] = 'ON_DEMAND_COPIES_NOT_COUNTED'
        elif isinstance(found, str):
            line['reason'] = found
        elif found is None:
            line['reason'] = 'CATALOGUE_FILE_NOT_IN_MEMORY'
        else:
            if type(found) is not int or found < 0:
                raise ValueError('Invalid picture count')
            # A card released after the publication was counted never exceeds the released total.
            found = min(found, released)
            line.update(with_picture=found, without_picture=released - found, status='MEASURED')
        lines.append(line)
    return sorted(lines, key=lambda row: (row['system_code'], row['provider'], row['language']))


async def _picture_counts(publications):
    """{manifest: count, or a reason it could not be counted}.

    Read only from a catalogue file already in memory; never loads one. A
    failure on one source leaves that source unmeasured and the others intact.
    """
    counts = {}
    for publication in publications:
        digest = publication.get('manifest_sha256')
        system, provider = publication['system_code'], publication['provider']
        rule = r2_first_service.picture_rule(system, provider)
        copied = (system, provider) == ('YUGIOH', 'ygoprodeck')
        snapshot = r2_first_service._cache.get(digest)
        if not (rule or copied) or snapshot is None:
            continue
        try:
            if rule and digest in _link_counts:
                counts[digest] = _link_counts[digest]
                continue
            if copied:
                from .yugioh_pictures import pictured_printings
                held = await pictured_printings()
                if held is None:
                    counts[digest] = 'COPY_RECORD_UNAVAILABLE'
                    continue
                path, accept = '$.provider_id', held.__contains__
            else:
                _, path, accept = rule
            # Leased so a catalogue reload cannot close it during the count.
            with r2_first_service._borrow([snapshot]):
                counts[digest] = await asyncio.to_thread(snapshot.count_released, path, accept)
            if rule:
                while len(_link_counts) >= MAX_LINK_COUNTS:
                    _link_counts.pop(next(iter(_link_counts)))
                _link_counts[digest] = counts[digest]
        except Exception as exc:  # the picture count is optional; the receipt is not
            log.warning('CATALOGUE_COVERAGE_PICTURE_COUNT_UNAVAILABLE system=%s type=%s',
                        system, type(exc).__name__)
            counts[digest] = 'COUNT_FAILED'
    return counts


# Football checklist rows with a current figure for their own printing (football_prices.py, 20 Dec
# 2026): one indexed count; counted only while TCG_FOOTBALL_PRICES_ENABLED or ..._DISPLAY_ENABLED is on.
FOOTBALL_COUNT_SQL = """select count(*)::int as priced, count(*) filter(where price_gbp_minor>=100)::int as at_100
 from tcg.football_listing_prices where parallel_key='' and grade_key='RAW'
 and expires_at>now() and seller_count>=3"""
FOOTBALL_FEED = 'FOOTBALL_UK_ASKING_3_SELLERS'


def _football(publication, released, football):
    """Exact-printing figures on the football checklist; None when not counted (switches off)."""
    if football is None or publication['provider'] != 'sportscardchecklist' \
            or publication['system_code'] != 'SPORTS_CARDS':
        return None
    count, at_100 = football.get('priced'), football.get('at_100')
    if type(count) is not int or type(at_100) is not int or not 0 <= at_100 <= count:
        raise ValueError('Invalid football price count')
    count = min(count, released)
    return {'market_value_coverage': 'EXACT_PRINTING_UK_ASKING' if count else 'NONE', 'cardmarket_guides': 0,
            'exact_prices': count, 'guides_at_100_minor_or_more': 0, 'exact_at_100_minor_or_more': min(at_100, count),
            'without_value': released - count,
            'none_by_reason': {'NO_CARDMARKET_LINK': 0, 'FINISH_NOT_PRICED': 0, 'NO_SOURCE': released - count}}


def _measured(publication, released, guides, unpriced_finishes, football=None):
    """Guide and no-value counts for one storage-file source (owner decision A1)."""
    system = publication['system_code']
    magic = system == 'MAGIC_THE_GATHERING'
    reasons = {'NO_CARDMARKET_LINK': 0, 'FINISH_NOT_PRICED': 0, 'NO_SOURCE': 0}
    counted = _football(publication, released, football)
    if counted is not None:
        return counted
    if system not in r2_first_cardmarket.GAMES:
        reasons['NO_SOURCE'] = released
        return {'market_value_coverage': 'NONE', 'cardmarket_guides': 0,
                'guides_at_100_minor_or_more': 0, 'without_value': released, 'none_by_reason': reasons}
    if guides is None:
        return {'market_value_coverage': 'NOT_MEASURED', 'cardmarket_guides': None,
                'guides_at_100_minor_or_more': None, 'without_value': None, 'none_by_reason': None}
    found = guides.get((system, publication.get('manifest_sha256')), {})
    count, at_100 = found.get('guides', 0), found.get('at_100', 0)
    if type(count) is not int or type(at_100) is not int or not 0 <= at_100 <= count:
        raise ValueError('Invalid Cardmarket guide count')
    # A guide on a card that is not yet released never exceeds the released total.
    count = min(count, released)
    without = released - count
    finish = (unpriced_finishes or {}).get(publication.get('manifest_sha256')) if magic else 0
    if finish is None:
        # The Magic file is not in memory: the split is unknown, not zero.
        reasons['NO_CARDMARKET_LINK'], reasons['FINISH_NOT_PRICED'] = None, None
    else:
        if type(finish) is not int or finish < 0:
            raise ValueError('Invalid unpriced finish count')
        reasons['FINISH_NOT_PRICED'] = min(finish, without)
        reasons['NO_CARDMARKET_LINK'] = without - reasons['FINISH_NOT_PRICED']
    return {'market_value_coverage': 'ALL_LANGUAGE_GUIDE_ONLY' if count else 'NONE',
            'cardmarket_guides': count, 'guides_at_100_minor_or_more': min(at_100, count),
            'without_value': without, 'none_by_reason': reasons}


def football_hidden_summary(hides):
    """{'lines', 'rows', 'by_category'} of active football line hides (rows as counted at hide time)."""
    summary = {'lines': 0, 'rows': 0, 'by_category': {}, 'basis': 'HIDDEN_NON_UK_PRODUCT_OUT_OF_SCOPE'}
    for hide in hides:
        rows = int(hide.get('rows_at_hide') or 0)
        summary['lines'] += 1
        summary['rows'] += rows
        category = summary['by_category'].setdefault(str(hide.get('category')), {'lines': 0, 'rows': 0})
        category['lines'] += 1
        category['rows'] += rows
    return summary


def catalogue_context(rows, publications, *, r2_enabled, guides=None, unpriced_finishes=None, football=None,
                      football_hidden=None):
    legacy = [dict(row) for row in rows if row['kind'] == 'CARD'
              and row['status'] != 'NOT_APPLICABLE_DIGITAL']
    legacy_total = sum(row['products'] for row in legacy)
    legacy_systems = {row['system_code'] for row in legacy}
    seen = set()
    imported = []
    overlap = False
    for publication in publications:
        if not publication.get('active', False):
            continue
        identity = tuple(publication[key] for key in ('provider', 'system_code', 'language'))
        count = publication['record_count']
        if identity in seen or type(count) is not int or count < 0:
            raise ValueError('Invalid published catalogue count')
        seen.add(identity)
        system = publication['system_code']
        released = publication.get('released_record_count', count)
        if type(released) is not int or not 0 <= released <= count:
            raise ValueError('Invalid published catalogue count')
        # Counts from separate stores cannot silently double-count a game.
        overlap |= system in legacy_systems
        imported.append({
            'provider': publication['provider'], 'system_code': system,
            'game': r2_first_service.GAMES.get(system, system),
            'language': publication['language'], 'stored_references': count,
            'generation': publication['generation'],
            'category': 'TCG' if system in r2_first_service.TCG_GAMES else 'OTHER',
            'released_references': released,
            'pricing_feed': ('CARDMARKET_DAILY_GUIDE_ALL_LANGUAGES'
                             if system in r2_first_cardmarket.GAMES else
                             FOOTBALL_FEED if football is not None and system == 'SPORTS_CARDS'
                             and publication['provider'] == 'sportscardchecklist' else 'NONE'),
            # The same rules as r2_first_service.scryfall_image / lorcast_image.
            'artwork_feed': ('SCRYFALL' if system == 'MAGIC_THE_GATHERING'
                             and publication['provider'] == 'mtgjson' else
                             'LORCAST' if system == 'DISNEY_LORCANA'
                             and publication['provider'] == 'lorcast' else 'NONE'),
            **_measured(publication, released, guides, unpriced_finishes, football),
            # Football lines hidden as non-UK product (football_line_hides, 20 Dec 2026): out of
            # scope, shown apart, never counted as rows without a price or picture.
            **({'out_of_scope_hidden': football_hidden}
               if football_hidden is not None and publication['provider'] == 'sportscardchecklist' else {}),
        })
    tcg_total = sum(row['stored_references'] for row in imported if row['category'] == 'TCG')
    artwork_known = all('artwork_urls' in row for row in legacy)
    artwork = sum(row.get('artwork_urls', 0) for row in legacy)
    if any(type(row.get('artwork_urls', 0)) is not int
           or not 0 <= row.get('artwork_urls', 0) <= row['products'] for row in legacy):
        raise ValueError('Invalid artwork coverage count')
    return {
        'status': ('R2_READER_DISABLED' if not r2_enabled else
                   'OVERLAPPING_SOURCES_REQUIRE_RECONCILIATION' if overlap else 'CURRENT'),
        'count_unit': 'SOURCE_PRINTING_FINISH_REFERENCE',
        'sql_physical_card_references': legacy_total,
        'r2_physical_tcg_references': tcg_total if r2_enabled else None,
        'stored_physical_tcg_references': None if overlap or not r2_enabled else legacy_total + tcg_total,
        'r2_reader_enabled': r2_enabled,
        'published_sources': sorted(imported, key=lambda row: (row['system_code'], row['provider'], row['language'])),
        'unpublished_tcg_games': [
            {'system_code': system, 'game': name, 'status': 'NOT_PUBLISHED'}
            for system, name in sorted(r2_first_service.TCG_GAMES.items())
            if r2_enabled and not any(row['system_code'] == system for row in imported)
        ],
        'sql_physical_artwork': {
            'references': legacy_total, 'with_url': artwork if artwork_known else None,
            'missing_url': legacy_total - artwork if artwork_known else None,
            'image_delivery_verified': False,
        },
        'price_coverage_scope': 'SQL_PHYSICAL_REFERENCE_CARDS_ONLY',
        'global_market_value_coverage': None,
        'note': ('Stored references include future releases and printing/finish variants. '
                 'A Cardmarket guide on an imported catalogue is an all-language guide, counted apart from exact prices. '
                 'Imports do not establish owned stock. '
                 'SQL price-reference percentages exclude these imports and are not a global market-value percentage.'),
    }


async def _unpriced_finishes(publications):
    """Released Magic rows whose finish Cardmarket's guide does not price.

    Read only from a catalogue file already in memory; never loads one.
    """
    counts = {}
    for publication in publications:
        snapshot = r2_first_service._cache.get(publication.get('manifest_sha256'))
        if publication['system_code'] != 'MAGIC_THE_GATHERING' or snapshot is None:
            continue
        # Leased so a catalogue reload cannot close it during the count.
        with r2_first_service._borrow([snapshot]):
            finishes = await asyncio.to_thread(snapshot.finish_counts)
        counts[publication['manifest_sha256']] = sum(
            count for finish, count in finishes.items() if finish not in r2_first_cardmarket.MTG_FINISH_FIELDS)
    return counts


async def read_catalogue_context(connection, rows):
    publications = await r2_first_service.sources(connection)
    capacity = await check_database_capacity(connection)
    guides = None
    if any(row['system_code'] in r2_first_cardmarket.GAMES for row in publications) \
            and await r2_first_cardmarket._ready(connection):
        guides = {(row['system_code'], row['source_manifest_sha256']):
                  {'guides': row['guides'], 'at_100': row['at_100']}
                  for row in await connection.fetch(GUIDE_COUNTS_SQL)}
    try:
        finishes = await _unpriced_finishes(publications)
    except Exception as exc:  # the split is optional; the receipt is not
        log.warning('CATALOGUE_COVERAGE_FINISH_SPLIT_UNAVAILABLE type=%s', type(exc).__name__)
        finishes = {}
    football = None
    from . import football_prices
    if (football_prices.compute_enabled() or football_prices.display_enabled()) and any(
            row['provider'] == 'sportscardchecklist' for row in publications):
        try:
            if await football_prices._ready(connection):
                async with connection.transaction():
                    football = dict(await connection.fetchrow(FOOTBALL_COUNT_SQL))
        except Exception as exc:  # optional block: the football line stays as before
            log.warning('CATALOGUE_COVERAGE_FOOTBALL_COUNT_UNAVAILABLE type=%s', type(exc).__name__)
            football = None
    hidden = None
    from . import football_line_hides
    if football_line_hides.enabled() and any(row['provider'] == 'sportscardchecklist' for row in publications):
        try:
            async with connection.transaction():
                active = await football_line_hides.active(connection)
            hidden = football_hidden_summary(active.values())
        except Exception as exc:  # optional block: the football line stays as before
            log.warning('CATALOGUE_COVERAGE_FOOTBALL_HIDES_UNAVAILABLE type=%s', type(exc).__name__)
    catalogue = catalogue_context(rows, publications, r2_enabled=r2_first_service.enabled(),
                                  guides=guides, unpriced_finishes=finishes, football=football,
                                  football_hidden=hidden)
    if pictures_enabled() and r2_first_service.enabled():
        # Additive: picture coverage of the storage-file catalogues (19 Dec 2026).
        try:
            catalogue['storage_file_pictures'] = picture_coverage(
                publications, await _picture_counts(publications))
        except Exception as exc:
            log.warning('CATALOGUE_COVERAGE_PICTURES_UNAVAILABLE type=%s', type(exc).__name__)
    return {
        'observed_at': datetime.now(timezone.utc).isoformat(),
        'catalogue': catalogue,
        'automatic_price_refresh': {
            'status': 'CAPACITY_PERMITS_REFRESH' if capacity.refresh_allowed else 'PAUSED',
            **capacity.report(),
            'note': ('Capacity eligibility does not prove provider availability or job completion. '
                     'Expired evidence is excluded from current price-reference coverage.'),
        },
    }
