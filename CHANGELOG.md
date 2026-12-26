# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project aims to follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.6.0] - 2026-12-26

The supported version is now Grafana 11.6.16. End-to-end tests run every tool of
both commands against it, and these fixes come from them.

### Changed

- `list_folders` includes nested folders and returns `parent_uid`. It no longer
  returns `can_admin`, `can_edit`, `can_save`, `created` and `updated`, which were
  always false or empty.
- `list_alerts` with an unknown `folder_uid` is an error instead of an empty list,
  as it already was with legacy alerting. A folder title is no longer accepted.
- `explore_query` without a time range covers the last hour. It queried 1970.
  `range_to` without `range_from` is refused, and so are `maxDataPoints` and
  `intervalMs` in `additional_options`, where they had no effect.
- `get_alert_state_history` refuses a `limit` below 1.
- `get_datasource_health` returns a failed health check as its result instead of
  as an error, and reports unknown and unsupported datasources on Grafana 11.

### Fixed

- `get_dashboard_versions` works on Grafana 11. It always failed.
- `export_alert_rule`, `export_rule_group` and `export_all_alert_rules` work. They
  always failed, because Grafana answered with YAML.
- `list_folder_dashboards` returns only the dashboards of the folder. It returned
  those of every folder.
- `list_alerts` with a `folder_uid` leaves out the alerts of other folders with the
  same title, and fills in `no_data_state` and `exec_err_state`.
- `list_annotations` and `get_alert_state_history` apply relative times, RFC3339
  and a range with only one end. They ignored all of these without an error. An
  invalid time is now an error.
- `get_alert_state_history` applies `limit` and returns correct timestamps.
  Grafana's default state history still returns at most 100 entries.
- `get_alert_state_history` without a time range finds the entries of a state
  history kept in Loki. It returned none.
- `list_users` applies `page` and `per_page`.
- `explore_query` passes on `max_data_points` and `interval_ms`. Loki uses only
  `interval_ms`.
- Errors for missing permissions include Grafana's explanation. For a provisioned
  resource, they say that `editable_in_ui=false` is needed.
- `list_notification_templates` returns an empty list instead of null.
- `list_annotations` returns `dashboard_uid`.
- The README and tool descriptions match what Grafana does, including the names of
  nine write tool parameters.

## [0.5.1] - 2026-12-26

### Fixed

- `list_alerts` applies `folder_uid` on Grafana servers with legacy alerting. It
  returned the alerts of every folder. An unknown folder is now an error there.
- `query_loki` with a relative `time_from` and no `time_to` ends at the same
  clock it starts from. Short ranges could fail when the clocks of this computer
  and the Loki server differ.
- `query_prometheus` and `query_loki` ignore spaces around absolute timestamps.

## [0.5.0] - 2026-12-26

### Security

- UIDs and names are encoded before they go into a request path, in both
  commands. A value such as `../../../admin/settings#` could send the request to
  another Grafana endpoint, including with the write tools. A UID or name is
  now taken literally: a value the caller already percent-encoded, for example
  `a%20b`, is encoded again and addresses a group literally named `a%20b`.

### Fixed

- `query_prometheus` range queries work. They sent `from`/`to` instead of
  `start`/`end`, which Prometheus rejects. Instant queries now honour `time_to`.
- `query_prometheus` and `query_loki` convert relative times such as `now-1h`
  to timestamps, which neither API does itself.
- `list_alerts` reports authentication, permission, server and connection
  errors instead of returning an empty list. It uses the legacy alert API only
  when the unified one returns 404.
- `get_dashboard_info`, `get_dashboard_panels` and `get_dashboard_panel` include
  panels inside collapsed rows.

### Changed

- `query_prometheus` needs `time_from` and `step` together. Giving only
  `time_from` used to ignore it and run an instant query.
- `explore_query` refuses datasource types whose queries can change data, such
  as SQL databases, and server-side SQL expressions, in both commands. Each
  query must name its datasource by UID or numeric ID; if it carries both, both
  must be allowed, because Grafana before 9.4 follows the ID.

### Added

- `explore_extra_datasource_types` in `connections.yaml` allows further
  datasource types in `explore_query`.

## [0.4.2] - 2026-12-10

### Added

- Python 3.15 is supported and tested in CI.

### Changed

- The lockfile moves to pydantic 2.14.4, pydantic-core 2.50.5, rpds-py 2026.9.1,
  cffi 2.1.1 and pyyaml 6.0.4, which ship Python 3.15
  wheels.

## [0.4.1] - 2026-09-25

### Fixed

- Tool failures report their reason again under mcp 2.1 and later. The SDK
  now reports any exception other than `ToolError` as the generic
  `Error executing tool <name>`, which hid unknown connection names, HTTP
  errors from Grafana, and unreachable hosts. Anticipated failures
  (`GrafanaError`, `ValueError`, `OSError`) are now re-raised as `ToolError`
  at the tool boundary; other exceptions keep the SDK's crash handling.
  The dev lockfile now resolves mcp 2.2.0 so the test suite exercises it.

### Changed

- Narrowed the SDK dependency from `mcp>=2.0.0,<3` to `mcp>=2.2.0,<2.3`.
  Fresh installs ignore `uv.lock` and resolve the newest version allowed, so
  mcp 2.1.0 reached users untested and hid tool error messages. The cap now
  admits only the minor the test suite runs against; raise it deliberately
  after testing the next one.
- Dev tooling: upgraded ruff to 0.16 and adopted its widened implicit default
  rule set (UP, I, BLE, SIM, DTZ, ... on top of the old E4/E7/E9/F). The dev
  extra now pins `ruff>=0.16,<0.17` so a routine relock cannot change the
  implicit rule set silently; bumping the cap is a deliberate change. Two
  documented opt-outs in `[tool.ruff.lint] ignore`: `BLE001` (broad
  `except Exception` at MCP tool boundaries is the documented design — the
  framework converts propagated exceptions to error responses) and `TRY004`
  (raised exception types are observable API behavior, out of scope for
  linting). Also removed the unused `black` dev dependency (it was enforced
  nowhere and the tree was not black-clean).
- Code modernized to satisfy the new defaults, with no behavior change:
  PEP 585/604 annotations (`Dict[...]`→`dict[...]`, `Optional[X]`→`X | None`),
  import sorting, removal of stray shebangs from package modules that are only
  run via console-script entry points, and the panel-not-found error in
  `get_dashboard_panel` now raises `GrafanaError` instead of bare `Exception`
  with an identical message (the MCP framework serializes only `str(e)`, so
  client-visible output is unchanged). Verified: `tools/list` output for both
  entrypoints is byte-identical to the previous commit (29 and 57 tools,
  including all input/output schemas).

## [0.4.0] - 2026-08-03

### Changed

- Ported the server to the MCP Python SDK 2.x API: `mcp.server.fastmcp.FastMCP` is replaced by `mcp.server.mcpserver.MCPServer` at every import site (`server.py`, all six `tools/*.py` registration modules, and the two test modules that build a server in-process). SDK 2.0.0 removed `mcp.server.fastmcp` with no compatibility shim, so this is the change that unblocks running on 2.x.
- Raised the SDK dependency from `mcp>=1.10.0,<2` to `mcp>=2.0.0,<3`. The `<3` cap is deliberate: 2.0.0 broke installs by deleting the module this server imported, and the cap keeps the next major SDK rewrite from doing the same thing silently.
- `serverInfo.version` now reports this package's own version (read from `importlib.metadata` via `mcp_read_only_grafana.__version__`) instead of the MCP SDK version. Under 1.x, FastMCP defaulted this field to the SDK's version (the released 0.3.1 wheel reported `1.29.0`, since its `mcp>=1.10.0,<2` pin resolved to the newest 1.x), which misreported the server; SDK 2 defaults it to an empty string, so the real version is now passed explicitly.
- Test-only adjustment required by the SDK API change: `ToolManager.call_tool()` takes the request `Context` as a required positional argument in 2.x (it was optional in 1.x), so the test helpers that call it directly now build the context the same way `MCPServer.call_tool` does (`Context(mcp_server=..., subscriptions=...)`). This affects three tests in `tests/test_alert_provenance.py` and the shared helper in `tests/test_connections_reload.py`. Tool behaviour and assertions are unchanged.
- No change to the exposed tool surface: both entrypoints (`mcp-read-only-grafana`, 29 tools; `mcp-grafana-write`, 57 tools) emit a `tools/list` response byte-identical to the 1.x output, including every input and output schema.

## [0.3.1] - 2026-08-03

### Fixed

- Constrained the MCP Python SDK dependency to `mcp>=1.10.0,<2`. The SDK's 2.0.0 release (2026-07-28) removed `mcp.server.fastmcp`, which this server imports, so any fresh install resolving to 2.x crashed on startup with `ModuleNotFoundError: No module named 'mcp.server.fastmcp'` and the server never connected. The previous floor of `>=1.0.0` was also wrong in the other direction: `mcp.server.fastmcp` only appeared in 1.2.0, and FastMCP only emits `outputSchema` / structured content from 1.10.0, so older 1.x resolves either crashed identically or started with the tools' declared output schemas silently missing. The committed `uv.lock` pinned the SDK at 1.27.0, so `uv sync` and local development were unaffected; the break reached only installs that resolve fresh from PyPI. CI would have caught it — the `package-smoke` job builds the wheel and resolves it from the index, bypassing the lock — but no run happened on `main` between the SDK 2.0.0 release and this change. The cap stays until the server is ported to the 2.x API.

## [0.3.0] - 2026-06-05

### Changed

- Alerting provisioning writes now disable Grafana provenance by default for contact points, notification policies, notification templates, mute timings, alert-rule deletes, and other `/api/v1/provisioning/...` write paths so resources remain editable in the UI.
- Write-capable alerting provisioning tools now expose `editable_in_ui` consistently across provisioning creates, updates, and deletes, allowing callers to opt into Grafana's provisioned behavior when needed.

## [0.2.2] - 2026-04-22

### Changed

- Alert provisioning tools now keep alert rules and rule groups editable in the Grafana UI by default.
- Write-capable alert tools now expose an `editable_in_ui` MCP parameter so callers can opt out of that behavior without dealing with Grafana's raw provenance-header semantics.

## [0.2.1] - 2026-04-22

### Fixed

- Reloaded connections now keep serving the last successful configuration when a config edit is invalid instead of partially mutating reused connectors.
- Reused connectors now clear stale auth state when switching between API key and session-based authentication.
- Retired connectors from replaced or removed connections are now closed after subsequent successful reloads instead of accumulating for the lifetime of the process.

### Changed

- Clarified across maintainer docs that the live packaged runtime config lives at `~/.config/lukleh/mcp-read-only-grafana/connections.yaml`, while `connections.yaml.sample` in the repo is only a sample/source file.
- Removed the hardcoded `grafana-ha` integration-test fixture name and now default to `grafana` with `GRAFANA_TEST_CONNECTION_NAME` as an override.

## [0.2.0] - 2026-04-09

### Added

- Added `mcp-grafana-write` as a separate public command for write-capable Grafana operations while keeping `mcp-read-only-grafana` as the default read-only entrypoint.

### Changed

- This release changes the public CLI flow for write-capable usage.
- Removed the `--allow-writes` and legacy `--allow-admin` flags in favor of command-based mode selection.
- Reworded package metadata and user docs around a read-only default plus a separate write-capable command from the same package.

## [0.1.6] - 2026-04-09

### Added

- Added `save_dashboard` as a write-capable MCP tool for creating or updating Grafana dashboards from raw dashboard JSON.
- Dashboard saves now sync against the live Grafana dashboard revision by UID, reusing the current dashboard `id` and `version` while preserving the existing folder unless explicitly overridden.

### Changed

- Renamed the public write-enablement flag from `--allow-admin` to `--allow-writes`.
- Kept `--allow-admin` as a legacy alias for compatibility while shifting docs and release smoke tests to `--allow-writes`.

## [0.1.5] - 2026-04-03

### Added

- Added `ty` as a supported development check for the packaged `src/` tree.
- Added a repo-specific `AGENTS.md` contributor guide covering layout, commands, admin-mode guardrails, and security expectations.

### Changed

- Tightened dashboard search and folder-list parameter typing in the Grafana connector to keep the `src/` package clean under static analysis.
- Reworked `RELEASING.md` into an evergreen release checklist with explicit validation, tagging, and publish steps.

## [0.1.4] - 2026-04-01

### Changed

- Marked `session_token` as a deprecated fallback across the README, sample config, generated bootstrap config, and JSON schema, and now recommend `api_key` / service-account tokens as the primary auth path.
- Clarified README examples to prefer `uvx mcp-read-only-grafana@latest` in user-facing install and MCP client setup docs.

## [0.1.3] - 2026-04-01

### Added

- Support for storing Grafana `session_token` and `api_key` credentials directly in `connections.yaml`, matching the MCP-owned connection model used by the SQL server.
- Coverage for YAML-backed credentials, environment overrides, and state-file precedence in config/runtime tests.

### Changed

- Configuration validation, sample config, schema, and server-generated bootstrap files now document and surface YAML-provided credentials.

## [0.1.2] - 2026-04-01

### Fixed

- `get_current_user` now returns a structured `unavailable` result for API-key auth instead of surfacing Grafana's raw `404` response.
- `get_datasource_health` now returns structured `unsupported` or `not_found` results when a datasource plugin does not implement the Grafana health endpoint.

## [0.1.1] - 2026-03-29

### Added

- Root CLI subcommands for `mcp-read-only-grafana validate-config` and `mcp-read-only-grafana test-connection`.

### Changed

- Standardized maintainer and smoke-test paths on the single public root command.

## [0.1.0] - 2026-03-29

### Added

- Initial PyPI release for `uvx mcp-read-only-grafana`.
- Canonical `src/mcp_read_only_grafana` package layout and metadata-backed `__version__`.
- Package-native bootstrap commands for `--write-sample-config`, `--overwrite`, and `--print-paths`.
- Optional admin mode with `--allow-admin` for provisioning endpoints.
- Trusted PyPI publishing with a gated GitHub Actions release workflow and manual `pypi` approval.

### Fixed

- Packaged bootstrap now writes both `connections.yaml` and `connections.schema.json` for editor schema support.
