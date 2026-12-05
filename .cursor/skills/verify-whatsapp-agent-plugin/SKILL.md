---
name: verify-whatsapp-agent-plugin
description: Verify the WhatsApp Agent Plugin's Go bridge REST API, Python stdio MCP tools, and watchdog behavior on Linux with a disposable, unpaired store.
---

# Verify WhatsApp Agent Plugin

Read the [feature map](features/README.md) before reporting coverage. The checks require Linux with `ss`, Go with a C compiler for SQLite, Python 3.11+, `uv`, and Bash. Use a checkout of the revision under test.

## Launch

From the repository root, run the verifier. To reuse caches in a workspace-write sandbox, optionally set these first.

```bash
export GOCACHE=/tmp/wa-verify-gocache GOPATH=/tmp/wa-verify-gopath GOMODCACHE=/tmp/wa-verify-gopath/pkg/mod UV_CACHE_DIR=/tmp/wa-verify-uvcache XDG_CACHE_HOME=/tmp/wa-verify-cache GOFLAGS=-mod=mod
```

```bash
./.cursor/skills/verify-whatsapp-agent-plugin/verify.py
```

The verifier creates a fresh `/tmp/wa-verify-run-*` directory with `mktemp -d` and chooses a free loopback port other than 8080. It sets `WHATSAPP_MCP_STORE_DIR`, `WHATSAPP_BRIDGE_PORT`, `WHATSAPP_BRIDGE_BIN`, `WHATSAPP_BRIDGE_TOKEN` (a fresh random token), `XDG_DATA_HOME`, `XDG_STATE_HOME`, and `WHATSAPP_BRIDGE_SUPPRESS_QR=1`. It builds and launches the production bridge with `go build`. An empty store with QR suppressed makes the bridge initialize SQLite, report that it is unpaired, and exit before binding REST.

The verifier then builds a Go test binary with `go test -c -overlay` and starts the production REST server from that harness with a disconnected client. The harness uses the same disposable store and never connects to WhatsApp. Use the verifier's automatic teardown. Keep the installed bridge, default service scripts, paired stores, and port 8080 out of the run.

## Doctor

Read the first health probe in the transcript. `ss -H -ltnp` must show the recorded harness PID listening on the selected loopback port. The authenticated `GET /api/health` must return HTTP 503 with `success`, `connected`, and `logged_in` all false. That combination establishes readiness for offline checks. If the doctor fails, use its transcript and the harness log printed during teardown.

## Drive

The launch command runs the mapped checks in one isolated run. Independent checks continue after a failure. A failed setup check can prevent the checks that depend on it from running.

- The REST probes check authentication, allowed methods, request validation, disconnected responses, and reading a cached synthetic media file. The bridge accepts its token through `X-WhatsApp-Bridge-Token`. The same credential in an HTTP Authorization Bearer header returns 401.
- The MCP probe starts the real `main.py` over stdio and checks tool discovery, SQLite reads, the disconnected backfill refusal, and retrieval of the same cached fixture tested through REST. The probe and Python test suites use `uv run --no-project` with the vendored dependencies and a verification-only `mcp<2` pin. The unconstrained uv resolve selected MCP 2.x and `main.py` failed to import `FastMCP` from `mcp.server.fastmcp`.
- The watchdog checks run `bash whatsapp/scripts/watchdog.sh decide` and `bash whatsapp/scripts/watchdog.sh scan-log` with synthetic inputs. The verifier compares the disposable filesystem before and after these calls.
- The suites run `go test ./...` from the bridge directory and pytest over root `tests/` and the vendored MCP server's `tests/`.

## Evidence

Keep the transcript at the printed `/tmp/wa-verify-evidence-*.txt` path. It records each named check, commands and exit codes, HTTP requests and responses, MCP tool results, and listener checks. Read the final `SUMMARY: N pass / M fail` after teardown. Exit 0 means every check passed. Exit 1 lists all failed checks on the `FAILED:` line, including unexpected exceptions and the known findings below.

Report paired operations as blocked by the missing session. Successful pairing, live message ingest, history sync and backfill anchor selection, delivery, network media download, group changes, desktop accessibility, and service restarts require separate evidence.

## Known findings

FastMCP validates the return types declared by the server. On the base revision, five MCP calls return tool errors because their values violate the declared output schema. Each counts toward exit 1.

| Check | Server finding |
| --- | --- |
| `MCP list_messages empty index` | The tool returns the string `No messages to display.` where FastMCP expects a list. |
| `MCP list_events empty index` | The tool returns the string `No events to display.` where FastMCP expects a list. |
| `MCP list_chats seeded index` | The tool returns a list containing a `Chat` object where FastMCP expects a dictionary for each item. |
| `MCP list_messages seeded index` | The tool returns a formatted message string where FastMCP expects a list. |
| `MCP list_events seeded index` | The tool returns a formatted event string where FastMCP expects a list. |

`MCP download_media cached fixture` is a suspected server bug in offline cached retrieval. The fixture includes a message row with `media_type=document` and a cached file with known bytes. The authenticated REST call for that message and chat returns HTTP 200 with the expected filename and path, and reading that path yields the fixture bytes. The Python `whatsapp.download_media` calls `_bridge_ready()` before it posts to `/api/download`. The disconnected bridge returns HTTP 503 from `/api/health`, so the helper returns `None` and the MCP tool reports `success: false` with `Failed to download media`. It never reaches the REST cache lookup. This also counts toward exit 1.

## Cleanup

The verifier closes the MCP session, reaps its two Go processes, checks that its port is free, and removes its runtime directory on success or failure. Check the final `ss -ltn` output for port 8080 and the runtime removal line. The transcript and any optional shared caches survive.

## Helpers

`./.cursor/skills/verify-whatsapp-agent-plugin/verify.py` manages the full run and invokes its own MCP probe with the isolated environment. `offline_rest_test.go` is Go source compiled into the temporary test binary through the overlay.
