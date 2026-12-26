# MCP Read-Only Grafana Server

[![Tests](https://github.com/lukleh/mcp-read-only-grafana/actions/workflows/test.yml/badge.svg)](https://github.com/lukleh/mcp-read-only-grafana/actions/workflows/test.yml)

Lets an AI assistant such as Claude Code or Codex explore your Grafana: find dashboards, run the queries
behind them, and look into alerts. It is an MCP (Model Context Protocol) server for one or more Grafana
instances.

Ask, for example:

- "Find the dashboard for the checkout service and explain its panels."
- "Which alerts are firing, and since when?"
- "Show the error logs from Loki around the last deployment."

Large dashboards are not a problem: the assistant can read an overview first and then single panels.

The package has two commands:

- `mcp-read-only-grafana` reads dashboards, folders, datasources, alerts, annotations, users and
  teams, and runs Prometheus, Loki and other datasource queries. It cannot change Grafana.
- `mcp-grafana-write` has the same tools plus tools that save dashboards, create folders, and
  create, change and **delete** alerting resources. It is also needed to read contact points,
  notification policies, mute timings and templates. Add it only when you need one of these.

Tested with Grafana 11.6. Other versions may work.

## Quick start

You need [uv](https://github.com/astral-sh/uv) and a Grafana service-account token (**Administration
-> Users and access -> Service accounts**) with only the permissions you need. To read, the Viewer
role is enough, except for users, teams and the version history of dashboards.

1. Write a sample config to `~/.config/lukleh/mcp-read-only-grafana/connections.yaml`:

   ```bash
   uvx mcp-read-only-grafana@latest --write-sample-config
   ```

   `@latest` matters: without it, `uvx` can keep running an old cached release.

2. Edit the file. Remove the example connections you do not use, because one without a token or cookie
   stops the server from starting. The comments and the `connections.schema.json` next to the file
   describe every setting. The token goes in `api_key`, or in the environment as
   `GRAFANA_API_KEY_<CONNECTION_NAME>` (upper case, hyphens become underscores). Keep the file out of
   version control if it holds a token.

3. Check the config and that Grafana can be reached:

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
   If the token is in the environment, pass it on with `-e NAME=value` (Claude Code) or
   `--env NAME=value` (Codex) before the `--`.

5. Ask the client to list your dashboards. Step 3 can pass with a wrong token; this cannot.

`uvx mcp-read-only-grafana@latest --help` lists the other options.

## Datasource queries

`explore_query` sends an HTTP POST, because Grafana offers no other way. Grafana passes the query to
the datasource unchanged, so a SQL datasource would run any statement its database user may run. The
tool therefore looks up the datasource type in Grafana and refuses types whose queries can change
data, including PostgreSQL, MySQL, SQL Server and InfluxDB, and any type it does not know.

If every datasource of a type uses a read-only database user, you can allow that type (see
`list_datasources`) for the connection:

```yaml
- connection_name: production_grafana
  url: https://grafana.example.com
  explore_extra_datasource_types: [grafana-postgresql-datasource]
```

SQL expressions stay refused, because some Grafana versions let them run commands on the Grafana host.

## Session cookies (deprecated)

The browser cookie `grafana_session` works in place of a token, as `session_token` or
`GRAFANA_SESSION_<CONNECTION_NAME>`.

Grafana replaces the cookie every 10 minutes. The server saves the new one in
`~/.local/state/lukleh/mcp-read-only-grafana/session_tokens.json`, and that file overrides the
environment and `connections.yaml`. To use a new cookie of your own, remove the saved one first.

## Grafana behaviour worth knowing

- `search_dashboards` returns at most 1000 results per page by default, and 5000 at most.
- Grafana's default alert state history returns at most 100 entries. A narrower time range can reach
  older ones.

## Development

```bash
uv sync --extra dev
uv run pytest -q
```

[AGENTS.md](https://github.com/lukleh/mcp-read-only-grafana/blob/main/AGENTS.md) describes the test suites and their
configuration, and [RELEASING.md](https://github.com/lukleh/mcp-read-only-grafana/blob/main/RELEASING.md) the releases.

## License

MIT
