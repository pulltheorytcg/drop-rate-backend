"""How one day's eBay Browse allowance is shared between product lines.

Owner decision A2 (1 Dec 2026). Each quarter-hour asking run has up to 25
card slots, filled in this order; a claim with nothing due passes its slots
to the next one:

  1. stock: no cap (the scheduler already skips stock whose current
     Cardmarket guide is under GBP 3);
  2. asked-for: products a seller scanned or opened today. A fixed number of
     calls is held back for it until 20:00 UTC;
  3. lines with no Cardmarket price;
  4. Pokemon rotation;
  5. One Piece and Dragon Ball rotation;
  6. Magic, Yu-Gi-Oh!, Lorcana and Riftbound rotation;
  7. anything left goes to claim 4.

Pure arithmetic: no database, clock or network access. The daily ceiling
itself is not decided here; it stays in ``reference_asking_backfill.MAX_DAILY``
and the database trigger. Nothing in this module can raise it.
"""
from collections import namedtuple
from datetime import timezone

SLOTS_PER_RUN = 25
RUN_EVERY_MINUTES = 15
RUNS_PER_DAY = 24 * 60 // RUN_EVERY_MINUTES
# Calls kept for the asked-for claim until the release hour (UTC).
ASKED_FOR_HOLD_BACK = 900
HOLD_BACK_UNTIL_HOUR = 20
# A card costs one search and up to six item details. Used only to turn a
# call budget into card slots when today's own figures are not known yet.
DEFAULT_CALLS_PER_SLOT = 4
MAX_CALLS_PER_SLOT = 7
SHARE_BASE = 10_000

Claim = namedtuple("Claim", "name systems share_bp")
STOCK, ASKED_FOR, NO_CARDMARKET = "STOCK", "ASKED_FOR", "NO_CARDMARKET"
POKEMON, ONE_PIECE_DRAGON_BALL = "POKEMON", "ONE_PIECE_DRAGON_BALL"
OTHER_CARD_GAMES = "MAGIC_YUGIOH_LORCANA_RIFTBOUND"
# Order is the owner's order. ``share_bp`` is a share of the run in basis
# points; stock and asked-for have no share of their own. Funko and LEGO are
# both stored under the FIGURES system code.
CLAIMS = (
    Claim(STOCK, (), None),
    Claim(ASKED_FOR, (), None),
    Claim(NO_CARDMARKET, ("NARUTO_KAYOU", "NARUTO_BANDAI_LEGACY", "SPORTS_CARDS", "FIGURES"), 1500),
    Claim(POKEMON, ("POKEMON_TCG",), 3000),
    Claim(ONE_PIECE_DRAGON_BALL, ("ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_MASTERS",
                                  "DRAGON_BALL_SUPER_FUSION_WORLD"), 1500),
    Claim(OTHER_CARD_GAMES, ("MAGIC_THE_GATHERING", "YUGIOH", "DISNEY_LORCANA", "RIFTBOUND"), 1500),
)
ROTATION = tuple(claim for claim in CLAIMS if claim.share_bp is not None)
LEFTOVER_CLAIM = POKEMON
_CLAIM_BY_SYSTEM = {system: claim.name for claim in ROTATION for system in claim.systems}


def claim_of(system_code):
    """The rotation claim a system code belongs to, or None."""
    return _CLAIM_BY_SYSTEM.get(system_code)


def run_index(now):
    """Which quarter-hour run of the UTC day this is: 0 to 95."""
    now = now.astimezone(timezone.utc)
    return (now.hour * 60 + now.minute) // RUN_EVERY_MINUTES


def runs_left_today(now):
    """Runs from this one to the end of the UTC day, this one included."""
    return RUNS_PER_DAY - run_index(now)


def runs_until_release(now):
    """Runs from this one until the hold-back is released; 0 once released."""
    return max(0, HOLD_BACK_UNTIL_HOUR * 60 // RUN_EVERY_MINUTES - run_index(now))


def held_back(remaining, now, asked_used_today=0, *, reserve=ASKED_FOR_HOLD_BACK):
    """Calls only the asked-for claim may spend right now.

    ``reserve`` is the day's hold-back; a smaller day (the wide asking cap) holds back
    proportionally less, so the hold-back never takes the whole of what is left.
    """
    if runs_until_release(now) == 0:
        return 0
    return max(0, min(remaining, reserve - max(0, asked_used_today)))


def paced_calls(used_today, now, max_daily, *, asked_used_today=0, reserve=ASKED_FOR_HOLD_BACK):
    """Calls the stock and rotation claims may plan to spend in this run.

    ``remaining calls / remaining runs`` is kept level across the day, so the
    allowance lasts to the last run. Before the release hour the calls outside
    the hold-back are also spread over the runs up to that hour, so they do
    not run out early either.
    """
    remaining = max(0, max_daily - used_today)
    general = remaining - held_back(remaining, now, asked_used_today, reserve=reserve)
    rate = -(-remaining // runs_left_today(now))
    until_release = runs_until_release(now)
    if until_release:
        rate = min(rate, -(-general // until_release))
    return min(general, rate)


def _calls_per_slot(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        return DEFAULT_CALLS_PER_SLOT
    return min(MAX_CALLS_PER_SLOT, max(1, value))


def _slots_for(calls, per_slot, *, at_least_one=True):
    slots = int(calls // per_slot)
    if at_least_one and calls > 0:
        slots = max(1, slots)
    return min(SLOTS_PER_RUN, slots)


def slots_for_run(due_counts, used_today, now, max_daily, *, asked_used_today=0,
                  calls_per_slot=DEFAULT_CALLS_PER_SLOT, reserve=ASKED_FOR_HOLD_BACK):
    """How many of the run's slots each claim gets: ``{claim name: slots}``.

    ``due_counts`` maps claim names to how many cards each has waiting.
    Stock is served first and is limited only by the calls it may spend. The
    asked-for claim comes next and may also spend the held-back calls. The
    rotation claims share what the pacing leaves, by their shares of the
    run; an unused share passes down in order and the rest goes to Pokemon.
    The total is never more than 25.
    """
    due = {claim.name: max(0, int(due_counts.get(claim.name) or 0)) for claim in CLAIMS}
    slots = dict.fromkeys(due, 0)
    per_slot = _calls_per_slot(calls_per_slot)
    remaining = max(0, max_daily - used_today)
    held = held_back(remaining, now, asked_used_today, reserve=reserve)
    general = remaining - held

    slots[STOCK] = min(due[STOCK], _slots_for(general, per_slot))
    slots[ASKED_FOR] = max(0, min(due[ASKED_FOR], SLOTS_PER_RUN - slots[STOCK],
                                  _slots_for(remaining, per_slot) - slots[STOCK]))
    # Asked-for cards use the held-back calls first; the rest count as general.
    asked_general = max(0, slots[ASKED_FOR] - int(held // per_slot))
    committed = slots[STOCK] + asked_general
    paced = _slots_for(paced_calls(used_today, now, max_daily, asked_used_today=asked_used_today,
                                   reserve=reserve), per_slot)
    room = max(0, min(SLOTS_PER_RUN - slots[STOCK] - slots[ASKED_FOR],
                      paced - committed, _slots_for(general, per_slot) - committed))
    if not room:
        return slots

    # Each rotation claim's share of this run, in 1/10,000ths of a slot. When
    # stock and asked-for leave less room than the shares add up to, every
    # share shrinks by the same proportion.
    run_size = slots[STOCK] + slots[ASKED_FOR] + room
    wanted = {claim.name: claim.share_bp * run_size for claim in ROTATION}
    total, available = sum(wanted.values()), room * SHARE_BASE
    if total > available:
        wanted = {name: value * available // total for name, value in wanted.items()}
    # Fractions of a slot are carried from run to run by the run's place in
    # the day, so 3.75 slots is 3, 4, 4, 4 rather than always 3 or always 4.
    index = run_index(now)
    left, carry = room, 0
    for claim in ROTATION:
        share = (index + 1) * wanted[claim.name] // SHARE_BASE - index * wanted[claim.name] // SHARE_BASE
        offered = min(share + carry, left)
        slots[claim.name] = min(offered, due[claim.name])
        carry = offered - slots[claim.name]
        left -= slots[claim.name]
    # Rule 7: what is left goes to Pokemon; if Pokemon has nothing more due,
    # to the other rotation claims in order rather than being wasted.
    for name in (LEFTOVER_CLAIM, *(claim.name for claim in ROTATION if claim.name != LEFTOVER_CLAIM)):
        extra = min(left, due[name] - slots[name])
        slots[name] += extra
        left -= extra
    return slots
