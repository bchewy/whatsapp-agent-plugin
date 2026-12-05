# Search the local index

An MCP client can discover WhatsApp tools and query locally indexed chats, messages, and events.

## Sub-features

- `discover` lists the registered tools over MCP stdio.
- `chats` lists chats with an empty index and searches for a seeded chat by name.
- `messages` searches the message index by chat and caption.
- `events` searches the event index by chat and event name.

## How to get to it (user POV)

- Open the WhatsApp MCP server in a client and list its tools.
- Call `list_chats`, `list_messages`, or `list_events` from that client.

## Driving it with verify.py

**Preconditions**

Use the disposable store initialized by the bridge and the [launch command](../SKILL.md#launch). The verifier creates the synthetic rows after exercising the empty index.

- **Discover and read the empty index.** Run `./.cursor/skills/verify-whatsapp-agent-plugin/verify.py`. The named server `whatsapp` returns its tools and `list_chats` returns an empty list. `list_messages` and `list_events` return tool errors because FastMCP receives strings for the empty results.
- **Find the chat.** Check `list_chats` with `query="Verification chat"`. A successful result contains `verification@g.us`.
- **Find the message and event.** Check `list_messages` for `Verification caption` and `list_events` for `Verification event` in the fixture chat. Successful results identify `fixture-media` as a document and `fixture-event` as an event.

## Gotchas

- On the base revision, MCP 1.30.0 rejects the seeded chat result because it receives a `Chat` object where it expects a dictionary. It rejects the seeded message and event results because it receives formatted strings where it expects lists. All five output validation failures count in the summary and cause exit 1. See the [known findings](../SKILL.md#known-findings) for the check names.
- The synthetic rows exercise local query and formatting paths. Verifying which WhatsApp payloads become indexed rows requires separate ingest coverage.
