# Watchdog decisions

The watchdog reads bridge state and log signals to decide whether an intervention is warranted.

## Sub-features

- `keepalive` recognizes a current timeout warning.
- `restart-marker` ignores a warning from before the most recent restart.
- `decide` recommends a restart for a stale, disconnected bridge with a socket-death signal and waits when that signal is absent.

## How to get to it (user POV)

- Pass synthetic log lines on stdin to the watchdog's `scan-log` mode.
- Pass synthetic health and log state via `WD_*` variables to its `decide` mode.

## Driving it with verify.py

**Preconditions**

Use the synthetic inputs in the [launch command](../SKILL.md#launch).

- **Scan logs.** Run `./.cursor/skills/verify-whatsapp-agent-plugin/verify.py`. The `scan-log` invocation exits 0 for `Keepalive timed out` and 1 after an added restart marker.
- **Decide.** Find the two `decide` invocations with HTTP 503 and 1201 seconds of staleness. `WD_LOG_SUSPECT=1` produces `restart`. `WD_LOG_SUSPECT=0` produces `ok`. The disposable filesystem has the same entries after both calls.

## Gotchas

- `restart` is decision output. The verifier runs only the two pure modes. Actual restart and service management behavior remains outside this run.
