"""Owner decision (30 Nov 2026): an English One Piece base printing whose exact
Cardmarket product was found through CardTrader counts as stock value, as the
Japanese bridge already does. Parallels, other match bases and other games are
unchanged.
"""
import pytest

from app.cardmarket_valuations import guide_values
from app.one_piece_cardtrader_market import MATCH_BASIS as CARDTRADER_ENGLISH_BASIS
from app.one_piece_market import OFFICIAL_BASE_PARALLEL_BASIS
from test_dragon_ball_market import NOW, canonical_and_reference


def one_piece_base(basis=CARDTRADER_ENGLISH_BASIS):
    """Shape of the live OP11-101 English base row (30 Nov 2026)."""
    product, ref = canonical_and_reference()
    product.update(game='One Piece', name='Capone"Gang"Bege', set_name='A Fist of Divine Speed',
                   card_number='OP11-101', variant='Foil', rarity='SR', language=None)
    ref.update(provider='Punk Records', system_code='ONE_PIECE_CARD_GAME', provider_id='OP11-101',
               set_id='569111', reference_name='Capone"Gang"Bege', reference_number='OP11-101',
               reference_rarity='SuperRare',
               reference_set_name='BOOSTER PACK -A FIST OF DIVINE SPEED- [OP-11]')
    quote = dict(ref['quotes'][0])
    quote.update(finish='Printing guide', source_field='trend', reference_printing_id='OP11-101',
                 reference_rarity='SuperRare', match_basis=basis, physical_valuation_eligible=False,
                 valuation_role='MIXED_LANGUAGE_REFERENCE', expansion_id=6033,
                 reference_identity={'name': ref['reference_name'], 'set_id': ref['set_id'],
                                     'card_number': ref['reference_number'],
                                     'set_name': ref['reference_set_name']})
    ref['quotes'] = [quote]
    return product, ref


def test_english_base_matched_through_cardtrader_is_valued():
    product, ref = one_piece_base()
    values = guide_values(product, [ref], now=NOW)
    assert len(values) == 1
    assert values[0]['language'] == 'English'
    assert values[0]['result'].market_value_minor == ref['quotes'][0]['price_gbp_minor']
    assert values[0]['evidence']['quote']['match_basis'] == CARDTRADER_ENGLISH_BASIS
    # Still only a labelled estimate: no sold observation is manufactured.
    assert values[0]['result'].sold_observation_count == 0


def test_explicit_english_copy_is_valued_too():
    product, ref = one_piece_base()
    assert guide_values(dict(product, language='English'), [ref], now=NOW)


@pytest.mark.parametrize('change', [
    {'provider_id': 'OP11-101_p1'},  # a parallel never takes this price
    {'provider_id': 'OP11-101_r1'},  # nor a reprint
])
def test_parallels_and_reprints_are_never_valued(change):
    product, ref = one_piece_base()
    ref.update(change)
    ref['quotes'][0]['reference_printing_id'] = change['provider_id']
    assert guide_values(product, [ref], now=NOW) == []


def test_japanese_copy_does_not_take_the_english_price():
    product, ref = one_piece_base()
    assert guide_values(dict(product, language='Japanese'), [ref], now=NOW) == []


def test_other_match_bases_stay_reference_only():
    product, ref = one_piece_base(OFFICIAL_BASE_PARALLEL_BASIS)
    assert guide_values(product, [ref], now=NOW) == []


def test_two_candidate_base_references_are_never_resolved():
    product, ref = one_piece_base()
    second = dict(ref, provider='Bandai Official', quotes=[])
    assert guide_values(product, [ref, second], now=NOW) == []


@pytest.mark.parametrize('field,value', [
    ('finish', 'Normal'), ('source_field', 'avg30'), ('reference_rarity', 'Rare'),
    ('reference_printing_id', 'OP11-102'), ('original_currency', 'USD'),
])
def test_bad_cardtrader_quote_fails_closed(field, value):
    product, ref = one_piece_base()
    ref['quotes'][0][field] = value
    assert guide_values(product, [ref], now=NOW) == []


def test_finish_must_match_the_base_rarity():
    product, ref = one_piece_base()
    assert guide_values(dict(product, variant='Normal'), [ref], now=NOW) == []


def test_dragon_ball_does_not_accept_the_one_piece_cardtrader_basis():
    product, ref = canonical_and_reference()
    for quote in ref['quotes']:
        quote['match_basis'] = CARDTRADER_ENGLISH_BASIS
    assert guide_values(product, [ref], now=NOW) == []
