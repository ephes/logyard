# Changelog

## Unreleased

- Bound the checker processes started by the regression tests by their own CPU time
  instead of five seconds of wall clock, so a busy host no longer causes false
  timeouts. Every such process is now bounded; two tests had no limit.

- Order the bars of Top Services and Top Hosts by log lines, highest first. Loki
  returned them alphabetically, so the busiest entry could be anywhere in the list.

- Show zero in Errors (15m) when selected logs arrived without errors. An empty
  selection or a window without log traffic still yields no data.

- Point operators to the Explore action on Errors and Critical Logs, which carries
  the filtered error query and time range into Explore. Environment, host and
  service now support multiple selections.

- Filter the landing dashboard by environment. All environments are selected on
  opening. Choosing one scopes the host, service and level lists, counts, rankings
  and log panels, including the fixed error views.

- Add Top Error Services (15m) to rank up to eight services by their contribution
  to the Errors count for the selected hosts and services. The asset checker now
  requires panel 11 to be a visible bar gauge with an instant, error-only ranking
  in descending order.

- Add a bounded Top Hosts (15m) dashboard panel (ID 10) next to Top Services: it
  ranks at most 8 hosts by log lines in the 15 minutes up to the end of the selected
  time range and follows the existing host, service and level filters. Log Volume by
  Level moves below at full width. Offline tests pin the panel ID, grid and query.

- Document how managed Vector producers exclude double quotes from the dashboard
  filter labels `host`, `service` and `level`.

- Show file log sources (`source_type="file"`, for example `traefik-access` and the
  launchd agents on studio) in every dashboard panel and dropdown: all selectors now use
  the fixed matcher `source_type=~"journald|file"`, so hosts with only file sources appear
  in the host dropdown. The checker requires exactly this matcher and still rejects
  selectors without a source scope or with other sources. Top Services and the active
  counts now include file sources.
- Report the first undefined variable name in ASCII order within each dashboard field.
- Reuse validated panel query references for undefined-variable and scope checks.
- Reuse validated dropdown query references for dependency and selector scope checks.
- Preserve the dashboard checker exit status when closing a failed output stream raises an error.
- Return exit 1 if the dashboard checker cannot deliver its success receipt to stdout.
- Preserve the dashboard checker's invalid-asset exit status if stderr fails.
- Require dashboard overview panels 3, 7 and 9 to be visible at startup.
- Require saved host, service and level dropdown definitions to match their
  validated queries.
- Require the host, service and level dropdowns to refresh on dashboard time
  range changes.
- Reject saved relative time overrides and time shifts on all query panels,
  including saved children of collapsed rows, so they use the dashboard time range.
- Require the provisioned dashboard to open on the last 30 minutes.
- Reject integers outside the browser-safe range anywhere in a dashboard,
  including extension fields.
- Limit declared dashboard variable names to 64 ASCII identifier characters.
- Require the provisioned dashboard auto-refresh cadence of `10s` or an
  empty string to disable auto-refresh.
- Reject unsupported visualization types in provisioned dashboard panels,
  including saved children in collapsed rows.
- Reject provisioned dashboards missing any of the specialized panel IDs 3, 7
  and 9.
- Validate the built-in dashboard annotation's Grafana datasource and require
  additional annotation queries to be explicitly disabled with a hidden toggle.
- Require specialized panel IDs to retain their provisioned visualization type
  and query mode, including inside collapsed rows.
- Keep the error-only and all-level query scope rules tied to stable panel IDs when titles change.
- Reject dashboard panel IDs, schema versions and grid bottoms outside the browser-safe integer range.
- Refuse dashboards with more than 65,536 decoded JSON nodes before semantic checks.
- Size dashboard read requests to the checked file size plus one byte.
- Keep contiguous query spans when removing LogQL comments, reducing temporary allocations.
- Require dashboard target `refId` values to contain 1 to 64 ASCII letters,
  digits, underscores or hyphens.
- Reuse parsed selector matchers when checking the required dashboard dropdown scope.
- Share full-query variable references between dashboard target scope checks.
- Check dashboard overlaps between neighboring vertical intervals in each Grafana grid column.
- Skip overlap checks for empty dashboard row child lists.
- Build target reference previews for duplicate diagnostics only when a duplicate is found.
- Build dashboard selector and scope diagnostics only on failure.
- Require text panels to omit `targets` or use an empty list, including within rows.
- Keep ASCII escape sequences intact when truncating dashboard diagnostics.
- Bound the dashboard scalar and metadata reference traversal stack by nesting
  depth, including for wide extension arrays and objects.
- Reject row headers whose `targets` is anything but an empty list, including
  nested rows.
- Reject repeated required scope labels in panel and filter dropdown selectors.
- Reject unpaired Unicode surrogate escapes in dashboard JSON keys and values.
- Refuse dashboards with more than 256 variables before scanning query text.
- Show the actual variable dependency cycle in the bounded diagnostic, starting
  at the repeated variable.
- Format overlap diagnostics only for the first colliding pair of panels.

- Apply the host/service/level interpolation policy to the whole query text:
  pipeline stages, metric wrappers and comments in targets and selector-bearing
  variable queries can no longer interpolate these filters raw, unquoted, in
  backtick strings or with an explicit formatter. Match references like
  Grafana does (ASCII names, word-only `[[name:format]]`, `${name.fieldPath:format}`),
  require ASCII variable names, and refuse unparseable `${`, overlong reference
  parts and quotes, backticks, `#`, `{`, `$`, brackets or newlines inside
  reference text in queries.

- Refuse additional query-variable interpolation in panel targets and
  selector-bearing dropdown queries until an escaping/All policy is supported;
  validate core-filter formatters in additional dropdown selectors too.

- Bound dashboard CLI failure diagnostics to one escaped ASCII line of at most
  1,024 bytes; avoid rendering rejected panel ids and clip identifier/cycle
  previews without changing the asset.

- Reject overlapping saved siblings within collapsed dashboard rows, including
  nested rows, while keeping each row's saved layout separate from the visible grid.
- Refuse detected dashboard changes during bounded reads by comparing descriptor
  metadata and consumed length, with a documented policy for atomic replacements.
