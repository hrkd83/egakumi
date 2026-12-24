"""第08章で既存の配信経路を確認し、初回だけ専用ACSへの通信許可を準備する。"""
from __future__ import annotations

import re

from deployment.helpers import cleanup, fixed_nsg
from deployment.helpers.subnet_names import subnet_resource_id
from operations.common import OperationError


_GROUP = "rcg-notification-acs"
_ACS = "Microsoft.Communication/communicationServices"
_REGION = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


def _require(ok):
    if not ok:
        raise OperationError("Confirm the dedicated notification network, ACS and Firewall rules")


def _service_host(ctx, assets, settings):
    """照合済みのリンク配備と現在の専用ACSから送信先ホストを確定する。"""
    config = ctx.config
    prefix = cleanup._rg_id(config, "monitor") + "/providers/Microsoft.Communication/"
    stem = config["resourceStem"]
    _require(isinstance(assets, list) and len(assets) in (3, 4))
    service, domain, email = assets[0], assets[-2], assets[-1]
    suffix = email.rsplit("-", 1)[-1]
    name = f"acs-{stem}-{suffix}"
    _require(re.fullmatch("[a-z2-7]{13}", suffix)
             and email == prefix + f"emailServices/email-{stem}-{suffix}"
             and domain == email + "/domains/" + settings["domainName"]
             and service == prefix + "communicationServices/" + name)
    username = settings.get("senderUsername", "DoNotReply")
    senders = [] if username.casefold() == "donotreply" else [domain + "/senderUsernames/" + username]
    _require(assets[1:-2] == senders)
    item = ctx.verify_resource(service, cleanup.API["communication"], _ACS)
    properties = cleanup._notification_properties(config, service, _ACS, "global", item)
    links = properties["linkedDomains"]
    host = properties["hostName"].lower()
    _require(properties["provisioningState"] == "Succeeded" and properties["disableLocalAuth"] is True
             and cleanup._same(properties["dataLocation"], settings["dataLocation"])
             and isinstance(links, list) and len(links) == 1 and cleanup._same(links[0], domain)
             and re.fullmatch(re.escape(name) + rf"\.(?:{_REGION}\.)?communication\.azure\.com", host))
    return host


def _verify_group(group, identifier, prefix, host):
    _require(cleanup._same(group["id"], identifier) and group["name"] == _GROUP
             and cleanup._same(group["type"], "Microsoft.Network/firewallPolicies/ruleCollectionGroups"))
    props = group["properties"]
    _require(props["provisioningState"] == "Succeeded" and props["priority"] == 381)
    _require(isinstance(props["ruleCollections"], list) and len(props["ruleCollections"]) == 1)
    collection = props["ruleCollections"][0]
    _require(collection["name"] == "mail-acs-https" and collection["priority"] == 300
             and collection["ruleCollectionType"] == "FirewallPolicyFilterRuleCollection"
             and collection["action"] == {"type": "Allow"})
    _require(isinstance(collection["rules"], list) and len(collection["rules"]) == 1)
    rule = collection["rules"][0]
    # ARM は未指定の配列を空配列で返すことがある。別の送信元・宛先・変換は許容しない。
    empty_fields = {"sourceIpGroups", "destinationAddresses", "fqdnTags", "targetUrls",
                    "httpHeaders", "httpHeadersToInsert", "webCategories"}
    required = {"name": "allow-notification-acs-email-https", "ruleType": "ApplicationRule",
                "sourceAddresses": [prefix], "protocols": [{"protocolType": "Https", "port": 443}],
                "targetFqdns": [host]}
    _require(all(rule.get(key) == value for key, value in required.items())
             and all(rule.get(key) in (None, []) for key in empty_fields)
             and all(rule.get(key) is None or rule[key] is False for key in ("terminateTLS", "ipv6Rule"))
             and set(rule) <= required.keys() | empty_fields | {"terminateTLS", "ipv6Rule", "description"})


def plan(ctx, foundation, assets):
    """呼出側がロックを保持する。既設ならNone、初回probeなら増分配備の入力だけを返す。"""
    try:
        config = ctx.config
        settings = config["monitoring"]["notificationSettings"]
        phase = settings["phase"]
        _require(phase in ("probe", "standby", "live"))
        stem = config["resourceStem"]
        prefix = config["network"]["subnetPrefixes"]["mail"]
        groups = config["resourceGroupNames"]
        policy = "afwp-" + stem
        network = cleanup._rg_id(config, "nw") + "/providers/Microsoft.Network/"
        _require(foundation["stem"] == stem and foundation["networkGroupName"] == groups["nw"]
                 and groups["nw"] == "rg-" + stem + "-nw" and groups["monitor"] == "rg-" + stem + "-monitor"
                 and foundation["mailPrefix"] == prefix and foundation["firewallPolicyName"] == policy
                 and cleanup._same(foundation["senderSubnetId"], subnet_resource_id(config, "mail"))
                 and cleanup._same(foundation["targets"]["firewall"], network + "azureFirewalls/afw-" + stem))
        # 初回は送信環境だけが未作成。既存のサブネット、PE、NSG、UDRとFirewallは全段階で検証する。
        check = config
        if phase == "probe":
            check = {**config, "monitoring": {**config["monitoring"],
                                             "notificationSettings": {**settings, "phase": "link"}}}
        fixed_nsg.verify_fixed_nsg_after_deployment(check, ctx.transport)
        host = _service_host(ctx, assets, settings)
        identifier = network + "firewallPolicies/" + policy + "/ruleCollectionGroups/" + _GROUP
        response = ctx.request("GET", identifier, fixed_nsg.API)
        if response["statusCode"] == 404 and phase == "probe":
            return {"stem": stem, "monitoringGroup": groups["monitor"], "firewallPolicyName": policy,
                    "mailPrefix": prefix}
        _require(response["statusCode"] == 200)
        _verify_group(response["body"], identifier, prefix, host)
        return None
    except (cleanup.CleanupError, fixed_nsg.FixedNsgError, KeyError, TypeError, ValueError, AttributeError, IndexError):
        raise OperationError("Could not verify the dedicated notification delivery network") from None
