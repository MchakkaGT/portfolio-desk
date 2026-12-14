"""Call the official Robinhood MCP with Codex's existing OAuth connection."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic
from typing import Any


SERVER = "robinhood-trading"
SERVER_URL = "https://agent.robinhood.com/mcp/trading"
READ_TOOLS = frozenset({
    "get_accounts",
    "get_crypto_orders",
    "get_crypto_positions",
    "get_crypto_quotes",
    "get_earnings_calendar",
    "get_earnings_results",
    "get_equity_analyst_ratings",
    "get_equity_fundamentals",
    "get_equity_historicals",
    "get_equity_orders",
    "get_equity_positions",
    "get_equity_price_book",
    "get_equity_quotes",
    "get_financials",
    "get_option_chains",
    "get_option_instruments",
    "get_option_orders",
    "get_option_positions",
    "get_option_quotes",
    "get_pnl_trade_history",
    "get_portfolio",
    "get_realized_pnl",
    "get_sec_filing",
    "get_sec_filing_index",
    "get_watchlist_items",
    "get_watchlists",
    "search",
})


class CodexMcpError(RuntimeError):
    """An error suitable for display without printing account data or credentials."""

    def __init__(self, message, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


def _connection_error(message, details):
    # Inspect the remote error in memory. Never print its raw body.
    detail = json.dumps(details).casefold()
    if any(x in detail for x in ('unauthorized', 'authentication', 'oauth', '401', '403', 'sign in')):
        return CodexMcpError("Robinhood authorization is unavailable for this Windows user.")
    retryable = any(x in detail for x in ('429', '502', '503', '504', 'timeout', 'timed out',
                                           'rate limit', 'temporarily', 'connection', 'transport'))
    return CodexMcpError(message, retryable=retryable)


def codex_executable() -> str:
    """Resolve the native CLI before moving the app server to a temporary cwd."""
    override = os.environ.get("PORTFOLIO_DESK_CODEX")
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute() or not path.is_file():
            raise CodexMcpError("PORTFOLIO_DESK_CODEX must name an existing absolute executable path.")
    else:
        located = shutil.which("codex.exe" if os.name == "nt" else "codex")
        if located:
            path = Path(located)
        elif os.name == "nt" and os.environ.get("LOCALAPPDATA"):
            path = Path(os.environ["LOCALAPPDATA"]) / "Programs/OpenAI/Codex/bin/codex.exe"
        elif sys.platform == "darwin":
            path = next((candidate for candidate in (
                Path.home() / ".local/bin/codex",
                Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
            ) if candidate.is_file()), None)
        else:
            path = None
    if path is None or not path.is_file() or (os.name == "nt" and path.suffix.lower() != ".exe"):
        raise CodexMcpError("Install the native Codex CLI or set PORTFOLIO_DESK_CODEX to its absolute executable path.")
    return str(path.absolute())


class CodexMcp:
    """Run direct MCP calls in an ephemeral Codex thread without a model turn."""

    def __init__(
        self, executable: str | None = None, timeout: float = 30.0, *,
        disabled_stdio_servers: tuple[str, ...] = (),
    ) -> None:
        self.executable = executable
        self.timeout = timeout
        self.disabled_stdio_servers = disabled_stdio_servers
        self._directory: TemporaryDirectory[str] | None = None
        self._process: subprocess.Popen[str] | None = None
        self._messages: Queue[str | None] = Queue()
        self._request_id = 0
        self._thread_id: str | None = None

    def __enter__(self) -> CodexMcp:
        executable = self.executable or codex_executable()
        self._messages = Queue()
        self._directory = TemporaryDirectory(prefix="robinhood-review-")
        command = [
            executable,
            "app-server",
            "--listen",
            "stdio://",
            "-c",
            f"mcp_servers.{SERVER}.url={json.dumps(SERVER_URL)}",
            "-c",
            f"mcp_servers.{SERVER}.enabled_tools={json.dumps(sorted(READ_TOOLS))}",
            "-c",
            "analytics.enabled=false",
            "-c",
            "features.hooks=false",
            "-c",
            'history.persistence="none"',
        ]
        for server in self.disabled_stdio_servers:
            # A disabled entry still needs a transport when no user config defines it.
            command.extend(("-c", f"mcp_servers.{server}.command={json.dumps(executable)}",
                            "-c", f"mcp_servers.{server}.enabled=false"))
        try:
            self._process = subprocess.Popen(
                command,
                cwd=self._directory.name,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                bufsize=1,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            assert self._process.stdout is not None
            Thread(target=self._read, args=(self._process.stdout,), daemon=True).start()
            self._request("initialize", {
                "clientInfo": {"name": "robinhood-review", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True, "explicitGatewayOauth": True},
            })
            self._send({"method": "initialized"})
            result = self._request("thread/start", {
                "ephemeral": True,
                "approvalPolicy": "never",
                "sandbox": "read-only",
                "cwd": self._directory.name,
            })
            thread_id = result.get("thread", {}).get("id")
            if not isinstance(thread_id, str) or not thread_id:
                raise CodexMcpError("Codex did not start a temporary session.")
            self._thread_id = thread_id
        except OSError:
            self.close()
            raise CodexMcpError("Could not start Codex. Check that the Codex CLI is installed and on PATH.") from None
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        process, self._process = self._process, None
        self._thread_id = None
        if process is not None:
            if process.poll() is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        process.kill()
                    process.wait()
            for pipe in (process.stdin, process.stdout):
                if pipe is not None:
                    with suppress(OSError):
                        pipe.close()
        if self._directory is not None:
            self._directory.cleanup()
            self._directory = None

    def call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        if tool not in READ_TOOLS:
            raise CodexMcpError("That tool is outside the Robinhood research allowlist.")
        if self._thread_id is None:
            raise CodexMcpError("The Codex MCP session is closed.")
        result = self._request("mcpServer/tool/call", {
            "threadId": self._thread_id,
            "server": SERVER,
            "tool": tool,
            "arguments": arguments or {},
        })
        if result.get("isError"):
            raise _connection_error(f"Robinhood could not complete {tool}.", result.get("content"))
        content = result.get("structuredContent")
        data = content.get("data") if isinstance(content, dict) else None
        if not isinstance(data, dict):
            raise CodexMcpError(f"Robinhood returned no structured data for {tool}.")
        return data

    def _read(self, stdout: Any) -> None:
        try:
            for line in stdout:
                self._messages.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self._messages.put(None)

    def _send(self, message: dict[str, Any]) -> None:
        if self._process is None or self._process.stdin is None:
            raise CodexMcpError("The Codex MCP session is closed.")
        try:
            self._process.stdin.write(json.dumps(message) + "\n")
            self._process.stdin.flush()
        except OSError:
            raise CodexMcpError("Codex ended the MCP session before completing the request.", retryable=True) from None

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._request_id += 1
        request_id = self._request_id
        self._send({"id": request_id, "method": method, "params": params})
        deadline = monotonic() + self.timeout
        while monotonic() < deadline:
            try:
                line = self._messages.get(timeout=max(0, deadline - monotonic()))
            except Empty:
                break
            if line is None:
                status = self._process.poll() if self._process is not None else None
                raise CodexMcpError(f"Codex closed the MCP connection during {method} (exit status: {status}).",
                                    retryable=True)
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            if "method" in message and "id" in message:
                self._send({
                    "id": message["id"],
                    "error": {"code": -32601, "message": "Interactive server requests are disabled."},
                })
                continue
            if message.get("id") != request_id:
                continue
            result = message.get("result")
            if isinstance(result, dict):
                return result
            if method == "mcpServer/tool/call":
                raise _connection_error("Codex could not call the official Robinhood MCP.", message.get("error"))
            raise _connection_error(f"Codex could not complete MCP startup step {method}.", message.get("error"))
        raise CodexMcpError(f"Codex MCP timed out during {method}.", retryable=True)
