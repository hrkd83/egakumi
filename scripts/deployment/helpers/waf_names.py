"""保存済みの構築IDから、WAFの用途別リソース名を共通に求める。"""
from __future__ import annotations

from .apim_naming import apim_instance_id


GATEWAY_DATA_POLICY_KEYS = frozenset({
    "g-chat-completions", "g-responses", "g-embeddings", "g-rerank", "g-decision",
    "g-images", "g-transcribe", "g-realtime", "g-live", "g-pii-rest", "g-pii-mcp",
    "g-document-status", "g-realtime-ticket",
})
PORTAL_DATA_POLICY_KEYS = frozenset({
    "p-generate", "p-embeddings", "p-rerank", "p-decision", "p-images", "p-speech",
    "p-realtime", "p-document-upload", "p-pii-redact",
    "p-document-status",
})
DATA_POLICY_KEYS = GATEWAY_DATA_POLICY_KEYS | PORTAL_DATA_POLICY_KEYS
POLICY_KEYS = DATA_POLICY_KEYS | {
    "g-base", "g-auth", "g-speech", "g-document-upload", "p-base", "p-auth",
}

def policy_name(config: dict, key: str) -> str:
    """Gatewayはg、Portalはpを使い、同じ構築入力では名前を変えない。"""
    if not isinstance(key, str) or key not in POLICY_KEYS:
        raise ValueError("WAF policy key must be one of the defined Gateway or Portal purposes")
    return f"wafpol-{key}-{apim_instance_id(config)}"


def policy_id(config: dict, key: str) -> str:
    """検証済み構成のネットワークRGだけに、用途別ポリシーIDを組み立てる。"""
    name = policy_name(config, key)
    return (f"/subscriptions/{config['subscriptionId']}"
            f"/resourceGroups/{config['resourceGroupNames']['nw']}"
            f"/providers/Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies/{name}")


def require_gateway_path_owner(gateway, identifier, paths, existing):
    """本文検査を外す専用ポリシーを、他の経路・リスナーと共用しない。"""
    def references(item):
        return str(item.get('properties', {}).get('firewallPolicy', {}).get('id', '')).casefold() == identifier.casefold()

    props = gateway['properties']
    allowed = {path.casefold() for path in paths}
    links = set()
    if references(gateway) or any(references(item) for item in props.get('httpListeners', [])):
        raise ValueError('Path WAF policy is associated with a gateway or listener')
    for mapping in props.get('urlPathMaps', []):
        for rule in mapping['properties'].get('pathRules', []):
            if not references(rule):
                continue
            current = rule['properties'].get('paths')
            if (mapping['name'] != 'pathmap-protocols' or not current
                    or any(path.casefold() not in allowed for path in current)):
                raise ValueError('Path WAF policy is associated with another path')
            links.add((gateway['id'] + '/urlPathMaps/' + mapping['name'] + '/pathRules/' + rule['name']).casefold())
    if existing:
        policy = existing['properties']
        if (policy.get('applicationGateways') or policy.get('httpListeners')
                or any(str(link.get('id', '')).casefold() not in links for link in policy.get('pathBasedRules', []))):
            raise ValueError('Path WAF policy is associated with another resource')
