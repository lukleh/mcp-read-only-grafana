"""End-to-end tests: the installed commands over MCP against a real Grafana.

Each test starts `mcp-read-only-grafana` or `mcp-grafana-write` as a client would
and speaks MCP to it over stdio. Grafana, Prometheus and Loki run in throwaway
containers. Errors are never turned into skips: on the supported version, every
tool has to work.
"""

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

GRAFANA_IMAGE = "grafana/grafana:11.6.16"
PROMETHEUS_IMAGE = "prom/prometheus:v3.5.0"
LOKI_IMAGE = "grafana/loki:3.5.0"

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(180, func_only=True)]


def _docker(*args: str) -> str:
    done = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=170, check=False
    )
    assert done.returncode == 0, f"docker {args[0]} failed: {done.stderr}"
    return done.stdout.strip()


def _docker_is_available() -> bool:
    if shutil.which("docker") is None:
        return False
    with contextlib.suppress(subprocess.TimeoutExpired):
        done = subprocess.run(
            ["docker", "info"], capture_output=True, timeout=15, check=False
        )
        return done.returncode == 0
    return False


def _wait_for(check: Callable[[], Any], what: str, seconds: float = 60) -> Any:
    """Poll until check returns something true; connection errors mean not yet."""
    deadline = time.monotonic() + seconds
    while True:
        last: Any
        try:
            if last := check():
                return last
        except httpx.HTTPError as exc:
            last = exc
        assert time.monotonic() < deadline, f"{what} was not ready: {last!r}"
        time.sleep(0.2)


@dataclass
class Grafana:
    """The running Grafana and what was put into it."""

    url: str
    admin: httpx.Client
    viewer_token: str
    admin_token: str
    now: int

    def api(self, method: str, path: str, body: Any = None) -> Any:
        response = self.admin.request(method, f"/api{path}", json=body)
        assert response.is_success, f"{method} {path}: {response.text}"
        return response.json()


def _alert_rule(
    title: str, folder_uid: str, group: str, expr: str = "vector(1)"
) -> dict[str, Any]:
    """A rule that fires at its first evaluation when the query is above 0."""
    window = {"from": 300, "to": 0}
    return {
        "title": title,
        "folderUID": folder_uid,
        "ruleGroup": group,
        "orgID": 1,
        "condition": "B",
        "for": "0s",
        "noDataState": "NoData",
        "execErrState": "Error",
        "labels": {"rule": title},
        "data": [
            {
                "refId": "A",
                "datasourceUid": "prom",
                "relativeTimeRange": window,
                "model": {"refId": "A", "expr": expr, "instant": True},
            },
            {
                "refId": "B",
                "datasourceUid": "__expr__",
                "relativeTimeRange": window,
                "model": {
                    "refId": "B",
                    "type": "threshold",
                    "expression": "A",
                    "conditions": [{"evaluator": {"type": "gt", "params": [0]}}],
                },
            },
        ],
    }


def _seed(grafana: Grafana, prometheus: str, loki: str) -> None:
    for uid, kind, url in (
        ("prom", "prometheus", prometheus),
        ("loki", "loki", loki),
        # Nothing listens there: explore_query has to refuse it on its own.
        ("sql", "grafana-postgresql-datasource", "127.0.0.1:9"),
        # Grafana has no health check for it.
        ("am", "alertmanager", "http://127.0.0.1:9"),
        # Without its index settings, the check ends as UNKNOWN.
        ("es", "elasticsearch", "http://127.0.0.1:9"),
    ):
        grafana.api(
            "POST",
            "/datasources",
            {"uid": uid, "name": uid, "type": kind, "url": url, "access": "proxy"},
        )
    # "child" has the same title as "ops" and lives in "parent".
    for uid, title, parent in (
        ("ops", "Ops", None),
        ("empty", "Empty", None),
        ("parent", "Parent", None),
        ("child", "Ops", "parent"),
        ("states", "States", None),
    ):
        body = {"uid": uid, "title": title} | ({"parentUid": parent} if parent else {})
        grafana.api("POST", "/folders", body)
    twins = " or ".join(
        f'label_replace(vector(1), "twin", "{name}", "", "")' for name in "ab"
    )
    for folder, rules in (
        ("ops", {"ops": "vector(1)"}),
        ("child", {"child": "vector(1)"}),
        # One that never fires, and one with two instances and so two transitions.
        ("states", {"quiet": "vector(0)", "twins": twins}),
    ):
        body = {
            "title": "group",
            "folderUid": folder,
            "interval": 10,
            "rules": [
                _alert_rule(f"{name}-alert", folder, "group", expr)
                | {"uid": f"{name}-rule"}
                for name, expr in rules.items()
            ],
        }
        path = f"/v1/provisioning/folder/{folder}/rule-groups/group"
        grafana.api("PUT", path, body)
    for uid, title, tag, text, age in (
        ("board", "Board", "e2e", "deployed", 0),
        ("other", "Other", "misc", "rolled back", 5 * 3600),
    ):
        dashboard = _dashboard(uid, title) | {"tags": [tag]}
        grafana.api(
            "POST", "/dashboards/db", {"dashboard": dashboard, "folderUid": "ops"}
        )
        annotation = {"dashboardUID": uid, "text": text, "tags": [tag]}
        annotation["time"] = (grafana.now - age) * 1000
        grafana.api("POST", "/annotations", annotation)
    for team in ("sre", "web"):
        grafana.api("POST", "/teams", {"name": team})
    grafana.api(
        "POST", "/admin/users", {"login": "second", "password": uuid4().hex, "OrgId": 1}
    )


def _dashboard(uid: str, title: str) -> dict[str, Any]:
    def graph(panel_id: int, name: str) -> dict[str, Any]:
        return {
            "id": panel_id,
            "title": name,
            "type": "timeseries",
            "datasource": {"type": "prometheus", "uid": "prom"},
            "targets": [{"refId": "A", "expr": "vector(1)"}],
            "gridPos": {"x": 0, "y": panel_id, "w": 12, "h": 8},
        }

    return {
        "uid": uid,
        "title": title,
        "schemaVersion": 41,
        "tags": ["e2e"],
        "panels": [
            graph(1, "open"),
            {
                "id": 2,
                "title": "row",
                "type": "row",
                "collapsed": True,
                "gridPos": {"x": 0, "y": 9, "w": 24, "h": 1},
                "panels": [graph(3, "hidden")],
            },
        ],
    }


@dataclass
class Services:
    """A Docker network with the Prometheus and Loki that every Grafana here uses."""

    network: str
    # Starts one more container there and returns its address on this machine.
    start: Callable[..., str]
    loki: str


@pytest.fixture(scope="module")
def services() -> Iterator[Services]:
    if not _docker_is_available():
        # A silent skip in CI would look like a pass.
        if os.getenv("CI"):
            pytest.fail("The end-to-end tests need Docker")
        pytest.skip("The end-to-end tests need Docker")

    name = f"mcp-grafana-e2e-{uuid4().hex[:8]}"
    containers: list[str] = []

    def start(service: str, port: int, image: str, *env: str) -> str:
        container = f"{name}-{service}"
        containers.append(container)
        options = [option for value in env for option in ("-e", value)]
        _docker(
            *("run", "-d", "--name", container, "--network", name),
            *("-p", f"127.0.0.1::{port}", *options, image),
        )
        address = _docker("port", container, str(port)).splitlines()[0]
        return f"http://{address}"

    try:
        _docker("network", "create", name)
        prometheus = start("prometheus", 9090, PROMETHEUS_IMAGE)
        loki = start("loki", 3100, LOKI_IMAGE)
        _wait_for(lambda: httpx.get(f"{prometheus}/-/ready").is_success, "Prometheus")
        # Grafana does not retry writing its state history.
        _push(loki, {"app": "ready"}, int(time.time()), "ready")
        yield Services(name, start, loki)
    finally:
        for container in containers:
            subprocess.run(
                ["docker", "rm", "-fv", container], capture_output=True, check=False
            )
        subprocess.run(
            ["docker", "network", "rm", name], capture_output=True, check=False
        )


@contextlib.contextmanager
def _running_grafana(services: Services, name: str, *env: str) -> Iterator[Grafana]:
    """Start one more Grafana and seed it."""
    password = uuid4().hex
    url = services.start(
        name,
        3000,
        GRAFANA_IMAGE,
        f"GF_SECURITY_ADMIN_PASSWORD={password}",
        "GF_ANALYTICS_REPORTING_ENABLED=false",
        "GF_ANALYTICS_CHECK_FOR_UPDATES=false",
        "GF_PLUGINS_PREINSTALL_DISABLED=true",
        *env,
    )
    with httpx.Client(base_url=url, auth=("admin", password), timeout=20) as admin:
        _wait_for(lambda: admin.get("/api/health").is_success, "Grafana")
        tokens = {}
        for role in ("Viewer", "Admin"):
            account = admin.post(
                "/api/serviceaccounts", json={"name": role, "role": role}
            ).json()
            tokens[role] = admin.post(
                f"/api/serviceaccounts/{account['id']}/tokens", json={"name": role}
            ).json()["key"]
        running = Grafana(
            url=url,
            admin=admin,
            viewer_token=tokens["Viewer"],
            admin_token=tokens["Admin"],
            now=int(time.time()),
        )
        _seed(
            running,
            f"http://{services.network}-prometheus:9090",
            f"http://{services.network}-loki:3100",
        )
        yield running


@pytest.fixture(scope="module")
def grafana(services: Services) -> Iterator[Grafana]:
    with _running_grafana(services, "grafana") as running:
        _push_logs(services.loki, running.now)
        yield running


@pytest.fixture(scope="module")
def grafana_with_loki_history(services: Services) -> Iterator[Grafana]:
    # Without all three toggles, Grafana keeps using its default state history.
    toggles = " ".join(
        f"alertStateHistoryLoki{part}" for part in ("Secondary", "Primary", "Only")
    )
    history = "GF_UNIFIED_ALERTING_STATE_HISTORY"
    with _running_grafana(
        services,
        "grafana-loki-history",
        f"GF_FEATURE_TOGGLES_ENABLE={toggles}",
        f"{history}_ENABLED=true",
        f"{history}_BACKEND=loki",
        f"{history}_LOKI_REMOTE_URL=http://{services.network}-loki:3100",
        # Grafana shortens longer ranges from the start, so one that ends too far
        # ahead would hold nothing but the future.
        f"{history}_LOKI_MAX_QUERY_LENGTH=1h",
    ) as running:
        yield running


def _push(loki: str, labels: dict[str, str], seconds: int, line: str) -> None:
    """Write one line, as soon as Loki accepts any."""
    stream = {"stream": labels, "values": [[f"{seconds}000000000", line]]}
    _wait_for(
        lambda: (
            httpx.post(
                f"{loki}/loki/api/v1/push", json={"streams": [stream]}
            ).is_success
        ),
        "Loki",
    )


def _push_logs(loki: str, now: int) -> None:
    """One line from a minute ago and one from 90 minutes ago."""
    for age, seconds in (("new", 60), ("old", 90 * 60)):
        _push(loki, {"app": "e2e", "age": age}, now - seconds, f"{age} line")


class Server:
    """Client side of one running MCP server process."""

    def __init__(self, session: ClientSession):
        self.session = session
        self.called: set[str] = set()

    async def tools(self) -> set[str]:
        return {tool.name for tool in (await self.session.list_tools()).tools}

    async def _call(self, tool: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        self.called.add(tool)
        result = await self.session.call_tool(
            tool, {"connection_name": "grafana"} | arguments
        )
        return result.is_error, "".join(part.text for part in result.content)

    async def ok(self, tool: str, **arguments: Any) -> Any:
        failed, text = await self._call(tool, arguments)
        assert not failed, f"{tool} {arguments}: {text}"
        return json.loads(text)

    async def refused(self, tool: str, **arguments: Any) -> str:
        failed, text = await self._call(tool, arguments)
        assert failed, f"{tool} {arguments} was accepted: {text}"
        return text


@contextlib.asynccontextmanager
async def running_server(
    command: str, tmp_path: Path, url: str, token: str
) -> AsyncIterator[Server]:
    config = tmp_path / "config"
    config.mkdir()
    (config / "connections.yaml").write_text(
        yaml.safe_dump([{"connection_name": "grafana", "url": url, "api_key": token}])
    )
    parameters = StdioServerParameters(
        command=str(Path(sys.executable).with_name(command)),
        args=[
            *("--config-dir", str(config)),
            *("--state-dir", str(tmp_path / "state")),
            *("--cache-dir", str(tmp_path / "cache")),
        ],
        # Not the caller's environment: a GRAFANA_API_KEY_* there would win.
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
    )
    failure: Exception | None = None
    async with (
        stdio_client(parameters) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        try:
            yield Server(session)
        except Exception as exc:
            failure = exc
    # Raised in here, it would come out wrapped in exception groups.
    if failure is not None:
        raise failure


@pytest.fixture
def read_only(
    grafana: Grafana, tmp_path: Path
) -> contextlib.AbstractAsyncContextManager[Server]:
    """The default command with the least privileged token it supports."""
    return running_server(
        "mcp-read-only-grafana", tmp_path, grafana.url, grafana.viewer_token
    )


@pytest.fixture
def writable(
    grafana: Grafana, tmp_path: Path
) -> contextlib.AbstractAsyncContextManager[Server]:
    return running_server(
        "mcp-grafana-write", tmp_path, grafana.url, grafana.admin_token
    )


# Every tool of the read-only command, with arguments that find something.
READ_CALLS: dict[str, dict[str, Any]] = {
    "list_connections": {},
    "get_health": {},
    "get_current_org": {},
    "search_dashboards": {"query": "Board"},
    "get_dashboard_info": {"dashboard_uid": "board"},
    "get_dashboard_panel": {"dashboard_uid": "board", "panel_id": 1},
    "get_dashboard": {"dashboard_uid": "board"},
    "get_dashboard_panels": {"dashboard_uid": "board"},
    "list_folders": {},
    "list_folder_dashboards": {"folder_uid": "ops"},
    "get_dashboard_versions": {"dashboard_uid": "board"},
    "list_datasources": {},
    "get_datasource_health": {"datasource_uid": "prom"},
    "query_prometheus": {"datasource_uid": "prom", "query": "vector(1)"},
    "query_loki": {"datasource_uid": "loki", "query": '{app="e2e"}'},
    "explore_query": {
        "queries": [{"refId": "A", "datasource": {"uid": "prom"}, "expr": "vector(1)"}],
        "range_from": "now-5m",
        "range_to": "now",
    },
    "list_alerts": {},
    "get_alert_rule_by_uid": {"alert_uid": "ops-rule"},
    "get_ruler_rules": {},
    "get_ruler_namespace_rules": {"namespace": "ops"},
    "get_ruler_group": {"namespace": "ops", "group_name": "group"},
    "get_alert_rules_with_state": {},
    "get_firing_alerts": {},
    "get_alert_state_history": {"rule_uid": "ops-rule"},
    "get_current_user": {},
    "get_user_permissions": {},
    "list_users": {},
    "list_teams": {},
    "list_annotations": {"tags": ["e2e"]},
}
# Grafana itself keeps these from a Viewer.
NOT_FOR_VIEWERS = {"get_dashboard_versions", "list_users", "list_teams"}


async def test_every_read_tool_works_for_an_admin(
    grafana: Grafana, tmp_path: Path
) -> None:
    async with running_server(
        "mcp-read-only-grafana", tmp_path, grafana.url, grafana.admin_token
    ) as server:
        assert await server.tools() == set(READ_CALLS)
        await _wait_until_firing(server)
        for tool, arguments in READ_CALLS.items():
            assert await server.ok(tool, **arguments), f"{tool} found nothing"


async def test_a_viewer_gets_every_read_tool_grafana_allows(read_only) -> None:
    async with read_only as server:
        for tool, arguments in READ_CALLS.items():
            if tool in NOT_FOR_VIEWERS:
                assert "Permission denied" in await server.refused(tool, **arguments)
            else:
                await server.ok(tool, **arguments)


async def test_dashboard_tools_return_what_was_saved(
    grafana: Grafana, tmp_path: Path
) -> None:
    async with running_server(
        "mcp-read-only-grafana", tmp_path, grafana.url, grafana.admin_token
    ) as server:
        # Panel 3 sits inside a collapsed row.
        panels = await server.ok("get_dashboard_panels", dashboard_uid="board")
        assert [panel["id"] for panel in panels] == [1, 2, 3]
        panel = await server.ok(
            "get_dashboard_panel", dashboard_uid="board", panel_id=3
        )
        assert panel["title"] == "hidden"
        versions = await server.ok("get_dashboard_versions", dashboard_uid="board")
        assert [version["version"] for version in versions] == [1]

        found = await server.ok("list_folder_dashboards", folder_uid="ops")
        assert [dashboard["uid"] for dashboard in found] == ["board", "other"]
        assert await server.ok("list_folder_dashboards", folder_uid="empty") == []


async def test_prometheus_times_reach_prometheus(read_only) -> None:
    """time() returns the moment Prometheus evaluated the query at."""

    async def evaluated(**arguments: Any) -> list[float]:
        answer = await server.ok(
            "query_prometheus", datasource_uid="prom", query="time()", **arguments
        )
        data = answer["data"]
        if data["resultType"] == "scalar":
            return [float(data["result"][1])]
        return [float(value) for _, value in data["result"][0]["values"]]

    async with read_only as server:
        now = time.time()
        assert await evaluated() == [pytest.approx(now, abs=30)]
        assert await evaluated(time_to="now-1h") == [pytest.approx(now - 3600, abs=30)]
        hour = [pytest.approx(now - 3600 + 1800 * step, abs=30) for step in range(3)]
        assert await evaluated(time_from="now-1h", step="30m") == hour
        assert (
            await evaluated(time_from="now-1h", time_to="now-30m", step="30m")
            == hour[:2]
        )
        # Grafana passes on why Prometheus refused a query.
        assert "parse error" in await server.refused(
            "query_prometheus", datasource_uid="prom", query="sum("
        )


async def test_loki_times_reach_loki(read_only) -> None:
    async def lines(**arguments: Any) -> set[str]:
        answer = await server.ok(
            "query_loki", datasource_uid="loki", query='{app="e2e"}', **arguments
        )
        streams = answer["data"]["result"]
        return {line for stream in streams for _, line in stream["values"]}

    async with read_only as server:
        assert await lines(time_from="now-2h") == {"new line", "old line"}
        assert await lines(time_from="now-1h") == {"new line"}
        assert await lines(time_from="now-2h", time_to="now-1h") == {"old line"}
        assert await lines(time_from="now-2h", limit=1) == {"new line"}


async def test_explore_query_reaches_only_read_only_datasources(read_only) -> None:
    async with read_only as server:
        answer = await server.ok("explore_query", **READ_CALLS["explore_query"])
        assert answer["results"]["A"]["status"] == 200
        assert answer["results"]["A"]["frames"][0]["data"]["values"]

        sql = {"refId": "A", "datasource": {"uid": "sql"}, "rawSql": "SELECT 1"}
        text = await server.refused("explore_query", queries=[sql])
        assert "does not allow datasource 'sql'" in text


async def test_explore_query_range_and_resolution(read_only) -> None:
    query = {
        "refId": "A",
        "datasource": {"uid": "prom", "type": "prometheus"},
        "expr": "time()",
        "range": True,
    }

    async def points(
        own: dict[str, Any] | None = None, **arguments: Any
    ) -> list[float]:
        answer = await server.ok(
            "explore_query", queries=[query | (own or {})], **arguments
        )
        return answer["results"]["A"]["frames"][0]["data"]["values"][1]

    async with read_only as server:
        now = time.time()
        hour = await points()
        assert (hour[0], hour[-1]) == (
            pytest.approx(now - 3600, abs=90),
            pytest.approx(now, abs=90),
        )
        for nothing in ("", " "):
            blank = await points(range_from=nothing, range_to=nothing)
            assert blank[0] == pytest.approx(now - 3600, abs=90)
        short = await points(range_from=" now-10m")
        assert short[0] == pytest.approx(now - 600, abs=90)
        earlier = await points(range_from="now-3h", range_to="now-2h")
        assert earlier[-1] == pytest.approx(now - 7200, abs=90)
        milliseconds = await points(range_from=f"{int(now) - 600}000")
        assert milliseconds[0] == pytest.approx(now - 600, abs=90)
        assert "range_from" in await server.refused(
            "explore_query", queries=[query], range_to="now"
        )
        # Grafana repeats the query in its error.
        broken = query | {"expr": "sum(provenance{"}
        text = await server.refused("explore_query", queries=[broken])
        assert "parse error" in text
        assert "editable_in_ui" not in text

        assert len(await points(max_data_points=10)) < len(hour) / 2
        coarse = await points(interval_ms=600_000)
        assert coarse[1] - coarse[0] == 600
        # What a query asks for itself wins.
        own = await points({"intervalMs": 600_000}, interval_ms=60_000)
        assert own[1] - own[0] == 600


async def test_alerts_are_filtered_by_their_own_folder(read_only) -> None:
    """Folders in different places can share a title."""

    async def alerts(folder: str | None = None) -> list[str]:
        found = await server.ok("list_alerts", folder_uid=folder)
        return sorted(alert["uid"] for alert in found)

    async with read_only as server:
        assert await alerts() == ["child-rule", "ops-rule", "quiet-rule", "twins-rule"]
        assert await alerts("ops") == ["ops-rule"]
        assert await alerts("child") == ["child-rule"]
        assert await alerts("parent") == []
        assert await alerts("empty") == []
        # Neither a title nor an unknown UID is an empty folder.
        await server.refused("list_alerts", folder_uid="Ops")
        await server.refused("list_alerts", folder_uid="no-such-folder")

        (alert,) = await server.ok("list_alerts", folder_uid="ops")
        states = (alert["no_data_state"], alert["exec_err_state"])
        assert states == ("NoData", "Error")
        for uid in ("ops-rule", "child-rule"):
            rule = await server.ok("get_alert_rule_by_uid", alert_uid=uid)
            assert rule["grafana_alert"]["uid"] == uid
        for folder, expected in (("child", ["child-alert"]), ("empty", [])):
            groups = await server.ok("get_ruler_namespace_rules", namespace=folder)
            assert [
                rule["grafana_alert"]["title"]
                for found in groups.values()
                for group in found
                for rule in group["rules"]
            ] == expected


async def _wait_until_firing(server: Server) -> list[dict[str, Any]]:
    """Grafana evaluates the seeded rules every 10 seconds."""
    deadline = time.monotonic() + 60
    while len(alerts := await server.ok("get_firing_alerts")) < 4:
        assert time.monotonic() < deadline, f"no four firing alerts: {alerts}"
        await asyncio.sleep(0.5)
    return alerts


async def test_firing_alerts_are_reported(read_only) -> None:
    async with read_only as server:
        alerts = await _wait_until_firing(server)
        names = {alert["labels"]["alertname"] for alert in alerts}
        assert names == {"ops-alert", "child-alert", "twins-alert"}
        only_ops = await server.ok(
            "get_firing_alerts", filter_labels=["rule=ops-alert"]
        )
        assert [alert["labels"]["rule"] for alert in only_ops] == ["ops-alert"]

        async def rules(**arguments: Any) -> set[str]:
            answer = await server.ok("get_alert_rules_with_state", **arguments)
            groups = answer["data"]["groups"]
            return {rule["name"] for group in groups for rule in group["rules"]}

        assert await rules() == names | {"quiet-alert"}
        assert await rules(state="firing") == names
        assert await rules(state="inactive") == {"quiet-alert"}
        assert await rules(rule_name="ops-alert") == {"ops-alert"}
        assert await rules(rule_name="ops") == set()


async def test_silenced_alerts_can_be_left_out(grafana: Grafana, read_only) -> None:
    async with read_only as server:
        await _wait_until_firing(server)

        async def firing(**arguments: Any) -> set[str]:
            alerts = await server.ok("get_firing_alerts", **arguments)
            return {alert["labels"]["rule"] for alert in alerts}

        others = {"child-alert", "twins-alert"}
        now = datetime.now(UTC)
        silence = {
            "matchers": [
                {
                    "name": "rule",
                    "value": "ops-alert",
                    "isRegex": False,
                    "isEqual": True,
                }
            ],
            "startsAt": now.isoformat(),
            "endsAt": (now + timedelta(hours=1)).isoformat(),
            "createdBy": "e2e",
            "comment": "e2e",
        }
        path = "/alertmanager/grafana/api/v2"
        made = grafana.api("POST", f"{path}/silences", silence)
        try:
            assert await firing() == others | {"ops-alert"}
            assert await firing(silenced=False) == others
            assert await firing(active=False) == {"ops-alert"}
            assert await firing(active=False, silenced=False) == set()
        finally:
            grafana.api("DELETE", f"{path}/silence/{made['silenceID']}")


async def test_the_state_history_is_filtered(read_only) -> None:
    async with read_only as server:
        await _wait_until_firing(server)

        async def times(**arguments: Any) -> list[int]:
            answer = await server.ok(
                "get_alert_state_history", rule_uid="twins-rule", **arguments
            )
            return answer["data"]["values"][0]

        # Grafana writes the history a moment after the alert.
        deadline = time.monotonic() + 30
        while len(found := await times()) < 2:
            assert time.monotonic() < deadline, f"no two transitions: {found}"
            await asyncio.sleep(0.5)
        now = time.time()
        assert found == [pytest.approx(now * 1000, abs=300_000)] * 2
        assert len(await times(limit=1)) == 1

        def iso(hours: int) -> str:
            return datetime.fromtimestamp(now + hours * 3600, UTC).isoformat()

        assert await times(from_time="now-1h") == found
        assert await times(to_time="now") == found
        assert await times(from_time=iso(-1), to_time=iso(1)) == found
        assert await times(from_time="now-3h", to_time="now-2h") == []
        assert await times(from_time=iso(-3), to_time=iso(-2)) == []
        assert await times(to_time="now-2h") == []
        assert await times(from_time="now+1h") == []
        text = await server.refused(
            "get_alert_state_history", rule_uid="twins-rule", from_time="rubbish"
        )
        assert "Unsupported time" in text


async def test_the_state_history_in_loki_is_filtered(
    grafana_with_loki_history: Grafana, tmp_path: Path
) -> None:
    running = grafana_with_loki_history
    async with running_server(
        "mcp-read-only-grafana", tmp_path, running.url, running.viewer_token
    ) as server:
        await _wait_until_firing(server)

        async def twins(**arguments: Any) -> list[str]:
            """The "twin" label of every transition found."""
            answer = await server.ok("get_alert_state_history", **arguments)
            columns = answer["data"]["values"]
            lines = columns[1] if columns else []
            return sorted(line["labels"].get("twin", "") for line in lines)

        # With a range, as the wait must not depend on what is tested below. Only
        # the Loki history answers without a rule, so this also proves it is used.
        deadline = time.monotonic() + 30
        while len(found := await twins(from_time="now-1h", to_time="now")) < 4:
            assert time.monotonic() < deadline, f"no four transitions: {found}"
            await asyncio.sleep(0.5)
        assert found == ["", "", "a", "b"]

        rule = {"rule_uid": "twins-rule"}
        for times in ({}, {"from_time": "now-1h"}, {"to_time": "now"}):
            assert await twins(**times) == found
            assert await twins(**rule, **times) == ["a", "b"]
            assert await twins(rule_uid="quiet-rule", **times) == []
            assert len(await twins(**rule, limit=1, **times)) == 1
            assert await twins(**rule, labels={"twin": "a"}, **times) == ["a"]
            assert await twins(**rule, labels={"twin": "c"}, **times) == []
        assert await twins(**rule, from_time="now-3h", to_time="now-2h") == []
        assert await twins(**rule, to_time="now-2h") == []


async def test_annotations_are_filtered(read_only) -> None:
    """ "deployed" is new and on Board, "rolled back" 5 hours old and on Other."""
    async with read_only as server:

        async def texts(**arguments: Any) -> set[str]:
            found = await server.ok("list_annotations", **arguments)
            # Alert transitions are annotations too.
            return {item["text"] for item in found} & {"deployed", "rolled back"}

        both = {"deployed", "rolled back"}
        assert await texts() == both
        assert await texts(tags=["e2e"]) == {"deployed"}
        assert await texts(tags=["e2e", "misc"]) == set()
        dashboards = await server.ok("search_dashboards", query="Other")
        assert await texts(dashboard_id=dashboards[0]["id"]) == {"rolled back"}

        def iso(hours: int) -> str:
            moment = datetime.fromtimestamp(time.time() + hours * 3600, UTC)
            return moment.isoformat()

        assert await texts(time_from="now-1h") == {"deployed"}
        assert await texts(time_to="now-1h") == {"rolled back"}
        assert await texts(time_from="now-6h", time_to="now-4h") == {"rolled back"}
        assert await texts(time_from="now-3h", time_to="now-2h") == set()
        assert await texts(time_from=iso(-6), time_to=iso(-4)) == {"rolled back"}
        seconds = str(int(time.time()) - 3600)
        assert await texts(time_from=seconds) == {"deployed"}
        assert await texts(time_from=f"{seconds}000") == {"deployed"}
        text = await server.refused("list_annotations", time_from="rubbish")
        assert "Unsupported time" in text

        (found,) = await server.ok("list_annotations", tags=["e2e"])
        assert found["dashboard_uid"] == "board"


async def test_lists_are_filtered_and_paged(grafana: Grafana, tmp_path: Path) -> None:
    async with running_server(
        "mcp-read-only-grafana", tmp_path, grafana.url, grafana.admin_token
    ) as server:

        async def uids(tool: str, **arguments: Any) -> list[str]:
            return [item["uid"] for item in await server.ok(tool, **arguments)]

        # The write tests leave a dashboard of their own.
        assert {"board", "other"} <= set(await uids("search_dashboards"))
        assert await uids("search_dashboards", query="Oth") == ["other"]
        assert await uids("search_dashboards", tag="misc") == ["other"]
        assert await uids("search_dashboards", query="zzz") == []
        assert await uids("search_dashboards", tag="zzz") == []

        for tool, arguments, size, key, expected in (
            ("search_dashboards", {}, "limit", "uid", None),
            (
                "list_folder_dashboards",
                {"folder_uid": "ops"},
                "limit",
                "uid",
                {"board", "other"},
            ),
            ("list_users", {}, "per_page", "login", {"admin", "second"}),
            ("list_teams", {}, "per_page", "name", {"sre", "web"}),
        ):
            pages = [
                await server.ok(tool, **arguments, **{size: 1}, page=page, fields=[key])
                for page in (1, 2)
            ]
            assert [len(page) for page in pages] == [1, 1], tool
            # Only the requested field, and another item on each page.
            assert all(item.keys() == {key} for page in pages for item in page)
            seen = {item[key] for page in pages for item in page}
            assert len(seen) == 2, f"{tool} repeats a page"
            assert expected is None or seen == expected
            if expected:
                past = await server.ok(tool, **arguments, **{size: 1}, page=3)
                assert past == [], tool


async def test_nested_folders_are_listed(read_only) -> None:
    async with read_only as server:
        found = {folder["uid"]: folder for folder in await server.ok("list_folders")}
    assert {"ops", "empty", "parent", "child", "states"} <= found.keys()
    assert found["child"]["parent_uid"] == "parent"
    assert found["ops"]["parent_uid"] is None
    assert found["child"]["url"] == "/dashboards/f/child/ops"


async def test_datasource_health_is_explained(read_only) -> None:
    async def status(uid: str) -> str:
        answer = await server.ok("get_datasource_health", datasource_uid=uid)
        return answer["status"]

    async with read_only as server:
        assert await status("prom") == "OK"
        assert await status("sql") == "ERROR"
        assert await status("es") == "UNKNOWN"
        assert await status("am") == "unsupported"
        assert await status("no-such-datasource") == "not_found"


async def test_a_bad_login_is_an_error_not_an_empty_answer(
    grafana: Grafana, tmp_path: Path
) -> None:
    async with running_server(
        "mcp-read-only-grafana", tmp_path, grafana.url, "glsa_not_a_real_token"
    ) as server:
        for tool in ("list_alerts", "list_folders", "search_dashboards"):
            assert "Authentication failed" in await server.refused(tool)


async def test_the_read_only_command_has_no_write_tools(
    grafana: Grafana, read_only
) -> None:
    async with read_only as server:
        text = await server.refused("create_folder", title="Nope", uid="nope")
        assert "Unknown tool" in text
    assert "nope" not in {folder["uid"] for folder in grafana.api("GET", "/folders")}


async def test_the_write_command_changes_nothing_a_viewer_may_not(
    grafana: Grafana, tmp_path: Path
) -> None:
    async with running_server(
        "mcp-grafana-write", tmp_path, grafana.url, grafana.viewer_token
    ) as server:
        text = await server.refused("create_folder", title="Nope", uid="nope")
        assert "Permission denied" in text
        # Not the fault of provisioning, although Grafana names such a permission.
        text = await server.refused("delete_alert_rule", alert_uid="ops-rule")
        assert "Permission denied" in text
        assert "Permissions needed" in text
        assert "editable_in_ui" not in text
    assert "nope" not in {folder["uid"] for folder in grafana.api("GET", "/folders")}


async def test_everything_the_write_command_writes_can_be_read_back(writable) -> None:
    """One pass over every tool that only the write command has."""
    async with writable as server:
        await server.ok("create_folder", title="Made", uid="made", parent_uid="parent")
        saved = await server.ok(
            "save_dashboard", dashboard=_dashboard("mine", "First"), folder_uid="made"
        )
        assert saved["version"] == 1
        # Without a folder or version it stays where it is and gets a new version.
        saved = await server.ok(
            "save_dashboard", dashboard=_dashboard("mine", "Second"), message="again"
        )
        assert saved["version"] == 2
        versions = await server.ok("get_dashboard_versions", dashboard_uid="mine")
        assert (versions[0]["version"], versions[0]["message"]) == (2, "again")
        info = await server.ok("get_dashboard_info", dashboard_uid="mine")
        assert (info["title"], info["folder_uid"]) == ("Second", "made")

        rule = _alert_rule("made-alert", "made", "made-group") | {"uid": "made-rule"}
        await server.ok("create_alert_rule", rule=rule)
        await server.ok(
            "update_alert_rule",
            alert_uid="made-rule",
            rule=rule | {"title": "renamed"},
        )
        read = await server.ok("get_provisioned_alert_rule", alert_uid="made-rule")
        assert read["title"] == "renamed"
        # An empty provenance is what keeps the rule editable in the UI.
        assert not read.get("provenance")
        rules = await server.ok("list_provisioned_alert_rules")
        assert "made-rule" in {rule["uid"] for rule in rules}

        where = {"folder_uid": "made", "group": "made-group"}
        group = await server.ok("get_rule_group", **where)
        await server.ok("update_rule_group", **where, config=group | {"interval": 120})
        assert (await server.ok("get_rule_group", **where))["interval"] == 120
        for tool, arguments in (
            ("export_alert_rule", {"alert_uid": "made-rule"}),
            ("export_rule_group", where),
            ("export_all_alert_rules", {}),
        ):
            assert "renamed" in json.dumps(await server.ok(tool, **arguments))
        await server.ok("delete_alert_rule", alert_uid="made-rule")
        await server.refused("get_provisioned_alert_rule", alert_uid="made-rule")

        point = {
            "name": "hook",
            "type": "webhook",
            "settings": {"url": "http://127.0.0.1:9/first"},
        }
        uid = (await server.ok("create_contact_point", contact_point=point))["uid"]
        point["settings"] = {"url": "http://127.0.0.1:9/second"}
        await server.ok("update_contact_point", uid=uid, contact_point=point)
        points = await server.ok("list_contact_points")
        (read,) = [point for point in points if point["uid"] == uid]
        assert read["settings"]["url"].endswith("/second")

        week = {"name": "weekend", "time_intervals": [{"weekdays": ["saturday"]}]}
        await server.ok("create_mute_timing", mute_timing=week)
        week["time_intervals"] = [{"weekdays": ["saturday", "sunday"]}]
        await server.ok("update_mute_timing", name="weekend", mute_timing=week)
        read = await server.ok("get_mute_timing", name="weekend")
        assert read["time_intervals"] == week["time_intervals"]
        timings = await server.ok("list_mute_timings")
        assert [timing["name"] for timing in timings] == ["weekend"]

        text = '{{ define "greeting" }}hello{{ end }}'
        await server.ok(
            "set_notification_template", name="greeting", template={"template": text}
        )
        read = await server.ok("get_notification_template", name="greeting")
        assert read["template"] == text
        templates = await server.ok("list_notification_templates")
        assert [template["name"] for template in templates] == ["greeting"]

        default = await server.ok("get_notification_policies")
        await server.ok("set_notification_policies", policies={"receiver": "hook"})
        read = await server.ok("get_notification_policies")
        assert read["receiver"] == "hook"
        await server.ok("delete_notification_policies")
        read = await server.ok("get_notification_policies")
        assert read["receiver"] == default["receiver"]

        await server.ok("delete_notification_template", name="greeting")
        await server.ok("delete_mute_timing", name="weekend")
        await server.ok("delete_contact_point", uid=uid)
        assert await server.ok("list_notification_templates") == []
        assert await server.ok("list_mute_timings") == []
        points = await server.ok("list_contact_points")
        assert uid not in {point["uid"] for point in points}

        assert await server.tools() - set(READ_CALLS) - server.called == set()


async def test_a_provisioned_rule_stays_locked_when_asked(writable) -> None:
    rule = _alert_rule("locked-alert", "empty", "locked") | {"uid": "locked-rule"}
    async with writable as server:
        await server.ok("create_alert_rule", rule=rule, editable_in_ui=False)
        try:
            read = await server.ok(
                "get_provisioned_alert_rule", alert_uid="locked-rule"
            )
            assert read["provenance"] == "api"
            text = await server.refused("delete_alert_rule", alert_uid="locked-rule")
            assert "editable_in_ui=false" in text
        finally:
            await server.ok(
                "delete_alert_rule", alert_uid="locked-rule", editable_in_ui=False
            )


async def test_provisioned_resources_need_editable_in_ui_false(writable) -> None:
    """The default is refused, and the error says what to do instead."""
    point = {
        "name": "locked",
        "type": "webhook",
        "settings": {"url": "http://127.0.0.1:9/"},
    }
    timing = {"name": "locked", "time_intervals": [{"weekdays": ["sunday"]}]}
    template = {"template": '{{ define "locked" }}x{{ end }}'}
    locked = {"editable_in_ui": False}
    async with writable as server:
        made = await server.ok("create_contact_point", contact_point=point, **locked)
        await server.ok("create_mute_timing", mute_timing=timing, **locked)
        await server.ok(
            "set_notification_template", name="locked", template=template, **locked
        )
        policies = {"receiver": "locked"}
        await server.ok("set_notification_policies", policies=policies, **locked)

        points = await server.ok("list_contact_points")
        for read in (
            next(point for point in points if point["uid"] == made["uid"]),
            await server.ok("get_mute_timing", name="locked"),
            await server.ok("get_notification_template", name="locked"),
            await server.ok("get_notification_policies"),
        ):
            assert read["provenance"] == "api"

        for tool, arguments in (
            ("update_contact_point", {"uid": made["uid"], "contact_point": point}),
            ("update_mute_timing", {"name": "locked", "mute_timing": timing}),
            ("set_notification_template", {"name": "locked", "template": template}),
            ("set_notification_policies", {"policies": policies}),
            ("delete_notification_policies", {}),
            ("delete_notification_template", {"name": "locked"}),
            ("delete_mute_timing", {"name": "locked"}),
        ):
            assert "editable_in_ui=false" in await server.refused(tool, **arguments)
            await server.ok(tool, **arguments, **locked)
        await server.ok("delete_contact_point", uid=made["uid"], **locked)

        # The word alone, in what the caller sent, is no such conflict.
        text = await server.refused(
            "set_notification_template",
            name="word",
            template={"template": "{{ provenance }}"},
        )
        assert "not defined" in text
        assert "editable_in_ui" not in text
