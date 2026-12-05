"""The gate rehearsal against a real PostgreSQL (5 Dec 2026).

Replays the failure that started it: the event-label fill as first written inserted a source the
table's check constraint refuses. The rehearsal must report that statement with the constraint and
no row data, keep nothing, refuse to run while a catalogue job is RUNNING, and let a good fill pass
(rolled back). Needs GATE_REHEARSAL_TEST_DSN (a disposable database).
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
DSN = os.environ["GATE_REHEARSAL_TEST_DSN"]

SCHEMA = """
drop schema if exists tcg cascade;
drop schema if exists supabase_migrations cascade;
create schema tcg;
create schema supabase_migrations;
create table supabase_migrations.schema_migrations (version text primary key);
insert into supabase_migrations.schema_migrations values ('20261205170000');
create table tcg.catalogue_job_runs (job text not null, status text not null, started_at timestamptz not null,
  finished_at timestamptz);
create table tcg.reference_cards (provider text, system_code text, language text, provider_id text);
insert into tcg.reference_cards values ('Punk Records', 'ONE_PIECE_CARD_GAME', 'English', 'EB01-003_p4');
create table tcg.reference_card_event_labels (
  provider text not null, system_code text not null, language text not null, provider_id text not null,
  event_role text not null, label text not null,
  source text not null check (source in ('OFFICIAL_PICTURE_OCR','FOUNDER')),
  primary key (provider, system_code, language, provider_id));
"""


def fill(source: str) -> str:
    return f"""-- Fill (secret-looking row text must never be printed: SECRET-ROW-TEXT)
begin;
insert into tcg.reference_card_event_labels (provider, system_code, language, provider_id, event_role, label, source)
select r.provider, r.system_code, r.language, r.provider_id, 'CHAMPION', 'SECRET-ROW-TEXT', '{source}'
from tcg.reference_cards r;
commit;
"""


def run(folder: Path, mode: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(ROOT / "scripts/rehearse_pending_migrations.py"), str(folder),
                           "--mode", mode], env={**os.environ, "SUPABASE_POOLER_URL": DSN},
                          capture_output=True, text=True, timeout=240)


async def main() -> None:
    connection = await asyncpg.connect(DSN)
    try:
        await connection.execute(SCHEMA)
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "20261205170000_reference_card_event_labels.sql").write_text("select 1;\n")
            bad = folder / "20261205190000_reference_event_labels_fill_ocr_dry_run.sql"

            bad.write_text(fill("ocr_dry_run_20261205"))
            for mode in ("dry-run", "apply"):
                failed = run(folder, mode)
                assert failed.returncode == 1, failed.stdout + failed.stderr
                assert "REHEARSAL_FAILED 20261205190000_reference_event_labels_fill_ocr_dry_run.sql statement 2" \
                    in failed.stdout, failed.stdout
                assert "reference_card_event_labels_source_check" in failed.stdout, failed.stdout
                assert "SECRET-ROW-TEXT" not in failed.stdout + failed.stderr
            assert await connection.fetchval("select count(*) from tcg.reference_card_event_labels") == 0

            bad.write_text(fill("OFFICIAL_PICTURE_OCR"))
            passed = run(folder, "apply")
            assert passed.returncode == 0 and "REHEARSAL_OK 1 pending file(s), 1 statement(s)" in passed.stdout, \
                passed.stdout + passed.stderr
            assert await connection.fetchval("select count(*) from tcg.reference_card_event_labels") == 0

            await connection.execute(
                "insert into tcg.catalogue_job_runs values ('REFERENCE_PRICES', 'RUNNING', now() - interval '5 minutes', null)")
            skipped_dry, skipped_apply = run(folder, "dry-run"), run(folder, "apply")
            assert skipped_dry.returncode == 0 and "REHEARSAL_SKIPPED a catalogue job is RUNNING: REFERENCE_PRICES" \
                in skipped_dry.stdout, skipped_dry.stdout
            assert skipped_apply.returncode == 2 and "Apply refused" in skipped_apply.stdout, skipped_apply.stdout

            # A RUNNING row older than 12 hours is a crashed run, not a running job.
            await connection.execute("update tcg.catalogue_job_runs set started_at = now() - interval '13 hours'")
            assert run(folder, "apply").returncode == 0

            # A statement that cannot run inside a transaction is refused before anything runs.
            bad.write_text("create index concurrently x on tcg.reference_cards (provider);\n")
            refused = run(folder, "dry-run")
            assert refused.returncode == 1 and "cannot run inside a transaction" in refused.stdout, refused.stdout
    finally:
        await connection.close()
    print("PASS: gate rehearsal replays the 5 Dec fill failure without row data, keeps nothing, passes a good "
          "fill, skips during a RUNNING catalogue job (apply refused) and refuses CONCURRENTLY.")


if __name__ == "__main__":
    asyncio.run(main())
