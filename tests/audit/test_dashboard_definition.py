"""合成した配備先で、全画面の配置、データ参照、環境別の表示基準をまとめて検証する。"""
from collections import Counter
import json
import unittest
from urllib.parse import unquote

from deployment.helpers.configuration import normalize_configuration
from deployment.helpers.dashboard_definition import build_dashboard
from deployment.helpers.dashboard_resources import _targets
from tests import REPOSITORY
from tests.support.configuration_fixtures import fixture, profile_options


def _environment(profile="dev", *, audit=True):
    raw = fixture()
    raw["productName"] = "samplelonger"
    raw["foundryLocations"].update(foundryLanguage="westus3", foundryCreative="centralus")
    config = normalize_configuration(raw, base_directory=REPOSITORY / "infra/config")
    config["network"]["subnetPrefixes"]["pii"] = "192.0.2.0/26"
    if audit:
        config["network"]["subnetPrefixes"]["relay"] = "192.0.2.64/26"
    ids, regions = _targets(config)
    resources = {key: {"id": value, "name": value.rsplit("/", 1)[1],
                       "location": regions.get(key, config["location"]), "properties": {}}
                 for key, value in ids.items()}
    # 同じ入力に対し、Azure の応答だけをプロファイル別の合成データに置き換える。
    options = profile_options(profile)
    gateway, app, services = (options[k] for k in ("gateway", "credentialBroker", "services"))
    resources["gateway"]["properties"] = {
        "sku": {"name": gateway["skuName"]},
        "autoscaleConfiguration": {"minCapacity": gateway["autoscaleMinCapacity"],
                                   "maxCapacity": gateway["autoscaleMaxCapacity"]}}
    resources["broker"]["properties"]["template"] = {
        "scale": {k: app[k] for k in ("minReplicas", "maxReplicas")},
        "containers": [{"resources": {k: app[k] for k in ("cpu", "memory")}}]}
    resources["apim"]["sku"] = {"name": services["apimSkuName"], "capacity": services["apimCapacity"]}
    for key, sql in (("brokerDb", app), ("portalDb", options["portalAuthentication"])):
        resources[key]["sku"] = {"name": sql["sqlSkuName"], "capacity": sql["sqlCapacity"], "tier": sql["sqlTier"]}
        resources[key]["properties"]["maxSizeBytes"] = sql["sqlMaxSizeGB"] * 2**30
    if audit:
        source = REPOSITORY / "infra/config/capacity/event-hubs.json"
        hub = json.loads(source.read_text(encoding="utf-8"))["profiles"][profile]["auditEventHubs"]
        resources["hub"]["sku"] = {"name": hub["sku"], "capacity": hub["units"]}
    return config, resources


def _items(layout):
    if layout["kind"] == "RowsLayout":
        for row in layout["spec"]["rows"]:
            yield from _items(row["spec"]["layout"])
    else:
        yield from layout["spec"]["items"]


class DashboardDefinitionTests(unittest.TestCase):
    def test_layout_and_each_query_resolve_in_the_deployed_environment(self):
        config, resources = _environment()
        model = build_dashboard(config, resources)
        tabs = model["layout"]["spec"]["tabs"]
        elements = model["elements"]
        self.assertEqual(len(tabs), 16)
        self.assertEqual(tabs[0]["spec"]["title"], "全体概要")
        names = [item["spec"]["element"]["name"] for tab in tabs for item in _items(tab["spec"]["layout"])]
        self.assertCountEqual(names, list(elements))
        kinds, queries, logs, metrics = Counter(), Counter(), [], set()
        for name, element in elements.items():
            panel = element["spec"]
            self.assertEqual(name, f"panel-{panel['id']}")
            self.assertTrue(panel["title"])
            viz = panel["vizConfig"]
            kinds[viz["group"]] += 1
            if viz["group"] == "text":
                self.assertTrue(viz["spec"]["options"]["content"].strip(), name)
            rows = panel["data"]["spec"]["queries"]
            self.assertEqual(len({q["spec"]["refId"] for q in rows}), len(rows))
            for row in rows:
                data = row["spec"]["query"]
                self.assertEqual(data["datasource"], {"name": "$ds"})
                query = data["spec"]
                self.assertEqual(query["subscription"], config["subscriptionId"])
                queries[query["queryType"]] += 1
                if "azureLogAnalytics" in query:
                    log = query["azureLogAnalytics"]
                    self.assertEqual(log["resources"], [resources["workspace"]["id"]])
                    self.assertNotIn("@{", log["query"])
                    logs.append(log["query"])
                else:
                    metric = query["azureMonitor"]
                    target, = metric["resources"]
                    self.assertEqual(metric["metricNamespace"], target["metricNamespace"])
                    self.assertEqual(target["subscription"], config["subscriptionId"])
                    self.assertIn(target["resourceGroup"], config["resourceGroupNames"].values())
                    metrics.add((target["metricNamespace"], target["resourceName"], target["region"]))
        self.assertEqual(kinds, {"canvas": 1, "timeseries": 121, "stat": 53, "text": 121})
        self.assertEqual(queries, {"Azure Monitor": 332, "Azure Log Analytics": 17})
        self.assertIn(("Microsoft.CognitiveServices/accounts", resources["foundryLanguage"]["name"], "westus3"), metrics)
        self.assertIn(("Microsoft.CognitiveServices/accounts", resources["foundryCreative"]["name"], "centralus"), metrics)
        self.assertIn(("Microsoft.Sql/servers/databases", "sql-test-samplelonger/" + resources["portalDb"]["name"],
                       config["location"]), metrics)
        self.assertIn(("Microsoft.Storage/storageAccounts/blobServices", resources["collectPlatform"]["name"] + "/default",
                       config["location"]), metrics)
        for job in ("scheduler", "tls", "index"):
            self.assertIn(f"caj-test-samplelonger-{job}", "\n".join(logs))

    def test_diagram_links_and_selections_match_the_enabled_features(self):
        for audit in (False, True):
            with self.subTest(audit=audit):
                config, resources = _environment(audit=audit)
                model = build_dashboard(config, resources)
                tabs = model["layout"]["spec"]["tabs"]
                self.assertEqual(len(tabs), 14 + 2 * int(audit))
                rows = tabs[0]["spec"]["layout"]["spec"]["rows"]
                self.assertEqual([row["spec"]["title"] for row in rows],
                                 ["通信経路と稼働状況", "選択したリソースのサマリ", "全リソースのサマリ"])
                focus = rows[1]["spec"]
                control, = focus["variables"]
                pairs = [part.split(" : ") for part in control["spec"]["query"].split(", ")]
                labels, choices = zip(*pairs)
                self.assertEqual(list(labels), [tab["spec"]["title"] for tab in tabs[1:]])
                self.assertEqual(len(set(labels)), len(labels))
                self.assertEqual(len(set(choices)), len(choices))
                self.assertEqual(control["spec"]["current"], {"text": labels[0], "value": choices[0]})
                self.assertEqual(focus["layout"]["spec"]["maxColumnCount"], 2)
                conditions = [item["spec"]["conditionalRendering"]["spec"]["items"][0]["spec"]["value"]
                              for item in _items(focus["layout"])]
                self.assertEqual(list(choices), list(dict.fromkeys(conditions)))
                self.assertEqual(Counter(conditions), Counter(choices + ("sql", "foundry") + (("operations",) if audit else ())))
                def titles(row):
                    return [model["elements"][i["spec"]["element"]["name"]]["spec"]["title"]
                            for i in _items(row["layout"])]
                selected = titles(focus)
                self.assertEqual([s.split(" ｜ ")[0] for s in selected],
                                 [dict(zip(choices, labels))[k] for k in conditions])
                self.assertCountEqual([s for s in selected if s.startswith("SQL Database ｜ ")],
                                      ["SQL Database ｜ Portal", "SQL Database ｜ Broker"])
                self.assertEqual(tuple(dict.fromkeys(s.split(" ｜ ")[0] for s in titles(rows[2]["spec"]))), labels)
                self.assertIn("pii", choices)
                for key in ("audit", "hub"):
                    self.assertEqual(key in choices, audit)
                canvas = model["elements"]["panel-1032"]["spec"]["vizConfig"]["spec"]
                nodes = canvas["options"]["root"]["elements"]
                names = {node["name"] for node in nodes}
                links, connections = set(), set()
                for node in nodes:
                    self.assertEqual(node["constraint"], {"horizontal": "scale", "vertical": "scale"})
                    for link in node.get("links", []):
                        target, query = unquote(link["url"]).split("/QueryParams/")
                        self.assertTrue(target.endswith(resources["board"]["id"]))
                        links.add(json.loads(query)["var-focusResource"])
                    for edge in node.get("connections", []):
                        self.assertIn(edge["targetName"], names)
                        if edge["lineStyle"]["animate"]:
                            connections.add((node["name"], edge["targetName"]))
                # Key Vault は通信経路の外。運用基盤は監査索引から参照する。
                self.assertSetEqual(links, set(choices) - ({"vaults"} if audit else {"vaults", "operations"}))
                self.assertEqual(len(connections), 14 - 4 * int(not audit))
                self.assertIn(("Firewall ｜ カード", ("本文監査中継" if audit else "APIM") + " ｜ カード"), connections)
                self.assertIn(("APIM ｜ カード", "PII マスク中継 ｜ カード"), connections)

    def test_management_vm_health_is_visible_in_the_diagram_both_summaries_and_tab(self):
        for audit in (False, True):
            with self.subTest(audit=audit):
                board = build_dashboard(*_environment(audit=audit))
                panels = {p["spec"]["id"]: p["spec"] for p in board["elements"].values()}
                canvas = panels[1032]["vizConfig"]["spec"]
                nodes = {n["name"]: n for n in canvas["options"]["root"]["elements"]}
                state = nodes["管理VM ｜ 直近の状態"]["background"]["color"]["field"]
                self.assertEqual(state, "管理VM可用性")
                self.assertEqual(nodes["管理VM ｜ 点検値"]["config"]["text"]["field"], state)
                self.assertEqual(nodes["管理VM ｜ サマリ"]["config"]["text"]["fixed"], "管理VM")
                self.assertFalse(nodes["管理VM ｜ カード"].get("connections"))
                field, = [o for o in canvas["fieldConfig"]["overrides"] if o["matcher"]["options"] == state]
                props = {p["id"]: p["value"] for p in field["properties"]}
                self.assertEqual(props["unit"], "percentunit")
                self.assertEqual([s["value"] for s in props["thresholds"]["steps"]], [0, 0.000001, 1])
                for number in (1032, 1034, 1036, 1038):
                    queries = panels[number]["data"]["spec"]["queries"]
                    metrics = [q["spec"]["query"]["spec"].get("azureMonitor", {}) for q in queries]
                    vm, = [m for m in metrics if m.get("metricName") == "VmAvailabilityMetric"]
                    self.assertEqual(vm["metricNamespace"], "Microsoft.Compute/virtualMachines")
                    self.assertEqual((vm["aggregation"], vm["timeGrain"]), ("Average", "PT1M"))
                # Azure Monitor が返す単位より優先して、0〜1 の可用性を百分率で表示する。
                for number in (1034, 1036, 1038):
                    fields = panels[number]["vizConfig"]["spec"]["fieldConfig"]
                    override, = [entry for entry in fields["overrides"]
                                 if entry["matcher"] == {"id": "byFrameRefID", "options": "A"}]
                    props = {p["id"]: p["value"] for p in override["properties"]}
                    self.assertEqual(props["unit"], "percentunit")
                    self.assertEqual(props.get("decimals", fields["defaults"].get("decimals")), 1)
                for number in (1034, 1036, 1037, 1004):
                    self.assertTrue(panels[number]["title"].startswith("管理VM ｜ "))

    def test_deployed_settings_take_precedence_over_input_profile(self):
        for profile in ("prod", "stg", "dev"):
            with self.subTest(profile=profile):
                config, resources = _environment(profile)
                board = build_dashboard(config, resources)

                def guide(number):
                    return board["elements"][f"panel-{number}"]["spec"]["vizConfig"]["spec"]["options"]["content"]

                gateway = resources["gateway"]["properties"]["autoscaleConfiguration"]
                broker = resources["broker"]["properties"]["template"]["scale"]
                apim = resources["apim"]["sku"]
                hub = resources["hub"]["sku"]
                self.assertIn(f"最小 {gateway['minCapacity']} 台・最大 {gateway['maxCapacity']} 台", guide(715))
                self.assertIn(f"最小 {broker['minReplicas']} 台・最大 {broker['maxReplicas']} 台", guide(772))
                self.assertIn(f"{apim['name']}、{apim['capacity']} ユニット", guide(800))
                self.assertIn(f"{hub['name']}、{hub['capacity']} " + ("TU" if profile == "dev" else "PU"), guide(832))
                self.assertIn("5 DTU" if profile == "dev" else "2 vCore", guide(864))
                self.assertEqual(build_dashboard(config, resources), board)
