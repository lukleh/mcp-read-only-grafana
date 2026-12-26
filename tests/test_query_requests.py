"""Request-level tests for the query, alert and dashboard tools.

They call the tools through the MCP server, so they check what a client sees and
exactly what Grafana is sent.
"""

import inspect
import json
import re
from typing import Any

import httpx
import pytest
from mcp.client import Client

from mcp_read_only_grafana import grafana_connector
from mcp_read_only_grafana.exceptions import GrafanaAPIError
from mcp_read_only_grafana.runtime_paths import RuntimePaths
from mcp_read_only_grafana.server import ReadOnlyGrafanaServer

NOW_NS = 1_700_000_000_123_456_789
PROXY = "/api/datasources/proxy/uid/ds"
RULER = "/api/ruler/grafana/api/v1/rules"
DATASOURCES = [
    {"id": 1, "uid": "prom", "type": "prometheus"},
    {"id": 2, "uid": "pg", "type": "grafana-postgresql-datasource"},
    {"id": 3, "uid": "odd", "type": "someone-custom-datasource"},
]


class FakeGrafana:
    """Answers from a path -> (status, body) table and records every request."""

    def __init__(self, tmp_path, routes: dict[str, tuple[int, Any]], extra: str = ""):
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "connections.yaml").write_text(
            "- connection_name: beta\n"
            "  url: https://grafana.example.com\n"
            f"  api_key: test-key\n{extra}",
            encoding="utf-8",
        )
        self.routes = routes
        self.requests: list[httpx.Request] = []
        self.server = ReadOnlyGrafanaServer(
            RuntimePaths(
                config_dir=config_dir,
                state_dir=tmp_path / "state",
                cache_dir=tmp_path / "cache",
            )
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body = self.routes.get(request.url.path, (404, {"message": "no route"}))
        return httpx.Response(status, json=body)

    async def call(self, tool: str, **arguments: Any) -> tuple[bool, str]:
        connector = self.server.connectors["beta"]
        await connector.client.aclose()
        connector.client = httpx.AsyncClient(
            base_url="https://grafana.example.com",
            transport=httpx.MockTransport(self._handle),
        )
        async with Client(self.server.mcp) as client:
            result = await client.call_tool(
                tool, {"connection_name": "beta", **arguments}
            )
        await connector.client.aclose()
        return bool(result.is_error), result.content[0].text

    def posted(self) -> list[httpx.Request]:
        return [request for request in self.requests if request.method == "POST"]


@pytest.fixture(autouse=True)
def fixed_time(monkeypatch):
    for name in ("GRAFANA_API_KEY_BETA", "GRAFANA_SESSION_BETA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(grafana_connector, "current_time_ns", lambda: NOW_NS)


@pytest.mark.parametrize(
    ("arguments", "path", "params"),
    [
        (
            {"time_from": "now-1h", "time_to": "now", "step": "15s"},
            "query_range",
            {"start": "1699996400.123", "end": "1700000000.123", "step": "15s"},
        ),
        (
            {"time_from": "now-1d+30m", "step": "1m"},
            "query_range",
            {"start": "1699915400.123", "end": "1700000000.123", "step": "1m"},
        ),
        (
            {
                "time_from": "2026-01-01T00:00:00+01:00",
                "time_to": "1767230000",
                "step": "60",
            },
            "query_range",
            {"start": "2026-01-01T00:00:00+01:00", "end": "1767230000", "step": "60"},
        ),
        (
            {"time_from": " 1767226000", "time_to": "1767230000 ", "step": "60"},
            "query_range",
            {"start": "1767226000", "end": "1767230000", "step": "60"},
        ),
        ({}, "query", {}),
        ({"time_to": "now-5m"}, "query", {"time": "1699999700.123"}),
    ],
)
async def test_prometheus_request(tmp_path, arguments, path, params):
    endpoint = f"{PROXY}/api/v1/{path}"
    grafana = FakeGrafana(tmp_path, {endpoint: (200, {"status": "success"})})

    is_error, text = await grafana.call(
        "query_prometheus", datasource_uid="ds", query="up", **arguments
    )

    assert not is_error, text
    [request] = grafana.requests
    assert request.url.path == endpoint
    assert dict(request.url.params) == {"query": "up", **params}


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"time_from": "now-1h"}, "needs both time_from and step"),
        ({"step": "15s"}, "needs both time_from and step"),
        ({"time_from": "now/d", "step": "15s"}, "Unsupported relative time 'now/d'"),
        ({"time_from": "now-1M", "step": "1d"}, "Unsupported relative time 'now-1M'"),
    ],
)
async def test_prometheus_rejects_unusable_times(tmp_path, arguments, message):
    grafana = FakeGrafana(tmp_path, {})

    is_error, text = await grafana.call(
        "query_prometheus", datasource_uid="ds", query="up", **arguments
    )

    assert is_error
    assert message in text
    assert grafana.requests == []


@pytest.mark.parametrize(
    ("arguments", "params"),
    [
        (
            {"time_from": "now-1h", "time_to": "now"},
            {"start": "1699996400123456789", "end": "1700000000123456789"},
        ),
        (
            {"time_from": "1699996400000000000", "time_to": "2026-01-01T00:00:00Z"},
            {"start": "1699996400000000000", "end": "2026-01-01T00:00:00Z"},
        ),
        # Both ends come from the same clock.
        (
            {"time_from": "now-5s"},
            {"start": "1699999995123456789", "end": "1700000000123456789"},
        ),
        ({"time_from": "1699996400000000000"}, {"start": "1699996400000000000"}),
        (
            {"time_from": " 1699996400000000000 ", "time_to": " now "},
            {"start": "1699996400000000000", "end": "1700000000123456789"},
        ),
        ({}, {}),
    ],
)
async def test_loki_request(tmp_path, arguments, params):
    endpoint = f"{PROXY}/loki/api/v1/query_range"
    grafana = FakeGrafana(tmp_path, {endpoint: (200, {"status": "success"})})

    is_error, text = await grafana.call(
        "query_loki", datasource_uid="ds", query='{job="a"}', **arguments
    )

    assert not is_error, text
    [request] = grafana.requests
    assert dict(request.url.params) == {"query": '{job="a"}', "limit": "100", **params}


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (401, "Authentication failed"),
        (403, "Permission denied"),
        (500, "HTTP 500"),
    ],
)
async def test_list_alerts_reports_failure_without_fallback(tmp_path, status, message):
    grafana = FakeGrafana(tmp_path, {RULER: (status, {}), "/api/alerts": (200, [])})

    is_error, text = await grafana.call("list_alerts")

    assert is_error
    assert message in text
    assert [request.url.path for request in grafana.requests] == [RULER]


async def test_list_alerts_uses_legacy_api_when_unified_is_missing(tmp_path):
    grafana = FakeGrafana(tmp_path, {"/api/alerts": (200, [{"id": 7, "name": "CPU"}])})

    is_error, text = await grafana.call("list_alerts")

    assert not is_error, text
    assert [alert["id"] for alert in json.loads(text)] == [7]


async def test_list_alerts_filters_legacy_alerts_by_folder(tmp_path):
    grafana = FakeGrafana(
        tmp_path,
        {
            "/api/folders/ops": (200, {"id": 12, "uid": "ops", "title": "Ops"}),
            "/api/alerts": (200, [{"id": 7, "name": "CPU"}]),
        },
    )

    is_error, text = await grafana.call("list_alerts", folder_uid="ops")

    assert not is_error, text
    assert [alert["name"] for alert in json.loads(text)] == ["CPU"]
    assert dict(grafana.requests[-1].url.params) == {"folderId": "12"}


async def test_list_alerts_reports_unknown_folder_on_legacy_api(tmp_path):
    grafana = FakeGrafana(tmp_path, {"/api/alerts": (200, [{"id": 7}])})

    is_error, _ = await grafana.call("list_alerts", folder_uid="missing")

    assert is_error
    assert "/api/alerts" not in [request.url.path for request in grafana.requests]


@pytest.mark.parametrize("status", [401, 403, 404, 500])
async def test_list_alerts_reports_legacy_failure(tmp_path, status):
    grafana = FakeGrafana(tmp_path, {"/api/alerts": (status, {})})

    is_error, _ = await grafana.call("list_alerts")

    assert is_error


async def test_list_alerts_without_rules_is_empty(tmp_path):
    grafana = FakeGrafana(tmp_path, {RULER: (200, {})})

    assert await grafana.call("list_alerts") == (False, "[]")


async def test_dashboard_tools_include_collapsed_panels(tmp_path):
    dashboard = {
        "uid": "dash",
        "panels": [
            {"id": 1, "type": "stat", "title": "Top"},
            {
                "id": 2,
                "type": "row",
                "collapsed": True,
                "panels": [{"id": 3, "type": "graph", "title": "Hidden"}],
            },
            {"id": 4, "type": "row", "collapsed": False, "panels": []},
            {"id": 5, "type": "table", "title": "Below", "panels": None},
        ],
    }
    grafana = FakeGrafana(
        tmp_path,
        {"/api/dashboards/uid/dash": (200, {"dashboard": dashboard, "meta": {}})},
    )

    _, info = await grafana.call("get_dashboard_info", dashboard_uid="dash")
    summary = json.loads(info)["panels_summary"]
    assert [panel["id"] for panel in summary["panels"]] == [1, 2, 3, 4, 5]
    assert summary["total_count"] == 5

    _, panels = await grafana.call("get_dashboard_panels", dashboard_uid="dash")
    assert [panel["id"] for panel in json.loads(panels)] == [1, 2, 3, 4, 5]

    _, panel = await grafana.call(
        "get_dashboard_panel", dashboard_uid="dash", panel_id=3
    )
    assert json.loads(panel)["title"] == "Hidden"


def explore_routes(**overrides: tuple[int, Any]) -> dict[str, tuple[int, Any]]:
    routes = {
        "/api/datasources": (200, DATASOURCES),
        "/api/ds/query": (200, {"results": {}}),
    }
    return routes | {f"/api/{key.replace('_', '/')}": v for key, v in overrides.items()}


@pytest.mark.parametrize(
    "query",
    [
        {"datasource": {"uid": "prom"}},
        {"datasource": "prom"},
        {"datasourceId": 1},
        {"datasource": {"uid": "__expr__", "type": "__expr__"}, "type": "math"},
        {"datasource": "-100", "type": "reduce"},
        {"datasource": {"uid": "grafana"}},
        {"datasource": {"uid": "prom"}, "datasourceId": 1},
        {"datasource": {"uid": "prom"}, "datasourceId": None},
        {"datasource": {"uid": "grafana"}, "datasourceId": -1},
        {"datasource": {"uid": "-100"}, "datasourceId": -100, "type": "math"},
    ],
)
async def test_explore_allows_read_only_datasources(tmp_path, query):
    grafana = FakeGrafana(tmp_path, explore_routes())

    is_error, text = await grafana.call("explore_query", queries=[query])

    assert not is_error, text
    [request] = grafana.posted()
    assert json.loads(request.content)["queries"] == [query]


@pytest.mark.parametrize(
    "queries",
    [
        [{"datasource": {"uid": "pg"}, "rawSql": "DROP TABLE t"}],
        # Claiming another type, or hiding behind an allowed query, must not help.
        [{"datasource": {"uid": "pg", "type": "prometheus"}}],
        [{"datasource": {"uid": "prom"}}, {"datasource": {"uid": "pg"}}],
        [{"datasource": "pg"}],
        [{"datasourceId": 2}],
        [{"datasource": {"uid": "pg"}, "datasourceId": 1}],
        # Grafana before 9.4 follows datasourceId even next to a UID.
        [{"datasource": {"uid": "prom"}, "datasourceId": 2}],
        [{"datasource": "prom", "datasourceId": 2}],
        [{"datasource": {"uid": "grafana"}, "datasourceId": 2}],
        [{"datasource": {"uid": "-100"}, "datasourceId": 2, "type": "math"}],
        [{"datasource": {"uid": "prom"}, "datasourceId": "2"}],
        [{"datasource": {"uid": "odd"}}],
        [{"datasource": {"uid": "missing"}}],
        [{"datasource": {"type": "prometheus"}}],
        [{"datasource": {"uid": "prom"}, "Datasource": {"uid": "pg"}}],
        [{"datasource": {"uid": "prom", "UID": "pg"}}],
        [{"rawSql": "DROP TABLE t"}],
        [{"datasource": {"uid": ["pg"]}, "datasourceId": 1}],
        [{"datasourceId": True}],
        # Some Grafana 11 versions run SQL expressions in a DuckDB binary.
        [{"datasource": {"uid": "__expr__"}, "type": "sql", "expression": "SELECT 1"}],
        [{"datasource": {"uid": "-100"}, "type": "sql"}],
        [{"datasource": "__expr__", "type": "sql"}],
        [{"datasource": {"uid": "__expr__"}, "type": "math", "Type": "sql"}],
        [{"datasource": {"uid": "__expr__"}}],
    ],
)
async def test_explore_refuses_other_datasources(tmp_path, queries):
    grafana = FakeGrafana(tmp_path, explore_routes())

    is_error, _ = await grafana.call("explore_query", queries=queries)

    assert is_error
    assert grafana.posted() == []


@pytest.mark.parametrize("key", ["queries", "Queries", "QUERIES", "querie\u017f"])
async def test_explore_options_cannot_replace_checked_queries(tmp_path, key):
    """Go matches JSON keys by Unicode case folding, where U+017F equals "s"."""
    grafana = FakeGrafana(tmp_path, explore_routes())

    is_error, _ = await grafana.call(
        "explore_query",
        queries=[{"datasource": {"uid": "prom"}}],
        additional_options={key: [{"datasource": {"uid": "pg"}}]},
    )

    assert is_error
    assert grafana.posted() == []


async def test_explore_names_the_setting_that_allows_a_type(tmp_path):
    grafana = FakeGrafana(tmp_path, explore_routes())

    _, text = await grafana.call(
        "explore_query", queries=[{"datasource": {"uid": "pg"}}]
    )

    assert "grafana-postgresql-datasource" in text
    assert "explore_extra_datasource_types" in text


async def test_explore_extra_type_from_config(tmp_path):
    grafana = FakeGrafana(
        tmp_path,
        explore_routes(),
        extra="  explore_extra_datasource_types: [grafana-postgresql-datasource]\n",
    )

    is_error, text = await grafana.call(
        "explore_query", queries=[{"datasource": {"uid": "pg"}, "rawSql": "SELECT 1"}]
    )

    assert not is_error, text
    assert len(grafana.posted()) == 1


async def test_explore_works_without_permission_to_list_datasources(tmp_path):
    """Viewers may query datasources that they are not allowed to list."""
    routes = explore_routes(
        datasources=(403, {}),
        frontend_settings=(200, {"datasources": {d["uid"]: d for d in DATASOURCES}}),
    )
    grafana = FakeGrafana(tmp_path, routes)

    is_error, text = await grafana.call(
        "explore_query", queries=[{"datasource": {"uid": "prom"}}]
    )
    assert not is_error, text

    is_error, _ = await grafana.call(
        "explore_query", queries=[{"datasource": {"uid": "pg"}}]
    )
    assert is_error
    assert len(grafana.posted()) == 1


@pytest.mark.parametrize(
    ("option", "argument"),
    [
        ({"From": "now-1y"}, {"range_from": "now-1h"}),
        ({"TO": "now-1y"}, {"range_to": "now"}),
        ({"MaxDataPoints": 1}, {"max_data_points": 10}),
        ({"IntervalMS": 1}, {"interval_ms": 1000}),
    ],
)
async def test_explore_options_cannot_replace_other_fields(tmp_path, option, argument):
    grafana = FakeGrafana(tmp_path, explore_routes())

    is_error, _ = await grafana.call(
        "explore_query",
        queries=[{"datasource": {"uid": "prom"}}],
        additional_options=option,
        **argument,
    )

    assert is_error
    assert grafana.posted() == []


@pytest.mark.parametrize("tool", ["query_prometheus", "query_loki"])
@pytest.mark.parametrize("uid", ["../../../admin/settings#", "influx/query?q=x#", ".."])
async def test_datasource_uid_cannot_leave_the_proxy_route(tmp_path, tool, uid):
    grafana = FakeGrafana(tmp_path, {})

    await grafana.call(tool, datasource_uid=uid, query="up")

    for request in grafana.requests:
        prefix, sent, *_ = request.url.raw_path.partition(b"/proxy/uid/")
        assert prefix == b"/api/datasources" and sent
        assert request.url.path.startswith(f"/api/datasources/proxy/uid/{uid}/")


async def test_datasource_uid_cannot_leave_the_health_route(tmp_path):
    grafana = FakeGrafana(tmp_path, {})

    await grafana.call(
        "get_datasource_health", datasource_uid="../../../admin/settings#"
    )

    # After the 404 the tool only lists the datasources to explain it.
    assert [request.url.raw_path for request in grafana.requests] == [
        b"/api/datasources/uid/..%2F..%2F..%2Fadmin%2Fsettings%23/health",
        b"/api/datasources",
    ]


@pytest.mark.parametrize(
    "tool", ["query_prometheus", "query_loki", "get_datasource_health"]
)
@pytest.mark.parametrize("uid", ["", ".", ".."])
async def test_datasource_uid_that_is_not_a_segment_is_refused(tmp_path, tool, uid):
    """httpx drops "." and resolves "..", so these would address another route."""
    grafana = FakeGrafana(tmp_path, {})
    arguments = {} if tool == "get_datasource_health" else {"query": "up"}

    is_error, text = await grafana.call(tool, datasource_uid=uid, **arguments)

    assert is_error
    assert "is not a valid UID or name" in text
    assert grafana.requests == []


PATH_ARGUMENTS = {
    "dashboard_uid", "datasource_uid", "folder_uid", "alert_uid",
    "namespace", "group_name", "group", "uid", "name",
}  # fmt: skip


# These take such a value but send it in the body, in the query string, or
# compare it with a listing, so it never reaches a request path.
VALUE_NOT_IN_PATH = {"create_folder", "list_folder_dashboards", "get_alert_rule_by_uid"}


def path_methods():
    connector = grafana_connector.GrafanaConnector
    for name, method in inspect.getmembers(connector, inspect.iscoroutinefunction):
        if name.startswith("_"):
            continue
        if PATH_ARGUMENTS.isdisjoint(inspect.signature(method).parameters):
            continue
        yield pytest.param(method, id=name)


@pytest.mark.parametrize("method", path_methods())
async def test_no_method_lets_a_value_change_the_endpoint(tmp_path, method):
    # list_alerts looks up the folder only after the ruler API has answered.
    grafana = FakeGrafana(tmp_path, {RULER: (200, {})})
    connector = grafana.server.connectors["beta"]
    await connector.client.aclose()
    connector.client = httpx.AsyncClient(
        base_url="https://grafana.example.com",
        transport=httpx.MockTransport(grafana._handle),
    )
    value = "../../../../../admin/x?y#"
    arguments = {
        name: value if name in PATH_ARGUMENTS else {"uid": value}
        for name, parameter in inspect.signature(method).parameters.items()
        if name != "self"
        and (name in PATH_ARGUMENTS or parameter.default is parameter.empty)
    }

    try:
        await method(connector, **arguments)
    except GrafanaAPIError as exc:
        assert exc.status_code == 404

    await connector.client.aclose()
    paths = [request.url.raw_path.split(b"?")[0] for request in grafana.requests]
    assert paths
    if method.__name__ not in VALUE_NOT_IN_PATH:
        assert any(b"admin%2Fx%3Fy%23" in path for path in paths)
    assert not any(b"/admin" in path for path in paths)


def test_every_path_value_is_encoded():
    source = inspect.getsource(grafana_connector)
    endpoints = re.findall(r'f"(/(?!api\{)[^"]*\{[^"]*)"', source)
    assert endpoints
    for endpoint in endpoints:
        for value in re.findall(r"\{([^}]*)\}", endpoint):
            assert value.startswith("_segment(") or value == "path", endpoint
