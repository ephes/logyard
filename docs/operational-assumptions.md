# Logyard Operational Assumptions

These assumptions are intentionally small and explicit so the deployment path stays easy to operate.

## Runtime

- Loki runs as a single binary in one container on `macmini`.
- Shared Grafana stays owned by the existing Graphyard deployment.
- Logyard adds a Loki datasource and a small Logyard dashboard into that shared Grafana instance.

## Dashboard Filters

- The provisioned dashboard opens on the last 30 minutes (`now-30m` to `now`).
- Every query panel and the `environment`, `host`, `service` and `level` dropdowns select journald and file
  sources with the fixed matcher `source_type=~"journald|file"`. Hosts that only ship file
  logs (for example `studio`) therefore appear in the host dropdown, and file sources such as
  `traefik-access` count towards Top Services, Top Hosts and the active counts.
- Every query panel is scoped to the selected `environment`, `host` and `service`. Environment defaults to All.
  Selecting an environment refreshes the available hosts, services and levels.
- `level` filters Recent Logs, Log Lines, Active Services, Active Hosts, Top Services and
  Top Hosts.
- Top Services and Top Hosts are instant queries that rank log lines in the 15 minutes up to
  the end of the selected time range, even when the selected range is shorter. The fixed
  15-minute lookback limits the lines Loki counts on each 10s auto-refresh; `topk(8, ...)`
  limits only the returned series to 8 entries each, after Loki has aggregated every
  matching group. `sort_desc` puts the highest count first: Loki returns the series of a
  bare `topk` in label order.
- Errors (15m) shows zero when the selected environment, host and service delivered
  logs without any of the four error levels. With no matching traffic the panel
  shows no data. A Loki query failure remains visible as a datasource error.
  Each refresh counts all selected traffic once alongside the error count,
  using the same 15 minutes ending at the selected range end and summing across streams.
- Top Error Services runs one instant query per refresh. It groups the error lines
  from Errors (15m) by service and shows up to eight services, highest count first.
  The 15 minutes end at the selected range end. When no errors match the selected
  hosts and services, the ranking is empty.
- Errors, Top Error Services and Errors and Critical Logs retain the fixed `error|critical|alert|emerg` levels regardless of `level`.
- Log Volume by Level compares all levels within the selected environment/host/service scope.

When changing the default window, update the provisioned dashboard JSON, the
offline checker, the synthetic dashboard fixture and this documentation together.

Dashboard changes must pass the offline asset check and query regressions listed
in the README before adoption. CI checks asset structure and synthetic selector
behavior; it does not provision Grafana or verify live Loki data. Deployment
and live verification remain part of the operator adoption workflow.

## Ingestion

- Vector is the standard producer.
- Journald is the default source (`source_type="journald"`).
- File log collection is additive and opt-in per host and file (`source_type="file"`), with the
  same five labels; the dashboard shows both sources.
- Container log collection and any other source stay out of the dashboard until its matcher
  and checker rule are changed together.

## Labels

The index stays intentionally small:

- `host`
- `service`
- `source_type`
- `environment`
- `level`

Everything else should stay in the log payload unless there is a strong reason to index it.

The dashboard requires `environment`, `host`, `service` and `level` values free of double quotes
(`"`), because Grafana's Loki formatter leaves that character unescaped.
The Vector configuration in `ops-deploy` (commit `f7aaa1d`) enforces this for
newly ingested logs:

- The deploy restricts the configured environment to ASCII letters, digits, dots, underscores and hyphens.
- The deploy validates the host ID and each file source's service name as ASCII
  letters and digits with interior or trailing dots, underscores or hyphens.
- For journald, Vector removes a trailing UUID suffix from the service name.
  Vector accepts 1–64 ASCII letters, digits or characters from `@._:+()/\-`.
  Any other result becomes `journald`.
- Both source types emit one of eight levels (`emerg`, `alert`, `critical`,
  `error`, `warning`, `notice`, `info`, `debug`), with `info` as the fallback.

Previously ingested values can still appear in the dropdowns until they age out
of the 14-day retention window. Do not select a value that contains a double
quote; choose All or another value instead. Narrowing the dashboard time range
may hide such a value, but Loki can return label values from a wider span than
the selected range.

## Retention

The MVP retention window is `14d`.

That value is chosen to be:

- explicit
- small enough for single-server operation
- long enough for normal homelab debugging workflows

## Backup Scope

Loki data is intentionally disposable in MVP.

What matters is reproducibility:

- repo-managed assets
- deploy logic in the `ops-deploy` Logyard service
- inventory and operator docs in `ops-control`

If longer-term audit or compliance retention is needed later, that decision should add a new storage and backup design instead of silently treating local Loki data as authoritative backup state.
