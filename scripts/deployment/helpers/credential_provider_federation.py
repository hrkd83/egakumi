"""APIM Credential Manager のフェデレーション設定と読み戻し。"""
from __future__ import annotations


PROVIDER_API = "2025-09-01-preview"
FIC_GRANT = "authorizationCodeWithFederatedIdentityCredentials"
CONNECTION_GRANT = "AuthorizationCodeWithFederatedIdentityCredentials"
TOKEN_EXCHANGE_AUDIENCE = "api://AzureADTokenExchange"


def provider_properties(provider, apim_name):
    """プロバイダーに入力するOAuthクライアント情報を返す。"""
    return {
        "displayName": provider["displayName"],
        "identityProvider": "aad",
        "oauth2": {
            "redirectUrl": f"https://authorization-manager.consent.azure-apim.net/redirect/apim/{apim_name}",
            "grantTypes": {FIC_GRANT: {
                "clientId": provider["clientId"],
                "resourceUri": provider["resourceUri"],
                "tenantId": provider["oauthTenantId"],
            }},
        },
    }


def read_provider_federation(provider, apim_id, transport):
    """対象のproviderだけを読み、その実際のフェデレーション資格情報を返す。"""
    provider_id = f"{apim_id}/authorizationProviders/{provider['name']}"
    response = transport.request("GET", f"{provider_id}?api-version={PROVIDER_API}")
    try:
        if response["statusCode"] != 200:
            raise ValueError
        body = response["body"]
        actual = body["properties"]
        expected = provider_properties(provider, apim_id.rsplit("/", 1)[-1])
        actual_oauth = actual["oauth2"]
        actual_grant = actual_oauth["grantTypes"]
        expected_grant = expected["oauth2"]["grantTypes"][FIC_GRANT]
        if (body["id"].casefold() != provider_id.casefold() or actual["identityProvider"] != "aad"
                or actual_oauth["redirectUrl"] != expected["oauth2"]["redirectUrl"]
                or set(actual_grant) != {FIC_GRANT}
                or actual_grant[FIC_GRANT]["resourceUri"] != expected_grant["resourceUri"]
                or any(actual_grant[FIC_GRANT][key].casefold() != expected_grant[key].casefold()
                       for key in ("clientId", "tenantId"))):
            raise ValueError
        federation = actual_oauth["federatedIdentityCredentialsProperties"]
        issuer = f"https://login.microsoftonline.com/{provider['oauthTenantId']}/v2.0"
        subject = federation["subject"]
        if (federation["issuer"] != issuer or federation["audience"] != TOKEN_EXCHANGE_AUDIENCE
                or not isinstance(subject, str) or not 1 <= len(subject) <= 600
                or any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in subject)):
            raise ValueError
        return {"issuer": issuer, "subject": subject, "audience": TOKEN_EXCHANGE_AUDIENCE}
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("Credential Manager provider federation differs from the selected configuration") from None
