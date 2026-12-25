# Google Docs connector plugin example

A Google Docs connector that uses only the dependency-free SDK
(`mcp_plugin_sdk`), the Python standard library, and `requests`. It advertises
exactly one auth mode, `oauth`, and works with Google Docs API v1 and Google
Drive v3 (read-only listing) using an OAuth 2.0 authorization-code + PKCE access
token.

| Tool | Arguments | Result |
| --- | --- | --- |
| `whoami` | none | `{"mode": "oauth", "connected": <bool>, "token_present": <bool>, "refreshable": <bool>}` |
| `list_documents` | `query` (string, optional), `pageSize` (integer, optional), `pageToken` (string, optional) | `{"documents": [{"id", "name", "modifiedTime", "webViewLink", "owners"}], "nextPageToken"?}` |
| `get_document` | `documentId` (string, required) | Full Docs API document object plus extracted `"text"` |
| `create_document` | `title` (string, required) | `{"documentId", "title", "revisionId"}` |
| `append_text` | `documentId`, `text` (required) | `{"documentId", "replies", "index"}` |
| `insert_text` | `documentId`, `index` (integer ≥ 1), `text` (required) | `{"documentId", "replies", "index"}` |
| `replace_text` | `documentId`, `search`, `replace` (required), `matchCase` (boolean, default `true`) | `{"documentId", "replies", "occurrencesChanged"}` |
| `delete_range` | `documentId`, `startIndex` (integer ≥ 1), `endIndex` (integer > `startIndex`) | `{"documentId", "replies"}` |
| `batch_update` | `documentId`, `requests` (non-empty array of 1–100 request objects) | `{"documentId", "replies"}` |

`delete_range` and `batch_update` are marked **DESTRUCTIVE** in their
descriptions: they can permanently remove or rewrite document content and cannot
be undone. `replace_text`, `append_text`, and `insert_text` modify the document
as well, so treat all write tools as real edits to the user's Google Docs file.

`pageSize` is bounded to `1..100` (default `20`) in two layers: the tool schema
declares `minimum`/`maximum`, and the plugin clamps defensively. Document ids
must match `^[A-Za-z0-9_-]{1,256}$` (schema and plugin) before being
interpolated into the API URL path. `delete_range` validates
`endIndex > startIndex`, and `batch_update` caps raw requests at 100 non-empty
objects. Rejected calls make no upstream request.

`list_documents` uses Google Drive `files.list` with
`q=mimeType='application/vnd.google-apps.document' and trashed=false` (plus
`and name contains '<escaped query>'` when `query` is supplied). It returns
only file metadata fields. `get_document` adds a convenient `text` field
extracted recursively from paragraphs, tables, and tables of contents while
preserving the full Docs API response.

## The OAuth flow the core drives

The host owns the browser redirect and the single-use state; the plugin only
produces URLs and exchanges codes:

1. **`connect()`** returns `connected` when a valid access token is stored
   (present and not past `google_docs_expires_at`). If the access token is
   expired but a refresh token is present, it attempts `refresh()`: success
   returns `connected`, a rejected refresh token returns `oauth_required`, and
   a transient token-endpoint failure returns `auth_expired` so the health
   scheduler keeps retrying. With no refresh token it returns `oauth_required`.
2. **`get_oauth_sign_in_url(state)`** mints a PKCE `code_verifier`
   (`secrets.token_urlsafe(64)`), stores it in scoped **data** under
   `pkce:{state}` with a 600-second TTL, and returns the Google authorize URL
   with `access_type=offline`, `prompt=consent`, `include_granted_scopes=true`,
   and `code_challenge_method=S256`.
3. Scopes requested:
   - `https://www.googleapis.com/auth/documents`
   - `https://www.googleapis.com/auth/drive.readonly`
4. **`on_oauth_result(code, state)`** reads the verifier back from
   `pkce:{state}` and POSTs form-encoded to the token endpoint, including
   `client_secret` only when the core stored one. On success it stores derived
   values in scoped **secrets** under non-reserved names, deletes the PKCE
   entry, and returns `connected`. A `400`/`401`/`403` maps to `auth_expired`;
   a network error or `5xx` maps to `error`.
5. **`refresh()`** POSTs `grant_type=refresh_token`, rotates the stored
   access/refresh/expiry values, and returns `connected`. An explicit
   `invalid_grant` clears dead derived tokens and returns `auth_expired`;
   client-configuration errors and transient network/429/5xx failures return
   `error` without discarding the refresh token. The new refresh token is
   written **before** the new access token.
6. **`invoke_tool`** maps Google API failures: `401`/`403` → non-retryable
   `auth_expired`; `404` → `not_found`; `429` → retryable `rate_limited`;
   timeout / connection error / `5xx` / malformed JSON → retryable
   `upstream_unavailable`; an unknown tool → `not_found`.

### Stored keys

| Scope | Key | Purpose |
| --- | --- | --- |
| data | `pkce:{state}` | PKCE verifier, TTL 600 (deleted after the exchange) |
| data | `oauth_credentials_hook` | what `on_oauth_credentials_set` observed (presence booleans only) |
| secrets | `google_docs_access_token` | bearer token used by every Docs/Drive API call |
| secrets | `google_docs_refresh_token` | rotating token used by `refresh` |
| secrets | `google_docs_expires_at` | absolute epoch seconds derived from `expires_in` |

The reserved keys `core.oauth_client_id` and optional
`core.oauth_client_secret` are written by the **core** before the credential
hook runs. The plugin reads them but never copies them into a tool result, a
log line, or plugin data. A disconnect wipes the derived `google_docs_*`
secrets while the core preserves the OAuth app credentials for the next
**Sign In**.

## Callback URL

The core supplies `ctx.callback_url`, for example
`https://mcp.example.com/mcp/google-docs/oauth/callback`. The Google OAuth
client's **Authorized redirect URI** must list exactly that URL — the plugin
sends the same value as `redirect_uri` in the authorize request and token
exchange.

## Endpoints and environment overrides

All HTTP calls route through a single module-level `_http_request` helper. Each
endpoint can be overridden for tests:

| Variable | Default |
| --- | --- |
| `CUSTOM_MCP_GOOGLE_DOCS_AUTHORIZE_URL` | `https://accounts.google.com/o/oauth2/v2/auth` |
| `CUSTOM_MCP_GOOGLE_DOCS_TOKEN_URL` | `https://oauth2.googleapis.com/token` |
| `CUSTOM_MCP_GOOGLE_DOCS_API_BASE_URL` | `https://docs.googleapis.com` |
| `CUSTOM_MCP_GOOGLE_DOCS_DRIVE_BASE_URL` | `https://www.googleapis.com` |

Docs API calls go to `{CUSTOM_MCP_GOOGLE_DOCS_API_BASE_URL}/v1/documents/...`
and Drive listing calls go to
`{CUSTOM_MCP_GOOGLE_DOCS_DRIVE_BASE_URL}/drive/v3/files`, all with
`Authorization: Bearer <access_token>`, `Accept: application/json`, and a short
timeout.

## Manifest

```json
{
  "name": "google-docs",
  "display_name": "Google Docs",
  "description": "Google Docs connector: Google OAuth 2.0 + PKCE sign-in, list/search documents, read and extract document text, create documents, append/insert/replace/delete content, and run raw Docs API batchUpdate requests.",
  "version": "1.0.0",
  "entry": "plugin:GoogleDocsPlugin",
  "auth_modes": ["oauth"],
  "min_core_version": "0.1.0",
  "author": "Custom MCP",
  "homepage": "https://developers.google.com/docs/api"
}
```

The slug `name` must match `^[a-z0-9][a-z0-9-]{0,39}$` (no underscores).

## Build a package ZIP (Python standard library, no Node)

```bash
cd plugin_examples/google-docs
python - <<'PY'
import zipfile
from pathlib import Path

with zipfile.ZipFile("google-docs.zip", "w", zipfile.ZIP_DEFLATED) as archive:
    for name in ("manifest.json", "plugin.py"):
        archive.write(name, Path(name))
print("wrote google-docs.zip")
PY
```

`google-docs.zip` is what the dashboard import endpoint
(`POST /api/plugins/import`, multipart file with `mode=reject|replace`) uploads.

## Testing

`tests/unit/test_google_docs_demo.py` imports the module directly from this
directory. The OAuth sign-in/exchange tests drive it against the real loopback
mock provider in `tests/oauth_provider.py`. Docs and Drive API tools monkeypatch
the single `_http_request` helper and assert on the recorded calls.

```bash
.venv/bin/python -m pytest -q tests/unit/test_google_docs_demo.py
```

## Notes

- **Connect is driven by the dashboard/API.** Supply `client_id` (and optionally
  `client_secret`) through the connect dialog or
  `POST /api/plugins/google-docs/connect`.
- **Call it over MCP.** Install the ZIP and call it at
  `{BASE_URL}/mcp/google-docs/` with `Authorization: Bearer <MCP_SECRET>`.
- No token, verifier, code, or client secret is ever placed in a tool result, a
  log line, or plugin data.
- Google Docs API uses 1-based character indices; `get_document` returns the
  structural elements so a caller can choose exact indices for edits.
