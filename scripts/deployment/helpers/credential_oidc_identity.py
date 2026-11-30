"""本人確認用Credentialアプリと基盤の専用マネージドIDを照合する。"""
from __future__ import annotations

from uuid import UUID

from .credential_image import checked


def deployment_settings(config, state):
    login = config.get("gateway", {}).get("authentication", {}).get("credentialLogin")
    if not login:
        return {}
    name = f"id-{config['resourceStem']}-credential-oidc"
    expected = (f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['id']}"
                f"/providers/Microsoft.ManagedIdentity/userAssignedIdentities/{name}")
    try:
        identity = state["outputs"]["gatewayFoundation"]["credentialOidcIdentity"]
        if (any(state[key] != config[key] for key in ("subscriptionId", "tenantId", "resourceStem"))
                or identity["id"].casefold() != expected.casefold() or identity["name"] != name):
            raise ValueError
        client, principal = (UUID(identity[key]) for key in ("clientId", "principalId"))
        if not client.int or not principal.int or client == UUID(login["identity"]["clientId"]):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("Select the foundation's dedicated Credential OIDC identity") from None
    return {"id": expected, "name": name, "clientId": str(client), "principalId": str(principal), "tenantId": config["tenantId"]}


def verify_identity(identity, transport):
    if not identity:
        return
    current = checked(transport, "GET", identity["id"] + "?api-version=2023-01-31", allowed=(200,),
                      label="Read Credential OIDC identity")
    properties = current.get("properties", {})
    if (str(current.get("id", "")).casefold() != identity["id"].casefold()
            or any(str(properties.get(key, "")).casefold() != identity[key].casefold()
                   for key in ("clientId", "principalId", "tenantId"))):
        raise ValueError("The Credential OIDC identity has changed; verify its federated credential before deployment")


def runtime_environment(identity):
    return {"BROKER_OIDC_MANAGED_IDENTITY_CLIENT_ID": identity["clientId"]} if identity else {}
