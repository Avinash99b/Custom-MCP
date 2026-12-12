"""Unit tests for the ``stripe`` connector plugin.

The module is imported directly from ``plugin_examples/stripe`` and driven with an
in-memory storage/secret context. Every HTTP call is served by a monkeypatched
``_request`` helper (or a monkeypatched ``requests.request`` for the encoding
test), so nothing touches the network.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest
import requests
from jsonschema import Draft202012Validator

from mcp_plugin_sdk import AuthMode, PluginContext, Status

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "stripe"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

BASE_URL_ENV = "CUSTOM_MCP_STRIPE_BASE_URL"
BASE_URL = "https://stripe.test/v1"

TOOL_NAME_RE = re.compile(r"[a-zA-Z0-9_-]{1,64}")

EXPECTED_TOOLS = {
    "whoami",
    "get_balance",
    "list_customers",
    "get_customer",
    "create_customer",
    "update_customer",
    "list_payment_intents",
    "get_payment_intent",
    "create_payment_intent",
    "confirm_payment_intent",
    "cancel_payment_intent",
    "list_charges",
    "get_charge",
    "create_refund",
    "list_invoices",
    "get_invoice",
    "list_subscriptions",
    "get_subscription",
    "cancel_subscription",
    "list_products",
    "list_prices",
    "list_events",
    "create_payment_link",
}

DESTRUCTIVE_TOOLS = (
    "confirm_payment_intent",
    "cancel_payment_intent",
    "create_refund",
    "cancel_subscription",
)


class MemoryStorage:
    """Minimal in-memory implementation of the SDK ``Storage`` protocol."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.ttls: dict[str, int | None] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        self.values[key] = value
        self.ttls[key] = ttl

    def delete(self, key: str) -> bool:
        self.ttls.pop(key, None)
        if key in self.values:
            del self.values[key]
            return True
        return False

    def list_keys(self, prefix: str = "") -> list[str]:
        return sorted(key for key in self.values if key.startswith(prefix))


class FakeResponse:
    """A stand-in for ``requests.Response`` used by the HTTP helper."""

    def __init__(self, status_code: int, payload: Any = None, *, json_raises: bool = False) -> None:
        self.status_code = status_code
        self._payload = payload
        self._json_raises = json_raises

    def json(self) -> Any:
        if self._json_raises:
            raise ValueError("no json body")
        return self._payload


class RecordingHttp:
    """A monkeypatched ``_request`` that records every Stripe call."""

    def __init__(
        self, response: FakeResponse | None = None, exc: BaseException | None = None
    ) -> None:
        self.response = response
        self.exc = exc
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        method: str,
        path: str,
        *,
        token: str,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        timeout: float = 20.0,
    ) -> FakeResponse:
        self.calls.append(
            {
                "method": method,
                "path": path,
                "token": token,
                "params": params,
                "data": data,
                "timeout": timeout,
            }
        )
        if self.exc is not None:
            raise self.exc
        assert self.response is not None
        return self.response


@pytest.fixture(scope="module")
def example() -> Any:
    """Import the example plugin module directly from its source file."""
    spec = importlib.util.spec_from_file_location("stripe_plugin_under_test", PLUGIN_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


@pytest.fixture(autouse=True)
def _base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BASE_URL_ENV, BASE_URL)


def _make_plugin(
    module: Any, *, key: str | None = None
) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    storage = MemoryStorage()
    secrets = MemoryStorage()
    if key is not None:
        secrets.set("core.api_key", key)
    logs: list[tuple[str, str]] = []
    ctx = PluginContext(
        slug="stripe",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/stripe/oauth/callback",
    )
    return module.StripePlugin(ctx), storage, secrets, logs


def _tools(module: Any) -> dict[str, Any]:
    plugin, _, _, _ = _make_plugin(module)
    return {tool.name: tool for tool in plugin.list_tools()}


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "stripe"
    assert parsed["display_name"] == "Stripe"
    assert parsed["entry"] == "plugin:StripePlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "stripe"
    assert manifest.entry_class == "StripePlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["api_key"]


# ---------------------------------------------------------------------------
# Auth methods and tool surface
# ---------------------------------------------------------------------------


def test_auth_methods_is_api_key_only(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.auth_methods() == [AuthMode.API_KEY]


def test_expected_tools_present_and_count_is_coherent(example: Any) -> None:
    tools = _tools(example)
    assert set(tools) >= EXPECTED_TOOLS
    assert 18 <= len(tools) <= 24


def test_tools_are_listed_without_a_key(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert len(plugin.list_tools()) == len(EXPECTED_TOOLS)


def test_tool_names_are_unique_and_match_the_regex(example: Any) -> None:
    names = [tool.name for tool in _make_plugin(example)[0].list_tools()]
    assert len(names) == len(set(names))
    assert all(TOOL_NAME_RE.fullmatch(name) for name in names)


def test_every_tool_has_a_valid_fresh_object_schema(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    first = plugin.list_tools()
    second = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    for tool in first:
        schema = tool.input_schema
        assert schema["type"] == "object"
        assert isinstance(schema["properties"], dict)
        assert isinstance(schema["required"], list)
        assert schema["additionalProperties"] is False
        Draft202012Validator.check_schema(schema)
        assert schema is not second[tool.name]


def test_pagination_limit_has_bounds(example: Any) -> None:
    schema = _tools(example)["list_customers"].input_schema
    limit = schema["properties"]["limit"]
    assert limit["minimum"] == 1
    assert limit["maximum"] == 100


@pytest.mark.parametrize("name", DESTRUCTIVE_TOOLS)
def test_destructive_descriptions(example: Any, name: str) -> None:
    assert "DESTRUCTIVE" in _tools(example)[name].description.upper()


# ---------------------------------------------------------------------------
# connect() / ping()
# ---------------------------------------------------------------------------


def test_connect_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("no HTTP call expected without a key")

    monkeypatch.setattr(example, "_request", fail)
    result = plugin.connect()
    assert result.status is Status.NOT_CONNECTED
    assert result.message == "No Stripe API key."


def test_connect_with_200_is_connected(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    monkeypatch.setattr(example, "_request", RecordingHttp(FakeResponse(200, {})))
    assert plugin.connect().status is Status.CONNECTED


@pytest.mark.parametrize("status_code", [401, 403])
def test_connect_with_auth_error_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    monkeypatch.setattr(example, "_request", RecordingHttp(FakeResponse(status_code)))
    assert plugin.connect().status is Status.AUTH_EXPIRED


@pytest.mark.parametrize(
    "outcome",
    [503, None],
)
def test_connect_with_5xx_or_network_is_error(
    example: Any, monkeypatch: pytest.MonkeyPatch, outcome: int | None
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    http = (
        RecordingHttp(FakeResponse(outcome))
        if outcome is not None
        else RecordingHttp(exc=requests.Timeout("slow"))
    )
    monkeypatch.setattr(example, "_request", http)
    assert plugin.connect().status is Status.ERROR


def test_ping_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("no HTTP call expected without a key")

    monkeypatch.setattr(example, "_request", fail)
    assert plugin.ping() is Status.NOT_CONNECTED


def test_ping_connected_and_auth_expired(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    monkeypatch.setattr(example, "_request", RecordingHttp(FakeResponse(200, {})))
    assert plugin.ping() is Status.CONNECTED
    monkeypatch.setattr(example, "_request", RecordingHttp(FakeResponse(401)))
    assert plugin.ping() is Status.AUTH_EXPIRED


def test_probe_hits_balance_endpoint(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_request", http)
    plugin.ping()
    assert http.calls[0]["method"] == "GET"
    assert http.calls[0]["path"] == "/balance"
    assert http.calls[0]["token"] == "sk_test_secret"


# ---------------------------------------------------------------------------
# HTTP plumbing / form encoding
# ---------------------------------------------------------------------------


def test_form_encode_nested_objects_and_arrays(example: Any) -> None:
    encoded = example._form_encode(
        {
            "metadata": {"order_id": "A-1", "gift": True},
            "line_items": [{"price": "price_1", "quantity": 2}],
            "amount": 1000,
            "note": None,
        }
    )
    assert encoded["metadata[order_id]"] == "A-1"
    assert encoded["metadata[gift]"] == "true"
    assert encoded["line_items[0][price]"] == "price_1"
    assert encoded["line_items[0][quantity]"] == "2"
    assert encoded["amount"] == "1000"
    assert "note" not in encoded


def test_request_posts_bracket_encoded_body_with_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_request(
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> FakeResponse:
        captured.update(
            {
                "method": method,
                "url": url,
                "params": params,
                "data": data,
                "headers": headers,
                "timeout": timeout,
            }
        )
        return FakeResponse(200, {"id": "plink_1", "url": "https://pay.test/1"})

    monkeypatch.setattr(example.requests, "request", fake_request)
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    result = plugin.invoke_tool("create_payment_link", {"price": "price_1", "quantity": 3})
    assert result.ok is True

    assert captured["method"] == "POST"
    assert captured["url"] == f"{BASE_URL}/payment_links"
    assert captured["headers"]["Authorization"] == "Bearer sk_test_secret"
    assert captured["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert captured["data"]["line_items[0][price]"] == "price_1"
    assert captured["data"]["line_items[0][quantity]"] == "3"
    assert isinstance(captured["timeout"], float)
    assert 0 < captured["timeout"] <= 30


def test_request_uses_bearer_header_and_never_puts_key_in_params(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_request(method: str, url: str, **kwargs: Any) -> FakeResponse:
        captured.update({"method": method, "url": url, **kwargs})
        return FakeResponse(200, {})

    monkeypatch.setattr(example.requests, "request", fake_request)
    response = example._request(
        "GET", "/balance", token="sk_test_abc", timeout=example.HTTP_TIMEOUT
    )
    assert response.status_code == 200
    assert captured["url"] == f"{BASE_URL}/balance"
    assert captured["headers"]["Authorization"] == "Bearer sk_test_abc"
    assert captured["data"] is None
    assert captured["params"] is None
    assert isinstance(captured["timeout"], float)
    assert 0 < captured["timeout"] <= 30


def test_base_url_override_is_read_at_call_time(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert example._base_url() == BASE_URL
    monkeypatch.setenv(BASE_URL_ENV, "https://proxy.test/stripe/")
    assert example._base_url() == "https://proxy.test/stripe"


# ---------------------------------------------------------------------------
# Success paths / pagination
# ---------------------------------------------------------------------------


def test_get_balance_returns_bounded_fields(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    monkeypatch.setattr(
        example,
        "_request",
        RecordingHttp(
            FakeResponse(
                200,
                {
                    "object": "balance",
                    "livemode": False,
                    "available": [{"amount": 500, "currency": "usd"}],
                    "pending": [{"amount": 100, "currency": "usd"}],
                },
            )
        ),
    )
    result = plugin.invoke_tool("get_balance", {})
    assert result.ok is True
    assert result.result["livemode"] is False
    assert result.result["available"] == [{"amount": 500, "currency": "usd"}]


def test_list_customers_paginates_and_passes_email(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "object": "list",
                "data": [
                    {"id": "cus_1", "email": "a@x.com", "name": "A", "created": 1},
                    {"id": "cus_2", "object": "customer", "email": "b@x.com"},
                ],
                "has_more": True,
            },
        )
    )
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool(
        "list_customers",
        {"limit": 5000, "starting_after": "cus_0", "email": "a@x.com"},
    )
    assert result.ok is True
    assert result.result["count"] == 2
    assert result.result["has_more"] is True
    assert result.result["customers"][0] == {
        "id": "cus_1",
        "email": "a@x.com",
        "name": "A",
        "created": 1,
    }

    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["path"] == "/customers"
    # The oversized limit is clamped to the 100 cap.
    assert call["params"] == {"limit": 100, "starting_after": "cus_0", "email": "a@x.com"}


def test_get_customer_uses_quoted_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    http = RecordingHttp(FakeResponse(200, {"id": "cus_ABC123", "email": "a@x.com"}))
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool("get_customer", {"customer": "cus_ABC123"})
    assert result.ok is True
    assert result.result["customer"]["id"] == "cus_ABC123"
    assert http.calls[0]["path"] == "/customers/cus_ABC123"


def test_create_customer_posts_form_data(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    http = RecordingHttp(FakeResponse(200, {"id": "cus_new", "email": "a@x.com"}))
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool(
        "create_customer",
        {"email": "a@x.com", "name": "A", "metadata": {"order_id": "A-1"}},
    )
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["path"] == "/customers"
    assert call["data"] == {"email": "a@x.com", "name": "A", "metadata": {"order_id": "A-1"}}
    assert call["timeout"] == example.WRITE_TIMEOUT


def test_create_payment_intent_requires_amount_and_currency(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    http = RecordingHttp(FakeResponse(200, {"id": "pi_1"}))
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool("create_payment_intent", {"currency": "usd"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_payment_intent_omits_client_secret(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    monkeypatch.setattr(
        example,
        "_request",
        RecordingHttp(
            FakeResponse(
                200,
                {
                    "id": "pi_1",
                    "amount": 1000,
                    "currency": "usd",
                    "status": "requires_payment_method",
                    "client_secret": "pi_1_secret_DO_NOT_LEAK",
                },
            )
        ),
    )
    result = plugin.invoke_tool("create_payment_intent", {"amount": 1000, "currency": "usd"})
    assert result.ok is True
    assert "client_secret" not in json.dumps(result.result)
    assert "DO_NOT_LEAK" not in json.dumps(result.result)


def test_create_refund_requires_exactly_one_target(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    http = RecordingHttp(FakeResponse(200, {"id": "re_1"}))
    monkeypatch.setattr(example, "_request", http)

    both = plugin.invoke_tool("create_refund", {"charge": "ch_1", "payment_intent": "pi_1"})
    neither = plugin.invoke_tool("create_refund", {})
    assert both.error is not None and both.error.code == "invalid_arguments"
    assert neither.error is not None and neither.error.code == "invalid_arguments"
    assert http.calls == []


def test_cancel_subscription_sends_query_booleans(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    http = RecordingHttp(FakeResponse(200, {"id": "sub_1", "status": "canceled"}))
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool(
        "cancel_subscription", {"subscription": "sub_1", "invoice_now": True, "prorate": False}
    )
    assert result.ok is True
    assert result.result["canceled"] is True
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["path"] == "/subscriptions/sub_1"
    assert call["params"] == {"invoice_now": "true", "prorate": "false"}


# ---------------------------------------------------------------------------
# Validation failures make no request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_id", ["../balance", "cus_1/../balance", "cus 1", "", "a" * 121])
def test_rejects_ids_that_would_reshape_the_path(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool("get_customer", {"customer": bad_id})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_customer_requires_a_field(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool("update_customer", {"customer": "cus_1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_tool_without_key_is_auth_expired(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("list_customers", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"


def test_unknown_tool_is_not_found(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("missing", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status_code", "code", "retryable"),
    [
        (401, "auth_expired", False),
        (403, "auth_expired", False),
        (404, "not_found", False),
        (409, "conflict", False),
        (429, "rate_limited", True),
        (500, "upstream_unavailable", True),
        (503, "upstream_unavailable", True),
    ],
)
def test_status_mapping(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    code: str,
    retryable: bool,
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    monkeypatch.setattr(example, "_request", RecordingHttp(FakeResponse(status_code)))
    result = plugin.invoke_tool("list_customers", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable


def test_402_is_upstream_error_with_safe_message(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    monkeypatch.setattr(
        example,
        "_request",
        RecordingHttp(
            FakeResponse(
                402,
                {"error": {"type": "card_error", "message": "Your card was declined."}},
            )
        ),
    )
    result = plugin.invoke_tool("confirm_payment_intent", {"payment_intent": "pi_1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_error"
    assert result.error.retryable is False
    assert "Your card was declined." in result.error.message


def test_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    monkeypatch.setattr(example, "_request", RecordingHttp(exc=requests.Timeout("slow")))
    result = plugin.invoke_tool("list_customers", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    monkeypatch.setattr(example, "_request", RecordingHttp(FakeResponse(200, json_raises=True)))
    result = plugin.invoke_tool("list_customers", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"


# ---------------------------------------------------------------------------
# Timeouts / no leakage
# ---------------------------------------------------------------------------


def test_every_call_uses_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="sk_test_secret")
    http = RecordingHttp(FakeResponse(200, {"id": "cus_1", "data": []}))
    monkeypatch.setattr(example, "_request", http)

    plugin.connect()
    plugin.invoke_tool("list_customers", {})
    plugin.invoke_tool("create_customer", {"email": "a@x.com"})
    assert http.calls
    for call in http.calls:
        assert isinstance(call["timeout"], (int, float))
        assert 0 < call["timeout"] <= 30


def test_no_key_in_results_descriptions_schemas_data_or_logs(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk_test_supersecret0123456789"
    plugin, storage, _, logs = _make_plugin(example, key=secret)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "object": "list",
                "data": [{"id": "cus_1", "email": "a@x.com"}],
                "has_more": False,
            },
        )
    )
    monkeypatch.setattr(example, "_request", http)

    results = [
        plugin.invoke_tool("whoami", {}),
        plugin.invoke_tool("list_customers", {}),
        plugin.invoke_tool("get_customer", {"customer": "cus_1"}),
    ]
    serialized = json.dumps(
        [{"result": r.result, "error": r.error.message if r.error else None} for r in results]
    )
    assert secret not in serialized

    for tool in plugin.list_tools():
        assert secret not in tool.description
        assert secret not in json.dumps(tool.input_schema)

    assert secret not in " ".join(message for _, message in logs)
    assert secret not in json.dumps(storage.values)
