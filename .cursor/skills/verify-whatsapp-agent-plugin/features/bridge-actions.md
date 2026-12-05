# Media, backfill, and groups

The plugin can retrieve media, request older history, and manage WhatsApp groups. A disconnected bridge can still serve a file already in its local cache through REST.

## Sub-features

- `cached-media` resolves a local file through the REST download route and compares that result with the MCP `download_media` tool.
- `mcp-health-gate` checks that MCP backfill refuses to run when bridge health reports 503.
- `disconnected-operations` reports the missing connection at the REST backfill and group info routes.

## How to get to it (user POV)

- Call `download_media` or `backfill_events` in an MCP client.
- Access `POST /api/download`, `POST /api/events/backfill`, or `POST /api/groups/info` with a token.

## Driving it with verify.py

**Preconditions**

Use the disconnected harness and synthetic chat, message, and cached file produced by the [launch command](../SKILL.md#launch).

- **Retrieve cached media.** Run `./.cursor/skills/verify-whatsapp-agent-plugin/verify.py`. Find the authenticated POST for `fixture-media` at `/api/download` and the `download_media` call with the same message and chat IDs. The REST check expects HTTP 200 and reads the bytes from the returned path. The MCP comparison expects success and the same path and bytes.
- **Request history or group info.** Find the authenticated REST probes with the fixture chat. Both return HTTP 500 with a disconnected-client message.
- **Observe the MCP backfill refusal.** Find `backfill_events` in the MCP transcript. The expected refusal includes the HTTP 503 reason.

## Gotchas

- On the base revision, REST retrieves the cached file. The MCP tool returns `Failed to download media` because the health gate runs before the REST request. The comparison fails and counts in the summary. See the [known findings](../SKILL.md#known-findings).
- Live media transfer, successful backfill and its anchor selection, and group changes require a paired session or targeted tests below the network boundary.
