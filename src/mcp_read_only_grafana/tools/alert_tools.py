"""Alert-related MCP tools.

This module provides tools for:
- Listing alert rules
- Getting alert rule details
- Ruler API access (non-admin)
- Alert state visibility and history
- Currently firing alerts
"""

import json
from collections.abc import Mapping

from mcp.server.mcpserver import MCPServer

from ..grafana_connector import GrafanaConnector
from ..validation import get_connector, surface_tool_errors


def register_alert_tools(
    mcp: MCPServer,
    connectors: Mapping[str, GrafanaConnector],
) -> None:
    """Register alert-related MCP tools.

    Args:
        mcp: MCPServer instance
        connectors: Dictionary mapping connection names to GrafanaConnector instances
    """

    @mcp.tool()
    @surface_tool_errors
    async def list_alerts(
        connection_name: str, folder_uid: str | None = None
    ) -> str:
        """
        List alert rule definitions, optionally filtered by folder.

        For their current state, use get_alert_rules_with_state.

        Args:
            connection_name: Name of the Grafana connection
            folder_uid: Optional folder UID to filter alerts

        Returns:
            JSON string with list of alert rule definitions.
        """
        connector = get_connector(connectors, connection_name)
        alerts = await connector.list_alerts(folder_uid=folder_uid)
        return json.dumps(alerts, indent=2)

    @mcp.tool()
    @surface_tool_errors
    async def get_alert_rule_by_uid(connection_name: str, alert_uid: str) -> str:
        """
        Get detailed information about a specific alert rule.

        Args:
            connection_name: Name of the Grafana connection
            alert_uid: UID of the alert rule

        Returns:
            JSON string with alert rule details.
        """
        connector = get_connector(connectors, connection_name)
        alert = await connector.get_alert_rule_by_uid(alert_uid)
        return json.dumps(alert, indent=2)

    @mcp.tool()
    @surface_tool_errors
    async def get_ruler_rules(connection_name: str) -> str:
        """
        Get all alert rules from the Ruler API.

        Returns a dict mapping namespace (folder) to list of rule groups.
        Each rule group contains rules and evaluation configuration.
        This is the non-admin alternative to the Provisioning API.

        Args:
            connection_name: Name of the Grafana connection

        Returns:
            JSON string with all rule groups organized by namespace.
        """
        connector = get_connector(connectors, connection_name)
        rules = await connector.get_ruler_rules()
        return json.dumps(rules, indent=2)

    @mcp.tool()
    @surface_tool_errors
    async def get_ruler_namespace_rules(connection_name: str, namespace: str) -> str:
        """
        Get all rule groups for a specific namespace (folder).

        Args:
            connection_name: Name of the Grafana connection
            namespace: UID of the folder. The keys of get_ruler_rules are folder
                titles, which Grafana does not accept here.

        Returns:
            JSON string with dict mapping namespace to rule groups.
        """
        connector = get_connector(connectors, connection_name)
        rules = await connector.get_ruler_namespace_rules(namespace)
        return json.dumps(rules, indent=2)

    @mcp.tool()
    @surface_tool_errors
    async def get_ruler_group(
        connection_name: str, namespace: str, group_name: str
    ) -> str:
        """
        Get a specific alert rule group from a namespace.

        Args:
            connection_name: Name of the Grafana connection
            namespace: UID of the folder. The keys of get_ruler_rules are folder
                titles, which Grafana does not accept here.
            group_name: The rule group name

        Returns:
            JSON string with rule group configuration including all rules.
        """
        connector = get_connector(connectors, connection_name)
        group = await connector.get_ruler_group(namespace, group_name)
        return json.dumps(group, indent=2)

    @mcp.tool()
    @surface_tool_errors
    async def get_alert_rules_with_state(
        connection_name: str,
        state: str | None = None,
        rule_name: str | None = None,
    ) -> str:
        """
        Get all alert rules with their current evaluation state.

        A rule's state is firing, pending or inactive. By default, rules without data
        or with a failing query are inactive, with `health` nodata or error. If the
        rule's no_data_state or exec_err_state is Alerting, OK or KeepLast, only the
        state of the entries in its `alerts` names the cause, such as
        "Alerting (NoData)" or "Normal (Error)". It's the same endpoint used by Grafana's Alert List
        panel - useful for checking if an alert is working after creation.

        Args:
            connection_name: Name of the Grafana connection
            state: Optional filter by state: "firing", "pending" or "inactive"
            rule_name: Optional filter by the exact, case-sensitive rule name

        Returns:
            JSON string with rules organized by namespace, each including state, health, and evaluation info.
        """
        connector = get_connector(connectors, connection_name)
        rules = await connector.get_prometheus_rules(state=state, rule_name=rule_name)
        return json.dumps(rules, indent=2)

    @mcp.tool()
    @surface_tool_errors
    async def get_firing_alerts(
        connection_name: str,
        filter_labels: list[str] | None = None,
        silenced: bool | None = None,
        inhibited: bool | None = None,
        active: bool | None = None,
    ) -> str:
        """
        Get currently firing alert instances from Alertmanager.

        Returns alerts that have transitioned from Pending to Firing state.
        Use this to see which alerts are actively firing and their details.

        Args:
            connection_name: Name of the Grafana connection
            filter_labels: Optional label matchers (e.g., ["alertname=HighCPU", "severity=critical"])
            silenced: Include silenced alerts (default: true)
            inhibited: Include inhibited alerts (default: true)
            active: Include active alerts (default: true)

        Returns:
            JSON string with list of firing alert instances including labels, annotations, and startsAt.
        """
        connector = get_connector(connectors, connection_name)
        alerts = await connector.get_alertmanager_alerts(
            filter_labels=filter_labels,
            silenced=silenced,
            inhibited=inhibited,
            active=active,
        )
        return json.dumps(alerts, indent=2)

    @mcp.tool()
    @surface_tool_errors
    async def get_alert_state_history(
        connection_name: str,
        rule_uid: str | None = None,
        labels: dict[str, str] | None = None,
        from_time: str | None = None,
        to_time: str | None = None,
        limit: int | None = None,
    ) -> str:
        """
        Get alert state transition history.

        Returns the history of state changes for alert rules, including
        transitions between Normal, Pending, Alerting, NoData, and Error states.
        Useful for debugging alert behavior and understanding evaluation patterns.

        Args:
            connection_name: Name of the Grafana connection
            rule_uid: UID of the rule. Required, unless Grafana keeps its state
                history in Loki
            labels: Label matchers. Only applied when Grafana keeps its state
                history in Loki; ignored otherwise
            from_time: Start time (ISO 8601 or relative like "now-1h"). Without it,
                everything up to to_time; a state history in Loki shortens that to
                its maximum query length, 30 days by default
            to_time: End time (ISO 8601 or relative like "now"). Without it,
                everything up to the newest entry
            limit: Maximum number of history entries to return, keeping the newest.
                Grafana's default state history returns at most 100; one in Loki
                returns 1000 by default and at most 5000

        Returns:
            JSON string with state history entries including timestamps and state transitions.
        """
        connector = get_connector(connectors, connection_name)
        history = await connector.get_alert_state_history(
            rule_uid=rule_uid,
            labels=labels,
            from_time=from_time,
            to_time=to_time,
            limit=limit,
        )
        return json.dumps(history, indent=2)
