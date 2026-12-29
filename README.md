# Logyard

Logyard is the homelab log aggregation platform.

It deliberately stays lean:

- Vector agents on producer hosts
- Loki single-binary runtime on `macmini`
- shared Grafana for search and exploration
- Nyxmon as the alert transport owner

There is no custom ingest app, bespoke search UI, or service-specific database in this repo.

## Operator Model

Production operator flow lives in `ops-control` runbooks. This repo owns the service-facing assets and assumptions:

- Grafana landing dashboard content
- Logyard-specific product documentation
- the dashboard assets that the Logyard service in `ops-deploy` provisions

The current production target is a single-server deployment on `macmini`.

## Scope Decisions

These are the implementation defaults this repo expects the deploy logic to enforce:

- retention: `14d`
- source scope: journald and file sources; Vector ships both with the same
  labels, and the dashboard selects `source_type=~"journald|file"`
- labels: low-cardinality and stable
  - required labels: `host`, `service`, `source_type`, `environment`, `level`
- operator UX: Grafana Explore first, plus a minimal provisioned Logyard landing dashboard
- backup scope: Loki log data is intentionally out of backup scope for MVP; Git-managed config and deploy automation are the source of truth

## Repository Layout

```text
deploy/
  grafana/
    dashboards/
      logyard/
        logyard-home.json
docs/
  operational-assumptions.md
scripts/
  check_dashboard.py
tests/
  fixtures/
```

## Grafana Assets

`deploy/grafana/dashboards/logyard/logyard-home.json` is the Logyard landing dashboard for Grafana.
It is not intended to replace Explore. It gives operators:

- a stable bookmarkable entrypoint for Logyard
- lightweight `environment` / `host` / `service` / `level` filters for the first triage pass
- live recent-log and error-log panels
- quick volume/status panels for hosts and services, including bounded
  Top Services, Top Hosts and Top Error Services rankings
- starter LogQL queries
- the documented scope and retention policy in the UI

Environment opens on All, which includes every environment. Select one to narrow
the host, service and level choices and every query panel. When a parent changes,
Grafana refreshes its dependent choices. Grafana keeps the selected values that
are still available. If none remain, the filter falls back to All. The `level` filter
also applies to Recent Logs, Log Lines, Active Services, Active Hosts, Top
Services and Top Hosts. Top Services (panel 6) and Top Hosts (panel 10) sit
side by side and rank log lines (unit: lines) per service or host in the 15
minutes up to the end of the selected time range, highest count first, showing
at most 8 entries;
Top Hosts helps attribute a volume spike to a producer host. The error panels
always show their fixed error levels. Top Error Services ranks up to eight services
by their contribution to Errors (15m), highest count first. With no matching
errors the ranking is empty. Log Volume by Level compares all
levels within the selected environment/host/service scope.

To continue investigating, open the menu (⋮) on **Errors and Critical Logs** and
choose **Explore**. Grafana opens the panel’s Loki query with the dashboard time
range and the selected environments, hosts and services (one, several or All).
The query keeps the panel’s error, critical, alert and emerg levels even when
the dashboard level filter is set to info. The dashboard-wide Grafana Explore
link opens a fresh search.

Run the offline asset check and regressions from the repository root with
Python 3.11+ (standard library only):

```sh
python3 -m scripts.check_dashboard
python3 -m unittest discover -s tests -v
```

The asset check rejects duplicate JSON object keys at every depth, including
identical values and escaped spellings of the same key. Inputs must be standard
JSON: `NaN`, `Infinity`, `-Infinity` and numbers that overflow to infinity
are rejected, including in extension/annotation options and when calling the
validator directly. Decoded JSON integers must be between
−9,007,199,254,740,991 and 9,007,199,254,740,991, inclusive, throughout the
asset. Store opaque identifiers outside this range as strings. Finite
floating-point values and strings containing these words remain supported.
JSON object keys and string values must consist of Unicode
scalar values, including in extensions and annotations. An unpaired surrogate
escape fails with the fixed diagnostic `dashboard text contains a Unicode
surrogate`. Paired escapes for supplementary characters are accepted. Inputs
must be UTF-8 regular files of at most 1 MiB (1,048,576 bytes), inclusive.
Symlinks to regular files are supported. The checker opens the path once,
nonblocking where supported, checks the descriptor's type and size before
reading, and requests only the checked file size plus one byte to detect
growth after the size check. Nonregular files, oversized assets and invalid UTF-8
fail with exit 1 and a concise diagnostic.
After reading, the checker compares the same descriptor's device, inode, size,
nanosecond modification time and change time, and requires the consumed byte
count to equal its initial size. Detected changes fail with `dashboard changed
while reading`. The path is never reopened: an atomic replacement before the
initial descriptor check can leave coherent old opened bytes that validate;
later invocations see the new file. A replacement during reading also validates
the old bytes if descriptor metadata stays stable, but is conservatively refused
if it changes the old inode's change time (for example, when unlinking it).
Retry the check on the completed file after a refusal. These metadata checks
detect ordinary concurrent edits; they do not provide an immutable filesystem
snapshot or detect every possible write on filesystems with coarse timestamps.
It validates required dashboard/panel/query fields, unique
panel ids (including nested rows), unique target `refId` values within each
query panel, the `logyard-loki` datasource and defined variable references.
The dashboard's top-level `refresh` must be `"10s"` for the provisioned
Loki query cadence or `""` to explicitly disable auto-refresh. The checker
rejects missing values, other intervals and other types.
The top-level `time` object must set `from` to `"now-30m"` and `to` to `"now"`
so the provisioned dashboard opens on the last 30 minutes.
Panel IDs and `schemaVersion` must be positive browser-safe integers, at most
9,007,199,254,740,991 (JavaScript's `Number.MAX_SAFE_INTEGER`).
Each target `refId` must contain 1 to 64 characters from `A–Z`, `a–z`, `0–9`,
`_` or `-`. Different panels may reuse a target `refId`. The duplicate check
compares full references case-sensitively and builds a preview only when it
finds a duplicate.
Each query panel must have at least one visible target: `hide` must be a
boolean when present and defaults to false
when omitted. Hidden helper targets are allowed alongside a visible target.
Text panels and row headers may omit `targets` or use an
empty list. Put query targets on data panels, including saved children of rows.
The provisioned asset supports panel types `text`, `row`, `stat`, `bargauge`,
`logs` and `timeseries`, including inside collapsed rows. To add a visualization,
register its required query mode in `QUERY_MODES` or add a query-free type to
`NON_QUERY_PANEL_TYPES` in `scripts/check_dashboard.py`.
Every target must explicitly set `queryType` to `instant` or `range`. Stat and
bar-gauge panels require `instant`; logs and time-series panels require `range`.
Hidden helper targets follow the same mode contract as visible targets.
The checker and query regressions inspect every target, including hidden helpers
and targets saved inside rows, regardless of target order. Every selector must
contain `source_type=~"journald|file"`, `environment=~"$environment"`, `host=~"$host"` and `service=~"$service"`.
The source matcher must be exactly this regex (double-quoted or backtick):
equality on one source, another alternation order, a broader regex such as
`.+`, a negative matcher or a missing `source_type` matcher is rejected.
Each required scope label must appear exactly once per selector in panel targets
and the four filter dropdown queries, even if a repeated matcher is identical.
Other labels can combine multiple matchers subject to the existing selector rules.
Ordinary panels also require `level=~"$level"`. The error panels (IDs 3, 9 and 11)
count errors with `level=~"error|critical|alert|emerg"`. Panel 3 has one visible
target. Its second selector omits the level matcher so the panel can display
zero when logs arrived in the same scope and 15-minute window. That selector
repeats the other scope matchers of the first one verbatim, including their
quote delimiters. An empty
window yields no data. Log Volume by Level (ID 7) must omit
level matchers to compare all levels. These exceptions cannot reference `$level`.
All four specialized panels must be visible when the dashboard opens.
Keep them at the top level, including when grouping them under an expanded row.
ID 3 must be a `stat` panel with `instant` targets, ID 7 a `timeseries` panel with `range`
targets, ID 9 a `logs` panel with `range` targets, and ID 11 a `bargauge` with
`instant` targets, exactly one of them visible. The checker verifies that panel 11 groups error counts by service
over 15 minutes, takes the top eight and sorts them in descending order. These
roles follow the panel IDs through title changes.
All query panels, including saved children of collapsed rows, follow the time
range selected in the dashboard time picker.
For both `timeFrom` and `timeShift`, omit the field or set it to `null` or an
empty string.
Selector values for `environment`, `host`, `service` and `level` allow `$name`, `${name}` and
`[[name]]` only inside double-quoted strings. All explicit formatters, including
`:regex`, `:raw` and `:text`, are rejected, including in additional matchers
alongside the required filters. Backtick strings remain supported for static
values and pipeline templates, but cannot interpolate these filters: `:regex`
does not escape a literal backtick in producer label data.
The same rule covers the whole target expression and every variable query that
contains a selector, not only the selectors: Grafana interpolates producer label
values into pipeline stages, metric wrappers and comments too. References to
`environment`, `host`, `service` and `level` outside a double-quoted string (for example
`` |~ `$service` ``, `| x=$host`, `sum by ($service)`, a range `[$host]` or a
`# $level` comment), and any explicit formatter there such as `|= "${host:raw}"`,
fail with `unsupported <name> interpolation`. Default references inside
double-quoted pipeline strings, such as `|~ "$host"`, remain supported. This
only keeps a value inside its LogQL string. Stages that parse their string
argument as another language (`pattern`, `regexp`, `json`/`logfmt` parameters,
`line_format`/`label_format` templates) still read the escaped value in that
language; for example, `lokiSpecialRegexEscape` leaves `<` and `>` unchanged for
`pattern`. The escaping is regex escaping, so use the scoped filters only in
regex matchers: `=~` selectors, `|~` line filters and `=~` label filters. In
substring or equality filters such as `|= "$host"`, a value with regex
punctuation arrives escaped and silently fails to match.
Default Loki interpolation escapes regex backslashes a second time for a
double-quoted LogQL string, preserving backticks, backslashes and regex
punctuation as literal data. The Grafana v13.0.0 formatter used by the
[interpolation oracle](tests/fixtures/README.md) leaves double quotes (`"`) unchanged,
which can break a LogQL query. The managed Vector producers exclude double quotes
from `environment`, `host`, `service` and `level` before ingestion. Any additional producer must
enforce the same [label constraints](docs/operational-assumptions.md#labels).
Each brace selector outside
string literals is split into whole `label op "value"` (or backtick) matchers,
so text inside a quoted or backtick string never counts as a matcher, and
pipeline templates such as `line_format "{{.message}}"` are not selectors.
A `#` line comment ends at its newline; quotes and braces inside it are ignored.
When removing comments for reference checks, the scanner retains contiguous
spans of query text, including newlines and hashes inside quoted strings.
The checker builds selector and scope error messages only when a check fails.
This is a focused contract for this asset's selectors, not a general LogQL
parser or execution check.
The four filter dropdown queries must each be a single
`label_values({selector}, label)` call returning their own label. All require
`source_type=~"journald|file"`. In the order environment, host, service, level,
each query also requires a regex matcher for every preceding filter.
The same safe interpolation forms and whole-matcher checks apply here, so
unscoped `label_values(service)`, wrong returned labels and parent filters
hidden inside strings are rejected before provisioning. The checker parses each
selector once and reuses the matchers to verify the required dropdown scope.
This keeps service choices within the selected host and level choices within the selected
host/service. The four dropdowns must set `refresh` to
the integer `2` (Grafana's On Time Range Change) so their choices follow the
selected time window. Keep their saved `definition` text identical to `query`,
including whitespace, so the Grafana editor opens with the validated query.
For these dropdowns, `includeAll` and `multi` must be booleans
when present (omission means false), and at least one must be true: Grafana's
Loki datasource otherwise bypasses literal regex escaping. `allValue` may be
omitted, null or empty for Grafana's default expansion, or exactly `.*` to select
all values. Other custom All expressions are rejected even when All is disabled.
[Grafana does not escape custom All values](https://grafana.com/docs/grafana/latest/visualizations/dashboards/variables/add-template-variables/#custom-all-value),
so they must never contain matcher syntax or interpolated references. Ordinary
single and multiple selections use literal regex escaping; custom All `.*`
intentionally selects every value within the other filters. Additional query
variables remain supported as dropdowns with datasource, reference and dependency
checks. Their selector matchers follow the same formatter/quoting checks for
`environment`, `host`, `service` and `level`. Their values cannot be interpolated into any panel
target expression or any variable query containing a selector: only the four
policy-scoped filters and the supported built-in globals are allowed there.
This conservative allowlist rejects additional variables even with default
formatting or an apparently safe All value, until a separate interpolation
contract is supported for them. It also covers references in comments and
pipelines, where Grafana still interpolates values. Additional dropdowns can
use the supported environment/host/service/level filters in their selectors; selector-free
variable dependencies and references in display metadata remain supported.
The required dropdown parent scope is specific to the four filters.
All panels, including saved children in nested collapsed rows, must have
positive-size integer `gridPos` rectangles with nonnegative coordinates within
Grafana's 24-column grid. The bottom edge (`y + h`) must also stay within the
browser-safe integer limit. Top-level panels cannot overlap; touching edges are
allowed. Row headers occupy that grid, while saved children inside collapsed
rows are excluded from top-level overlap checks and may overlap the row header.
Within each collapsed row, saved siblings must not overlap each other; touching
edges are allowed. Each nested row has its own saved layout, so its children may
share coordinates with panels outside that row, including visible panels.
Every row must have a boolean `collapsed` flag. Only rows may have a `panels`
list; an expanded row may have an empty list, but its children live at the top
level and are checked there. Empty child lists are skipped during overlap
validation. Leaf panels cannot store children.
Dashboards may contain at most 256 panels in total, including all row headers
and saved children in collapsed/nested rows. This budget is enforced before any
overlap checks. Within each sibling layout, the checker visits columns from
left to right and compares neighboring vertical intervals in top-edge order.
Each panel contributes one interval per occupied column. The checker formats
the IDs of the first colliding pair in their original sibling order.
Dashboards may contain at most 256 variables in total, including the four
required dropdowns. The checker enforces this budget before inspecting any
query text or building the variable dependency graph.
If present, `annotations.list` must contain annotation objects. The built-in
record (`builtIn: 1`) may appear once and must have type `dashboard` with
datasource `{"type": "grafana", "uid": "-- Grafana --"}`. Additional annotation
queries must set both `enable: false` and `hide: true` until the checker
supports their query contract: a visible toggle would let any viewer run the
unvalidated query. Both flags must be booleans when present. Display metadata still follows the ordinary reference
checks.
The check accepts `$name`, `${name:format}` and
`[[name]]` references plus an explicit allowlist of Grafana/Loki globals.
Reference matching follows Grafana's variable pattern: ASCII names (as in
JavaScript, so `$hostä` refers to `host`), `[[name:format]]` only with a word
format, and `${name.fieldPath:format}` field paths, so these count for
undefined-variable, dependency and interpolation checks too. Declared variable
names must contain 1 to 64 ASCII characters, starting with a letter or
underscore and continuing with letters, digits or underscores. The checker
rejects longer names before collecting them and omits the name from the error.
In target `expr` and variable `query` fields, every `${` must start such
a reference with a field path and format of at most 128 characters each, and
reference text cannot contain `"`, a backtick, `#`, `{`, `$`, `[`, `]` or a
newline; otherwise the check fails with `unsupported variable reference syntax`.
This keeps the checker's string and comment tokenization identical to what Loki
sees after Grafana replaces each reference, and keeps matching linear in size.
The supported globals are `__interval`, `__interval_ms`, `__range`, `__range_s`,
`__range_ms`, `__auto`, `__from` and `__to`. They are reserved for built-in
references; defining a query variable with one of these names fails with
`reserved variable name <name>`. Use a different custom variable name.
References between variable `query` strings must be acyclic, including no self-references;
formatted references count as dependencies and built-in globals do not.
In target `expr` and variable `query` fields, an unknown reference that appears only
inside a `#` line comment is not reported as undefined. Comments do not hide
references otherwise: Grafana interpolates and resolves dependencies over the whole
query text, so references in comments still count for the dependency graph and the
fixed-level panel exceptions (a value with a newline would end the comment).
For panel targets and dropdown queries, the syntax check collects references
across the full query. The checker reuses them for target scope and uses the
declared names for dropdown dependency and selector scope checks. Undefined
reference checks also reuse those names when there are no line comments, and
scan the comment-free text when there are comments. When one field contains
multiple undefined references, the checker reports the first undefined name
in ASCII lexicographic order.
The checker validates the `label_values(selector, label)` wrapper of the environment, host,
service and level variables in the raw query. A comment inside or after it fails
because Grafana would fall back to a label-names query. References inside
double-quoted or backtick strings always count, even after a literal `#`.
Titles, descriptions, variable metadata and other strings follow ordinary
reference checking and do not use LogQL comment rules.
Dependency graphs are walked iteratively: long acyclic chains and shared
dependencies are supported within the variable and asset byte limits,
independently of Python's recursion limit. Cycle diagnostics start at the repeated variable and show up
to four cycle members in dependency order, followed by the closing reference
to that variable. A `...` marks omitted cycle members.
JSON nesting is limited to 64 container levels, including extension objects and
saved rows: the dashboard root object is level 1, each nested object or array adds
one level, and scalar values add none. Excessive nesting during decoding or
validation fails with exit 1 and a concise diagnostic instead of a traceback.
After decoding, the structural pass allows at most 65,536 JSON nodes before
query, panel and metadata reference checks run. The root object, each object
member value and each array element count once, including extension values.
The structural and metadata reference passes each keep one pending iterator
per open container, so their stacks are bounded by nesting depth even for wide
extension arrays and objects.
CLI validation failures emit one ASCII diagnostic line of at most 1,024 bytes,
including its final newline. Paths and scalar identifiers are escaped and
clipped to bounded previews. Truncation adds an ellipsis after the last
complete escaped character. Malformed panel ids report their sibling index
without formatting the rejected value or nested containers. Terminal controls,
newlines and Unicode direction marks cannot act on the terminal. The same path
escaping applies to success output. Validation never rewrites the asset.
The CLI exits 0 after validating the asset and flushing its success receipt to
stdout. If writing or flushing that receipt fails, the CLI exits 1.
Invalid assets exit 1 even if the diagnostic cannot be written to stderr.
An error while closing a failed output stream preserves that exit status.
It checks this asset's structure, not the full Grafana schema or LogQL syntax.
Synthetic fixtures cover invalid assets and dropdown scope without network
access, provisioning or real logs. Run both commands locally before handing off
changes. There are no separate lint or type-check gates in this
standard-library-only repository.

## Source of Truth

Canonical platform design:

- `ops-meta/specs/2026-03-04_log_aggregation_platform.md`

Live operator runbooks:

- `ops-control/docs/LOGYARD_DEPLOY_MACMINI.md`
- `ops-control/docs/LOGYARD_VECTOR_MACMINI.md`
- `ops-control/docs/LOGYARD_NYXMON_CHECKS.md`
- `ops-control/docs/LOGYARD_INGRESS_MACMINI.md`
