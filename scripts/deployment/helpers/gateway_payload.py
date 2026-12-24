"""Normalize an ARM GET payload before updating or comparing Gateway configuration."""
import copy


def writable_gateway(body):
    """GET専用メタデータだけを落とし、証明書参照・リスナー・他の経路を保つ。"""
    read_only = {"etag", "provisioningState", "resourceGuid", "operationalState", "publicCertData", "backendIPConfigurations"}

    def clean(value):
        if isinstance(value, list):
            return [clean(item) for item in value]
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items() if key not in read_only
                    and not (key == "backendHttpSettings" and isinstance(item, list))}
        return value

    result = clean(copy.deepcopy(body))
    # The 2025-01-01 request schema and official SDK serializer omit these
    # GET-only inverse references. Remove only validated, owned references at
    # these positions; top-level listeners/routingRules remain writable.
    properties = result.get("properties", {})
    if isinstance(properties, dict):
        reverse_references = {
            "frontendIPConfigurations": ("httpListeners", "listeners"),
            "frontendPorts": ("httpListeners", "listeners"),
            "backendAddressPools": ("routingRules",),
        }
        gateway = body.get("id")
        for collection, names in reverse_references.items():
            items = properties.get(collection, [])
            if not isinstance(items, list):
                continue
            for item in items:
                child = item.get("properties") if isinstance(item, dict) else None
                if isinstance(child, dict):
                    for name in names:
                        if name not in child:
                            continue
                        references = child[name]
                        targets = properties.get(name, [])
                        if (not isinstance(references, list) or not isinstance(targets, list)
                                or not isinstance(gateway, str) or not gateway):
                            raise ValueError("App Gateway GET inverse references have an invalid shape")
                        owned = {gateway.casefold() + "/" + name.casefold() + "/" + target["name"].casefold()
                                 for target in targets if isinstance(target, dict) and isinstance(target.get("name"), str)}
                        seen = set()
                        for reference in references:
                            identifier = reference.get("id") if isinstance(reference, dict) else None
                            if (not isinstance(identifier, str) or set(reference) != {"id"}
                                    or identifier.casefold() not in owned or identifier.casefold() in seen):
                                raise ValueError("App Gateway GET inverse reference identifies an unexpected resource")
                            seen.add(identifier.casefold())
                        child.pop(name)
    for name in ("id", "name", "type", "systemData"):
        result.pop(name, None)
    identity = result.get("identity")
    if isinstance(identity, dict):
        identity.pop("principalId", None)
        identity.pop("tenantId", None)
        if isinstance(identity.get("userAssignedIdentities"), dict):
            identity["userAssignedIdentities"] = {key: {} for key in identity["userAssignedIdentities"]}
    return result
