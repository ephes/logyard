# Interpolation oracle

`loki-interpolation.json` is captured from Grafana **v13.0.0** and Loki
**v3.6.0**, independently of the Python dashboard checker. It contains no real
logs. The normal unittest gate reads it offline with the standard library.

The capture runs Grafana's actual `lokiSpecialRegexEscape` and `escapeRegex`
functions in Node. Grafana's pinned `@grafana/scenes` **7.3.8** Regex formatter
uses `escapeRegex`, wrapping multiple choices in `(a|b)`; the Loki default
formatter joins escaped choices with `|`. The shipped dashboard's options
activate escaping (`includeAll=true`). Default All expands the
choices; custom All `.*` bypasses formatting. Sources and downloaded-source
SHA-256 hashes are stored in the fixture.

Every interpolated expression is passed to Loki's public `syntax.ParseExpr`.
For accepted expressions, `LogSelectorExpr.Matchers()` supplies decoded patterns
and its real RE2 `Matches` method selects synthetic streams. Each literal case
has a selected stream and an unrelated journald stream, plus an out-of-source
stream; multiple choices and both All paths are covered too. Python replays only
these literal/alternation regex results, checks them against the captured RE2
results, and checks the dashboard reference policy separately. No replacement
LogQL parser, Grafana provisioning or live Loki service is involved.

The captured cases keep their original `source_type="journald"` selectors.
The dashboard's static `source_type=~"journald|file"` matcher contains no
variable, so it does not change what this oracle records; the fixture is not
recaptured for it. The query regressions check the source matcher on
synthetic journald, file and other streams instead.

The raw-string/`:regex` backtick and multi cases fail parsing. The checker must
reject every raw scoped-filter template, even when a particular label happens
to parse successfully. Static backtick strings remain allowed.

Grafana's default formatter leaves `"` unchanged, so the double-quoted
`quote` and `selector` cases record `parse_ok=false`. These synthetic cases
exercise values outside the [producer label constraints](../../docs/operational-assumptions.md#labels)
and preserve the evidence for that restriction.

## Regeneration (optional, network required)

Run outside the checkout in a temporary directory with Node and Go installed.
Set `repo` to the checkout's absolute path; caches must be writable in the sandbox.
These commands download source/dependencies only and start no services:

```sh
repo=/absolute/path/to/logyard
curl -fsSL https://raw.githubusercontent.com/grafana/grafana/v13.0.0/public/app/plugins/datasource/loki/datasource.ts -o datasource.ts
curl -fsSL https://raw.githubusercontent.com/grafana/grafana/v13.0.0/packages/grafana-data/src/text/string.ts -o string.ts
curl -fsSL https://registry.npmjs.org/@grafana/scenes/-/scenes-7.3.8.tgz -o scenes.tgz
node "$repo/tests/fixtures/capture-interpolation.cjs" > input.json
cp "$repo/tests/fixtures/capture-interpolation.go" main.go
go mod init logyard-oracle
GOPATH="$PWD/gopath" GOCACHE="$PWD/cache" go get github.com/grafana/loki/v3/pkg/logql/syntax@v3.6.0
GOPATH="$PWD/gopath" GOCACHE="$PWD/cache" go run . > output.json
python3 -m json.tool output.json > "$repo/tests/fixtures/loki-interpolation.json"
```

On a version update, inspect the datasource callback, TemplateSrv custom-All
bypass, and Scenes Regex formatter again. Capturing current behavior does not
establish correctness for every Grafana version or every LogQL expression.

## Error panel Explore destinations

`error-explore.json` captures the native panel menu action from Grafana **12.4.0**,
the shared Grafana image pinned in ops-control. The capture runs Grafana's panel
URL builder, Explore query serialization, Loki formatter and URL encoder against
panel 9. Small doubles supply the scene, datasource lookup, variable selections,
custom All and clock inputs. The offline test decodes each URL and compares the
query with the checked-in panel. The integrator checks the actual menu once in
the provisioned Grafana with synthetic selections.

To regenerate with Node 24+, set `repo` to this checkout and run in a temporary
directory:

```sh
base=https://raw.githubusercontent.com/grafana/grafana/v12.4.0
for source_file in public/app/core/utils/explore.ts \
            public/app/features/dashboard-scene/utils/urlBuilders.ts \
            public/app/plugins/datasource/loki/datasource.ts \
            packages/grafana-data/src/utils/url.ts
do
  curl -fsSLO "$base/$source_file" || exit 1
done
node "$repo/tests/fixtures/capture-error-explore.cjs" > "$repo/tests/fixtures/error-explore.json"
```
