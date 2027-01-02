"""汎用の表示カタログと照合済みの ARM リソースから Grafana の v2 定義を作る。"""
from copy import deepcopy
import json
import re

from .dashboard_canvas import configure_canvas
from .dashboard_capacity import apply_capacity
from .paths import REPOSITORY
from .payload_audit import index_job_name


CATALOG = REPOSITORY / "infra/modules/monitoring/grafana"
TABS = ("gateway", "firewall", "audit", "apim", "pii", "broker", "foundry", "hub",
        "storage", "sql", "cosmos", "portal", "vaults", "vm", "operations")
PLUGIN = "grafana-azure-monitor-datasource"
FOCUS = "focusResource"


def _load(name):
    return json.loads((CATALOG / (name + ".json")).read_text(encoding="utf-8"))


def _metric(query, resources):
    # SQL はサーバー/DB、Blob はアカウント/default をリソース名として指定する。
    resource = resources[query["resource"]]
    identifier = resource["id"].split("/")
    parts = identifier[6:]
    namespace = "/".join([parts[0]] + [parts[i] for i in range(1, len(parts), 2)])
    if namespace.casefold() == "microsoft.app/containerapps":
        namespace = "Microsoft.App/containerApps"
    name = "/".join(parts[i] for i in range(2, len(parts), 2))
    if query.get("blob"):
        namespace += "/blobServices"
        name += "/default"
    region = resource["location"].lower().replace(" ", "")
    target = {"metricNamespace": namespace, "region": region, "resourceGroup": identifier[4],
              "resourceName": name, "subscription": identifier[2]}
    metric = {"aggregation": query["aggregation"], "alias": query["alias"],
              "dimensionFilters": query.get("filters", []), "metricName": query["metric"],
              "metricNamespace": namespace, "region": region, "resources": [target],
              "timeGrain": query["grain"]}
    if "grains" in query:
        metric["allowedTimeGrainsMs"] = query["grains"]
    return {"azureMonitor": metric, "queryType": "Azure Monitor"}


def _logs(query, resources, stem):
    # Job 名は各 Bicep と同じ 31 文字制限に従う。KQL の Grafana マクロはそのまま渡す。
    ca = f"caj-{stem}-ca-scheduler"
    jobs = {"caJob": ca if len(ca) <= 31 else f"caj-{stem}-scheduler",
            "tlsJob": f"caj-{stem}-tls", "indexJob": index_job_name(stem)}

    def substitute(match):
        key = match[1]
        return jobs[key] if key in jobs else resources[key]["id"]

    if not re.fullmatch("[a-z-]+", query["log"]):
        raise ValueError("Invalid dashboard log reference")
    text = (CATALOG / "logs" / (query["log"] + ".kql")).read_text(encoding="utf-8")
    kql = re.sub(r"@\{(\w+)\}", substitute, text.rstrip())
    log = {"mode": "raw", "query": kql, "resources": [resources["workspace"]["id"]],
           "resultFormat": "time_series", "timeColumn": "TimeGenerated"}
    if "dashboardTime" in query:
        log["dashboardTime"] = query["dashboardTime"]
    return {"azureLogAnalytics": log, "queryType": "Azure Log Analytics"}


def _query(query, config, resources):
    spec = (_logs(query, resources, config["resourceStem"]) if "log" in query
            else _metric(query, resources))
    spec["subscription"] = config["subscriptionId"]
    data = {"kind": "DataQuery", "datasource": {"name": "$ds"}, "group": PLUGIN,
            "spec": spec, "version": "v0"}
    return {"kind": "PanelQuery", "spec": {"hidden": False, "refId": query["ref"], "query": data}}


def _visualization(panel, styles):
    if "content" in panel:
        code = {"language": "plaintext", "showLineNumbers": False, "showMiniMap": False}
        return {"fieldConfig": {"defaults": {}, "overrides": []},
                "options": {"code": code, "content": panel["content"], "mode": "markdown"}}
    base = deepcopy(styles["defaults"][panel["type"]])
    fields = deepcopy(styles["fields"][panel["style"]])
    defaults = fields["defaults"]
    if "custom" in base:
        defaults["custom"] = {**base.pop("custom"), **defaults["custom"]}
    defaults.update(base)
    return {"fieldConfig": fields, "options": deepcopy(styles["options"][panel["options"]])}


def _available(query, resources):
    # 意図した任意機能だけを除外し、未知の監視先や必須リソースの欠落は生成時に止める。
    if query.get("log", "").startswith("index-"):
        return "auditEnv" in resources
    key = query.get("resource")
    return key not in {"audit", "hub"} or key in resources


def _item(name, focus=None):
    spec = {"element": {"kind": "ElementReference", "name": name}}
    if focus:
        condition = {"kind": "ConditionalRenderingVariable",
                     "spec": {"operator": "equals", "value": focus, "variable": FOCUS}}
        spec["conditionalRendering"] = {"kind": "ConditionalRenderingGroup",
                                        "spec": {"condition": "and", "items": [condition], "visibility": "show"}}
    return {"kind": "AutoGridLayoutItem", "spec": spec}


def _selector(pages):
    first = next(iter(pages))
    choices = [page["tab"] + " : " + key for key, page in pages.items()]
    return {"kind": "CustomVariable", "spec": {
        "allowCustomValue": False, "current": {"text": pages[first]["tab"], "value": first},
        "hide": "dontHide", "includeAll": False, "label": "リソース", "multi": False,
        "name": FOCUS, "options": [], "query": ", ".join(choices), "skipUrlSync": False, "valuesFormat": "csv",
    }}


def _tab(title, kind, layout):
    return {"kind": "TabsLayoutTab", "spec": {"title": title, "layout": {"kind": kind, "spec": layout}}}


class _Panels:
    """タブと要素を同時に生成し、使わない要素をダッシュボードに含めない。"""

    def __init__(self, config, resources):
        self.config = config
        self.resources = resources
        self.styles = _load("styles")
        self.overview = _load("overview")
        self.pages = {key: _load("tabs/" + key) for key in TABS
                      if key not in {"audit", "hub"} or key in resources}
        self.elements = {}

    def add(self, panel, items, *, time=None):
        name = f"panel-{panel['id']}"
        if name in self.elements:
            raise ValueError("Duplicate dashboard panel")
        kind = panel.get("type", "text")
        queries = [q for q in panel.get("queries", []) if _available(q, self.resources)]
        if not queries and kind != "text":
            return
        if kind == "canvas":
            viz = _load("canvas")
            configure_canvas(viz, self.resources, self.overview["details"], queries)
        else:
            viz = _visualization(panel, self.styles)
        options = panel.get("queryOptions", {"maxDataPoints": 45000})
        if kind == "text":
            options = {"timeFrom": time, "hideTimeOverride": True} if time else {}
        group = {"queries": [_query(q, self.config, self.resources) for q in queries],
                 "queryOptions": options, "transformations": panel.get("transformations", [])}
        spec = {"id": panel["id"], "title": panel["title"], "description": panel.get("description", ""),
                "links": [], "data": {"kind": "QueryGroup", "spec": group},
                "vizConfig": {"kind": "VizConfig", "group": kind, "version": "13.2.0", "spec": viz}}
        self.elements[name] = {"kind": "Panel", "spec": spec}
        items.append(_item(name, panel.get("focus")))
        if "guide" in panel:
            self.add(panel["guide"], items, time=options.get("timeFrom"))

    def overview_tab(self):
        rows = []
        for key, title, height in (("path", "通信経路と稼働状況", 538),
                                   ("focus", "選択したリソースのサマリ", 142),
                                   ("summary", "全リソースのサマリ", 136)):
            grid = {"columnWidthMode": "standard", "maxColumnCount": 1,
                    "rowHeight": height, "rowHeightMode": "custom", "items": []}
            row = {"title": title, "collapse": False, "layout": {"kind": "AutoGridLayout", "spec": grid}}
            if key == "path":
                for panel in self.overview[key]:
                    self.add(panel, grid["items"])
            else:
                # 表示名と並び順は詳細タブを正とする。同じタブの複数の指標は一度に表示する。
                group = "focus" if key == "focus" else "tab"
                for tab, page in self.pages.items():
                    before = len(grid["items"])
                    for panel in self.overview[key]:
                        if panel[group] == tab:
                            self.add({**panel, "title": page["tab"] + " ｜ " + panel["title"]}, grid["items"])
                    if len(grid["items"]) == before:
                        raise ValueError(f"Missing dashboard {key} for {tab}")
            if key == "focus":
                row["variables"] = [_selector(self.pages)]
                grid["maxColumnCount"] = 2
            if key == "summary":
                grid.update(columnWidthMode="custom", columnWidth=245, maxColumnCount=3)
            rows.append({"kind": "RowsLayoutRow", "spec": row})
        return _tab("全体概要", "RowsLayout", {"rows": rows})

    def tabs(self):
        yield self.overview_tab()
        for page in self.pages.values():
            items = []
            for panel in page["panels"]:
                self.add(panel, items)
            if not items:
                raise ValueError("Empty dashboard resource tab")
            yield _tab(page["tab"], "AutoGridLayout", {"items": items, "columnWidthMode": "narrow",
                                                        "maxColumnCount": 2, "rowHeightMode": "standard"})


def build_dashboard(config: dict, resources: dict) -> dict:
    """照合済みの監視対象から組み込み Grafana の画面定義を生成する。

    表示幅や編集履歴に由来する Grafana の管理値は含めない。
    """
    panels = _Panels(config, resources)
    tabs = list(panels.tabs())
    apply_capacity(panels.elements, resources)
    return {
        "title": resources["board"]["name"], "editable": True, "cursorSync": "Crosshair",
        "links": [], "liveNow": False, "preload": False, "tags": [],
        "timeSettings": {"from": "now-24h", "to": "now", "timezone": "browser",
                         "fiscalYearStartMonth": 0, "hideTimepicker": False, "autoRefresh": "",
                         "autoRefreshIntervals": ["5s", "10s", "30s", "1m", "5m", "15m", "30m", "1h", "2h", "1d"]},
        "annotations": [{"kind": "AnnotationQuery", "spec": {
            "builtIn": True, "enable": True, "hide": True, "iconColor": "rgba(0, 211, 255, 1)",
            "name": "Annotations & Alerts", "query": {"datasource": {"name": "-- Grafana --"},
                                                      "group": "grafana", "kind": "DataQuery", "spec": {}, "version": "v0"},
        }}],
        "variables": [{"kind": "DatasourceVariable", "spec": {
            "allowCustomValue": True, "current": {"text": "", "value": ""}, "hide": "hideVariable",
            "includeAll": False, "multi": False, "name": "ds", "options": [], "pluginId": PLUGIN,
            "refresh": "onDashboardLoad", "regex": "", "skipUrlSync": False,
        }}],
        "layout": {"kind": "TabsLayout", "spec": {"tabs": tabs}}, "elements": panels.elements,
    }
