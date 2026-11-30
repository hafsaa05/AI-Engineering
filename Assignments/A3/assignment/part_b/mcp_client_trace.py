"""
Part B.3: trace every JSON-RPC message between a client and the Part B server.

Starts assignment/part_b/mcp_server.py over stdio and runs the MCP exchange
by hand, the same way steps/02_mcp_raw.py does:

    1. initialize                 (request,      client -> server)
       its result                 (response,     server -> client)
    2. notifications/initialized  (notification, client -> server, no reply)
    3. tools/list                 (request + response)
    4. tools/call search_cafe_docs (request + response)

Raw JSON lines are used on purpose (no SDK on the client side): the SDK hides
the messages, and seeing them is the point of this file.

Every message is logged with its direction, kind, method and id, after being
sanitized (secret-looking keys redacted, long strings truncated with their
original length stated).

Usage (inside the container):
    docker compose exec app uv run python assignment/part_b/mcp_client_trace.py
    docker compose exec app uv run python assignment/part_b/mcp_client_trace.py \\
        --query "Is there wifi?" --top-k 2 --topic faq

Writes:
    assignment/results/part_b_trace.json
    assignment/results/part_b_trace.md
"""

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "2025-06-18"  # same as steps/02_mcp_raw.py

SERVER_SCRIPT = Path(__file__).resolve().parent / "mcp_server.py"
RESULTS_DIR = Path(__file__).resolve().parent.parent / "results"

# Strings longer than this are cut in the log (the length is recorded).
MAX_STRING_CHARS = 300

# Keys whose values are never written to the log.
SECRET_KEYS = {"password", "token", "secret", "api_key", "apikey", "authorization", "cookie"}


# =============================================================================
# Sanitizing and logging
# =============================================================================

def sanitize(value: Any, max_chars: int = MAX_STRING_CHARS) -> Any:
    """Copy a JSON value, redacting secret-looking keys and truncating long strings."""
    if isinstance(value, dict):
        return {
            k: "[REDACTED]" if k.lower() in SECRET_KEYS else sanitize(v, max_chars)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [sanitize(v, max_chars) for v in value]
    if isinstance(value, str) and len(value) > max_chars:
        return value[:max_chars] + f"... [truncated, {len(value)} chars in total]"
    return value


def kind_of(message: dict[str, Any]) -> str:
    """Classify a JSON-RPC message by its shape."""
    if "method" in message:
        return "request" if "id" in message else "notification"
    return "error response" if "error" in message else "response"


class Trace:
    """Collects the logged messages in order."""

    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []
        self.method_by_id: dict[Any, str] = {}  # to label responses with their method

    def log(self, direction: str, message: dict[str, Any], raw_line: str) -> None:
        kind = kind_of(message)
        if kind == "request":
            self.method_by_id[message["id"]] = message["method"]
        method = message.get("method") or self.method_by_id.get(message.get("id"), "?")

        entry = {
            "seq": len(self.entries) + 1,
            "direction": direction,
            "kind": kind,
            "method": method,
            "id": message.get("id"),
            "raw_chars": len(raw_line),
            "message": sanitize(message),
        }
        self.entries.append(entry)

        id_part = f" id={entry['id']}" if entry["id"] is not None else ""
        print(f"\n#{entry['seq']} {direction}  {kind}: {method}{id_part}  ({entry['raw_chars']} chars)")
        print(json.dumps(entry["message"], indent=2, ensure_ascii=False))


# =============================================================================
# Sending and receiving (one line of JSON each way, as in step 02)
# =============================================================================

def send(proc: subprocess.Popen, trace: Trace, message: dict[str, Any]) -> None:
    """Write one message to the server's stdin as a single JSON line."""
    line = json.dumps(message, ensure_ascii=False)
    trace.log("client -> server", message, line)
    assert proc.stdin is not None
    proc.stdin.write(line + "\n")  # the newline ends the message
    proc.stdin.flush()


def receive_response(proc: subprocess.Popen, trace: Trace, request_id: int) -> dict[str, Any]:
    """
    Read lines from the server until the response to request_id arrives.

    Anything else the server sends first (for example a notification) is
    logged too, so the trace really contains every message.
    """
    assert proc.stdout is not None
    while True:
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("the server exited without answering (see its stderr above)")
        message = json.loads(line)
        trace.log("server -> client", message, line.rstrip("\n"))
        if message.get("id") == request_id and "method" not in message:
            return message


# =============================================================================
# Main
# =============================================================================

def run(query: str, top_k: int, topic: str | None) -> Trace:
    """Run the four exchanges and return the trace."""
    trace = Trace()

    # Same interpreter as this script (already inside the uv environment).
    # The server's stderr is passed through, so its log shows in the terminal
    # but never mixes with the JSON on stdout.
    proc = subprocess.Popen(
        [sys.executable, str(SERVER_SCRIPT)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=None,
        text=True,
        encoding="utf-8",
    )

    try:
        # 1. initialize: both sides state their protocol version and abilities.
        send(proc, trace, {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "part-b-trace-client", "version": "0.1.0"},
            },
        })
        receive_response(proc, trace, request_id=1)

        # 2. notifications/initialized: no id, so no reply. Do not read here.
        send(proc, trace, {"jsonrpc": "2.0", "method": "notifications/initialized"})

        # 3. tools/list: discover the tools and their input schemas.
        send(proc, trace, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        receive_response(proc, trace, request_id=2)

        # 4. tools/call: run one tool with arguments.
        arguments: dict[str, Any] = {"query": query, "top_k": top_k}
        if topic:
            arguments["topic"] = topic
        send(proc, trace, {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "search_cafe_docs", "arguments": arguments},
        })
        receive_response(proc, trace, request_id=3)

    finally:
        # Closing stdin gives the server EOF and it exits on its own.
        assert proc.stdin is not None
        proc.stdin.close()
        proc.wait(timeout=30)

    return trace


def to_markdown(trace: Trace, meta: dict[str, Any]) -> str:
    """Render the trace as a readable page."""
    lines = [
        "# Part B: JSON-RPC trace (client <-> Part B MCP server)",
        "",
        "- Server: `assignment/part_b/mcp_server.py` over stdio (one JSON message per line)",
        f"- Protocol version requested: `{meta['protocol_version']}`",
        f"- tools/call: `search_cafe_docs` with `{json.dumps(meta['arguments'])}`",
        f"- Strings longer than {MAX_STRING_CHARS} characters are truncated; secret-looking keys are redacted",
        "",
        "| # | Direction | Kind | Method | id | Raw size |",
        "|---|---|---|---|---|---|",
    ]
    for e in trace.entries:
        id_cell = "" if e["id"] is None else e["id"]
        lines.append(
            f"| {e['seq']} | {e['direction']} | {e['kind']} | `{e['method']}` | {id_cell} | {e['raw_chars']} chars |"
        )
    lines.append("")

    for e in trace.entries:
        id_part = f", id={e['id']}" if e["id"] is not None else ""
        lines.append(f"## {e['seq']}. {e['direction']}: `{e['method']}` ({e['kind']}{id_part})")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(e["message"], indent=2, ensure_ascii=False))
        lines.append("```")
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Trace the MCP JSON-RPC exchange with the Part B server")
    parser.add_argument("--query", default="Can I bring my pet?", help="query for search_cafe_docs")
    parser.add_argument("--top-k", type=int, default=2, help="top_k for search_cafe_docs")
    parser.add_argument("--topic", default=None, help="optional topic filter")
    args = parser.parse_args()

    trace = run(args.query, args.top_k, args.topic)

    arguments: dict[str, Any] = {"query": args.query, "top_k": args.top_k}
    if args.topic:
        arguments["topic"] = args.topic
    meta = {
        "protocol_version": PROTOCOL_VERSION,
        "arguments": arguments,
        "created_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    json_path = RESULTS_DIR / "part_b_trace.json"
    md_path = RESULTS_DIR / "part_b_trace.md"
    json_path.write_text(
        json.dumps({"meta": meta, "messages": trace.entries}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    md_path.write_text(to_markdown(trace, meta), encoding="utf-8")
    print(f"\nSaved {json_path}\nSaved {md_path}")


if __name__ == "__main__":
    main()
