"""通常の APIM 公開。現行 ARM の出力と現在の管理面だけを比較する。"""
from __future__ import annotations

import copy
from dataclasses import replace
import json
import re
import time
from xml.etree import ElementTree as ET

from deployment.helpers.apim_api_request import API_REQUEST_PREPARATION_ID
from deployment.helpers.apim_api_settings import API_SETTINGS_SOURCE_VARIABLE, _source_settings
from deployment.lifecycle import DeploymentError, require_success
import entra_publication as graph


def _policy(resource):
    return "/policyFragments/" in resource or resource.endswith("/policies/policy")


def _matches(resource, actual, target):
    if _policy(resource):
        try:
            graph._same_xml(actual.get("value"), target["value"], fragment="/policyFragments/" in resource,
                            inherited="/apis/" in resource and "/apis/credential-manager-browser/" not in resource)
        except ValueError:
            return False
        return True
    if "/operations/" in resource:
        return graph._operation_routing_matches(actual, target)
    if resource.endswith("/diagnostics/azuremonitor"):
        # Azure Monitor は Bicep の整数のサンプリング率を JSON の小数で返す。
        # 数値が等しいこのフィールドだけを揃え、本文上限・秘匿・ログの型は厳密に保つ。
        sampling = actual.get("sampling")
        observed = sampling.get("percentage") if isinstance(sampling, dict) else None
        expected = target.get("sampling", {}).get("percentage")
        if type(observed) is float and type(expected) is int and observed == expected:
            actual = {**actual, "sampling": {**sampling, "percentage": expected}}
    if "type" in target:
        actual = {**actual, "type": actual.get("type", actual.get("apiType", "http"))}
    return graph._resource_properties_match(resource, actual, target)


def _desired(plan, source, browser, authentication, template):
    """生成元が所有する定義だけを取り出す。基盤の接続や秘密参照は含めない。"""
    apim = plan["apimId"]
    names = {entry["name"] for entry in source["apis"]}
    manifest = graph.source_manifest(source, apim, names, authentication["value"])
    roots = copy.deepcopy(manifest.api_properties)
    children = dict(manifest.api_children)
    policies = dict(manifest.policies)
    internal = {}
    if browser:
        graph.validate_browser_source(browser)
        root = apim + "/apis/" + browser["name"]
        roots[root] = dict(browser["properties"])
        for entry in browser["operations"]:
            children[root + "/operations/" + entry["name"]] = entry["properties"]
        for entry in browser["policies"]:
            policies[apim + entry["suffix"]] = entry["value"]
        internal = {"credential-manager-login": "Personal connection sign-in",
                    "credential-manager-browser": "Personal connection browser callback"}
    if set(roots) != set(plan["publishedApiIds"]) or bool(browser) != bool(plan.get("credentialLogin")):
        raise ValueError("The current generated APIs must match the complete publication inputs")

    resources = {**manifest.named_values, **manifest.backends}
    product = apim + "/products/" + graph.RELEASED_PRODUCT_ID
    symbols = template["resources"]
    if "releasedProduct" in symbols:
        resources[product] = symbols["releasedProduct"]["properties"]
    if plan["entraAuthentication"].get("enabled"):
        employee = apim + "/products/" + graph.ENTRA_OPEN_PRODUCT_ID
        resources[employee] = graph.OPEN_PRODUCT_PROPERTIES
        policies[employee + "/policies/policy"] = graph.OPEN_PRODUCT_POLICY

    diagnostics = {}
    if "publication" in source:
        info = source["publication"]
        descriptions = {}
        for entry in info["descriptions"]:
            name = graph._identifier(entry["name"])
            if name in descriptions or set(entry) != {"name", "displayName", "description"}:
                raise ValueError("Duplicate or incomplete publication descriptions")
            descriptions[name] = {key: entry[key] for key in ("displayName", "description")}
        descriptions.update({name: {"displayName": value} for name, value in internal.items()})
        if set(descriptions) != names | set(internal) or not set(info["llm"]) <= names:
            raise ValueError("The diagnostic and catalog source must represent the reviewed APIs")
        logger = apim + "/loggers/azuremonitor"
        resources[logger] = symbols["azureMonitorLogger"]["properties"]
        for root in [apim, *roots]:
            name = root.rsplit("/", 1)[-1]
            if root == apim:
                diagnostic = "globalDiagnostic"
            else:
                roots[root].update(descriptions[name])
                diagnostic = "credentialLoginDiagnostics" if name in internal else "apiDiagnostics"
            settings = copy.deepcopy(symbols[diagnostic]["properties"])
            settings["loggerId"] = logger
            settings["frontend"] = {"request": info["globalRequest" if root == apim else "request"],
                                    "response": info["response"]}
            if "largeLanguageModel" in settings:
                settings["largeLanguageModel"] = {"logs": "enabled" if name in info["llm"] and root != apim else "disabled"}
            diagnostics[root + "/diagnostics/azuremonitor"] = settings
    resources.update(roots)
    resources.update(diagnostics)
    resources.update(children)
    for rid, value in policies.items():
        resources[rid] = {"format": "rawxml", "value": value}
        if "/policyFragments/" in rid:
            for symbol in symbols.values():
                if (symbol.get("type") == "Microsoft.ApiManagement/service/policyFragments"
                        and symbol.get("name", "").endswith(", '" + rid.rsplit("/", 1)[-1] + "')]")):
                    description = symbol.get("properties", {}).get("description")
                    if description and not description.startswith("["):
                        resources[rid]["description"] = description
    native = {api for api, products in manifest.products.items() if graph.RELEASED_PRODUCT_ID in products}
    employee = {apim + "/apis/" + graph._identifier(name)
                for name in plan["entraAuthentication"].get("apiNames", [])} if plan["entraAuthentication"].get("enabled") else set()
    if not employee <= set(manifest.operations):
        raise ValueError("The employee product may only include represented protected APIs")
    return manifest, resources, native, employee


def _association(apim, product, api):
    return apim + "/products/" + product + "/apis/" + api.rsplit("/", 1)[-1]


def _notify(on_plan, apim, create, update, delete):
    if on_plan is not None:
        on_plan({action: sorted(rid[len(apim):] for rid in ids) for action, ids in
                 (("create", create), ("update", update), ("delete", delete))})


def describe_initial(plan, source, browser, authentication, template, snapshot, on_plan):
    _, resources, native, employee = _desired(plan, source, browser, authentication, template)
    apim = plan["apimId"]
    update = {rid for rid in resources if rid in snapshot and snapshot[rid][2].get("statusCode") != 404
              and not _matches(rid, graph._properties(snapshot[rid][2]), resources[rid])}
    create = {rid for rid in resources if rid not in snapshot or snapshot[rid][2].get("statusCode") == 404}
    for product, members in ((graph.RELEASED_PRODUCT_ID, native), (graph.ENTRA_OPEN_PRODUCT_ID, employee)):
        create.update(_association(apim, product, api) for api in members)
    _notify(on_plan, apim, create, update, set())


def _read(rid, transport, snapshot, *, missing=False):
    body = graph._read(transport, rid, snapshot, raw=_policy(rid), missing=missing)
    if body is None:
        return None
    if (not (_policy(rid) and "id" not in body) and str(body.get("id")).casefold() != rid.casefold()
            or not isinstance(body.get("properties"), dict)):
        raise ValueError("The APIM child readback must identify the requested resource")
    return graph._properties(snapshot[rid][2])


def _inventory(rid, transport, snapshot):
    rows = graph._read(transport, rid, snapshot, collection=True)["value"]
    result, seen = set(), set()
    for row in rows:
        item = row.get("id") if isinstance(row, dict) else None
        if not isinstance(item, str) or not item.startswith(rid + "/") or item.casefold() in seen:
            raise ValueError("An APIM child inventory is ambiguous or outside the managed scope")
        graph._identifier(item[len(rid) + 1:])
        result.add(item)
        seen.add(item.casefold())
    return result


def _products(apim, api, transport, snapshot):
    ids = graph._read(transport, api + "/products", snapshot, collection=True)["value"]
    products = set()
    for row in ids:
        rid = row.get("id") if isinstance(row, dict) else None
        name = graph._identifier(rid.rsplit("/", 1)[-1] if isinstance(rid, str) else None)
        if rid not in (api + "/products/" + name, apim + "/products/" + name) or name in products:
            raise ValueError("The API Product inventory contains a foreign or duplicate association")
        products.add(name)
    return products


def _revision(api, transport, snapshot):
    revisions = graph._read(transport, api + "/revisions", snapshot, collection=True)["value"]
    expected = {"apiRevision": "1", "isCurrent": True, "isOnline": True,
                "apiId": "/apis/" + api.rsplit("/", 1)[-1] + ";rev=1"}
    if len(revisions) != 1 or not graph._contains(revisions[0], expected):
        raise ValueError("APIM updates require a single managed online revision")


def _managed_controls(api, kind, transport, snapshot, *, retiring=False):
    """親APIの現在の制御設定から、管理している操作・ツールの範囲を取り出す。"""
    suffix = "/operations/onHandshake" if kind == "websocket" else ""
    rid = api + suffix + "/policies/policy"
    # 所有判定のための再取得で、差分を計算した時点の ETag を更新しない。
    if rid not in snapshot:
        _read(rid, transport, snapshot, missing=True)
    observed = snapshot[rid][2]
    if observed["statusCode"] == 404:
        return None
    try:
        policy = graph._xml(graph._properties(observed).get("value"), inherited=True, previous_prm_guard=True)
        seed = policy.find("./inbound/set-variable[@name='" + API_SETTINGS_SOURCE_VARIABLE + "']")
        preparation = policy.find("./inbound/include-fragment[@id='" + API_REQUEST_PREPARATION_ID + "']")
        if seed is None or preparation is None or preparation.get("fragment-id") != API_REQUEST_PREPARATION_ID:
            return None
        settings = _source_settings(seed)
        audit, control = json.loads(settings["audit"]), json.loads(settings["control"])
        if (settings["apiType"] != kind or not isinstance(control.get("operationConstraints"), dict)
                or not isinstance(audit.get("backendService"), str) or not audit.get("serviceClass")
                or retiring and audit["serviceClass"] != "platform"):
            return None
        return control
    except ValueError:
        return None


def _check_removable_child(apim, child, rid, control, transport, snapshot):
    if control is None:
        raise ValueError("An unowned API child cannot be removed")
    name = rid.rsplit("/", 1)[-1]
    props = _read(rid, transport, snapshot)
    constraints = control["operationConstraints"]
    if child == "operations":
        if name not in constraints:
            raise ValueError("An operation outside the managed API policy must be retained")
        policy = _read(rid + "/policies/policy", transport, snapshot)
        graph._xml(policy.get("value"), inherited=True, previous_prm_guard=True)
    elif child == "schemas":
        kinds = {"document-analysis-public-contract": {"documentAnalysis", "documentAnalysisStatus"},
                 "pii-public-contract": {"pii"}}
        if (props.get("contentType") != "application/vnd.oai.openapi.components+json"
                or not any(isinstance(rule, dict) and rule.get("kind") in kinds.get(name, ())
                           for rule in constraints.values())):
            raise ValueError("The API contains an unowned schema")
    elif child == "tools":
        target = props.get("operationId")
        if (name != control.get("operationId") or props.get("displayName") != name
                or not isinstance(target, str) or not target.startswith(apim + "/apis/")
                or not target.endswith("/operations/" + name)):
            raise ValueError("The API contains an unowned tool")


def _validate_ownership(rid, actual, wanted):
    if "/backends/" in rid and (actual.get("credentials") or actual.get("protocol") != "http"
                               or actual.get("title") != wanted.get("title")):
        raise ValueError("An existing backend has conflicting ownership or credentials")
    if "/namedValues/" in rid and (actual.get("displayName") != wanted.get("displayName")
            or actual.get("secret") is not wanted.get("secret")
            or actual.get("secret") and not actual.get("keyVault", {}).get("secretIdentifier")):
        raise ValueError("The existing NamedValue cannot be replaced safely")
    if rid.endswith("/products/" + graph.RELEASED_PRODUCT_ID) and (
            actual.get("subscriptionRequired") is not True or actual.get("displayName") != wanted["displayName"]):
        raise ValueError("The released Product has a conflicting owner or subscription mode")
    if "/loggers/" in rid and actual.get("loggerType") != "azureMonitor":
        raise ValueError("The Azure Monitor logger has conflicting ownership")
    if "/diagnostics/" in rid and str(actual.get("loggerId")).casefold() != wanted["loggerId"].casefold():
        raise ValueError("The existing diagnostic targets another logger")


def _obsolete(apim, inventory, targets, transport, snapshot):
    """過去の出力から所有を推測せず、実ポリシー・専用設定・参照先を突き合わせる。"""
    stale = set()
    for api in sorted(inventory - targets):
        name = api.rsplit("/", 1)[-1]
        if name == graph.SAMPLE_API:
            continue
        props = _read(api, transport, snapshot)
        kind = props.get("type", props.get("apiType", "http"))
        if (props.get("subscriptionRequired") is not True or kind not in ("http", "websocket", "mcp")
                or props.get("apiVersionSetId") or props.get("apiVersion")):
            continue
        control = _managed_controls(api, kind, transport, snapshot, retiring=True)
        if control is None:
            continue
        backend = _read(apim + "/backends/" + name + "-backend", transport, snapshot, missing=True)
        value = _read(apim + "/namedValues/" + name + "-backend-audience", transport, snapshot, missing=True)
        if (not backend or not value or not props.get("displayName") or backend.get("title") != props["displayName"]
                or backend.get("protocol") != "http" or backend.get("credentials")
                or value.get("displayName") != name + "-backend-audience" or value.get("secret") is not False):
            continue
        if kind == "websocket" and (not str(props.get("serviceUrl", "")).startswith("wss://")
                or props["serviceUrl"].replace("wss://", "https://", 1) != backend.get("url")):
            continue
        if kind == "http":
            policy = graph._properties(snapshot[api + "/policies/policy"][2])
            root = graph._xml(policy["value"])
            if not any(node.get("backend-id") == name + "-backend" for node in root.iter("set-backend-service")):
                continue
        _revision(api, transport, snapshot)
        if _products(apim, api, transport, snapshot) - {graph.RELEASED_PRODUCT_ID, graph.ENTRA_OPEN_PRODUCT_ID}:
            raise ValueError("Retiring a managed API would alter an unrelated Product")
        for child in ("operations", "schemas", "tools"):
            ids = _inventory(api + "/" + child, transport, snapshot)
            if child == "operations" and kind == "websocket":
                if ids != {api + "/operations/onHandshake"}:
                    raise ValueError("An unrecognized WebSocket operation must be retained")
                continue
            for rid in ids:
                _check_removable_child(apim, child, rid, control, transport, snapshot)
        diagnostics = _inventory(api + "/diagnostics", transport, snapshot)
        if diagnostics - {api + "/diagnostics/azuremonitor"}:
            raise ValueError("Retiring an API would remove an unrelated diagnostic")
        for rid in diagnostics:
            if _read(rid, transport, snapshot).get("loggerId") != apim + "/loggers/azuremonitor":
                raise ValueError("Retiring an API would affect an external logger")
        stale.add(api)
    if stale:
        rows = graph._read(transport, apim + "/subscriptions", snapshot, collection=True)["value"]
        protected = {path.casefold() for api in stale for path in (api, api[len(apim):])}
        for row in rows:
            scope = row.get("properties", {}).get("scope") if isinstance(row, dict) else None
            if not isinstance(scope, str) or scope.rstrip("/").casefold().split(";rev=", 1)[0] in protected:
                raise ValueError("Retiring an API requires complete inventory and no retained direct subscription")
    return stale


def _check_tools(inventory, delete, transport, snapshot):
    if not inventory.intersection(delete) and not any("/operations/" in rid for rid in delete):
        return
    for api in sorted(inventory - delete):
        for tool in _inventory(api + "/tools", transport, snapshot) - delete:
            target = _read(tool, transport, snapshot).get("operationId")
            if (not isinstance(target, str) or any(target.casefold() == rid.casefold()
                    or target.casefold().startswith(rid.casefold() + "/") for rid in delete)):
                raise ValueError("A retained tool still refers to an operation selected for deletion")


def _retain_native_product(name, manifest, transport, snapshot):
    """所属をそのまま残す追加の購読必須製品を検証する。製品本体もポリシーも書き換えない。"""
    apim = manifest.apim_id
    product = apim + "/products/" + graph._identifier(name)
    if product in snapshot:
        return
    if _read(product, transport, snapshot).get("subscriptionRequired") is not True:
        raise ValueError("An unrelated Product must require a subscription")
    policy = _read(product + "/policies/policy", transport, snapshot, missing=True)
    if policy is None:
        return
    xml = policy.get("value")
    root = graph._xml(xml)
    inbound = root.find("inbound")
    if not len(inbound) or inbound[0].tag != "base":
        raise ValueError("Additional Product policies must inherit the common gateway policy first")
    for element, key, kind, expected in (
            ("include-fragment", "fragment-id", "policyFragments", manifest.policies),
            ("set-backend-service", "backend-id", "backends", manifest.backends)):
        for node in root.iter(element):
            if apim + "/" + kind + "/" + graph._identifier(node.get(key)) not in expected:
                raise ValueError("An additional Product references an unreviewed dependency")
    for value in re.findall(r"\{\{([^{}]+)\}\}", ET.tostring(root, encoding="unicode")):
        if apim + "/namedValues/" + graph._identifier(value) not in manifest.named_values:
            raise ValueError("An additional Product references an unreviewed NamedValue")


def _protect_shared_connections(apim, inventory, targets, resources, update, transport, snapshot):
    """独自API・製品・別の部品が使う接続先は同名のまま差し替えない。"""
    names = {rid.rsplit("/", 1)[-1] for rid in update if "/backends/" in rid or "/namedValues/" in rid}
    if not names:
        return
    policies = _inventory(apim + "/policyFragments", transport, snapshot) - resources.keys()
    policies.update(product + "/policies/policy" for product in _inventory(apim + "/products", transport, snapshot))
    for api in inventory - targets:
        if graph._properties(snapshot[api][2]).get("backendId") in names:
            raise ValueError("An independent API uses a backend selected for replacement")
        policies.add(api + "/policies/policy")
        policies.update(rid + "/policies/policy" for rid in _inventory(api + "/operations", transport, snapshot))
    for rid in sorted(policies):
        if rid not in snapshot:
            _read(rid, transport, snapshot, missing=True)
        if snapshot[rid][2]["statusCode"] == 404:
            continue
        value = graph._properties(snapshot[rid][2]).get("value")
        if not isinstance(value, str) or any(name.casefold() in value.casefold() for name in names):
            raise ValueError("An independent APIM policy uses a connection selected for replacement")


def _preflight(plan, manifest, resources, authentication, transport):
    apim, snapshot = plan["apimId"], {}
    targets = set(plan["publishedApiIds"])
    inventory = _inventory(apim + "/apis", transport, snapshot)
    delete = _obsolete(apim, inventory, targets, transport, snapshot)
    employee_state, employee = graph.read_open_product(apim, transport, allowed_api_ids=targets | delete)
    snapshot.update(employee_state)
    native, live = set(), {}
    retained = dict(manifest.products)
    for rid, expected in resources.items():
        previous = snapshot.get(rid)
        actual = _read(rid, transport, snapshot, missing=True)
        if previous and graph._signature(previous[2], resource_id=rid) != graph._signature(snapshot[rid][2], resource_id=rid):
            raise ValueError("An APIM resource changed during publication preflight")
        if actual is None:
            continue
        _validate_ownership(rid, actual, expected)
        live[rid] = actual
    global_id = apim + "/policies/policy"
    if live.get(global_id, {}).get("value") != authentication["previousValue"]:
        raise ValueError("The APIM global policy changed during publication preflight")
    for name, value in authentication.get("previousFragments", {}).items():
        rid = apim + "/policyFragments/" + name
        observed = live.get(rid) if rid in resources else _read(rid, transport, snapshot)
        if not observed or observed.get("value") != value:
            raise ValueError("The authentication fragment changed during publication preflight")
    for rid, expected in {**manifest.backends, **manifest.named_values}.items():
        if rid in resources:
            continue
        observed = _read(rid, transport, snapshot)
        if not graph._resource_properties_match(rid, observed, expected) or observed.get("credentials"):
            raise ValueError("A foundation dependency changed during publication preflight")
    if targets & inventory != targets & live.keys():
        raise ValueError("The managed API inventory changed during publication preflight")

    for api in sorted((targets & inventory) | delete.copy()):
        _revision(api, transport, snapshot)
        products = _products(apim, api, transport, snapshot)
        extra = products - {graph.RELEASED_PRODUCT_ID, graph.ENTRA_OPEN_PRODUCT_ID}
        if extra:
            if api not in manifest.products or api in delete:
                raise ValueError("An unowned API Product association must remain outside this publication")
            for product in sorted(extra):
                _retain_native_product(product, manifest, transport, snapshot)
            retained[api] = (*manifest.products[api], *sorted(extra))
        if (graph.ENTRA_OPEN_PRODUCT_ID in products) != (api in employee):
            raise ValueError("The employee and API Product inventories are inconsistent")
        if graph.RELEASED_PRODUCT_ID in products:
            native.add(api)
        if api in delete:
            continue
        name = api.rsplit("/", 1)[-1]
        current, expected = live[api], resources[api]
        kind = current.get("type", current.get("apiType", "http"))
        if (kind != expected["type"] or current.get("subscriptionRequired") is not expected["subscriptionRequired"]
                or current.get("subscriptionKeyParameterNames", {}).get("bearer") not in (None, "disabled")):
            raise ValueError("An existing API has incompatible routing or authentication")
        if name == "credential-manager-browser" or kind == "websocket":
            if _read(api + "/policies/policy", transport, snapshot, missing=True) is not None:
                raise ValueError("The browser and WebSocket API must have no API-level policy")
            if name == "credential-manager-browser" and (products or current.get("path") != expected["path"]):
                raise ValueError("The transaction-only browser API cannot be repurposed")
        control = _managed_controls(api, kind, transport, snapshot) if name != "credential-manager-browser" else None
        if name != "credential-manager-browser":
            policy_id = api + ("/operations/onHandshake" if kind == "websocket" else "") + "/policies/policy"
            matches = policy_id in live and _matches(policy_id, live[policy_id], resources[policy_id])
            if not matches and control is None:
                raise ValueError("An existing API cannot be identified as gateway-managed")
            if current.get("path") != expected["path"] and control is None:
                raise ValueError("The existing API path belongs to another definition")
        for child in ("operations", "tools", "schemas"):
            prefix = api + "/" + child
            observed = _inventory(prefix, transport, snapshot)
            if kind == "websocket" and child == "operations":
                if observed != {prefix + "/onHandshake"}:
                    raise ValueError("The system handshake cannot be replaced")
                continue
            if observed & resources.keys() != {rid for rid in live if rid.startswith(prefix + "/")
                                              and "/" not in rid[len(prefix) + 1:]}:
                raise ValueError("The API child inventory changed during publication preflight")
            for rid in observed - resources.keys():
                # 管理対象 API の単一revisionだけで、別の利用者が追加した子定義を保護する。
                if extra:
                    raise ValueError("Retiring an API child would affect an additional Product")
                _check_removable_child(apim, child, rid, control, transport, snapshot)
                delete.add(rid)
    _check_tools(inventory, delete, transport, snapshot)
    create = set(resources) - live.keys()
    update = {rid for rid in live if not _matches(rid, live[rid], resources[rid])}
    _protect_shared_connections(apim, inventory, targets, resources, update, transport, snapshot)
    return snapshot, create, update, delete, native, employee, replace(manifest, products=retained)


def _write(rid, properties, snapshot, transport, sleep, deadline):
    old = snapshot[rid][2]
    graph.verify_snapshot({rid: snapshot[rid]}, transport)
    headers = {"If-None-Match": "*"} if old["statusCode"] == 404 else {"If-Match": graph._etag(old)}
    path = rid + "?api-version=" + graph.APIM_API
    if properties is None:
        result = transport.request("DELETE", path, headers=headers)
        require_success(result, "Retire an unused APIM definition", allowed=(200, 202, 204))
        while time.monotonic() < deadline:
            if _read(rid, transport, snapshot, missing=True) is None:
                return
            sleep(1)
        raise DeploymentError("APIM deletion is still pending")
    result = transport.request("PUT", path, {"properties": properties}, headers=headers)
    require_success(result, "Apply the reviewed APIM definition", allowed=(200, 201, 202, 204))
    observed = graph._wait(transport, rid, sleep=sleep, deadline=deadline, raw=_policy(rid))
    if not _matches(rid, graph._properties(observed), properties):
        raise ValueError("The APIM update did not produce the reviewed definition")
    snapshot[rid] = (*snapshot[rid][:2], observed)


def _verify_removal(apim, rid, snapshot, transport):
    """所属変更と撤去の間に増えた購読・ツール・管理対象外の子定義を見逃さない。"""
    api = apim + "/apis/" + rid.removeprefix(apim + "/apis/").split("/", 1)[0]
    witnesses = {rid, api, api + "/revisions", api + "/products", api + "/policies/policy",
                 apim + "/subscriptions", apim + "/apis"}
    if rid == api:
        if snapshot[api + "/products"][2]["body"]["value"]:
            raise ValueError("Retiring an API cannot remove an unreviewed Product association")
        witnesses.update(key for key in snapshot if key.startswith(api + "/"))
        name = api.rsplit("/", 1)[-1]
        witnesses.update((apim + "/backends/" + name + "-backend",
                          apim + "/namedValues/" + name + "-backend-audience"))
    else:
        witnesses.add(rid + "/policies/policy")
    graph.verify_snapshot({key: snapshot[key] for key in witnesses if key in snapshot}, transport)
    if rid == api or "/operations/" in rid:
        inventory = {row["id"] for row in snapshot[apim + "/apis"][2]["body"]["value"]}
        _check_tools(inventory, {rid}, transport, {})


def _native(apim, api, add, transport, snapshot, sleep, deadline):
    product = apim + "/products/" + graph.RELEASED_PRODUCT_ID
    members = api + "/products"
    graph.verify_snapshot({rid: snapshot[rid] for rid in (api, product, members) if rid in snapshot}, transport)
    before_product = snapshot[product][2] if product in snapshot else None
    before = _products(apim, api, transport, snapshot)
    if (graph.RELEASED_PRODUCT_ID in before) == add:
        raise ValueError("The native Product membership changed before the write")
    path = _association(apim, graph.RELEASED_PRODUCT_ID, api) + "?api-version=" + graph.APIM_API
    result = transport.request("PUT" if add else "DELETE", path)
    require_success(result, "Update released API Product membership", allowed=(200, 201, 202, 204))
    expected = before | {graph.RELEASED_PRODUCT_ID} if add else before - {graph.RELEASED_PRODUCT_ID}
    while time.monotonic() < deadline:
        if _products(apim, api, transport, snapshot) == expected:
            if product in snapshot and _read(product, transport, snapshot) != graph._properties(before_product):
                raise ValueError("The released API Product changed concurrently")
            return
        sleep(1)
    raise DeploymentError("The released API Product membership update is still pending")


def _priority(rid):
    if "/namedValues/" in rid or "/backends/" in rid or "/loggers/" in rid:
        return 0
    if "/policyFragments/" in rid:
        return 1
    if "/products/" in rid:
        return 2 if not _policy(rid) else 3
    if "/apis/" not in rid:
        return 10 if _policy(rid) else 4
    if _policy(rid):
        return 9 if "/operations/" in rid else 6
    if "/schemas/" in rid or "/diagnostics/" in rid:
        return 5
    if "/tools/" in rid:
        return 9
    if "/operations/" in rid:
        return 8
    return 4


def reconcile(plan, source, browser, authentication, template, transport, *,
              update_firewall, on_plan, sleep, deadline):
    """単一の現行マニフェストに基盤所有の参照先を補完し、変更された定義だけを適用する。"""
    apim = plan["apimId"]
    manifest, resources, native, employee = _desired(plan, source, browser, authentication, template)
    manifest = graph.complete_named_value_expectations(manifest, plan, transport)
    snapshot, create, update, delete, previous_native, previous_employee, manifest = _preflight(
        plan, manifest, resources, authentication, transport)
    additions, removals = set(), set()
    for product, current, wanted in ((graph.RELEASED_PRODUCT_ID, previous_native, native),
                                    (graph.ENTRA_OPEN_PRODUCT_ID, previous_employee, employee)):
        additions.update(_association(apim, product, api) for api in wanted - current)
        removals.update(_association(apim, product, api) for api in current - wanted)
    _notify(on_plan, apim, create | additions, update, delete | removals)
    graph.verify_snapshot(snapshot, transport)
    update_firewall()
    members = previous_employee.copy()
    for api in sorted(previous_employee - employee):
        before = {row["id"].rsplit("/", 1)[-1] for row in snapshot[api + "/products"][2]["body"]["value"]}
        fresh, members = graph._membership(apim, api, False, transport, snapshot, members,
                                            sleep=sleep, deadline=deadline)
        snapshot.update(fresh)
        if _products(apim, api, transport, snapshot) != before - {graph.ENTRA_OPEN_PRODUCT_ID}:
            raise ValueError("The API Product inventory changed while removing an employee association")
    for api in sorted(previous_native - native):
        _native(apim, api, False, transport, snapshot, sleep, deadline)
    for rid in sorted(delete, key=lambda item: (-_priority(item), item)):
        _verify_removal(apim, rid, snapshot, transport)
        _write(rid, None, snapshot, transport, sleep, deadline)
        old = {row["id"] for row in snapshot[apim + "/apis"][2]["body"]["value"]}
        if rid in old:
            if _inventory(apim + "/apis", transport, snapshot) != old - {rid}:
                raise ValueError("The APIM API inventory changed during retirement")
    for rid in sorted(create | update, key=lambda item: (_priority(item), item)):
        _write(rid, resources[rid], snapshot, transport, sleep, deadline)
    for api in sorted(native - previous_native):
        _native(apim, api, True, transport, snapshot, sleep, deadline)
    # 変更対象外の資源も含め、現行の全経路を実読取してから社員を追加する。
    ready = graph.read_policy_graph(manifest, transport)
    ready.update(graph.verify_browser_publication_source(plan, browser, transport))
    additional, observed = graph.read_open_product(apim, transport, allowed_api_ids=members, missing=not employee)
    if observed != members:
        raise ValueError("The dedicated Product changed during current publication")
    ready.update(additional)
    for rid, expected in resources.items():
        if rid not in ready:
            _read(rid, transport, ready)
        if not _matches(rid, graph._properties(ready[rid][2]), expected):
            raise ValueError("The APIM postflight differs from the current source")
    for rid in delete:
        if _read(rid, transport, ready, missing=True) is not None:
            raise ValueError("The retired APIM definition was recreated during publication")
    graph.verify_snapshot(ready, transport)
    for api in sorted(employee - members):
        fresh, members = graph._membership(apim, api, True, transport, ready, members, sleep=sleep,
                                             deadline=deadline, manifest=manifest)
        ready.update(fresh)
        ready.update(graph._read_changed_api_products(manifest, api, True, transport))
    if members != employee:
        raise ValueError("Employee Product membership does not match the current API selection")
    graph.verify_snapshot(ready, transport)
    return ({"employeePathOpen": bool(employee), "employeePathInterrupted": False,
             "managementPlaneVerified": True, "runtimeVerified": False},
            {"productId": graph.RELEASED_PRODUCT_ID,
             "releasedApiNames": sorted(api.rsplit("/", 1)[-1] for api in native),
             "removedApiNames": sorted(api.rsplit("/", 1)[-1] for api in previous_native - native)})
