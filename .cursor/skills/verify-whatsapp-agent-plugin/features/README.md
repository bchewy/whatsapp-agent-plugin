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
- Report a tool error even when the run continues through other checks.
- Mark paired entry points as blocked with the observed refusal and the missing precondition.

## Features

- [Bridge health and access](bridge-health.md) covers fresh startup, health, and REST access checks.
- [Search the local index](local-index.md) covers MCP discovery and chat, message, and event results.
- [Media, backfill, and groups](bridge-actions.md) covers cached media and the disconnected boundaries for bridge operations.
- [Watchdog decisions](watchdog.md) covers keepalive signals, restart markers, and pure decision output.
