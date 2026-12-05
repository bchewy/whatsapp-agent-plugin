# Media, backfill, and groups

The plugin can retrieve media, request older history, and manage WhatsApp groups. A disconnected bridge can still serve a file already in its local cache through REST.

## Sub-features

- `cached-media` resolves a local file through the download route.
- `mcp-health-gate` stops MCP download and backfill when bridge health reports 503.
- `disconnected-operations` reports the missing connection at the REST backfill and group info routes.

## How to get to it (user POV)

- Call `download_media` or `backfill_events` in an MCP client.
- Access `POST /api/download`, `POST /api/events/backfill`, or `POST /api/groups/info` with a token.

## Driving it with verify.py

**Preconditions**

Use the disconnected harness and synthetic chat, message, and cached file produced by the [launch command](../SKILL.md#launch).

- **Retrieve cached media.** Run `./.cursor/skills/verify-whatsapp-agent-plugin/verify.py`. Find the authenticated POST for `fixture-media` at `/api/download`. HTTP 200 identifies the synthetic file. The verifier checks the returned path and independently reads the expected bytes.
- **Request history or group info.** Find the authenticated REST probes with the fixture chat. Both return HTTP 500 with a disconnected-client message.
- **Observe the MCP refusal.** Find `backfill_events` and `download_media` in the MCP transcript. They report failure. Backfill includes the HTTP 503 reason and download logs it to stderr.

## Gotchas

- Cached-file success is reachable through REST. The MCP health gate also applies when the requested file is already cached.
- Live media transfer, successful backfill and its anchor selection, and group changes require a paired session or targeted tests below the network boundary.
