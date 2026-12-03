"""Game lines are explicit: sharing a franchise never makes cards interchangeable."""
import re


def collector_key(value):
    text = str(value or '').upper().strip()
    # Keep fraction boundaries and printing symbols (Kayou diamond, SLR +/-).
    # Padding is irrelevant; identifier components and symbols are not.
    return ':'.join(str(int(t)) if t.isdecimal() else t
                    for t in re.findall(r'[A-Z]+|[0-9]+|[/+◇]', text)) + ('-' if text.endswith('-') else '')

# Prefixed collector numbers (One Piece OP10-046 / EB01-003 / ST01-001 /
# PRB01-001 / P-001, Fusion World FB05-038, Masters BT1-001). A read that
# keeps the set prefix but loses digits ("FB05-0", "OP10-", "FB05") still
# says which set the card is from.
_PREFIXED_NUMBER = re.compile(r'([A-Z]{1,5}[0-9]{0,3}[A-Z]?)-([0-9]+)')
_PARTIAL_PREFIXED_NUMBER = re.compile(r'([A-Z]{1,5}[0-9]{0,3}[A-Z]?)(?:-([0-9]*))?')
PARTIAL_NUMBER_SAME_PREFIX_CREDIT = 0.45
PARTIAL_NUMBER_CONSISTENT_CREDIT = 0.60


def _number_text(value):
    return re.sub(r'\s+', '', str(value or '').upper())


def set_number_prefix(value):
    """Set prefix of a partial prefixed number read ("FB05-0" -> "FB05-"), else ''.

    Only a read with a prefix that contains digits (OP10, FB05, EB01, ST1) or
    is followed by a hyphen (P-) counts. Full numbers are not partial.
    """
    text = _number_text(value)
    match = _PARTIAL_PREFIXED_NUMBER.fullmatch(text)
    if not match:
        return ''
    prefix, digits = match.group(1), match.group(2)
    if digits is None and not re.search(r'[0-9]', prefix):
        return ''
    if digits is not None and len(digits) >= 3:
        return ''  # a full number (possibly misread), not a partial one
    return prefix + '-'


def partial_number_credit(observed, candidate):
    """Credit (< 1) for a partial read whose set prefix agrees with a full candidate number.

    "FB05-0" vs "FB05-038" -> consistent credit; vs "FB05-112" -> same-prefix
    credit; vs "FB01-096" -> None (another set). Never a number match.
    """
    prefix = set_number_prefix(observed)
    full = _PREFIXED_NUMBER.fullmatch(_number_text(candidate))
    if not prefix or not full or full.group(1) + '-' != prefix:
        return None
    digits = _number_text(observed)[len(prefix):]
    if len(digits) >= len(full.group(2)):
        return None
    return (PARTIAL_NUMBER_CONSISTENT_CREDIT if full.group(2).startswith(digits)
            else PARTIAL_NUMBER_SAME_PREFIX_CREDIT)

# THE game list. The vision schema, its Pydantic ``game`` Literal, the prompt's
# "Supported game lines" paragraph, the scanner's manual-entry chooser and the
# exact-match gate are all generated from this one mapping. Add a game here
# only; tests/test_recognition_game_registry.py fails if any copy drifts.
SYSTEM_BY_GAME = {
    "Pokemon": "POKEMON_TCG",
    "One Piece": "ONE_PIECE_CARD_GAME",
    "Dragon Ball Super Masters": "DRAGON_BALL_SUPER_MASTERS",
    "Dragon Ball Super Fusion World": "DRAGON_BALL_SUPER_FUSION_WORLD",
    "Naruto Kayou": "NARUTO_KAYOU",
    "Naruto Bandai Legacy": "NARUTO_BANDAI_LEGACY",
    "Naruto Bandai": "NARUTO_BANDAI",
    "Yu-Gi-Oh!": "YUGIOH",
    "Riftbound": "RIFTBOUND",
    "Disney Lorcana": "DISNEY_LORCANA",
    "Magic: The Gathering": "MAGIC_THE_GATHERING",
}
UNKNOWN_GAME = "Unknown"

# A scan may return EXACT_CANDIDATE only for a game whose exact-printing
# evaluation has been validated. Every other game always goes to human review
# (GAME_PRINTING_VALIDATION_REQUIRED). A new game is OFF until a person turns
# it on here after that game's own evaluation.
_EXACT_VALIDATED_GAMES = frozenset({"Pokemon", "One Piece"})
EXACT_ALLOWED = {game: game in _EXACT_VALIDATED_GAMES for game in SYSTEM_BY_GAME}

# Wording the vision prompt uses where it differs from the registry name.
_PROMPT_LABELS = {"Naruto Bandai": "Naruto Bandai (new game)"}

# Games a seller may type in by hand for an item with no catalogue entry
# (plan 18 WP-C). The three Naruto lines were not offered there before this
# registry existed and stay out until the owner decides otherwise.
_NO_MANUAL_ENTRY = frozenset({"Naruto Kayou", "Naruto Bandai Legacy", "Naruto Bandai"})
MANUAL_ENTRY_GAMES = tuple(game for game in SYSTEM_BY_GAME if game not in _NO_MANUAL_ENTRY)


def exact_allowed(game) -> bool:
    return EXACT_ALLOWED.get(game, False)


def prompt_game_labels() -> list[str]:
    return [_PROMPT_LABELS.get(game, game) for game in SYSTEM_BY_GAME]


def prompt_game_paragraph() -> str:
    """The prompt's supported-games paragraph, generated from the registry."""
    labels = prompt_game_labels()
    listed = ", ".join(labels[:-1]) + " and " + labels[-1]
    return (
        f"Supported game lines: {listed}. Distinguish game lines from visible logos\n"
        "and layout; never treat a franchise name as proof of a specific game. Use "
        f"{UNKNOWN_GAME}\nwhen the game line cannot be established. "
        "Do not invent unreleased cards or sets."
    )

SOURCE_COVERAGE = {
    "Pokemon": ("TCGdex", "English/Japanese card and set records; physical finishes require review"),
    "One Piece": ("Punk Records", "English/Japanese reference index; promos and parallels remain separate"),
    "Dragon Ball Super Masters": ("Bandai Official", "Official English checklists; front/back images and release references are separate"),
    "Dragon Ball Super Fusion World": ("Bandai Official", "Official English/Japanese checklists; alternate artwork remains separate"),
    "Naruto Kayou": ("Naruto Card Game Archive", "Community references preserve tiers/waves; physical language, edition and finish require review"),
    "Naruto Bandai Legacy": ("Naruto Card Game Archive", "Community legacy references; physical language, edition and finish require review"),
    "Naruto Bandai": (None, "Announced for 2027; released catalogue not yet available"),
    "Yu-Gi-Oh!": ("YGOPRODeck", "Set codes and rarities preserved; edition/artwork assignments require review"),
    "Riftbound": ("Riftcodex", "Reference card and set data; language and physical finish require review"),
    "Disney Lorcana": ("Lorcast", "Card and set records; shared digital art does not establish foil finish"),
    "Magic: The Gathering": ("MTGJSON", "English paper printings; foil, non-foil and etched finishes are asked, never read from a photo"),
}
