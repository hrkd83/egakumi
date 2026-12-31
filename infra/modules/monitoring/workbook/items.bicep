// Microsoft.Insights/workbooks の Notebook/1.0 の標準部品。
// パラメーター ID と部品名はブックの中で一意に保つ。
@export()
func note(key string, markdown string) object => {
  name: key
  type: 1
  content: { json: markdown }
}

@export()
func tabs(key string, choices array) object => {
  name: key
  type: 11
  content: {
    version: 'LinkItem/1.0'
    style: 'tabs'
    links: map(choices, item => {
      id: guid(key, item.value)
      cellValue: key
      linkTarget: 'parameter'
      linkLabel: item.label
      subTarget: item.value
      style: 'link'
    })
  }
}

@export()
func group(key string, selected string, items array) object => {
  name: '${key}-${selected}'
  type: 12
  conditionalVisibility: {
    parameterName: key
    comparison: 'isEqualTo'
    value: selected
  }
  content: {
    version: 'NotebookGroup/1.0'
    groupType: 'editable'
    loadType: 'lazy'
    items: items
  }
}

@export()
func parameters(key string, fields array) object => {
  name: key
  type: 9
  content: {
    version: 'KqlParameterItem/1.0'
    parameters: fields
    style: 'pills'
  }
}

@export()
func dropdown(key string, label string, options array) object => {
  id: guid('daily-health', key)
  name: key
  label: label
  type: 2
  isRequired: true
  value: first(options).value
  jsonData: string(options)
}

@export()
func logs(workspace string, key string, title string, query string, chart bool) object => {
  name: key
  type: 3
  customWidth: chart ? '50' : '100'
  content: {
    version: 'KqlItem/1.0'
    title: title
    query: query
    size: 0
    queryType: 0
    resourceType: 'microsoft.operationalinsights/workspaces'
    crossComponentResources: [workspace]
    timeContextFromParameter: 'TimeRange'
    visualization: chart ? 'timechart' : 'table'
  }
}

@export()
func inventory(sub string, key string, title string, query string) object => {
  name: key
  type: 3
  content: {
    version: 'KqlItem/1.0'
    title: title
    query: query
    size: 0
    queryType: 1
    resourceType: 'microsoft.resourcegraph/resources'
    crossComponentResources: [sub]
    visualization: 'table'
  }
}

// 同じ型だけを選択する。別の種類に切り替えた後も前の ID を参照しない。
@export()
func picker(sub string, key string, baseQuery string, kind string) object => {
  id: guid('daily-health', key)
  name: key
  label: 'リソース'
  type: 5
  isRequired: true
  defaultValue: 'value::1'
  queryType: 1
  resourceType: 'microsoft.resourcegraph/resources'
  crossComponentResources: [sub]
  query: '${baseQuery}\n| where type =~ "${kind}"\n| project value=id, label=name, selected=false, group=resourceGroup\n| order by label asc'
  typeSettings: { additionalResourceOptions: ['value::1'], showDefault: false }
}

@export()
func metric(key string, kind string, target string, fixed bool, spec object) object => {
  name: key
  type: 10
  customWidth: '50'
  content: {
    version: 'MetricsItem/2.0'
    title: spec.title
    chartId: guid('daily-health-chart', key)
    size: 0
    chartType: 2
    resourceType: kind
    metricScope: 0
    resourceIds: [fixed ? target : '{${target}}']
    ...(!fixed ? { resourceParameter: target } : {})
    timeContextFromParameter: 'TimeRange'
    timeContext: { durationMs: 0 }
    metrics: map(spec.names, metricName => {
      namespace: kind
      metric: '${kind}-${spec.?categories[?metricName] ?? ''}-${metricName}'
      aggregation: spec.aggregation
      splitBy: spec.?splitBy ?? null
    })
  }
}
