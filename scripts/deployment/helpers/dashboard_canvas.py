"""全体概要の相対配置と接続線を組み立てる。絶対座標は閲覧時に Grafana が計算する。"""
from urllib.parse import quote
import json


def _link(board_id, focus):
    query = {"from": "now-24h", "to": "now", "timezone": "browser",
             "var-focusResource": focus, "var-ds": "azure-monitor", "dtab": "全体概要"}
    return ("https://portal.azure.com#view/Microsoft_Azure_Monitoring/AzureGrafana.ReactView/"
            "GalleryType/azure%20monitor/ConfigurationId/" + quote(board_id, safe="") +
            "/QueryParams/" + quote(json.dumps(query, ensure_ascii=False, separators=(",", ":")), safe=""))


def _connections(path):
    """同じ端点に動く点と細い実線を重ね、矢印の先端は実線だけに付ける。"""
    for key in ("dot", "line"):
        moving = key == "dot"
        connection = {
            "targetName": path["to"], "source": path["start"], "target": path["end"],
            "path": "straight", "vertices": [], "color": {"fixed": path[key]},
            "size": {"fixed": path[key + "Width"], "min": 1, "max": 10},
            "lineStyle": {"animate": moving, "style": "dotted" if moving else "solid"},
        }
        if moving:
            connection["direction"] = {"mode": "fixed", "fixed": "none"}
        yield connection


def _without_audit(items):
    """本文監査のない環境では Firewall と APIM を直接結び、診断ログの保存先を残す。"""
    omit = {"本文監査中継", "Event Hubs", "監査索引", "索引処理の範囲", "索引", "キャプチャ", "非同期注釈"}
    for item in items:
        key = item["name"].split(" ｜ ")[0]
        if key in omit:
            continue
        if key == "上段 監査・アクセス制御":
            item["config"]["text"]["fixed"] = "アクセス制御"
        for path in item.get("paths", []):
            if path["to"] == "本文監査中継 ｜ カード":
                path["to"] = "APIM ｜ カード"
        yield item


def configure_canvas(viz: dict, resources: dict, details: dict, queries: list) -> None:
    """構成図に配備先のリンク、表示領域に対する相対座標、状態判定を設定する。"""
    root = viz["options"]["root"]
    if "audit" not in resources:
        root["elements"] = list(_without_audit(root["elements"]))
    names = {obj["name"] for obj in root["elements"]}
    for item in root["elements"]:
        x, y, width, height = item["placement"]
        item["constraint"] = {"horizontal": "scale", "vertical": "scale"}
        item["placement"] = {"left": x / 10, "right": (1000 - x - width) / 10,
                             "top": y * 100 / 496, "bottom": (496 - y - height) * 100 / 496, "rotation": 0}
        if "paths" in item:
            paths = item.pop("paths")
            if any(path["to"] not in names for path in paths):
                raise ValueError("Incomplete dashboard diagram connection")
            item["connections"] = [wire for path in paths for wire in _connections(path)]
        if "focus" in item:
            detail = details[item.pop("focus")]
            url = _link(resources["board"]["id"], detail["tab"])
            item["links"] = [{"targetBlank": True, "title": title, "url": url} for title in detail["lines"]]
    fields = {q["alias"] for q in queries if "alias" in q}
    if "audit" in resources:
        fields.update({"索引経過", "索引遅延", "記録の経過"})
    config = viz["fieldConfig"]
    config["overrides"] = [o for o in config["overrides"] if o["matcher"]["options"] in fields]
