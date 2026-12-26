"""Focused tests for Grafana alert-related connector behavior."""

import httpx
import pytest

from mcp_read_only_grafana.config import GrafanaConnection
from mcp_read_only_grafana.exceptions import GrafanaAPIError
from mcp_read_only_grafana.grafana_connector import GrafanaConnector


def create_mock_connector(connection, handler):
    connector = GrafanaConnector(connection)
    connector.client = httpx.AsyncClient(
        base_url=str(connection.url),
        cookies={"grafana_session": connection.session_token or ""},
        timeout=connection.timeout,
        verify=connection.verify_ssl,
        follow_redirects=True,
        transport=httpx.MockTransport(handler),
    )
    return connector


@pytest.fixture
def session_connection(monkeypatch):
    monkeypatch.setenv("GRAFANA_SESSION_TEST", "test_session_token")
    return GrafanaConnection(
        connection_name="test",
        url="https://grafana.example.com",
        session_token="test_session_token",
    )


@pytest.mark.asyncio
async def test_get_alert_rule_by_uid_searches_ruler_payload(session_connection):
    """Alert-rule lookup should scan the Ruler payload instead of treating the UID as a namespace."""

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/ruler/grafana/api/v1/rules"
        return httpx.Response(
            200,
            json={
                "Operations": [
                    {
                        "name": "cpu",
                        "interval": "1m",
                        "rules": [
                            {
                                "grafana_alert": {
                                    "uid": "rule-123",
                                    "title": "High CPU",
                                }
                            }
                        ],
                    }
                ]
            },
        )

    connector = create_mock_connector(session_connection, handler)
    result = await connector.get_alert_rule_by_uid("rule-123")
    await connector.client.aclose()

    assert result["grafana_alert"]["title"] == "High CPU"
    assert result["namespace"] == "Operations"
    assert result["group"] == "cpu"
    assert result["group_interval"] == "1m"


@pytest.mark.asyncio
async def test_get_alert_rule_by_uid_raises_not_found(session_connection):
    """Missing alert rules should surface as GrafanaAPIError."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"Operations": []})

    connector = create_mock_connector(session_connection, handler)

    with pytest.raises(GrafanaAPIError) as exc_info:
        await connector.get_alert_rule_by_uid("missing")

    await connector.client.aclose()
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_list_alerts_filters_by_folder_uid(session_connection):
    """The rule's own folder UID counts, not the title its group is listed under."""

    def group(uid: str, folder: str) -> dict:
        rule = {"grafana_alert": {"uid": uid, "title": uid, "namespace_uid": folder}}
        return {"name": "group", "interval": "1m", "rules": [rule]}

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/api/folders/"):
            known = path.removeprefix("/api/folders/").startswith("folder-")
            return httpx.Response(200 if known else 404, json={})
        assert path == "/api/ruler/grafana/api/v1/rules"
        return httpx.Response(
            200,
            json={
                "Ops": [group("top", "folder-1"), group("twin", "folder-2")],
                "Parent/Ops": [group("nested", "folder-3")],
            },
        )

    connector = create_mock_connector(session_connection, handler)
    found = {
        folder: [alert["uid"] for alert in await connector.list_alerts(folder)]
        for folder in ("folder-1", "folder-2", "folder-3", "folder-4")
    }
    # A title is not a UID, and an unknown folder is not an empty one.
    with pytest.raises(GrafanaAPIError) as exc_info:
        await connector.list_alerts("Ops")
    assert exc_info.value.status_code == 404
    await connector.client.aclose()

    assert found == {
        "folder-1": ["top"],
        "folder-2": ["twin"],
        "folder-3": ["nested"],
        "folder-4": [],
    }


@pytest.mark.asyncio
async def test_list_annotations_preserves_dashboard_zero(session_connection):
    """dashboard_id=0 should still be forwarded to the Grafana API."""
    captured: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["query"] = request.url.query.decode()
        return httpx.Response(200, json=[])

    connector = create_mock_connector(session_connection, handler)
    result = await connector.list_annotations(dashboard_id=0)
    await connector.client.aclose()

    assert result == []
    assert "dashboardId=0" in captured["query"]


@pytest.mark.asyncio
async def test_state_history_sends_labels_and_refuses_an_empty_limit(
    session_connection,
    monkeypatch,
):
    """Grafana reads labels from `labels_<name>`, and only with Loki history.

    Loki history also needs both ends of the range, even when none was asked for.
    The end is a minute ahead, in case the clock here is behind Grafana's.
    """
    monkeypatch.setattr(
        "mcp_read_only_grafana.grafana_connector.current_time_ns",
        lambda: 1_700_000_000_500_000_000,
    )
    sent: list[dict[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        sent.append(dict(request.url.params))
        return httpx.Response(200, json={"data": {"values": []}})

    connector = create_mock_connector(session_connection, handler)
    await connector.get_alert_state_history(rule_uid="r", labels={"team": "ops"})
    await connector.get_alert_state_history(rule_uid="r", limit=2000)
    for limit in (0, -1):
        with pytest.raises(ValueError, match="at least 1"):
            await connector.get_alert_state_history(rule_uid="r", limit=limit)
    await connector.client.aclose()

    everything = {"ruleUID": "r", "from": "1", "to": "1700000061"}
    assert sent == [
        everything | {"labels_team": "ops"},
        everything | {"limit": "2000"},
    ]


@pytest.mark.asyncio
async def test_list_folders_reads_every_page(session_connection, monkeypatch):
    monkeypatch.setattr("mcp_read_only_grafana.grafana_connector.SEARCH_PAGE_SIZE", 2)
    uids = ["a", "b", "c", "d"]

    async def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        assert (params["type"], params["limit"]) == ("dash-folder", "2")
        start = (int(params["page"]) - 1) * 2
        return httpx.Response(200, json=[{"uid": u} for u in uids[start : start + 2]])

    connector = create_mock_connector(session_connection, handler)
    folders = await connector.list_folders()
    await connector.client.aclose()

    assert [folder["uid"] for folder in folders] == uids
