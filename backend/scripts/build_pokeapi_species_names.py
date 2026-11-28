"""Build the Japanese -> English Pokemon species name table from PokeAPI's CSV.

Source: https://raw.githubusercontent.com/PokeAPI/pokeapi/master/data/v2/csv/pokemon_species_names.csv
Licence: BSD-3-Clause, Copyright (c) 2013-2023 Paul Hallett and PokeAPI
contributors (see backend/data/POKEAPI_LICENSE.md, which must ship with the
table; the table is backend/data/pokeapi_species_names_ja_en.json). Pokemon and Pokemon character names are trademarks of Nintendo.

Usage (the CSV is downloaded separately; this script makes no network calls):
    python -I backend/scripts/build_pokeapi_species_names.py <pokemon_species_names.csv> <output.json>

Language ids in PokeAPI's languages.csv: 1 = ja-Hrkt (katakana), 11 = ja, 9 = en.
A Japanese name that maps to two different English names is left out.
"""
import csv
import json
import sys
import unicodedata
from datetime import date

JAPANESE = {"1", "11"}
ENGLISH = "9"


def build(csv_path):
    english, japanese = {}, {}
    with open(csv_path, encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            species, language, name = row["pokemon_species_id"], row["local_language_id"], row["name"].strip()
            if not name:
                continue
            if language == ENGLISH:
                english[species] = name
            elif language in JAPANESE:
                japanese.setdefault(unicodedata.normalize("NFKC", name), set()).add(species)
    names, ambiguous = {}, []
    for ja, species_ids in sorted(japanese.items()):
        targets = {english[s] for s in species_ids if s in english}
        if len(targets) == 1:
            names[ja] = targets.pop()
        elif targets:
            ambiguous.append(ja)
    return names, ambiguous


def main(argv):
    if len(argv) != 3:
        raise SystemExit(__doc__)
    names, ambiguous = build(argv[1])
    payload = {
        "source": "https://raw.githubusercontent.com/PokeAPI/pokeapi/master/data/v2/csv/pokemon_species_names.csv",
        "licence": "BSD-3-Clause; see POKEAPI_LICENSE.md in this folder",
        "copyright": "Copyright (c) 2013-2023 Paul Hallett and PokeAPI contributors. "
                     "Pokemon and Pokemon character names are trademarks of Nintendo.",
        "built": date.today().isoformat(),
        "languages": {"japanese": ["ja-Hrkt (1)", "ja (11)"], "english": "en (9)"},
        "excluded_ambiguous": ambiguous,
        "names": names,
    }
    with open(argv[2], "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1, sort_keys=True)
        handle.write("\n")
    print(f"{len(names)} names, {len(ambiguous)} ambiguous left out")


if __name__ == "__main__":
    main(sys.argv)
