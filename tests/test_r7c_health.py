"""R7c live part 4 (12 Dec 2026): the founders' health card for the R7c shadow.

Counted: a shadowed scan whose latest feedback confirms our own suggestion or search, with a card and no CardSight
assist. Card-level agreement; Wilson 95% interval; the split by branch and game vote; silences; every wrong; the
gate line at lower bound >= 98%. Founder only, read only, every account through a platform-admin function."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from pathlib import Path

from app import r7c_health as h
from app.access_control import require_platform_admin_request

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = (ROOT / "database/migrations/20261219235500_r7c_shadow_health_rows.sql").read_text(encoding="utf-8")
AT = datetime(2026, 12, 13, 10, tzinfo=timezone.utc)


def row(n, by="r7c", number="OP06-007", name="Kyros", confirmed=("OP06-007", "Kyros"), outcome="CONFIRMED_TOP",
        provenance="OUR_MODEL_SUGGESTION", assist=None, game_by="number", error=None, reason=None):
    answer = {"number": number, "name": name} if by else None
    return {"run_id": f"{n:08d}-0000", "created_at": AT,
            "shadow": {"by": by, "answer": answer, "game_by": game_by if by == "r7c" else None, "game": "OP",
                       "reason": reason, "error": error, "confirmed_by": "number"},
            "feedback_outcome": outcome, "label_provenance": provenance, "assist_provider": assist,
            "confirmed_game": "One Piece", "confirmed_number": confirmed[0] if confirmed else None,
            "confirmed_name": confirmed[1] if confirmed else None}


def test_wilson_and_the_gate_line():
    assert h.wilson(93, 96) == [0.9121, 0.9893] and h.wilson(0, 0) is None
    assert [h.answered_needed(w) for w in (0, 1, 2)] == [188, 279, 360]
    assert h.wilson(188, 188)[0] >= 0.98 > h.wilson(187, 187)[0]


def test_card_level_agreement():
    assert h.same_card({"number": "OP06-7", "name": "Kyros"}, "OP06-007", "Kyros")
    assert h.same_card({"number": "020/187", "name": "Gengar"}, "20/187", "ゲンガー"), "other script: number decides"
    assert not h.same_card({"number": "OP06-012", "name": "Nami"}, "OP06-007", "Kyros")
    assert not h.same_card({"number": "OP06-007", "name": "Nami"}, "OP06-007", "Kyros")
    assert not h.same_card({"number": "136/187", "name": "Pikachu"}, "136/198", "Pikachu")
    assert h.same_card({"number": "OP06-007", "name": "Kyros"}, "OP06-007", "Kyros (Parallel)")


def test_only_confirmations_of_our_own_answers_without_cardsight_count():
    rows = [row(1), row(2, assist="cardsight"), row(3, provenance="CARDSIGHT_ACCEPTED"), row(4, outcome="REJECTED_ALL"),
            row(5, provenance=None), row(6, confirmed=None), row(7, by="today"), row(8, error="RuntimeError"),
            row(9, provenance="CARDSIGHT_CORRECTED_BY_SEARCH", outcome="CORRECTED_BY_SEARCH")]
    excluded = row(10)
    excluded["run_id"] = "56875b17-1878-44ca-999f-1856b2809202"            # the policy's known-wrong scan
    rows.append(excluded)
    out = h.report(rows)
    assert out["shadowed"] == 10 and out["shadow_errors"] == 1
    assert out["overall"]["answered"] == 2 and out["overall"]["agreed"] == 2


def test_the_report_splits_branches_game_votes_silences_and_names_every_wrong():
    rows = [row(i) for i in range(5)] + [row(10 + i, by="today") for i in range(4)]
    rows += [row(20, number="OP06-012", name="Nami", game_by="picture"),
             row(21, by=None, reason="GAME_UNCERTAIN"), row(22, by=None, reason="GAME_UNCERTAIN"),
             row(23, by=None, reason="VETO_NO_NUMBER")]
    out = h.report(rows)
    assert out["overall"] == {"answered": 10, "agreed": 9, "wrong": 1, "rate": 0.9, "wilson95": h.wilson(9, 10),
                              "meets_gate": False}
    assert out["by_branch"]["today"]["answered"] == 4 and out["by_branch"]["r7c"]["wrong"] == 1
    assert set(out["r7c_by_game_vote"]) == {"number", "picture"} and out["r7c_by_game_vote"]["picture"]["wrong"] == 1
    assert out["silent"] == {"GAME_UNCERTAIN": 2, "VETO_NO_NUMBER": 1} and out["confirmed"] == 13
    (wrong,) = out["wrongs"]
    assert wrong["run"] == "00000020" and wrong["branch"] == "r7c" and wrong["game_by"] == "picture"
    assert wrong["shadow"] == {"number": "OP06-012", "name": "Nami"} and wrong["confirmed"]["number"] == "OP06-007"
    assert out["gate"]["answered_needed_with_wrongs_so_far"] == 279 and out["gate"]["meets"] is False


def test_founder_and_test_accounts_are_counted_beside_other_sellers():
    """20 Dec 2026: every account shadowed. A shadow from before the split is a founder or test account's."""
    rows = [row(i) for i in range(3)] + [row(10 + i) for i in range(4)]
    for r in rows[3:]:
        r["shadow"]["account"] = "seller"
    rows[0]["shadow"]["account"] = "listed"
    rows[3]["shadow"]["answer"] = {"number": "OP06-012", "name": "Nami"}
    out = h.report(rows)
    assert (out["by_account"]["listed"]["answered"], out["by_account"]["listed"]["wrong"]) == (3, 0)
    assert (out["by_account"]["seller"]["answered"], out["by_account"]["seller"]["wrong"]) == (4, 1)
    assert out["overall"]["answered"] == 7, "the gate counts every account"
    assert h.report([row(1)])["by_account"]["seller"]["answered"] == 0


def test_the_gate_is_met_with_188_answered_and_none_wrong():
    out = h.report([row(i) for i in range(188)])
    assert out["overall"]["meets_gate"] and out["gate"]["meets"]
    assert not h.report([row(i) for i in range(187)])["gate"]["meets"]


def test_a_stored_shadow_as_text_is_read():
    r = row(1)
    import json
    r["shadow"] = json.dumps(r["shadow"])
    assert h.report([r])["overall"]["agreed"] == 1


def test_route_is_founder_only_read_only_and_registered():
    assert any(getattr(d, "dependency", None) is require_platform_admin_request for d in h.router.dependencies)
    assert {(r.path, tuple(r.methods)) for r in h.router.routes} == {
        ("/api/v1/founder/recognition/r7c-shadow-health", ("GET",))}
    source = (ROOT / "backend/app/r7c_health.py").read_text(encoding="utf-8")
    assert "readonly_snapshot=True" in source and "await require_platform_admin(connection)" in source
    assert "app.include_router(r7c_health_router)" in (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    html = (ROOT / "backend/app/static/owner.html").read_text(encoding="utf-8")
    assert '<script src="/assets/founder-r7c-health.js?v=' in html
    assert "founder-r7c-health.cjs" in (ROOT / "tests/ui/package.json").read_text(encoding="utf-8")


def test_the_function_is_admin_only_read_only_and_never_names_an_owner():
    sql = MIGRATION.lower()
    assert "security definer" in sql and "stable" in sql and "if not tcg.is_platform_admin() then" in sql
    assert "set search_path to 'pg_catalog'" in sql and "interval '366 days'" in sql
    assert "grant execute on function tcg.r7c_shadow_health_rows(timestamptz) to tcg_api" in sql
    assert "revoke all on function tcg.r7c_shadow_health_rows(timestamptz) from public" in sql
    body = sql[sql.index("return query"):]
    for word in ("insert", "update", "delete", "merge", "truncate"):
        assert not re.search(rf"\b{word}\b", body), word
    returns = sql[sql.index("returns table"):sql.index("language plpgsql")]
    assert "owner" not in returns and "user" not in returns
    assert "order by fb.created_at desc, fb.id desc" in sql and "limit 1" in sql, "the LATEST feedback"
    assert h.ROWS_SQL == "select * from tcg.r7c_shadow_health_rows($1)"
    for word in ("insert", "update", "delete"):
        assert not re.search(rf"\b{word}\b", h.OWN_ROWS_SQL.lower())


def test_until_the_migration_is_applied_it_falls_back_and_says_so():
    import asyncpg

    class Connection:
        def __init__(self):
            self.sqls = []

        def transaction(self):
            class Savepoint:
                async def __aenter__(self_inner):
                    return self_inner

                async def __aexit__(self_inner, *exc):
                    return False
            return Savepoint()

        async def fetch(self, sql, *args):
            self.sqls.append(sql)
            if sql == h.ROWS_SQL:
                raise asyncpg.UndefinedFunctionError("function tcg.r7c_shadow_health_rows does not exist")
            return [row(1)]
    connection = Connection()
    rows, scope = asyncio.run(h.rows_for(connection, AT))
    assert scope == "FOUNDER_ACCOUNTS_ONLY" and len(rows) == 1 and connection.sqls == [h.ROWS_SQL, h.OWN_ROWS_SQL]
