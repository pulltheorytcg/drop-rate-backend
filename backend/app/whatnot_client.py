"""Server-side client for Whatnot's Seller API (REST v2).

Every request shape here comes from Whatnot's public developer documentation
(https://developers.whatnot.com, read 3 Dec 2026) and cites the page it was
taken from. Nothing here is guessed: an operation the documentation does not
describe is not implemented (see docs/WHATNOT_CHANNEL.md, "Not in the
documentation").

* Credentials: a personal access token the owner generates in Whatnot's
  developer dashboard, read from ``TCG_WHATNOT_API_TOKEN``. It is sent only to
  ``api.whatnot.com`` as ``Authorization: Bearer ...`` and is never logged,
  returned or put in an error.
  https://developers.whatnot.com/getting-started/authentication
* Base URL: ``https://api.whatnot.com/seller-api/rest/v2`` (no sandbox is
  documented). https://developers.whatnot.com/getting-started/introduction
* Rate limit: 10 requests per second per seller per app, ``429`` with
  ``Retry-After``. This client spaces requests (5 per second, half the limit),
  waits ``Retry-After`` on a 429 and retries 429/5xx a bounded number of times
  with exponential backoff. https://developers.whatnot.com/getting-started/rate-limits
* Errors: RFC 9457 problem bodies with a stable ``type`` slug; a malformed
  request gets a 422 with a ``detail`` array. Each failure is raised as
  ``WhatnotApiError`` with one of our own reason codes.
  https://developers.whatnot.com/errors
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from typing import Any, Awaitable, Callable
from urllib.parse import quote, urlsplit

import httpx

log = logging.getLogger(__name__)

# https://developers.whatnot.com/getting-started/introduction ("Base URL")
WHATNOT_API_BASE_URL = "https://api.whatnot.com/seller-api/rest/v2"
# https://developers.whatnot.com/getting-started/rate-limits: 10 requests per
# second per seller per connected app. We stay at half of that.
DOCUMENTED_REQUESTS_PER_SECOND = 10
MIN_REQUEST_INTERVAL_SECONDS = 0.2
MAX_ATTEMPTS = 4
MAX_BACKOFF_SECONDS = 8.0
MAX_RETRY_AFTER_SECONDS = 30.0
DEFAULT_TIMEOUT_SECONDS = 15.0
PAGE_LIMIT = 50  # documented maximum of ``limit`` on every list operation
MAX_REPORT_BYTES = 20 * 1024 * 1024

# The scopes each part of the channel needs
# (https://developers.whatnot.com/getting-started/authentication, and the
# security section of each operation in the API reference).
REQUIRED_SCOPES = (
    "read:inventory", "write:inventory",
    "read:merchandising", "write:merchandising",
    "read:orders",
)
FEE_SCOPES = ("read:reports", "write:reports")

# Our own reason codes. Callers branch on these, never on Whatnot's wording.
NOT_CONFIGURED = "WHATNOT_NOT_CONFIGURED"
TIMEOUT = "WHATNOT_TIMEOUT"
NETWORK = "WHATNOT_NETWORK_ERROR"
RATE_LIMITED = "WHATNOT_RATE_LIMITED"
SERVER_ERROR = "WHATNOT_SERVER_ERROR"
UNAUTHENTICATED = "WHATNOT_TOKEN_REJECTED"
FORBIDDEN = "WHATNOT_NOT_PERMITTED"
NOT_FOUND = "WHATNOT_NOT_FOUND"
CONFLICT = "WHATNOT_CONFLICT"
VALIDATION = "WHATNOT_REQUEST_REJECTED"
INVALID_RESPONSE = "WHATNOT_INVALID_RESPONSE"
UNEXPECTED_STATUS = "WHATNOT_UNEXPECTED_STATUS"
OUTCOME_UNKNOWN = "WHATNOT_WRITE_OUTCOME_UNKNOWN"

_STATUS_REASONS = {401: UNAUTHENTICATED, 403: FORBIDDEN, 404: NOT_FOUND, 409: CONFLICT,
                   400: VALIDATION, 405: VALIDATION, 422: VALIDATION, 429: RATE_LIMITED}
_ID_RE = re.compile(r"^[1-9][0-9]{0,18}$")  # the documented pattern of every decimal id
# Real ids are not always that pattern (6 Dec 2026: a live variant id failed it), so the ids we only
# pass back to Whatnot are checked against a safe set and URL-encoded in a path instead.
_WHATNOT_ID_RE = re.compile(r"^[A-Za-z0-9_:=+/-]{1,200}$")
_SLUG_RE = re.compile(r"^[a-z0-9-]{1,60}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,120}$")


class WhatnotApiError(RuntimeError):
    """A failed Whatnot call, described only by our reason code and safe facts."""

    def __init__(self, reason: str, *, status_code: int | None = None, retryable: bool = False,
                 problem_type: str | None = None, request_id: str | None = None,
                 detail: str | None = None) -> None:
        self.reason = reason
        self.status_code = status_code
        self.retryable = retryable
        self.problem_type = problem_type
        self.request_id = request_id
        self.detail = detail or reason
        super().__init__(":".join(str(part) for part in (reason, status_code, problem_type) if part))


def id_shape(value: object) -> str:
    """What an id looks like, never the id itself: its type, length and kinds of characters."""

    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return f"type {type(value).__name__}"
    text = str(value)
    kinds = [name for name, test in (("digits", str.isdigit), ("lower", str.islower), ("upper", str.isupper))
             if any(test(ch) for ch in text)]
    others = sorted({ch for ch in text if not ch.isalnum()})
    others_text = "".join(ch if ch.isprintable() and ch.isascii() else "?" for ch in others[:8])
    return f"{type(value).__name__}, {len(text)} chars, {'+'.join(kinds) or 'no letters or digits'}" + (
        f", other characters {others_text!r}" if others else "")


def decimal_id(value: object, what: str) -> str:
    """A Whatnot decimal id exactly as documented, or WHATNOT_INVALID_RESPONSE. Used where the id is
    stored in our tables, whose checks expect the documented decimal form."""

    text = str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    if not _ID_RE.fullmatch(text):
        raise WhatnotApiError(INVALID_RESPONSE,
                              detail=f"Whatnot returned an invalid {what} ({id_shape(value)})")
    return text


def whatnot_id(value: object, what: str) -> str:
    """Any Whatnot id we only pass back to Whatnot: a safe set of characters, or WHATNOT_INVALID_RESPONSE.
    The error names the id's shape, never its value."""

    text = str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    if not _WHATNOT_ID_RE.fullmatch(text):
        raise WhatnotApiError(INVALID_RESPONSE,
                              detail=f"Whatnot returned an invalid {what} ({id_shape(value)})")
    return text


def path_id(value: object, what: str) -> str:
    """A checked id, URL-encoded for use as one path segment."""

    return quote(whatnot_id(value, what), safe="")


def _problem_type(response: httpx.Response) -> str | None:
    """Whatnot's stable ``type`` slug from an RFC 9457 body, if it is one (never free text)."""

    try:
        body = response.json()
    except ValueError:
        return None
    slug = body.get("type") if isinstance(body, dict) else None
    return slug if isinstance(slug, str) and _SLUG_RE.fullmatch(slug) else None


def _request_id(response: httpx.Response) -> str | None:
    # https://developers.whatnot.com/request-ids
    value = response.headers.get("X-Request-ID", "")
    return value if _REQUEST_ID_RE.fullmatch(value) else None


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After", "").strip()
    try:
        seconds = float(raw)
    except ValueError:
        return None
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_SECONDS)


class _Pacer:
    """Spaces requests process-wide so a burst never reaches the documented limit."""

    def __init__(self, interval: float, sleep: Callable[[float], Awaitable[None]],
                 clock: Callable[[], float]) -> None:
        self._interval, self._sleep, self._clock = interval, sleep, clock
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def wait(self) -> None:
        async with self._lock:
            now = self._clock()
            if now < self._next:
                await self._sleep(self._next - now)
                now = self._next
            self._next = now + self._interval


class WhatnotClient:
    """One seller's Whatnot Seller API. ``transport`` is for tests only (no network)."""

    def __init__(self, *, api_token: str, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
                 transport: httpx.AsyncBaseTransport | None = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 min_interval_seconds: float = MIN_REQUEST_INTERVAL_SECONDS) -> None:
        token = (api_token or "").strip()
        if not token:
            raise WhatnotApiError(NOT_CONFIGURED, detail="The Whatnot API token is not set")
        self._token = token
        self._timeout = timeout_seconds
        self._transport = transport
        self._sleep = sleep
        self._pacer = _Pacer(min_interval_seconds, sleep, clock)

    def __repr__(self) -> str:  # the token must never appear in a log or traceback
        return "WhatnotClient(api_token=***)"

    async def _send(self, method: str, url: str, *, json_body: Any = None,
                    params: dict[str, Any] | None = None, authorised: bool = True) -> httpx.Response:
        headers = {"Accept": "application/json"}
        if authorised:
            # https://developers.whatnot.com/getting-started/authentication
            headers["Authorization"] = f"Bearer {self._token}"
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport,
                                     follow_redirects=False) as client:
            return await client.request(method, url, headers=headers, json=json_body, params=params)

    async def _request(self, method: str, path: str, *, json_body: Any = None,
                       params: dict[str, Any] | None = None, expected: tuple[int, ...] = (200,),
                       replay_safe: bool = True) -> Any:
        """Call the API with pacing and bounded retry.

        ``replay_safe`` is False only for a write that Whatnot gives no way to
        make idempotent (creating a product): a 429 is still retried (the
        limiter rejected it before it ran), but a timeout or 5xx is not,
        because the product may have been created.
        """

        url = f"{WHATNOT_API_BASE_URL}{path}"
        last: WhatnotApiError | None = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            await self._pacer.wait()
            wait: float | None = None
            try:
                response = await self._send(method, url, json_body=json_body, params=params)
            except httpx.TimeoutException:
                last = WhatnotApiError(TIMEOUT if replay_safe else OUTCOME_UNKNOWN, retryable=True)
                if not replay_safe:
                    raise last from None
            except httpx.HTTPError:
                last = WhatnotApiError(NETWORK if replay_safe else OUTCOME_UNKNOWN, retryable=True)
                if not replay_safe:
                    raise last from None
            else:
                status = response.status_code
                if status in expected:
                    if status == 204 or not response.content:
                        return None
                    try:
                        return response.json()
                    except ValueError:
                        raise WhatnotApiError(INVALID_RESPONSE, status_code=status,
                                              request_id=_request_id(response)) from None
                problem, request_id = _problem_type(response), _request_id(response)
                if status == 429:
                    last = WhatnotApiError(RATE_LIMITED, status_code=status, retryable=True,
                                           problem_type=problem, request_id=request_id)
                    wait = _retry_after(response)
                elif status >= 500:
                    last = WhatnotApiError(SERVER_ERROR if replay_safe else OUTCOME_UNKNOWN,
                                           status_code=status, retryable=True,
                                           problem_type=problem, request_id=request_id)
                    if not replay_safe:
                        raise last
                else:
                    raise WhatnotApiError(_STATUS_REASONS.get(status, UNEXPECTED_STATUS), status_code=status,
                                          problem_type=problem, request_id=request_id)
            if attempt == MAX_ATTEMPTS:
                break
            backoff = min(2.0 ** (attempt - 1), MAX_BACKOFF_SECONDS)
            # "Respect Retry-After ... double your wait time on each subsequent
            # attempt (with jitter)" - rate-limits page.
            await self._sleep(max(wait or 0.0, backoff) + random.uniform(0, 0.25))
        log.warning("WHATNOT_CALL_GAVE_UP method=%s path=%s reason=%s", method, path.split("?")[0],
                    last.reason if last else "unknown")
        assert last is not None
        raise last

    async def _pages(self, path: str, *, max_pages: int, reverse: bool | None = None) -> tuple[list[dict], bool]:
        """Cursor pagination shared by every list operation: ``limit`` (max 50), ``cursor``, ``reverse``;
        the response is ``{"data": [...], "next_cursor": str | null}``.
        https://developers.whatnot.com/api-reference/tag/orders/get/orders
        Returns (rows, complete); ``complete`` is False when ``max_pages`` was reached first.
        """

        rows: list[dict] = []
        cursor: str | None = None
        for _ in range(max_pages):
            params: dict[str, Any] = {"limit": PAGE_LIMIT}
            if cursor:
                params["cursor"] = cursor
            if reverse is not None:
                params["reverse"] = "true" if reverse else "false"
            page = await self._request("GET", path, params=params)
            data = page.get("data") if isinstance(page, dict) else None
            if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
                raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot returned an invalid page")
            rows.extend(data)
            cursor = page.get("next_cursor")
            if cursor is None:
                return rows, True
            if not isinstance(cursor, str) or not cursor or len(cursor) > 2048:
                raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot returned an invalid cursor")
        return rows, False

    # --- Account ---------------------------------------------------------

    async def get_me(self) -> dict[str, Any]:
        """GET /users/me -> User {id, username, seller_currency, country_code, ...}.
        https://developers.whatnot.com/api-reference/tag/users/get/users/me
        """

        user = await self._request("GET", "/users/me")
        if not isinstance(user, dict):
            raise WhatnotApiError(INVALID_RESPONSE)
        return {"id": decimal_id(user.get("id"), "seller id"),
                "seller_currency": str(user.get("seller_currency") or "").upper(),
                "country_code": str(user.get("country_code") or "").upper() or None}

    async def list_dimension_profiles(self, *, max_pages: int = 4) -> list[dict[str, Any]]:
        """GET /shipping/dimension_profiles -> page of DimensionProfile.
        https://developers.whatnot.com/api-reference/tag/shipping/get/shipping/dimension_profiles
        """

        rows, _ = await self._pages("/shipping/dimension_profiles", max_pages=max_pages)
        return rows

    # --- Products --------------------------------------------------------

    async def create_product(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /products with CreateProductRequest {title*, category*{id}, dimension_profile*{id},
        description, external_id (max 150), media[{url}]} -> 201 Product.
        "Variants start without a price or inventory, so the product is not on sale until you price
        them, set their inventory, and merchandise the product."
        https://developers.whatnot.com/api-reference/tag/products/post/products
        Not replayed after a timeout or 5xx: Whatnot documents no idempotency key for this call.
        """

        product = await self._request("POST", "/products", json_body=payload, expected=(201,),
                                      replay_safe=False)
        if not isinstance(product, dict):
            raise WhatnotApiError(INVALID_RESPONSE)
        whatnot_id(product.get("id"), "product id")
        return product

    async def get_product(self, product_id: str) -> dict[str, Any]:
        """GET /products/{product_id} -> Product.
        https://developers.whatnot.com/api-reference/tag/products/get/products/product_id
        """

        product = await self._request("GET", f"/products/{path_id(product_id, 'product id')}")
        if not isinstance(product, dict) or str(product.get("id") or "") != str(product_id):
            raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot returned a different product")
        return product

    async def update_product(self, product_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """PATCH /products/{product_id} with UpdateProductRequest (omitted fields unchanged; ``media`` is
        replaced as a whole) -> Product.
        https://developers.whatnot.com/api-reference/tag/products/patch/products/product_id
        """

        product = await self._request("PATCH", f"/products/{path_id(product_id, 'product id')}",
                                      json_body=payload)
        if not isinstance(product, dict):
            raise WhatnotApiError(INVALID_RESPONSE)
        return product

    async def list_products(self, *, max_pages: int) -> tuple[list[dict[str, Any]], bool]:
        """GET /products (newest first). The documentation offers no filter by ``external_id`` or SKU,
        so a product can only be found again by paging. Returns (products, complete).
        https://developers.whatnot.com/api-reference/tag/products/get/products
        """

        return await self._pages("/products", max_pages=max_pages)

    async def list_products_page(self, *, cursor: str | None = None) -> dict[str, Any]:
        """One page of GET /products, oldest first: {"data": [Product], "next_cursor": str | None}.
        https://developers.whatnot.com/api-reference/tag/products/get/products
        """

        params: dict[str, Any] = {"limit": PAGE_LIMIT, "reverse": "false"}
        if cursor:
            params["cursor"] = cursor
        page = await self._request("GET", "/products", params=params)
        data = page.get("data") if isinstance(page, dict) else None
        if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
            raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot returned an invalid page")
        next_cursor = page.get("next_cursor")
        if next_cursor is not None and (not isinstance(next_cursor, str) or not next_cursor or len(next_cursor) > 2048):
            raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot returned an invalid cursor")
        return {"data": data, "next_cursor": next_cursor}

    async def list_variants(self, product_id: str) -> list[dict[str, Any]]:
        """GET /products/{product_id}/variants -> page of ProductVariant {id, sku, external_id, price
        {amount, currency} | null, inventory {available_quantity}, ...}.
        https://developers.whatnot.com/api-reference/tag/products/get/products/product_id/variants
        """

        rows, complete = await self._pages(
            f"/products/{path_id(product_id, 'product id')}/variants", max_pages=2)
        if not complete:
            raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot product has too many variants")
        for row in rows:
            whatnot_id(row.get("id"), "variant id")
        return rows

    async def update_variant(self, product_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """PATCH /products/{product_id}/variants with {"variants": [ProductVariantPatch {id*, sku,
        external_id, price {amount "42.00", currency}}], "allow_partial_updates": false} -> 207
        VariantBatchResult {variants, errors}. With allow_partial_updates false an invalid variant
        rejects the whole batch with a 422.
        https://developers.whatnot.com/api-reference/tag/products/patch/products/product_id/variants
        """

        result = await self._request(
            "PATCH", f"/products/{path_id(product_id, 'product id')}/variants",
            json_body={"variants": [patch], "allow_partial_updates": False}, expected=(207, 200))
        variants = result.get("variants") if isinstance(result, dict) else None
        if result.get("errors") if isinstance(result, dict) else True:
            raise WhatnotApiError(VALIDATION, detail="Whatnot did not apply the variant update")
        if not isinstance(variants, list) or len(variants) != 1 or not isinstance(variants[0], dict) \
                or str(variants[0].get("id") or "") != str(patch.get("id")):
            raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot returned an unexpected variant result")
        return variants[0]

    async def set_inventory(self, variant_id: str, quantity: int, idempotency_key: str) -> dict[str, Any]:
        """POST /inventory/set with {"items": [{variant_id*, quantity* (>= 0), idempotency_key* (1-255
        chars; "a retried item with the same key applies at most once and reports already_applied")}]}
        -> 207 {"results": [{variant_id, idempotency_key, status, previous_quantity, new_quantity}]}.
        status is applied | already_applied | variant_not_found | inventory_level_not_found |
        inventory_not_supported | not_editable.
        https://developers.whatnot.com/api-reference/tag/inventory/post/inventory/set
        """

        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 0:
            raise ValueError("quantity must be a non-negative integer")
        if not idempotency_key or len(idempotency_key) > 255:
            raise ValueError("idempotency_key must be 1-255 characters")
        body = {"items": [{"variant_id": whatnot_id(variant_id, "variant id"), "quantity": quantity,
                           "idempotency_key": idempotency_key}]}
        result = await self._request("POST", "/inventory/set", json_body=body, expected=(207, 200))
        results = result.get("results") if isinstance(result, dict) else None
        if not isinstance(results, list) or len(results) != 1 or not isinstance(results[0], dict) \
                or str(results[0].get("variant_id") or "") != str(variant_id):
            raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot returned an unexpected inventory result")
        status = str(results[0].get("status") or "")
        if status not in {"applied", "already_applied"}:
            raise WhatnotApiError(CONFLICT, problem_type=status.replace("_", "-") if status.isascii() else None,
                                  detail="Whatnot did not apply the inventory change")
        return results[0]

    async def get_merchandising(self, product_id: str) -> dict[str, Any]:
        """GET /merchandising/products/{product_id} -> {transaction_type, reserved_for_live,
        sudden_death, active_in_shows}. "A buy-it-now product that is not reserved for live is listed
        for sale on the profile shop."
        https://developers.whatnot.com/api-reference/tag/merchandising/get/merchandising/products/product_id
        """

        result = await self._request("GET", f"/merchandising/products/{path_id(product_id, 'product id')}")
        if not isinstance(result, dict) or "reserved_for_live" not in result:
            raise WhatnotApiError(INVALID_RESPONSE)
        return result

    async def sell_on_profile_shop(self, product_id: str) -> dict[str, Any]:
        """POST /merchandising/products/{product_id} with {"transaction_type": "buy_it_now",
        "reserve_for_live": false} -> MerchandiseProductResponse. Publishes a draft product; rejected
        (422, ``errors`` lists what to fix) unless every variant is priced and has inventory, and the
        product has a description, an image and, where the market needs them, dimensions.
        https://developers.whatnot.com/api-reference/tag/merchandising/post/merchandising/products/product_id
        """

        result = await self._request(
            "POST", f"/merchandising/products/{path_id(product_id, 'product id')}",
            json_body={"transaction_type": "buy_it_now", "reserve_for_live": False})
        if not isinstance(result, dict):
            raise WhatnotApiError(INVALID_RESPONSE)
        return result

    # --- Orders ----------------------------------------------------------

    async def get_order(self, order_id: str) -> dict[str, Any]:
        """GET /orders/{order_id} -> Order {id, status (pending | pending_fulfillment | completed |
        cancelled | failed), amounts {subtotal, shipping, tax, applied_discount, total}, created_at,
        cancelled_at, ...}. There is no fee field on an order.
        https://developers.whatnot.com/api-reference/tag/orders/get/orders/order_id
        """

        order = await self._request("GET", f"/orders/{path_id(order_id, 'order id')}")
        if not isinstance(order, dict) or str(order.get("id") or "") != str(order_id):
            raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot returned a different order")
        return order

    async def list_order_items(self, order_id: str) -> list[dict[str, Any]]:
        """GET /orders/{order_id}/items -> page of OrderItem {id, order_id, product_id, variant_id,
        product_external_id, quantity, unit_price {amount, currency}, price_includes_tax, shipment_id}.
        https://developers.whatnot.com/api-reference/tag/orders/get/orders/order_id/items
        """

        rows, complete = await self._pages(f"/orders/{path_id(order_id, 'order id')}/items", max_pages=4)
        if not complete:
            raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot order has too many items")
        return rows

    async def list_recent_orders(self, *, max_pages: int) -> tuple[list[dict[str, Any]], bool]:
        """GET /orders, newest first (the default). The documentation offers no date or status filter.
        https://developers.whatnot.com/api-reference/tag/orders/get/orders
        """

        return await self._pages("/orders", max_pages=max_pages)

    # --- Fees (financial report) ------------------------------------------

    async def request_financial_report(self, *, start: str, end: str) -> dict[str, Any]:
        """POST /reports with {"report_parameters": {"report_type": "seller_financial_report",
        "start_date", "end_date"}} -> 201 Report {id, status, report_url}. "When an identical request
        is already in flight or recently completed, that existing run is returned instead of starting a
        new one", so this is safe to repeat.
        https://developers.whatnot.com/api-reference/tag/reports-and-statements/post/reports
        """

        report = await self._request(
            "POST", "/reports", expected=(201, 200),
            json_body={"report_parameters": {"report_type": "seller_financial_report",
                                             "start_date": start, "end_date": end}})
        if not isinstance(report, dict) or not isinstance(report.get("id"), str):
            raise WhatnotApiError(INVALID_RESPONSE)
        return report

    async def get_report(self, report_id: str) -> dict[str, Any]:
        """GET /reports/{report_id} -> Report; ``report_url`` is null until status is ``completed``.
        https://developers.whatnot.com/api-reference/tag/reports-and-statements/get/reports/report_id
        """

        if not re.fullmatch(r"[0-9a-fA-F-]{36}", str(report_id)):
            raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot returned an invalid report id")
        report = await self._request("GET", f"/reports/{report_id}")
        if not isinstance(report, dict):
            raise WhatnotApiError(INVALID_RESPONSE)
        return report

    async def download_report(self, report_url: str) -> str:
        """Download a completed report's CSV from its presigned ``report_url``.
        https://developers.whatnot.com/reports ("report_url becomes a presigned CSV download link")
        The link's host is not documented, so the API token is never sent to it.
        """

        parts = urlsplit(str(report_url or ""))
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
            raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot returned an unusable report link")
        try:
            response = await self._send("GET", report_url, authorised=False)
        except httpx.TimeoutException:
            raise WhatnotApiError(TIMEOUT, retryable=True) from None
        except httpx.HTTPError:
            raise WhatnotApiError(NETWORK, retryable=True) from None
        if response.status_code != 200:
            raise WhatnotApiError(SERVER_ERROR if response.status_code >= 500 else UNEXPECTED_STATUS,
                                  status_code=response.status_code, retryable=response.status_code >= 500)
        if len(response.content) > MAX_REPORT_BYTES:
            raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot report is too large")
        try:
            return response.content.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise WhatnotApiError(INVALID_RESPONSE, detail="Whatnot report is not UTF-8 text") from None


_client: WhatnotClient | None = None
_client_token: str | None = None


def whatnot_client(settings: Any) -> WhatnotClient:
    """The process-wide client (one pacer for every caller). Raises WHATNOT_NOT_CONFIGURED without a token."""

    global _client, _client_token
    token = (getattr(settings, "whatnot_api_token", None) or "").strip()
    if not token:
        raise WhatnotApiError(NOT_CONFIGURED, detail="The Whatnot API token is not set")
    if _client is None or _client_token != token:
        _client, _client_token = WhatnotClient(api_token=token), token
    return _client
