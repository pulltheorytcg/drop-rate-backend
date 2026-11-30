"""Engine logic tests: no model, no pictures, no network, no database.

Run from the repository root:
    python -m pytest tools/live_check/engine/tests -q -p no:cacheprovider
(Outside tests/ on purpose, so they never trigger an API redeploy.)
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # tools/live_check, so "import engine" works
