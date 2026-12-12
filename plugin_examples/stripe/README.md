# Stripe plugin

Custom MCP plugin for Stripe using one **secret key** (`sk_live_...` /
`sk_test_...`) or **restricted key** (`rk_...`), auth mode `api_key`. It calls the
Stripe REST API (`https://api.stripe.com/v1`) and exposes 23 tools for balance,
customers, payment intents, charges, refunds, invoices, subscriptions, products,
prices, events and payment links.

Create a key in the Stripe Dashboard: *Developers* -> *API keys* (secret) or
*Restricted keys* (grant only the scopes you need). Connect with
`{"mode":"api_key","credentials":{"api_key":"sk_live_..."}}`. The key is sent only
as `Authorization: Bearer <key>` and is never placed in a body, query string,
tool result or log.

Use a **restricted** key where possible. A restricted key that cannot read the
balance will make `connect()` report `auth_expired`; grant the *Balance* read
scope or connect despite the probe result.

## Tools

| Area | Tools |
| --- | --- |
| Identity | `whoami`, `get_balance` |
| Customers | `list_customers`, `get_customer`, `create_customer`, `update_customer` |
| Payment intents | `list_payment_intents`, `get_payment_intent`, `create_payment_intent`, `confirm_payment_intent` (DESTRUCTIVE), `cancel_payment_intent` (DESTRUCTIVE) |
| Charges / refunds | `list_charges`, `get_charge`, `create_refund` (DESTRUCTIVE) |
| Invoices | `list_invoices`, `get_invoice` |
| Subscriptions | `list_subscriptions`, `get_subscription`, `cancel_subscription` (DESTRUCTIVE) |
| Catalog / events | `list_products`, `list_prices`, `list_events`, `create_payment_link` |

Key arguments:

- List tools take `limit` (default 10, max 100) plus `starting_after` /
  `ending_before` cursors. `list_customers` also takes `email`;
  `list_payment_intents` / `list_charges` take `customer`;
  `list_invoices` takes `customer` and `status`; `list_subscriptions` takes
  `customer`, `status` and `price`; `list_prices` takes `product`, `active` and
  `currency`; `list_events` takes `type`.
- `create_payment_intent`: `amount` (smallest currency unit) and `currency` are
  required; optional `customer`, `payment_method`, `description`, `metadata` and
  `confirm` (DESTRUCTIVE when true).
- `create_refund`: exactly one of `charge` or `payment_intent`, plus optional
  `amount`, `reason` and `metadata`.
- `create_payment_link`: `price` plus optional `quantity` (default 1) and
  `metadata`.
- Object ids are validated and URL-quoted; metadata is sent with Stripe's bracket
  notation (`metadata[order_id]`).

`confirm_payment_intent`, `cancel_payment_intent`, `create_refund` and
`cancel_subscription` say **DESTRUCTIVE** in their description and move or cancel
real money. Results omit sensitive fields such as a PaymentIntent `client_secret`.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the Stripe key (written by the core, never returned) |

No other plugin data is written.

## Environment overrides

`CUSTOM_MCP_STRIPE_BASE_URL` overrides the API base URL (default
`https://api.stripe.com/v1`). It is read at call time and is used by tests/proxies.

## Behaviour notes

- Request bodies are `application/x-www-form-urlencoded` with recursive bracket
  notation for nested objects/arrays.
- Status mapping: 401/403 -> `auth_expired`, 402 -> `upstream_error` (with
  Stripe's safe `error.message`), 404 -> `not_found`, 409 -> `conflict`,
  429 -> `rate_limited` (retryable), 5xx/timeouts/network -> `upstream_unavailable`
  (retryable), other 4xx -> `upstream_error`.
- Every HTTP call has a finite timeout (30 s for writes, 20 s otherwise, 10 s for
  the connect/ping probe) and results are capped (~150k characters).
- `connect()`/`ping()` call `GET /balance` and report `connected`, `auth_expired`
  or `error` accordingly.

## Build

```bash
cd plugin_examples/stripe
python - <<'PY'
import zipfile
with zipfile.ZipFile("stripe.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
