"""Decide which datasources explore_query may reach.

/api/ds/query hands the query to the datasource plugin unchanged, so for a SQL
datasource it can run any statement the database user is allowed to run. Only
types whose query language cannot write are allowed by default.
"""

from collections.abc import Iterable, Mapping
from typing import Any

READ_ONLY_DATASOURCE_TYPES = frozenset(
    {
        "cloudwatch",
        "elasticsearch",
        "grafana-amazonprometheus-datasource",
        "grafana-azure-monitor-datasource",
        "grafana-azureprometheus-datasource",
        "grafana-opensearch-datasource",
        "grafana-pyroscope-datasource",
        "grafana-testdata-datasource",
        "graphite",
        "jaeger",
        "loki",
        "opentsdb",
        "prometheus",
        "stackdriver",
        "tempo",
        "testdata",
        "zipkin",
    }
)

# Resolved by Grafana itself before any datasource lookup.
EXPRESSION_UIDS = frozenset({"__expr__", "-100"})
BUILTIN_DATASOURCE_UIDS = EXPRESSION_UIDS | {"grafana"}

# "sql" is left out: some Grafana 11 versions pass it to a DuckDB binary, which
# can write files and run commands on the Grafana host.
SAFE_EXPRESSION_TYPES = frozenset(
    {"classic_conditions", "math", "reduce", "resample", "threshold"}
)


def reject_ambiguous_keys(
    mapping: Mapping[str, Any], reserved: Iterable[str], where: str
) -> None:
    """Reject keys that differ from a reserved key only by letter case.

    Go matches JSON field names case-insensitively, so "Queries" could replace
    the "queries" value that was checked.
    """
    by_folded = {key.casefold(): key for key in reserved}
    for key in mapping:
        expected = by_folded.get(key.casefold())
        if expected is not None and key != expected:
            raise ValueError(f"{where} contains '{key}'; use '{expected}'")


def _check_expression(query: Mapping[str, Any]) -> None:
    """Allow only server-side expressions that cannot run SQL."""
    reject_ambiguous_keys(query, ("type",), "query")
    expression_type = query.get("type")
    if (
        not isinstance(expression_type, str)
        or expression_type not in SAFE_EXPRESSION_TYPES
    ):
        raise ValueError(
            f"explore_query does not allow expression type {expression_type!r}. "
            f"Allowed: {', '.join(sorted(SAFE_EXPRESSION_TYPES))}"
        )


def datasource_reference(query: Any) -> str | int:
    """Return the UID, or legacy numeric ID, naming the query's datasource."""
    if not isinstance(query, dict):
        raise ValueError("each query must be an object")
    reject_ambiguous_keys(query, ("datasource", "datasourceId"), "query")

    datasource = query.get("datasource")
    if isinstance(datasource, dict):
        reject_ambiguous_keys(datasource, ("uid", "type"), "query datasource")
        datasource = datasource.get("uid")
    # Same order as Grafana: the UID wins and datasourceId is the fallback.
    if isinstance(datasource, str) and datasource:
        if datasource in EXPRESSION_UIDS:
            _check_expression(query)
        return datasource
    datasource_id = query.get("datasourceId")
    if datasource in (None, "") and type(datasource_id) is int and datasource_id > 0:
        return datasource_id
    raise ValueError(
        "each query must name its datasource, e.g. "
        '{"refId": "A", "datasource": {"uid": "<datasource uid>"}, ...}'
    )
