# Football jobs off the web server's event loop, and the deploy gate (29 Dec 2026)

## The freeze

The hourly football checklist job starts 600 s after boot, inside the API process. Its dry-run report
(`log_dry_run_job`) and its publish step (`publish_staged`) did all their pure-Python work on the event
loop, so no request was answered until they finished: up to four minutes on 29 Dec, with the process
restarted about every 12 minutes on 24 and 29 Dec.

Every step that walks the library now goes through `asyncio.to_thread`: the report, the publication plan,
digests, season checks, line hides, the price job's links and the sweep's line indexes. No rule, row or
switch changed. Measured on a made-up library of 130,200 cards: the longest event-loop gap fell from
61.8 s to 0.09 s (same total time). `tests/test_football_off_event_loop.py` fails if the report,
publication or price links return to the event loop.

`TCG_FOOTBALL_CHECKLIST_DRY_RUN_LOG_ENABLED` was switched off on 29 Dec as a stop-gap. It only writes log
lines; it can stay off.

## Deploys

Railway's pre-deploy used to run the full pytest suite again, on a machine whose speed varies; on 29 Dec
four deploys of a commit that GitHub had passed were cut off part-way. The live pre-deploy command now asks
GitHub for the push checks of `RAILWAY_GIT_COMMIT_SHA` and deploys only when `ci.yml` (which runs the full
suite on every push to main) succeeded, all other push checks have finished and none failed. It refuses
when it cannot read them, or after 18 minutes. `compileall`, the Stripe self-tests and the social probe
still follow it.
