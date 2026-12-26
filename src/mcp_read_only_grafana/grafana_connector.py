import logging
import re
from collections.abc import Iterable, Iterator
from typing import Any, NoReturn
from urllib.parse import quote, unquote

import httpx

from .config import GrafanaConnection
from .exceptions import (
    AuthenticationError,
    GrafanaAPIError,
    GrafanaError,
    GrafanaTimeoutError,
    PermissionDeniedError,
)
from .explore_guard import (
    BUILTIN_DATASOURCE_UIDS,
    READ_ONLY_DATASOURCE_TYPES,
    datasource_references,
    reject_ambiguous_keys,
)
from .time_range import (
    current_time_ns,
    is_relative_time,
    to_loki_time,
    to_prometheus_time,
    to_unix_range,
)

logger = logging.getLogger(__name__)

# The most that Grafana's search returns at once.
SEARCH_PAGE_SIZE = 5000
# The year 5138; larger numbers are microseconds.
_LATEST_MILLISECONDS = 10**14
# How Grafana refuses to change a provisioned resource. Not just "provenance",
# which is also part of permission names and can be part of what the caller sent.
_PROVENANCE_CONFLICT = re.compile(
    r'"messageId":"alerting\.(provenanceMismatch|notifications\.invalidProvenance)"'
    r'|"message":"cannot change provenance from '
)


def _segment(value: str) -> str:
    """Encode a UID or name so that it stays one segment of a request path.

    httpx resolves ".." and ends the path at "?" or "#", so a raw value could
    send the request to any other Grafana endpoint.
    """
    if value in ("", ".", ".."):
        raise ValueError(f"{value!r} is not a valid UID or name")
    return quote(value, safe="")


SEARCH_DASHBOARD_FIELDS = {
    "id",
    "orgId",
    "uid",
    "title",
    "uri",
    "url",
    "slug",
    "type",
    "tags",
    "isStarred",
    "folderId",
    "folderTitle",
    "folderUid",
    "folderUrl",
    "sortMeta",
}

USER_FIELDS = {
    "orgId",
    "userId",
    "avatarUrl",
    "email",
    "name",
    "login",
    "role",
    "lastSeenAt",
    "lastSeenAtAge",
    "authLabels",
}

TEAM_FIELDS = {
    "id",
    "orgId",
    "uid",
    "name",
    "avatarUrl",
    "email",
    "memberCount",
}


def _iter_panels(dashboard: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield every panel, including those stored inside collapsed rows."""
    for panel in dashboard.get("panels") or []:
        yield panel
        yield from panel.get("panels") or []


def _normalize_history(history: dict[str, Any], limit: int | None) -> dict[str, Any]:
    """Correct the times of a state history and keep its newest entries.

    Grafana's default history returns microseconds in a column that is declared
    as milliseconds, and ignores the limit.
    """
    columns = (history.get("data") or {}).get("values")
    if not columns:
        return history
    names = [field["name"] for field in history["schema"]["fields"]]
    position = names.index("time")
    times = [
        value // 1000 if value > _LATEST_MILLISECONDS else value
        for value in columns[position]
    ]
    columns[position] = times
    if limit is not None:
        newest = sorted(range(len(times)), key=lambda row: times[row], reverse=True)
        history["data"]["values"] = [
            [column[row] for row in sorted(newest[:limit])] for column in columns
        ]
    return history


class GrafanaConnector:
    """Async client for Grafana API.

    Authentication:
        Supports two authentication methods:
        - API key (Bearer token): Set GRAFANA_API_KEY_<CONNECTION_NAME>
        - Deprecated session cookie fallback: Set GRAFANA_SESSION_<CONNECTION_NAME>

        If both are configured, API key takes precedence.

    Credentials are reloaded from the environment and cached session state before
    each request to support token rotation without server restart.
    """

    PROVISIONING_PATH = "/api/v1/provisioning/"

    def __init__(self, connection: GrafanaConnection):
        self.connection = connection
        headers = {}
        cookies = None

        if connection.api_key:
            headers["Authorization"] = f"Bearer {connection.api_key}"
        elif connection.session_token:
            cookies = {"grafana_session": connection.session_token}

        self.client = httpx.AsyncClient(
            base_url=str(connection.url),
            headers=headers or None,
            cookies=cookies,
            timeout=connection.timeout,
            verify=connection.verify_ssl,
            follow_redirects=True,
        )

    async def close(self):
        """Close the HTTP client"""
        await self.client.aclose()

    @staticmethod
    def _validate_requested_fields(
        records: Iterable[dict[str, Any]],
        requested_fields: Iterable[str] | None = None,
        allowed_fields: Iterable[str] | None = None,
    ) -> None:
        """
        Validate requested projection fields against the overall response shape.

        Args:
            records: Response records to inspect
            requested_fields: Optional subset requested by the caller
            allowed_fields: Optional baseline set of known sparse keys that may
                be valid even when they are absent from the current response page
        """
        if not requested_fields:
            return

        allowed = set()
        if allowed_fields:
            allowed.update(allowed_fields)
        for record in records:
            allowed.update(record.keys())

        requested_list = list(requested_fields)
        invalid = [field for field in requested_list if field not in allowed]
        if invalid:
            raise ValueError(f"Unsupported field(s) requested: {', '.join(invalid)}")

    @staticmethod
    def _filter_fields(
        record: dict[str, Any],
        requested_fields: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """
        Project a record to the requested subset of fields.

        Args:
            record: Input record
            requested_fields: Optional subset requested by the caller

        Returns:
            Dict limited to the requested fields.
        """
        if not requested_fields:
            return record

        requested_list = list(requested_fields)
        return {field: record[field] for field in requested_list if field in record}

    def _refresh_credentials(self) -> None:
        """Refresh credentials from the environment and cached session state.

        Reloads either API key or session token depending on which auth
        method is configured. API key takes precedence if both are set.
        """
        if self.connection.api_key:
            api_key = self.connection.reload_api_key()
            self.client.headers.pop("Authorization", None)
            self.client.headers["Authorization"] = f"Bearer {api_key}"
            self.client.cookies.pop("grafana_session", None)
        else:
            session_token = self.connection.reload_session_token()
            self.client.headers.pop("Authorization", None)
            self.client.cookies.set("grafana_session", session_token)

    @staticmethod
    def _is_alerting_provisioning_endpoint(endpoint: str) -> bool:
        """Return whether the endpoint uses Grafana alerting provisioning writes."""
        return f"/api{endpoint}".startswith(GrafanaConnector.PROVISIONING_PATH)

    def _write_headers(
        self,
        endpoint: str,
        headers: dict[str, str] | None = None,
        disable_provenance: bool | None = None,
    ) -> dict[str, str] | None:
        """Build headers for Grafana API writes.

        Grafana's alerting provisioning API locks resources as provisioned unless
        writes include `X-Disable-Provenance: true`. Default provisioning writes
        to UI-editable behavior, while allowing callers to opt into Grafana's
        provisioned behavior with `disable_provenance=False`.
        """
        resolved_headers = dict(headers or {})
        if disable_provenance is None:
            disable_provenance = self._is_alerting_provisioning_endpoint(endpoint)

        if disable_provenance and not any(
            key.lower() == "x-disable-provenance" for key in resolved_headers
        ):
            resolved_headers["X-Disable-Provenance"] = "true"

        return resolved_headers or None

    def _handle_response(self, response: httpx.Response) -> Any:
        """Process a successful response: check cookie refresh, parse JSON.

        Args:
            response: The httpx response object

        Returns:
            Parsed JSON response, or empty dict if no content
        """
        self._check_and_update_session_cookie(response)
        if response.content:
            return response.json()
        return {}

    def _handle_http_error(self, e: httpx.HTTPStatusError, operation: str) -> NoReturn:
        """Convert HTTP errors to appropriate custom exceptions.

        This method always raises an exception and never returns normally.

        Args:
            e: The httpx HTTPStatusError
            operation: Description of the operation (e.g., "read", "write", "delete")

        Raises:
            AuthenticationError: For 401 responses
            PermissionDeniedError: For 403 responses
            GrafanaAPIError: For other HTTP errors
        """
        message = e.response.text
        if (
            operation != "read"
            and self.PROVISIONING_PATH in e.request.url.path
            and _PROVENANCE_CONFLICT.search(message)
        ):
            message += (
                " A provisioned resource can only be changed or deleted with "
                "editable_in_ui=false, and not at all if it comes from a file."
            )
        if e.response.status_code == 401:
            raise AuthenticationError(self.connection.connection_name)
        elif e.response.status_code == 403:
            raise PermissionDeniedError(
                self.connection.connection_name, operation, message
            )
        else:
            raise GrafanaAPIError(
                e.response.status_code,
                message,
                self.connection.connection_name,
            )

    def _handle_request_error(self, e: httpx.RequestError) -> NoReturn:
        """Convert transport-level request errors into the project exception model."""
        raise GrafanaAPIError(
            0,
            f"Request error: {e}",
            self.connection.connection_name,
        )

    async def _get(self, endpoint: str, **params) -> Any:
        """Execute a GET request to Grafana API."""
        self._refresh_credentials()
        try:
            response = await self.client.get(f"/api{endpoint}", params=params)
            response.raise_for_status()
            return self._handle_response(response)
        except httpx.HTTPStatusError as e:
            self._handle_http_error(e, "read")
        except httpx.TimeoutException:
            raise GrafanaTimeoutError(
                self.connection.timeout, self.connection.connection_name
            )
        except httpx.RequestError as e:
            self._handle_request_error(e)

    async def _post(
        self,
        endpoint: str,
        json_payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        disable_provenance: bool | None = None,
    ) -> Any:
        """Execute a POST request to Grafana API."""
        self._refresh_credentials()
        try:
            response = await self.client.post(
                f"/api{endpoint}",
                json=json_payload,
                headers=self._write_headers(endpoint, headers, disable_provenance),
            )
            response.raise_for_status()
            return self._handle_response(response)
        except httpx.HTTPStatusError as e:
            self._handle_http_error(e, "write")
        except httpx.TimeoutException:
            raise GrafanaTimeoutError(
                self.connection.timeout, self.connection.connection_name
            )
        except httpx.RequestError as e:
            self._handle_request_error(e)

    async def _put(
        self,
        endpoint: str,
        json_payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        disable_provenance: bool | None = None,
    ) -> Any:
        """Execute a PUT request to Grafana API."""
        self._refresh_credentials()
        try:
            response = await self.client.put(
                f"/api{endpoint}",
                json=json_payload,
                headers=self._write_headers(endpoint, headers, disable_provenance),
            )
            response.raise_for_status()
            return self._handle_response(response)
        except httpx.HTTPStatusError as e:
            self._handle_http_error(e, "write")
        except httpx.TimeoutException:
            raise GrafanaTimeoutError(
                self.connection.timeout, self.connection.connection_name
            )
        except httpx.RequestError as e:
            self._handle_request_error(e)

    async def _delete(
        self,
        endpoint: str,
        headers: dict[str, str] | None = None,
        disable_provenance: bool | None = None,
    ) -> Any:
        """Execute a DELETE request to Grafana API."""
        self._refresh_credentials()
        try:
            response = await self.client.delete(
                f"/api{endpoint}",
                headers=self._write_headers(endpoint, headers, disable_provenance),
            )
            response.raise_for_status()
            return self._handle_response(response)
        except httpx.HTTPStatusError as e:
            self._handle_http_error(e, "delete")
        except httpx.TimeoutException:
            raise GrafanaTimeoutError(
                self.connection.timeout, self.connection.connection_name
            )
        except httpx.RequestError as e:
            self._handle_request_error(e)

    def _check_and_update_session_cookie(self, response: httpx.Response) -> None:
        """
        Check response headers for refreshed session cookie and update if found.
        Grafana rotates session tokens every 10 minutes via Set-Cookie headers.
        """
        # Skip if using API key authentication
        if not self.connection.session_token or self.connection.api_key:
            return

        # Look for Set-Cookie headers
        set_cookie_headers = response.headers.get_list("set-cookie")

        for cookie_header in set_cookie_headers:
            # Parse cookie header manually (simple parsing for grafana_session)
            if "grafana_session=" in cookie_header:
                # Extract cookie value (format: grafana_session=VALUE; Path=/; ...)
                parts = cookie_header.split(";")
                for part in parts:
                    part = part.strip()
                    if part.startswith("grafana_session="):
                        new_token = part.split("=", 1)[1]
                        # URL decode if needed
                        new_token = unquote(new_token)

                        # Only update if it's different from current token
                        if new_token != self.connection.session_token:
                            logger.info(
                                "Session token rotated for %s",
                                self.connection.connection_name,
                            )

                            # Update in memory and persist to cached state
                            self.connection.update_session_token(
                                new_token, persist=True
                            )

                            # Update httpx client cookies
                            self.client.cookies.set("grafana_session", new_token)

                        break

    async def get_health(self) -> dict[str, Any]:
        """Get Grafana instance health status"""
        health_data = await self._get("/health")
        # Also get version info
        try:
            settings = await self._get("/frontend/settings")
            health_data["version"] = settings.get("buildInfo", {}).get(
                "version", "unknown"
            )
        except Exception:
            health_data["version"] = "unknown"
        return health_data

    async def search_dashboards(
        self,
        query: str | None = None,
        tag: str | None = None,
        limit: int | None = None,
        page: int | None = None,
        fields: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Search for dashboards by name or tag"""
        params: dict[str, Any] = {"type": "dash-db"}
        if query:
            params["query"] = query
        if tag:
            params["tag"] = tag
        if limit is not None:
            params["limit"] = limit
        if page is not None:
            params["page"] = page

        results = await self._get("/search", **params)
        records = [dict(dashboard) for dashboard in results]

        if fields:
            self._validate_requested_fields(records, fields, SEARCH_DASHBOARD_FIELDS)
            return [self._filter_fields(record, fields) for record in records]

        return records

    async def get_dashboard(self, dashboard_uid: str) -> dict[str, Any]:
        """Get full dashboard definition by UID"""
        result = await self._get(f"/dashboards/uid/{_segment(dashboard_uid)}")

        # Extract relevant information
        dashboard = result.get("dashboard", {})
        meta = result.get("meta", {})

        return {
            "uid": dashboard.get("uid"),
            "title": dashboard.get("title"),
            "description": dashboard.get("description"),
            "tags": dashboard.get("tags", []),
            "timezone": dashboard.get("timezone"),
            "panels": dashboard.get("panels", []),
            "templating": dashboard.get("templating", {}),
            "annotations": dashboard.get("annotations", {}),
            "links": dashboard.get("links", []),
            "time": dashboard.get("time", {}),
            "refresh": dashboard.get("refresh"),
            "schema_version": dashboard.get("schemaVersion"),
            "version": dashboard.get("version"),
            "folder_id": meta.get("folderId"),
            "folder_title": meta.get("folderTitle"),
            "folder_uid": meta.get("folderUid"),
            "created": meta.get("created"),
            "created_by": meta.get("createdBy"),
            "updated": meta.get("updated"),
            "updated_by": meta.get("updatedBy"),
        }

    async def save_dashboard(
        self,
        dashboard: dict[str, Any],
        folder_uid: str | None = None,
        folder_id: int | None = None,
        message: str | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """
        Create or update a dashboard via Grafana's dashboard save API.

        When the dashboard UID already exists, this method reuses the live
        dashboard id/version and preserves the current folder placement unless
        the caller explicitly overrides it. That avoids the two most common API
        footguns: version-mismatch errors and unintentionally moving dashboards
        to the root folder during updates.

        Args:
            dashboard: Raw Grafana dashboard model JSON
            folder_uid: Optional folder UID to save into
            folder_id: Optional folder ID to save into (ignored when folder_uid is set)
            message: Optional dashboard version history message
            overwrite: Whether to overwrite an existing dashboard with the same UID

        Returns:
            Grafana save-dashboard response
        """
        payload_dashboard = dict(dashboard)
        dashboard_uid = payload_dashboard.get("uid")

        if isinstance(dashboard_uid, str) and dashboard_uid:
            try:
                existing = await self._get(f"/dashboards/uid/{_segment(dashboard_uid)}")
            except GrafanaAPIError as exc:
                if exc.status_code != 404:
                    raise
            else:
                live_dashboard = existing.get("dashboard", {})
                live_meta = existing.get("meta", {})

                if live_dashboard.get("id") is not None:
                    payload_dashboard["id"] = live_dashboard.get("id")
                if live_dashboard.get("uid"):
                    payload_dashboard["uid"] = live_dashboard.get("uid")
                if live_dashboard.get("version") is not None:
                    payload_dashboard["version"] = live_dashboard.get("version")

                if folder_uid is None and folder_id is None:
                    live_folder_uid = live_meta.get("folderUid")
                    if live_folder_uid:
                        folder_uid = live_folder_uid
                    else:
                        live_folder_id = live_meta.get("folderId")
                        if live_folder_id is not None:
                            folder_id = live_folder_id

        payload: dict[str, Any] = {
            "dashboard": payload_dashboard,
            "overwrite": overwrite,
        }
        if folder_id is not None:
            payload["folderId"] = folder_id
        if folder_uid is not None:
            payload["folderUid"] = folder_uid
        if message:
            payload["message"] = message

        return await self._post("/dashboards/db", json_payload=payload)

    async def list_folders(self) -> list[dict[str, Any]]:
        """List all folders in Grafana, including nested ones"""
        # GET /folders returns one level only.
        folders: list[dict[str, Any]] = []
        page = 1
        while True:
            found = await self._get(
                "/search", type="dash-folder", limit=SEARCH_PAGE_SIZE, page=page
            )
            folders.extend(found)
            if len(found) < SEARCH_PAGE_SIZE:
                break
            page += 1

        return [
            {
                "uid": folder.get("uid"),
                "title": folder.get("title"),
                "id": folder.get("id"),
                "url": folder.get("url"),
                "parent_uid": folder.get("folderUid"),
            }
            for folder in folders
        ]

    async def create_folder(
        self, title: str, uid: str | None = None, parent_uid: str | None = None
    ) -> dict[str, Any]:
        """
        Create a new folder in Grafana.

        Args:
            title: The title of the folder
            uid: Optional unique identifier for the folder
            parent_uid: Optional parent folder UID (requires nested folders feature)

        Returns:
            Dict with created folder details (uid, title, url, etc.)
        """
        payload: dict[str, Any] = {"title": title}
        if uid:
            payload["uid"] = uid
        if parent_uid:
            payload["parentUid"] = parent_uid

        return await self._post("/folders", json_payload=payload)

    async def list_datasources(self) -> list[dict[str, Any]]:
        """List all configured data sources"""
        datasources = await self._get("/datasources")

        # Format datasource information
        formatted_sources = []
        for ds in datasources:
            formatted = {
                "id": ds.get("id"),
                "uid": ds.get("uid"),
                "name": ds.get("name"),
                "type": ds.get("type"),
                "type_name": ds.get("typeName"),
                "url": ds.get("url", ""),
                "database": ds.get("database", ""),
                "is_default": ds.get("isDefault", False),
                "read_only": ds.get("readOnly", False),
            }
            formatted_sources.append(formatted)

        return formatted_sources

    async def get_datasource_health(self, datasource_uid: str) -> dict[str, Any]:
        """Check the health of a specific datasource"""
        return await self._get(f"/datasources/uid/{_segment(datasource_uid)}/health")

    async def list_alerts(self, folder_uid: str | None = None) -> list[dict[str, Any]]:
        """List alert rules, optionally filtered by folder"""
        # Get alert rules from the new unified alerting API
        try:
            rules = await self._get("/ruler/grafana/api/v1/rules")
        except GrafanaAPIError as exc:
            if exc.status_code != 404:
                raise
            # 404 means unified alerting is not available; try legacy alerts
            return await self._list_legacy_alerts(folder_uid)

        if folder_uid:
            # An unknown folder is an error, not a folder without alerts.
            await self._get(f"/folders/{_segment(folder_uid)}")

        # Flatten the nested structure and filter by folder if specified
        formatted_alerts = []
        for namespace, groups in rules.items():
            for group in groups:
                for rule in group.get("rules", []):
                    # Not by the namespace: folders can share a title.
                    rule_folder = rule.get("grafana_alert", {}).get("namespace_uid")
                    if folder_uid and rule_folder != folder_uid:
                        continue

                    formatted = {
                        "uid": rule.get("grafana_alert", {}).get("uid"),
                        "title": rule.get("grafana_alert", {}).get("title"),
                        "condition": rule.get("grafana_alert", {}).get("condition"),
                        "data": rule.get("grafana_alert", {}).get("data"),
                        "no_data_state": rule.get("grafana_alert", {}).get(
                            "no_data_state"
                        ),
                        "exec_err_state": rule.get("grafana_alert", {}).get(
                            "exec_err_state"
                        ),
                        "folder": namespace,
                        "evaluation_group": group.get("name"),
                        "evaluation_interval": group.get("interval"),
                    }
                    formatted_alerts.append(formatted)

        return formatted_alerts

    async def _list_legacy_alerts(
        self, folder_uid: str | None = None
    ) -> list[dict[str, Any]]:
        """List legacy alert rules (for older Grafana versions)"""
        params = {}
        if folder_uid:
            # The legacy API filters by numeric folder ID only.
            folder = await self._get(f"/folders/{_segment(folder_uid)}")
            params["folderId"] = folder["id"]
        alerts = await self._get("/alerts", **params)
        formatted_alerts = []
        for alert in alerts:
            formatted = {
                "id": alert.get("id"),
                "dashboard_id": alert.get("dashboardId"),
                "panel_id": alert.get("panelId"),
                "name": alert.get("name"),
                "state": alert.get("state"),
                "new_state_date": alert.get("newStateDate"),
                "eval_data": alert.get("evalData"),
                "dashboard_uid": alert.get("dashboardUid"),
                "dashboard_slug": alert.get("dashboardSlug"),
                "dashboard_title": alert.get("dashboardTitle"),
                "panel_title": alert.get("panelTitle"),
            }
            formatted_alerts.append(formatted)
        return formatted_alerts

    async def get_dashboard_info(self, dashboard_uid: str) -> dict[str, Any]:
        """Get lightweight dashboard metadata without full panel definitions"""
        result = await self._get(f"/dashboards/uid/{_segment(dashboard_uid)}")

        dashboard = result.get("dashboard", {})
        meta = result.get("meta", {})

        # Get minimal panel info (no queries, no full config)
        panels_minimal = []
        for panel in _iter_panels(dashboard):
            panels_minimal.append(
                {
                    "id": panel.get("id"),
                    "title": panel.get("title"),
                    "type": panel.get("type"),
                    "gridPos": panel.get("gridPos"),
                    "description": (
                        panel.get("description", "")[:100]
                        if panel.get("description")
                        else ""
                    ),  # Truncate long descriptions
                }
            )

        return {
            "uid": dashboard.get("uid"),
            "title": dashboard.get("title"),
            "description": dashboard.get("description"),
            "tags": dashboard.get("tags", []),
            "timezone": dashboard.get("timezone"),
            "version": dashboard.get("version"),
            "folder_id": meta.get("folderId"),
            "folder_title": meta.get("folderTitle"),
            "folder_uid": meta.get("folderUid"),
            "created": meta.get("created"),
            "created_by": meta.get("createdBy"),
            "updated": meta.get("updated"),
            "updated_by": meta.get("updatedBy"),
            "time": dashboard.get("time", {}),
            "refresh": dashboard.get("refresh"),
            "templating": dashboard.get("templating", {}),
            "annotations": dashboard.get("annotations", {}),
            "links": dashboard.get("links", []),
            "panels_summary": {
                "total_count": len(panels_minimal),
                "panels": panels_minimal,
            },
        }

    async def get_dashboard_panel(
        self, dashboard_uid: str, panel_id: int
    ) -> dict[str, Any]:
        """Get full details for a single panel from a dashboard"""
        result = await self._get(f"/dashboards/uid/{_segment(dashboard_uid)}")
        dashboard = result.get("dashboard", {})

        # Find the specific panel
        for panel in _iter_panels(dashboard):
            if panel.get("id") == panel_id:
                return panel

        # GrafanaError is in ANTICIPATED_TOOL_ERRORS, so the tool boundary
        # forwards this message to the caller.
        raise GrafanaError(
            f"Panel with id {panel_id} not found in dashboard {dashboard_uid}"
        )

    async def get_dashboard_panels(self, dashboard_uid: str) -> list[dict[str, Any]]:
        """Get simplified panel information from a dashboard"""
        dashboard = await self.get_dashboard(dashboard_uid)
        panels = []

        for panel in _iter_panels(dashboard):
            simplified = {
                "id": panel.get("id"),
                "title": panel.get("title"),
                "type": panel.get("type"),
                "datasource": panel.get("datasource"),
                "targets": panel.get("targets", []),
                "grid_pos": panel.get("gridPos"),
                "description": panel.get("description"),
            }
            panels.append(simplified)

        return panels

    async def query_prometheus(
        self,
        datasource_uid: str,
        query: str,
        time_from: str | None = None,
        time_to: str | None = None,
        step: str | None = None,
    ) -> dict[str, Any]:
        """Execute a PromQL query against a Prometheus datasource.

        With time_from and step this is a range query ending at time_to (default
        now). Without them it is an instant query evaluated at time_to.
        """
        if bool(time_from) != bool(step):
            raise ValueError(
                "A Prometheus range query needs both time_from and step "
                "(e.g. time_from='now-1h', step='1m'). For an instant query, "
                "omit both and use time_to for the evaluation time."
            )

        now_ns = current_time_ns()
        params = {"query": query}
        if time_from and step:
            path = "query_range"
            params["start"] = to_prometheus_time(time_from, now_ns)
            params["end"] = to_prometheus_time(time_to or "now", now_ns)
            params["step"] = step
        else:
            path = "query"
            if time_to:
                params["time"] = to_prometheus_time(time_to, now_ns)

        # Use the proxy endpoint to query through Grafana
        return await self._get(
            f"/datasources/proxy/uid/{_segment(datasource_uid)}/api/v1/{path}", **params
        )

    async def query_loki(
        self,
        datasource_uid: str,
        query: str,
        time_from: str | None = None,
        time_to: str | None = None,
        limit: int | None = 100,
    ) -> dict[str, Any]:
        """Execute a LogQL query against a Loki datasource"""
        # Build query parameters
        params = {
            "query": query,
            "limit": limit,
        }

        # Add time range if specified (Loki uses nanoseconds)
        now_ns = current_time_ns()
        if time_from:
            params["start"] = to_loki_time(time_from, now_ns)
            if not time_to and is_relative_time(time_from):
                # Loki would end at its own clock, which can be before the start.
                time_to = "now"
        if time_to:
            params["end"] = to_loki_time(time_to, now_ns)

        # Use the proxy endpoint to query through Grafana
        endpoint = (
            f"/datasources/proxy/uid/{_segment(datasource_uid)}/loki/api/v1/query_range"
        )

        result = await self._get(endpoint, **params)
        return result

    async def explore_query(
        self,
        queries: list[dict[str, Any]],
        range_from: str | None = None,
        range_to: str | None = None,
        max_data_points: int | None = None,
        interval_ms: int | None = None,
        additional_options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute a Grafana Explore query via /api/ds/query"""
        if not queries:
            raise ValueError("queries must contain at least one query definition")

        # Grafana reads these two from each query, not from the request.
        defaults: dict[str, Any] = {}
        if max_data_points is not None:
            defaults["maxDataPoints"] = max_data_points
        if interval_ms is not None:
            defaults["intervalMs"] = interval_ms
        payload: dict[str, Any] = {
            "queries": [defaults | query for query in queries],
        }

        if range_from and range_from.strip():
            payload["from"] = range_from.strip()
        if range_to and range_to.strip():
            payload["to"] = range_to.strip()

        if additional_options:
            reject_ambiguous_keys(
                additional_options,
                ("queries", "from", "to", "maxDataPoints", "intervalMs"),
                "additional_options",
            )
            # Avoid letting callers accidentally overwrite core keys
            for key, value in additional_options.items():
                if key in payload or key in ("maxDataPoints", "intervalMs"):
                    raise ValueError(
                        f"additional_options contains reserved key '{key}'"
                    )
                payload[key] = value

        # Without a complete range Grafana queries 1970 or refuses the request.
        if "from" not in payload:
            if "to" in payload:
                raise ValueError("range_to needs range_from (e.g. 'now-1h')")
            payload["from"] = "now-1h"
        payload.setdefault("to", "now")

        await self._check_explore_datasources(queries)
        return await self._post("/ds/query", json_payload=payload)

    async def _check_explore_datasources(self, queries: list[dict[str, Any]]) -> None:
        """Refuse queries to datasources whose query language can write.

        The type comes from Grafana, not from the query, because Grafana ignores
        the type a caller puts in the query.
        """
        references = set().union(*map(datasource_references, queries))
        references -= BUILTIN_DATASOURCE_UIDS
        if not references:
            return

        types: dict[str | int, str] = {}
        for datasource in await self._get_queryable_datasources():
            datasource_type = datasource.get("type") or "unknown"
            for key in ("uid", "id"):
                if datasource.get(key):
                    types[datasource[key]] = datasource_type

        allowed = READ_ONLY_DATASOURCE_TYPES.union(
            self.connection.explore_extra_datasource_types
        )
        for reference in references:
            if reference not in types:
                raise GrafanaError(
                    f"Datasource '{reference}' not found in "
                    f"{self.connection.connection_name}. Use a UID from "
                    "list_datasources."
                )
            if types[reference] not in allowed:
                raise GrafanaError(
                    f"explore_query does not allow datasource '{reference}' of "
                    f"type '{types[reference]}', because its queries could change "
                    "data. If its database user is read-only, the user can add the "
                    "type to explore_extra_datasource_types in connections.yaml."
                )

    async def _get_queryable_datasources(self) -> list[dict[str, Any]]:
        """List datasources, also for users who may query but not list them."""
        try:
            return await self._get("/datasources")
        except PermissionDeniedError:
            settings = await self._get("/frontend/settings")
            return list((settings.get("datasources") or {}).values())

    async def get_current_org(self) -> dict[str, Any]:
        """Get current organization information"""
        return await self._get("/org")

    async def get_current_user(self) -> dict[str, Any]:
        """Get the currently authenticated user profile"""
        return await self._get("/user")

    async def get_user_permissions(self) -> dict[str, Any]:
        """
        Get the current user's permissions.

        Lists the permissions granted to the signed-in user. Returns a map of
        actions to their authorized scopes.

        Note: Requires Grafana 8.0+ with RBAC enabled. May return 404 on older
        versions or instances without fine-grained access control.

        Returns:
            Dict mapping action names to list of authorized scopes.
        """
        return await self._get("/access-control/user/permissions")

    async def list_users(
        self,
        page: int | None = None,
        per_page: int | None = None,
        fields: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """List all users in the current organization"""
        params: dict[str, Any] = {}
        if page is not None:
            params["page"] = page
        if per_page is not None:
            params["perpage"] = per_page

        if params:
            # GET /org/users ignores paging.
            users = (await self._get("/org/users/search", **params))["orgUsers"]
        else:
            users = await self._get("/org/users")
        records = [dict(user) for user in users]

        if fields:
            self._validate_requested_fields(records, fields, USER_FIELDS)
            return [self._filter_fields(record, fields) for record in records]

        return records

    async def list_teams(
        self,
        page: int | None = None,
        per_page: int | None = None,
        fields: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """List all teams in the organization"""
        params: dict[str, Any] = {}
        if page is not None:
            params["page"] = page
        if per_page is not None:
            params["perpage"] = per_page

        result = await self._get("/teams/search", **params)
        teams = result.get("teams", [])
        records = [dict(team) for team in teams]

        if fields:
            self._validate_requested_fields(records, fields, TEAM_FIELDS)
            return [self._filter_fields(record, fields) for record in records]

        return records

    async def get_alert_rule_by_uid(self, alert_uid: str) -> dict[str, Any]:
        """Get detailed information about a specific alert rule"""
        # Grafana's Ruler API exposes rules by namespace/group, so UID lookups
        # need to scan the aggregated payload and match locally.
        rules = await self._get("/ruler/grafana/api/v1/rules")

        for namespace, groups in rules.items():
            for group in groups:
                for rule in group.get("rules", []):
                    grafana_alert = rule.get("grafana_alert", {})
                    rule_uid = grafana_alert.get("uid") or rule.get("uid")
                    if rule_uid == alert_uid:
                        return {
                            **rule,
                            "namespace": namespace,
                            "group": group.get("name"),
                            "group_interval": group.get("interval"),
                        }

        raise GrafanaAPIError(
            404,
            f"Alert rule not found: {alert_uid}",
            self.connection.connection_name,
        )

    # Ruler API endpoints (non-admin)
    async def get_ruler_rules(self) -> dict[str, Any]:
        """
        Get all alert rules from the Ruler API.

        Returns a dict mapping namespace (folder) to list of rule groups.
        Each rule group contains rules and evaluation configuration.

        Returns:
            Dict mapping namespace to rule groups
        """
        return await self._get("/ruler/grafana/api/v1/rules")

    async def get_ruler_namespace_rules(self, namespace: str) -> dict[str, Any]:
        """
        Get all rule groups for a specific namespace (folder).

        Args:
            namespace: UID of the folder

        Returns:
            Dict mapping namespace to list of rule groups
        """
        return await self._get(f"/ruler/grafana/api/v1/rules/{_segment(namespace)}")

    async def get_ruler_group(self, namespace: str, group_name: str) -> dict[str, Any]:
        """
        Get a specific alert rule group from a namespace.

        Args:
            namespace: UID of the folder
            group_name: The rule group name

        Returns:
            Rule group configuration with all rules
        """
        return await self._get(
            f"/ruler/grafana/api/v1/rules/{_segment(namespace)}/{_segment(group_name)}"
        )

    # Prometheus-compatible alerting endpoints (for alert state visibility)
    async def get_prometheus_rules(
        self,
        state: str | None = None,
        rule_name: str | None = None,
    ) -> dict[str, Any]:
        """
        Get all alert rules with their current evaluation state.

        This endpoint returns rules organized by namespace with their current state
        (Normal, Pending, Alerting, NoData, Error). It's the same endpoint used by
        Grafana's Alert List panel.

        Args:
            state: Optional filter by state (e.g., "firing", "pending", "inactive")
            rule_name: Optional filter by the exact, case-sensitive rule name

        Returns:
            Dict with 'status' and 'data' containing groups organized by namespace,
            each rule including its current state, health, and evaluation info.
        """
        params: dict[str, Any] = {}
        if state:
            params["state"] = state
        if rule_name:
            params["rule_name"] = rule_name

        return await self._get("/prometheus/grafana/api/v1/rules", **params)

    async def get_alertmanager_alerts(
        self,
        filter_labels: list[str] | None = None,
        silenced: bool | None = None,
        inhibited: bool | None = None,
        active: bool | None = None,
    ) -> list[dict[str, Any]]:
        """
        Get currently firing alert instances from Alertmanager.

        Returns alerts that have transitioned from Pending to Firing state.
        These are the actual alert instances with their labels and annotations.

        Args:
            filter_labels: Optional label matchers (e.g., ["alertname=HighCPU", "severity=critical"])
            silenced: Include silenced alerts (default: true)
            inhibited: Include inhibited alerts (default: true)
            active: Include active alerts (default: true)

        Returns:
            List of firing alert instances with labels, annotations, startsAt, etc.
        """
        params: dict[str, Any] = {}
        if filter_labels:
            params["filter"] = filter_labels
        if silenced is not None:
            params["silenced"] = str(silenced).lower()
        if inhibited is not None:
            params["inhibited"] = str(inhibited).lower()
        if active is not None:
            params["active"] = str(active).lower()

        return await self._get("/alertmanager/grafana/api/v2/alerts", **params)

    async def get_alert_state_history(
        self,
        rule_uid: str | None = None,
        labels: dict[str, str] | None = None,
        from_time: str | None = None,
        to_time: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """
        Get alert state transition history.

        Returns the history of state changes for alert rules, including
        transitions between Normal, Pending, Alerting, NoData, and Error states.

        Args:
            rule_uid: UID of the rule. Grafana's default state history requires it;
                only the Loki state history does without
            labels: Label matchers. Only the Loki state history applies them;
                Grafana's default one ignores them
            from_time: Start time (ISO 8601 or relative like "now-1h"). Without it,
                everything up to to_time; the Loki state history shortens that to
                its maximum query length, 30 days by default
            to_time: End time (ISO 8601 or relative like "now"). Without it,
                everything up to the newest entry
            limit: Maximum number of history entries to return, keeping the newest.
                Grafana's default state history returns at most 100; the Loki one
                1000 by default and at most 5000

        Returns:
            Dict containing state history entries with timestamps and state transitions.
        """
        params: dict[str, Any] = {}
        if rule_uid:
            params["ruleUID"] = rule_uid
        if labels:
            # Convert labels dict to query format
            for key, value in labels.items():
                params[f"labels_{key}"] = value
        # Always a full range: without one, the Loki state history searches 1970.
        # It ends a minute ahead, so that a slow clock here hides no new entries.
        # Not more: Grafana shortens a long range for Loki from the start.
        params |= to_unix_range(from_time, to_time or "now+1m", current_time_ns(), "s")
        if limit is not None:
            if limit < 1:
                raise ValueError("limit must be at least 1")
            params["limit"] = limit

        history = await self._get("/v1/rules/history", **params)
        return _normalize_history(history, limit)

    async def list_provisioned_alert_rules(self) -> list[dict[str, Any]]:
        """
        Fetch all alert rules from the provisioning API.

        Uses the documented read-only endpoint GET /api/v1/provisioning/alert-rules
        to return the ProvisionedAlertRules payload without any mutation.
        """
        return await self._get("/v1/provisioning/alert-rules")

    async def get_provisioned_alert_rule(self, alert_uid: str) -> dict[str, Any]:
        """
        Get a specific alert rule by UID from the provisioning API.

        Args:
            alert_uid: UID of the alert rule

        Returns:
            Alert rule configuration
        """
        return await self._get(f"/v1/provisioning/alert-rules/{_segment(alert_uid)}")

    async def export_alert_rule(self, alert_uid: str) -> dict[str, Any]:
        """
        Export a specific alert rule in provisioning format.

        Args:
            alert_uid: UID of the alert rule to export

        Returns:
            Alert rule in provisioning format, as JSON
        """
        return await self._get(
            f"/v1/provisioning/alert-rules/{_segment(alert_uid)}/export",
            format="json",  # YAML otherwise
        )

    async def export_all_alert_rules(self) -> dict[str, Any]:
        """
        Export all alert rules in provisioning format.

        Returns:
            All alert rules in provisioning format, as JSON
        """
        return await self._get("/v1/provisioning/alert-rules/export", format="json")

    async def get_rule_group(self, folder_uid: str, group: str) -> dict[str, Any]:
        """
        Get a specific alert rule group.

        Args:
            folder_uid: UID of the folder
            group: Name of the rule group

        Returns:
            Rule group configuration
        """
        return await self._get(
            f"/v1/provisioning/folder/{_segment(folder_uid)}/rule-groups/{_segment(group)}"
        )

    async def export_rule_group(self, folder_uid: str, group: str) -> dict[str, Any]:
        """
        Export a specific rule group in provisioning format.

        Args:
            folder_uid: UID of the folder
            group: Name of the rule group

        Returns:
            Rule group in provisioning format, as JSON
        """
        return await self._get(
            f"/v1/provisioning/folder/{_segment(folder_uid)}/rule-groups/{_segment(group)}/export",
            format="json",
        )

    # Alert Rule Write Operations
    async def create_alert_rule(
        self,
        rule: dict[str, Any],
        disable_provenance: bool = True,
    ) -> dict[str, Any]:
        """
        Create a new alert rule.

        Args:
            rule: Alert rule configuration (requires: title, ruleGroup, folderUID,
                  condition, data, noDataState, execErrState)
            disable_provenance: Send `X-Disable-Provenance: true` so Grafana keeps
                the alert editable in the UI when the rule group's provenance allows it.
                Defaults to True; set to False to keep Grafana's provisioned behavior.

        Returns:
            Created alert rule with UID
        """
        return await self._post(
            "/v1/provisioning/alert-rules",
            json_payload=rule,
            disable_provenance=disable_provenance,
        )

    async def update_alert_rule(
        self,
        alert_uid: str,
        rule: dict[str, Any],
        disable_provenance: bool = True,
    ) -> dict[str, Any]:
        """
        Update an existing alert rule.

        Args:
            alert_uid: UID of the alert rule to update
            rule: Updated alert rule configuration
            disable_provenance: Send `X-Disable-Provenance: true` so Grafana keeps
                the alert editable in the UI. Defaults to True; set to False to keep
                Grafana's provisioned behavior.

        Returns:
            Updated alert rule
        """
        return await self._put(
            f"/v1/provisioning/alert-rules/{_segment(alert_uid)}",
            json_payload=rule,
            disable_provenance=disable_provenance,
        )

    async def delete_alert_rule(
        self,
        alert_uid: str,
        disable_provenance: bool = True,
    ) -> dict[str, Any]:
        """
        Delete an alert rule.

        Args:
            alert_uid: UID of the alert rule to delete
            disable_provenance: Send `X-Disable-Provenance: true` so Grafana keeps
                related provisioning resources editable in the UI. Defaults to True;
                set to False to keep Grafana's provisioned behavior.

        Returns:
            Empty dict on success
        """
        return await self._delete(
            f"/v1/provisioning/alert-rules/{_segment(alert_uid)}",
            disable_provenance=disable_provenance,
        )

    async def update_rule_group_interval(
        self,
        folder_uid: str,
        group: str,
        config: dict[str, Any],
        disable_provenance: bool = True,
    ) -> dict[str, Any]:
        """
        Update a rule group's configuration (interval, rules).

        Args:
            folder_uid: UID of the folder
            group: Name of the rule group
            config: Rule group configuration (folderUid, interval, rules, title)
            disable_provenance: Send `X-Disable-Provenance: true` so Grafana keeps
                the rule group and its alerts editable in the UI. Defaults to True;
                set to False to keep Grafana's provisioned behavior.

        Returns:
            Updated rule group
        """
        return await self._put(
            f"/v1/provisioning/folder/{_segment(folder_uid)}/rule-groups/{_segment(group)}",
            json_payload=config,
            disable_provenance=disable_provenance,
        )

    # Contact Points
    async def list_contact_points(self) -> list[dict[str, Any]]:
        """
        Get all contact points.

        Returns:
            List of contact point configurations
        """
        return await self._get("/v1/provisioning/contact-points")

    # Contact Point Write Operations
    async def create_contact_point(
        self,
        contact_point: dict[str, Any],
        disable_provenance: bool = True,
    ) -> dict[str, Any]:
        """
        Create a new contact point.

        Args:
            contact_point: Contact point configuration (requires: name, type, settings)
            disable_provenance: Send `X-Disable-Provenance: true` so Grafana keeps
                the contact point editable in the UI. Defaults to True; set to False
                to keep Grafana's provisioned behavior.

        Returns:
            Created contact point with UID
        """
        return await self._post(
            "/v1/provisioning/contact-points",
            json_payload=contact_point,
            disable_provenance=disable_provenance,
        )

    async def update_contact_point(
        self,
        uid: str,
        contact_point: dict[str, Any],
        disable_provenance: bool = True,
    ) -> dict[str, Any]:
        """
        Update an existing contact point.

        Args:
            uid: UID of the contact point to update
            contact_point: Updated contact point configuration
            disable_provenance: Send `X-Disable-Provenance: true` so Grafana keeps
                the contact point editable in the UI. Defaults to True; set to False
                to keep Grafana's provisioned behavior.

        Returns:
            Updated contact point
        """
        return await self._put(
            f"/v1/provisioning/contact-points/{_segment(uid)}",
            json_payload=contact_point,
            disable_provenance=disable_provenance,
        )

    async def delete_contact_point(
        self,
        uid: str,
        disable_provenance: bool = True,
    ) -> dict[str, Any]:
        """
        Delete a contact point.

        Args:
            uid: UID of the contact point to delete
            disable_provenance: Send `X-Disable-Provenance: true` so Grafana keeps
                related provisioning resources editable in the UI. Defaults to True;
                set to False to keep Grafana's provisioned behavior.

        Returns:
            Empty dict on success
        """
        return await self._delete(
            f"/v1/provisioning/contact-points/{_segment(uid)}",
            disable_provenance=disable_provenance,
        )

    # Notification Policies
    async def get_notification_policies(self) -> dict[str, Any]:
        """
        Get the notification policy tree.

        Returns:
            Notification policy tree configuration
        """
        return await self._get("/v1/provisioning/policies")

    # Notification Policy Write Operations
    async def set_notification_policies(
        self,
        policies: dict[str, Any],
        disable_provenance: bool = True,
    ) -> dict[str, Any]:
        """
        Set the notification policy tree.

        Args:
            policies: Notification policy tree configuration (Route object)
            disable_provenance: Send `X-Disable-Provenance: true` so Grafana keeps
                the policy tree editable in the UI. Defaults to True; set to False
                to keep Grafana's provisioned behavior.

        Returns:
            Updated notification policies
        """
        return await self._put(
            "/v1/provisioning/policies",
            json_payload=policies,
            disable_provenance=disable_provenance,
        )

    async def delete_notification_policies(
        self,
        disable_provenance: bool = True,
    ) -> dict[str, Any]:
        """
        Clear the notification policy tree (reset to defaults).

        Args:
            disable_provenance: Send `X-Disable-Provenance: true` so Grafana keeps
                the policy tree editable in the UI. Defaults to True; set to False
                to keep Grafana's provisioned behavior.

        Returns:
            Empty dict on success
        """
        return await self._delete(
            "/v1/provisioning/policies",
            disable_provenance=disable_provenance,
        )

    # Notification Templates
    async def list_notification_templates(self) -> list[dict[str, Any]]:
        """
        Get all notification templates.

        Returns:
            List of notification template configurations
        """
        # Grafana answers null when there are none.
        return await self._get("/v1/provisioning/templates") or []

    async def get_notification_template(self, name: str) -> dict[str, Any]:
        """
        Get a specific notification template by name.

        Args:
            name: Name of the template

        Returns:
            Notification template configuration
        """
        return await self._get(f"/v1/provisioning/templates/{_segment(name)}")

    # Notification Template Write Operations
    async def set_notification_template(
        self,
        name: str,
        template: dict[str, Any],
        disable_provenance: bool = True,
    ) -> dict[str, Any]:
        """
        Create or update a notification template.

        Args:
            name: Name of the template
            template: Template configuration (requires: template field with content)
            disable_provenance: Send `X-Disable-Provenance: true` so Grafana keeps
                the template editable in the UI. Defaults to True; set to False to
                keep Grafana's provisioned behavior.

        Returns:
            Created/updated template
        """
        return await self._put(
            f"/v1/provisioning/templates/{_segment(name)}",
            json_payload=template,
            disable_provenance=disable_provenance,
        )

    async def delete_notification_template(
        self,
        name: str,
        disable_provenance: bool = True,
    ) -> dict[str, Any]:
        """
        Delete a notification template.

        Args:
            name: Name of the template to delete
            disable_provenance: Send `X-Disable-Provenance: true` so Grafana keeps
                related provisioning resources editable in the UI. Defaults to True;
                set to False to keep Grafana's provisioned behavior.

        Returns:
            Empty dict on success
        """
        return await self._delete(
            f"/v1/provisioning/templates/{_segment(name)}",
            disable_provenance=disable_provenance,
        )

    # Mute Timings
    async def list_mute_timings(self) -> list[dict[str, Any]]:
        """
        Get all mute timings.

        Returns:
            List of mute timing configurations
        """
        return await self._get("/v1/provisioning/mute-timings")

    async def get_mute_timing(self, name: str) -> dict[str, Any]:
        """
        Get a specific mute timing by name.

        Args:
            name: Name of the mute timing

        Returns:
            Mute timing configuration
        """
        return await self._get(f"/v1/provisioning/mute-timings/{_segment(name)}")

    # Mute Timing Write Operations
    async def create_mute_timing(
        self,
        mute_timing: dict[str, Any],
        disable_provenance: bool = True,
    ) -> dict[str, Any]:
        """
        Create a new mute timing.

        Args:
            mute_timing: Mute timing configuration (requires: name, time_intervals)
            disable_provenance: Send `X-Disable-Provenance: true` so Grafana keeps
                the mute timing editable in the UI. Defaults to True; set to False
                to keep Grafana's provisioned behavior.

        Returns:
            Created mute timing
        """
        return await self._post(
            "/v1/provisioning/mute-timings",
            json_payload=mute_timing,
            disable_provenance=disable_provenance,
        )

    async def update_mute_timing(
        self,
        name: str,
        mute_timing: dict[str, Any],
        disable_provenance: bool = True,
    ) -> dict[str, Any]:
        """
        Update an existing mute timing.

        Args:
            name: Name of the mute timing to update
            mute_timing: Updated mute timing configuration
            disable_provenance: Send `X-Disable-Provenance: true` so Grafana keeps
                the mute timing editable in the UI. Defaults to True; set to False
                to keep Grafana's provisioned behavior.

        Returns:
            Updated mute timing
        """
        return await self._put(
            f"/v1/provisioning/mute-timings/{_segment(name)}",
            json_payload=mute_timing,
            disable_provenance=disable_provenance,
        )

    async def delete_mute_timing(
        self,
        name: str,
        disable_provenance: bool = True,
    ) -> dict[str, Any]:
        """
        Delete a mute timing.

        Args:
            name: Name of the mute timing to delete
            disable_provenance: Send `X-Disable-Provenance: true` so Grafana keeps
                related provisioning resources editable in the UI. Defaults to True;
                set to False to keep Grafana's provisioned behavior.

        Returns:
            Empty dict on success
        """
        return await self._delete(
            f"/v1/provisioning/mute-timings/{_segment(name)}",
            disable_provenance=disable_provenance,
        )

    async def list_folder_dashboards(
        self,
        folder_uid: str,
        limit: int | None = None,
        page: int | None = None,
        fields: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """List all dashboards in a specific folder"""
        params: dict[str, Any] = {
            "type": "dash-db",
            "folderUIDs": folder_uid,
        }

        if limit is not None:
            params["limit"] = limit
        if page is not None:
            params["page"] = page

        results = await self._get("/search", **params)
        records = [dict(dashboard) for dashboard in results]

        if fields:
            self._validate_requested_fields(records, fields, SEARCH_DASHBOARD_FIELDS)
            return [self._filter_fields(record, fields) for record in records]

        return records

    async def list_annotations(
        self,
        time_from: str | None = None,
        time_to: str | None = None,
        dashboard_id: int | None = None,
        tags: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """List annotations for a time range"""
        params: dict[str, Any] = {}
        params |= to_unix_range(time_from, time_to, current_time_ns(), "ms")
        if dashboard_id is not None:
            params["dashboardId"] = dashboard_id
        if tags:
            params["tags"] = tags

        annotations = await self._get("/annotations", **params)

        formatted_annotations = []
        for ann in annotations:
            formatted = {
                "id": ann.get("id"),
                "dashboard_id": ann.get("dashboardId"),
                "dashboard_uid": ann.get("dashboardUID"),
                "panel_id": ann.get("panelId"),
                "time": ann.get("time"),
                "time_end": ann.get("timeEnd"),
                "text": ann.get("text"),
                "tags": ann.get("tags", []),
                "created": ann.get("created"),
                "updated": ann.get("updated"),
            }
            formatted_annotations.append(formatted)

        return formatted_annotations

    async def get_dashboard_versions(self, dashboard_uid: str) -> list[dict[str, Any]]:
        """Get version history of a dashboard"""
        history = await self._get(f"/dashboards/uid/{_segment(dashboard_uid)}/versions")
        # Grafana 11 wraps the list in an object; earlier versions return it bare.
        versions = history["versions"] if isinstance(history, dict) else history

        formatted_versions = []
        for version in versions:
            formatted = {
                "id": version.get("id"),
                "version": version.get("version"),
                "created": version.get("created"),
                "created_by": version.get("createdBy"),
                "message": version.get("message"),
            }
            formatted_versions.append(formatted)

        return formatted_versions
