"""Label button polish (24 Dec 2026): plain refusal wording, and the labels-on mark on the owner page."""

from app.shipping_labels import MANUAL_NEXT, REASONS, label_view, reason
from app.ui_shell import mark_postage_labels

PAGE = '<html><head></head><body class="owner-portal-page"><p>x</p></body></html>'


def _failed(code):
    return {"status": "FAILED", "failure_code": code, "shopify_label_gid": None, "required_service": "ROYAL_MAIL_TRACKED",
            "id": "label-1", "carrier": None, "tracking_number": None}


def test_refusal_does_not_promise_a_label_from_drop_rate():
    for code in ("SHOPIFY_REFUSED", "SHOPIFY_LABELS_NOT_READY"):
        message, next_step = REASONS[code]
        assert "Nothing was bought" in message
        assert next_step != MANUAL_NEXT
        assert "send you the label" not in next_step


def test_store_not_ready_is_shown_as_its_own_problem_and_can_be_retried():
    view = label_view(_failed("SHOPIFY_LABELS_NOT_READY"))
    assert view["state"] == "PROBLEM" and view["can_get"] is True and view["can_print"] is False
    assert view["reason"] == reason("SHOPIFY_LABELS_NOT_READY")
    assert "Shopify" in view["reason"]["message"]


def test_terms_refusal_maps_to_the_store_not_ready_code_only():
    import inspect

    from app import shipping_labels

    source = inspect.getsource(shipping_labels)
    assert 'else "SHOPIFY_LABELS_NOT_READY" if shopify_code == "TERMS_OF_SERVICE_NOT_ACCEPTED"' in source


def test_owner_page_is_marked_only_while_labels_are_on():
    assert mark_postage_labels(PAGE, enabled=False) == PAGE
    marked = mark_postage_labels(PAGE, enabled=True)
    assert marked.count('data-postage-labels="on"') == 1
    assert marked.replace(' data-postage-labels="on"', "") == PAGE
    # An unexpected page shape is left alone rather than guessed at.
    odd = PAGE.replace("<body ", "<body  ").replace("<p>", "<body ><body ")
    assert mark_postage_labels(odd, enabled=True) == odd
