// Azure Monitor の組み込みデータソースをダッシュボード変数で解決する。
func dataSource() object => { type: 'grafana-azure-monitor-datasource', uid: '$ds' }

// SQL Database のような子リソースはサーバー名/DB名まで指定する。
func metricResource(id string, region string) object => {
  subscription: split(id, '/')[2]
  resourceGroup: split(id, '/')[4]
  region: region
  metricNamespace: join(filter(skip(split(id, '/'), 6), (_, i) => i == 0 || i % 2 == 1), '/')
  resourceName: join(filter(skip(split(id, '/'), 8), (_, i) => i % 2 == 0), '/')
}

func metricQuery(source object, target object, spec object, index int) object => {
  refId: substring('ABCDEFGHIJKLMNOPQRSTUVWXYZ', index, 1)
  datasource: dataSource()
  subscription: target.subscription
  queryType: 'Azure Monitor'
  azureMonitor: {
    metricNamespace: target.metricNamespace
    metricName: spec.metric
    aggregation: spec.aggregation
    region: target.region
    resources: [target]
    timeGrain: 'auto'
    dimensionFilters: []
    alias: source.label
  }
}

func diskQuery(workspaceId string, vmId string) object => {
  refId: 'A'
  datasource: dataSource()
  subscription: split(workspaceId, '/')[2]
  queryType: 'Azure Log Analytics'
  azureLogAnalytics: {
    resources: [workspaceId]
    resultFormat: 'time_series'
    mode: 'raw'
    timeColumn: 'TimeGenerated'
    query: join([
      'Perf'
      '| where $__timeFilter(TimeGenerated) and _ResourceId =~ "${vmId}"'
      '| where ObjectName =~ "LogicalDisk" and InstanceName =~ "_Total" and CounterName =~ "% Free Space"'
      '| summarize [\'空き率\']=min(CounterValue) by bin(TimeGenerated, $__interval)'
      '| order by TimeGenerated asc'
    ], '\n')
  }
}

func colors(spec object) object => {
  mode: 'absolute'
  steps: concat([{ color: spec.?low ?? 'green', value: null }], spec.?steps ?? [])
}

func fieldConfig(spec object, stat bool) object => {
  defaults: {
    unit: spec.unit
    noValue: 'データなし'
    color: { mode: stat ? 'thresholds' : 'palette-classic' }
    thresholds: colors(spec)
    min: 0
    ...(!stat ? {
      custom: {
        drawStyle: 'line'
        lineInterpolation: spec.?step == true ? 'stepAfter' : 'linear'
        lineWidth: 2
        fillOpacity: 9
        showPoints: 'auto'
        spanNulls: false
        thresholdsStyle: { mode: contains(spec, 'steps') ? 'dashed' : 'off' }
      }
    } : { decimals: spec.unit == 'percent' ? 1 : 0 })
  }
  overrides: []
}

func panel(spec object, id int, pos object, stat bool, sources object, location string, workspaceId string, vmId string) object => {
  id: id
  type: stat ? 'stat' : 'timeseries'
  title: spec.title
  description: spec.guide
  gridPos: pos
  datasource: dataSource()
  targets: spec.source == 'disk' ? [diskQuery(workspaceId, vmId)] : map(sources[spec.source], (source, index) =>
    metricQuery(source, metricResource(source.id, source.?region ?? location), spec, index))
  fieldConfig: fieldConfig(spec, stat)
  options: stat ? {
    reduceOptions: { calcs: [spec.?calc ?? 'lastNotNull'], fields: '', values: false }
    textMode: 'value'
    graphMode: 'area'
    colorMode: 'value'
    justifyMode: 'center'
  } : {
    tooltip: { mode: 'multi', sort: 'desc' }
    legend: { showLegend: true, displayMode: 'list', placement: 'bottom', calcs: [] }
  }
}

// 各区画の先頭座標を明示し、折り畳み行は開くまで問い合わせを実行しない。
func sectionPanels(section object, base int, sources object, location string, workspaceId string, vmId string) array => map(
  filter(section.charts, spec => spec.source == 'disk' || !empty(sources[spec.source])),
  (spec, i) => panel(spec, base + i + 1, {
    x: (i % 2) * 12
    y: section.y + 1 + (i / 2) * 8
    w: 12
    h: 8
  }, false, sources, location, workspaceId, vmId)
)

func row(section object, id int, charts array) array => concat([{
  id: id
  type: 'row'
  title: section.title
  collapsed: section.collapsed
  gridPos: { x: 0, y: section.y, w: 24, h: 1 }
  panels: section.collapsed ? charts : []
}], section.collapsed ? [] : charts)

@export()
func buildPanels(catalog object, sources object, location string, workspaceId string, vmId string) array => concat(
  map(catalog.summary, (spec, i) => panel(spec, i + 1, { x: i * 6, y: 0, w: 6, h: 4 }, true, sources, location, workspaceId, vmId)),
  flatten(map(catalog.sections, (section, i) => row(section, (i + 1) * 100, sectionPanels(section, (i + 1) * 100, sources, location, workspaceId, vmId))))
)
