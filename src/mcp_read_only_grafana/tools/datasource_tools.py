"""Datasource-related MCP tools.

This module provides tools for:
- Listing and checking datasource health
- Executing Prometheus (PromQL) queries
- Executing Loki (LogQL) queries
- Running Grafana Explore queries
"""

import json
from collections.abc import Mapping
from typing import Any

from mcp.server.mcpserver import MCPServer

from ..exceptions import GrafanaAPIError
from ..grafana_connector import GrafanaConnector
from ..validation import get_connector, surface_tool_errors


def _failed_health_check(body: str) -> dict[str, Any] | None:
    """Return the result of a check that ran and failed; Grafana sends it as 400."""
    try:
        result = json.loads(body)
    except ValueError:
        return None
    if isinstance(result, dict) and result.get("status") in ("ERROR", "UNKNOWN"):
        return result
    return None


async def _get_datasource_health_result(
    connector: GrafanaConnector,
    datasource_uid: str,
) -> dict[str, Any]:
    """Return datasource health or a structured explanation for unsupported cases."""
    try:
        return await connector.get_datasource_health(datasource_uid)
    except GrafanaAPIError as exc:
        if exc.status_code == 400 and (unhealthy := _failed_health_check(exc.message)):
            return unhealthy
        # Grafana 11 answers 500 for an unknown UID or an unavailable plugin.
        if exc.status_code not in (404, 500):
            raise
        failure = exc

    datasources = await connector.list_datasources()
    datasource = next(
        (item for item in datasources if item.get("uid") == datasource_uid),
        None,
    )

    if datasource:
        if failure.status_code == 500 and "plugin.unavailable" not in failure.message:
            raise failure
        return {
            "status": "unsupported",
            "supported": False,
            "reason": "health_endpoint_not_implemented",
            "datasource_uid": datasource_uid,
            "datasource_name": datasource.get("name"),
            "datasource_type": datasource.get("type"),
            "message": (
                "Grafana cannot check this datasource: its plugin is not "
                "installed or has no health check."
            ),
        }

    return {
        "status": "not_found",
        "supported": False,
        "reason": "datasource_uid_not_found",
        "datasource_uid": datasource_uid,
        "message": (
            "Grafana could not check this datasource, and its UID is not in the "
            "datasource list."
        ),
    }


def register_datasource_tools(
    mcp: MCPServer,
    connectors: Mapping[str, GrafanaConnector],
) -> None:
    """Register datasource-related MCP tools.

    Args:
        mcp: MCPServer instance
        connectors: Dictionary mapping connection names to GrafanaConnector instances
    """

    @mcp.tool()
    @surface_tool_errors
    async def list_datasources(connection_name: str) -> str:
        """
        List all configured data sources in Grafana.

        Args:
            connection_name: Name of the Grafana connection

        Returns:
            JSON string with list of data sources and their configuration.
        """
        connector = get_connector(connectors, connection_name)
        datasources = await connector.list_datasources()
        return json.dumps(datasources, indent=2)

    @mcp.tool()
    @surface_tool_errors
    async def get_datasource_health(connection_name: str, datasource_uid: str) -> str:
        """
        Run the health check for a specific datasource.

        Args:
            connection_name: Name of the Grafana connection
            datasource_uid: UID of the datasource to probe

        Returns:
            JSON string with health information reported by Grafana.
            If Grafana returns 404, the tool returns a structured
            `unsupported` or `not_found` result instead of a raw error.
        """
        connector = get_connector(connectors, connection_name)
        health = await _get_datasource_health_result(connector, datasource_uid)
        return json.dumps(health, indent=2)

    @mcp.tool()
    @surface_tool_errors
    async def query_prometheus(
        connection_name: str,
        datasource_uid: str,
        query: str,
        time_from: str | None = None,
        time_to: str | None = None,
        step: str | None = None,
    ) -> str:
        """
        Execute a PromQL query against a Prometheus datasource.

        Give time_from and step together for a range query. Omit both for an
        instant query.

        Args:
            connection_name: Name of the Grafana connection
            datasource_uid: UID of the Prometheus datasource
            query: PromQL query to execute
            time_from: Range start: relative ('now-1h'), RFC3339 or Unix seconds
            time_to: Range end, or the instant query's evaluation time (default now)
            step: Range query resolution step (e.g., '15s')

        Returns:
            JSON string with query results.
        """
        connector = get_connector(connectors, connection_name)
        result = await connector.query_prometheus(
            datasource_uid, query, time_from, time_to, step
        )
        return json.dumps(result, indent=2)

    @mcp.tool()
    @surface_tool_errors
    async def query_loki(
        connection_name: str,
        datasource_uid: str,
        query: str,
        time_from: str | None = None,
        time_to: str | None = None,
        limit: int | None = 100,
    ) -> str:
        """
        Execute a LogQL query against a Loki datasource.

        Args:
            connection_name: Name of the Grafana connection
            datasource_uid: UID of the Loki datasource
            query: LogQL query to execute
            time_from: Start time: relative ('now-1h'), RFC3339 or Unix nanoseconds
            time_to: End time in the same formats
            limit: Maximum number of log lines to return

        Returns:
            JSON string with query results.
        """
        connector = get_connector(connectors, connection_name)
        result = await connector.query_loki(
            datasource_uid, query, time_from, time_to, limit
        )
        return json.dumps(result, indent=2)

    @mcp.tool()
    @surface_tool_errors
    async def explore_query(
        connection_name: str,
        queries: list[dict[str, Any]],
        range_from: str | None = None,
        range_to: str | None = None,
        max_data_points: int | None = None,
        interval_ms: int | None = None,
        additional_options: dict[str, Any] | None = None,
    ) -> str:
        """
        Execute a Grafana Explore query via the /api/ds/query endpoint.

        Datasource types whose queries can change data, such as SQL databases,
        are refused unless the connection's configuration allows them.

        Args:
            connection_name: Name of the Grafana connection
            queries: List of Explore query definitions, each with a datasource uid
            range_from: Start time, relative (e.g., 'now-6h') or Unix milliseconds
                (default: 'now-1h')
            range_to: End time in the same formats (default: 'now')
            max_data_points: Approximate number of datapoints to aim for. Loki
                ignores it; use interval_ms there. A value inside a query wins
            interval_ms: Query interval in milliseconds. For Prometheus a minimum:
                the step is longer when max_data_points (about 100 if not set)
                requires it. A value inside a query wins
            additional_options: Extra fields to merge into the request body

        Returns:
            JSON string with the query response payload.
        """
        connector = get_connector(connectors, connection_name)
        result = await connector.explore_query(
            queries=queries,
            range_from=range_from,
            range_to=range_to,
            max_data_points=max_data_points,
            interval_ms=interval_ms,
            additional_options=additional_options,
        )
        return json.dumps(result, indent=2)
