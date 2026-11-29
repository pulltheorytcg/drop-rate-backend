"""Plan 16 account fixes (29 Nov 2026): founder and seller account set-up.

1. A login with no Drop Rate account is sent to finish setting up as a seller.
2. One founder test everywhere (access_control.is_founder / business_allowed).
3. Founder invites are retired (they produced founders who could not sign in).
4. Seller payouts are automatic; the payout schedule is founders-only.
5. The unreachable /api/v1/marketplace routes are removed.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.access_control import is_founder

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
STATIC = APP / "static"


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@pytest.mark.parametrize("access,expected", [
    ({"access_role": "PLATFORM_ADMIN", "owner_type": "FOUNDER", "business_allowed": True}, True),
    ({"access_role": "PLATFORM_ADMIN", "owner_type": "FOUNDER"}, False),  # no roster-backed flag
    ({"access_role": "PLATFORM_ADMIN", "owner_type": "CONSIGNOR", "business_allowed": False}, False),
    ({"access_role": "OWNER", "owner_type": "FOUNDER", "business_allowed": False}, False),
    ({"access_role": "OWNER", "owner_type": "CONSIGNOR", "business_allowed": "true"}, False),  # must be True
    ({}, False),
])
def test_one_founder_test(access, expected):
    assert is_founder(access) is expected


def test_no_hand_rolled_founder_checks_left_in_python():
    pattern = re.compile(r'owner_type"\)\s*==\s*"FOUNDER"\s+and\s+access\.get\("access_role"\)')
    offenders = [p.name for p in APP.glob("*.py") if pattern.search(read(p))]
    assert offenders == []
    for name in ("quick_sell.py", "owner_inventory.py", "condition_review.py"):
        assert "is_founder(" in read(APP / name), name
    # Actor lookups that pick "the founder running this job" require the roster too.
    for name in ("auto_payouts.py", "shopify_pipeline.py", "shopify_catalogue_bootstrap.py"):
        assert "tcg.is_platform_admin()" in read(APP / name), name


def test_screens_use_the_same_founder_test_as_the_server():
    quick_sell = read(STATIC / "owner-quick-sell.js")
    assert "state?.access?.business_allowed === true" in quick_sell
    assert "profile?.owner_type" not in quick_sell


def test_login_without_account_goes_to_finish_setup_not_session_expired():
    app = read(STATIC / "app.js")
    portal = read(STATIC / "owner-portal.js")
    join = read(STATIC / "owner-join.js")
    target = 'window.location.replace("/owner/join?finish=1")'
    assert target in app and target in portal
    # The redirect runs before the generic 401/403 "session expired" handling.
    assert app.index(target) < app.index("const expired = error.sessionExpired")
    assert portal.count("if (finishSetupInstead(error)) return;") == 3
    assert 'get("finish") === "1" && !state.token' in join
    assert "window.PullTheoryHubSession.read()" in join
    # Finishing reuses the normal self-registration (agreement still required).
    assert '"/api/v1/owner-self-register"' in join


def test_agreement_is_asked_again_on_another_device_instead_of_failing():
    join = read(STATIC / "owner-join.js")
    assert "Please return to the invitation and confirm the seller onboarding acknowledgement." not in join
    block = join[join.index("async function finishAuthenticatedOnboarding"):]
    block = block[:block.index("\n}\n")]
    assert "requestSocialDisplayName(" in block and "true," in block


def test_founder_invites_fail_closed():
    source = read(APP / "founder_onboarding.py")
    assert source.count("raise _retired()") == 3
    assert "status_code=410" in source
    assert "tcg.redeem_founder_invite" not in source and "tcg.create_founder_invite" not in source


def test_seller_payouts_are_automatic_everywhere():
    preferences = read(APP / "payout_preferences.py")
    assert 'if owner["owner_type"] == "CONSIGNOR":' in preferences
    assert "Seller payouts are automatic" in preferences
    scheduler = read(APP / "payout_scheduler.py")
    assert 'if candidate.owner_type == "CONSIGNOR":' in scheduler
    finance = read(APP / "owner_portal_finance.py")
    assert '"status": "AUTOMATIC"' in finance and '"amount_basis": "AUTOMATIC_AFTER_DELIVERY"' in finance
    html = read(STATIC / "owner.html")
    assert 'id="owner-payout-automatic"' in html and 'id="owner-payout-schedule-panel"' in html
    portal = read(STATIC / "owner-portal.js")
    assert 'byId("owner-payout-schedule-panel")?.classList.toggle("hidden", !founderAccess)' in portal
    assert 'if (status === "AUTOMATIC")' in portal


def test_dead_marketplace_routes_are_gone():
    assert not (APP / "marketplace_listings.py").exists()
    main = read(APP / "main.py")
    assert "marketplace_listings" not in main
    assert not list(STATIC.glob("*.js")) or all("/api/v1/marketplace" not in read(p) for p in STATIC.glob("*.js"))
