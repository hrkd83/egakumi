"""Azure Monitor の管理対象と標準メール経路を、配備時の現物で照合する。"""

from ..arm_response import DeploymentError, collection_page, require_success
from .tags import managed_resource_tags

_RULES = {
    "metricAlerts": ("ma", "2018-03-01"),
    "scheduledQueryRules": ("la", "2023-12-01"),
    "activityLogAlerts": ("ala", "2020-10-01"),
}


def _monitor(config):
    return (f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['monitor']}"
            "/providers/Microsoft.Insights")


def _group(config):
    return f"{_monitor(config)}/actionGroups/ag-{config['resourceStem']}-ops"


def _owned(config, item, kind, resource_id):
    tags = item.get("tags") if isinstance(item, dict) else None
    if (not isinstance(tags, dict) or str(item.get("id")).casefold() != resource_id.casefold()
            or str(item.get("type")).casefold() != f"microsoft.insights/{kind}".casefold()
            or any(tags.get(k) != v for k, v in managed_resource_tags(config, "monitor").items())
            or not isinstance(item.get("properties"), dict)):
        raise DeploymentError("Verify Azure Monitor resource ownership before deployment")
    return item["properties"]


def verify_monitoring_contact(config, transport, *, before=False):
    """初回の作成を許し、配備後は構成だけを照合する。受信承認や送信実績は別途確認する。"""
    target = _group(config)
    response = transport.request("GET", target + "?api-version=2023-01-01")
    if before and response["statusCode"] == 404:
        return
    item = require_success(response, "Read the monitoring action group", allowed=(200,))
    props = _owned(config, item, "actionGroups", target)
    if (str(item.get("location")).casefold() != "global"
            or any(v for k, v in props.items() if k.endswith("Receivers") and k != "emailReceivers")):
        raise DeploymentError("Check the action group location and additional notification channels")
    receivers = props.get("emailReceivers", [])
    if not isinstance(receivers, list) or any(
            not isinstance(r, dict) or any(not isinstance(r.get(k), str) or not r[k].strip()
                                          for k in ("name", "emailAddress")) for r in receivers):
        raise DeploymentError("Cannot verify the monitoring email recipients")
    actual = {r["name"].casefold(): r["emailAddress"].casefold() for r in receivers}
    if len(actual) != len(receivers) or len(set(actual.values())) != len(receivers):
        raise DeploymentError("Ambiguous monitoring email recipients")
    if before:
        return
    expected = {f"operator-{i}": address.casefold()
                for i, address in enumerate(config["monitoring"]["operatorEmailAddresses"])}
    if (props.get("enabled") is not True or actual != expected
            or any(r.get("useCommonAlertSchema") is not True for r in receivers)):
        raise DeploymentError("The deployed action group differs from the configured standard email route")


def _rules(transport, collection, version):
    path = collection + "?api-version=" + version
    seen = set()
    while path is not None:
        path = collection_page(path, collection, version, unfiltered=True)
        if path in seen or len(seen) >= 1000:
            raise ValueError()
        seen.add(path)
        response = transport.request("GET", path)
        if (response["statusCode"] == 404 and len(seen) == 1
                and (response.get("body") or {}).get("error", {}).get("code") == "ResourceGroupNotFound"):
            return
        page = require_success(response, "Read existing alert routes", allowed=(200,))
        if not isinstance(page["value"], list):
            raise ValueError()
        yield from page["value"]
        path = page.get("nextLink")


def verify_monitoring_ownership(config, transport, *, ca_only=False):
    """別の所有者の規則と別経路への通知を上書きしない。既存の発報状態には依存しない。"""
    verify_monitoring_contact(config, transport, before=not ca_only)
    try:
        for kind, (prefix, version) in _RULES.items():
            if ca_only and kind != "scheduledQueryRules":
                continue
            collection = f"{_monitor(config)}/{kind}"
            for item in _rules(transport, collection, version):
                parent, name = item["id"].rsplit("/", 1)
                if parent.casefold() != collection.casefold():
                    raise ValueError()
                stem = f"{prefix}-{config['resourceStem']}-"
                if not name.casefold().startswith(stem.casefold()):
                    continue
                if ca_only and not name[len(stem):].casefold().startswith("firewall-ca-"):
                    continue
                props = _owned(config, item, kind, collection + "/" + name)
                actions = props.get("actions", [] if kind == "metricAlerts" else {})
                groups = actions if kind == "metricAlerts" else actions.get("actionGroups", [])
                if not isinstance(groups, list):
                    raise ValueError()
                for group in groups:
                    target = group if kind == "scheduledQueryRules" else group["actionGroupId"]
                    if target.casefold() != _group(config).casefold():
                        raise DeploymentError("An existing alert refers to another action group")
    except (AttributeError, TypeError, KeyError, ValueError):
        raise DeploymentError("Cannot verify existing Azure Monitor alert routes") from None
