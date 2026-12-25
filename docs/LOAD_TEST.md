# Load and resource-limit report

Environment: Docker Engine, image built from the repository `Dockerfile`, run as:

```bash
docker run --rm --memory=512m --cpus=0.2 -p 127.0.0.1:18000:8000 \
  -e MCP_SECRET=... -e CREDENTIALS_MASTER_KEY=... \
  -e BASE_URL=http://127.0.0.1:18000 custom-mcp:load
```

Workload: imported the `hello` plugin, issued 400 concurrent `/api/plugins`
requests plus plugin detail requests, ran 6 concurrent streamable-HTTP MCP
sessions × 25 `add` tool calls each (150 tool calls), and exercised root `/mcp`
`search_tool` and `call_tool`.

Result:

- Completed in 7.21 s with 420/420 API requests accepted.
- Container cgroup `memory.peak`: **110,366,720 bytes (105.3 MiB)** against the
  512 MB limit.
- Container `memory.current` after load: 95,555,584 bytes (91.1 MiB).
- `docker stats` after load: `mem=86.91MiB / 512MiB`, CPU 1.84% (the 0.2 CPU
  quota throttled burst work rather than OOM-killing the process).

## Does idle unloading free memory?

Measured with a plugin whose module allocates ~50 MB at import:

| State | Process RSS |
|-------|-------------|
| Before plugin load | 96.2 MiB |
| After load | 146.4 MiB |
| After `unload_idle()` (module/instance removed, GC + glibc `malloc_trim`) | 104.4 MiB |

Unloading freed **42.1 MiB** (~84% of the added RSS). The runtime also logs
`plugin_unloaded_idle` with `memory_before_mb` / `memory_after_mb` for every
unload. Without `malloc_trim`, Python's allocator can retain arenas and RSS may
not fall immediately; the implementation runs GC and best-effort
`malloc_trim(0)` after unloading.
