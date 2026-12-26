"""Install mcp-read-only-grafana from PyPI the way users do, and use it over MCP.

The other checks run the code of this repository, mostly with the locked
dependencies. Users get the published package with the newest dependencies it
allows, so a new release of one of those can break an install that no change
here would show. A web server on this machine stands in for Grafana.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOKEN = "made-up-token"
ANSWER = [{"uid": "f1", "title": "From the service", "type": "dash-folder"}]

# The path and the Authorization header of each request.
REQUESTS: list[tuple[str, str | None]] = []


class Service(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        REQUESTS.append((self.path.partition("?")[0], self.headers["Authorization"]))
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
    (home / "config" / "connections.yaml").write_text(
        f"- connection_name: check\n  url: {url}\n  description: check\n"
    )

    REQUESTS.clear()
    server = subprocess.Popen(
        run, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    # Ends the wait for an answer that never comes.
    timer = threading.Timer(120, server.kill)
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
        server.kill()
        server.wait()
    assert not result.get("isError"), result
    assert "From the service" in json.dumps(result), result
    assert REQUESTS == [("/api/search", f"Bearer {TOKEN}")], REQUESTS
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
