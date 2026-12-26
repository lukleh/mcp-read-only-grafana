# MCP Read-Only Grafana Server

[![Tests](https://github.com/lukleh/mcp-read-only-grafana/actions/workflows/test.yml/badge.svg)](https://github.com/lukleh/mcp-read-only-grafana/actions/workflows/test.yml)

An MCP (Model Context Protocol) server for one or more Grafana instances. The package has two commands:

- `mcp-read-only-grafana` reads dashboards, folders, datasources, alerts, annotations, users and
  teams, and runs datasource queries. It cannot change Grafana.
- `mcp-grafana-write` has the same tools plus tools that save dashboards, create folders, and create, change and
  **delete** alerting resources. Add it only when you need that.

Tested with Grafana 11.6.16. Other versions may work.

## Quick start

You need [uv](https://github.com/astral-sh/uv) and a Grafana service-account token (**Administration
-> Service Accounts**) with only the permissions you need.

1. Write a sample config to `~/.config/lukleh/mcp-read-only-grafana/connections.yaml`:

   ```bash
   uvx mcp-read-only-grafana@latest --write-sample-config
   ```

   `@latest` matters: without it, `uvx` can keep running an old cached release.

2. Edit the file. Its comments and the `connections.schema.json` next to it describe every setting.
   The token goes in `api_key`, or in the environment as `GRAFANA_API_KEY_<CONNECTION_NAME>`
   (upper case, hyphens become underscores). `GRAFANA_TIMEOUT_<CONNECTION_NAME>` overrides the timeout.

3. Check it:

   ```bash
   uvx mcp-read-only-grafana@latest test-connection
   ```

4. Add the server to your MCP client and restart the client:

   ```bash
   claude mcp add mcp-read-only-grafana --scope user -- uvx mcp-read-only-grafana@latest
   ```

   ```bash
   codex mcp add mcp-read-only-grafana -- uvx mcp-read-only-grafana@latest
   ```

   For the write command, use `uvx --from mcp-read-only-grafana@latest mcp-grafana-write`.

`uvx mcp-read-only-grafana@latest --help` lists the other options.

## Datasource queries

`explore_query` sends an HTTP POST, because Grafana offers no other way. Grafana passes the query to
the datasource unchanged, so a SQL datasource would run any statement its database user may run. The
tool therefore looks up the datasource type in Grafana and refuses types whose queries can change
data, including PostgreSQL, MySQL, SQL Server and InfluxDB, and any type it does not know.

If a datasource uses a read-only database user, you can allow its type (see `list_datasources`) for
that connection:

```yaml
- connection_name: production_grafana
  url: https://grafana.example.com
  explore_extra_datasource_types: [grafana-postgresql-datasource]
```

## Session cookies (deprecated)

A browser cookie (`grafana_session` or `grafana_sess`) works in place of a token, as `session_token` or
`GRAFANA_SESSION_<CONNECTION_NAME>`. A token wins if both are set.

Grafana replaces the cookie every 10 minutes. The server saves the new one in
`~/.local/state/lukleh/mcp-read-only-grafana/session_tokens.json`, and that file overrides the
environment and `connections.yaml`. To use a new cookie of your own, remove the saved one first.

## Grafana behaviour worth knowing

- Alerting resources written with `editable_in_ui: false` can only be changed or deleted with
  `editable_in_ui: false` as well. The default `true` does not unlock them. The exceptions are
  `update_rule_group`, where `true` unlocks the rules, and `delete_contact_point`, which ignores it.
- Deleting an alerting resource that does not exist also reports success.
- `search_dashboards` returns at most 1000 results per page by default, and 5000 at most.
- Grafana's default alert state history returns at most 100 entries. A narrower time range can reach
  older ones.

## Development

```bash
uv sync --extra dev
uv run pytest -q
```

[AGENTS.md](AGENTS.md) describes the test suites and their configuration, and
[RELEASING.md](RELEASING.md) the releases.

## License

MIT
