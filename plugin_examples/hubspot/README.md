# HubSpot plugin

Custom MCP plugin for **HubSpot CRM** using a HubSpot **private app access
token** (auth mode `api_key`). It sends `Authorization: Bearer <token>` to the
HubSpot CRM API v3 and exposes 19 tools for contacts, companies, deals, deal
pipelines and owners.

## Setup

1. In HubSpot, open *Settings* -> *Integrations* -> *Private Apps* and create a
   private app.
2. Grant at least the CRM object scopes you need, for example:
   - `crm.objects.contacts.read`, `crm.objects.contacts.write`
   - `crm.objects.companies.read`, `crm.objects.companies.write`
   - `crm.objects.deals.read`, `crm.objects.deals.write`
   - `crm.objects.owners.read`
3. Copy the private app access token and connect the plugin with:

```json
{"mode": "api_key", "credentials": {"api_key": "<private-app-access-token>"}}
```

The token is stored by the core at `core.api_key` in the plugin's secret
namespace. It is never returned by tool results, descriptions, schemas, storage
data or logs.

## Environment overrides

`CUSTOM_MCP_HUBSPOT_BASE_URL` - API base URL, read at call time (default
`https://api.hubapi.com`). Useful for proxies, regional endpoints and tests.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | HubSpot private app access token (written by the core, never returned) |

## Tools

| Area | Tools |
| --- | --- |
| Account | `whoami` |
| Contacts | `list_contacts`, `get_contact`, `create_contact`, `update_contact`, `delete_contact`, `search_contacts` |
| Companies | `list_companies`, `get_company`, `create_company`, `update_company`, `delete_company` |
| Deals | `list_deals`, `get_deal`, `create_deal`, `update_deal`, `delete_deal` |
| Metadata | `list_pipelines`, `list_owners` |

### Arguments and behaviour

- `whoami`: probes HubSpot with `GET /crm/v3/objects/contacts?limit=1` and
  returns only `credential_present`, `connected` and `base_url`.
- `list_contacts`, `list_companies`, `list_deals`: `limit` (1-100, default 20),
  `after` (opaque cursor, at most 512 chars), `properties` (at most 50 property
  names) and `archived` (boolean, default false).
- `get_contact`, `get_company`, `get_deal`: numeric object id (`contact_id`,
  `company_id`, `deal_id`; 1-32 digits), optional `properties` (at most 50) and
  `archived`.
- `create_contact`, `create_company`, `create_deal`: **side effect**; requires a
  non-empty `properties` JSON object whose serialized size is at most 65536
  bytes.
- `update_contact`, `update_company`, `update_deal`: **side effect**; numeric
  object id plus a non-empty `properties` JSON object (serialized size at most
  65536 bytes).
- `delete_contact`, `delete_company`, `delete_deal`: **DESTRUCTIVE**; permanently
  delete one object by numeric id. Cannot be undone. A 204 response is handled.
- `search_contacts`: `POST /crm/v3/objects/contacts/search` with optional
  `filterGroups` (at most 10 groups, each with 1-50 filters), `sorts` (at most
  10 `{propertyName, direction}` objects), `properties` (at most 50), `limit`
  (1-100, default 20) and `after` (at most 512 chars). Structures and total
  serialized size are validated before any network call. Returns curated
  results and `next_after`; raw paging URLs are never returned.
- `list_pipelines`: `GET /crm/v3/pipelines/deals`, returning curated pipelines
  and stages (id, label, displayOrder, archived, safe metadata).
- `list_owners`: `GET /crm/v3/owners` with `limit` (1-100, default 50) and
  `after`, returning curated owners and `next_after`.

Object results are curated to `id`, `createdAt`, `updatedAt`, `archived` and
`properties`; unexpected fields are stripped. Property names/values are
validated as JSON-serializable and size-bounded before writes. Pagination
responses expose only a bounded `next_after` string extracted from
`paging.next.after`.

## Behaviour notes

- Every HTTP call carries a finite timeout (20 s for API calls; the connection
  probe uses 5 s).
- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`, 409 ->
  `conflict`, 429 -> `rate_limited` (retryable), timeouts/connection errors/5xx
  -> `upstream_unavailable` (retryable), malformed JSON ->
  `upstream_unavailable` (retryable), other 4xx -> `upstream_error`.
- Raw upstream error bodies are never echoed. `limit` is clamped to 100 and
  results are bounded (~150k chars).
- No credential is ever placed in results, descriptions, schemas, storage data
  or logs; tokens containing CR/LF are rejected before use.

## Build

```bash
cd plugin_examples/hubspot
python - <<'PY'
import zipfile
with zipfile.ZipFile("/tmp/opencode/hubspot.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
