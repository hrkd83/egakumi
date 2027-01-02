"""第17章で読み取った構成に合わせて Grafana の説明、参考線と状態判定を設定する。"""
from math import isfinite
import re


_APPS = {
    # 構成図の系列名、稼働数グラフ、30日グラフ、サマリ
    "audit": ("監査台数", 739, 753, 984),
    "pii": ("PII台数", 755, 769, 985),
    "broker": ("Broker台数", 771, 785, 986),
    "portal": ("Portal台数", 904, 918, 1002),
}


def _label(value):
    """説明欄に埋め込む SKU・サイズ名だけを通す。"""
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value) else "未取得"


def _size(value):
    return value if type(value) is int and value > 0 else None


def _range(scale, suffix):
    if isinstance(scale, dict):
        low, high = scale.get("min" + suffix), _size(scale.get("max" + suffix))
        if type(low) is int and high and 0 <= low <= high:
            return low, high
    return None, None


def _sku(resource):
    return resource.get("sku") or resource["properties"].get("sku") or {}


def _viz(panel):
    return panel["vizConfig"]["spec"]


def _defaults(panel):
    return _viz(panel)["fieldConfig"]["defaults"]


def _axis(panel, high):
    custom = _defaults(panel).setdefault("custom", {})
    if high is None:
        custom.pop("axisSoftMax", None)
    else:
        custom["axisSoftMax"] = high


def _thresholds(steps):
    return {"mode": "absolute", "steps": [
        {"color": color} if level is None else {"color": color, "value": level} for color, level in steps]}


def _availability(minimum, *, canvas=False):
    red, orange, green, gray = (("#FFD3D0", "#FFE5AE", "#CBF1DE", "#DCE3EB") if canvas
                                else ("red", "orange", "green", "gray"))
    base = None if canvas else 0
    if minimum is None:
        return _thresholds([(gray, base)])
    if minimum == 0:
        return _thresholds([(green, base)])
    # 1分平均のレプリカ数には小数がある。0台と最小未満を区別する。
    return _thresholds([(red, base), (orange, 0.001), (green, minimum)])


def _allocation(template):
    containers = template.get("containers") or []
    if len(containers) != 1:
        return ""
    settings = containers[0].get("resources") or {}
    cpu, memory = settings.get("cpu"), settings.get("memory")
    items = []
    if type(cpu) in (int, float) and isfinite(cpu) and cpu > 0:
        items.append(f"{cpu:g} vCPU")
    if isinstance(memory, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?[MG]i", memory):
        items.append(memory[:-2] + " " + memory[-2:] + "B")
    return "、1台あたり " + "・".join(items) if items else ""


def _sql(database):
    props = database["properties"]
    sku = props.get("currentSku") or _sku(database)
    tier = sku.get("tier")
    parts = [_label(sku.get("name"))]
    capacity = _size(sku.get("capacity"))
    if capacity and tier in ("Basic", "Standard", "Premium"):
        parts.append(f"{capacity} DTU")
    elif capacity and tier in ("GeneralPurpose", "BusinessCritical", "Hyperscale"):
        parts.append(f"{capacity} vCore")
    limit = _size(props.get("maxSizeBytes"))
    if limit:
        parts.append(f"最大 {limit / 2**30:g} GiB")
    return "・".join(parts)


def _add_setting(panel, message):
    """既存の判断・調査手順を保ち、設定値は冒頭にまとめる。"""
    options = _viz(panel)["options"]
    options["content"] = f"**配備時の設定**　{message}\n\n" + options["content"]


def _guide(panel, metric, criteria, investigate):
    _viz(panel)["options"]["content"] = (
        f"{metric}\n\n**判断の目安**　{criteria}\n\n**確認する場所**　{investigate}")


def _gateway(panels, resource):
    props = resource["properties"]
    sku = _sku(resource)
    low, high = _range(props.get("autoscaleConfiguration"), "Capacity")
    if not props.get("autoscaleConfiguration") and _size(sku.get("capacity")):
        low = high = sku["capacity"]
    lines = [("transparent", 0)]
    scale = "台数設定は未取得"
    guide = "台数に基づく参考線は表示しません。"
    if high:
        scale = f"最小 {low} 台・最大 {high} 台" if low != high else f"{high} 台固定"
    if high and sku.get("name") in ("WAF_v2", "Standard_v2"):
        # v2 の計算量を比較する目安。容量単位には接続数と帯域も影響する。
        if 0 < low < high:
            lines.append(("orange", low * 10))
        lines.append(("red", high * 10))
        lower = f"橙は最小台数分の {low * 10}、" if 0 < low < high else ""
        guide = f"1台あたり10演算単位で換算し、{lower}赤は最大台数分の {high * 10} を示します。"
    setting = f"{_label(sku.get('name'))}、{scale}。"
    compute = "TLS 接続、WAF 検査、URL 書き換えなどに使った演算量です。CPU 使用率とは単位が異なります。"
    hosts = "5分ごとにアクセスログの InstanceId を重複なく数えます。要求を処理しなかった台は含みません。"
    for number, period in ((709, "1分平均"), (708, "1分平均の日最大・日平均"), (710, "30日間の1分平均")):
        chart = panels[number]
        chart["description"] = f"ComputeUnits · {period}　{compute}{setting}{guide}参考線は処理の上限を示しません。"
        _defaults(chart)["thresholds"] = _thresholds(lines)
        _axis(chart, round(high * 10 * 1.12, 2) if len(lines) > 1 else None)
    panels[707]["description"] = f"AGWAccessLogs · InstanceId　{hosts}{setting}"
    _axis(panels[707], high)
    _guide(panels[715], setting + compute, guide + "参考線は処理の上限を示しません。",
           "高い状態が続いたら、同時刻の処理台数、接続数、WAF のログを確認します。")
    _guide(panels[716], setting + hosts,
           "最小設定を下回っても、アクセスが少なければ正常な場合があります。欠測は停止と区別します。",
           "最大台数付近が続く場合は演算量や応答時間を調べます。点がなければ要求数とログの取り込みを確認します。")


def _overview(resources):
    route = "PII マスク中継を経由しない Foundry 宛ての操作は APIM から直接転送します。"
    audit = "Event Hubs のサーバーエラーが1件以上、監査索引の遅延または記録の経過が30分以上、" if "audit" in resources else ""
    return (
        route + "リソース名か値にポインターを合わせると関連指標を確認できます。点線は処理の向きを示し、通信量や疎通には連動しません。"
        "色の判定には期間中の最終取得値を使います。Azure のアラートとは判定期間が異なります。"
        "アプリの台数が最小設定を下回れば注意です。最小設定が1台以上で0台なら異常です。"
        "管理VMは可用性が100%なら正常、0%なら異常、その間は注意です。収集が止まると停止前の値が残るため、計画停止や現在の電源状態と照合します。"
        "その他の異常の目安は、AppGW の異常ホスト数が0超、Firewall 正常性が100%未満、APIM 容量と SQL 領域が95%以上、"
        "言語モデルと監査 Blob の可用性が99%未満、" + audit + "Language のサーバーエラーが1件以上、Cosmos DB の要求制限率が0超です。"
    )


def _apps(panels, resources):
    canvas = panels[1032]
    overrides = _viz(canvas)["fieldConfig"]["overrides"]
    canvas["description"] = _overview(resources)
    for key, (label, recent, trend, summary) in _APPS.items():
        if key == "audit" and key not in resources:
            continue
        template = resources[key]["properties"].get("template") or {}
        low, high = _range(template.get("scale"), "Replicas")
        scale = "レプリカ数の設定は未取得"
        lines = [("transparent", 0)]
        guide = "最小設定を確認できないため、稼働台数は灰色で表示します。"
        if high:
            scale = f"最小 {low} 台・最大 {high} 台" if low != high else f"{high} 台固定"
            guide = "最小未満は注意、0台は異常です。" if low else "0台への縮小が許可されています。"
            if low:
                lines.append(("green", low))
            if high != low:
                lines.append(("orange", high))
        for number in (recent, trend):
            chart = panels[number]
            _axis(chart, high)
            _defaults(chart)["thresholds"] = _thresholds(lines)
            _defaults(chart)["custom"]["thresholdsStyle"] = {"mode": "dashed"}
            _add_setting(panels[number + 1], scale + _allocation(template) + "。")
        _defaults(panels[summary])["thresholds"] = _availability(low)
        panels[summary]["description"] = f"選択期間の直近の1分平均です。{scale}。{guide}増減中は小数になります。"
        for override in overrides:
            if override["matcher"].get("options") == label:
                for prop in override["properties"]:
                    if prop["id"] == "thresholds":
                        prop["value"] = _availability(low, canvas=True)


def _apim(panels, resource):
    sku = _sku(resource)
    name, units = _label(sku.get("name")), _size(sku.get("capacity"))
    size = f"{units} ユニット" if units else "ユニット数未取得"
    setting = f"{name}、{size}。"
    metric = "Capacity は CPU、メモリ、ネットワークの待ち行列の長さを反映した負荷の指標です。"
    if name == "Premium":
        guide = "容量アラートは直近15分の平均が 80% を超えると発報します。"
        planning = "高負荷の時間帯が長くなり、応答時間も伸びていれば増設を検討します。"
    elif name == "Developer":
        guide = "Developer の値は参考値です。容量アラートの対象外です。"
        planning = "開発用の負荷傾向を確認します。増設の判断には本番相当の SKU での負荷試験を使います。"
    else:
        guide = "SKU と監視設定を確認してください。"
        planning = "設定と要求数を確認してから増設を検討します。"
    panels[799]["description"] = "Capacity · 1分平均　" + setting + metric + guide
    panels[983]["description"] = "選択期間に取得した1分平均の最大値です。" + setting + guide
    _guide(panels[800], setting + metric, "橙の 80% と赤の 95% は点検の目安です。" + guide,
           "要求数、転送先の応答時間、ポリシー処理の変化を確認します。")
    _guide(panels[810], setting + "日最大は短い集中、日平均は負荷が続いた日の比較に使います。",
           planning, "高い日の1分平均を開き、継続時間と時間帯を調べます。" + guide)


def _other(panels, resources):
    firewall = resources["firewall"]
    tier = _label(_sku(firewall).get("tier"))
    low, high = _range(firewall["properties"].get("autoscaleConfiguration"), "Capacity")
    scale = f"最小 {low}・最大 {high} 容量単位" if high else "容量の上下限は未指定または未取得"
    _add_setting(panels[730], f"Firewall {tier}、{scale}。")
    for number in (729, 735):
        _axis(panels[number], high)
    if "hub" in resources:
        sku = _sku(resources["hub"])
        name, count = _label(sku.get("name")), _size(sku.get("capacity"))
        unit = {"Standard": "TU", "Premium": "PU", "Basic": "TU"}.get(name)
        size = f"{count} {unit}" if unit and count else "容量未取得"
        _add_setting(panels[832], f"Event Hubs {name}、{size}。")
    _add_setting(panels[864], f"Broker は {_sql(resources['brokerDb'])}。Portal は {_sql(resources['portalDb'])}。")
    vm = resources["vm"]["properties"]
    size = _label((vm.get("hardwareProfile") or {}).get("vmSize"))
    disk = (vm.get("storageProfile") or {}).get("osDisk") or {}
    limit = _size(disk.get("diskSizeGB"))
    storage = f"、OS ディスク {limit} GiB" if limit else ""
    _add_setting(panels[937], f"VM サイズ {size}{storage}。")


def apply_capacity(elements: dict, resources: dict) -> None:
    """構築環境に合わせて、生成途中の Grafana v2 パネルを更新する。"""
    panels = {entry["spec"]["id"]: entry["spec"] for entry in elements.values() if entry["kind"] == "Panel"}
    _gateway(panels, resources["gateway"])
    _apps(panels, resources)
    _apim(panels, resources["apim"])
    _other(panels, resources)
