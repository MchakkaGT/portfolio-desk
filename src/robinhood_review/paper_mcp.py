"""Expose the guarded Paper Lab operations to local scheduled Codex chats."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import stat
import sys
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

from .codex_mcp import CodexMcp, CodexMcpError
from .paper import PaperBook
from .practice import enter, monitor
from .schedule import Schedule


SERVER = "portfolio-desk-paper"
MAX_MESSAGE_BYTES = 64 * 1024
SUPPORTED_VERSIONS = {"2025-03-26", "2025-06-18", "2025-11-25"}
TOKEN_PATTERN = r"^lease-[A-Za-z0-9_-]{32}$"
NUMBER = {"type": ["number", "string"]}
CANDIDATE_FIELDS = {
    "quantity": NUMBER,
    "fee_per_unit": NUMBER,
    "slippage_bps": NUMBER,
    "max_loss": NUMBER,
    "max_concentration_pct": NUMBER,
    "max_spread_pct": NUMBER,
    "rate": NUMBER,
    "dividend_yield": NUMBER,
    "earnings_at": {"type": "string"},
    "scenario_source": {"type": "string"},
    "scenarios": {
        "type": "array",
        "minItems": 2,
        "maxItems": 20,
        "items": {
            "type": "object",
            "properties": {"move_pct": NUMBER, "weight": NUMBER, "iv_multiplier": NUMBER},
            "required": ["move_pct", "weight"],
            "additionalProperties": False,
        },
    },
}
CANDIDATE_REQUIRED = {
    "quantity", "fee_per_unit", "slippage_bps", "max_loss",
    "scenario_source", "scenarios",
}


def tool(name, description, properties, *, read_only=False):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": read_only, "destructiveHint": False, "openWorldHint": True},
    }


LEASE = {"lease_token": {"type": "string", "pattern": TOKEN_PATTERN}}
TOOLS = {
    "paper_health": tool("paper_health", "Check the official read-only quote connection. No ledger write.", {}, read_only=True),
    "paper_monitor": tool("paper_monitor", "Update virtual positions and outcomes using official Robinhood quotes and an active Paper Lab lease.", LEASE),
    "paper_enter": tool("paper_enter", "Validate a recorded Paper Lab prediction and, if eligible, simulate an entry using official Robinhood quotes.", {
        **LEASE, "prediction_id": {"type": "integer", "minimum": 1},
        "candidate": {"type": "object", "properties": CANDIDATE_FIELDS,
                      "required": sorted(CANDIDATE_REQUIRED), "additionalProperties": False},
    }),
}


class LeaseStopped(RuntimeError):
    """The scheduled operation has no active Paper Lab lease."""


def require_plain_path(path):
    """Keep the host process from following links supplied through the workspace."""
    for entry in (*reversed(path.parents), path):
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("The Paper Lab data path contains a link or reparse point.")
        if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
            raise ValueError("The Paper Lab data path contains a multiply linked file.")


class GuardedBook(PaperBook):
    def __init__(self, path, check):
        super().__init__(path)
        self.check = check

    @contextmanager
    def _write(self):
        self.check()
        with super()._write() as db:
            self.check()
            yield db
            self.check()


class PaperTools:
    def __init__(self, directory, mcp_factory):
        self.directory = directory
        self.ledger = directory / "paper.sqlite3"
        self.guard_path = directory / "desktop_schedule.sqlite3"
        self.lock_path = directory / "paper_mcp_lock.sqlite3"
        self.mcp_factory = mcp_factory

    def _check_path(self, path):
        for suffix in ("", "-journal", "-wal", "-shm"):
            require_plain_path(path.with_name(path.name + suffix))

    def _check_lease(self, token):
        self._check_path(self.guard_path)
        self._check_path(self.ledger)
        if Schedule(self.guard_path).check("paper", token)["decision"] != "run":
            raise LeaseStopped("No active Paper Lab lease.")
        if not self.ledger.is_file():
            raise ValueError("The configured Paper Lab ledger is missing.")

    @contextmanager
    def _lock(self):
        self._check_path(self.lock_path)
        with closing(sqlite3.connect(self.lock_path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield

    def call(self, name, args):
        if not isinstance(args, dict) or set(args) != set(TOOLS[name]["inputSchema"]["properties"]):
            raise ValueError("Invalid Paper Lab tool arguments.")
        if name == "paper_health":
            with self.mcp_factory() as client:
                self._verify_connection(client)
            return {"official_quote_connection": True, "ledger_written": False}

        token = args["lease_token"]
        if not isinstance(token, str) or re.fullmatch(TOKEN_PATTERN, token) is None:
            raise ValueError("Invalid Paper Lab lease token.")

        def check():
            self._check_lease(token)

        check()
        if name == "paper_enter":
            self._validate_entry_args(args)
        with self._lock():
            check()
            book = GuardedBook(self.ledger, check)
            with self.mcp_factory() as client:
                if name == "paper_monitor":
                    self._verify_connection(client)
                    return monitor(book, mcp_factory=lambda: nullcontext(client))
                payload = {"prediction_id": args["prediction_id"], "candidate": args["candidate"]}
                return enter(book, payload, mcp_factory=lambda: nullcontext(client))

    @staticmethod
    def _verify_connection(client):
        result = client.call("get_equity_quotes", {"symbols": ["SPY"]})
        if not result.get("results"):
            raise CodexMcpError("Robinhood returned no reference quote.")

    @staticmethod
    def _validate_entry_args(args):
        prediction_id, candidate = args["prediction_id"], args["candidate"]
        if type(prediction_id) is not int or not 0 < prediction_id <= 2**63 - 1:
            raise ValueError("A valid recorded prediction ID is required.")
        if not isinstance(candidate, dict) or not CANDIDATE_REQUIRED <= candidate.keys() <= CANDIDATE_FIELDS.keys():
            raise ValueError("Supply only Paper Lab candidate assumptions. Quotes come from Robinhood.")
        for field, value in candidate.items():
            if field in {"earnings_at", "scenario_source"} and not isinstance(value, str):
                raise ValueError("Use text for the earnings date and scenario source.")
            if CANDIDATE_FIELDS[field] is NUMBER and type(value) not in {int, float, str}:
                raise ValueError("Use numbers or decimal strings for candidate quantities and assumptions.")
        scenarios = candidate["scenarios"]
        if (not isinstance(scenarios, list) or not 2 <= len(scenarios) <= 20
                or any(not isinstance(row, dict) or not {"move_pct", "weight"} <= row.keys()
                       <= {"move_pct", "weight", "iv_multiplier"}
                       or any(type(value) not in {int, float, str} for value in row.values()) for row in scenarios)):
            raise ValueError("Supply two to twenty weighted scenarios using the documented fields.")


def error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def invalid_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}.")


def dispatch(request, service):
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
        return error(None, -32600, "Invalid request.")
    if "id" not in request:
        return None
    request_id = request["id"]
    if request_id is not None and type(request_id) not in {str, int}:
        return error(None, -32600, "Invalid request ID.")
    method = request["method"]
    params = request.get("params", {})
    if not isinstance(params, dict):
        return error(request_id, -32602, "Invalid parameters.")
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if isinstance(version, str) and version in SUPPORTED_VERSIONS else "2025-11-25",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER, "version": "1.0.0"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": list(TOOLS.values())}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOLS:
            return error(request_id, -32602, "Unknown Paper Lab tool.")
        try:
            payload = service.call(name, params.get("arguments", {}))
            contents = json.dumps(payload, allow_nan=False)
            failed = False
        except (LeaseStopped, CodexMcpError, ValueError) as exc:
            payload = {"error": str(exc)}
            contents = json.dumps(payload)
            failed = True
        except (OSError, sqlite3.Error, KeyError, TypeError, ArithmeticError):
            payload = {"error": "Paper Lab operation failed. Inspect the local ledger before retrying."}
            contents = json.dumps(payload)
            failed = True
        result = {"structuredContent": payload, "content": [{"type": "text", "text": contents}], "isError": failed}
    else:
        return error(request_id, -32601, "Method not found.")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def serve(service, source, output):
    while line := source.readline(MAX_MESSAGE_BYTES + 1):
        if len(line) > MAX_MESSAGE_BYTES:
            break
        try:
            request = json.loads(line.decode("utf-8"), parse_constant=invalid_json_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            response = error(None, -32700, "Invalid JSON.")
        else:
            response = dispatch(request, service)
        if response is not None:
            output.write(json.dumps(response, allow_nan=False).encode("utf-8") + b"\n")
            output.flush()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--codex", required=True, type=Path)
    args = parser.parse_args(argv)
    if not args.data_dir.is_absolute() or not args.data_dir.is_dir():
        parser.error("--data-dir must be an existing absolute directory.")
    if not args.codex.is_absolute() or not args.codex.is_file():
        parser.error("--codex must be an existing absolute executable path.")
    require_plain_path(args.data_dir)

    def broker():
        return CodexMcp(str(args.codex), disabled_stdio_servers=(SERVER,))

    serve(PaperTools(args.data_dir, broker), sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
