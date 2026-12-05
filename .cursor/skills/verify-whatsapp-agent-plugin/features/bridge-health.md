# Bridge health and access

Clients and supervisors query bridge health and use a shared token to access REST operations.

## Sub-features

- `fresh-start` initializes a store with QR suppression.
- `health` reports connection state through authenticated JSON.
- `access` rejects unauthenticated requests and checks methods and required inputs.

## How to get to it (user POV)

- Start the Go bridge and query `GET /api/health` on its configured loopback port.
- Use the REST API behind the plugin's send, download, history, and group actions.

## Driving it with verify.py

**Preconditions**

Use the checkout under test and the disposable store and loopback port from the [launch command](../SKILL.md#launch).

- **Fresh start.** Run `./.cursor/skills/verify-whatsapp-agent-plugin/verify.py`. The production binary creates its message DB and reports the unpaired state. The port remains unbound at this stage.
- **Health.** In the same run, find `GET /api/health` after the doctor identifies the harness PID. The token header yields 503 and three false state fields. A missing token or token supplied only as Authorization Bearer yields 401. POST yields 405.
- **Access.** Find each POST route's unauthenticated and empty authenticated probe. The responses are 401 and 400 respectively. The send probe always omits the recipient.

## Gotchas

- Fresh unpaired production startup exits before starting REST. The offline harness uses the production REST server with a disconnected client.
- A live HTTP 200 from a paired device remains outside the run. The Go suite separately covers the health handler's connected state.
