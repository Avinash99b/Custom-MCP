# Mnemoverse plugin

Custom MCP plugin for **Mnemoverse** (persistent memory layer for AI agents)
using a tenant **API key** (auth mode `api_key`). It sends the key on every
upstream request as the `X-Api-Key: <key>` header (Mnemoverse's recommended
header) and exposes 21 tools.

Create a key in Mnemoverse (`mk_live_...`) and connect with
`{"mode":"api_key","credentials":{"api_key":"<key>"}}`. The key is validated to
be non-empty and free of CR/LF, and is never placed in query parameters, URLs,
tool results, descriptions, schemas, storage data, or logs.

The base URL defaults to `https://core.mnemoverse.com/api/v1`; set
`CUSTOM_MCP_MNEMOVERSE_BASE_URL` to target another deployment. The value is read
on every call.

## Tools

| Area | Tools |
| --- | --- |
| Account | `whoami` |
| Memory | `memory_write`, `memory_write_batch`, `memory_read`, `memory_list_recent`, `memory_feedback`, `memory_stats` |
| Graph / history | `memory_graph`, `memory_history`, `memory_get_atom`, `memory_list_domains` |
| Deletion (DESTRUCTIVE) | `memory_delete_atom`, `memory_delete_domain`, `memory_reset`, `vault_retire_secret` |
| Rooms | `memory_create_room`, `memory_list_rooms`, `memory_invite_to_room`, `memory_list_room_invites`, `memory_join_room` |
| Vault | `vault_list` |

`memory_write` and `memory_write_batch` store memory atoms; `memory_feedback`
updates valence and association weights; `memory_create_room`,
`memory_invite_to_room` and `memory_join_room` change room state. `memory_read`,
`memory_list_recent`, `memory_stats`, `memory_graph`, `memory_history`,
`memory_get_atom`, `memory_list_domains`, `memory_list_room_invites` and
`vault_list` are read-only.

**DESTRUCTIVE tools** are irreversible and should be called only with explicit
intent:

- `memory_delete_atom` deletes one atom by UUID. Deleting an atom that sits in a
  supersession chain breaks the chain and may leave predecessors permanently
  hidden; the response reports what was broken.
- `memory_delete_domain` bulk-wipes all memory atoms in one domain (1-100 chars,
  non-empty, no CR/LF or other control characters). The domain is
  percent-encoded as a path segment, so `user:profile` is sent as
  `/memory/domain/user%3Aprofile`. Vault secret atoms are skipped automatically
  and reported as `skipped_secrets`.
- `memory_reset` takes no arguments and wipes all atoms, association links and
  episodic fingerprints for the account. The server may disable it with 403.
- `vault_retire_secret` retires the active secret for an alias matching
  `^[A-Za-z0-9._-]{1,200}$`, overwriting its stored value immediately and
  freeing the alias while keeping a value-free history row. It returns only
  `alias`, `atom_id`, and `retired_at`, never a secret value.

Key argument bounds:

- `memory_write`: `content` 1-10000 chars; `concepts` <= 256; `domain` 1-100;
  `fingerprint` <= 512; `metadata` object serialized <= 65536 bytes;
  `external_ref` <= 255 and cannot start with `secret:`; `supersedes` 1-32
  distinct UUIDs and is rejected with an `xroom:` domain; `occurred_at` must be
  an ISO 8601 date-time; `author` allows only `principal`, `agent`, `agent_name`,
  `client_env`, `is_external`.
- `memory_write_batch`: `items` 1-100 (defensively capped below the API maximum
  of 500), each item forbids `supersedes`; optional `idempotency_key` (<= 240
  safe token characters) is sent as `Idempotency-Key`.
- `memory_read`: `query` 1-5000; `top_k` 1-500 (default 10, upper values
  clamped); `min_relevance` 0-1 (default 0.3); `concepts` <= 50; `concept` <= 200;
  `diversity` 0-1; `order_by` is `relevance` or `recency`; `strategy` is `auto`,
  `precise`, `multi_hop`, `temporal` or `exhaustive`.
- `memory_list_recent`: `time_basis` `event` (default) or `added`; `limit` 1-100
  (default 20, upper values clamped); `cursor` <= 512; optional `domain`,
  `since`, `until`, `exclude_author`, `concept`, `include_history`. Paginated
  results include a safe `next_cursor`.
- `memory_feedback`: `atom_ids` 1-100 UUIDs; `outcome` -1..1; optional
  `concepts`, `query_concepts`, `domain`.
- `memory_graph`: `seeds` 1-20 strings <= 200 chars; `depth` 1-3 (default 1);
  `min_weight` >= 0; `limit` 1-500 (default 100, upper values clamped).
- `memory_history` / `memory_get_atom`: UUID `atom_id` validated and percent-
  encoded in the path; `memory_history` accepts optional `domain`.
- `memory_create_room`: `name` 1-200; optional `description` <= 2000.
- `memory_invite_to_room`: `scope` `read` or `read_write` (default `read_write`);
  `expires_in_days` 1-90 (default 7); `max_uses` 1-1000 (default 1). The result
  contains the **one-time shareable invite code** (`mnvr_...`), which is meant
  to be forwarded to another account; it is not the API key and is shown only
  once.
- `memory_join_room`: `code` 1-200 chars, non-empty, no CR/LF.
- `vault_list`: optional `include_retired` boolean. Returns only value-free
  metadata (`alias`, `context`, `created_at`, `concepts`, `retired_at`); any
  other upstream field is stripped, so secret values can never leak.
- `memory_delete_atom`: UUID `atom_id` validated and percent-encoded in the
  path; returns the upstream delete result.
- `memory_delete_domain`: `domain` 1-100 chars, non-empty, rejects CR/LF and all
  ASCII control characters, and is percent-encoded with `quote(domain, safe="")`.
- `memory_reset`: no arguments.
- `vault_retire_secret`: `alias` required, matching
  `^[A-Za-z0-9._-]{1,200}$`, validated and percent-encoded in the path; the
  response is filtered to value-free fields.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the Mnemoverse tenant API key (written by the core, never returned) |

No other data or secrets are written. No account state is cached on the plugin
instance or module globals; the key is read from `ctx.secrets` on each call.

## Environment overrides

`CUSTOM_MCP_MNEMOVERSE_BASE_URL` - API base URL, read at call time (default
`https://core.mnemoverse.com/api/v1`).

## Behaviour notes

- Every HTTP call carries a finite timeout (20 s; the connection probe uses 5 s).
- Lifecycle: missing key -> `not_connected`; probe `GET /memory/stats` returns
  2xx -> `connected`, 401/403 -> `auth_expired`, 5xx/network -> `error`.
- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`, 429 ->
  `rate_limited` (retryable), timeouts/connection errors/5xx/malformed JSON ->
  `upstream_unavailable` (retryable), 400/409/422/other 4xx -> `upstream_error`
  (non-retryable). Upstream error prose is never echoed; only a validated
  machine-readable error code (such as `VALIDATION_ERROR`) may be included.
- Arguments are validated before any network call. UUIDs, room ids, room
  domains and Vault aliases are validated and percent-encoded with
  `quote(value, safe="")`; header values are rejected if they contain CR/LF.
  Results are bounded (~150k chars).
- `whoami` reports auth mode, `credential_present`, live `connected` state and
  `base_url`; it never returns the key.

## Build

```bash
cd plugin_examples/mnemoverse
python - <<'PY'
import zipfile
with zipfile.ZipFile("mnemoverse.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
