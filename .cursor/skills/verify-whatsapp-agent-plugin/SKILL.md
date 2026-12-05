---
name: verify-whatsapp-agent-plugin
description: Verify the WhatsApp Agent Plugin's Go bridge REST API, Python stdio MCP tools, and watchdog behavior on Linux with a disposable, unpaired store.
---

# Verify WhatsApp Agent Plugin

Read the [feature map](features/README.md) before reporting coverage. The checks require Linux with `ss`, Go with a C compiler for SQLite, Python 3.11+, `uv`, and Bash. Use a checkout of the revision under test.

## Launch

From the repository root, run the verifier. To reuse caches in a workspace-write sandbox, optionally set these first.

```bash
export GOCACHE=/tmp/wa-pstack-codex-gocache GOPATH=/tmp/wa-pstack-codex-gopath GOMODCACHE=/tmp/wa-pstack-codex-gopath/pkg/mod UV_CACHE_DIR=/tmp/wa-pstack-codex-uvcache XDG_CACHE_HOME=/tmp/wa-pstack-codex-cache GOFLAGS=-mod=mod
```

```bash
./.cursor/skills/verify-whatsapp-agent-plugin/verify.py
```

The verifier uses `mktemp -d` for its runtime and chooses a free loopback port other than 8080. It sets `WHATSAPP_MCP_STORE_DIR`, `WHATSAPP_BRIDGE_PORT`, `WHATSAPP_BRIDGE_BIN`, `WHATSAPP_BRIDGE_TOKEN`, `XDG_DATA_HOME`, `XDG_STATE_HOME`, and `WHATSAPP_BRIDGE_SUPPRESS_QR=1`. It builds and launches the production bridge with `go build`. An empty store with QR suppressed makes the bridge initialize SQLite, report that it is unpaired, and exit before binding REST.

The verifier then builds a Go test binary with `go test -c -overlay` and starts the production REST server from that harness with a disconnected client. The harness uses the same disposable store and never connects to WhatsApp. Use the verifier's automatic teardown. Keep the installed bridge, default service scripts, paired stores, and port 8080 out of the run.

## Doctor

Read the first health probe in the transcript. `ss -H -ltnp` must show the recorded harness PID listening on the selected loopback port. The authenticated `GET /api/health` must return HTTP 503 with `success`, `connected`, and `logged_in` all false. That combination establishes readiness for offline checks. If the doctor fails, use its transcript and the harness log printed during teardown.

## Drive

The launch command runs every mapped check in one isolated run.

- The REST probes check authentication, allowed methods, request validation, disconnected responses, and reading a cached synthetic media file. The bridge accepts its token through `X-WhatsApp-Bridge-Token`. The same credential in an HTTP Authorization Bearer header returns 401.
- The MCP probe uses `uv run --no-project` with the vendored project dependencies and a verification-only `mcp<2` constraint for the server's FastMCP import. It starts the real `main.py` over stdio and drives tool discovery, SQLite reads, and the HTTP health gate. Autostart scripts stay outside this path.
- The watchdog checks run `bash whatsapp/scripts/watchdog.sh decide` and `bash whatsapp/scripts/watchdog.sh scan-log` with synthetic inputs. The verifier compares the disposable filesystem before and after these calls.
- The suites run `go test ./...` from the bridge directory and pytest over root `tests/` and the vendored MCP server's `tests/`.

## Evidence

Keep the transcript at the printed `/tmp/wa-pstack-codex-evidence-*.txt` path. It records commands and exit codes, HTTP requests and responses, MCP tool arguments and results, and listener checks. Read it after cleanup and report each outcome. The harness checks the cached file's path and bytes as well as the HTTP response. Use the synthetic rows to compare MCP results and errors against known data.

Treat an MCP line marked `FAIL (base output schema)` as a failed user journey even when the verifier completes. Report a paired operation as blocked by the missing session. Successful pairing, live message ingest, history sync, delivery, network media download, group changes, desktop accessibility, and service restarts require separate evidence.

## Cleanup

The verifier closes the MCP session, reaps its two Go processes, checks that its port is free, and removes its runtime directory on success or failure. Check the final `ss -ltn` output for port 8080 and the runtime removal line. The transcript and any optional shared caches survive.

## Helpers

`./.cursor/skills/verify-whatsapp-agent-plugin/verify.py` manages the full run and invokes its own MCP probe with the isolated environment. `offline_rest_test.go` is Go source compiled into the temporary test binary through the overlay.
