from __future__ import annotations

import asyncio
import copy
import hashlib
import html
import logging
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .access_control import require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .ebay_sell_client import (
    REQUIRED_SELLER_SCOPES,
    SELL_STORES_SCOPE,
    EbaySellApiError,
    EbaySellClient,
    exchange_authorization_code,
)
from .ebay_seller_connection import (
    shop_categories_enabled,
    encrypt_refresh_token,
    load_effective_seller_config,
    seller_client,
)
from .ownership import current_owner as _owner
from .settings import Settings, get_settings


log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/ebay/oauth", tags=["ebay-oauth"])
AUTHORIZE_URL = "https://auth.ebay.com/oauth2/authorize"
STATE_TTL_MINUTES = 10
SELLING_POLICY_MANAGEMENT = "SELLING_POLICY_MANAGEMENT"
DROP_RATE_PAYMENT_POLICY_NAME = "Drop Rate - Immediate Payment"
DROP_RATE_FULFILLMENT_POLICY_NAME = "Drop Rate - Royal Mail Tracked 48"
DROP_RATE_RETURN_POLICY_NAME = "Drop Rate - 30 Day Returns"
DROP_RATE_LOCATION_KEY = "drop-rate-london"
DROP_RATE_LOCATION_NAME = "Drop Rate London"
DROP_RATE_NOTIFICATION_DESTINATION_NAME = "Drop Rate Order Notifications"
ORDER_CONFIRMATION_TOPIC = "ORDER_CONFIRMATION"
SAVED_SELECTION_NOT_LISTED = "SAVED_SELECTION_NOT_LISTED_BY_EBAY"
# Saved column, discovery label, eBay id field, Drop Rate's own name for it.
SELLER_SELECTION_KINDS = (
    ("payment_policy_id", "payment", "paymentPolicyId", DROP_RATE_PAYMENT_POLICY_NAME),
    (
        "fulfillment_policy_id", "fulfillment", "fulfillmentPolicyId",
        DROP_RATE_FULFILLMENT_POLICY_NAME,
    ),
    ("return_policy_id", "return", "returnPolicyId", DROP_RATE_RETURN_POLICY_NAME),
    ("merchant_location_key", "locations", "merchantLocationKey", None),
)


class SellerConfigSelection(BaseModel):
    payment_policy_id: str = Field(min_length=1, max_length=128)
    fulfillment_policy_id: str = Field(min_length=1, max_length=128)
    return_policy_id: str = Field(min_length=1, max_length=128)
    merchant_location_key: str = Field(min_length=1, max_length=50)


def _oauth_missing(settings: Settings) -> list[str]:
    required = {
        "TCG_EBAY_CLIENT_ID": settings.ebay_client_id,
        "TCG_EBAY_CLIENT_SECRET": settings.ebay_client_secret,
        "TCG_EBAY_RUNAME": settings.ebay_runame,
        "TCG_EBAY_OAUTH_CALLBACK_ENDPOINT": settings.ebay_oauth_callback_endpoint,
        "TCG_EBAY_OAUTH_ENCRYPTION_KEY": settings.ebay_oauth_encryption_key,
    }
    return [name for name, value in required.items() if not value]


def _consent_scopes() -> tuple[str, ...]:
    """Scopes named on eBay's consent screen: the shop scope only when switched on."""
    if shop_categories_enabled():
        return (*REQUIRED_SELLER_SCOPES, SELL_STORES_SCOPE)
    return REQUIRED_SELLER_SCOPES


async def _verified_seller_client(settings: Settings, refresh_token: str) -> EbaySellClient:
    """A seller client whose first token eBay has issued.

    With shop categories switched on the consent asked for the shop scope, so
    the token is first requested with it. eBay answering 400 means this grant
    does not hold that scope: the required scopes alone are then requested,
    and the connection is stored without the shop scope (shop categories stay
    unavailable; listing, orders and fees are unaffected).
    """
    def build(scopes: tuple[str, ...]) -> EbaySellClient:
        return EbaySellClient(
            client_id=settings.ebay_client_id or "",
            client_secret=settings.ebay_client_secret or "",
            refresh_token=refresh_token,
            marketplace_id=settings.ebay_marketplace_id,
            scopes=scopes,
        )

    if shop_categories_enabled():
        seller = build((*REQUIRED_SELLER_SCOPES, SELL_STORES_SCOPE))
        try:
            await seller.user_access_token()
            return seller
        except EbaySellApiError as exc:
            if exc.status_code != 400:
                raise
    seller = build(REQUIRED_SELLER_SCOPES)
    await seller.user_access_token()
    return seller


def _safe_html(title: str, message: str, *, ok: bool) -> HTMLResponse:
    colour = "#15966b" if ok else "#a83a3a"
    status = 200 if ok else 400
    body = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>
body{{font-family:system-ui,-apple-system,sans-serif;background:#071b3f;color:#eef7ff;margin:0;display:grid;min-height:100vh;place-items:center}}
main{{max-width:620px;margin:24px;padding:28px;border:1px solid #23446f;border-radius:20px;background:#0d274f;box-shadow:0 20px 60px #0005}}
h1{{margin:0 0 12px;font-size:1.65rem}}p{{line-height:1.55;color:#c7d8ec}}.state{{color:{colour};font-weight:800}}
</style></head><body><main><p class="state">{'CONNECTED' if ok else 'ACTION REQUIRED'}</p>
<h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>
<p>You can close this tab and return to Drop Rate Founder HQ.</p></main></body></html>"""
    return HTMLResponse(body, status_code=status)


def _normalise_location_status(row: dict[str, Any]) -> str:
    return str(
        row.get("merchantLocationStatus")
        or row.get("locationStatus")
        or "ENABLED"
    ).upper()


def _policy_id(row: dict[str, Any], key: str) -> str:
    return str(row.get(key) or "").strip()


def _location_key(row: dict[str, Any]) -> str:
    return str(row.get("merchantLocationKey") or "").strip()


def _program_type(row: dict[str, Any]) -> str:
    return str(row.get("programType") or row.get("programTypeEnum") or "").strip()


async def _ensure_selling_policy_management(client: EbaySellClient) -> bool:
    """Ensure Inventory API business policies are enabled for this seller."""

    programs = await client.get_opted_in_programs()
    if any(_program_type(row) == SELLING_POLICY_MANAGEMENT for row in programs):
        return False
    await client.opt_in_to_program(SELLING_POLICY_MANAGEMENT)
    programs = await client.get_opted_in_programs()
    if not any(_program_type(row) == SELLING_POLICY_MANAGEMENT for row in programs):
        raise EbaySellApiError(
            "eBay did not confirm Selling Policy Management opt-in"
        )
    return True


async def _capture_option_call(
    label: str,
    call: Any,
) -> tuple[str, list[dict[str, Any]], str | None]:
    try:
        rows = await call
    except (EbaySellApiError, RuntimeError, ValueError) as exc:
        status = getattr(exc, "status_code", None)
        code = f"{label.upper()}_HTTP_{status}" if status else f"{label.upper()}_ERROR"
        return label, [], code
    return label, rows, None


async def _discover_seller_options(client: EbaySellClient) -> dict[str, Any]:
    errors: dict[str, str] = {}
    opted_in = False
    try:
        opted_in = await _ensure_selling_policy_management(client)
    except (EbaySellApiError, RuntimeError, ValueError) as exc:
        status = getattr(exc, "status_code", None)
        errors["selling_policy_management"] = (
            f"SELLING_POLICY_MANAGEMENT_HTTP_{status}"
            if status else "SELLING_POLICY_MANAGEMENT_ERROR"
        )

    results = await asyncio.gather(
        _capture_option_call("payment", client.get_payment_policies()),
        _capture_option_call("fulfillment", client.get_fulfillment_policies()),
        _capture_option_call("return", client.get_return_policies()),
        _capture_option_call("locations", client.get_inventory_locations()),
    )
    discovered: dict[str, list[dict[str, Any]]] = {
        "payment": [],
        "fulfillment": [],
        "return": [],
        "locations": [],
    }
    for label, rows, error_code in results:
        discovered[label] = rows
        if error_code:
            errors[label] = error_code

    payments = [
        row for row in discovered["payment"]
        if row.get("marketplaceId") in {None, client.marketplace_id}
        and row.get("immediatePay") is True
        and _policy_id(row, "paymentPolicyId")
    ]
    fulfillment = [
        row for row in discovered["fulfillment"]
        if row.get("marketplaceId") in {None, client.marketplace_id}
        and _policy_id(row, "fulfillmentPolicyId")
    ]
    returns = [
        row for row in discovered["return"]
        if row.get("marketplaceId") in {None, client.marketplace_id}
        and _policy_id(row, "returnPolicyId")
    ]
    locations = [
        row for row in discovered["locations"]
        if _location_key(row) and _normalise_location_status(row) == "ENABLED"
    ]
    return {
        "payment": payments,
        "fulfillment": fulfillment,
        "return": returns,
        "locations": locations,
        "errors": errors,
        "selling_policy_management_opted_in_now": opted_in,
    }


def _named_option(
    values: list[dict[str, Any]],
    *,
    id_key: str,
    name: str,
) -> str | None:
    target = name.casefold()
    for row in values:
        if str(row.get("name") or "").strip().casefold() == target:
            value = str(row.get(id_key) or "").strip()
            if value:
                return value
    return None


def _supported_notification_payload(topic: dict[str, Any]) -> str:
    payloads = topic.get("supportedPayloads")
    if not isinstance(payloads, list):
        return "1.0"
    for payload in payloads:
        if not isinstance(payload, dict) or payload.get("deprecated") is True:
            continue
        formats = payload.get("format")
        protocol = str(payload.get("deliveryProtocol") or "").upper()
        if isinstance(formats, list):
            supports_json = "JSON" in {str(value).upper() for value in formats}
        else:
            supports_json = str(formats or "").upper() == "JSON"
        if supports_json and protocol == "HTTPS":
            version = str(payload.get("schemaVersion") or "").strip()
            if version:
                return version
    raise EbaySellApiError("ORDER_CONFIRMATION has no supported JSON/HTTPS payload")


def _notification_endpoint(row: dict[str, Any]) -> str:
    delivery = row.get("deliveryConfig")
    if not isinstance(delivery, dict):
        return ""
    return str(delivery.get("endpoint") or "").strip()


async def _ensure_drop_rate_payment_policy(
    client: EbaySellClient,
    current_id: str | None,
    options: list[dict[str, Any]],
) -> str:
    valid_ids = {
        _policy_id(row, "paymentPolicyId")
        for row in options
        if _policy_id(row, "paymentPolicyId")
    }
    if current_id and current_id in valid_ids:
        return current_id
    named = _named_option(
        options,
        id_key="paymentPolicyId",
        name=DROP_RATE_PAYMENT_POLICY_NAME,
    )
    if named:
        return named
    if len(options) == 1:
        return _policy_id(options[0], "paymentPolicyId")
    return await client.create_payment_policy({
        "name": DROP_RATE_PAYMENT_POLICY_NAME,
        "marketplaceId": client.marketplace_id,
        "categoryTypes": [{"name": "ALL_EXCLUDING_MOTORS_VEHICLES"}],
        "immediatePay": True,
    })


async def _ensure_drop_rate_return_policy(
    client: EbaySellClient,
    current_id: str | None,
    options: list[dict[str, Any]],
) -> str:
    valid_ids = {
        _policy_id(row, "returnPolicyId")
        for row in options
        if _policy_id(row, "returnPolicyId")
    }
    if current_id and current_id in valid_ids:
        return current_id
    named = _named_option(
        options,
        id_key="returnPolicyId",
        name=DROP_RATE_RETURN_POLICY_NAME,
    )
    if named:
        return named
    if len(options) == 1:
        return _policy_id(options[0], "returnPolicyId")
    return await client.create_return_policy({
        "name": DROP_RATE_RETURN_POLICY_NAME,
        "marketplaceId": client.marketplace_id,
        "categoryTypes": [{"name": "ALL_EXCLUDING_MOTORS_VEHICLES"}],
        "returnsAccepted": True,
        "returnPeriod": {"value": 30, "unit": "DAY"},
        "returnShippingCostPayer": "BUYER",
    })


async def _ensure_drop_rate_fulfillment_policy(
    client: EbaySellClient,
    current_id: str | None,
    options: list[dict[str, Any]],
    settings: Settings,
) -> str:
    valid_ids = {
        _policy_id(row, "fulfillmentPolicyId")
        for row in options
        if _policy_id(row, "fulfillmentPolicyId")
    }
    if current_id and current_id in valid_ids:
        return current_id
    named = _named_option(
        options,
        id_key="fulfillmentPolicyId",
        name=DROP_RATE_FULFILLMENT_POLICY_NAME,
    )
    if named:
        return named
    if len(options) == 1:
        return _policy_id(options[0], "fulfillmentPolicyId")
    shipping_minor = settings.ebay_standard_shipping_minor
    return await client.create_fulfillment_policy({
        "name": DROP_RATE_FULFILLMENT_POLICY_NAME,
        "marketplaceId": client.marketplace_id,
        "categoryTypes": [{"name": "ALL_EXCLUDING_MOTORS_VEHICLES"}],
        "handlingTime": {"value": settings.ebay_handling_days, "unit": "DAY"},
        "shippingOptions": [{
            "optionType": "DOMESTIC",
            "costType": "FLAT_RATE",
            "shippingServices": [{
                "shippingCarrierCode": settings.ebay_shipping_carrier_code,
                "shippingServiceCode": settings.ebay_shipping_service_code,
                "shippingCost": {
                    "value": f"{shipping_minor / 100:.2f}",
                    "currency": "GBP",
                },
                "freeShipping": False,
                "sortOrder": 1,
            }],
        }],
    })


def _domestic_postage_values(policy: dict[str, Any]) -> list[tuple[Any, Any, Any]]:
    values = []
    for option in policy.get("shippingOptions") or []:
        if str(option.get("optionType") or "").upper() != "DOMESTIC":
            continue
        for service in option.get("shippingServices") or []:
            cost = service.get("shippingCost") or {}
            values.append((cost.get("value"), cost.get("currency"), service.get("freeShipping")))
    return values


def _postage_matches(value: Any, want: Decimal) -> bool:
    try:
        return Decimal(str(value)) == want
    except (InvalidOperation, ValueError):
        return False


POSTAGE_NOT_VERIFIED = "EBAY_POSTAGE_NOT_VERIFIED"


async def _sync_drop_rate_postage(
    client: EbaySellClient,
    policy_id: str,
    policy: dict[str, Any],
    settings: Settings,
    *,
    verify_only: bool = False,
) -> dict[str, Any]:
    """Keep Drop Rate's own postage policy at the configured buyer-paid price.

    Only the policy Drop Rate created by name is ever changed. Every listing
    that uses it picks up the new postage price on eBay.

    ``verify_only`` (used by a reconnect) never writes to eBay: a price that
    differs raises ``EbaySellApiError`` instead of being corrected, so only
    "Complete setup" ever changes the policy.
    """

    if str(policy.get("name") or "") != DROP_RATE_FULFILLMENT_POLICY_NAME:
        return policy
    want = Decimal(settings.ebay_standard_shipping_minor) / Decimal(100)
    current = _domestic_postage_values(policy)
    if not current:
        raise EbaySellApiError("Drop Rate eBay postage policy has no UK postage service")
    if all(
        _postage_matches(value, want) and currency == "GBP" and not free
        for value, currency, free in current
    ):
        return policy
    if verify_only:
        raise EbaySellApiError("Drop Rate eBay postage price differs from the configured price")
    body = {
        key: copy.deepcopy(value) for key, value in policy.items()
        if key not in {"fulfillmentPolicyId", "warnings"}
    }
    for option in body.get("shippingOptions") or []:
        if str(option.get("optionType") or "").upper() != "DOMESTIC":
            continue
        option["costType"] = "FLAT_RATE"
        for service in option.get("shippingServices") or []:
            service["shippingCost"] = {"value": f"{want:.2f}", "currency": "GBP"}
            service["freeShipping"] = False
    await client.update_fulfillment_policy(policy_id, body)
    updated = await client.get_fulfillment_policy(policy_id)
    if not all(
        _postage_matches(value, want) and currency == "GBP" and not free
        for value, currency, free in _domestic_postage_values(updated) or [(None, None, None)]
    ):
        raise EbaySellApiError("eBay postage price update could not be verified")
    return updated


async def _ensure_drop_rate_location(
    client: EbaySellClient,
    current_key: str | None,
    options: list[dict[str, Any]],
    settings: Settings,
) -> str:
    valid_keys = {_location_key(row) for row in options if _location_key(row)}
    if current_key and current_key in valid_keys:
        return current_key
    if DROP_RATE_LOCATION_KEY in valid_keys:
        return DROP_RATE_LOCATION_KEY
    if len(options) == 1:
        return _location_key(options[0])
    postcode = (settings.ebay_origin_postcode or "").strip().upper()
    if not postcode:
        raise EbaySellApiError(
            "TCG_EBAY_ORIGIN_POSTCODE is required to create the eBay inventory location"
        )
    await client.create_inventory_location(
        DROP_RATE_LOCATION_KEY,
        {
            "location": {
                "address": {
                    "postalCode": postcode,
                    "country": "GB",
                }
            },
            "name": DROP_RATE_LOCATION_NAME,
            "merchantLocationStatus": "ENABLED",
            "locationTypes": ["WAREHOUSE"],
        },
    )
    return DROP_RATE_LOCATION_KEY


async def _ensure_order_confirmation_notification(
    client: EbaySellClient,
    settings: Settings,
    *,
    current_destination_id: str | None,
    current_subscription_id: str | None,
) -> tuple[str, str]:
    endpoint = (settings.ebay_notification_endpoint or "").strip()
    verification_token = (
        settings.ebay_notification_verification_token or ""
    ).strip()
    alert_email = (settings.ebay_alert_email or "").strip()
    if not endpoint or not verification_token or not alert_email:
        raise EbaySellApiError(
            "eBay notification endpoint, verification token and alert email are required"
        )

    await client.put_notification_config(alert_email)

    destinations = await client.get_notification_destinations()
    destination: dict[str, Any] | None = None
    if current_destination_id:
        destination = next(
            (
                row for row in destinations
                if str(row.get("destinationId") or "") == current_destination_id
            ),
            None,
        )
    if destination is None:
        destination = next(
            (row for row in destinations if _notification_endpoint(row) == endpoint),
            None,
        )

    if destination is None:
        destination_id = await client.create_notification_destination(
            name=DROP_RATE_NOTIFICATION_DESTINATION_NAME,
            endpoint=endpoint,
            verification_token=verification_token,
        )
        destinations = await client.get_notification_destinations()
        destination = next(
            (
                row for row in destinations
                if str(row.get("destinationId") or "") == destination_id
                or _notification_endpoint(row) == endpoint
            ),
            None,
        )
        if destination is None:
            raise EbaySellApiError("eBay notification destination could not be verified")
    else:
        destination_id = str(destination.get("destinationId") or "").strip()

    if str(destination.get("status") or "").upper() != "ENABLED":
        await client.update_notification_destination(
            destination_id,
            name=str(destination.get("name") or DROP_RATE_NOTIFICATION_DESTINATION_NAME),
            endpoint=endpoint,
            verification_token=verification_token,
        )
        destinations = await client.get_notification_destinations()
        destination = next(
            (
                row for row in destinations
                if str(row.get("destinationId") or "") == destination_id
            ),
            None,
        )
    if not destination or str(destination.get("status") or "").upper() != "ENABLED":
        raise EbaySellApiError("eBay notification destination is not enabled")

    topics = await client.get_notification_topics()
    topic = next(
        (
            row for row in topics
            if str(row.get("topicId") or "").strip() == ORDER_CONFIRMATION_TOPIC
        ),
        None,
    )
    if topic is None:
        raise EbaySellApiError("ORDER_CONFIRMATION is not available to this eBay application")
    if str(topic.get("status") or "ENABLED").upper() != "ENABLED":
        raise EbaySellApiError("ORDER_CONFIRMATION is not enabled by eBay")
    schema_version = _supported_notification_payload(topic)

    subscriptions = await client.get_notification_subscriptions()
    subscription: dict[str, Any] | None = None
    if current_subscription_id:
        subscription = next(
            (
                row for row in subscriptions
                if str(row.get("subscriptionId") or "") == current_subscription_id
            ),
            None,
        )
    if subscription is None:
        subscription = next(
            (
                row for row in subscriptions
                if str(row.get("topicId") or "") == ORDER_CONFIRMATION_TOPIC
                and str(row.get("destinationId") or "") == destination_id
            ),
            None,
        )

    if subscription is None:
        subscription_id = await client.create_notification_subscription(
            topic_id=ORDER_CONFIRMATION_TOPIC,
            destination_id=destination_id,
            schema_version=schema_version,
        )
    else:
        subscription_id = str(subscription.get("subscriptionId") or "").strip()
        if str(subscription.get("status") or "").upper() != "ENABLED":
            await client.enable_notification_subscription(subscription_id)

    verified_subscription = await client.get_notification_subscription(subscription_id)
    if (
        str(verified_subscription.get("status") or "").upper() != "ENABLED"
        or str(verified_subscription.get("topicId") or "") != ORDER_CONFIRMATION_TOPIC
        or str(verified_subscription.get("destinationId") or "") != destination_id
    ):
        raise EbaySellApiError("ORDER_CONFIRMATION subscription could not be verified")
    return destination_id, subscription_id


def _single_option(values: list[dict[str, Any]], key: str) -> str | None:
    if len(values) != 1:
        return None
    value = str(values[0].get(key) or "").strip()
    return value or None


def _reconnect_choice(
    values: list[dict[str, Any]],
    id_key: str,
    saved_id: str | None,
    drop_rate_name: str | None,
) -> str | None:
    """Pick one policy/location after a reconnect, without creating anything.

    Order: the choice already saved, if eBay still lists it; else Drop Rate's
    own (by name, or by key for the location); else the only one; else none.
    """

    listed = {str(row.get(id_key) or "").strip() for row in values}
    if saved_id and saved_id in listed:
        return saved_id
    if drop_rate_name:
        named = _named_option(values, id_key=id_key, name=drop_rate_name)
    else:
        named = DROP_RATE_LOCATION_KEY if DROP_RATE_LOCATION_KEY in listed else None
    return named or _single_option(values, id_key)


async def _postage_still_verified(client: EbaySellClient, policy_id: str, settings: Settings) -> bool:
    """Read-only: the chosen fulfilment policy still charges Drop Rate's postage price.

    Runs ``_sync_drop_rate_postage`` in verify-only mode on a fresh read of the
    policy, so a policy Drop Rate does not own passes as it does in Complete
    setup, and Drop Rate's own policy passes only at the configured price.
    Anything eBay cannot confirm (read failure, wrong price, wrong
    marketplace) is False: the connection then stays CONNECTED, which blocks
    publishing until Complete setup runs again.
    """

    try:
        policy = await client.get_fulfillment_policy(policy_id)
        if not isinstance(policy, dict):
            return False
        if policy.get("marketplaceId") not in {None, settings.ebay_marketplace_id}:
            return False
        await _sync_drop_rate_postage(client, policy_id, policy, settings, verify_only=True)
    except Exception as exc:  # noqa: BLE001 - any failure: save the connection, keep publishing blocked
        # Caught broadly so an unexpected error type (network, parsing, a bug)
        # can never fail the OAuth callback before the connection is saved.
        log.warning("EBAY_POSTAGE_NOT_VERIFIED_ON_RECONNECT type=%s", type(exc).__name__)
        return False
    return True


async def _order_notification_still_verified(
    client: EbaySellClient,
    saved: dict[str, Any],
) -> bool:
    """Read-only check that the saved order notification is still enabled."""

    destination_id = str(saved.get("notification_destination_id") or "").strip()
    subscription_id = str(saved.get("notification_subscription_id") or "").strip()
    if not destination_id or not subscription_id:
        return False
    try:
        subscription = await client.get_notification_subscription(subscription_id)
        destinations = await client.get_notification_destinations()
    except (EbaySellApiError, RuntimeError, ValueError):
        return False
    destination = next(
        (
            row for row in destinations
            if str(row.get("destinationId") or "") == destination_id
        ),
        None,
    )
    return (
        destination is not None
        and str(destination.get("status") or "").upper() == "ENABLED"
        and str(subscription.get("status") or "").upper() == "ENABLED"
        and str(subscription.get("topicId") or "") == ORDER_CONFIRMATION_TOPIC
        and str(subscription.get("destinationId") or "") == destination_id
    )


def _sanitise_policy(row: dict[str, Any], id_key: str) -> dict[str, Any]:
    return {
        "id": str(row.get(id_key) or ""),
        "name": str(row.get("name") or row.get(id_key) or ""),
        "marketplace_id": row.get("marketplaceId"),
        "immediate_pay": row.get("immediatePay") if id_key == "paymentPolicyId" else None,
    }


def _sanitise_location(row: dict[str, Any]) -> dict[str, Any]:
    location = row.get("location")
    address = location.get("address") if isinstance(location, dict) else None
    return {
        "key": _location_key(row),
        "name": str(row.get("name") or _location_key(row)),
        "status": _normalise_location_status(row),
        "postal_code": address.get("postalCode") if isinstance(address, dict) else None,
        "country": address.get("country") if isinstance(address, dict) else None,
    }


async def _persist_seller_connection(
    pool: Any,
    *,
    attempt: Any,
    settings: Settings,
    encrypted_refresh_token: str,
    scopes: list[str],
    status: str,
    payment_policy_id: str | None = None,
    fulfillment_policy_id: str | None = None,
    return_policy_id: str | None = None,
    merchant_location_key: str | None = None,
    last_error_code: str | None = None,
    keep_saved_selection: bool = False,
    unlisted_saved: frozenset[str] = frozenset(),
) -> dict[str, Any] | None:
    """Store the seller grant. Returns the row as it was, when asked to keep it.

    ``keep_saved_selection`` writes the new grant over the stored policy and
    location choices without touching them (the row is locked while it is read
    and rewritten). ``unlisted_saved`` names saved choices eBay no longer lists:
    they are erased in their own audited step that carries the reason.
    """

    saved: dict[str, Any] | None = None
    async with pool.acquire() as connection:
        # One transaction, so the table's audit trigger records the user and
        # the reconnect attempt against every change made here.
        async with connection.transaction():
            await connection.execute(
                "select set_config('tcg.user_id',$1,true)",
                str(attempt["user_id"]),
            )
            await connection.execute(
                "select set_config('tcg.request_id',$1,true)",
                f"ebay-oauth:{attempt['id']}",
            )
            if keep_saved_selection:
                row = await connection.fetchrow(
                    """
                    select id,status,payment_policy_id,fulfillment_policy_id,
                           return_policy_id,merchant_location_key,
                           notification_destination_id,notification_subscription_id
                    from tcg.ebay_seller_connections
                    where owner_id=$1
                    for update
                    """,
                    attempt["owner_id"],
                )
                if row is not None:
                    saved = dict(row)
                    payment_policy_id = saved["payment_policy_id"]
                    fulfillment_policy_id = saved["fulfillment_policy_id"]
                    return_policy_id = saved["return_policy_id"]
                    merchant_location_key = saved["merchant_location_key"]
            if unlisted_saved:
                await connection.execute(
                    """
                    update tcg.ebay_seller_connections
                    set payment_policy_id=
                            case when $2::boolean then null else payment_policy_id end,
                        fulfillment_policy_id=
                            case when $3::boolean then null else fulfillment_policy_id end,
                        return_policy_id=
                            case when $4::boolean then null else return_policy_id end,
                        merchant_location_key=
                            case when $5::boolean then null else merchant_location_key end,
                        last_error_code=$6,
                        version=version+1,
                        updated_at=clock_timestamp()
                    where owner_id=$1
                    """,
                    attempt["owner_id"],
                    "payment_policy_id" in unlisted_saved,
                    "fulfillment_policy_id" in unlisted_saved,
                    "return_policy_id" in unlisted_saved,
                    "merchant_location_key" in unlisted_saved,
                    SAVED_SELECTION_NOT_LISTED,
                )
            await connection.execute(
                """
                insert into tcg.ebay_seller_connections(
                    owner_id,created_by_user_id,marketplace_id,
                    refresh_token_ciphertext,granted_scopes,status,
                    payment_policy_id,fulfillment_policy_id,return_policy_id,
                    merchant_location_key,last_verified_at,last_error_code
                ) values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,clock_timestamp(),$11)
                on conflict (owner_id) do update
                set refresh_token_ciphertext=excluded.refresh_token_ciphertext,
                    granted_scopes=excluded.granted_scopes,
                    status=excluded.status,
                    payment_policy_id=excluded.payment_policy_id,
                    fulfillment_policy_id=excluded.fulfillment_policy_id,
                    return_policy_id=excluded.return_policy_id,
                    merchant_location_key=excluded.merchant_location_key,
                    last_verified_at=clock_timestamp(),
                    last_error_code=excluded.last_error_code,
                    connected_at=clock_timestamp(),
                    version=tcg.ebay_seller_connections.version+1,
                    updated_at=clock_timestamp()
                """,
                attempt["owner_id"],
                attempt["user_id"],
                settings.ebay_marketplace_id,
                encrypted_refresh_token,
                scopes,
                status,
                payment_policy_id,
                fulfillment_policy_id,
                return_policy_id,
                merchant_location_key,
                last_error_code,
            )
    return saved


@router.get("/status", dependencies=[Depends(require_platform_admin_request)])
async def ebay_oauth_status(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    settings = get_settings()
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _owner(connection)
        row = await connection.fetchrow(
            """
            select id,status,granted_scopes,payment_policy_id,fulfillment_policy_id,
                   return_policy_id,merchant_location_key,notification_destination_id,
                   notification_subscription_id,connected_at,last_verified_at,
                   last_error_code,version
            from tcg.ebay_seller_connections
            where owner_id=$1
            """,
            owner["id"],
        )
    missing = _oauth_missing(settings)
    return {
        "oauth_configured": not missing,
        "missing": missing,
        "runame_configured": bool(settings.ebay_runame),
        "callback_endpoint": settings.ebay_oauth_callback_endpoint,
        "connected": row is not None and row["status"] != "DISCONNECTED",
        "connection": dict(row) if row else None,
        "publish_enabled": settings.ebay_publish_enabled,
    }


@router.post("/start", dependencies=[Depends(require_platform_admin_request)])
async def start_ebay_oauth(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, str]:
    settings = get_settings()
    missing = _oauth_missing(settings)
    if missing:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "eBay seller OAuth is not ready to start",
                "missing": missing,
                "callback_endpoint": settings.ebay_oauth_callback_endpoint,
            },
        )

    state = secrets.token_urlsafe(32)
    state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=STATE_TTL_MINUTES)

    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _owner(connection)
        await connection.execute(
            "delete from tcg.ebay_oauth_attempts where expires_at < clock_timestamp()"
        )
        await connection.execute(
            """
            insert into tcg.ebay_oauth_attempts(
                owner_id,user_id,state_sha256,expires_at
            ) values ($1,$2,$3,$4)
            """,
            owner["id"], user.user_id, state_hash, expires_at,
        )

    query = urlencode({
        "client_id": settings.ebay_client_id,
        "redirect_uri": settings.ebay_runame,
        "response_type": "code",
        "scope": " ".join(_consent_scopes()),
        "state": state,
        "prompt": "login",
        "locale": "en-GB",
    })
    return {"authorization_url": f"{AUTHORIZE_URL}?{query}"}


@router.get("/callback", response_class=HTMLResponse)
async def ebay_oauth_callback(
    request: Request,
    state: str = Query(min_length=20, max_length=256),
    code: str | None = Query(default=None, max_length=2048),
    error: str | None = Query(default=None, max_length=256),
    error_description: str | None = Query(default=None, max_length=1000),
) -> HTMLResponse:
    settings = get_settings()
    missing = _oauth_missing(settings)
    if missing:
        return _safe_html(
            "eBay connection could not finish",
            "Drop Rate's eBay OAuth callback is not fully configured.",
            ok=False,
        )

    state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
    async with request.app.state.db_pool.acquire() as connection:
        async with connection.transaction():
            attempt = await connection.fetchrow(
                """
                select id,owner_id,user_id
                from tcg.ebay_oauth_attempts
                where state_sha256=$1
                  and consumed_at is null
                  and expires_at > clock_timestamp()
                for update
                """,
                state_hash,
            )
            if attempt is None:
                return _safe_html(
                    "This eBay connection link is no longer valid",
                    "Start the eBay connection again from Founder HQ.",
                    ok=False,
                )
            await connection.execute(
                """
                update tcg.ebay_oauth_attempts
                set consumed_at=clock_timestamp()
                where id=$1
                """,
                attempt["id"],
            )

    if error or not code:
        description = error_description or error or "The seller did not grant access."
        return _safe_html(
            "eBay access was not granted",
            description[:500],
            ok=False,
        )

    try:
        token_data = await exchange_authorization_code(
            client_id=settings.ebay_client_id or "",
            client_secret=settings.ebay_client_secret or "",
            code=code,
            redirect_uri=settings.ebay_runame or "",
        )
        refresh_token = str(token_data["refresh_token"])
        seller = await _verified_seller_client(settings, refresh_token)
        scopes = sorted(seller.granted_scopes)
        required = set(REQUIRED_SELLER_SCOPES)
        if not required.issubset(set(scopes)):
            raise EbaySellApiError(
                "The eBay seller consent did not include every required scope"
            )
        encrypted = encrypt_refresh_token(settings, refresh_token)
    except (EbaySellApiError, RuntimeError, ValueError) as exc:
        return _safe_html(
            "eBay connection could not be verified",
            str(getattr(exc, "detail", str(exc)))[:500],
            ok=False,
        )

    # Consent succeeded. Persist the encrypted long-lived grant before any
    # optional seller-account discovery so a downstream policy/location error
    # never throws away a valid seller connection. The policies and location
    # already chosen stay exactly as stored.
    saved = await _persist_seller_connection(
        request.app.state.db_pool,
        attempt=attempt,
        settings=settings,
        encrypted_refresh_token=encrypted,
        scopes=scopes,
        status="CONNECTED",
        keep_saved_selection=True,
    ) or {}

    options = await _discover_seller_options(seller)
    discovery_errors = dict(options.get("errors") or {})
    policies_unreadable = "selling_policy_management" in discovery_errors
    chosen: dict[str, str | None] = {}
    unlisted_saved: set[str] = set()
    for column, label, id_key, drop_rate_name in SELLER_SELECTION_KINDS:
        saved_id = str(saved.get(column) or "").strip() or None
        if label in discovery_errors or (policies_unreadable and label != "locations"):
            # eBay did not answer for this kind. That is not eBay saying the
            # saved choice is gone, so it stays (unconfirmed, not publishable).
            chosen[column] = saved_id
            continue
        chosen[column] = _reconnect_choice(
            options[label], id_key, saved_id, drop_rate_name
        )
        if saved_id and chosen[column] != saved_id:
            unlisted_saved.add(column)

    ready_config = not discovery_errors and all(chosen.values())
    if ready_config:
        status = "CONNECTED"
        last_error = None
        # READY was earned by "Complete setup". It is kept only when nothing it
        # verified has changed and eBay still confirms the order notification.
        if (
            saved.get("status") == "READY"
            and all(chosen[column] == saved.get(column) for column in chosen)
            and await _order_notification_still_verified(seller, saved)
        ):
            # Complete setup checked the postage price; eBay may have changed it
            # since. Read it back (no write) before READY is kept.
            if await _postage_still_verified(seller, str(chosen["fulfillment_policy_id"]), settings):
                status = "READY"
            else:
                last_error = POSTAGE_NOT_VERIFIED
    elif discovery_errors:
        status = "ACTION_REQUIRED"
        last_error = "SELLER_CONFIGURATION_DISCOVERY_INCOMPLETE"
    else:
        status = "ACTION_REQUIRED"
        last_error = "SELLER_CONFIGURATION_SELECTION_REQUIRED"

    await _persist_seller_connection(
        request.app.state.db_pool,
        attempt=attempt,
        settings=settings,
        encrypted_refresh_token=encrypted,
        scopes=scopes,
        status=status,
        payment_policy_id=chosen["payment_policy_id"],
        fulfillment_policy_id=chosen["fulfillment_policy_id"],
        return_policy_id=chosen["return_policy_id"],
        merchant_location_key=chosen["merchant_location_key"],
        last_error_code=last_error,
        unlisted_saved=frozenset(unlisted_saved),
    )

    if ready_config and last_error == POSTAGE_NOT_VERIFIED:
        message = (
            "Your seller account is connected and your saved choices are kept, but Drop Rate "
            "could not confirm the postage price on its eBay postage policy. Publishing stays "
            "off until you run Complete setup in Founder HQ."
        )
    elif ready_config:
        message = (
            "Your seller account is connected. Drop Rate is using your saved "
            "payment, fulfilment and return policies and inventory location, or "
            "the one compatible choice it found for each."
        )
    elif discovery_errors:
        message = (
            "Your seller account is securely connected. eBay accepted the seller grant, "
            "but one or more seller-policy or inventory-location checks still need "
            "attention in Founder HQ before publishing."
        )
    else:
        message = (
            "Your seller account is securely connected. Drop Rate found multiple or "
            "missing seller policies/locations, so choose the correct ones in Founder HQ "
            "before publishing."
        )
    return _safe_html("eBay seller account connected", message, ok=True)


@router.get("/options", dependencies=[Depends(require_platform_admin_request)])
async def ebay_seller_options(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    settings = get_settings()
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _owner(connection)
    try:
        client, effective = await seller_client(
            request.app.state.db_pool, settings, owner_id=owner["id"],
            allow_action_required=True,
        )
        options = await _discover_seller_options(client)
    except (EbaySellApiError, RuntimeError, ValueError) as exc:
        raise HTTPException(
            status_code=409,
            detail=str(getattr(exc, "detail", str(exc))),
        ) from exc
    return {
        "selected": {
            "payment_policy_id": effective.payment_policy_id,
            "fulfillment_policy_id": effective.fulfillment_policy_id,
            "return_policy_id": effective.return_policy_id,
            "merchant_location_key": effective.merchant_location_key,
        },
        "payment": [
            _sanitise_policy(row, "paymentPolicyId") for row in options["payment"]
        ],
        "fulfillment": [
            _sanitise_policy(row, "fulfillmentPolicyId")
            for row in options["fulfillment"]
        ],
        "return": [
            _sanitise_policy(row, "returnPolicyId") for row in options["return"]
        ],
        "locations": [_sanitise_location(row) for row in options["locations"]],
        "errors": dict(options.get("errors") or {}),
        "selling_policy_management_opted_in_now": bool(
            options.get("selling_policy_management_opted_in_now")
        ),
    }


@router.post("/complete-setup", dependencies=[Depends(require_platform_admin_request)])
async def complete_ebay_seller_setup(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    settings = get_settings()
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _owner(connection)

    try:
        client, effective = await seller_client(
            request.app.state.db_pool, settings, owner_id=owner["id"],
            allow_action_required=True,
        )
        options = await _discover_seller_options(client)
        discovery_errors = dict(options.get("errors") or {})
        if discovery_errors:
            raise EbaySellApiError(
                "eBay seller configuration discovery is incomplete"
            )

        payment_id = await _ensure_drop_rate_payment_policy(
            client, effective.payment_policy_id, options["payment"]
        )
        fulfillment_id = await _ensure_drop_rate_fulfillment_policy(
            client, effective.fulfillment_policy_id, options["fulfillment"], settings
        )
        return_id = await _ensure_drop_rate_return_policy(
            client, effective.return_policy_id, options["return"]
        )
        location_key = await _ensure_drop_rate_location(
            client, effective.merchant_location_key, options["locations"], settings
        )

        payment, fulfillment, returns, location = await asyncio.gather(
            client.get_payment_policy(payment_id),
            client.get_fulfillment_policy(fulfillment_id),
            client.get_return_policy(return_id),
            client.get_inventory_location(location_key),
        )
        if payment.get("marketplaceId") not in {None, settings.ebay_marketplace_id}:
            raise EbaySellApiError("eBay payment policy is not for EBAY_GB")
        if payment.get("immediatePay") is not True:
            raise EbaySellApiError("eBay payment policy does not require immediate payment")
        if fulfillment.get("marketplaceId") not in {None, settings.ebay_marketplace_id}:
            raise EbaySellApiError("eBay fulfilment policy is not for EBAY_GB")
        fulfillment = await _sync_drop_rate_postage(
            client, fulfillment_id, fulfillment, settings
        )
        if returns.get("marketplaceId") not in {None, settings.ebay_marketplace_id}:
            raise EbaySellApiError("eBay return policy is not for EBAY_GB")
        if _normalise_location_status(location) != "ENABLED":
            raise EbaySellApiError("eBay inventory location is not enabled")

        destination_id, subscription_id = await _ensure_order_confirmation_notification(
            client,
            settings,
            current_destination_id=effective.notification_destination_id,
            current_subscription_id=effective.notification_subscription_id,
        )
    except (EbaySellApiError, RuntimeError, ValueError) as exc:
        async with user_connection(
            request.app.state.db_pool, user.user_id, request.state.request_id
        ) as connection:
            await connection.execute(
                """
                update tcg.ebay_seller_connections
                set status='ACTION_REQUIRED',
                    last_error_code=$2,
                    last_verified_at=clock_timestamp(),
                    version=version+1,
                    updated_at=clock_timestamp()
                where owner_id=$1 and status <> 'DISCONNECTED'
                """,
                owner["id"],
                (
                    f"COMPLETE_SETUP_HTTP_{getattr(exc, 'status_code', None)}"
                    if getattr(exc, "status_code", None)
                    else "COMPLETE_SETUP_ERROR"
                ),
            )
        raise HTTPException(
            status_code=502 if getattr(exc, "retryable", False) else 409,
            detail=str(getattr(exc, "detail", str(exc))),
        ) from exc

    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        row = await connection.fetchrow(
            """
            update tcg.ebay_seller_connections
            set payment_policy_id=$2,
                fulfillment_policy_id=$3,
                return_policy_id=$4,
                merchant_location_key=$5,
                notification_destination_id=$6,
                notification_subscription_id=$7,
                status='READY',
                last_error_code=null,
                last_verified_at=clock_timestamp(),
                version=version+1,
                updated_at=clock_timestamp()
            where owner_id=$1 and status <> 'DISCONNECTED'
            returning id,status,payment_policy_id,fulfillment_policy_id,
                      return_policy_id,merchant_location_key,
                      notification_destination_id,notification_subscription_id,
                      last_verified_at,version
            """,
            owner["id"],
            payment_id,
            fulfillment_id,
            return_id,
            location_key,
            destination_id,
            subscription_id,
        )
        if row is None:
            raise HTTPException(
                status_code=409,
                detail="Connect the eBay seller account first",
            )
    return dict(row)


@router.post("/configuration", dependencies=[Depends(require_platform_admin_request)])
async def save_ebay_seller_configuration(
    payload: SellerConfigSelection,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    settings = get_settings()
    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        owner = await _owner(connection)
    try:
        client, _ = await seller_client(
            request.app.state.db_pool, settings, owner_id=owner["id"],
            allow_action_required=True,
        )
        options = await _discover_seller_options(client)
    except (EbaySellApiError, RuntimeError, ValueError) as exc:
        raise HTTPException(
            status_code=409,
            detail=str(getattr(exc, "detail", str(exc))),
        ) from exc

    discovery_errors = dict(options.get("errors") or {})
    if discovery_errors:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "eBay seller configuration is still incomplete",
                "errors": discovery_errors,
            },
        )

    valid_payment = {
        _policy_id(row, "paymentPolicyId") for row in options["payment"]
    }
    valid_fulfillment = {
        _policy_id(row, "fulfillmentPolicyId") for row in options["fulfillment"]
    }
    valid_return = {
        _policy_id(row, "returnPolicyId") for row in options["return"]
    }
    valid_locations = {_location_key(row) for row in options["locations"]}

    invalid: list[str] = []
    if payload.payment_policy_id not in valid_payment:
        invalid.append("payment policy")
    if payload.fulfillment_policy_id not in valid_fulfillment:
        invalid.append("fulfilment policy")
    if payload.return_policy_id not in valid_return:
        invalid.append("return policy")
    if payload.merchant_location_key not in valid_locations:
        invalid.append("inventory location")
    if invalid:
        raise HTTPException(
            status_code=409,
            detail=f"Selected eBay {' / '.join(invalid)} is not valid for EBAY_GB",
        )

    async with user_connection(
        request.app.state.db_pool, user.user_id, request.state.request_id
    ) as connection:
        row = await connection.fetchrow(
            """
            update tcg.ebay_seller_connections
            set payment_policy_id=$2,fulfillment_policy_id=$3,return_policy_id=$4,
                merchant_location_key=$5,status='CONNECTED',last_error_code=null,
                last_verified_at=clock_timestamp(),version=version+1,
                updated_at=clock_timestamp()
            where owner_id=$1 and status <> 'DISCONNECTED'
            returning id,status,payment_policy_id,fulfillment_policy_id,
                      return_policy_id,merchant_location_key,version
            """,
            owner["id"], payload.payment_policy_id, payload.fulfillment_policy_id,
            payload.return_policy_id, payload.merchant_location_key,
        )
        if row is None:
            raise HTTPException(status_code=409, detail="Connect the eBay seller account first")
    return dict(row)
