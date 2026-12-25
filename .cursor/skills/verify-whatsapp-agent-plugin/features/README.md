# WhatsApp Agent Plugin verification map

Use this index to map the [verification skill](../SKILL.md) transcript to user-visible features.

## Baseline preconditions

- Run from the checkout under test on Linux.
- The verifier builds the checkout, creates a fresh unpaired store, and claims a randomly selected free loopback port.
- The doctor must show the harness PID owns the port and the token-authenticated health request returns disconnected JSON.

## Driving conventions

- Run each recipe through `./.cursor/skills/verify-whatsapp-agent-plugin/verify.py` from the repository root.
- Keep the store and token private to the run. Use synthetic fixtures and never pair, send, or use the installed bridge.
- Read the transcript after cleanup using the path printed at launch.

## Proof and reporting

- Record each action, its response, and any observable state used to confirm it.
- Use the final `SUMMARY:` and `FAILED:` lines to report outcomes. The [known findings](../SKILL.md#known-findings) count as failures.
- Mark paired entry points as blocked with the observed refusal and the missing precondition.

## Features

- [Bridge health and access](bridge-health.md) covers fresh startup, health, and REST access checks.
- [Search the local index](local-index.md) checks MCP discovery and empty and seeded queries. Discovery and empty `list_chats` pass on the base revision. Five queries fail output validation.
- [Media, backfill, and groups](bridge-actions.md) checks REST cache retrieval, compares it with MCP `download_media`, and checks disconnected refusals for backfill and group info. Only the MCP cached-media comparison fails on the base revision.
- [Watchdog decisions](watchdog.md) covers keepalive signals, restart markers, and pure decision output.
