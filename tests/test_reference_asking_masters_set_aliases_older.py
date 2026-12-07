"""The twenty earlier Masters boosters and UB05 (7 Dec 2026), each checked on its Bandai category page
(https://www.dbs-cardgame.com/us-en/cardlist/?search=true&category=<set_id>, page title
"Booster Pack -<NAME>-[DBS-Bnn]"). Same rules as the eleven reviewed before."""
import pytest

from app.reference_asking_estimator import _MASTERS_SET_ALIASES
from test_reference_asking_masters_set_aliases import RELEASES as LATER, listings, masters
from test_reference_asking_estimator import estimate

OLDER = [
    ("428001", "Series 1 Booster -GALACTIC BATTLE-", "Galactic Battle", "BT1-079"),
    ("428002", "Series 2 Booster -UNION FORCE-", "Union Force", "BT2-079"),
    ("428003", "Series 3 Booster -CROSS WORLDS-", "Cross Worlds", "BT3-079"),
    ("428004", "Series 4 Booster -COLOSSAL WARFARE-", "Colossal Warfare", "BT4-079"),
    ("428005", "Series 5 Booster -MIRACULOUS REVIVAL-", "Miraculous Revival", "BT5-079"),
    ("428006", "Series 6 Booster -DESTROYER KINGS-", "Destroyer Kings", "BT6-079"),
    ("428007", "Series 7 Booster -ASSAULT OF THE SAIYANS-", "Assault of the Saiyans", "BT7-079"),
    ("428008", "Series 8 Booster -MALICIOUS MACHINATIONS-", "Malicious Machinations", "BT8-079"),
    ("428009", "Series 9 Booster -UNIVERSAL ONSLAUGHT-", "Universal Onslaught", "BT9-079"),
    ("428010", "UW01 Booster -Rise of the Unison Warrior-", "Rise of the Unison Warrior", "BT10-079"),
    ("428011", "UW02 Booster -Vermilion Bloodline-", "Vermilion Bloodline", "BT11-079"),
    ("428012", "UW03 Booster -VICIOUS REJUVENATION-", "Vicious Rejuvenation", "BT12-079"),
    ("428013", "UW04 Booster -Supreme Rivalry-", "Supreme Rivalry", "BT13-079"),
    ("428014", "UW05 Booster -Cross Spirits-", "Cross Spirits", "BT14-079"),
    ("428015", "UW06 Booster -Saiyan Showdown-", "Saiyan Showdown", "BT15-079"),
    ("428016", "UW07 Booster -Realm of the Gods-", "Realm of the Gods", "BT16-079"),
    ("428017", "UW08 Booster -ULTIMATE SQUAD-", "Ultimate Squad", "BT17-079"),
    ("428018", "Z01 Booster -DAWN OF THE Z-LEGENDS-", "Dawn of the Z-Legends", "BT18-079"),
    ("428019", "Z02 Booster -FIGHTER’S AMBITION-", "Fighter's Ambition", "BT19-079"),
    ("428020", "Z03 Booster -POWER ABSORBED-", "Power Absorbed", "BT20-079"),
    ("428032", "UB05 Booster -CHROMATIC ASCENSION-", "Chromatic Ascension", "BT32-079"),
]


def test_every_new_alias_is_registered_against_its_exact_stored_set_name():
    for set_id, canonical, alias, _ in OLDER:
        assert _MASTERS_SET_ALIASES[(set_id, canonical)] == alias
    assert len(_MASTERS_SET_ALIASES) == len(OLDER) + len(LATER)


@pytest.mark.parametrize("release", OLDER)
@pytest.mark.parametrize("location", ["aspect", "title"])
def test_the_official_short_name_now_names_the_release(release, location):
    result = estimate(listings(release, location=location), masters(release))
    assert result["status"] == "READY"
    assert result["comparables"][0]["match_proof"]["set_alternatives"] == [[release[1]], [release[2]]]


@pytest.mark.parametrize("release,other", [
    (OLDER[2], OLDER[13]),    # Cross Worlds is not Cross Spirits
    (OLDER[13], OLDER[2]),
    (OLDER[17], OLDER[18]),   # Dawn of the Z-Legends is not Fighter's Ambition
    (OLDER[20], LATER[-1]),   # Chromatic Ascension is not Impact Beyond Dimensions
    (OLDER[0], OLDER[1]),
])
def test_another_releases_short_name_still_rejects(release, other):
    result = estimate(listings(release, set_value=other[2]), masters(release))
    assert result["status"] != "READY"
    assert "SET_MISMATCH" in result["rejection_counts"]
