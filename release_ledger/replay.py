"""Loopback-only HTTP transport for repeatable OpenMinion SDK runs."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOOLS = {"inspect": "inspect_commit_range", "scan": "scan_changed_workflows"}
Exchange = Callable[[str, dict, str | None], tuple[int, dict]]


def last_stage(messages: list[dict]) -> dict:
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        try:
            value = json.loads(message.get("content") or "")
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict) and value.get("stage") in {"inspect", "scan", "triage", "review"}:
            return value
    raise ValueError("Release Ledger stage missing")


def replay_verdict(facts: list[dict]) -> dict:
    blockers = [fact for fact in facts if fact["severity"] == "blocker"]
    primary = (blockers or facts)[:1]
    return {
        "decision": "HOLD" if blockers else "REVIEW" if facts else "PASS",
        "finding_ids": [fact["id"] for fact in facts],
        "first_fix": primary[0]["id"] if primary else None,
    }


def chat_response(model: str, content: str | None, *, tool_name: str | None = None) -> dict:
    message = {"role": "assistant", "content": content}
    if tool_name:
        message["tool_calls"] = [
            {"id": f"call_{tool_name}", "type": "function", "function": {"name": tool_name, "arguments": "{}"}}
        ]
    return {
        "id": "chatcmpl-ledger-replay",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if tool_name else "stop"}],
    }


def replay_exchange(exercise_retry: bool = False) -> Exchange:
    def exchange(path: str, body: dict, _authorization: str | None) -> tuple[int, dict]:
        if path != "/v1/chat/completions":
            return 404, {"error": {"message": "Unknown replay route"}}
        messages = body.get("messages", [])
        stage = last_stage(messages)
        name = stage["stage"]
        model = body["model"]
        if name in TOOLS:
            tool_name = TOOLS[name]
            advertised = {entry["function"]["name"] for entry in body.get("tools", [])}
            # The SDK can append a continuation user message after a tool receipt.
            executed = any(
                message.get("role") == "tool" and message.get("tool_call_id") == f"call_{tool_name}"
                for message in messages
            )
            if tool_name in advertised and not executed:
                return 200, chat_response(model, None, tool_name=tool_name)
            return 200, chat_response(model, "Evidence recorded.")
        verdict = replay_verdict(stage["findings"])
        if exercise_retry and name == "review" and stage["attempt"] == 1:
            verdict = {"decision": "PASS", "finding_ids": [], "first_fix": None}
            if not stage["findings"]:
                verdict["decision"] = "HOLD"
        return 200, chat_response(model, json.dumps(verdict))

    return exchange


@contextmanager
def serve_json(exchange: Exchange) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, _format: str, *_args: object) -> None:
            pass

        def do_POST(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 512 * 1024:
                    raise ValueError("Invalid request size")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError("Expected a JSON object")
                status, value = exchange(self.path, body, self.headers.get("Authorization"))
            except (ValueError, TypeError, KeyError, IndexError):
                status, value = 400, {"error": {"message": "Unsupported replay request"}}
            data = json.dumps(value).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()
