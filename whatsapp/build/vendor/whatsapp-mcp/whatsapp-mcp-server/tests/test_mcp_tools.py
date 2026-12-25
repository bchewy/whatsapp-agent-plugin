"""Call the tools through the MCP layer, where result validation can break them."""

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER_DIR))

import main  # noqa: E402
from whatsapp import Chat  # noqa: E402


def call(name: str, arguments: dict) -> str:
    content = asyncio.run(main.mcp.call_tool(name, arguments))
    return "".join(block.text for block in content)


class McpToolTests(unittest.TestCase):
    def test_dataclass_results_survive_the_mcp_layer(self):
        chat = Chat(jid="1@g.us", name="Team", last_message_time=None)
        with mock.patch.object(main, "whatsapp_list_chats", return_value=[chat]):
            self.assertEqual(json.loads(call("list_chats", {}))["name"], "Team")

    def test_text_results_survive_the_mcp_layer(self):
        with mock.patch.object(main, "whatsapp_list_messages", return_value="hello"):
            self.assertEqual(call("list_messages", {}), "hello")

    def test_every_tool_is_annotated_and_unstructured(self):
        for tool in asyncio.run(main.mcp.list_tools()):
            with self.subTest(tool=tool.name):
                self.assertIsNotNone(tool.annotations)
                self.assertIsNone(tool.outputSchema)

    def test_tools_that_need_confirmation_are_not_read_only(self):
        for tool in asyncio.run(main.mcp.list_tools()):
            if any(arg.startswith("confirm_") for arg in tool.inputSchema["properties"]):
                with self.subTest(tool=tool.name):
                    self.assertFalse(tool.annotations.readOnlyHint)


if __name__ == "__main__":
    unittest.main()
