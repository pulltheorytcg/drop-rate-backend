"""Reconcile SQL coverage with published metadata without fetching R2 objects.

Publication counts are stored source printing references, including future
releases. They are not distinct card names, inventory, or measured valuations.
Only public aggregate fields leave this module; private manifest keys do not.
"""
import asyncio
import logging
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


def _measured(publication, released, guides, unpriced_finishes):
    """Guide and no-value counts for one storage-file source (owner decision A1)."""
    system = publication['system_code']
    magic = system == 'MAGIC_THE_GATHERING'
    reasons = {'NO_CARDMARKET_LINK': 0, 'FINISH_NOT_PRICED': 0, 'NO_SOURCE': 0}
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


def catalogue_context(rows, publications, *, r2_enabled, guides=None, unpriced_finishes=None):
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
                             if system in r2_first_cardmarket.GAMES else 'NONE'),
            # The same rules as r2_first_service.scryfall_image / lorcast_image.
            'artwork_feed': ('SCRYFALL' if system == 'MAGIC_THE_GATHERING'
                             and publication['provider'] == 'mtgjson' else
                             'LORCAST' if system == 'DISNEY_LORCANA'
                             and publication['provider'] == 'lorcast' else 'NONE'),
            **_measured(publication, released, guides, unpriced_finishes),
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
    return {
        'observed_at': datetime.now(timezone.utc).isoformat(),
        'catalogue': catalogue_context(rows, publications, r2_enabled=r2_first_service.enabled(),
                                       guides=guides, unpriced_finishes=finishes),
        'automatic_price_refresh': {
            'status': 'CAPACITY_PERMITS_REFRESH' if capacity.refresh_allowed else 'PAUSED',
            **capacity.report(),
            'note': ('Capacity eligibility does not prove provider availability or job completion. '
                     'Expired evidence is excluded from current price-reference coverage.'),
        },
    }
