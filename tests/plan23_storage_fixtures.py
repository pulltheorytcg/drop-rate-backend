"""Local storage-file catalogue fixtures for plan 23 WP-S tests (no network)."""
from __future__ import annotations

import hashlib

from app import r2_first_catalogue as codec

MAGIC = {"provider": "mtgjson", "system_code": "MAGIC_THE_GATHERING", "language": "English"}
YUGIOH = {"provider": "ygoprodeck", "system_code": "YUGIOH", "language": "English"}
LORCANA = {"provider": "lorcast", "system_code": "DISNEY_LORCANA", "language": "English"}
SCRYFALL = {"bolt-mh2": "11111111-1111-4111-8111-111111111111",
            "bolt-2x2": "22222222-2222-4222-8222-222222222222",
            "other-mh2": "33333333-3333-4333-8333-333333333333"}


class LocalObjects:
    def __init__(self):
        self.objects = {}

    def put_verified_reference_snapshot(self, raw):
        digest = hashlib.sha256(raw).hexdigest()
        self.objects[digest] = raw
        return {"sha256": digest, "verified": True}

    def read_verified_reference_snapshot(self, digest):
        return self.objects[digest]


def magic_rows(uuid, name, set_id, set_name, number, finishes, *, rarity="uncommon", scryfall=None,
               release_date="2021-06-18"):
    rows = []
    for finish in finishes:
        row = {**MAGIC, "provider_id": f"mtgjson:{uuid}:{finish}", "product_type": "CARD", "name": name,
               "set_id": set_id, "set_name": set_name, "card_number": number, "rarity": rarity,
               "finish": finish, "release_date": release_date,
               "source_url": "https://mtgjson.com/api/v5/AllPrintings.json", "details": {}}
        if scryfall:
            row["details"]["scryfall_id"] = scryfall
        rows.append(row)
    return rows


def magic_catalogue():
    """Near-miss neighbours of Lightning Bolt, MH2 #401 (CLAUDE.md §9)."""
    return [
        # The right printing: three finishes of one card.
        *magic_rows("bolt-mh2", "Lightning Bolt", "MH2", "Modern Horizons 2", "401",
                    ["nonfoil", "foil", "etched"], scryfall=SCRYFALL["bolt-mh2"]),
        # Same name, different set (and a different number).
        *magic_rows("bolt-2x2", "Lightning Bolt", "2X2", "Double Masters 2022", "117",
                    ["nonfoil", "foil"], scryfall=SCRYFALL["bolt-2x2"], release_date="2022-07-08"),
        # Same number, different set (and a different card).
        *magic_rows("other-401", "Counterspell", "2X2", "Double Masters 2022", "401",
                    ["foil"], release_date="2022-07-08"),
        # A different card in the right set, with a single finish.
        *magic_rows("other-mh2", "Thraben Watcher", "MH2", "Modern Horizons 2", "45",
                    ["nonfoil"], scryfall=SCRYFALL["other-mh2"]),
        # Not released yet: never offered.
        *magic_rows("future", "Lightning Bolt", "FUT", "Future Set", "401", ["nonfoil"],
                    release_date="2099-01-01"),
    ]


def yugioh_rows():
    base = {**YUGIOH, "product_type": "CARD", "finish": None, "release_date": "2002-03-08",
            "source_url": "https://db.ygoprodeck.com/api/v7/cardinfo.php"}
    return [
        {**base, "provider_id": "ygoprodeck:blue-eyes-lob", "name": "Blue-Eyes White Dragon",
         "set_id": "LOB", "set_name": "Legend of Blue Eyes White Dragon", "card_number": "LOB-EN001",
         "rarity": "Ultra Rare"},
        {**base, "provider_id": "ygoprodeck:blue-eyes-sdk", "name": "Blue-Eyes White Dragon",
         "set_id": "SDK", "set_name": "Starter Deck: Kaiba", "card_number": "SDK-001", "rarity": "Ultra Rare"},
    ]


def lorcana_rows():
    return [{**LORCANA, "provider_id": "lorcast:crd_elsa", "product_type": "CARD",
             "name": "Elsa - Snow Queen", "set_id": "1", "set_name": "The First Chapter",
             "card_number": "41", "rarity": "Uncommon", "finish": None, "release_date": "2023-08-18",
             "source_url": "https://api.lorcast.com/v0/sets/set_1/cards"}]


async def build(rows, scope, store=None):
    store = store or LocalObjects()
    prepared = codec.prepare_catalogue(
        rows, **scope, source_url=rows[0]["source_url"], source_revision="fixture:plan23",
        permission_ref="https://example.com/permission")
    manifest = await codec.upload_and_verify(prepared, store)
    return await codec.load_catalogue(manifest, store)


def publication(snapshot):
    manifest = snapshot.manifest
    return {**{key: manifest[key] for key in ("provider", "system_code", "language", "source_url",
               "source_revision", "permission_ref", "record_count", "raw_bytes")},
            "manifest_sha256": snapshot.manifest_digest, "set_count": len(snapshot.sets()),
            "released_record_count": snapshot.record_count, "active": True, "generation": 1}
