"""Offline selector contracts; no Loki or Grafana instance is needed."""

from collections import Counter
import copy
import json
from pathlib import Path
import re
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from scripts.check_dashboard import (
    check_scoped_interpolation, require, selector_matchers, stream_selectors, validate_dashboard,
    without_query_comments,
)


DASHBOARD = (
    Path(__file__).resolve().parents[1]
    / "deploy/grafana/dashboards/logyard/logyard-home.json"
)


def query_targets(panels):
    for panel in panels:
        for target in panel.get("targets", []):
            yield panel, target
        yield from query_targets(panel.get("panels", []))


class ErrorExploreTests(unittest.TestCase):
    def test_panel_menu_destination(self):
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        panel = next(p for p in dashboard["panels"] if p["id"] == 9)
        self.assertIn("Explore", panel["description"])
        variables = {v["name"]: v for v in dashboard["templating"]["list"]}
        target, = panel["targets"]
        captures = Path(__file__).with_name("fixtures") / "error-explore.json"
        for case in json.loads(captures.read_text(encoding="utf-8")):
            selected = case["selection"]
            with self.subTest(selected=selected):
                url = urlsplit(case["href"])
                self.assertEqual(url.path, "/explore")
                params = parse_qs(url.query, strict_parsing=True)
                self.assertEqual(params["schemaVersion"], ["1"])
                pane, = json.loads(params["panes"][0]).values()
                self.assertEqual(pane["datasource"], panel["datasource"]["uid"])
                expected_range = ({"from": "1700000000000", "to": "1700000900000"}
                                  if selected["host"] is None else {"from": "now-6h", "to": "now-1h"})
                self.assertEqual(pane["range"], expected_range)
                query, = pane["queries"]
                # Build the expected target from the provisioned panel, including
                # all static matchers and anything following the selector.
                expr = target["expr"]
                for name in ("environment", "host", "service"):
                    choice = selected[name]
                    variable = variables[name]
                    if choice is None:
                        self.assertTrue(variable["includeAll"])
                        pattern = variable["allValue"]
                    else:
                        if isinstance(choice, list):
                            self.assertTrue(variable["multi"])
                        literals = choice if isinstance(choice, list) else [choice]
                        regex = "|".join(re.sub(r"([\\.$^*{}\[\]+?()|])", r"\\\1", value)
                                         for value in literals)
                        pattern = json.dumps(regex, ensure_ascii=False)[1:-1]
                    expr = expr.replace("$" + name, pattern)
                self.assertEqual(query, dict(target, expr=expr))


class DashboardQueryModeTests(unittest.TestCase):
    def test_every_target_needs_a_supported_query_mode(self):
        for nested in (False, True):
            for mode in (None, "", "both", "invalid", True, [], {}):
                for hidden in (False, True):
                    with self.subTest(nested=nested, mode=mode, hidden=hidden):
                        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                        panel = dashboard["panels"][1]
                        target = copy.deepcopy(panel["targets"][0])
                        target.update(refId="B", hide=hidden)
                        if mode is None:
                            target.pop("queryType")
                        else:
                            target["queryType"] = mode
                        panel["targets"].append(target)
                        if nested:
                            dashboard["panels"][1] = dict(
                                id=100, title="Row", type="row", collapsed=True,
                                gridPos=dict(x=0, y=10, w=6, h=4), panels=[panel],
                            )
                        with self.assertRaisesRegex(ValueError, "queryType"):
                            validate_dashboard(dashboard)

    def test_query_modes_match_current_panel_roles(self):
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        for index, panel in enumerate(dashboard["panels"]):
            for target_index, target in enumerate(panel.get("targets", [])):
                expected = "range" if panel["type"] in ("logs", "timeseries") else "instant"
                with self.subTest(panel=panel["title"]):
                    self.assertEqual(target["queryType"], expected)
                    wrong = copy.deepcopy(dashboard)
                    wrong["panels"][index]["targets"][target_index]["queryType"] = (
                        "instant" if expected == "range" else "range"
                    )
                    with self.assertRaisesRegex(ValueError, "queryType"):
                        validate_dashboard(wrong)


class DashboardQueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        cls.queries = [
            (panel, target["expr"])
            for panel, target in query_targets(dashboard["panels"])
        ]

    def test_filter_policy(self):
        for panel, query in self.queries:
            with self.subTest(panel=panel["title"]):
                self.assertIn('source_type=~"journald|file"', query)
                self.assertIn('host=~"$host"', query)
                self.assertIn('service=~"$service"', query)
                if panel["id"] in (3, 9, 11):
                    self.assertNotIn("$level", query)
                    self.assertIn('level=~"error|critical|alert|emerg"', query)
                elif panel["id"] == 7:
                    self.assertNotIn("$level", query)
                else:
                    self.assertIn('level=~"$level"', query)

    def test_summary_selectors_on_synthetic_streams(self):
        # One line per stream, all within the same 15-minute window.
        # journald and file streams are selected; another source never is.
        streams = [
            dict(environment="prod", host=host, service=service, level=level, source_type=source_type)
            for host in ("host-a", "host-b")
            for service in ("service-a", "service-b")
            for level in ("info", "error")
            for source_type in ("journald", "file", "other")
        ]
        summaries = {
            "Active Services (15m)": "service",
            "Active Hosts (15m)": "host",
            "Top Services (15m)": "service",
            "Top Hosts (15m)": "host",
        }
        for host, service, level, expected_lines in (
            ("host-a", "service-a", "info", 2),
            ("host-b", "service-b", ".*", 4),
            (".*", ".*", ".*", 16),
        ):
            variables = dict(environment=".*", host=host, service=service, level=level)
            for panel, query in self.queries:
                title = panel["title"]
                if title not in summaries:
                    continue
                group = summaries[title]
                with self.subTest(panel=title, variables=variables):
                    # Evaluate only this dashboard's simple label matchers,
                    # not LogQL aggregation or Grafana interpolation.
                    selector = re.search(r"\{([^{}]+)\}", query)[1]
                    matchers = re.findall(r'(\w+)(=~|=)"([^"]*)"', selector)
                    selected = streams
                    for label, operator, value in matchers:
                        value = variables.get(value[1:], value) if value.startswith("$") else value
                        selected = [
                            stream for stream in selected
                            if (re.fullmatch(value, stream[label]) is not None
                                if operator == "=~" else stream[label] == value)
                        ]
                    self.assertEqual(len(selected), expected_lines)
                    self.assertEqual(Counter(stream["source_type"] for stream in selected),
                                     Counter(journald=expected_lines // 2, file=expected_lines // 2))
                    expected_groups = 2 if host == ".*" else 1
                    self.assertEqual(len({stream[group] for stream in selected}), expected_groups)

    def test_environment_scopes_every_panel_on_shared_services(self):
        streams = [
            dict(environment=env, host="host-a", service="shared", level=level, source_type=source)
            for env in ("prod.eu", "prodXeu")
            for level in ("info", "error")
            for source in ("journald", "file", "other")
        ]
        for panel, query in self.queries:
            levels = {"error"} if panel["id"] in (3, 9, 11) else (
                {"error", "info"} if panel["id"] == 7 else {"info"})
            for data in (streams, streams[:6]):
                for env in (None, "prod.eu", "prodXeu"):
                    with self.subTest(panel=panel["title"], env=env, streams=len(data)):
                        values = dict(environment=re.escape(env) if env else ".*",
                                      host=".*", service="shared", level="info")
                        for i, selector in enumerate(stream_selectors(query)):
                            selected_levels = {"info", "error"} if panel["id"] == 3 and i == 1 else levels
                            expected = [s for s in data if (env is None or s["environment"] == env)
                                        and s["level"] in selected_levels
                                        and s["source_type"] in ("journald", "file")]
                            selected = data
                            for label, op, value in selector_matchers(selector, "test"):
                                self.assertEqual(op, "=~")
                                regex = values[value[1:]] if value.startswith("$") else value
                                selected = [s for s in selected if re.fullmatch(regex, s[label])]
                            self.assertEqual(selected, expected)


TOP_HOSTS_ID = 10
TOP_HOSTS_EXPR = (
    'sort_desc(topk(8, sum by (host) (count_over_time({source_type=~"journald|file", environment=~"$environment", '
    'host=~"$host", service=~"$service", level=~"$level"}[15m]))))'
)
# The ranking shape shared by Top Services and Top Hosts: a bounded instant
# ranking of line counts per label value over a fixed window.
RANKING = re.compile(
    r"topk\((?P<limit>\d+), sum by \((?P<group>\w+)\) "
    r"\(count_over_time\(\{(?P<selector>[^{}]+)\}\[(?P<window>\w+)\]\)\)\)"
)


def rank(query, streams, variables):
    """Evaluate a RANKING query over weighted synthetic streams.

    Only this dashboard's simple label matchers and the topk/sum/count shape are
    modelled; ties keep the stream order. Like Loki, topk alone only selects the
    series and returns them by label; sort_desc orders them by count. Returns
    (label value, lines) pairs.
    """
    ordered = query.startswith("sort_desc(") and query.endswith(")")
    if ordered:
        query = query[len("sort_desc("):-1]
    ranking = RANKING.fullmatch(query)
    totals = Counter()
    for stream in streams:
        if all((re.fullmatch(variables.get(value[1:], value) if value.startswith("$") else value,
                             stream[label]) is not None
                if operator == "=~" else stream[label] == value)
               for label, operator, value in selector_matchers(ranking["selector"], "test")):
            totals[stream[ranking["group"]]] += stream["lines"]
    top = totals.most_common(int(ranking["limit"]))
    return top if ordered else sorted(top)


class TopHostsPanelTests(unittest.TestCase):
    """Offline contract of the bounded Top Hosts ranking (panel 10)."""

    def setUp(self):
        self.dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        self.panels = {panel["id"]: panel for panel in self.dashboard["panels"]}
        self.panel = self.panels[TOP_HOSTS_ID]

    def test_panel_id_type_and_grid(self):
        self.assertEqual(self.panel["title"], "Top Hosts (15m)")
        self.assertEqual(self.panel["type"], "bargauge")
        self.assertEqual(self.panel["datasource"], dict(type="loki", uid="logyard-loki"))
        # Next to Top Services; Log Volume by Level moves below at full width.
        self.assertEqual(self.panel["gridPos"], dict(x=12, y=14, w=12, h=8))
        self.assertEqual(self.panels[6]["gridPos"], dict(x=0, y=14, w=12, h=8))
        self.assertEqual(self.panels[7]["gridPos"], dict(x=0, y=22, w=24, h=8))
        self.assertNotIn("timeFrom", self.panel)
        self.assertNotIn("timeShift", self.panel)

    def test_query_contract(self):
        [target] = self.panel["targets"]
        self.assertEqual(target["expr"], TOP_HOSTS_EXPR)
        self.assertEqual(target["queryType"], "instant")
        self.assertEqual(target["legendFormat"], "{{host}}")
        self.assertEqual(target["datasource"], dict(type="loki", uid="logyard-loki"))
        self.assertFalse(target.get("hide", False))
        ranking = RANKING.fullmatch(target["expr"].removeprefix("sort_desc(").removesuffix(")"))
        # Bounded rows and window keep the extra query cheap at the 10s refresh.
        self.assertEqual((ranking["limit"], ranking["group"], ranking["window"]), ("8", "host", "15m"))
        # Derived from Top Services: same filters, bound and window, grouped by host.
        [services] = self.panels[6]["targets"]
        self.assertEqual(target["expr"].replace("by (host)", "by (service)", 1), services["expr"])

    def test_window_and_unit_are_named(self):
        self.assertIn("(15m)", self.panel["title"])
        self.assertEqual(self.panel["fieldConfig"]["defaults"]["unit"], "short")
        description = self.panel["description"]
        for text in ("15 minutes", "log lines", "8 busiest hosts"):
            self.assertIn(text, description)
        notes = self.panels[1]["options"]["content"]
        self.assertIn("Top Hosts count log lines in the 15 minutes", notes)
        self.assertIn("show at most 8 entries", notes)

    def test_synthetic_hosts_rank_by_lines_and_follow_the_service(self):
        streams = [
            dict(environment="prod", host="host-a", service="service-a", level="info", source_type="journald", lines=5),
            dict(environment="prod", host="host-a", service="service-b", level="info", source_type="file", lines=1),
            dict(environment="prod", host="host-b", service="service-a", level="error", source_type="journald", lines=2),
            dict(environment="prod", host="host-b", service="service-b", level="info", source_type="file", lines=7),
            # Never selected: outside the journald/file source scope.
            dict(environment="prod", host="host-c", service="service-a", level="info", source_type="other", lines=50),
        ]
        expr = self.panel["targets"][0]["expr"]
        everything = dict(environment=".*", host=".*", service=".*", level=".*")
        self.assertEqual(rank(expr, streams, everything), [("host-b", 9), ("host-a", 6)])
        # Selecting a service restricts the same ranking and can reorder it.
        self.assertEqual(rank(expr, streams, dict(everything, service="service-a")),
                         [("host-a", 5), ("host-b", 2)])
        self.assertEqual(rank(expr, streams, dict(everything, service="service-b")),
                         [("host-b", 7), ("host-a", 1)])
        self.assertEqual(rank(expr, streams, dict(everything, level="error")), [("host-b", 2)])
        self.assertEqual(rank(expr, streams, dict(everything, host="host-a")), [("host-a", 6)])
        # Top Services orders its bars the same way.
        [services] = self.panels[6]["targets"]
        self.assertEqual(rank(services["expr"], streams, everything), [("service-b", 8), ("service-a", 7)])

    def test_ranking_shows_at_most_eight_hosts(self):
        streams = [
            dict(environment="prod", host=f"host-{index:02}", service="service-a", level="info",
                 source_type="journald", lines=index)
            for index in range(1, 13)
        ]
        ranked = rank(self.panel["targets"][0]["expr"], streams,
                      dict(environment=".*", host=".*", service=".*", level=".*"))
        self.assertEqual([host for host, _ in ranked], [f"host-{index:02}" for index in range(12, 4, -1)])


class ErrorCountTests(unittest.TestCase):
    def setUp(self):
        self.dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        self.panel = next(p for p in self.dashboard["panels"] if p["id"] == 3)
        [self.target] = self.panel["targets"]

    def test_scoped_windows(self):
        count = r"sum\(count_over_time\(\{([^{}]+)\}\[15m\]\)\)"
        query = re.fullmatch(count + r" or " + count + r" \* 0", self.target["expr"])
        self.assertIsNotNone(query)
        errors, traffic = [selector_matchers(selector, "test") for selector in query.groups()]
        variables = dict(environment="prod", host="a", service="web", level="info")
        info = dict(variables, source_type="file")
        outside = [dict(info, **{label: "other"}, level="critical")
                   for label in ("environment", "host", "service", "source_type")]

        def sample(matchers, lines):
            hits = sum(all(op == "=~" and re.fullmatch(variables.get(value[1:], value), line[label])
                           for label, op, value in matchers) for line in lines)
            return hits or None

        for window, expected in (([info], 0), ([info, dict(info, level="alert"),
                                                dict(info, level="error", source_type="journald")], 2),
                                 ([], None)):
            with self.subTest(expected=expected):
                lines = window + outside
                measured = sample(errors, lines)
                delivered = sample(traffic, lines)
                fallback = None if delivered is None else delivered * 0
                self.assertEqual(measured if measured is not None else fallback, expected)

    def test_checker_requires_traffic_backed_zero(self):
        original = self.target["expr"]
        errors, _, traffic = original.partition(" or ")
        selectors = "expected error and traffic selectors"
        shape = "expected error count or zero from traffic over 15m"
        scope = "must have the same scope"
        for broken, diagnostic in (
            (errors, selectors),
            (errors + " or vector(0)", selectors),
            (original.replace(" * 0", " * 1"), shape),
            (errors + " or " + traffic.replace("[15m]", "[5m]"), shape),
            (errors + " or " + traffic.replace("{", '{level="info", '), scope),
            (original.replace("{", '{region="local", ', 1), scope),
            (original.replace("{", '{region="\\x65ast", ', 1).replace(" or sum(count_over_time({",
                                                                    " or sum(count_over_time({region=`\\x65ast`, "),
             scope),
        ):
            with self.subTest(broken=broken):
                self.target["expr"] = broken
                with self.assertRaisesRegex(ValueError, diagnostic):
                    validate_dashboard(self.dashboard)
        # The scope repeats verbatim, so even an equivalent delimiter is rejected.
        self.target["expr"] = errors + " or " + traffic.replace('source_type=~"journald|file"',
                                                                "source_type=~`journald|file`")
        with self.assertRaisesRegex(ValueError, scope):
            validate_dashboard(self.dashboard)


class TopErrorServicesTests(unittest.TestCase):
    def setUp(self):
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        self.panels = {panel["id"]: panel for panel in dashboard["panels"]}
        [self.target] = self.panels[11]["targets"]

    def test_error_ranking_appears_above_the_log_lists(self):
        panel = self.panels[11]
        self.assertEqual(panel["title"], "Top Error Services (15m)")
        self.assertEqual(panel["fieldConfig"]["defaults"]["unit"], "short")
        self.assertEqual(panel["gridPos"], dict(x=0, y=30, w=24, h=8))
        self.assertEqual(self.panels[8]["gridPos"]["y"], 38)
        self.assertEqual(self.panels[9]["gridPos"]["y"], 50)
        self.assertIn("No entries means no matching errors", panel["description"])

    def test_instant_ranking_counts_the_same_lines_as_errors(self):
        [errors] = self.panels[3]["targets"]
        inner = self.target["expr"].removeprefix("sort_desc(").removesuffix(")")
        self.assertEqual(self.target["expr"], f"sort_desc({inner})")
        ranking = RANKING.fullmatch(inner)
        self.assertIsNotNone(ranking)
        self.assertEqual((ranking["group"], ranking["limit"], ranking["window"]),
                         ("service", "8", "15m"))
        self.assertEqual(errors["expr"].partition(" or ")[0], 'sum(count_over_time({' + ranking["selector"] + '}[15m]))')
        self.assertEqual(self.target["legendFormat"], "{{service}}")
        self.assertEqual(self.target["queryType"], "instant")

    def test_ranking_filters_then_sums_errors_per_service(self):
        streams = [
            dict(environment="prod", host="a", service=f"svc-{i}", level="error", source_type="journald", lines=i)
            for i in range(1, 10)
        ]
        streams.extend([
            dict(environment="prod", host="a", service="svc-1", level="critical", source_type="file", lines=4),
            dict(environment="prod", host="b", service="svc-1", level="alert", source_type="journald", lines=2),
            dict(environment="prod", host="b", service="svc-1", level="emerg", source_type="file", lines=4),
            dict(environment="prod", host="a", service="chatty", level="info", source_type="file", lines=500),
            dict(environment="prod", host="b", service="other", level="error", source_type="other", lines=300),
        ])
        query = self.target["expr"]
        filters = dict(environment=".*", host=".*", service=".*", level="info")
        self.assertEqual(rank(query, streams, filters), [("svc-1", 11)] + [
            (f"svc-{i}", i) for i in range(9, 2, -1)
        ])
        self.assertEqual(rank(query, streams, dict(filters, host="b")), [("svc-1", 6)])
        self.assertEqual(rank(query, streams, dict(filters, service="svc-2")), [("svc-2", 2)])
        self.assertEqual(rank(query, streams, dict(filters, service="chatty")), [])


class DashboardVariableQueryTests(unittest.TestCase):
    def setUp(self):
        self.dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))

    def test_scoped_dropdowns_require_time_range_refresh(self):
        validate_dashboard(self.dashboard)
        for index, original in enumerate(self.dashboard["templating"]["list"]):
            name = original["name"]
            for value in (0, 1, "2", 2.0, None):
                with self.subTest(name=name, refresh=value):
                    dashboard = copy.deepcopy(self.dashboard)
                    dashboard["templating"]["list"][index]["refresh"] = value
                    with self.assertRaisesRegex(ValueError, f"^{name}: refresh must be 2"):
                        validate_dashboard(dashboard)
        del self.dashboard["templating"]["list"][2]["refresh"]
        with self.assertRaisesRegex(ValueError, "^service: refresh must be 2"):
            validate_dashboard(self.dashboard)

    def test_scoped_dropdown_definitions_must_match_their_queries(self):
        validate_dashboard(self.dashboard)
        for index, original in enumerate(self.dashboard["templating"]["list"]):
            name = original["name"]
            for definition in (f"label_values({name})", original["query"] + " ", "$missing", None, {}):
                with self.subTest(name=name, definition=definition):
                    dashboard = copy.deepcopy(self.dashboard)
                    dashboard["templating"]["list"][index]["definition"] = definition
                    with self.assertRaisesRegex(ValueError, f"^{name}: definition must match query$"):
                        validate_dashboard(dashboard)
        del self.dashboard["templating"]["list"][2]["definition"]
        with self.assertRaisesRegex(ValueError, "^service: definition must match query$"):
            validate_dashboard(self.dashboard)

    def test_scoped_custom_all_values_are_allowlisted(self):
        for index in range(4):
            for value in ('"} or {source_type="other', ".+", "$host", " .*", 0, False, [], {}):
                with self.subTest(index=index, value=value):
                    dashboard = copy.deepcopy(self.dashboard)
                    dashboard["templating"]["list"][index]["allValue"] = value
                    with self.assertRaisesRegex(ValueError, "allValue"):
                        validate_dashboard(dashboard)
            for value in (None, "", ".*"):
                dashboard = copy.deepcopy(self.dashboard)
                dashboard["templating"]["list"][index]["allValue"] = value
                validate_dashboard(dashboard)
            dashboard = copy.deepcopy(self.dashboard)
            del dashboard["templating"]["list"][index]["allValue"]
            validate_dashboard(dashboard)

    def test_scoped_boolean_options_must_enable_literal_escaping(self):
        for index in range(4):
            for key in ("includeAll", "multi"):
                for value in (None, 0, 1, "false", [], {}):
                    with self.subTest(index=index, key=key, value=value):
                        dashboard = copy.deepcopy(self.dashboard)
                        dashboard["templating"]["list"][index][key] = value
                        with self.assertRaisesRegex(ValueError, key + " must be a boolean"):
                            validate_dashboard(dashboard)
            for multi, include_all in ((True, False), (False, True), (True, True)):
                dashboard = copy.deepcopy(self.dashboard)
                dashboard["templating"]["list"][index].update(multi=multi, includeAll=include_all)
                validate_dashboard(dashboard)
            dashboard = copy.deepcopy(self.dashboard)
            dashboard["templating"]["list"][index].update(multi=False, includeAll=False)
            with self.assertRaisesRegex(ValueError, "enable multi or includeAll"):
                validate_dashboard(dashboard)
            for key in ("multi", "includeAll"):
                del dashboard["templating"]["list"][index][key]
            with self.assertRaisesRegex(ValueError, "enable multi or includeAll"):
                validate_dashboard(dashboard)

    def test_dropdowns_require_journald_and_each_parent_filter(self):
        for index, original in enumerate(self.dashboard["templating"]["list"]):
            body = stream_selectors(original["query"])[0]
            for matcher in body.split(", "):
                with self.subTest(variable=original["name"], missing=matcher):
                    dashboard = copy.deepcopy(self.dashboard)
                    variable = dashboard["templating"]["list"][index]
                    # Replace rather than delete, so a selector never becomes empty
                    # and the exact missing-filter diagnostic is asserted.
                    remaining = ", ".join('unrelated="synthetic"' if part == matcher else part
                                          for part in body.split(", "))
                    query = original["query"].replace(body, remaining)
                    variable.update(query=query, definition=query)
                    label = matcher.split("=")[0]
                    with self.assertRaisesRegex(ValueError, f"variable .*query scope: expected {label} filter"):
                        validate_dashboard(dashboard)

    def test_source_scope_must_be_exactly_journald_or_file(self):
        scope = 'source_type=~"journald|file"'
        validate_dashboard(self.dashboard)
        for replacement in ('source_type="journald"', 'source_type="file"',
                            'source_type=~"journald"', 'source_type=~"file"',
                            'source_type=~"file|journald"', 'source_type=~"journald|file|other"',
                            'source_type=~".+"', 'source_type!~"other"', 'source_type="other"',
                            'unrelated="synthetic"'):
            for kind in ("panel", "dropdown"):
                with self.subTest(replacement=replacement, kind=kind):
                    dashboard = copy.deepcopy(self.dashboard)
                    if kind == "panel":
                        target = dashboard["panels"][1]["targets"][0]
                        self.assertIn(scope, target["expr"])
                        target["expr"] = target["expr"].replace(scope, replacement)
                    else:
                        variable = dashboard["templating"]["list"][0]
                        self.assertIn(scope, variable["query"])
                        query = variable["query"].replace(scope, replacement)
                        variable.update(query=query, definition=query)
                    with self.assertRaisesRegex(ValueError, "query scope: expected source_type filter"):
                        validate_dashboard(dashboard)

    def test_dropdowns_reject_repeated_required_scope_labels(self):
        for index, name, label, duplicate in (
            (0, "environment", "source_type", 'source_type!="journald"'),
            (2, "service", "host", 'host!~"$host"'),
            (3, "level", "service", 'service!~"$service"'),
        ):
            with self.subTest(variable=name, label=label):
                dashboard = copy.deepcopy(self.dashboard)
                variable = dashboard["templating"]["list"][index]
                query = variable["query"].replace("}", f", {duplicate}}}", 1)
                variable.update(query=query, definition=query)
                with self.assertRaisesRegex(
                    ValueError, f"variable {name}: invalid query scope: repeated {label} matcher"
                ):
                    validate_dashboard(dashboard)

    def test_dropdown_query_must_return_its_own_label_from_one_selector(self):
        for index, original in enumerate(self.dashboard["templating"]["list"]):
            name = original["name"]
            for query in (
                f"label_values({name})",
                original["query"].replace(f", {name})", ", unrelated)"),
                original["query"] + ' or label_values({source_type="other"}, service)',
                'query_result({source_type=~"journald|file"})',
                'label_values("{source_type=\\"journald\\"}", ' + name + ')',
            ):
                with self.subTest(variable=name, query=query):
                    dashboard = copy.deepcopy(self.dashboard)
                    dashboard["templating"]["list"][index].update(query=query, definition=query)
                    with self.assertRaisesRegex(ValueError, "variable .*query scope"):
                        validate_dashboard(dashboard)

    def test_dropdown_parent_matchers_cannot_be_spoofed_or_use_raw(self):
        original = self.dashboard["templating"]["list"][2]["query"]
        for replacement in ('host=~".*"', 'host="$host"', 'other=~"$host"',
                            'extra=`host=~"$host"`', 'host=~"${host:raw}"',
                            'host=~"[[host:text]]"', 'host=~"prefix-$host"'):
            with self.subTest(replacement=replacement):
                dashboard = copy.deepcopy(self.dashboard)
                query = original.replace('host=~"$host"', replacement)
                dashboard["templating"]["list"][2].update(query=query, definition=query)
                with self.assertRaisesRegex(ValueError, "variable service:.*query scope"):
                    validate_dashboard(dashboard)

    def test_dropdowns_allow_default_formats_and_whitespace(self):
        for template, quote in (("${name}", '"'), ("${{{name}}}", '"'), ("[[{name}]]", '"')):
            with self.subTest(template=template):
                dashboard = copy.deepcopy(self.dashboard)
                for variable in dashboard["templating"]["list"]:
                    query = variable["query"].replace('"', quote)
                    for name in ("environment", "host", "service"):
                        query = query.replace(f"${name}", template.format(name=name))
                    query = " \n" + query.replace("label_values(", "label_values( \n ") + " \n"
                    variable.update(query=query, definition=query)
                validate_dashboard(dashboard)

    def test_dropdown_choices_on_synthetic_streams_follow_parents(self):
        streams = [
            dict(environment="prod.eu", host="host-a", service="shared", level="info", source_type="journald"),
            dict(environment="prod.eu", host="host-a", service="a-only", level="error", source_type="journald"),
            dict(environment="prod.eu", host="host-a", service="traefik-access", level="info", source_type="file"),
            dict(environment="prod.eu", host="host-b", service="b-only", level="debug", source_type="journald"),
            # A host with file sources only, such as studio's launchd agents.
            dict(environment="prod.eu", host="files-only", service="agent", level="warning", source_type="file"),
            dict(environment="prod.eu", host="files-only", service="agent", level="trace", source_type="other"),
            dict(environment="prod.eu", host="host-c", service="other-source", level="trace", source_type="other"),
            dict(environment="test", host="host-a", service="shared", level="debug", source_type="file"),
        ]
        hosts = {"host-a", "host-b", "files-only"}
        validate_dashboard(self.dashboard)
        for selected_values, expected in (
            (dict(environment="test", host="host-a", service="shared"),
             dict(environment={"prod.eu", "test"}, host={"host-a"}, service={"shared"}, level={"debug"})),
            (dict(environment="prod.eu", host="host-a", service="a-only"),
             dict(environment={"prod.eu", "test"}, host=hosts, service={"shared", "a-only", "traefik-access"}, level={"error"})),
            (dict(environment="prod.eu", host="host-a", service="traefik-access"),
             dict(environment={"prod.eu", "test"}, host=hosts, service={"shared", "a-only", "traefik-access"}, level={"info"})),
            (dict(environment="prod.eu", host="files-only", service="agent"),
             dict(environment={"prod.eu", "test"}, host=hosts, service={"agent"}, level={"warning"})),
        ):
            self.assert_dropdown_choices(streams, selected_values, expected)

    def assert_dropdown_choices(self, streams, selected_values, expected):
        for variable in self.dashboard["templating"]["list"]:
            with self.subTest(variable=variable["name"], selected=selected_values):
                matchers = selector_matchers(stream_selectors(variable["query"])[0], "test")
                selected = streams
                for label, operator, value in matchers:
                    value = (re.escape(selected_values[value[1:]])
                             if value.startswith("$") else value)
                    selected = [stream for stream in selected
                                if (re.fullmatch(value, stream[label]) is not None
                                    if operator == "=~" else stream[label] == value)]
                self.assertEqual({stream[variable["name"]] for stream in selected},
                                 expected[variable["name"]])


class DashboardInterpolationOracleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).parent / "fixtures/loki-interpolation.json"
        cls.cases = json.loads(path.read_text(encoding="utf-8"))["cases"]

    def test_default_literal_choices_agree_with_real_loki_matchers(self):
        positive_names = {"backtick", "backslash", "regex", "multi", "custom-all", "default-all"}
        positive = [case for case in self.cases if not case["raw"] and case["name"] in positive_names]
        self.assertEqual({case["name"] for case in positive}, positive_names)
        for case in positive:
            with self.subTest(case=case["name"]):
                self.assertTrue(case["parse_ok"])
                # Decode only the captured selector's string literals; the real
                # LogQL parse and RE2 matches were captured independently in Go.
                matchers = selector_matchers(stream_selectors(case["expr"])[0], "oracle")
                decoded = [(label, op, json.loads('"' + value + '"'))
                           for label, op, value in matchers]
                self.assertEqual({label: value for label, _, value in decoded}, case["patterns"])
                matches = [index for index, stream in enumerate(case["streams"])
                           if all((re.fullmatch(value, stream[label]) is not None
                                   if op == "=~" else value == stream[label])
                                  for label, op, value in decoded)]
                self.assertEqual(matches, case["matches"])
                expected = list(range(len(case["values"])))
                if case["name"] == "custom-all":
                    expected.append(len(case["values"]))
                self.assertEqual(matches, expected)

    def test_raw_templates_are_refused_even_when_some_labels_happen_to_work(self):
        for case in self.cases:
            if not case["raw"]:
                continue
            with self.subTest(case=case["name"]):
                dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                dashboard["panels"][1]["targets"][0]["expr"] = case["template"]
                with self.assertRaisesRegex(ValueError, "unsupported service selector formatter"):
                    validate_dashboard(dashboard)
        backtick = next(c for c in self.cases if c["name"] == "backtick" and c["raw"])
        self.assertFalse(backtick["parse_ok"], "Grafana :regex cannot escape raw delimiters")

    def test_upstream_default_quote_failure_is_recorded(self):
        # These synthetic values fall outside the producer constraints in
        # docs/operational-assumptions.md#labels and expose the formatter limitation.
        for name in ("quote", "selector"):
            case = next(c for c in self.cases if c["name"] == name and not c["raw"])
            with self.subTest(case=name):
                self.assertFalse(case["parse_ok"])
                self.assertNotIn("matches", case)


class DashboardExtraVariableTests(unittest.TestCase):
    def dashboard_with_extra(self, **options):
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        dashboard["templating"]["list"].append(dict(
            name="extra", type="query",
            query='label_values({source_type=~"journald|file", host=~"$host", '
                  'service=~"$service"}, environment)',
            datasource=dict(type="loki", uid="logyard-loki"), **options,
        ))
        return dashboard

    def test_additional_dropdowns_can_use_the_supported_parent_filters(self):
        for template in ("$host", "${host}", "[[host]]"):
            with self.subTest(template=template):
                dashboard = self.dashboard_with_extra(includeAll=True, allValue=".*")
                variable = dashboard["templating"]["list"][-1]
                variable["query"] = variable["query"].replace("$host", template)
                dashboard["description"] = "Display metadata may still reference ${extra:text}"
                validate_dashboard(dashboard)

    def test_additional_variables_are_refused_in_target_interpolation(self):
        for reference in ("$extra", "${extra}", "[[extra]]", "${extra:raw}",
                          "[[extra:raw]]", "${extra:regex}"):
            for all_value in (None, ".*", '.*"} or {service=~".*'):
                for hidden, nested in ((False, False), (True, False), (True, True)):
                    with self.subTest(reference=reference, all_value=all_value,
                                      hidden=hidden, nested=nested):
                        dashboard = self.dashboard_with_extra(includeAll=True, allValue=all_value)
                        panel = dashboard["panels"][1]
                        helper = copy.deepcopy(panel["targets"][0])
                        helper.update(refId="B", hide=hidden)
                        helper["expr"] = helper["expr"].replace(
                            'source_type=~"journald|file"',
                            f'source_type=~"journald|file", environment=~"{reference}"',
                        )
                        panel["targets"].append(helper)
                        if nested:
                            dashboard["panels"][1] = dict(
                                id=100, title="Row", type="row", collapsed=True,
                                gridPos=dict(x=0, y=10, w=6, h=4), panels=[panel],
                            )
                        with self.assertRaisesRegex(ValueError, "unsupported additional variable extra"):
                            validate_dashboard(dashboard)

    def test_additional_variables_cannot_bypass_selectors_via_pipeline_or_comment(self):
        for suffix in (' |~ "${extra:raw}"', ' # ${extra:raw}'):
            with self.subTest(suffix=suffix):
                dashboard = self.dashboard_with_extra()
                dashboard["panels"][1]["targets"][0]["expr"] += suffix
                with self.assertRaisesRegex(ValueError, "unsupported additional variable extra"):
                    validate_dashboard(dashboard)

    def test_additional_variable_interpolation_is_refused_in_dropdown_selectors(self):
        for reference in ("$extra", "${extra:raw}", "[[extra:raw]]"):
            for name in ("service", "choices"):
                with self.subTest(reference=reference, name=name):
                    dashboard = self.dashboard_with_extra(includeAll=True,
                                                          allValue='.*"} or {host=~".*')
                    # Keep this fixture acyclic: extra depends only on host.
                    dashboard["templating"]["list"][-1]["query"] = (
                        'label_values({source_type=~"journald|file", host=~"$host"}, environment)'
                    )
                    query = ('label_values({source_type=~"journald|file", host=~"$host", '
                             f'environment=~"{reference}"}}, service)')
                    variable = dict(name=name, type="query", query=query, definition=query,
                                    datasource=dict(type="loki", uid="logyard-loki"), includeAll=True, refresh=2)
                    if name == "service":
                        dashboard["templating"]["list"][2] = variable
                    else:
                        dashboard["templating"]["list"].append(variable)
                    with self.assertRaisesRegex(ValueError, "unsupported additional variable extra"):
                        validate_dashboard(dashboard)

    def test_additional_dropdowns_also_validate_core_selector_formatters(self):
        for reference in ("${host:raw}", "[[host:regex]]"):
            with self.subTest(reference=reference):
                dashboard = self.dashboard_with_extra()
                variable = dashboard["templating"]["list"][-1]
                variable["query"] = variable["query"].replace("$host", reference)
                with self.assertRaisesRegex(ValueError, "unsupported host selector formatter"):
                    validate_dashboard(dashboard)


class DashboardTargetScopeTests(unittest.TestCase):
    def test_valid_matchers_do_not_build_scope_diagnostics(self):
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        extra_matchers = 'region=~"prod|staging", region!="staging", ' * 64
        for _, target in query_targets(dashboard["panels"]):
            target["expr"] = target["expr"].replace("{", "{" + extra_matchers)
        for variable in dashboard["templating"]["list"]:
            query = variable["query"].replace("{", "{" + extra_matchers, 1)
            variable.update(query=query, definition=query)

        diagnostics = Counter()

        def observe(condition, message):
            _, separator, detail = message.partition(": invalid query scope: ")
            if separator:
                diagnostics[detail] += 1
            require(condition, message)

        with patch("scripts.check_dashboard.require", side_effect=observe):
            validate_dashboard(dashboard)
        self.assertEqual(diagnostics, {})

    def test_scope_errors_keep_target_and_label_context(self):
        for clause, message in (
            ('host=~$host', "unparseable selector"),
            ('host=~"$host" service=~"$service"', "unparseable selector"),
            ('host=~"${host:raw}"', "unsupported host selector formatter"),
            ('host=~"$host", host=~"$host"', "repeated host matcher"),
            ('host="fixed"', "expected host filter"),
        ):
            with self.subTest(clause=clause):
                dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                panel = dashboard["panels"][1]
                target = panel["targets"][0]
                target["expr"] = target["expr"].replace('host=~"$host"', clause)
                with self.assertRaises(ValueError) as failure:
                    validate_dashboard(dashboard)
                self.assertEqual(
                    str(failure.exception),
                    f"panel {panel['id']}: target {target['refId']}: invalid query scope: {message}",
                )

    def test_selector_variable_formatters_are_allowlisted(self):
        source = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        for index, panel in enumerate(source["panels"]):
            for target_index, target in enumerate(panel.get("targets", [])):
                for name in ("environment", "host", "service", "level"):
                    if f"${name}" not in target["expr"]:
                        continue
                    for template in ("${{{name}:{formatter}}}", "[[{name}:{formatter}]]"):
                        for formatter in ("raw", "text", "csv", "glob", "json", "unknown", "regex:raw"):
                            reference = template.format(name=name, formatter=formatter)
                            with self.subTest(panel=panel["title"], reference=reference):
                                dashboard = copy.deepcopy(source)
                                dashboard["panels"][index]["targets"][target_index]["expr"] = (
                                    target["expr"].replace(f"${name}", reference)
                                )
                                with self.assertRaisesRegex(ValueError, "scope"):
                                    validate_dashboard(dashboard)

    def test_raw_string_scoped_variables_are_rejected_everywhere(self):
        for name in ("environment", "host", "service", "level"):
            for reference in (f"${{{name}:regex}}", f"[[{name}:regex]]"):
                for extra in (False, True):
                    with self.subTest(name=name, reference=reference, extra=extra):
                        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                        target = dashboard["panels"][1]["targets"][0]
                        if extra:
                            target["expr"] = target["expr"].replace(
                                'source_type=~"journald|file"',
                                f'source_type=~"journald|file", extra=~`{reference}`',
                            )
                        else:
                            target["expr"] = target["expr"].replace(f'"${name}"', f'`{reference}`')
                        with self.assertRaisesRegex(ValueError, "unsupported .* selector formatter"):
                            validate_dashboard(dashboard)
        for index, name in ((1, "environment"), (2, "host"), (3, "service")):
            dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
            variable = dashboard["templating"]["list"][index]
            query = variable["query"].replace(f'"${name}"', f'`${{{name}:regex}}`')
            variable.update(query=query, definition=query)
            with self.assertRaisesRegex(ValueError, "unsupported .* selector formatter"):
                validate_dashboard(dashboard)

    def test_reference_validation_does_not_interpret_selected_value_metadata(self):
        # Values stay in variable metadata; the checker must not interpret their
        # quotes or regex punctuation as query syntax or interpolate them itself.
        for template, quote in (("${name}", '"'), ("${{{name}}}", '"'), ("[[{name}]]", '"')):
            with self.subTest(template=template):
                dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                for variable in dashboard["templating"]["list"]:
                    value = 'synthetic."quoted"[value](a|b)+\\tail'
                    variable["current"] = dict(text=value, value=value)
                for _, target in query_targets(dashboard["panels"]):
                    for name in ("environment", "host", "service", "level"):
                        target["expr"] = target["expr"].replace(
                            f'"${name}"', quote + template.format(name=name) + quote,
                        )
                validate_dashboard(dashboard)

    def test_formatter_must_match_the_string_quoting(self):
        # Default interpolation double-escapes for "..." strings; :regex writes
        # single backslashes and cannot preserve raw-string delimiters.
        for replacement in ("`$host`", "`${host}`", "`[[host]]`",
                            '"${host:regex}"', '"[[host:regex]]"'):
            with self.subTest(replacement=replacement):
                dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                target = dashboard["panels"][1]["targets"][0]
                target["expr"] = target["expr"].replace('"$host"', replacement)
                with self.assertRaisesRegex(ValueError, "unsupported host selector formatter"):
                    validate_dashboard(dashboard)

    def test_extra_matcher_cannot_use_an_unsafe_formatter(self):
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        target = dashboard["panels"][1]["targets"][0]
        target["expr"] = target["expr"].replace(
            'level=~"$level"', 'level=~"$level", extra=~"${host:raw}"',
        )
        with self.assertRaisesRegex(ValueError, "scope"):
            validate_dashboard(dashboard)

    def test_added_unscoped_target_is_rejected_in_any_position_or_visibility(self):
        for hidden in (False, True):
            for reverse in (False, True):
                for nested in (False, True):
                    with self.subTest(hidden=hidden, reverse=reverse, nested=nested):
                        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                        panel = dashboard["panels"][1]
                        extra = copy.deepcopy(panel["targets"][0])
                        extra.update(refId="B", hide=hidden,
                                     expr='sum(count_over_time({source_type=~"journald|file"}[5m]))')
                        panel["targets"].append(extra)
                        if reverse:
                            panel["targets"].reverse()
                        if nested:
                            dashboard["panels"][1] = dict(
                                id=100, title="Row", type="row", collapsed=True,
                                gridPos=dict(x=0, y=10, w=6, h=4), panels=[panel],
                            )
                        with self.assertRaisesRegex(ValueError, "target B:.*scope"):
                            validate_dashboard(dashboard)

    def test_every_selector_must_have_the_required_scope(self):
        source = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        for index, panel in enumerate(source["panels"]):
            for original in panel.get("targets", []):
                matchers = re.search(r"\{([^{}]+)\}", original["expr"])[1].split(", ")
                for matcher in matchers:
                    with self.subTest(panel=panel["title"], missing=matcher):
                        dashboard = copy.deepcopy(source)
                        target = dashboard["panels"][index]["targets"][0]
                        target["expr"] = original["expr"].replace(
                            ", ".join(matchers), ", ".join(m for m in matchers if m != matcher),
                        )
                        with self.assertRaisesRegex(ValueError, "scope"):
                            validate_dashboard(dashboard)
        dashboard = copy.deepcopy(source)
        target = dashboard["panels"][1]["targets"][0]
        target["expr"] += ' + sum(count_over_time({host="other"}[5m]))'
        with self.assertRaisesRegex(ValueError, "scope"):
            validate_dashboard(dashboard)

    def test_targets_reject_repeated_required_scope_labels(self):
        source = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        for title, label, duplicate in (
            ("Log Lines (5m)", "host", 'host!~"$host"'),
            ("Log Lines (5m)", "service", 'service=~"$service"'),
            ("Errors (15m)", "level", 'level!~"error|critical|alert|emerg"'),
        ):
            with self.subTest(panel=title, label=label):
                dashboard = copy.deepcopy(source)
                panel = next(panel for panel in dashboard["panels"] if panel["title"] == title)
                target = panel["targets"][0]
                target["expr"] = target["expr"].replace("{", f"{{{duplicate}, ", 1)
                with self.assertRaisesRegex(
                    ValueError,
                    f"panel {panel['id']}: target {target['refId']}:"
                    f" invalid query scope: repeated {label} matcher",
                ):
                    validate_dashboard(dashboard)

        validate_dashboard(source)

    def test_repeated_nonrequired_matchers_remain_valid(self):
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        matchers = 'region=~"prod|staging", region!="staging", '
        target = dashboard["panels"][1]["targets"][0]
        target["expr"] = target["expr"].replace("{", "{" + matchers, 1)
        variable = dashboard["templating"]["list"][0]
        query = variable["query"].replace("{", "{" + matchers, 1)
        variable.update(query=query, definition=query)
        validate_dashboard(dashboard)

    def test_level_exceptions_follow_panel_ids_after_title_changes(self):
        source = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        for panel_id, fixed_level_error in (
            (3, "expected level filter"),
            (9, "expected level filter"),
            (11, "expected level filter"),
            (7, "volume must compare all levels"),
        ):
            with self.subTest(panel_id=panel_id):
                dashboard = copy.deepcopy(source)
                panels = {panel["id"]: panel for panel in dashboard["panels"]}
                panel = panels[panel_id]
                ordinary = panels[2]
                panel["title"], ordinary["title"] = ordinary["title"], panel["title"]
                validate_dashboard(dashboard)

                target = panel["targets"][0]
                expr = re.sub(r', level=~"[^"]*"', "", target["expr"])
                for value, error in (("$level", "unexpected level variable"), ("info", fixed_level_error)):
                    with self.subTest(level=value):
                        target["expr"] = expr.replace('service=~"$service"',
                                                     f'service=~"$service", level=~"{value}"')
                        with self.assertRaisesRegex(
                            ValueError, f"panel {panel_id}: target .*: invalid query scope: {error}"
                        ):
                            validate_dashboard(dashboard)

    def test_scoped_helpers_and_multiple_selectors_remain_valid(self):
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        for panel in dashboard["panels"]:
            if not panel.get("targets"):
                continue
            helper = copy.deepcopy(panel["targets"][0])
            helper.update(refId="B", hide=True)
            # Repeated refIds across panels and reordered targets remain supported.
            if panel["id"] == 3:
                helper["expr"] = helper["expr"].partition(" or ")[0]
            helper["expr"] += " or " + helper["expr"]
            panel["targets"].insert(0, helper)
        validate_dashboard(dashboard)

    def test_required_matchers_inside_strings_do_not_count(self):
        # A required matcher hidden in a backtick or quoted string literal is
        # not a matcher; this selector actually selects every host.
        for literal in ('`, host=~"$host", `', '"x, host=~\\"$host\\", y"'):
            with self.subTest(literal=literal):
                dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                target = dashboard["panels"][1]["targets"][0]
                target["expr"] = (
                    'sum(count_over_time({source_type=~"journald|file", host=~`.+`, '
                    f'service=~"$service", level=~"$level", x!={literal}}}[5m]))'
                )
                with self.assertRaisesRegex(ValueError, "scope"):
                    validate_dashboard(dashboard)

    def test_backtick_matchers_and_pipeline_templates_remain_valid(self):
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        target = dashboard["panels"][1]["targets"][0]
        target["expr"] = (
            'sum(count_over_time({source_type=~`journald|file`, environment=~"$environment", host=~"$host", '
            'service=~"$service", level=~"$level"} '
            '| line_format "{{.message}}" | label_format x=`{{.host}}` [5m]))'
        )
        validate_dashboard(dashboard)

    def test_query_comment_removal_slices_only_at_comments(self):
        class SliceCountingQuery(str):
            slices = 0

            def __getitem__(self, key):
                if isinstance(key, slice):
                    self.slices += 1
                return super().__getitem__(key)

        expression = r'{service="worker\"#kept"} |~ `#also kept`'
        long_query = expression + " " * 65536 + "[5m]"
        cases = (
            (long_query, long_query, 1),
            ('# "open quote\n' + expression + ' # `open backtick\n# comment\n[5m]# EOF',
             '\n' + expression + ' \n\n[5m]', 5),
        )
        for text, expected, max_slices in cases:
            with self.subTest(max_slices=max_slices):
                query = SliceCountingQuery(text)
                self.assertEqual(without_query_comments(query), expected)
                self.assertLessEqual(query.slices, max_slices)

    def test_comment_quotes_cannot_hide_an_unscoped_selector(self):
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        target = dashboard["panels"][1]["targets"][0]
        target["expr"] = (
            'sum(count_over_time({source_type=~"journald|file", host=~"$host", '
            'service=~"$service", level=~"$level"}[5m])) # "\n'
            ' or sum(count_over_time({source_type=~".+"}[5m])) # "'
        )
        with self.assertRaisesRegex(ValueError, "scope"):
            validate_dashboard(dashboard)

    def test_commented_out_selectors_are_ignored(self):
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        target = dashboard["panels"][1]["targets"][0]
        target["expr"] += ' # {host="other"} "unbalanced'
        validate_dashboard(dashboard)

    def test_unparseable_selectors_are_rejected(self):
        for selector in ('source_type=~"journald|file" host=~"$host"', 'host=~$host', ''):
            with self.subTest(selector=selector):
                dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                target = dashboard["panels"][1]["targets"][0]
                target["expr"] = f"sum(count_over_time({{{selector}}}[5m]))"
                with self.assertRaisesRegex(ValueError, "scope"):
                    validate_dashboard(dashboard)


class DashboardScopedInterpolationTests(unittest.TestCase):
    """Producer label values reach every interpolated position, not only selectors."""

    UNSAFE_SUFFIXES = (
        ' |~ `{ref}`',
        ' | label_format x=`{ref}`',
        ' | x={ref}',
        ' |= "x" {ref}',
        ' # {ref}',
        ' |= "{raw}"',
        ' |~ "{regex}"',
        ' | line_format "{text}"',
    )

    @staticmethod
    def references(name):
        return dict(ref=f"${name}", raw=f"${{{name}:raw}}",
                    regex=f"[[{name}:regex]]", text=f"${{{name}:text}}")

    def recent_logs(self, dashboard):
        return next(panel for panel in dashboard["panels"]
                    if panel["title"] == "Recent Logs")["targets"][0]

    def test_pipeline_and_comment_interpolation_needs_default_double_quotes(self):
        for name in ("environment", "host", "service", "level"):
            for suffix in self.UNSAFE_SUFFIXES:
                expr_suffix = suffix.format(**self.references(name))
                with self.subTest(name=name, suffix=expr_suffix):
                    dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                    self.recent_logs(dashboard)["expr"] += expr_suffix
                    with self.assertRaisesRegex(
                        ValueError, f"invalid query scope: unsupported {name} interpolation"
                    ):
                        validate_dashboard(dashboard)

    def test_metric_wrappers_cannot_interpolate_scoped_filters(self):
        for name in ("environment", "host", "service", "level"):
            for template in ("sum by (${name}) (count_over_time({selector}[5m]))",
                             "sum(count_over_time({selector}[${name}]))"):
                with self.subTest(name=name, template=template):
                    dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                    target = self.recent_logs(dashboard)
                    target["expr"] = template.replace("{selector}", target["expr"]).replace(
                        "{name}", name)
                    with self.assertRaisesRegex(
                        ValueError, f"invalid query scope: unsupported {name} interpolation"
                    ):
                        validate_dashboard(dashboard)

    def test_hidden_and_nested_targets_are_checked_too(self):
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        panel = next(panel for panel in dashboard["panels"] if panel["title"] == "Recent Logs")
        helper = copy.deepcopy(panel["targets"][0])
        helper.update(refId="B", hide=True)
        helper["expr"] += " |~ `$service`"
        panel["targets"].append(helper)
        dashboard["panels"].remove(panel)
        dashboard["panels"].append(dict(
            id=100, title="Row", type="row", collapsed=True,
            gridPos=dict(x=0, y=100, w=24, h=1), panels=[panel],
        ))
        with self.assertRaisesRegex(ValueError, "unsupported service interpolation"):
            validate_dashboard(dashboard)

    def test_grafana_field_path_and_brace_format_references_are_seen(self):
        # Grafana also interpolates ${name.fieldPath[:format]} and formats
        # containing "{"; an unknown format falls back to unescaped output.
        for name in ("environment", "host", "service", "level"):
            for suffix in (' |~ `${{{name}.0}}`', ' | x=${{{name}.0:raw}}',
                           ' # ${{{name}.text}}', ' |= "${{{name}.0}}"',
                           ' |= "${{{name}:a{{b}}"'):
                expr_suffix = suffix.format(name=name)
                with self.subTest(name=name, suffix=expr_suffix):
                    dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                    self.recent_logs(dashboard)["expr"] += expr_suffix
                    with self.assertRaisesRegex(
                        ValueError, f"unsupported ({name} interpolation|variable reference syntax)"
                    ):
                        validate_dashboard(dashboard)
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        target = self.recent_logs(dashboard)
        target["expr"] = target["expr"].replace('"$host"', '"${host.0}"')
        with self.assertRaisesRegex(ValueError, "unsupported host selector formatter"):
            validate_dashboard(dashboard)

    def test_reference_text_cannot_carry_logql_string_or_comment_syntax(self):
        for reference in ('${__interval:a"}', '${__interval.a`b}', '${__range:x#y}',
                          '${__range.a{b}', '${__from:a\nb}', '${__interval:$host}',
                          '${__interval.[[host]]}', '${1}', '${__interval:',
                          '${__interval:' + 'x' * 129 + '}',
                          '${host.' + 'x' * 129 + '}'):
            with self.subTest(reference=reference, field="target"):
                dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                self.recent_logs(dashboard)["expr"] += f' |= "x" {reference}'
                with self.assertRaisesRegex(
                    ValueError, "panel 8: invalid target: unsupported variable reference syntax"
                ):
                    validate_dashboard(dashboard)
            with self.subTest(reference=reference, field="variable"):
                dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                variable = dashboard["templating"]["list"][0]
                query = variable["query"] + f" {reference}"
                variable.update(query=query, definition=query)
                with self.assertRaisesRegex(
                    ValueError, "variable environment: invalid query: unsupported variable reference syntax"
                ):
                    validate_dashboard(dashboard)

    def test_bracket_references_follow_grafana_word_formats(self):
        # Grafana's [[name:format]] takes only word formats, so it interpolates
        # the $host inside [[__interval:$host]] on its own.
        for suffix in (' |= "x" [[__interval:$host]]', ' # [[__interval:$host]]'):
            with self.subTest(suffix=suffix):
                dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                self.recent_logs(dashboard)["expr"] += suffix
                with self.assertRaisesRegex(ValueError, "unsupported host interpolation"):
                    validate_dashboard(dashboard)

    def test_reference_names_are_ascii_like_grafana(self):
        # JavaScript \w is ASCII-only: Grafana reads "$hostä" as $host.
        for suffix in (' # $hostä', ' # x $levelı'):
            with self.subTest(suffix=suffix):
                dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                self.recent_logs(dashboard)["expr"] += suffix
                with self.assertRaisesRegex(ValueError, "unsupported (host|level) interpolation"):
                    validate_dashboard(dashboard)
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        dashboard["templating"]["list"].append(dict(
            name="hostä", type="query", query="label_values(environment)",
            datasource=dict(type="loki", uid="logyard-loki"),
        ))
        with self.assertRaisesRegex(ValueError, "variable needs a valid name"):
            validate_dashboard(dashboard)

    def test_quotes_inside_other_references_do_not_open_strings(self):
        # Grafana replaces the whole reference before Loki tokenizes the query,
        # so its text cannot make a later reference "quoted". The dashboard
        # gate refuses such reference text first; this is defense in depth.
        with self.assertRaisesRegex(ValueError, "unsupported host interpolation"):
            check_scoped_interpolation(' |= ${__interval:a"} $host ${__range:b"}', "ctx")

    def test_default_double_quoted_pipeline_interpolation_remains_valid(self):
        dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        self.recent_logs(dashboard)["expr"] += (
            ' |= "$host" |~ "${service}" | line_format "{{.message}} [[level]]"'
            ' | label_format x=`{{.host}}` # static note'
        )
        validate_dashboard(dashboard)

    def test_selector_bearing_variable_queries_are_checked_outside_selectors(self):
        for reference in ("${host:raw}", "$host"):
            with self.subTest(reference=reference):
                dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
                dashboard["templating"]["list"].append(dict(
                    name="extra", type="query",
                    query='label_values({source_type=~"journald|file", '
                          f'service=~"$service"}}, {reference})',
                    datasource=dict(type="loki", uid="logyard-loki"),
                ))
                with self.assertRaisesRegex(ValueError, "unsupported host interpolation"):
                    validate_dashboard(dashboard)


if __name__ == "__main__":
    unittest.main()
