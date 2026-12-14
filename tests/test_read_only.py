import tomllib
import unittest
from pathlib import Path

from robinhood_review.codex_mcp import CodexMcp, CodexMcpError, READ_TOOLS, SERVER, SERVER_URL


class ReadOnlyTests(unittest.TestCase):
    def test_chat_and_cli_expose_same_research_tools(self):
        config_path = Path(__file__).resolve().parents[1] / ".codex" / "config.toml"
        with config_path.open("rb") as config_file:
            server = tomllib.load(config_file)["mcp_servers"][SERVER]
        self.assertEqual(server["url"], SERVER_URL)
        self.assertEqual(set(server["enabled_tools"]), READ_TOOLS)
        self.assertTrue(all(tool.startswith("get_") or tool == "search" for tool in READ_TOOLS))

    def test_order_tool_is_rejected_before_any_connection(self):
        with self.assertRaisesRegex(CodexMcpError, "outside the Robinhood research allowlist"):
            CodexMcp().call("place_equity_order")
