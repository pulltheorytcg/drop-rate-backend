"""A fixed, varied set of library rows for the Drop Rate estimate engine (19 Dec 2026).

The engine's output on these rows, computed with the code as it was before the trend input existed,
is stored in tests/fixtures/drop_rate_estimates_v1_golden.json. With the trend switch off the engine
must still produce exactly those bytes (tests/test_price_history_reader.py).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

NOW = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)


def rows() -> list[dict]:
    out = []
    base = {"provider": "Bandai Official", "system_code": "DRAGON_BALL_SUPER_MASTERS", "language": "English",
            "m_value": None, "m_at": None, "m_source": None, "m_role": None, "m_eligible": False,
            "b_value": None, "b_at": None, "b_source": None, "b_basis": None, "ebay": False}
    for s in range(4):
        for r, rarity in enumerate(("Common[C]", "Rare[R]", "", "Super Rare[SR]")):
            for i in range(14):
                pid = f"S{s}-{r}-{i:02d}" + ("_p1" if i == 13 else "")
                row = dict(base, provider_id=pid, set_id=f"S{s}", rarity=rarity)
                kind = (s * 7 + r * 3 + i) % 12
                value = 2 + ((s + 1) * (r + 2) * (i + 3)) % (40 if s < 2 else 900)
                if kind in (0, 1, 2, 3, 8, 9, 10):        # accepted, fresh
                    row.update(m_value=value, m_at=NOW - timedelta(days=1 + i % 5),
                               m_source="CARDMARKET_BULK_SINGLES" if s % 2 else "TCGDEX_CARDMARKET",
                               m_role="MIXED_LANGUAGE_REFERENCE", m_eligible=True)
                elif kind == 4:                 # stale accepted
                    row.update(m_value=value * 7, m_at=NOW - timedelta(days=8 + i), m_source="TCGDEX_CARDMARKET",
                               m_role="UK_REFERENCE", m_eligible=True)
                elif kind == 5:                 # catalogue guide
                    row.update(b_value=value * (3 if i % 2 else 60), b_at=NOW - timedelta(days=2 + i),
                               b_source="CARDMARKET_CATALOGUE",
                               b_basis="CARDTRADER_EXPLICIT_NUMBER_AND_SINGLETON_CARDMARKET_ID" if i % 3 else "NAME")
                elif kind == 6:                 # pooled guide
                    row.update(m_value=value * (1 if i % 2 else 40), m_at=NOW - timedelta(days=3),
                               m_source="CARDMARKET_BULK_SINGLES", m_role="MIXED_NON_ENGLISH_REFERENCE")
                elif kind == 7:
                    row.update(ebay=True)
                out.append(row)
    out.append(dict(out[0]))            # a duplicated printing row
    out.append({"provider": None})      # an invalid row
    return out


def dump(result: dict) -> str:
    return json.dumps(result, sort_keys=True, default=str)
