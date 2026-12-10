// Run with Node 24+ from a directory containing the four Grafana 12.4.0 source
// files listed in README.md. Only evaluate the named functions from that tag.
const fs = require('node:fs');
const { stripTypeScriptTypes } = require('node:module');
const vm = require('node:vm');

function section(file, start, end) {
  const text = fs.readFileSync(file, 'utf8');
  const first = text.indexOf(start);
  const last = text.indexOf(end, first + start.length);
  if (first < 0 || last < 0) throw new Error('Missing source section: ' + start);
  return text.slice(first, last).replace(/^export /gm, '');
}
const url = fs.readFileSync('url.ts', 'utf8');
const code = [
  section('url.ts', 'function renderUrl', 'function serializeParams'),
  url.slice(url.indexOf('export const toURLRange')).replace('export ', ''),
  section('explore.ts', 'export async function getExploreUrl', 'export function requestIdGenerator'),
  section('datasource.ts', 'export function lokiSpecialRegexEscape', '\n}') + '\n}',
  'class Loki {',
  ...['interpolateVariablesInQueries(', 'interpolateQueryExpr(value:'].map(method =>
    section('datasource.ts', '\n  ' + method, '\n  }') + '\n  }'),
  '}',
  section('urlBuilders.ts', 'export function tryGetExploreUrlForPanel', '\n}') + '\n}',
  '({ tryGetExploreUrlForPanel, renderUrl, Loki })',
].join('\n');

const dashboard = require('../../deploy/grafana/dashboards/logyard/logyard-home.json');
const panel = dashboard.panels.find(panel => panel.id === 9);
const context = vm.createContext({
  ExpressionDatasourceUID: '__expr__', generateExploreId: () => 'abc',
  lodashMap: (values, fn) => values.map(fn), isDateTime: value => value instanceof Date,
  contextSrv: { hasAccessToExplore: () => true },
  sceneGraph: { getTimeRange: panel => panel.timeRange },
  getQueryRunnerFor: panel => panel.runner,
  getDatasourceFromQueryRunner: runner => runner.state.datasource,
  locationUtil: { assureBaseUrl: path => path },
});
const { tryGetExploreUrlForPanel, renderUrl, Loki } = vm.runInContext(stripTypeScriptTypes(code), context);
context.urlUtil = { renderUrl };
const loki = new Loki();
context.getDataSourceSrv = () => ({ get: async () => loki });
loki.getRef = () => panel.datasource;
loki.meta = {};
loki.addAdHocFilters = expr => expr;

async function capture() {
  const rows = [];
  for (const [environment, host, service] of [
    // Grafana stores a selection of a multi-value variable as an array, also
    // a single choice.
    [['prod'], ['host-a'], ['svc']],
    [['prod', 'test'], ['a.b', 'c'], ['api', 'web']],
    [null, null, null],
    [['p+q'], ['a & b#%'], ['a|b`/雪\\c']],
  ]) {
    const selection = { environment, host, service, level: 'info' };
    loki.templateSrv = { replace: (expr, scope, format) => expr.replace(/\$(\w+)/g, (_, name) => {
      const variable = dashboard.templating.list.find(v => v.name === name);
      const selected = scope.__sceneObject.value.selection[name];
      return selected === null ? variable.allValue : format(selected, variable);
    }) };
    const raw = host === null ? { from: new Date(1700000000000), to: new Date(1700000900000) }
                              : { from: 'now-6h', to: 'now-1h' };
    const href = await tryGetExploreUrlForPanel({
      selection,
      getPlugin: () => ({ meta: {} }),
      runner: { state: { queries: panel.targets, datasource: panel.datasource } },
      timeRange: { state: { value: { raw } } },
    });
    rows.push({ selection, href });
  }
  console.log(JSON.stringify(rows, null, 2));
}
capture().catch(error => { console.error(error); process.exitCode = 1; });
