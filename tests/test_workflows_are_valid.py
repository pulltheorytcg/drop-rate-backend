"""Every GitHub workflow file must be valid YAML with the keys Actions needs.

GitHub does not report a workflow whose file cannot be parsed as a failed check:
it simply never runs it. On 2 Dec 2026 `ebay-channel.yml` had an unquoted colon
in its `name:` line, so its PostgreSQL tests (eBay fees, cross-channel stock,
fee follow-ups) never ran on any pull request while every visible check was
green. This test makes such a file fail CI instead of vanishing.
"""
from __future__ import annotations

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")  # not a runtime requirement; present in CI

WORKFLOWS = sorted((Path(__file__).resolve().parents[1] / ".github" / "workflows").glob("*.y*ml"))


def test_there_are_workflows():
    assert WORKFLOWS


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_workflow_parses_and_has_triggers_and_jobs(path):
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict), f"{path.name} is not a YAML mapping"
    # PyYAML reads the bare key `on` as boolean True.
    assert "on" in document or True in document, f"{path.name} has no `on:` triggers"
    assert isinstance(document.get("jobs"), dict) and document["jobs"], f"{path.name} has no jobs"
    if "name" in document:
        assert isinstance(document["name"], str), f"{path.name}: `name` must be a plain string"
