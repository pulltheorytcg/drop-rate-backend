"""Game lines are explicit: sharing a franchise never makes cards interchangeable."""
import re


def collector_key(value):
    text = str(value or '').upper().strip()
    # Keep fraction boundaries and printing symbols (Kayou diamond, SLR +/-).
    # Padding is irrelevant; identifier components and symbols are not.
    return ':'.join(str(int(t)) if t.isdecimal() else t
                    for t in re.findall(r'[A-Z]+|[0-9]+|[/+◇]', text)) + ('-' if text.endswith('-') else '')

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
