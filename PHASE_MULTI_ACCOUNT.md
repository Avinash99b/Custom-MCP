# PHASE plan: multi-account SQLite gateway

1. **SQLite storage + encryption (replacing Redis).** `storage/state.py` with
   `DATA_DIR/state.db` (WAL, `synchronous=FULL`, single serialized writer),
   account-aware structured plugin data/secrets, AES-256-GCM encryption with
   AAD `(slug, account_id, key)`, master-key startup validation/removal,
   atomic candidate commit transaction, TTL cleanup, log/result caps, startup
   lock/writable checks, dependency and Compose Redis removal. Tests:
   `test_state_store.py`, updated storage/log/registry/config suites.
2. **Accounts and per-call context.** Account CRUD/metadata/health tables,
   default account migration, `contextvars` active account copied into worker
   threads, dynamic scoped storage/secrets, account endpoints, context-wrapped
   lifecycle/OAuth hooks, example plugin audit with `ctx.account_id` keyed
   state. Tests: `test_multi_account.py` (part 1).
3. **Schema injection and routing.** Core account argument injection
   (`account` / `mcp_account` clash handling), one/several required/optional
   behavior, description account listing, remove-before-original-validation,
   routing through `/mcp/{slug}/`, `call_tool`, `search_tool`, `callTool`, and
   account change refresh/remount. Tests: `test_multi_account.py` (part 2).
4. **Health and OAuth per account.** Per-account status/failure/ping state,
   sequential jittered 900 s timer plus on-demand check, OAuth state storing
   account id with unchanged callback URI, single-use getdel, per-account
   connect/disconnect/refresh. Tests: `test_health.py`,
   `test_health_scheduler.py`, `test_oauth_backend.py`, `test_oauth.py`.
5. **Resource limits.** Lazy first-use loading with cached schemas for listing/
   search, idle unload (in-flight safe, memory delta logged), global tool queue
   + retryable busy, script slot bypass with 2-parallel cap, script defaults 1
   concurrent / 32 MB, cgroup/RSS memory soft guard (idle unload -> script
   refusal -> busy), 30 s secret cache invalidation. Tests:
   `test_resource_limits.py`, host/scripting suites.
6. **Backup, dashboard, docs and load test.** Format v2 backups with accounts,
   encrypted secrets and encrypted check value; wrong-key validation before
   writes; legacy v1 restore into default; dashboard account dialog
   add/edit/connect/disconnect/delete with key names only; docs/security/env/
   deployment upgrades and load test under 512 MB / 0.2 CPU. Tests:
   `test_multi_account.py` backup/dashboard suites, `tests/load/test_load.py`.
