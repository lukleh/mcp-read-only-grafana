"""Install mcp-read-only-grafana from PyPI the way users do, and use it over MCP.

A new release of a dependency can break the published package without a change
in this repository. The other checks have no scheduled run, and they do not use
the server over MCP from an installed package.

A web server on this machine stands in for Grafana.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

TOKEN = "made-up-token"
TIMEOUT_S = 120
ANSWER = [{"uid": "f1", "title": "From the service", "type": "dash-folder"}]

# The path, the parameters and the Authorization header of each request.
REQUESTS: list[tuple[str, dict[str, str], str | None]] = []


class Service(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        url = urlsplit(self.path)
        REQUESTS.append(
            (url.path, dict(parse_qsl(url.query)), self.headers["Authorization"])
        )
        body = json.dumps(ANSWER).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        pass


def ask(server: subprocess.Popen[str], number: int, method: str, params: dict) -> dict:
    """Send one MCP request and wait for its answer."""
    message = {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
    print(json.dumps(message), file=server.stdin, flush=True)
    for line in server.stdout:
        answer = json.loads(line)
        if answer.get("id") == number:
            assert "result" in answer, answer
            return answer["result"]
    raise SystemExit(f"The server ended without answering {method}.")


def stop(server: subprocess.Popen[str]) -> None:
    """Stop uvx and the server that it started, which outlives a killed uvx."""
    # macOS reports a group that has ended already as a missing permission.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(server.pid, signal.SIGKILL)


def check(command: str, python: str, home: Path, url: str) -> None:
    run = [
        *("uvx", "--refresh", "--isolated", "--python", python),
        *("--from", "mcp-read-only-grafana", command),
        *("--config-dir", f"{home}/config"),
        *("--state-dir", f"{home}/state"),
        *("--cache-dir", f"{home}/cache"),
    ]
    env = os.environ | {"GRAFANA_API_KEY_CHECK": TOKEN}
    subprocess.run([*run, "--write-sample-config"], env=env, check=True)
    config = home / "config" / "connections.yaml"
    if command == "mcp-read-only-grafana":
        # Every connection of the sample needs a key to be valid.
        names = re.findall(r"^- connection_name: (\w+)$", config.read_text(), re.MULTILINE)
        keys = {f"GRAFANA_API_KEY_{name.upper()}": TOKEN for name in names}
        subprocess.run([*run, "validate-config"], env=env | keys, check=True)
    json.loads((home / "config" / "connections.schema.json").read_text())
    config.write_text(f"- connection_name: check\n  url: {url}\n  description: check\n")

    REQUESTS.clear()
    server = subprocess.Popen(
        run,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    # Ends the wait for an answer that never comes: `ask` fails on the closed pipe.
    timer = threading.Timer(TIMEOUT_S, stop, [server])
    timer.start()
    try:
        client = {"name": "published-package-check", "version": "1"}
        started = ask(
            server,
            1,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": client,
            },
        )
        ready = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        print(json.dumps(ready), file=server.stdin, flush=True)
        tools = {tool["name"] for tool in ask(server, 2, "tools/list", {})["tools"]}
        assert "list_folders" in tools, tools
        writes = command == "mcp-grafana-write"
        assert ("create_folder" in tools) == writes, tools
        result = ask(
            server,
            3,
            "tools/call",
            {"name": "list_folders", "arguments": {"connection_name": "check"}},
        )
    finally:
        timer.cancel()
        stop(server)
        server.wait()
    assert not result.get("isError"), result
    (folder,) = json.loads(result["content"][0]["text"])
    assert (folder["uid"], folder["title"]) == ("f1", "From the service"), result
    ((path, params, authorization),) = REQUESTS
    assert (path, params["type"], params["page"], authorization) == (
        "/api/search",
        "dash-folder",
        "1",
        f"Bearer {TOKEN}",
    ), REQUESTS
    version = started["serverInfo"]["version"]
    print(f"{command} {version} on Python {python}: {len(tools)} tools, works")


def main() -> None:
    service = ThreadingHTTPServer(("127.0.0.1", 0), Service)
    threading.Thread(target=service.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{service.server_port}"
    for command in ("mcp-read-only-grafana", "mcp-grafana-write"):
        with tempfile.TemporaryDirectory() as home:
            check(command, sys.argv[1], Path(home), url)


if __name__ == "__main__":
    main()
