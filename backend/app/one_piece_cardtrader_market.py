"""Exact English One Piece printings through CardTrader's Cardmarket product IDs.

Owner request (28 Nov 2026): use Cardmarket much more, through exact links.
Cardmarket's daily export names a base card and its alternate art identically
("Boa Hancock (OP07-051)"), so a number with a parallel was never priced, not
even its base. CardTrader describes each printing (base rarity, "Alternate
Art", manga panel, box topper) and lists its Cardmarket product IDs: one in the
English expansion and one in the Asian one.

A printing is linked only when every check holds; anything else stays unpriced:
- the official checklist group (one release, one number) has exactly one base
  and, for the parallel, exactly one parallel with the base's rarity;
- CardTrader's release expansion has exactly one base blueprint of the same
  rarity, and (for the parallel) exactly one non-base blueprint;
- exactly one of the blueprint's Cardmarket IDs is a single in the English
  expansion of that release, with the same card name and number;
- no Cardmarket product is claimed by two printings.
Two or more parallels (alternate art plus manga, say) are never told apart by
order or suffix; only their base is linked. Guides stay reference-only.
"""
from __future__ import annotations

import asyncio
import re
import time
from collections import defaultdict

from .cardtrader_client import CardTraderApiError

MATCH_BASIS = 'CARDTRADER_ONE_PIECE_BLUEPRINT_ENGLISH_CARDMARKET_ID'
PARALLEL_RARITY = 'alternateart'
# Official (Bandai) and Punk Records spellings -> CardTrader's.
RARITY = {'l': 'leader', 'leader': 'leader', 'c': 'common', 'common': 'common',
          'uc': 'uncommon', 'uncommon': 'uncommon', 'r': 'rare', 'rare': 'rare',
          'sr': 'superrare', 'superrare': 'superrare',
          'sec': 'secretrare', 'secretrare': 'secretrare'}
CACHE_SECONDS = 12 * 3600
MAX_RELEASES = 40
_blueprint_cache: dict[int, tuple[float, list]] = {}


def _norm(value):
    from .one_piece_market import normalized
    return normalized(value)


def rarity_key(value):
    return RARITY.get(_norm(value))


def blueprint_number(blueprint):
    """(number, has_suffix) from CardTrader's collector number, e.g. OP07-051a."""
    from .cardtrader_media import _collector_number
    match = re.fullmatch(r'((?:OP|EB|PRB)\d{2}-\d{3})([a-z]{0,3})', str(_collector_number(blueprint) or '').strip())
    return (match[1], bool(match[2])) if match else (None, False)


def english_product(blueprint, singles, expansion, number, name):
    """The one English single among a blueprint's Cardmarket IDs, or None."""
    ids = blueprint.get('card_market_ids')
    if not isinstance(ids, list) or not ids or len(ids) > 6:
        return None
    found = []
    for value in ids:
        if isinstance(value, bool) or not str(value).isdigit():
            return None
        product = singles.get(str(int(value)))
        if product and product.get('idExpansion') == expansion:
            found.append(product)
    if len(found) != 1:
        return None
    product = found[0]
    match = re.fullmatch(r'(.+) \(((?:OP|EB|PRB)\d{2}-\d{3})\)', str(product.get('name') or ''))
    if (product.get('idCategory'), product.get('categoryName')) != (1621, 'One Piece Single') or not match:
        return None
    if match[2] != number or _norm(match[1]) != _norm(name) or _norm(blueprint.get('name')) != _norm(name):
        return None
    return product


def match_release(references, blueprints, singles, expansion):
    """{provider_id: product} for one release, per provider checklist."""
    import html

    prints = defaultdict(lambda: ([], []))
    for blueprint in blueprints:
        number, suffixed = blueprint_number(blueprint)
        rarity = _norm((blueprint.get('fixed_properties') or {}).get('onepiece_rarity'))
        if number is None or not rarity or rarity == 'don':
            continue
        base = not suffixed and rarity != PARALLEL_RARITY
        prints[number][0 if base else 1].append(blueprint)
    groups = defaultdict(list)
    for ref in references:
        groups[(ref['provider'], ref['card_number'])].append(ref)
    result, claims = {}, defaultdict(set)
    for (provider, number), refs in groups.items():
        bases = [r for r in refs if r['provider_id'] == number]
        parallels = [r for r in refs if re.fullmatch(rf'{re.escape(number)}_p[1-9]\d*', r['provider_id'])]
        if len(bases) != 1 or len(bases) + len(parallels) != len(refs):
            continue
        base = bases[0]
        name = html.unescape(base.get('name') or '')
        if any(_norm(html.unescape(r.get('name') or '')) != _norm(name) for r in refs):
            continue
        base_prints, parallel_prints = prints.get(number, ([], []))
        rarity = rarity_key(base.get('rarity'))
        if rarity is None or len(base_prints) != 1:
            continue
        base_print = base_prints[0]
        if _norm((base_print.get('fixed_properties') or {}).get('onepiece_rarity')) != rarity:
            continue
        product = english_product(base_print, singles, expansion, number, name)
        if product is None:
            continue
        pairs = [(base, product)]
        if (len(parallels) == 1 and len(parallel_prints) == 1
                and rarity_key(parallels[0].get('rarity')) == rarity):
            parallel_product = english_product(parallel_prints[0], singles, expansion, number, name)
            if parallel_product is not None:
                pairs.append((parallels[0], parallel_product))
        for ref, linked in pairs:
            if ref['provider_id'] in result and result[ref['provider_id']]['idProduct'] != linked['idProduct']:
                result[ref['provider_id']] = None  # providers disagree
                continue
            result.setdefault(ref['provider_id'], linked)
            claims[str(linked['idProduct'])].add(ref['provider_id'])
    return {key: product for key, product in result.items()
            if product is not None and len(claims[str(product['idProduct'])]) == 1}


JP_BRIDGE_BASIS = 'CARDTRADER_ONE_PIECE_BASE_BLUEPRINT_NONENGLISH_CARDMARKET_ID'
_REGION_PACK = re.compile(r'(.+?) Booster \((Non-English|Japanese|Asia Region Legal)\)', re.I)


def nonenglish_expansions(packaging):
    """{expansion: (title, marker)} for Cardmarket's Japanese/Asia-region releases."""
    found = defaultdict(set)
    for pack in packaging.values():
        if (pack.get('idCategory'), pack.get('categoryName')) != (1622, 'One Piece Booster'):
            continue
        match = _REGION_PACK.fullmatch(str(pack.get('name') or ''))
        expansion = pack.get('idExpansion')
        if match and type(expansion) is int and expansion > 0:
            found[expansion].add((_norm(match[1]), match[2]))
    return {expansion: next(iter(rows)) for expansion, rows in found.items() if len(rows) == 1}


def japanese_product(blueprint, singles, regions, number, name):
    """The one Japanese/Asia-region single among a blueprint's Cardmarket IDs."""
    ids = blueprint.get('card_market_ids')
    if not isinstance(ids, list) or not ids or len(ids) > 6:
        return None
    found = []
    for value in ids:
        if isinstance(value, bool) or not str(value).isdigit():
            return None
        product = singles.get(str(int(value)))
        if product and product.get('idExpansion') in regions:
            found.append(product)
    if len(found) != 1:
        return None
    product = found[0]
    match = re.fullmatch(r'(.+) \(((?:OP|EB|PRB)\d{2}-\d{3})\)', str(product.get('name') or ''))
    if ((product.get('idCategory'), product.get('categoryName')) != (1621, 'One Piece Single') or not match
            or match[2] != number or _norm(match[1]) != _norm(name) or _norm(blueprint.get('name')) != _norm(name)):
        return None
    return product


def match_japanese(japanese_refs, english_refs, blueprints, singles, regions):
    """{japanese provider_id: match} for Japanese base printings in these blueprints."""
    import html

    bases = defaultdict(list)
    for blueprint in blueprints:
        number, suffixed = blueprint_number(blueprint)
        rarity = _norm((blueprint.get('fixed_properties') or {}).get('onepiece_rarity'))
        if number and rarity and rarity not in {'don', PARALLEL_RARITY} and not suffixed:
            bases[number].append(blueprint)
    result = {}
    for ref in japanese_refs:
        number = ref['card_number']
        prints = bases.get(number, [])
        english = [r for r in english_refs.get(number, []) if r['provider_id'] == number]
        names = {_norm(html.unescape(r.get('name') or '')) for r in english}
        if len(prints) != 1 or not english or len(names) != 1:
            continue
        blueprint = prints[0]
        rarity = rarity_key(ref.get('rarity'))
        if rarity is None or _norm((blueprint.get('fixed_properties') or {}).get('onepiece_rarity')) != rarity:
            continue
        en = sorted(english, key=lambda r: (r['provider'] != 'Punk Records', r['provider'], r.get('set_id') or ''))[0]
        if not en.get('set_id'):
            continue
        product = japanese_product(blueprint, singles, regions, number, html.unescape(en.get('name') or ''))
        if product is None:
            continue
        title, marker = regions[product['idExpansion']]
        result[ref['provider_id']] = {
            'product': product, 'english_provider_id': en['provider_id'], 'english_set_id': en['set_id'],
            'english_checklist_provider': en['provider'], 'region_marker': marker,
            'marketplace_release_title': title, 'match_basis': JP_BRIDGE_BASIS}
    claims = defaultdict(set)
    for key, match in result.items():
        claims[str(match['product']['idProduct'])].add(key)
    return {k: m for k, m in result.items() if len(claims[str(m['product']['idProduct'])]) == 1}


async def cardtrader_japanese_matches(client, references, singles, packaging, existing):
    """Japanese base printings not resolved by the checklist-pairing matcher."""
    from .one_piece_japanese_market import japanese_release_code
    from .one_piece_market import release_identity
    from .reference_sealed import normalized as game_name

    report = {'status': 'INCOMPLETE', 'provider_calls': 0, 'provider_failures': 0, 'exact_candidates': 0}
    regions = nonenglish_expansions(packaging)
    english = defaultdict(list)
    releases_by_number = defaultdict(set)
    for ref in references:
        if (ref.get('provider') in {'Bandai Official', 'Punk Records'}
                and (ref.get('system_code'), ref.get('language')) == ('ONE_PIECE_CARD_GAME', 'English')
                and ref.get('provider_id') == ref.get('card_number')):
            english[ref['card_number']].append(ref)
            identity = release_identity(ref.get('set_name') or '', include_starters=False)
            if identity:
                releases_by_number[ref['card_number']].add(identity[1])
    wanted = defaultdict(list)
    for ref in references:
        if ref.get('provider_id') in existing or not japanese_release_code(ref):
            continue
        for code in releases_by_number.get(ref['card_number'], ()):
            wanted[code].append(ref)
    result = {}
    if not wanted or not regions:
        report.update(status='COMPLETE')
        return result, report
    try:
        report['provider_calls'] += 2
        games = await client.list_games()
        ids = {g['id'] for g in games if game_name(g.get('name')) in {'one piece', 'one piece card game'}}
        if len(ids) != 1:
            raise ValueError('One Piece game identity unavailable')
        game_id = next(iter(ids))
        by_code = defaultdict(list)
        for expansion in await client.list_expansions():
            code = _release_code(expansion.get('code'))
            if expansion.get('game_id') == game_id and code:
                by_code[code].append(expansion)
        if len(wanted) > MAX_RELEASES:
            raise ValueError('Release request bound exceeded')
        now = time.monotonic()
        for code, refs in wanted.items():
            candidates = by_code.get(code, [])
            if len(candidates) != 1 or type(candidates[0].get('id')) is not int:
                continue
            try:
                blueprints, fetched = await _blueprints(client, candidates[0]['id'], now)
                report['provider_calls'] += int(fetched)
            except (CardTraderApiError, ValueError, TypeError, KeyError):
                report['provider_failures'] += 1
                break
            for key, match in match_japanese(refs, english, blueprints, singles, regions).items():
                if key in result and result[key]['product']['idProduct'] != match['product']['idProduct']:
                    result[key] = None
                else:
                    result.setdefault(key, match)
        result = {k: v for k, v in result.items() if v is not None}
        taken = {str(m['product']['idProduct']) for k, m in existing.items() if k not in result}
        result = {k: m for k, m in result.items() if str(m['product']['idProduct']) not in taken}
        report.update(status='PARTIAL' if report['provider_failures'] else 'COMPLETE',
                      exact_candidates=len(result))
    except (CardTraderApiError, ValueError, TypeError, KeyError) as exc:
        report.update(status='UNAVAILABLE', provider_failures=report['provider_failures'] + 1,
                      reason=type(exc).__name__)
        result = {}
    return result, report


def _release_code(value):
    match = re.fullmatch(r'(OP|EB|PRB)-?(\d{2})', str(value or '').strip().upper())
    return match[1] + match[2] if match else None


async def _blueprints(client, expansion_id, now):
    cached = _blueprint_cache.get(expansion_id)
    if cached and now - cached[0] < CACHE_SECONDS:
        return cached[1], False
    rows = await client.list_blueprints(expansion_id=expansion_id)
    if not isinstance(rows, list) or not rows or len(rows) > 5000:
        raise ValueError('Blueprint count invalid')
    _blueprint_cache[expansion_id] = (now, rows)
    return rows, True


async def cardtrader_matches(client, references, singles, packaging, base_matches):
    """Bridge English booster printings that the plain export cannot resolve."""
    from .one_piece_market import expansion_index, release_identity
    from .reference_sealed import normalized as game_name

    report = {'status': 'INCOMPLETE', 'provider_calls': 0, 'provider_failures': 0,
              'releases_checked': 0, 'exact_candidates': 0}
    releases = defaultdict(list)
    for ref in references:
        if ((ref.get('provider') in {'Bandai Official', 'Punk Records'})
                and (ref.get('system_code'), ref.get('language')) == ('ONE_PIECE_CARD_GAME', 'English')):
            identity = release_identity(ref.get('set_name') or '', include_starters=False)
            if identity:
                releases[identity].append(ref)
    english = expansion_index(packaging)
    result = {}
    try:
        report['provider_calls'] += 2
        games = await client.list_games()
        ids = {g['id'] for g in games if game_name(g.get('name')) in {'one piece', 'one piece card game'}}
        if len(ids) != 1:
            raise ValueError('One Piece game identity unavailable')
        game_id = next(iter(ids))
        by_code = defaultdict(list)
        for expansion in await client.list_expansions():
            code = _release_code(expansion.get('code'))
            if expansion.get('game_id') == game_id and code:
                by_code[code].append(expansion)
        selected = []
        for identity, refs in releases.items():
            # Only releases where some printing is still unpriced.
            if all(r['provider_id'] in base_matches for r in refs):
                continue
            candidates = by_code.get(identity[1], [])
            market_expansion = english.get(identity)
            if (len(candidates) == 1 and type(candidates[0].get('id')) is int
                    and candidates[0]['id'] > 0 and market_expansion):
                selected.append((refs, candidates[0]['id'], market_expansion))
        if len(selected) > MAX_RELEASES:
            raise ValueError('Release request bound exceeded')
        now = time.monotonic()
        for index, (refs, expansion_id, market_expansion) in enumerate(selected):
            try:
                blueprints, fetched = await _blueprints(client, expansion_id, now)
                report['provider_calls'] += int(fetched)
            except (CardTraderApiError, ValueError, TypeError, KeyError):
                report['provider_failures'] += 1
                break
            report['releases_checked'] += 1
            for key, product in match_release(refs, blueprints, singles, market_expansion).items():
                if key in result and result[key]['idProduct'] != product['idProduct']:
                    result[key] = None
                else:
                    result.setdefault(key, product)
            if fetched and index + 1 < len(selected):
                await asyncio.sleep(.25)
        result = {key: value for key, value in result.items() if value is not None}
        # A bridged product must not also be the plain match of another printing.
        taken = {str(p['idProduct']) for k, p in base_matches.items() if k not in result}
        result = {k: p for k, p in result.items() if str(p['idProduct']) not in taken}
        report.update(status='PARTIAL' if report['provider_failures'] else 'COMPLETE',
                      exact_candidates=len(result))
    except (CardTraderApiError, ValueError, TypeError, KeyError) as exc:
        report.update(status='UNAVAILABLE', provider_failures=report['provider_failures'] + 1,
                      reason=type(exc).__name__)
        result = {}
    return result, report
