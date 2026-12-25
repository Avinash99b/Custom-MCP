"""Stripe connector plugin (secret / restricted key auth, ``api_key`` mode).

The host loads this module as the isolated package ``mcp_plugin_stripe`` and
resolves ``StripePlugin`` from the manifest entry ``plugin:StripePlugin``. The
owner supplies one Stripe **secret** key (``sk_...``) or **restricted** key
(``rk_...``); the core stores it at ``core.api_key`` and this plugin sends it as
``Authorization: Bearer <key>`` to the Stripe REST API (``https://api.stripe.com/v1``).

Design notes
------------
* Stripe expects ``application/x-www-form-urlencoded`` request bodies with
  bracket notation for nested objects/arrays (``metadata[order_id]``,
  ``items[0][price]``). :func:`_form_encode` recursively flattens a Python
  mapping/list into that notation.
* Every network call funnels through the single module-level :func:`_request`
  helper, always with a finite timeout, so tests can monkeypatch exactly one
  symbol and no call can hang a worker thread.
* Object ids are validated against a strict regex and URL-quoted before being
  interpolated, so an argument can never reshape a request path.
* The tool set is table driven and does not depend on credentials, so
  ``list_tools()`` is fast and always works.
* No key, ``client_secret`` or other credential is ever copied into a tool
  result, description, schema, storage value or log line.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import requests

from mcp_plugin_sdk import (
    AuthMode,
    ConnectResult,
    MCPPlugin,
    PluginContext,
    Status,
    Tool,
    ToolResult,
)

#: Reserved scoped secret key the core writes before ``on_api_key_set``.
CORE_API_KEY = "core.api_key"

#: Environment override for the Stripe API base URL (read at call time).
BASE_URL_ENV = "CUSTOM_MCP_STRIPE_BASE_URL"
DEFAULT_BASE_URL = "https://api.stripe.com/v1"

#: HTTP timeouts. The host kills a tool call at 30 s, so these stay clearly
#: below it (including the wait for a per-plugin slot) to avoid abandoning a
#: worker that `requests` would otherwise still hold open.
HTTP_TIMEOUT = 20.0
WRITE_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

#: Result/output bounds.
MAX_OUTPUT_CHARS = 150_000
MAX_ERROR_CHARS = 300

#: Page-size defaults and cap.
DEFAULT_LIMIT = 10
MAX_LIMIT = 100

_MAX_AMOUNT = 99_999_999

_AUTH_EXPIRED = "auth_expired"
_NOT_FOUND = "not_found"
_CONFLICT = "conflict"
_RATE_LIMITED = "rate_limited"
_UPSTREAM_ERROR = "upstream_error"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_INVALID_ARGUMENTS = "invalid_arguments"

#: Stripe object ids are opaque ``[A-Za-z0-9_]`` tokens like ``cus_ABC123``.
_ID_RE = re.compile(r"[A-Za-z0-9_]{1,120}")
_CURRENCY_RE = re.compile(r"[a-z]{3}")

_REFUND_REASONS = ("duplicate", "fraudulent", "requested_by_customer")
_CANCELLATION_REASONS = ("duplicate", "fraudulent", "requested_by_customer", "abandoned")
_INVOICE_STATUSES = ("draft", "open", "paid", "uncollectible", "void")
_SUBSCRIPTION_STATUSES = (
    "active",
    "past_due",
    "unpaid",
    "canceled",
    "incomplete",
    "incomplete_expired",
    "trialing",
    "all",
)


class _Fail(Exception):
    """An expected, structured tool failure."""

    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


# --------------------------------------------------------------------------
# HTTP plumbing
# --------------------------------------------------------------------------


def _base_url() -> str:
    """Return the Stripe API base URL without a trailing slash."""
    return os.environ.get(BASE_URL_ENV, DEFAULT_BASE_URL).rstrip("/")


def _form_encode(data: dict[str, Any]) -> dict[str, str]:
    """Recursively flatten ``data`` into Stripe's bracket-notation form fields.

    ``{"metadata": {"order_id": "A-1"}, "items": [{"price": "price_1"}]}``
    becomes ``metadata[order_id]=A-1`` and ``items[0][price]=price_1``. Booleans
    become ``true``/``false``; ``None`` values are dropped.
    """
    out: dict[str, str] = {}
    _flatten("", data, out)
    return out


def _flatten(prefix: str, value: Any, out: dict[str, str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if item is None:
                continue
            child = f"{prefix}[{key}]" if prefix else str(key)
            _flatten(child, item, out)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            if item is None:
                continue
            _flatten(f"{prefix}[{index}]", item, out)
    elif isinstance(value, bool):
        out[prefix] = "true" if value else "false"
    elif value is not None:
        out[prefix] = str(value)


def _request(
    method: str,
    path: str,
    *,
    token: str,
    params: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    timeout: float = HTTP_TIMEOUT,
) -> requests.Response:
    """Perform one Stripe API call.

    Every network call in this plugin funnels through this single helper so a
    test can monkeypatch it without touching ``requests`` itself. The key is
    sent only in the ``Authorization`` header, never in a body or query string.
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    body: dict[str, str] | None = None
    if data is not None:
        body = _form_encode(data)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    return requests.request(
        method,
        f"{_base_url()}{path}",
        params=params,
        data=body,
        headers=headers,
        timeout=timeout,
    )


def _decode_payload(response: Any) -> dict[str, Any] | None:
    """Return a JSON object body, or ``None`` when missing/malformed."""
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _clip(text: str, limit: int = MAX_ERROR_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _error_message(payload: dict[str, Any] | None) -> str:
    """Return Stripe's safe ``error.message`` (clipped), or an empty string."""
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return _clip(error["message"])
    return ""


def _map_status(code: int, payload: dict[str, Any] | None) -> _Fail:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        return _Fail(
            _AUTH_EXPIRED,
            "Stripe rejected the API key, or it lacks the required permission. "
            "Check the key and its scopes.",
        )
    if code == 404:
        return _Fail(_NOT_FOUND, "The requested Stripe resource was not found.")
    if code == 409:
        return _Fail(_CONFLICT, "The request conflicts with the current state of the resource.")
    if code == 429:
        return _Fail(_RATE_LIMITED, "The Stripe API rate limit was hit.", True)
    if code >= 500:
        return _Fail(_UPSTREAM_UNAVAILABLE, "The Stripe API is unavailable.", True)
    detail = _error_message(payload)
    suffix = f": {detail}" if detail else ""
    return _Fail(_UPSTREAM_ERROR, f"Stripe returned status {code}{suffix}")


def _bound_output(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep tool results bounded so one call cannot flood the caller."""
    text = json.dumps(payload, default=str)
    if len(text) <= MAX_OUTPUT_CHARS:
        return payload
    return {
        "truncated": True,
        "original_size_chars": len(text),
        "preview": text[:MAX_OUTPUT_CHARS],
        "hint": "Result was too large. Lower the limit or paginate with starting_after.",
    }


# --------------------------------------------------------------------------
# Argument validation helpers
# --------------------------------------------------------------------------


def _req_str(args: dict[str, Any], key: str, *, max_len: int = 500) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    return value


def _opt_str(args: dict[str, Any], key: str, *, max_len: int = 500) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a string.")
    if not value.strip():
        return None
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    return value


def _int_arg(
    args: dict[str, Any],
    key: str,
    default: int | None = None,
    *,
    lo: int = 1,
    hi: int = 1_000_000_000,
) -> int:
    value = args.get(key, default)
    if value is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' is required.")
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an integer between {lo} and {hi}.")
    return value


def _limit_arg(args: dict[str, Any], key: str = "limit") -> int:
    """Return a page size, clamping to ``MAX_LIMIT`` defensively."""
    value = args.get(key, DEFAULT_LIMIT)
    if value is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' is required.")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an integer of at least 1.")
    return min(value, MAX_LIMIT)


def _bool_arg(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


def _enum_arg(args: dict[str, Any], key: str, allowed: tuple[str, ...]) -> str:
    value = args.get(key)
    if not isinstance(value, str) or value not in allowed:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be one of: {', '.join(allowed)}.")
    return value


def _id_arg(args: dict[str, Any], key: str) -> str:
    """Return a validated Stripe object id."""
    value = _req_str(args, key, max_len=120)
    if _ID_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a Stripe object id (letters, digits and '_').",
        )
    return value


def _opt_id(args: dict[str, Any], key: str) -> str | None:
    if args.get(key) is None:
        return None
    return _id_arg(args, key)


def _currency_arg(args: dict[str, Any], key: str) -> str:
    value = _req_str(args, key, max_len=6).lower()
    if _CURRENCY_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a 3-letter ISO currency code like 'usd'.")
    return value


def _metadata_arg(args: dict[str, Any], key: str = "metadata") -> dict[str, str] | None:
    """Validate and normalize a Stripe metadata object (string values only)."""
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, dict) or not value:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty object.")
    if len(value) > 50:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' may hold at most 50 keys.")
    out: dict[str, str] = {}
    for item_key, item_value in value.items():
        if not isinstance(item_key, str) or not item_key or len(item_key) > 40:
            raise _Fail(
                _INVALID_ARGUMENTS,
                "'metadata' keys must be non-empty strings of at most 40 characters.",
            )
        if item_value is None:
            continue
        if not isinstance(item_value, (str, int, float, bool)):
            raise _Fail(_INVALID_ARGUMENTS, f"Metadata value for '{item_key}' must be a scalar.")
        out[item_key] = str(item_value)
    return out or None


def _pagination_params(args: dict[str, Any]) -> dict[str, Any]:
    """Build the shared ``limit``/cursor query parameters for a list call."""
    params: dict[str, Any] = {"limit": _limit_arg(args)}
    starting = _opt_id(args, "starting_after")
    if starting is not None:
        params["starting_after"] = starting
    ending = _opt_id(args, "ending_before")
    if ending is not None:
        params["ending_before"] = ending
    return params


def _path_id(value: str) -> str:
    """URL-quote a validated id before it is interpolated into a path."""
    return quote(value, safe="")


def _bool_value(value: bool) -> str:
    return "true" if value else "false"


# --------------------------------------------------------------------------
# Result shaping
# --------------------------------------------------------------------------

_CUSTOMER_FIELDS = (
    "id",
    "object",
    "email",
    "name",
    "description",
    "created",
    "delinquent",
    "metadata",
)
_PAYMENT_INTENT_FIELDS = (
    "id",
    "object",
    "amount",
    "amount_received",
    "currency",
    "status",
    "customer",
    "payment_method",
    "description",
    "created",
    "metadata",
)
_CHARGE_FIELDS = (
    "id",
    "object",
    "amount",
    "amount_refunded",
    "currency",
    "status",
    "paid",
    "refunded",
    "customer",
    "payment_intent",
    "description",
    "created",
)
_REFUND_FIELDS = (
    "id",
    "object",
    "amount",
    "currency",
    "status",
    "charge",
    "payment_intent",
    "reason",
    "created",
)
_INVOICE_FIELDS = (
    "id",
    "object",
    "number",
    "customer",
    "status",
    "total",
    "amount_due",
    "amount_paid",
    "currency",
    "subscription",
    "created",
)
_SUBSCRIPTION_FIELDS = (
    "id",
    "object",
    "customer",
    "status",
    "current_period_start",
    "current_period_end",
    "cancel_at_period_end",
    "created",
)
_PRODUCT_FIELDS = ("id", "object", "name", "description", "active", "created")
_PRICE_FIELDS = (
    "id",
    "object",
    "product",
    "unit_amount",
    "currency",
    "active",
    "recurring",
    "type",
    "created",
)
_EVENT_FIELDS = ("id", "object", "type", "created", "api_version", "livemode")
_PAYMENT_LINK_FIELDS = ("id", "object", "url", "active", "currency", "created")


def _summary(obj: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    """Return only the whitelisted fields of one Stripe object."""
    if not isinstance(obj, dict):
        return {}
    return {key: obj[key] for key in fields if key in obj}


def _list_result(payload: dict[str, Any], key: str, fields: tuple[str, ...]) -> dict[str, Any]:
    """Summarize a Stripe list response (``data`` + ``has_more``)."""
    raw = payload.get("data")
    items = (
        [_summary(item, fields) for item in raw if isinstance(item, dict)]
        if isinstance(raw, list)
        else []
    )
    return {
        key: items,
        "count": len(items),
        "has_more": bool(payload.get("has_more")),
    }


# --------------------------------------------------------------------------
# JSON-Schema helpers (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _i(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "integer", "description": desc, **extra}


def _b(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "boolean", "description": desc, **extra}


def _o(desc: str) -> dict[str, Any]:
    return {"type": "object", "description": desc}


def _e(desc: str, values: tuple[str, ...], **extra: Any) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": desc, **extra}


def _id_prop(desc: str) -> dict[str, Any]:
    return _s(desc, pattern="^[A-Za-z0-9_]{1,120}$")


def _limit_prop() -> dict[str, Any]:
    return _i(
        f"Number of objects to return (default {DEFAULT_LIMIT}, max {MAX_LIMIT}).",
        minimum=1,
        maximum=MAX_LIMIT,
        default=DEFAULT_LIMIT,
    )


def _pagination_props() -> dict[str, Any]:
    return {
        "limit": _limit_prop(),
        "starting_after": _id_prop("Cursor: return objects after this id (from the last page)."),
        "ending_before": _id_prop("Cursor: return objects before this object id."),
    }


def _metadata_prop() -> dict[str, Any]:
    return {
        "type": "object",
        "description": "Key/value metadata to attach (string values, max 50 keys).",
        "additionalProperties": {"type": ["string", "number", "boolean"]},
    }


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


_TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "whoami",
        "Report the auth mode and whether a Stripe key is stored, and whether the last "
        "probe succeeded. Never returns any part of the key.",
        dict,
    ),
    _Tool(
        "get_balance",
        "Get the account balance (available and pending amounts per currency, and "
        "livemode). Read-only.",
        dict,
    ),
    _Tool(
        "list_customers",
        "List customers, newest first. Filter by exact 'email'; paginate with the cursor "
        "fields.",
        lambda: {**_pagination_props(), "email": _s("Filter by exact customer email.")},
    ),
    _Tool(
        "get_customer",
        "Get one customer by id (email, name, description, balance, metadata).",
        lambda: {"customer": _id_prop("Customer id ('cus_...').")},
        ("customer",),
    ),
    _Tool(
        "create_customer",
        "Create a Stripe customer. A customer groups payment methods and subscriptions; "
        "creating one moves no money.",
        lambda: {
            "email": _s("Customer email address."),
            "name": _s("Customer full name."),
            "description": _s("Arbitrary description shown in the Dashboard."),
            "metadata": _metadata_prop(),
        },
    ),
    _Tool(
        "update_customer",
        "Update a customer's email, name, description and/or metadata. Only supplied "
        "fields change.",
        lambda: {
            "customer": _id_prop("Customer id ('cus_...')."),
            "email": _s("New email address."),
            "name": _s("New full name."),
            "description": _s("New description."),
            "metadata": _metadata_prop(),
        },
        ("customer",),
    ),
    _Tool(
        "list_payment_intents",
        "List PaymentIntents (payments), newest first, optionally filtered by customer.",
        lambda: {
            **_pagination_props(),
            "customer": _id_prop("Only intents for this customer id."),
        },
    ),
    _Tool(
        "get_payment_intent",
        "Get one PaymentIntent by id (amount, currency, status, customer, metadata).",
        lambda: {"payment_intent": _id_prop("PaymentIntent id ('pi_...').")},
        ("payment_intent",),
    ),
    _Tool(
        "create_payment_intent",
        "Create a PaymentIntent (a payment to confirm later). 'amount' is in the smallest "
        "currency unit (e.g. cents). Not destructive by itself, but DESTRUCTIVE when "
        "confirm=true, which immediately attempts the charge.",
        lambda: {
            "amount": _i(
                "Amount in the smallest currency unit (e.g. 1000 = $10.00).",
                minimum=1,
                maximum=_MAX_AMOUNT,
            ),
            "currency": _s(
                "ISO 4217 lowercase currency code, e.g. 'usd'.",
                minLength=3,
                maxLength=3,
                pattern="^[a-z]{3}$",
            ),
            "customer": _id_prop("Customer id to charge (optional)."),
            "payment_method": _id_prop("Payment method id to use, e.g. 'pm_...' (optional)."),
            "description": _s("Description shown on the payment."),
            "confirm": _b("DESTRUCTIVE when true: confirm and attempt the payment now."),
            "metadata": _metadata_prop(),
        },
        ("amount", "currency"),
    ),
    _Tool(
        "confirm_payment_intent",
        "DESTRUCTIVE: confirm a PaymentIntent and attempt to charge the payment method "
        "immediately. Money may move and this cannot be undone (reverse with create_refund).",
        lambda: {
            "payment_intent": _id_prop("PaymentIntent id ('pi_...')."),
            "payment_method": _id_prop("Payment method id to charge (optional)."),
            "return_url": _s("URL to redirect to after authentication (needed by some methods)."),
        },
        ("payment_intent",),
    ),
    _Tool(
        "cancel_payment_intent",
        "DESTRUCTIVE: cancel a PaymentIntent that has not succeeded, preventing the "
        "pending charge. Cannot be undone.",
        lambda: {
            "payment_intent": _id_prop("PaymentIntent id ('pi_...')."),
            "cancellation_reason": _e(
                "Optional reason shown to the customer.", _CANCELLATION_REASONS
            ),
        },
        ("payment_intent",),
    ),
    _Tool(
        "list_charges",
        "List charges, newest first, optionally filtered by customer.",
        lambda: {
            **_pagination_props(),
            "customer": _id_prop("Only charges for this customer id."),
        },
    ),
    _Tool(
        "get_charge",
        "Get one charge by id (amount, currency, status, paid, refunded, customer).",
        lambda: {"charge": _id_prop("Charge id ('ch_...').")},
        ("charge",),
    ),
    _Tool(
        "create_refund",
        "DESTRUCTIVE: refund a charge or PaymentIntent. Money moves back to the customer "
        "and cannot be undone. Provide exactly one of 'charge' or 'payment_intent'.",
        lambda: {
            "charge": _id_prop("Charge id ('ch_...') to refund."),
            "payment_intent": _id_prop("PaymentIntent id ('pi_...') to refund."),
            "amount": _i(
                "Partial refund amount in the smallest currency unit (default: full amount).",
                minimum=1,
                maximum=_MAX_AMOUNT,
            ),
            "reason": _e("Reason for the refund.", _REFUND_REASONS),
            "metadata": _metadata_prop(),
        },
    ),
    _Tool(
        "list_invoices",
        "List invoices, newest first, optionally filtered by customer and status.",
        lambda: {
            **_pagination_props(),
            "customer": _id_prop("Only invoices for this customer id."),
            "status": _e("Only invoices with this status.", _INVOICE_STATUSES),
        },
    ),
    _Tool(
        "get_invoice",
        "Get one invoice by id (number, customer, status, totals, currency).",
        lambda: {"invoice": _id_prop("Invoice id ('in_...').")},
        ("invoice",),
    ),
    _Tool(
        "list_subscriptions",
        "List subscriptions, newest first, optionally filtered by customer, status or price.",
        lambda: {
            **_pagination_props(),
            "customer": _id_prop("Only subscriptions for this customer id."),
            "status": _e("Only subscriptions with this status.", _SUBSCRIPTION_STATUSES),
            "price": _id_prop("Only subscriptions that use this price id."),
        },
    ),
    _Tool(
        "get_subscription",
        "Get one subscription by id (customer, status, current period, cancellation flag).",
        lambda: {"subscription": _id_prop("Subscription id ('sub_...').")},
        ("subscription",),
    ),
    _Tool(
        "cancel_subscription",
        "DESTRUCTIVE: cancel a subscription immediately. Cannot be undone; the customer "
        "loses access.",
        lambda: {
            "subscription": _id_prop("Subscription id ('sub_...')."),
            "invoice_now": _b("Finalize and invoice unbilled usage immediately."),
            "prorate": _b("Prorate the final invoice."),
        },
        ("subscription",),
    ),
    _Tool(
        "list_products",
        "List products, newest first, optionally filtered by active state.",
        lambda: {**_pagination_props(), "active": _b("Filter by active state.")},
    ),
    _Tool(
        "list_prices",
        "List prices, newest first, optionally filtered by product, active state or currency.",
        lambda: {
            **_pagination_props(),
            "product": _id_prop("Only prices for this product id."),
            "active": _b("Filter by active state."),
            "currency": _s("Filter by 3-letter currency code, e.g. 'usd'."),
        },
    ),
    _Tool(
        "list_events",
        "List recent events (the account activity log), newest first, optionally filtered "
        "by event type.",
        lambda: {
            **_pagination_props(),
            "type": _s("Only events of this type, e.g. 'invoice.paid'."),
        },
    ),
    _Tool(
        "create_payment_link",
        "Create a shareable Payment Link that sells a price at a configurable quantity. "
        "Anyone with the URL can pay; nothing is charged until the link is visited.",
        lambda: {
            "price": _id_prop("Price id ('price_...') to sell."),
            "quantity": _i(
                "Quantity of the price per purchase (default 1).",
                minimum=1,
                maximum=999_999,
                default=1,
            ),
            "metadata": _metadata_prop(),
        },
        ("price",),
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class StripePlugin(MCPPlugin):
    """A Stripe connector backed by one stored secret or restricted key."""

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self._statuses: dict[str, Status] = {}

    # --- required methods --------------------------------------------

    def auth_methods(self) -> list[AuthMode]:
        return [AuthMode.API_KEY]

    def list_tools(self) -> list[Tool]:
        return [
            Tool(
                name=spec.name,
                description=spec.description,
                input_schema={
                    "type": "object",
                    "properties": spec.props(),
                    "required": list(spec.required),
                    "additionalProperties": False,
                },
            )
            for spec in _TOOLS
        ]

    def connect(self) -> ConnectResult:
        if self._api_key() is None:
            self._statuses[self.ctx.account_id] = Status.NOT_CONNECTED
            return ConnectResult(status=Status.NOT_CONNECTED, message="No Stripe API key.")
        status = self._probe()
        self._statuses[self.ctx.account_id] = status
        messages = {
            Status.CONNECTED: "Connected with the stored Stripe key.",
            Status.AUTH_EXPIRED: "Stripe rejected the API key.",
            Status.ERROR: "The Stripe API is unavailable.",
        }
        return ConnectResult(status=status, message=messages.get(status))

    def ping(self) -> Status:
        if self._api_key() is None:
            self._statuses[self.ctx.account_id] = Status.NOT_CONNECTED
            return Status.NOT_CONNECTED
        status = self._probe()
        self._statuses[self.ctx.account_id] = status
        return status

    def invoke_tool(self, name: str, args: dict[str, Any]) -> ToolResult:
        if name not in _TOOL_NAMES:
            return ToolResult.failure(_NOT_FOUND, f"Unknown tool: {name}")
        if not isinstance(args, dict):
            return ToolResult.failure(_INVALID_ARGUMENTS, "Arguments must be an object.")
        try:
            result = getattr(self, f"_tool_{name}")(args)
        except _Fail as failure:
            return ToolResult.failure(failure.code, failure.message, failure.retryable)
        return ToolResult.success(_bound_output(result))

    # --- credential helpers ------------------------------------------

    def _api_key(self) -> str | None:
        key = self.ctx.secrets.get(CORE_API_KEY)
        return key if isinstance(key, str) and key else None

    def _require_key(self) -> str:
        key = self._api_key()
        if key is None:
            raise _Fail(_AUTH_EXPIRED, "No Stripe API key is stored. Connect the plugin.")
        return key

    # --- connection probe --------------------------------------------

    def _probe(self) -> Status:
        token = self._api_key()
        if token is None:
            return Status.NOT_CONNECTED
        try:
            response = _request("GET", "/balance", token=token, timeout=PROBE_TIMEOUT)
            code = int(response.status_code)
        except requests.RequestException:
            return Status.ERROR
        if 200 <= code < 300:
            return Status.CONNECTED
        if code in (401, 403):
            return Status.AUTH_EXPIRED
        return Status.ERROR

    # --- upstream plumbing -------------------------------------------

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        timeout: float = HTTP_TIMEOUT,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        """Call the Stripe API and return the JSON object body.

        Raises :class:`_Fail` for network errors, non-2xx statuses and malformed
        bodies. The credential is required before any request is made.
        """
        token = self._require_key()
        try:
            response = _request(
                method,
                path,
                token=token,
                params=params,
                data=data,
                timeout=timeout,
            )
            code = int(response.status_code)
        except requests.RequestException as exc:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "The Stripe API is unavailable.", True) from exc
        payload = _decode_payload(response)
        if not 200 <= code < 300:
            raise _map_status(code, payload)
        if payload is None:
            if allow_empty:
                return {}
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Stripe returned an invalid response.", True)
        return payload

    # --- tools --------------------------------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        present = self._api_key() is not None
        return {
            "mode": AuthMode.API_KEY.value,
            "connected": present and self._statuses.get(
                self.ctx.account_id, Status.NOT_CONNECTED
            ) is Status.CONNECTED,
            "credential_present": present,
        }

    def _tool_get_balance(self, args: dict[str, Any]) -> dict[str, Any]:
        payload = self._call("GET", "/balance")
        return {
            "livemode": payload.get("livemode"),
            "available": payload.get("available"),
            "pending": payload.get("pending"),
        }

    def _tool_list_customers(self, args: dict[str, Any]) -> dict[str, Any]:
        params = _pagination_params(args)
        email = _opt_str(args, "email", max_len=320)
        if email is not None:
            params["email"] = email
        payload = self._call("GET", "/customers", params=params)
        return _list_result(payload, "customers", _CUSTOMER_FIELDS)

    def _tool_get_customer(self, args: dict[str, Any]) -> dict[str, Any]:
        customer_id = _path_id(_id_arg(args, "customer"))
        payload = self._call("GET", f"/customers/{customer_id}")
        return {"customer": _summary(payload, _CUSTOMER_FIELDS)}

    def _tool_create_customer(self, args: dict[str, Any]) -> dict[str, Any]:
        data = self._customer_writable_fields(args)
        payload = self._call("POST", "/customers", data=data or None, timeout=WRITE_TIMEOUT)
        return {"customer": _summary(payload, _CUSTOMER_FIELDS)}

    def _tool_update_customer(self, args: dict[str, Any]) -> dict[str, Any]:
        customer_id = _path_id(_id_arg(args, "customer"))
        data = self._customer_writable_fields(args)
        if not data:
            raise _Fail(_INVALID_ARGUMENTS, "Provide at least one field to update.")
        payload = self._call(
            "POST", f"/customers/{customer_id}", data=data, timeout=WRITE_TIMEOUT
        )
        return {"customer": _summary(payload, _CUSTOMER_FIELDS)}

    @staticmethod
    def _customer_writable_fields(args: dict[str, Any]) -> dict[str, Any]:
        data: dict[str, Any] = {}
        for key in ("email", "name", "description"):
            value = _opt_str(args, key, max_len=500)
            if value is not None:
                data[key] = value
        metadata = _metadata_arg(args)
        if metadata is not None:
            data["metadata"] = metadata
        return data

    def _tool_list_payment_intents(self, args: dict[str, Any]) -> dict[str, Any]:
        params = _pagination_params(args)
        customer = _opt_id(args, "customer")
        if customer is not None:
            params["customer"] = customer
        payload = self._call("GET", "/payment_intents", params=params)
        return _list_result(payload, "payment_intents", _PAYMENT_INTENT_FIELDS)

    def _tool_get_payment_intent(self, args: dict[str, Any]) -> dict[str, Any]:
        intent = _path_id(_id_arg(args, "payment_intent"))
        payload = self._call("GET", f"/payment_intents/{intent}")
        return {"payment_intent": _summary(payload, _PAYMENT_INTENT_FIELDS)}

    def _tool_create_payment_intent(self, args: dict[str, Any]) -> dict[str, Any]:
        data: dict[str, Any] = {
            "amount": _int_arg(args, "amount", None, lo=1, hi=_MAX_AMOUNT),
            "currency": _currency_arg(args, "currency"),
        }
        self._add_optional_intent_fields(args, data)
        payload = self._call("POST", "/payment_intents", data=data, timeout=WRITE_TIMEOUT)
        return {"payment_intent": _summary(payload, _PAYMENT_INTENT_FIELDS)}

    @staticmethod
    def _add_optional_intent_fields(args: dict[str, Any], data: dict[str, Any]) -> None:
        customer = _opt_id(args, "customer")
        if customer is not None:
            data["customer"] = customer
        payment_method = _opt_id(args, "payment_method")
        if payment_method is not None:
            data["payment_method"] = payment_method
        description = _opt_str(args, "description", max_len=500)
        if description is not None:
            data["description"] = description
        if args.get("confirm") is not None:
            data["confirm"] = _bool_arg(args, "confirm", False)
        metadata = _metadata_arg(args)
        if metadata is not None:
            data["metadata"] = metadata

    def _tool_confirm_payment_intent(self, args: dict[str, Any]) -> dict[str, Any]:
        intent = _path_id(_id_arg(args, "payment_intent"))
        data: dict[str, Any] = {}
        payment_method = _opt_id(args, "payment_method")
        if payment_method is not None:
            data["payment_method"] = payment_method
        return_url = _opt_str(args, "return_url", max_len=2048)
        if return_url is not None:
            data["return_url"] = return_url
        payload = self._call(
            "POST", f"/payment_intents/{intent}/confirm", data=data or None, timeout=WRITE_TIMEOUT
        )
        return {"payment_intent": _summary(payload, _PAYMENT_INTENT_FIELDS)}

    def _tool_cancel_payment_intent(self, args: dict[str, Any]) -> dict[str, Any]:
        intent = _path_id(_id_arg(args, "payment_intent"))
        data: dict[str, Any] = {}
        if args.get("cancellation_reason") is not None:
            data["cancellation_reason"] = _enum_arg(
                args, "cancellation_reason", _CANCELLATION_REASONS
            )
        payload = self._call(
            "POST", f"/payment_intents/{intent}/cancel", data=data or None, timeout=WRITE_TIMEOUT
        )
        return {"payment_intent": _summary(payload, _PAYMENT_INTENT_FIELDS)}

    def _tool_list_charges(self, args: dict[str, Any]) -> dict[str, Any]:
        params = _pagination_params(args)
        customer = _opt_id(args, "customer")
        if customer is not None:
            params["customer"] = customer
        payload = self._call("GET", "/charges", params=params)
        return _list_result(payload, "charges", _CHARGE_FIELDS)

    def _tool_get_charge(self, args: dict[str, Any]) -> dict[str, Any]:
        charge = _path_id(_id_arg(args, "charge"))
        payload = self._call("GET", f"/charges/{charge}")
        return {"charge": _summary(payload, _CHARGE_FIELDS)}

    def _tool_create_refund(self, args: dict[str, Any]) -> dict[str, Any]:
        charge = _opt_id(args, "charge")
        intent = _opt_id(args, "payment_intent")
        if (charge is None) == (intent is None):
            raise _Fail(_INVALID_ARGUMENTS, "Provide exactly one of 'charge' or 'payment_intent'.")
        data: dict[str, Any] = {}
        if charge is not None:
            data["charge"] = charge
        if intent is not None:
            data["payment_intent"] = intent
        if args.get("amount") is not None:
            data["amount"] = _int_arg(args, "amount", None, lo=1, hi=_MAX_AMOUNT)
        if args.get("reason") is not None:
            data["reason"] = _enum_arg(args, "reason", _REFUND_REASONS)
        metadata = _metadata_arg(args)
        if metadata is not None:
            data["metadata"] = metadata
        payload = self._call("POST", "/refunds", data=data, timeout=WRITE_TIMEOUT)
        return {"refund": _summary(payload, _REFUND_FIELDS)}

    def _tool_list_invoices(self, args: dict[str, Any]) -> dict[str, Any]:
        params = _pagination_params(args)
        customer = _opt_id(args, "customer")
        if customer is not None:
            params["customer"] = customer
        if args.get("status") is not None:
            params["status"] = _enum_arg(args, "status", _INVOICE_STATUSES)
        payload = self._call("GET", "/invoices", params=params)
        return _list_result(payload, "invoices", _INVOICE_FIELDS)

    def _tool_get_invoice(self, args: dict[str, Any]) -> dict[str, Any]:
        invoice = _path_id(_id_arg(args, "invoice"))
        payload = self._call("GET", f"/invoices/{invoice}")
        return {"invoice": _summary(payload, _INVOICE_FIELDS)}

    def _tool_list_subscriptions(self, args: dict[str, Any]) -> dict[str, Any]:
        params = _pagination_params(args)
        customer = _opt_id(args, "customer")
        if customer is not None:
            params["customer"] = customer
        price = _opt_id(args, "price")
        if price is not None:
            params["price"] = price
        if args.get("status") is not None:
            params["status"] = _enum_arg(args, "status", _SUBSCRIPTION_STATUSES)
        payload = self._call("GET", "/subscriptions", params=params)
        return _list_result(payload, "subscriptions", _SUBSCRIPTION_FIELDS)

    def _tool_get_subscription(self, args: dict[str, Any]) -> dict[str, Any]:
        subscription = _path_id(_id_arg(args, "subscription"))
        payload = self._call("GET", f"/subscriptions/{subscription}")
        return {"subscription": _summary(payload, _SUBSCRIPTION_FIELDS)}

    def _tool_cancel_subscription(self, args: dict[str, Any]) -> dict[str, Any]:
        subscription = _path_id(_id_arg(args, "subscription"))
        params: dict[str, Any] = {}
        if args.get("invoice_now") is not None:
            params["invoice_now"] = _bool_value(_bool_arg(args, "invoice_now", False))
        if args.get("prorate") is not None:
            params["prorate"] = _bool_value(_bool_arg(args, "prorate", False))
        payload = self._call(
            "DELETE",
            f"/subscriptions/{subscription}",
            params=params or None,
            timeout=WRITE_TIMEOUT,
        )
        return {"subscription": _summary(payload, _SUBSCRIPTION_FIELDS), "canceled": True}

    def _tool_list_products(self, args: dict[str, Any]) -> dict[str, Any]:
        params = _pagination_params(args)
        if args.get("active") is not None:
            params["active"] = _bool_value(_bool_arg(args, "active", True))
        payload = self._call("GET", "/products", params=params)
        return _list_result(payload, "products", _PRODUCT_FIELDS)

    def _tool_list_prices(self, args: dict[str, Any]) -> dict[str, Any]:
        params = _pagination_params(args)
        product = _opt_id(args, "product")
        if product is not None:
            params["product"] = product
        if args.get("active") is not None:
            params["active"] = _bool_value(_bool_arg(args, "active", True))
        if args.get("currency") is not None:
            params["currency"] = _currency_arg(args, "currency")
        payload = self._call("GET", "/prices", params=params)
        return _list_result(payload, "prices", _PRICE_FIELDS)

    def _tool_list_events(self, args: dict[str, Any]) -> dict[str, Any]:
        params = _pagination_params(args)
        event_type = _opt_str(args, "type", max_len=120)
        if event_type is not None:
            params["type"] = event_type
        payload = self._call("GET", "/events", params=params)
        return _list_result(payload, "events", _EVENT_FIELDS)

    def _tool_create_payment_link(self, args: dict[str, Any]) -> dict[str, Any]:
        price = _id_arg(args, "price")
        quantity = _int_arg(args, "quantity", 1, lo=1, hi=999_999)
        data: dict[str, Any] = {"line_items": [{"price": price, "quantity": quantity}]}
        metadata = _metadata_arg(args)
        if metadata is not None:
            data["metadata"] = metadata
        payload = self._call("POST", "/payment_links", data=data, timeout=WRITE_TIMEOUT)
        return {"payment_link": _summary(payload, _PAYMENT_LINK_FIELDS)}
