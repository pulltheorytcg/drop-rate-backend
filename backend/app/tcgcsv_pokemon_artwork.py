"""Fill blank Pokémon reference pictures from the free TCGCSV catalogue export.

TCGCSV (https://tcgcsv.com) republishes TCGplayer's daily catalogue. Each
product carries an ``imageUrl`` on TCGplayer's image host. This module fills
``tcg.reference_cards.image_url`` for TCGdex Pokémon printings that have no
picture, and only when the match is exact:

* our set is mapped to one TCGCSV group through the reviewed ``SET_GROUPS``
  table below (release date + English set name, checked against the live
  groups list and our ``tcg.reference_sets`` on 14 Dec 2026). A group whose
  name or date changed, or a set whose name/date changed, is skipped;
* inside a mapped set a card matches only on an exact printed number that is
  the single candidate on *both* sides (every product, including variants and
  products without a picture, takes part in collisions). Vintage sets whose
  source products carry no number use a unique exact Pokémon name instead,
  and only where the entry says so; otherwise they stay blank (no guessing);
* the name must agree when it can be checked (English names; Japanese
  Pokémon names translated with the PokeAPI species table);
* a picture is written only into a blank row, never over an existing one,
  with ``evidence.image_reference`` provenance (scope
  REFERENCE_ONLY_NOT_APPROVED_MEDIA) and a ``tcg.reference_sync_runs``
  receipt. Images are reference art only: never approved store/listing media.

Rights: owner decision 14 Dec 2026: TCGCSV picture fill approved for Pokémon
reference pictures; flag stays the off switch. (Pictures only: the TCGCSV
Dragon Ball price adapter stays held, see docs/FREE_CATALOGUE_AUTOMATION.md.)
``TCG_TCGCSV_POKEMON_ARTWORK_ENABLED`` defaults to false and gates every
write; the dry run writes nothing. With the flag on, the daily catalogue pass
calls ``daily_fill`` (apply mode, one pass per 24 hours, at most
``MAX_VERIFICATIONS`` pictures), which skips under the operator bulk hold and
until the R2 mirror policy migration is applied, so pictures are never
hotlinked.
TCGCSV rules: custom User-Agent, at most one pass per day, far below 10,000
requests (this pass needs about 100).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import logging
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from .access_control import require_platform_admin
from .database_capacity import operator_bulk_hold_requested
from .db import user_connection
from .pokemon_japanese_names import english_pokemon_name
from .recognition_images import reference_image_bytes
from .tcgcsv_market import FreeExportClient, SourceError, build_timestamp, collection, extended

SOURCE = "TCGCSV_TCGPLAYER_CATALOGUE"
JOB = "tcgcsv_pokemon_artwork"
VERIFICATION = "TCGCSV_TCGPLAYER_EXACT_REFERENCE_IMAGE_V1"
SCOPE = "REFERENCE_ONLY_NOT_APPROVED_MEDIA"
ENABLED_FLAG = "TCG_TCGCSV_POKEMON_ARTWORK_ENABLED"
CATEGORIES = {3: "English", 85: "Japanese"}
IMAGE_HOST = "tcgplayer-cdn.tcgplayer.com"
MAX_GROUPS = 150
MAX_REQUESTS = MAX_GROUPS + 2 * len(CATEGORIES) + 2
MAX_VERIFICATIONS = 1500
MAX_IMAGE_BYTES = 2_000_000


def enabled() -> bool:
    return os.getenv(ENABLED_FLAG, "false").strip().lower() in {"1", "true", "yes"}


@dataclass(frozen=True)
class SetGroup:
    language: str
    set_id: str
    set_name: str
    set_release: str
    group_id: int | None
    group_name: str | None = None
    group_published: str | None = None
    # NUMBER: exact printed number. NUMERATOR: promo sets where the source
    # omits or replaces the total. NAME: source products have no number.
    # None: mapped and reviewed, but no defensible key exists.
    key: str | None = "NUMBER"
    promo_total: str | None = None
    note: str = ""

    @property
    def category(self):
        return 85 if self.language == "Japanese" else 3


def _jp(set_id, set_name, release, group_id, group_name, published, key="NUMBER", **extra):
    return SetGroup("Japanese", set_id, set_name, release, group_id, group_name, published, key, **extra)


def _en(set_id, set_name, release, group_id, group_name, published, key="NUMBER", **extra):
    return SetGroup("English", set_id, set_name, release, group_id, group_name, published, key, **extra)


NO_NUMBER_BAD_NAMES = ("source products carry no card number and our names for this "
                       "set are machine translations, so there is no defensible key")

# Reviewed 14 Dec 2026 against https://tcgcsv.com/tcgplayer/{3,85}/groups and
# tcg.reference_sets. Where the dates differ the English name was confirmed
# as the exact translation of our Japanese set name (noted per entry).
SET_GROUPS: tuple[SetGroup, ...] = (
    # Japanese vintage: TCGplayer lists no card numbers. Only a unique exact
    # Pokémon name inside the set is accepted (PMCG1-6 names are clean Japanese).
    _jp("PMCG1", "拡張パック", "1996-10-20", 23721, "Expansion Pack", "1996-10-20", "NAME",
        note="'Expansion Pack (No Rarity)' is a separate printing in group 23740 and is not used"),
    _jp("PMCG2", "ポケモンジャングル", "1997-03-05", 23722, "Pokemon Jungle", "1997-03-05", "NAME"),
    _jp("PMCG3", "化石の秘密", "1997-06-21", 23723, "Mystery of the Fossils", "1997-06-21", "NAME"),
    _jp("PMCG4", "ロケット団", "1997-11-21", 23724, "Rocket Gang", "1997-11-21", "NAME"),
    _jp("PMCG5", "リーダーズスタジアム", "1998-10-24", 23725, "Leaders' Stadium", "1998-10-24", "NAME"),
    _jp("PMCG6", "闇からの挑戦", "1999-06-25", 23726, "Challenge from the Darkness", "1998-06-25", "NAME",
        note="TCGplayer dates it 1998; name is the exact translation"),
    _jp("neo1", "金、銀、新世界へ...", "2000-02-04", 23727, "Gold, Silver, to a New World...", "2000-02-04", None, note=NO_NUMBER_BAD_NAMES),
    _jp("neo2", "遺跡をこえて...", "2000-07-07", 23728, "Crossing the Ruins...", "2000-07-07", None, note=NO_NUMBER_BAD_NAMES),
    _jp("neo3", "めざめる伝説", "2000-11-23", 23720, "Awakening Legends", "2000-11-23", None, note=NO_NUMBER_BAD_NAMES),
    _jp("neo4", "闇、そして光へ...", "2001-04-20", 23729, "Darkness, and to Light...", "2001-04-20", None, note=NO_NUMBER_BAD_NAMES),
    _jp("VS1", "ポケモンカード★VS", "2001-07-19", 24180, "Pokemon VS", "2001-08-19",
        note="TCGplayer dates it a month later; name is the exact translation"),
    _jp("web1", "ポケモンカード★web", "2001-10-20", 24141, "Pokemon Web", "2001-10-20"),
    _jp("E1", "基本拡張パック", "2001-12-01", 23730, "Base Expansion Pack", "2001-12-01"),
    _jp("E2", "地図にない町", "2002-03-08", 23731, "The Town on No Map", "2002-03-08"),
    _jp("E3", "海からの風", "2002-05-24", 23732, "Wind from the Sea", "2002-05-24"),
    _jp("E4", "裂けた大地", "2002-08-23", 23733, "Split Earth", "2002-08-23"),
    _jp("E5", "神秘なる山", "2002-10-04", 23734, "Mysterious Mountains", "2002-10-04"),
    _jp("ADV1", "拡張パック", "2003-01-31", 24129, "ADV Expansion Pack", "2003-01-31"),
    _jp("PCG1", "伝説の飛翔", "2004-04-09", 24117, "Flight of Legends", "2004-04-09"),
    _jp("PCG2", "蒼空の激突", "2004-07-01", 24114, "Clash of the Blue Sky", "2004-07-01"),
    _jp("PCG3", "ロケット団の逆襲", "2004-10-15", 24135, "Rocket Gang Strikes Back", "2004-11-19",
        note="dates differ; name is the exact translation"),
    _jp("PCG4", "金の空、銀の海", "2005-04-08", 24103, "Golden Sky, Silvery Ocean", "2005-04-08"),
    _jp("PCG5", "まぼろしの森", "2005-06-30", 24101, "Mirage Forest", "2005-06-30"),
    _jp("PCG6", "ホロンの研究塔", "2005-10-28", 24085, "Holon Research Tower", "2005-10-28"),
    _jp("PCG7", "ホロンの幻影", "2006-01-27", 24084, "Holon Phantom", "2006-01-27"),
    _jp("PCG8", "きせきの結晶", "2006-03-10", 24099, "Miracle Crystal", "2006-03-10"),
    _jp("PCG9", "さいはての攻防", "2006-06-29", 24090, "Offense and Defense of the Furthest Ends", "2006-06-29"),
    _jp("BW8a", "ラセンフォース", "2012-12-14", 23904, "BW8: Spiral Force", "2012-12-14"),
    # Japanese Sun & Moon onward: TCGplayer abbreviation equals our set code
    # ("SM4+" for our "SM4p"), same release date unless noted.
    _jp("SM1S", "コレクションサン", "2016-12-09", 23675, "SM1S: Collection Sun", "2016-12-09"),
    _jp("SM1M", "コレクションムーン", "2016-12-09", 23676, "SM1M: Collection Moon", "2016-12-09"),
    _jp("SM2K", "キミを待つ島々", "2017-03-17", 23677, "SM2K: Islands Await You", "2017-03-17"),
    _jp("SM2L", "アローラの月光", "2017-03-17", 23678, "SM2L: Alolan Moonlight", "2017-03-17"),
    _jp("SM2p", "新たなる試練の向こう", "2017-04-21", 23693, "SM2+: Facing a New Trial", "2017-04-21"),
    _jp("SM3H", "闘う虹を見たか", "2017-06-16", 23679, "SM3H: To Have Seen the Battle Rainbow", "2017-06-16"),
    _jp("SM3N", "光を喰らう闇", "2017-06-16", 23680, "SM3N: Darkness that Consumes Light", "2017-06-16"),
    _jp("SM3p", "ひかる伝説", "2017-07-15", 23694, "SM3+: Shining Legends", "2017-07-15"),
    _jp("SM4A", "超次元の暴獣", "2017-09-15", 23682, "SM4A: Ultradimensional Beasts", "2017-09-15"),
    _jp("SM4S", "覚醒の勇者", "2017-09-15", 23681, "SM4S: Awakened Heroes", "2017-09-15"),
    _jp("SM4p", "GXバトルブースト", "2017-10-20", 23707, "SM4+: GX Battle Boost", "2017-10-20"),
    _jp("SM5S", "ウルトラサン", "2017-12-08", 23683, "SM5S: Ultra Sun", "2017-12-08"),
    _jp("SM5M", "ウルトラムーン", "2017-12-08", 23684, "SM5M: Ultra Moon", "2017-12-08"),
    _jp("SM5p", "ウルトラフォース", "2018-01-19", 23695, "SM5+: Ultra Force", "2018-01-19"),
    _jp("SM6", "禁断の光", "2018-03-02", 23685, "SM6: Forbidden Light", "2018-03-02"),
    _jp("SM6a", "ドラゴンストーム", "2018-04-06", 23696, "SM6a: Dragon Storm", "2018-04-06"),
    _jp("SM6b", "チャンピオンロード", "2018-05-30", 23697, "SM6b: Champion Road", "2018-05-30"),
    _jp("SM7", "裂空のカリスマ", "2018-06-01", 23686, "SM7: Sky-Splitting Charisma", "2018-06-01"),
    _jp("SM7a", "迅雷スパーク", "2018-08-03", 23698, "SM7a: Thunderclap Spark", "2018-07-06",
        note="dates differ; code and name agree"),
    _jp("SM7b", "フェアリーライズ", "2018-08-03", 23699, "SM7b: Fairy Rise", "2018-08-03"),
    _jp("SM8", "超爆インパクト", "2018-09-07", 23687, "SM8: Super-Burst Impact", "2018-09-07"),
    _jp("SM8a", "ダークオーダー", "2018-10-05", 23700, "SM8a: Dark Order", "2018-10-05"),
    _jp("SM8b", "GXウルトラシャイニー", "2018-10-05", 23708, "SM8b: GX Ultra Shiny", "2018-11-02",
        note="dates differ; code and name agree"),
    _jp("SM9", "タッグボルト", "2018-12-07", 23688, "SM9: Tag Bolt", "2018-12-07"),
    _jp("SM9a", "ナイトユニゾン", "2019-01-11", 23701, "SM9a: Night Unison", "2019-01-11"),
    _jp("SM9b", "フルメタルウォール", "2019-02-01", 23702, "SM9b: Full Metal Wall", "2019-02-01"),
    _jp("SM10", "ダブルブレイズ", "2019-03-01", 23689, "SM10: Double Blaze", "2019-03-01"),
    _jp("SM10a", "ジージーエンド", "2019-04-05", 23703, "SM10a: GG End", "2019-04-05"),
    _jp("SM10b", "スカイレジェンド", "2019-04-26", 23704, "SM10b: Sky Legend", "2019-04-26"),
    _jp("SM11a", "リミックスバウト", "2019-07-05", 23705, "SM11a: Remix Bout", "2019-07-05"),
    _jp("SM11b", "ドリームリーグ", "2019-08-02", 23706, "SM11b: Dream League", "2019-08-02"),
    _jp("SM12", "オルタージェネシス", "2019-09-06", 23691, "SM12: Alter Genesis", "2019-09-06"),
    _jp("SM12a", "TAG TEAM GX タッグオールスターズ", "2019-10-04", 23709, "SM12a: TAG TEAM GX: Tag All Stars", "2019-10-04"),
    _jp("S5I", "一撃マスター", "2021-01-22", 23621, "S5I: Single Strike Master", "2021-01-22"),
    _jp("S5R", "連撃マスター", "2021-01-22", 23622, "S5R: Rapid Strike Master", "2021-01-22"),
    _jp("S6H", "白銀のランス", "2021-04-23", 23623, "S6H: Silver Lance", "2021-04-23"),
    _jp("S6K", "漆黒のガイスト", "2021-04-23", 23624, "S6K: Jet-Black Spirit", "2021-04-23"),
    _jp("S7D", "摩天パーフェクト", "2021-07-09", 23625, "S7D: Skyscraping Perfection", "2021-07-09"),
    _jp("S8", "フュージョンアーツ", "2021-09-24", 23627, "S8: Fusion Arts", "2021-09-24"),
    _jp("S8b", "VMAXクライマックス", "2021-12-03", 23644, "S8b: VMAX Climax", "2021-12-03"),
    _jp("S12a", "VSTARユニバース", "2022-12-02", 23645, "S12a: VSTAR Universe", "2022-12-02"),
    _jp("SV-P", "スカーレット&バイオレット プロモカード", "2022-11-29", 23779, "SV-P Promotional Cards", "2024-10-18",
        "NUMERATOR", promo_total="SV-P", note="promo group; number printed as NNN/SV-P"),
    _jp("SV11B", "ブラックボルト", "2025-06-06", 24349, "SV11B: Black Bolt", "2025-06-06"),
    _jp("SV11W", "ホワイトフレア", "2025-06-06", 24350, "SV11W: White Flare", "2025-06-06"),
    _jp("M-P", "メガ プロモカード", "2025-07-28", 24423, "M-P Promotional Cards", "2025-08-08",
        "NUMERATOR", promo_total="M-P", note="promo group; number printed as NNN/M-P"),
    _jp("MC", "スタートデッキ100 バトルコレクション", "2025-12-19", 24567, "MC: Start Deck 100 Battle Collection", "2025-12-19"),
    _jp("M6", "ストームエメラルダ", "2026-07-31", 24791, "M6: Storm Emeralda", "2026-07-31"),
    _jp("M6a", "30th CELEBRATION", "2026-09-16", 24721, "M6a: MEGA Expansion 30th Celebration", "2026-09-16"),
    _jp("MF", "30th CELEBRATION プレミアムデッキセット エーフィ・ブラッキー", "2026-09-16", 24856,
        "MF: 30th CELEBRATION Premium Deck Set Espeon & Umbreon", "2026-09-16"),
    _jp("SM1p", "サン＆ムーン", "2017-01-27", None, None, None, None,
        note="two TCGplayer groups share this release (23692 'SM1+: Sun & Moon', 23880 'sm1+')"),
    # English.
    _en("mfb", "My First Battle", "2023-09-29", 23330, "My First Battle", "2023-09-29", "NAME"),
    _en("cel25cc", "Celebrations Classic Collection", "2021-10-08", 2931, "Celebrations: Classic Collection", "2021-10-08", "NAME",
        note="source prints the original card numbers, not CC numbers"),
    _en("30th-c", "30th Classic Collection", "2026-09-16", 24837, "ME: 30th Celebration Classic Collection", "2026-09-16", "NAME",
        note="source prints the original card numbers"),
    _en("2021swsh", "McDonald's Collection 2021", "2021-02-09", 2782, "McDonald's 25th Anniversary Promos", "2021-02-09"),
    _en("2022swsh", "McDonald's Collection 2022", "2022-08-03", 3150, "McDonald's Promos 2022", "2022-08-03"),
    _en("2023sv", "McDonald's Collection 2023", "2023-08-01", 23306, "McDonald's Promos 2023", "2023-09-12",
        note="US release later than our date"),
    _en("2024sv", "McDonald's Collection 2024", "2024-12-04", 24163, "McDonald's Promos 2024", "2025-01-21",
        note="US release later than our date"),
    _en("sve", "Scarlet & Violet Energy", "2023-03-31", 24382, "SVE: Scarlet & Violet Energies", "2023-03-31",
        "NUMERATOR", note="source prints 001 without the /24 total"),
    _en("mee", "Mega Evolution Energy", "2025-09-25", 24461, "MEE: Mega Evolution Energies", "2025-09-26",
        "NUMERATOR", note="source prints 001 without the /16 total"),
    _en("svp", "SVP Black Star Promos", "2023-03-31", 22872, "SV: Scarlet & Violet Promo Cards", "2023-03-31", "NUMERATOR"),
    _en("mep", "MEP Black Star Promos", "2025-09-26", 24451, "ME: Mega Evolution Promo", "2025-09-26", "NUMERATOR"),
    _en("swshp", "SWSH Black Star Promos", "2019-11-15", 2545, "SWSH: Sword & Shield Promo Cards", "2019-11-15", "NUMERATOR"),
    _en("smp", "SM Black Star Promos", "2017-02-03", 1861, "SM Promos", "2016-12-14", "NUMERATOR"),
    _en("bwp", "BW Black Star Promos", "2011-04-26", 1407, "Black and White Promos", "2011-04-25", "NUMERATOR"),
    _en("hgssp", "HGSS Black Star Promos", "2010-02-11", 1453, "HGSS Promos", "2010-02-01", "NUMERATOR"),
    _en("pl2", "Rising Rivals", "2009-05-16", 1367, "Rising Rivals", "2009-05-16"),
    _en("xy8", "BREAKthrough", "2015-11-04", 1661, "XY - BREAKthrough", "2015-11-04"),
    _en("det1", "Detective Pikachu", "2019-03-29", 2409, "Detective Pikachu", "2019-04-05"),
    _en("exu", "Unseen Forces Unown Collection", "2005-08-22", 1398, "EX Unseen Forces", "2005-08-22",
        note="Unown letters sit inside the main Unseen Forces group"),
)

# Reviewed and deliberately left unmapped (reported by the dry run).
UNMAPPED_REASONS = {
    "tk-": "TCGplayer puts both half-decks of a trainer kit in one group; numbers collide",
    "B2a": "TCG Pocket (digital) set; no physical product",
    "B1a": "TCG Pocket (digital) set; no physical product",
    "P-A": "TCG Pocket (digital) promos; no physical product",
    "xya": "no TCGplayer group for the Yellow A alternates",
    "pop6": "TCGplayer group date is not stable (re-dated daily)",
    "miscp": "no single TCGplayer group",
}

READ_SQL = """select r.provider,r.system_code,r.language,r.provider_id,r.set_id,r.name,
 r.card_number,r.rarity,r.source_url,r.image_url,
 s.name as set_name,s.release_date::text as set_release
 from tcg.reference_cards r
 join tcg.reference_sets s using(provider,system_code,language,set_id)
 where r.provider='TCGdex' and r.system_code='POKEMON_TCG'
 and (r.language,r.set_id) in (select * from unnest($1::text[],$2::text[]))"""

WRITE_SQL = """
update tcg.reference_cards r set image_url=$7,
 evidence=coalesce(r.evidence,'{}'::jsonb) || jsonb_build_object('image_reference',$8::jsonb)
where (r.provider,r.system_code,r.language,r.provider_id)=('TCGdex','POKEMON_TCG',$1,$2)
 and r.set_id=$3 and r.name=$4 and r.card_number is not distinct from $5
 and r.source_url=$6
 and nullif(btrim(r.image_url),'') is null
returning r.provider_id
"""

PREVIOUS_SQL = """select status,started_at,report from tcg.reference_sync_runs
 where source=$1 order by started_at desc limit 1"""

# Migration 20261214220000_r2_tcgplayer_reference_images.sql adds the TCGplayer
# picture path to both mirror policies. Without it the R2 worker cannot record
# our copy and the app would relay TCGplayer on every view, so apply waits.
MIRROR_POLICY_SQL = """select count(*) from pg_policies
 where schemaname='tcg' and tablename='reference_image_mirrors'
 and policyname in ('reference_image_mirrors_insert','reference_image_mirrors_update')
 and with_check like '%tcgplayer-cdn%'"""

SKIP_RECEIPT_SQL = """insert into tcg.reference_sync_runs(source,status,finished_at,report)
 values($1,$2,now(),$3::jsonb) returning id"""

DAILY_TIMEOUT_SECONDS = 1800
log = logging.getLogger(__name__)


def tcgplayer_image_url(value, product_id=None) -> bool:
    """Strict TCGplayer product picture URL; optionally bound to one product."""
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value)
        match = re.fullmatch(r"/product/([1-9][0-9]{0,9})_(?:200w|400w|in_1000x1000)\.jpg", url.path)
        return bool(url.scheme == "https" and url.hostname == IMAGE_HOST
                    and url.netloc == IMAGE_HOST and url.port is None
                    and url.username is None and url.password is None
                    and not url.query and not url.fragment and match
                    and (product_id is None or int(match[1]) == product_id))
    except (ValueError, TypeError):
        return False


def artwork_url(product_id: int) -> str:
    # The 1000px rendition; the export itself advertises the 200px one.
    return f"https://{IMAGE_HOST}/product/{product_id}_in_1000x1000.jpg"


def number_key(value):
    """Printed number as comparable parts: 001/094 == 1/94, SWSH001 == SWSH1."""
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    if not text or len(text) > 24:
        return None
    parts = text.split("/")
    if len(parts) > 2:
        return None
    key = []
    for part in parts:
        part = part.strip()
        numbered = re.fullmatch(r"([A-Za-z]{0,6}-?)([0-9]{1,4})([A-Za-z]{0,2})", part)
        if numbered:
            key.append((numbered[1].upper(), int(numbered[2]), numbered[3].lower()))
        elif re.fullmatch(r"[A-Za-z][A-Za-z-]{0,7}|[!?]", part):
            key.append((part.upper(), None, ""))
        else:
            return None
    return tuple(key)


def name_key(value):
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    text = text.replace("♂", " m").replace("♀", " f").replace("é", "e")
    return re.sub(r"[^a-z0-9]", "", text)


def base_name(product):
    """Product name without its " - <number>" part (spelled 1/25 or 001/025)."""
    name = str(product.get("name") or "").strip()
    number = number_key(extended(product, "Number"))
    found = re.fullmatch(r"(.*?)\s+-\s+(\S+)((?:\s*[\(\[][^\)\]]*[\)\]])*)", name)
    if number and found and number_key(found[2]) == number:
        name = (found[1] + found[3]).strip()
    return name


def variant_free(name):
    """Drop trailing labels such as "(GYM)" or "[Team Plasma]"."""
    previous = None
    while previous != name:
        previous, name = name, re.sub(r"\s*[\(\[][^\)\]]*[\)\]]\s*$", "", name).strip()
    return name


def check_group(entry, groups):
    found = [g for g in groups if g.get("groupId") == entry.group_id]
    if len(found) != 1:
        return "GROUP_MISSING"
    group = found[0]
    if (group.get("categoryId") != entry.category or group.get("name") != entry.group_name
            or str(group.get("publishedOn") or "")[:10] != entry.group_published):
        return "GROUP_CHANGED"
    return None


def check_products(products, entry):
    ids = set()
    for product in products:
        pid = product.get("productId")
        if (type(pid) is not int or pid <= 0 or pid in ids
                or product.get("categoryId") != entry.category
                or product.get("groupId") != entry.group_id
                or not isinstance(product.get("name"), str)):
            raise SourceError("PRODUCT_IDENTITY_INVALID")
        ids.add(pid)
        fields = product.get("extendedData")
        if not isinstance(fields, list) or any(not isinstance(f, dict) for f in fields):
            raise SourceError("PRODUCT_FIELDS_INVALID")
        if len([f for f in fields if f.get("name") == "Number"]) > 1:
            raise SourceError("PRODUCT_NUMBER_INVALID")


def usable_picture(product):
    """Reasons a uniquely matched product still cannot supply its picture."""
    pid = product["productId"]
    if type(product.get("imageCount")) is not int or product["imageCount"] < 1:
        return "NO_SOURCE_PICTURE"
    if not tcgplayer_image_url(product.get("imageUrl"), pid):
        return "PICTURE_URL_INVALID"
    if not re.fullmatch(r"https://www[.]tcgplayer[.]com/product/" + str(pid) + r"(?:/[a-zA-Z0-9-]+)?",
                        str(product.get("url") or "")):
        return "PRODUCT_URL_INVALID"
    sale = product.get("presaleInfo")
    if isinstance(sale, dict) and sale.get("isPresale") is True:
        return "PRESALE"
    return None


def _name_agrees(ref, product):
    # The number is already unique; labels such as "(GYM)" name that print.
    source = name_key(variant_free(base_name(product)))
    if ref["language"] == "English":
        return source == name_key(ref["name"])
    english = english_pokemon_name(ref["name"])
    return english is None or source == name_key(english)


def match_set(entry, refs, products):
    """Return ``(matches, stats)``; each match is ``(ref, product, basis)``."""
    blanks = [r for r in refs if not str(r.get("image_url") or "").strip()]
    stats = defaultdict(int, blanks=len(blanks))
    matches = []
    if entry.key is None:
        stats["unmatched"] += len(blanks)
        stats["no_defensible_key"] += len(blanks)
        return matches, dict(stats)
    if entry.key == "NAME":
        def ref_key(ref):
            name = ref["name"] if ref["language"] == "English" else english_pokemon_name(ref["name"])
            return name_key(name) if name else None
        by_ref = defaultdict(list)
        for ref in refs:
            by_ref[ref_key(ref)].append(ref)
        by_product = defaultdict(list)
        for product in products:
            by_product[name_key(variant_free(base_name(product)))].append(product)
        for ref in blanks:
            key = ref_key(ref)
            candidates = by_product.get(key, []) if key else []
            if not key:
                stats["unmatched"] += 1
                stats["no_defensible_key"] += 1
            elif len(by_ref[key]) != 1 or len(candidates) > 1:
                stats["ambiguous"] += 1
            elif not candidates:
                stats["unmatched"] += 1
            elif (name_key(base_name(candidates[0])) != key
                  or not extended(candidates[0], "Rarity")):
                # Only a variant ("Pikachu (Blue Border)") or a sealed item.
                stats["ambiguous"] += 1
            elif (reason := usable_picture(candidates[0])):
                stats[reason.lower()] += 1
            else:
                matches.append((ref, candidates[0], "EXACT_SET_UNIQUE_NAME_NO_SOURCE_NUMBER"))
        stats["matched"] = len(matches)
        return matches, dict(stats)

    numerator = entry.key == "NUMERATOR"

    def index(key):
        return key[:1] if numerator else key

    by_ref, by_product = defaultdict(list), defaultdict(list)
    for ref in refs:
        key = number_key(ref.get("card_number"))
        if key:
            by_ref[index(key)].append(ref)
    for product in products:
        # Every product takes part in collisions, priced or not, pictured or not.
        key = number_key(extended(product, "Number"))
        if key:
            by_product[index(key)].append(product)
    for ref in blanks:
        key = number_key(ref.get("card_number"))
        if not key:
            stats["unmatched"] += 1
            stats["no_number"] += 1
            continue
        candidates = by_product.get(index(key), [])
        if len(by_ref[index(key)]) != 1 or len(candidates) > 1:
            stats["ambiguous"] += 1
            continue
        if not candidates:
            stats["unmatched"] += 1
            continue
        product = candidates[0]
        source = number_key(extended(product, "Number"))
        if numerator:
            total = source[1:]
            if entry.promo_total and total != ((entry.promo_total.upper(), None, ""),):
                stats["number_mismatch"] += 1
                continue
            if not entry.promo_total and len(key) == 2 and total and total != key[1:]:
                stats["number_mismatch"] += 1
                continue
        if not _name_agrees(ref, product):
            stats["name_conflict"] += 1
            continue
        if (reason := usable_picture(product)):
            stats[reason.lower()] += 1
            continue
        matches.append((ref, product, "EXACT_SET_NUMBER_UNIQUE_SOURCE_PRODUCT"))
    stats["matched"] = len(matches)
    return matches, dict(stats)


def _validate_mapping():
    groups = [e.group_id for e in SET_GROUPS if e.group_id]
    sets = [(e.language, e.set_id) for e in SET_GROUPS]
    if len(groups) != len(set(groups)) or len(sets) != len(set(sets)):
        raise RuntimeError("TCGCSV Pokémon mapping must be one set to one group")


_validate_mapping()


def plan(refs, groups_by_category, products_by_group, *, entries=SET_GROUPS):
    """Pure matching over already-fetched data; returns (matches, per-set report)."""
    by_set = defaultdict(list)
    for ref in refs:
        by_set[(ref["language"], ref["set_id"])].append(ref)
    all_matches, report = [], {}
    for entry in entries:
        refs_here = by_set.get((entry.language, entry.set_id), [])
        blanks = sum(1 for r in refs_here if not str(r.get("image_url") or "").strip())
        row = {"language": entry.language, "group_id": entry.group_id, "blanks": blanks,
               "matched": 0, "ambiguous": 0, "unmatched": 0}
        report[f"{entry.language}:{entry.set_id}"] = row
        if not blanks:
            continue
        if entry.group_id is None or entry.key is None:
            row.update(unmatched=blanks, no_defensible_key=blanks, reason=entry.note)
            continue
        if any(r.get("set_name") != entry.set_name or str(r.get("set_release") or "")[:10] != entry.set_release
               for r in refs_here):
            row.update(unmatched=blanks, reason="REFERENCE_SET_CHANGED")
            continue
        reason = check_group(entry, groups_by_category.get(entry.category, []))
        if reason:
            row.update(unmatched=blanks, reason=reason)
            continue
        products = products_by_group.get(entry.group_id)
        if products is None:
            row.update(unmatched=blanks, reason="PRODUCTS_NOT_FETCHED")
            continue
        check_products(products, entry)
        matches, stats = match_set(entry, refs_here, products)
        row.update(stats)
        if entry.note and not matches:
            row["reason"] = entry.note
        all_matches.extend((entry, *match) for match in matches)
    return all_matches, report


def evidence_for(entry, ref, product, basis, *, url, source_build, fetched_at, sha256):
    return {
        "verification": VERIFICATION, "scope": SCOPE, "source": SOURCE,
        "provider": "TCGplayer via TCGCSV", "image_url": url,
        "source_url": f"https://tcgcsv.com/tcgplayer/{entry.category}/{entry.group_id}/products",
        "source_product_url": product.get("url"), "product_id": product["productId"],
        "group_id": entry.group_id, "category_id": entry.category,
        "source_group_name": entry.group_name, "source_product_name": product.get("name"),
        "source_number": extended(product, "Number"), "match_basis": basis,
        "reference_source_url": ref["source_url"],
        "reference_identity": {k: ref.get(k) for k in ("provider_id", "name", "set_id", "set_name",
                                                        "card_number", "rarity", "language")},
        "source_build": source_build, "fetched_at": fetched_at, "content_sha256": sha256,
    }


async def fetch_export(client, entries, *, now):
    """One pass: build stamp, groups per category, products per mapped group."""
    observed = build_timestamp(await client.get("last-updated.txt", timestamp=True), now)
    groups = {}
    for category in sorted({e.category for e in entries if e.group_id}):
        groups[category] = collection(await client.get(f"tcgplayer/{category}/groups"))
    products = {}
    targets = [e for e in entries if e.group_id and e.key and check_group(e, groups.get(e.category, [])) is None]
    if len(targets) > MAX_GROUPS:
        raise SourceError("GROUP_BUDGET_EXCEEDED")
    for entry in targets:
        products[entry.group_id] = collection(
            await client.get(f"tcgplayer/{entry.category}/{entry.group_id}/products"))
    if build_timestamp(await client.get("last-updated.txt", timestamp=True), now) != observed:
        raise SourceError("SOURCE_BUILD_CHANGED")
    return observed, groups, products


def export_client(http):
    return FreeExportClient(http, categories=tuple(CATEGORIES), max_requests=MAX_REQUESTS,
                            resources=("products",))


def summary_rows(report):
    """Per-set lines for the dry-run table."""
    lines = []
    for key, row in sorted(report.items(), key=lambda item: (item[1]["language"], -item[1]["blanks"], item[0])):
        if not row["blanks"]:
            continue
        lines.append(f"{key:<22} blanks={row['blanks']:<4} matched={row.get('matched', 0):<4} "
                     f"ambiguous={row.get('ambiguous', 0):<4} unmatched={row.get('unmatched', 0):<4} "
                     + " ".join(f"{k}={v}" for k, v in sorted(row.items())
                                if k not in {"language", "group_id", "blanks", "matched", "ambiguous", "unmatched", "reason"} and v)
                     + (f"  [{row['reason']}]" if row.get("reason") else ""))
    return lines


async def run(pool, actor, *, apply=False, http_client=None, limit=MAX_VERIFICATIONS, entries=SET_GROUPS):
    """Dry run by default (reads only). ``apply`` needs the enabled flag.

    Apply records a RUNNING receipt before its first request and refuses to
    run again within 24 hours of the previous receipt (one pass a day).
    """
    if apply and not enabled():
        raise RuntimeError(f"{ENABLED_FLAG} is not enabled")
    if type(limit) is not int or not 0 <= limit <= MAX_VERIFICATIONS:
        raise ValueError("invalid verification limit")
    now = datetime.now(timezone.utc)
    report = {"source": SOURCE, "dry_run": not apply, "requests": 0, "matched": 0,
              "verified": 0, "written": 0, "provider_failures": 0, "by_set": {}}
    run_id = None
    async with user_connection(pool, actor, str(uuid4())) as connection:
        await require_platform_admin(connection)
        previous = await connection.fetchrow(PREVIOUS_SQL, JOB)
        if previous and previous["started_at"] > now - timedelta(hours=24):
            report["previous_run_within_24h"] = True
            if apply:
                report["reason"] = "DAILY_LIMIT"
                return report
        if apply and await connection.fetchval(MIRROR_POLICY_SQL) != 2:
            report.update(reason="MIRROR_POLICY_MIGRATION_MISSING", status="INCOMPLETE")
            # A receipt, so the 24-hour guard spaces out the retries.
            await connection.fetchval(SKIP_RECEIPT_SQL, JOB, "INCOMPLETE", json.dumps(report))
            return report
        mapped = [e for e in entries if e.group_id]
        refs = [dict(r) for r in await connection.fetch(
            READ_SQL, [e.language for e in entries], [e.set_id for e in entries])]
        if apply:
            run_id = await connection.fetchval(
                "insert into tcg.reference_sync_runs(source,status) values($1,'RUNNING') returning id", JOB)
            report["import_run_id"] = str(run_id)
    status = "INCOMPLETE"
    owns_http = http_client is None
    client = None
    try:
        http_client = http_client or httpx.AsyncClient(timeout=30, follow_redirects=False)
        client = export_client(http_client)
        observed, groups, products = await fetch_export(client, mapped, now=now)
        report["source_build"] = observed.isoformat()
        matches, report["by_set"] = plan(refs, groups, products, entries=entries)
        report["matched"] = len(matches)
        report["blanks"] = sum(r["blanks"] for r in report["by_set"].values())
        selected = sorted(matches, key=lambda m: (m[1]["language"], m[1]["provider_id"]))[:limit]
        semaphore = asyncio.Semaphore(4)
        fetched_at = datetime.now(timezone.utc).isoformat()

        async def verify(match):
            entry, ref, product, basis = match
            url = artwork_url(product["productId"])
            async with semaphore:
                payload = await reference_image_bytes(url, max_bytes=MAX_IMAGE_BYTES, timeout_seconds=12)
            if payload is None:
                return None
            evidence = evidence_for(entry, ref, product, basis, url=url, source_build=report["source_build"],
                                    fetched_at=fetched_at, sha256=hashlib.sha256(payload.data).hexdigest())
            return (ref["language"], ref["provider_id"], ref["set_id"], ref["name"], ref.get("card_number"),
                    ref["source_url"], url, json.dumps(evidence, ensure_ascii=False))

        if apply:
            rows = [row for row in await asyncio.gather(*(verify(m) for m in selected)) if row]
            report["verified"] = len(rows)
            for start in range(0, len(rows), 100):
                async with user_connection(pool, actor, str(uuid4())) as connection:
                    await require_platform_admin(connection)
                    for row in rows[start:start + 100]:
                        report["written"] += bool(await connection.fetchval(WRITE_SQL, *row))
        status = "COMPLETE"
    except asyncio.CancelledError:
        report.update(reason="INTERRUPTED", provider_failures=1)
        raise
    except Exception as exc:
        report.update(reason=str(exc) if isinstance(exc, SourceError) else type(exc).__name__,
                      provider_failures=1)
    finally:
        if client:
            report.update(requests=client.requests, downloaded_bytes=client.bytes)
        if owns_http and http_client:
            await http_client.aclose()
        if run_id is not None:
            async with user_connection(pool, actor, str(uuid4())) as connection:
                await connection.execute("""update tcg.reference_sync_runs set status=$2,finished_at=now(),
                    sets_loaded=$3,cards_loaded=$4,report=$5::jsonb where id=$1""",
                    run_id, status, sum(1 for r in report["by_set"].values() if r.get("matched")),
                    report["written"], json.dumps(report, ensure_ascii=False))
    report["status"] = status
    return report


async def daily_fill(pool, actor):
    """Daily catalogue-pass hook. Does nothing with the flag off; never raises
    (except cancellation), so the rest of the daily pass always carries on."""
    if not enabled():
        return None
    try:
        if operator_bulk_hold_requested():
            log.warning("TCGCSV_POKEMON_ARTWORK_SKIPPED reason=OPERATOR_BULK_HOLD")
            return {"reason": "OPERATOR_BULK_HOLD", "written": 0}
        report = await asyncio.wait_for(run(pool, actor, apply=True, limit=MAX_VERIFICATIONS),
                                        timeout=DAILY_TIMEOUT_SECONDS)
        log.warning("TCGCSV_POKEMON_ARTWORK %s", json.dumps(
            {k: report.get(k) for k in ("status", "reason", "matched", "verified", "written", "requests")},
            sort_keys=True))
        return report
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        reason = "TIMEOUT" if isinstance(exc, asyncio.TimeoutError) else type(exc).__name__
        log.error("TCGCSV_POKEMON_ARTWORK_FAILED reason=%s", reason)
        try:
            # run() closes its own receipt once started; this records a
            # failure that happened before it could (or a timeout).
            async with user_connection(pool, actor, str(uuid4())) as connection:
                await connection.fetchval(SKIP_RECEIPT_SQL, JOB, "FAILED",
                                          json.dumps({"reason": reason, "source": SOURCE}))
        except asyncio.CancelledError:
            raise
        except Exception as receipt_exc:
            log.error("TCGCSV_POKEMON_ARTWORK_RECEIPT_FAILED %s", type(receipt_exc).__name__)
        return {"reason": reason, "written": 0}
