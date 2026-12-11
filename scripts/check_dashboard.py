"""Check the provisioned dashboard offline using only the standard library."""

import argparse
import bisect
from contextlib import suppress
from itertools import pairwise
import json
import math
import os
from pathlib import Path
import re
import stat
import sys


DEFAULT_PATH = (
    Path(__file__).resolve().parents[1]
    / "deploy/grafana/dashboards/logyard/logyard-home.json"
)
MAX_NESTING = 64
MAX_JSON_NODES = 65_536
MAX_ASSET_BYTES = 1024 * 1024
MAX_PANELS = 256
GRID_COLUMNS = 24
MAX_SAFE_INTEGER = 2**53 - 1  # JavaScript Number.MAX_SAFE_INTEGER
MAX_VARIABLES = 256
MAX_VARIABLE_NAME_LENGTH = 64
MAX_DIAGNOSTIC_BYTES = 1024
SCOPED_FILTERS = ("environment", "host", "service", "level")
LOKI = {"type": "loki", "uid": "logyard-loki"}
GRAFANA = {"type": "grafana", "uid": "-- Grafana --"}
QUERY_MODES = {"stat": "instant", "bargauge": "instant",
               "logs": "range", "timeseries": "range"}
NON_QUERY_PANEL_TYPES = {"text", "row"}
TARGET_REF_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Grafana/Loki globals supported in dashboard queries; unknown names fail closed.
BUILTINS = {
    "__interval", "__interval_ms", "__range", "__range_s", "__range_ms",
    "__auto", "__from", "__to",
}
# Grafana's variable syntax (TemplateSrv and Scenes VARIABLE_REGEX):
#   \$(\w+)|\[\[(\w+?)(?::(\w+))?\]\]|\${(\w+)(?:\.([^:^\}]+))?(?::([^\}]+))?}
# JavaScript \w is ASCII-only. At any position this pattern never consumes more
# text than Grafana does, so it cannot hide a reference that Grafana sees inside
# a longer match. Field paths and formats are bounded to keep matching linear;
# check_reference_syntax refuses any "${" this pattern cannot match.
MAX_REFERENCE_PART = 128
VARIABLE = re.compile(
    r"\$(?:([A-Za-z_]\w*)|\{([A-Za-z_]\w*)"
    rf"(?:\.[^:^}}]{{1,{MAX_REFERENCE_PART}}})?(?::[^}}]{{1,{MAX_REFERENCE_PART}}})?\}})"
    r"|\[\[([A-Za-z_]\w*)(?::\w+)?\]\]",
    re.ASCII,
)
# Reference text that could change LogQL tokenization or nest another reference.
REFERENCE_SYNTAX = re.compile(r'["`#{\n$\[\]]')
# One stream matcher: label, operator, and a double-quoted or backtick string.
MATCHER = re.compile(r'\s*([A-Za-z_]\w*)\s*(=~|!~|!=|=)\s*("(?:\\.|[^"\\])*"|`[^`]*`)\s*')
# Panel IDs in the provisioned logyard-home dashboard.
ERROR_PANEL_IDS = {3, 9, 11}
ALL_LEVELS_PANEL_ID = 7
SPECIALIZED_PANEL_TYPES = {3: "stat", ALL_LEVELS_PANEL_ID: "timeseries", 9: "logs", 11: "bargauge"}
SURROGATE = re.compile(r"[\ud800-\udfff]")


def diagnostic_text(value, limit=128):
    """Project only bounded scalar text; never repr rejected containers.

    ASCII escaping also makes controls, bidi marks and lone surrogates safe for
    a terminal. The result's character count equals its UTF-8 byte count.
    """
    if type(value) is int:
        value = str(value) if value.bit_length() <= 128 else "<large integer>"
    if not isinstance(value, str):
        return "<invalid value>"
    preview = value[:limit]
    # Match ascii(preview)'s choice of quote when escaping individual characters.
    quote = '"' if "'" in preview and '"' not in preview else "'"
    units = []
    remaining = limit
    for char in preview:
        unit = "\\" + char if char == quote else ascii(char)[1:-1]
        if len(unit) > remaining:
            break
        units.append(unit)
        remaining -= len(unit)
    if len(units) < len(value):
        ellipsis = "..."
        if limit < len(ellipsis):
            return ellipsis[:max(0, limit)]
        while remaining < len(ellipsis):
            remaining += len(units.pop())
        units.append(ellipsis)
    return "".join(units)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique_object(pairs):
    """Reject ambiguous JSON objects before any structural validation."""
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON object key")
        result[key] = value
    return result


def reject_constant(value):
    """JSON has no NaN or infinity literals, even in unvalidated extensions."""
    raise ValueError("nonfinite JSON number")


def read_asset(path):
    """Read bounded bytes from one descriptor, refusing detected input changes."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags)
    try:
        info = os.fstat(descriptor)
        require(stat.S_ISREG(info.st_mode), "dashboard must be a regular file")
        message = f"dashboard exceeds {MAX_ASSET_BYTES}-byte limit"
        require(info.st_size <= MAX_ASSET_BYTES, message)
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            content = stream.read(info.st_size + 1)
        require(len(content) <= MAX_ASSET_BYTES, message)
        final = os.fstat(descriptor)
        # Do not restat the path: an atomic replacement may leave us holding
        # coherent old bytes. A ctime change (including unlink) is conservatively
        # refused, even if the content itself may not have changed.
        generation_fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        require(all(getattr(info, field) == getattr(final, field) for field in generation_fields)
                and len(content) == info.st_size,
                "dashboard changed while reading")
        return content.decode("utf-8")
    finally:
        os.close(descriptor)


def without_query_comments(query):
    """Remove LogQL # comments while preserving quoted interpolation and newlines."""
    parts = []
    start = index = 0
    while index < len(query):
        char = query[index]
        if char in '"`':
            index = skip_string(query, index)
        elif char == "#":
            parts.append(query[start:index])
            end = query.find("\n", index)
            start = index = len(query) if end == -1 else end
        else:
            index += 1
    parts.append(query[start:])
    return "".join(parts)


def check_reference_syntax(query, context, *, references=None):
    """Reference formats and field paths cannot hide LogQL string or comment syntax.

    Grafana replaces each whole reference before Loki tokenizes the query; this
    keeps the checker's string and comment tokenization the same either way.
    If supplied, references collects names from the full query, including comments.
    """
    for opening in re.finditer(r"\$\{", query):
        require(VARIABLE.match(query, opening.start()),
                context + ": unsupported variable reference syntax")
    for reference in VARIABLE.finditer(query):
        text = reference.group()
        inner = (text[2:-2] if text.startswith("[[")
                 else text[2:-1] if text.startswith("${") else text[1:])
        require(not REFERENCE_SYNTAX.search(inner),
                context + ": unsupported variable reference syntax")
        if references is not None:
            references.add(next(group for group in reference.groups() if group is not None))


def variable_references(query):
    return {
        next(group for group in match.groups() if group is not None)
        for match in VARIABLE.finditer(query)
    }


def skip_string(expr, index):
    """Return the index after the double-quoted or backtick string at index."""
    quote = expr[index]
    index += 1
    while index < len(expr):
        if quote == '"' and expr[index] == "\\":
            index += 2
            continue
        if expr[index] == quote:
            return index + 1
        index += 1
    raise ValueError("unterminated string in query")


def stream_selectors(expr):
    """Brace selectors outside strings and # comments; ${var} is not a selector."""
    selectors = []
    index = 0
    while index < len(expr):
        char = expr[index]
        if char in '"`':
            index = skip_string(expr, index)
        elif char == "#":
            # LogQL line comment: quotes inside it open no string.
            end = expr.find("\n", index)
            index = len(expr) if end == -1 else end + 1
        elif char == "$" and expr.startswith("{", index + 1):
            end = expr.find("}", index + 2)
            require(end != -1, "unterminated variable reference in query")
            index = end + 1
        elif char == "{":
            start = index = index + 1
            while index < len(expr) and expr[index] != "}":
                if expr[index] in '"`':
                    index = skip_string(expr, index)
                else:
                    index += 1
            require(index < len(expr), "unterminated selector in query")
            selectors.append(expr[start:index])
            index += 1
        else:
            index += 1
    return selectors


def selector_matchers(selector, context):
    """Split one selector into (label, operator, string content) tuples."""
    matchers = []
    position = 0
    while True:
        match = MATCHER.match(selector, position)
        if not match:
            raise ValueError(context + ": unparseable selector")
        label, operator, literal = match.groups()
        content = literal[1:-1]
        for reference in VARIABLE.finditer(content):
            name = next(group for group in reference.groups() if group is not None)
            if name in SCOPED_FILTERS and not re.fullmatch(
                selector_reference(name, literal[0]), reference.group()
            ):
                raise ValueError(context + f": unsupported {name} selector formatter")
        matchers.append((label, operator, content))
        position = match.end()
        if position == len(selector):
            return matchers
        if selector[position] != ",":
            raise ValueError(context + ": unparseable selector")
        position += 1


def selector_parts(selector):
    """The matcher texts of a selector that selector_matchers accepted."""
    position = 0
    while position < len(selector):
        match = MATCHER.match(selector, position)
        yield match.group()
        position = match.end() + 1


def selector_reference(name, quote=None):
    """Only default Loki interpolation inside double-quoted LogQL strings.

    Explicit :regex does not escape a backtick delimiter in producer data.
    Static backtick strings remain valid, but cannot interpolate scoped filters.
    """
    if quote not in (None, '"'):
        return r"(?!)"
    return rf'(?:\${name}|\$\{{{name}\}}|\[\[{name}\]\])'


def double_quoted_spans(query):
    """Sorted content spans of double-quoted LogQL strings outside # comments.

    Grafana replaces every variable reference before Loki tokenizes the query,
    so reference text (for example a quote inside a formatter) is masked here.
    """
    query = VARIABLE.sub(lambda match: "_" * len(match.group()), query)
    spans = []
    index = 0
    while index < len(query):
        char = query[index]
        if char in '"`':
            end = skip_string(query, index)
            if char == '"':
                spans.append((index + 1, end - 1))
            index = end
        elif char == "#":
            end = query.find("\n", index)
            index = len(query) if end == -1 else end + 1
        else:
            index += 1
    return spans


def check_scoped_interpolation(query, context):
    """Scoped filter values are producer data wherever Grafana interpolates them.

    Grafana applies the Loki formatter to the whole query text, so selectors,
    pipeline stages, metric wrappers and comments all receive the value. Only
    the default formatter inside a double-quoted string is a supported escaping
    context; elsewhere (code, backtick strings, comments) a value can change
    the LogQL structure.
    """
    spans = double_quoted_spans(query)
    starts = [left for left, _ in spans]
    for reference in VARIABLE.finditer(query):
        name = next(group for group in reference.groups() if group is not None)
        if name not in SCOPED_FILTERS:
            continue
        start, end = reference.span()
        # Spans are disjoint and sorted: only the last one starting at or
        # before the reference can contain it.
        candidate = bisect.bisect_right(starts, start) - 1
        quoted = candidate >= 0 and end <= spans[candidate][1]
        if not quoted or not re.fullmatch(selector_reference(name), reference.group()):
            raise ValueError(context + f": unsupported {name} interpolation outside a double-quoted"
                             " default-format string")


def require_scope_matchers(matchers, required, context):
    scoped = {}
    for label, operator, content in matchers:
        if label in required:
            if label in scoped:
                raise ValueError(context + f": repeated {label} matcher")
            scoped[label] = (operator, content)
    for label, (operator, value) in required.items():
        actual_operator, content = scoped.get(label, (None, ""))
        if actual_operator != operator or not re.fullmatch(value, content):
            raise ValueError(context + f": expected {label} filter")


def check_executable_variables(references, context, variable_names):
    """Only the policy-scoped filters may inject custom query values.

    References must include comments and pipeline strings, where Grafana also
    interpolates. Additional dropdowns need their own agreed escaping/All
    contract before their values can be used in executable queries.
    """
    additional = variable_names.difference(SCOPED_FILTERS)
    for name in sorted(references & additional):
        raise ValueError(context + f": unsupported additional variable {diagnostic_text(name)}")


def check_variable_query_scope(variable, variable_names, *, references=None):
    """Check selector interpolation plus the filters' dropdown scope."""
    name = variable["name"]
    context = f"variable {diagnostic_text(name)}: invalid query scope"
    query = variable["query"]
    selectors = stream_selectors(query)
    matchers = []
    if selectors:
        if references is None:
            references = variable_references(query)
        check_executable_variables(references, context, variable_names)
        # Only a single selector can reach the required dropdown scope check.
        for selector in selectors:
            matchers = selector_matchers(selector, context)
    if name not in SCOPED_FILTERS:
        if selectors:
            check_scoped_interpolation(query, context)
        return
    # Raw text, as Grafana's migrateVariableQuery matches it: a LogQL comment in
    # or after the wrapper makes Grafana fall back to a label-names query.
    prefix = re.match(r'\s*label_values\s*\(\s*', query)
    if not prefix:
        raise ValueError(context + ": expected label_values(selector, label)")
    if len(selectors) != 1:
        raise ValueError(context + ": expected one selector")
    selector = "{" + selectors[0] + "}"
    if not query.startswith(selector, prefix.end()):
        raise ValueError(context + ": expected selector argument")
    suffix = query[prefix.end() + len(selector):]
    if not re.fullmatch(rf'\s*,\s*{name}\s*\)\s*', suffix):
        raise ValueError(context + f": expected returned label {diagnostic_text(name)}")
    required = {"source_type": ("=~", r"journald\|file")}
    for parent in SCOPED_FILTERS[:SCOPED_FILTERS.index(name)]:
        required[parent] = ("=~", selector_reference(parent))
    require_scope_matchers(matchers, required, context)
    check_scoped_interpolation(query, context)


def check_target_scope(panel, target, variable_names, *, references):
    """Enforce this asset's label policy, without parsing LogQL expressions."""
    panel_id = panel["id"]
    context = (f"panel {diagnostic_text(panel_id)}: "
               f"target {diagnostic_text(target['refId'])}: invalid query scope")
    query = target["expr"]
    check_executable_variables(references, context, variable_names)
    selectors = stream_selectors(query)
    if not selectors:
        raise ValueError(context + ": missing selector")
    required = {"source_type": ("=~", r"journald\|file")}
    for label in SCOPED_FILTERS:
        required[label] = ("=~", selector_reference(label))
    error_only = panel_id in ERROR_PANEL_IDS
    all_levels = panel_id == ALL_LEVELS_PANEL_ID
    if error_only:
        required["level"] = ("=~", r"error\|critical\|alert\|emerg")
    elif all_levels:
        del required["level"]
    if error_only or all_levels:
        # Grafana interpolates $level in comments too; a value with a newline
        # would end the comment, so comment references count here.
        if "level" in references:
            raise ValueError(context + ": unexpected level variable")
    error_count = panel_id == 3 and not target.get("hide", False)
    for index, selector in enumerate(selectors):
        if error_count and index == 1:
            del required["level"]  # The fallback counts traffic at every level.
        matchers = selector_matchers(selector, context)
        require_scope_matchers(matchers, required, context)
        if error_count:
            # The traffic selector repeats the scope matchers verbatim, quotes
            # included: Loki reads escapes and newlines differently in "..." and `...`.
            literals = sorted(MATCHER.match(part).groups() for part in selector_parts(selector))
            if index == 0:
                traffic_scope = [m for m in literals if m[0] != "level"]
            elif literals != traffic_scope:
                raise ValueError(context + ": error and traffic selectors must have the same scope")
        if all_levels and any(name == "level" for name, _, _ in matchers):
            raise ValueError(context + ": volume must compare all levels")
    if error_count:
        if len(selectors) != 2:
            raise ValueError(context + ": expected error and traffic selectors")
        shape = without_query_comments(query)
        for selector in selectors:
            shape = shape.replace("{" + selector + "}", "{}", 1)
        count = r"sum\s*\(\s*count_over_time\s*\(\s*\{\}\s*\[15m\]\s*\)\s*\)"
        if not re.fullmatch(rf"\s*{count}\s*or\s*{count}\s*\*\s*0\s*", shape):
            raise ValueError(context + ": expected error count or zero from traffic over 15m")
    if panel_id == 11 and not target.get("hide", False):
        # The selector was checked above. Pin the visible ranking operations
        # separately so topk membership also has a guaranteed display order.
        shape = without_query_comments(query).replace("{" + selectors[0] + "}", "{}", 1)
        if not re.fullmatch(
            r"\s*sort_desc\s*\(\s*topk\s*\(\s*8\s*,\s*sum\s+by\s*\(\s*service\s*\)"
            r"\s*\(\s*count_over_time\s*\(\s*\{\}\s*\[15m\]\s*\)\s*\)\s*\)\s*\)\s*",
            shape,
        ):
            raise ValueError(context + ": expected descending top 8 services by error count over 15m")
    check_scoped_interpolation(query, context)


def check_panel_time_window(panel, panel_id):
    for field in ("timeFrom", "timeShift"):
        require(panel.get(field) in (None, ""),
                f"panel {panel_id}: {field} must be unset to use the dashboard time window")


def _walk_dashboard(dashboard):
    """Yield nodes in reverse sibling order with one iterator per open container."""
    yield dashboard, 1, None, None
    stack = [(id(dashboard), reversed(dashboard.items()))]
    while stack:
        owner, children = stack[-1]
        entry = next(children, None)
        if entry is None:
            stack.pop()
            continue
        key, value = entry
        yield value, len(stack) + 1, owner, key
        if isinstance(value, dict):
            stack.append((id(value), reversed(value.items())))
        elif isinstance(value, list):
            children = zip(reversed(range(len(value))), reversed(value))
            stack.append((id(value), children))


def check_annotations(annotations):
    require(isinstance(annotations, dict), "annotations must be an object")
    entries = annotations.get("list", [])
    require(isinstance(entries, list), "annotations.list must be a list")
    seen_builtin = False
    for index, annotation in enumerate(entries):
        context = f"annotation {index}"
        require(isinstance(annotation, dict), f"{context}: expected an object")
        builtin = annotation.get("builtIn", 0)
        require(type(builtin) is int and builtin in (0, 1),
                f"{context}: builtIn must be 0 or 1")
        for flag in ("enable", "hide"):
            require(flag not in annotation or type(annotation[flag]) is bool,
                    f"{context}: {flag} must be a boolean")
        if builtin == 1:
            require(not seen_builtin, f"{context}: duplicate built-in annotation")
            seen_builtin = True
            require(annotation.get("type") == "dashboard",
                    f"{context}: expected built-in dashboard annotation")
            require(annotation.get("datasource") == GRAFANA,
                    f"{context}: expected built-in Grafana datasource {GRAFANA}")
        else:
            require(annotation.get("enable") is False,
                    f"{context}: additional queries must be disabled")
            # A visible toggle would let any viewer run the unvalidated query.
            require(annotation.get("hide") is True,
                    f"{context}: additional queries must hide their toggle")


def validate_dashboard(dashboard):
    """Validate this asset's shape and references, not the Grafana/LogQL schema."""
    require(isinstance(dashboard, dict), "dashboard must be an object")

    # Admit the entire decoded tree, including extensions, before semantic checks.
    for count, (value, depth, _, key) in enumerate(_walk_dashboard(dashboard), start=1):
        if count > MAX_JSON_NODES:
            raise ValueError(f"dashboard node count exceeds {MAX_JSON_NODES}")
        if ((isinstance(key, str) and SURROGATE.search(key))
                or (isinstance(value, str) and SURROGATE.search(value))):
            raise ValueError("dashboard text contains a Unicode surrogate")
        if isinstance(value, (dict, list)):
            require(depth <= MAX_NESTING,
                    f"dashboard nesting exceeds {MAX_NESTING} container levels")
        elif isinstance(value, float):
            require(math.isfinite(value), "nonfinite JSON number")
        elif type(value) is int and not -MAX_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER:
            raise ValueError("JSON integer outside the browser-safe integer range")

    require(dashboard.get("uid") == "logyard-home", "expected uid logyard-home")
    require(isinstance(dashboard.get("title"), str) and dashboard["title"].strip(),
            "dashboard needs a title")
    version = dashboard.get("schemaVersion")
    require(type(version) is int and version > 0, "schemaVersion must be a positive integer")
    require(dashboard.get("refresh") in ("10s", ""),
            "refresh must be 10s or an empty string")
    time_window = dashboard.get("time")
    require(isinstance(time_window, dict)
            and time_window.get("from") == "now-30m" and time_window.get("to") == "now",
            "time must specify from now-30m to now")
    check_annotations(dashboard.get("annotations", {}))
    templating = dashboard.get("templating")
    require(isinstance(templating, dict), "templating must be an object")
    variables = templating.get("list")
    require(isinstance(variables, list), "templating.list must be a list")
    require(len(variables) <= MAX_VARIABLES, f"variable count exceeds {MAX_VARIABLES}")
    names = set()
    for variable in variables:
        require(isinstance(variable, dict), "variable must be an object")
        name = variable.get("name")
        require(isinstance(name, str), "variable needs a valid name")
        require(len(name) <= MAX_VARIABLE_NAME_LENGTH,
                f"variable name exceeds {MAX_VARIABLE_NAME_LENGTH} characters")
        require(re.fullmatch(r"[A-Za-z_]\w*", name, re.ASCII), "variable needs a valid name")
        display_name = diagnostic_text(name)
        require(name not in BUILTINS, f"reserved variable name {display_name}")
        require(name not in names, f"duplicate variable {display_name}")
        names.add(name)
        require(variable.get("type") == "query", f"{display_name}: expected query variable")
        require(isinstance(variable.get("query"), str) and variable["query"].strip(),
                f"{display_name}: missing query")
        require(variable.get("datasource") == LOKI, f"{display_name}: expected Loki datasource {LOKI}")
        if name in SCOPED_FILTERS:
            refresh = variable.get("refresh")
            require(type(refresh) is int and refresh == 2,
                    f"{display_name}: refresh must be 2 (On Time Range Change)")
            require(variable.get("definition") == variable["query"],
                    f"{display_name}: definition must match query")
            for option in ("includeAll", "multi"):
                require(option not in variable or type(variable[option]) is bool,
                        f"{display_name}: {option} must be a boolean")
            require(variable.get("includeAll", False) or variable.get("multi", False),
                    f"{display_name}: enable multi or includeAll for literal regex escaping")
            all_value = variable.get("allValue")
            require(all_value is None or (isinstance(all_value, str) and all_value in ("", ".*")),
                    f"{display_name}: allValue must be empty or exactly .*")
    require(names.issuperset(SCOPED_FILTERS), "environment, host, service and level variables are required")

    query_fields = {(id(variable), "query") for variable in variables}

    def check_references(references):
        undefined = min((name for name in references if name not in names and name not in BUILTINS),
                        default=None)
        if undefined is not None:
            raise ValueError(f"undefined variable {diagnostic_text(undefined)}")

    def check_query_references(query, context):
        references = set()
        check_reference_syntax(query, context, references=references)
        uncommented = without_query_comments(query)
        check_references(references if uncommented == query else variable_references(uncommented))
        return references

    dependencies = {}
    for variable in variables:
        name, query = variable["name"], variable["query"]
        references = check_query_references(query, f"variable {diagnostic_text(name)}: invalid query")
        # Grafana resolves declared references in comments too.
        dependencies[name] = references & names

    panel_ids = set()
    visible_panel_ids = set()
    layout_scopes = []

    def check_panels(panels, *, visible):
        require(isinstance(panels, list), "panels must be a list")
        if panels:
            layout_scopes.append(panels)
        for panel_index, panel in enumerate(panels):
            require(isinstance(panel, dict), "panel must be an object")
            panel_id = panel.get("id")
            require(type(panel_id) is int and panel_id > 0 and panel_id not in panel_ids,
                    f"invalid or duplicate panel id at index {panel_index}")
            panel_ids.add(panel_id)
            if visible:
                visible_panel_ids.add(panel_id)
            required_type = SPECIALIZED_PANEL_TYPES.get(panel_id)
            panel_id = diagnostic_text(panel_id)
            require(len(panel_ids) <= MAX_PANELS,
                    f"panel count exceeds {MAX_PANELS}")
            for key in ("title", "type"):
                require(isinstance(panel.get(key), str) and panel[key].strip(),
                        f"panel {panel_id}: missing {key}")
            panel_type = panel["type"]
            if required_type is not None:
                require(panel_type == required_type,
                        f"panel {panel_id}: requires type {required_type}")
            if panel_type not in QUERY_MODES and panel_type not in NON_QUERY_PANEL_TYPES:
                raise ValueError(f"panel {panel_id}: unsupported panel type {diagnostic_text(panel_type)}")
            expected_mode = QUERY_MODES.get(panel_type)
            if panel_type == "row":
                require(type(panel.get("collapsed")) is bool,
                        f"panel {panel_id}: row collapsed must be a boolean")
            if panel_type in NON_QUERY_PANEL_TYPES:
                require(panel.get("targets", []) == [],
                        f"panel {panel_id}: {panel_type} must not declare targets")
            if "panels" in panel:
                require(panel["type"] == "row",
                        f"panel {panel_id}: only rows may store children")
                require(isinstance(panel["panels"], list), "panels must be a list")
                require(panel["collapsed"] or not panel["panels"],
                        f"panel {panel_id}: expanded row children must be top-level")
            grid = panel.get("gridPos")
            require(isinstance(grid, dict) and all(
                type(grid.get(key)) is int for key in ("x", "y", "w", "h")
            ), f"panel {panel_id}: gridPos needs integer x, y, w, h")
            x, y, w, h = (grid[key] for key in ("x", "y", "w", "h"))
            require(x >= 0 and y >= 0 and w > 0 and h > 0 and x + w <= GRID_COLUMNS,
                    f"panel {panel_id}: gridPos must fit the {GRID_COLUMNS}-column grid")
            require(y + h <= MAX_SAFE_INTEGER,
                    f"panel {panel_id}: gridPos bottom exceeds the browser-safe integer limit")
            if expected_mode is not None:
                check_panel_time_window(panel, panel_id)
                require(panel.get("datasource") == LOKI,
                        f"panel {panel_id}: expected Loki datasource {LOKI}")
                targets = panel.get("targets")
                require(isinstance(targets, list) and targets, f"panel {panel_id}: missing targets")
                ref_ids = set()
                for target in targets:
                    require(isinstance(target, dict), f"panel {panel_id}: target must be an object")
                    require(target.get("datasource") == LOKI,
                            f"panel {panel_id}: expected target datasource {LOKI}")
                    for key in ("expr", "refId"):
                        require(isinstance(target.get(key), str) and target[key].strip(),
                                f"panel {panel_id}: missing target {key}")
                    ref_id = target["refId"]
                    if ref_id != ref_id.strip():
                        raise ValueError(f"panel {panel_id}: target refId must not have surrounding whitespace")
                    require(TARGET_REF_ID.fullmatch(ref_id),
                            f"panel {panel_id}: invalid target refId "
                            "(use 1 to 64 ASCII letters, digits, underscores or hyphens)")
                    query_fields.add((id(target), "expr"))
                    references = check_query_references(target["expr"], f"panel {panel_id}: invalid target")
                    if ref_id in ref_ids:
                        raise ValueError(
                            f"panel {panel_id}: duplicate target refId {diagnostic_text(ref_id)}"
                        )
                    ref_ids.add(ref_id)
                    require("hide" not in target or type(target["hide"]) is bool,
                            f"panel {panel_id}: target hide must be a boolean")
                    mode = target.get("queryType")
                    require(mode in ("instant", "range"),
                            f"panel {panel_id}: target queryType must be instant or range")
                    require(mode == expected_mode,
                            f"panel {panel_id}: {diagnostic_text(panel_type)} target queryType must be {expected_mode}")
                    check_target_scope(panel, target, names, references=references)
                visible_targets = sum(not target.get("hide", False) for target in targets)
                require(visible_targets, f"panel {panel_id}: needs at least one visible target")
                require(panel["id"] != 3 or visible_targets == 1,
                        f"panel {panel_id}: error count needs exactly one visible target")
                # Each target ranks its own top 8; two would break the bound and order.
                require(panel["id"] != 11 or visible_targets == 1,
                        f"panel {panel_id}: error ranking needs exactly one visible target")
            if "panels" in panel:
                check_panels(panel["panels"], visible=False)

    panels = dashboard.get("panels")
    require(isinstance(panels, list) and panels, "dashboard panels must be a nonempty list")
    check_panels(panels, visible=True)
    for value, _, owner, key in _walk_dashboard(dashboard):
        if isinstance(value, str) and (owner, key) not in query_fields:
            check_references(variable_references(value))

    # Check only siblings in each layout, after admitting the global panel
    # budget. Saved children occupy their own grid, separate from their header
    # and visible panels; expanded row children already live at the top level.
    for siblings in layout_scopes:
        columns = [[] for _ in range(GRID_COLUMNS)]
        for index, panel in enumerate(siblings):
            x, y, w, h = (panel["gridPos"][key] for key in ("x", "y", "w", "h"))
            interval = (y, y + h, index)
            for column in range(x, x + w):
                columns[column].append(interval)
        for intervals in columns:
            intervals.sort(key=lambda interval: interval[0])
            # With positive heights, any overlap implies an overlapping
            # adjacent pair in top-edge order.
            for (_, bottom, previous_index), (top, _, index) in pairwise(intervals):
                if top < bottom:
                    first, second = sorted((previous_index, index))
                    raise ValueError(
                        f"panels {diagnostic_text(siblings[first]['id'])} "
                        f"and {diagnostic_text(siblings[second]['id'])} overlap"
                    )

    for panel_id in SPECIALIZED_PANEL_TYPES:
        require(panel_id in panel_ids, f"missing required panel {panel_id}")
        require(panel_id in visible_panel_ids,
                f"required panel {panel_id} is hidden in a collapsed row")

    active = set()
    visited = set()

    for name in sorted(names):
        if name in visited:
            continue
        active.add(name)
        stack = [(name, iter(sorted(dependencies[name])))]
        while stack:
            current, children = stack[-1]
            dependency = next(children, None)
            if dependency is None:
                stack.pop()
                active.remove(current)
                visited.add(current)
            elif dependency in active:
                cycle_start = next(index for index, (name, _) in enumerate(stack)
                                   if name == dependency)
                preview_end = cycle_start + 4
                path = [diagnostic_text(name) for name, _ in stack[cycle_start:preview_end]]
                if len(stack) > preview_end:
                    path.append("...")
                path.append(diagnostic_text(dependency))
                raise ValueError("variable dependency cycle: " + " -> ".join(path))
            elif dependency not in visited:
                active.add(dependency)
                stack.append((dependency, iter(sorted(dependencies[dependency]))))

    for variable in variables:
        check_variable_query_scope(variable, names, references=dependencies[variable["name"]])


def write_cli_line(stream, message):
    if stream is None:
        return False
    try:
        print(message, file=stream, flush=True)
    except (OSError, ValueError):
        # Close the failed stream so interpreter shutdown cannot retry its buffer.
        with suppress(OSError, ValueError):
            stream.close()
        return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", nargs="?", type=Path, default=DEFAULT_PATH)
    path = parser.parse_args().path
    try:
        validate_dashboard(json.loads(read_asset(path),
                                      object_pairs_hook=unique_object,
                                      parse_constant=reject_constant))
    except (OSError, UnicodeError, ValueError, RecursionError) as error:
        if isinstance(error, RecursionError):
            error = "dashboard nesting is too deep"
        prefix = f"Invalid dashboard {diagnostic_text(str(path))}: "
        message = diagnostic_text(str(error), MAX_DIAGNOSTIC_BYTES - len(prefix) - 1)
        write_cli_line(sys.stderr, prefix + message)
        return 1
    receipt = f"Valid dashboard: {diagnostic_text(str(path))}"
    return 0 if write_cli_line(sys.stdout, receipt) else 1


if __name__ == "__main__":
    sys.exit(main())
