"""初期構築でのみ、設定された出口または SQL が観測した本人の送信元を許可する。"""

from contextlib import closing
from ipaddress import IPv4Address, IPv4Network
import json
import time

from ..arm_response import require_success, same_azure_location
from .apim_generations import verify_state
from .apim_naming import apim_instance_id
from .current_foundation import _prefix
from .paths import local_paths
from .private_permissions import check_private_permissions
from .sql_foundation import verify_server
from .sql_migration import Migration, NetworkDenied, dba_connection


API = "?api-version=2023-08-01"
RULE = "egakumi-construction"
RECORD = "construction-access.json"


def public_ipv4(value):
    if isinstance(value, str):
        ip = IPv4Address(value)
        if str(ip) == value and ip.is_global and not ip.is_multicast and not ip.is_reserved:
            return value
    raise ValueError("A public unicast IPv4 address is required")


def public_sources(value):
    """構築用の指定を検証し、単独IPとCIDRの原表記を維持する。"""
    from .construction_services import source_networks

    if not isinstance(value, list):
        raise ValueError("Use an array of public IPv4 sources")
    for network in source_networks(value):
        public_ipv4(str(network.network_address))
        public_ipv4(str(network.broadcast_address))
        # 両端が公開IPでも、内部に私用・共有・予約範囲が丸ごと含まれる場合がある。
        # is_global と同じ標準ライブラリの特別用途範囲を使い、広い範囲も列挙しない。
        if network.prefixlen < 24:
            constants = getattr(IPv4Address, "_constants", None)
            special = getattr(constants, "_private_networks", None)
            shared = getattr(constants, "_public_network", None)
            if not special or not shared or any(network.overlaps(block) for block in (*special, shared)):
                raise ValueError("Check special-use ranges inside the construction CIDR")
    return list(value)


def configured_sources(config):
    """構築時の共通許可リストを返す。省略時だけ接続先ごとに観測する。"""
    settings = config.get("constructionAccess", {})
    return public_sources(settings["sourceIps"]) if "sourceIps" in settings else None


def server_id(config):
    return _prefix(config, "svc") + "Microsoft.Sql/servers/sql-" + config["resourceStem"]


def base_record(config):
    return {"schemaVersion": 1, "subscriptionId": config["subscriptionId"], "tenantId": config["tenantId"],
            "apimInstanceId": apim_instance_id(config), "resourceStem": config["resourceStem"],
            "sqlServerId": server_id(config)}


def read_record(workspace, config):
    from .construction_services import SERVICES

    path = workspace.checked(workspace.state / RECORD)
    if not path.exists():
        return {**base_record(config), "status": "new", "sources": {}}
    check_private_permissions(path.parent, directory=True)
    check_private_permissions(path)
    if path.stat().st_nlink != 1:
        raise ValueError("Check construction state permissions")
    data = json.loads(path.read_text(encoding="utf-8"))
    verify_state(config, data)
    if (type(data.get("schemaVersion")) is not int or not base_record(config).items() <= data.items()
            or data.get("status") not in {"opening", "open", "closed", "finalizing", "finalized"}):
        raise ValueError("Check the selected construction stage")
    sources = data.get("sources", {})
    if (not isinstance(sources, dict) or set(sources) - {"sql", "maintenance", *SERVICES}
            or data["status"] in {"closed", "finalized"} and sources
            or data["status"] == "open" and not sources
            or "maintenance" in sources and data["status"] != "finalizing"
            or "sqlPending" in data and (data["status"] != "opening" or data["sqlPending"] is not True)
            or "sqlUsed" in data and type(data["sqlUsed"]) is not bool):
        raise ValueError("Check construction service selection")
    for ip in sources.values():
        if isinstance(ip, str):
            public_ipv4(ip)
        else:
            public_sources(ip)
    return data


def _read(transport, path):
    return require_success(transport.request("GET", path), "Read construction SQL", allowed=(200,))


def _server(config, transport):
    identifier = server_id(config)
    body = _read(transport, identifier + "?$expand=administrators/activedirectory&api-version=2023-08-01")
    verify_server(config, identifier, "sql-" + config["resourceStem"] + ".database.windows.net", body)
    props = body["properties"]
    tags = body.get("tags") or {}
    if (body.get("type", "").casefold() != "microsoft.sql/servers"
            or not same_azure_location(body.get("location"), config["location"])
            or tags.get("module") != "svc" or tags.get("azd-env-name") != config["environmentName"]
            or tags.get("azd-product") != config["productName"] or props.get("minimalTlsVersion") not in ("1.2", "1.3")
            or props.get("publicNetworkAccess") not in ("Enabled", "Disabled")):
        raise ValueError("Check SQL ownership, TLS and networking")
    return props


def _expected_rules(config, ip):
    if ip is None:
        return {}
    sources = public_sources(ip) if isinstance(ip, list) else [public_ipv4(ip)]
    base = server_id(config) + "/firewallRules/" + RULE
    expected = {}
    for index, value in enumerate(sources, 1):
        network = IPv4Network(value)
        path = base if index == 1 else f"{base}-{index:03d}"
        expected[path] = {"startIpAddress": str(network.network_address),
                          "endIpAddress": str(network.broadcast_address)}
    return expected


def _rules(config, transport, expected):
    """中断時は作成済みの部分集合だけを回収できる。未知の規則は操作しない。"""
    path = server_id(config) + "/firewallRules"
    body = _read(transport, path + API)
    rules = body.get("value")
    if not isinstance(rules, list) or body.get("nextLink"):
        raise ValueError("Incomplete SQL rule inventory")
    by_id = {name.casefold(): name for name in expected}
    observed = set()
    for rule in rules:
        name = by_id.get(str(rule.get("id", "")).casefold())
        props = rule.get("properties") or {}
        if name is None or name in observed or any(props.get(k) != v for k, v in expected[name].items()):
            raise ValueError("Unexpected SQL firewall rules. Review before changing network access")
        observed.add(name)
    return observed


def inspect(config, transport, ip=None):
    props = _server(config, transport)
    expected = _expected_rules(config, ip)
    rules = _rules(config, transport, expected)
    if props["publicNetworkAccess"] == "Disabled":
        return "stale-rule" if rules else "closed"
    if not rules:
        return "observing"
    return "open" if rules == expected.keys() else "partial"


def _wait(condition):
    for attempt in range(61):
        if condition():
            return
        if attempt < 60:
            time.sleep(5)
    raise ValueError("The SQL change is not yet confirmed")


def _network(config, transport, access):
    response = transport.request("PATCH", server_id(config) + API, body={"properties": {"publicNetworkAccess": access}})
    require_success(response, "Update SQL network", allowed=(200, 202))
    def ready():
        current = _server(config, transport)
        return current.get("state") == "Ready" and current["publicNetworkAccess"] == access
    _wait(ready)


def _target(config, alias, public):
    stem = config["resourceStem"]
    return Migration(server_id(config), f"sql-{stem}.database.windows.net",
                     f"sqldb-{stem}-{alias}", "", "", {}, public)


def prepare_sources(config, transport):
    """共通リストがない場合だけ SQL の 40615 を使う。"""
    configured = configured_sources(config)
    identifier = server_id(config)
    if inspect(config, transport) != "closed":
        raise ValueError("SQL must start closed")
    policy = _read(transport, identifier + "/connectionPolicies/default" + API)
    vnets = _read(transport, identifier + "/virtualNetworkRules" + API)
    if (policy["properties"].get("connectionType") != "Proxy"
            or vnets.get("value") != [] or vnets.get("nextLink")):
        raise ValueError("Check SQL Proxy mode and virtual network rules")
    _network(config, transport, "Enabled")
    if inspect(config, transport) != "observing":
        raise ValueError("Check SQL before observing the source")
    if configured is not None:
        return configured
    for attempt in range(13):
        try:
            with dba_connection(config, _target(config, "credentials", True)):
                raise ValueError("SQL unexpectedly allowed a connection before adding a rule")
        except NetworkDenied as error:
            if error.code == 40615:
                return public_ipv4(error.address)
            if error.code != 47073 or attempt == 12:
                raise
            time.sleep(5)


def allow(config, transport, ip):
    if inspect(config, transport) != "observing":
        raise ValueError("SQL must have no existing permits")
    expected = _expected_rules(config, ip)
    for path, props in expected.items():
        response = transport.request("PUT", path + API, body={"properties": props})
        require_success(response, "Apply SQL construction rule", allowed=(200, 201, 202))
        if response["statusCode"] == 202:
            _wait(lambda: path in _rules(config, transport, expected))
    _wait(lambda: _rules(config, transport, expected) == expected.keys())
    if inspect(config, transport, ip) != "open":
        raise ValueError("SQL construction permissions could not be confirmed")


def close(config, transport, ip=None):
    expected = _expected_rules(config, ip)
    if _server(config, transport)["publicNetworkAccess"] == "Disabled":
        if _rules(config, transport, expected):
            raise ValueError("SQL is disabled but a rule remains. Do not automatically reopen it")
        return
    try:
        for path in sorted(_rules(config, transport, expected)):
            response = transport.request("DELETE", path + API)
            require_success(response, "Remove SQL construction rule", allowed=(200, 202, 204, 404))
            if response["statusCode"] == 202:
                _wait(lambda: path not in _rules(config, transport, expected))
        _wait(lambda: not _rules(config, transport, expected))
    finally:
        _network(config, transport, "Disabled")
    if inspect(config, transport) != "closed":
        raise ValueError("SQL closure is unconfirmed")


def require_open(config, transport, identifier):
    from .construction_storage import sealed
    data = read_record(local_paths(config), config)
    ip = data.get("sources", {}).get("sql")
    configured = configured_sources(config)
    if (identifier != server_id(config) or data["status"] != "open" or not ip
            or (set(ip) if isinstance(ip, list) else set()) != set(configured or [])
            or sealed(config, transport) or inspect(config, transport, ip) != "open"):
        raise ValueError("SQL requires private access or a verified initial construction permit")


def check_databases(config, *, public, denied=False, wait=False):
    for alias in ("credentials", "portal"):
        target = _target(config, alias, public)
        for attempt in range(61):
            try:
                with dba_connection(config, target) as connection, closing(connection.cursor()) as cursor:
                    if denied:
                        if not wait or attempt == 60:
                            raise ValueError("The public SQL path is still available")
                        time.sleep(5)
                        continue
                    cursor.execute("SELECT DB_NAME(), USER_NAME()")
                    if tuple(cursor.fetchone()) != (target.database, "dbo"):
                        raise ValueError("Check the Entra DBA permissions for both databases")
                    cursor.execute("SELECT COUNT(*) FROM sys.database_firewall_rules")
                    if tuple(cursor.fetchone()) != (0,):
                        raise ValueError("Check database-level IP rules")
                break
            except NetworkDenied as error:
                if denied and error.code == 47073:
                    break
                if not wait or attempt == 60:
                    raise
                time.sleep(5)
