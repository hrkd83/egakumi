"""Real JWT signature checks and isolated MSAL/ARM protocol contracts."""
from __future__ import annotations

import copy
import json
import time
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
import jwt
import msal
from cryptography.hazmat.primitives.asymmetric import rsa

from credential_broker.cm import ACCESS_POLICY_API, CONNECTION_API, CONNECTION_GRANT, CmClient, CmError, allowed_login_url
from credential_broker.identity import TOKEN_EXCHANGE_SCOPE, IdentityError, JwtVerifier, OidcClient
from credential_broker.settings import Profile, Settings, SettingsError


TENANT = "11111111-1111-4111-8111-111111111111"
OWNER = "22222222-2222-4222-8222-222222222222"
CLIENT = "33333333-3333-4333-8333-333333333333"
INFRA = "44444444-4444-4444-8444-444444444444"
PRINCIPAL = "55555555-5555-4555-8555-555555555555"
OIDC_IDENTITY = str(UUID(int=41, version=4))
PROFILE = Profile("graph-delegated", TENANT, CLIENT, pools=(("graph-delegated-a", 8000),))
SETTINGS = Settings("https://gateway.example.test", "x" * 40, {PROFILE.name: PROFILE},
    subscription_id=INFRA, resource_group="rg-test-svc", apim_name="apim-test",
    apim_principal_id=PRINCIPAL, azure_tenant_id=TENANT, managed_identity_client_id=CLIENT)


class MetadataClient:
    """Supply Entra discovery locally while exercising the real MSAL flow creator."""
    def get(self, url, **kwargs):
        return SimpleNamespace(status_code=200, text=json.dumps({
            "authorization_endpoint": f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/authorize",
            "token_endpoint": f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token",
            "issuer": f"https://login.microsoftonline.com/{TENANT}/v2.0"}), headers={})


class IdentityTests(unittest.TestCase):
    def test_real_msal_produces_state_nonce_and_pkce(self):
        application = msal.ConfidentialClientApplication
        with patch.object(msal, "ConfidentialClientApplication", side_effect=lambda *args, **kwargs:
                application(*args, **kwargs, instance_discovery=False, http_client=MetadataClient())):
            envelope = OidcClient(SETTINGS.public_origin, credential=Mock()).begin(PROFILE)
        query = parse_qs(urlsplit(envelope["auth_uri"]).query)
        self.assertEqual([envelope["state"]], query["state"])
        self.assertEqual([envelope["expectedNonce"]], query["nonce"])
        self.assertEqual(["S256"], query["code_challenge_method"])
        self.assertIn("code_verifier", envelope["msalFlow"])
        self.assertIn("openid", query["scope"][0].split())
        self.assertIn("profile", query["scope"][0].split())
        self.assertNotIn("offline_access", query["scope"][0].split())
        self.assertNotIn("access_token", envelope["msalFlow"])

    def test_credential_login_uses_only_oidc_scopes_and_its_fixed_callback(self):
        real_application = msal.ConfidentialClientApplication
        with patch.object(msal, "ConfidentialClientApplication", side_effect=lambda *args, **kwargs:
                real_application(*args, **kwargs, instance_discovery=False, http_client=MetadataClient())):
            client = OidcClient(SETTINGS.public_origin, credential=Mock())
            flow = client.begin(PROFILE)
        request = parse_qs(urlsplit(flow["auth_uri"]).query)
        self.assertEqual(set(request["scope"][0].split()), {"openid", "profile"})
        self.assertEqual(request["client_id"], [PROFILE.client_id])
        self.assertEqual(request["redirect_uri"], [SETTINGS.public_origin + "/auth/connections/browser/identity-callback"])

    def test_code_redemption_uses_workload_assertion_and_pkce(self):
        credential = Mock()
        credential.get_token.return_value = SimpleNamespace(token="synthetic-workload-assertion")
        verifier = Mock()
        verifier.verify.return_value = {"tid": TENANT, "oid": OWNER}
        http = MetadataClient()
        http.post = Mock()
        real_application = msal.ConfidentialClientApplication
        with patch.object(msal, "ConfidentialClientApplication", side_effect=lambda *args, **kwargs:
                real_application(*args, **kwargs, instance_discovery=False, http_client=http)):
            client = OidcClient(SETTINGS.public_origin, verifier=verifier, credential=credential)
            flow = client.begin(PROFILE)
            credential.get_token.assert_not_called()
            now = int(time.time())
            token = jwt.encode({"aud": CLIENT, "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
                                "iat": now, "nbf": now, "exp": now + 300, "nonce": flow["expectedNonce"],
                                "sub": "synthetic-subject"}, "", algorithm="none")
            http.post.return_value = SimpleNamespace(status_code=200, headers={}, text=json.dumps({"id_token": token}))
            result = client.complete(PROFILE, flow, {"state": flow["state"], "code": "synthetic-one-use-code"})
        self.assertEqual(result.object_id, OWNER)
        credential.get_token.assert_called_once_with(TOKEN_EXCHANGE_SCOPE)
        data = http.post.call_args.kwargs["data"]
        self.assertEqual(data["client_assertion"], "synthetic-workload-assertion")
        self.assertEqual(data["client_assertion_type"], "urn:ietf:params:oauth:client-assertion-type:jwt-bearer")
        self.assertEqual(data["code_verifier"], flow["msalFlow"]["code_verifier"])

    def test_signed_id_token_rejects_wrong_audience_issuer_nonce_expiry_and_key(self):
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = int(time.time())
        claims = {"iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "aud": CLIENT,
            "tid": TENANT, "oid": OWNER, "sub": "pairwise-subject", "nonce": "request-nonce",
            "iat": now, "exp": now + 300, "preferred_username": "member@example.test"}
        verifier = JwtVerifier()
        endpoint = f"https://login.microsoftonline.com/{TENANT}/discovery/v2.0/keys"
        verifier._keys[endpoint] = SimpleNamespace(get_signing_key_from_jwt=lambda token: SimpleNamespace(key=private.public_key()))
        token = jwt.encode(claims, private, algorithm="RS256", headers={"kid": "one"})
        self.assertEqual(OWNER, verifier.verify(token, PROFILE, "request-nonce")["oid"])
        for changed in [{"aud": INFRA}, {"iss": "https://evil.example"}, {"nonce": "other"}, {"exp": now - 60}]:
            with self.subTest(changed=changed), self.assertRaises(Exception):
                verifier.verify(jwt.encode(dict(claims, **changed), private, algorithm="RS256"), PROFILE, "request-nonce")
        with self.assertRaises(Exception):
            verifier.verify(jwt.encode(claims, wrong_key, algorithm="RS256"), PROFILE, "request-nonce")

    def test_complete_drops_tokens_and_rejects_other_tenant_or_state(self):
        class Application:
            calls = 0
            def acquire_token_by_auth_code_flow(self, flow, response):
                self.calls += 1
                return {"id_token": "private-id-token", "access_token": "private-access-token", "refresh_token": "private-refresh-token"}
        app = Application()
        claims = {"tid": TENANT, "oid": OWNER, "preferred_username": "member@example.test"}
        verifier = SimpleNamespace(verify=lambda *args: claims)
        client = OidcClient(SETTINGS.public_origin, application_factory=lambda profile: app, verifier=verifier)
        flow = {"state": "a" * 64, "expectedNonce": "nonce", "msalFlow": {"code_verifier": "proof"}}
        result = client.complete(PROFILE, flow, {"state": "a" * 64, "code": "one-time-code"})
        self.assertEqual(OWNER, result.object_id)
        self.assertNotIn("token", repr(result))
        with self.assertRaises(IdentityError):
            client.complete(PROFILE, flow, {"state": "b" * 64, "code": "one-time-code"})
        self.assertEqual(1, app.calls)
        claims["tid"] = INFRA
        with self.assertRaises(IdentityError) as error:
            client.complete(PROFILE, flow, {"state": "a" * 64, "code": "one-time-code"})
        self.assertNotIn("private", str(error.exception))


class CmTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.responses = []
        def handler(request):
            self.requests.append(request)
            code, value, *headers = self.responses.pop(0)
            return httpx.Response(code, json=value, headers=headers[0] if headers else None)
        http = httpx.Client(transport=httpx.MockTransport(handler), headers={"Accept": "application/json"})
        credential = SimpleNamespace(get_token=lambda scope: SimpleNamespace(token="private-arm-token"))
        self.cm = CmClient(SETTINGS, credential=credential, client=http)

    def test_create_connection_and_grant_only_configured_apim_identity(self):
        self.responses = [(404, {}), (201, {}), (201, {})]
        self.cm.ensure_connection("graph-delegated-a", "member-0123456789abcdef")
        self.assertEqual(["GET", "PUT", "PUT"], [item.method for item in self.requests])
        self.assertTrue(all(item.url.host == "management.azure.com" for item in self.requests))
        self.assertEqual({"properties": {"authorizationType": "OAuth2", "oauth2grantType": CONNECTION_GRANT}}, json.loads(self.requests[1].content))
        grant = json.loads(self.requests[2].content)
        self.assertEqual({"tenantId": TENANT, "objectId": PRINCIPAL}, grant["properties"])
        self.assertTrue(self.requests[2].url.path.endswith("/accessPolicies/" + PRINCIPAL))
        self.assertEqual([CONNECTION_API, CONNECTION_API, ACCESS_POLICY_API],
                         [request.url.params["api-version"] for request in self.requests])

    def test_existing_connection_and_unknown_provider(self):
        self.responses = [(200, {"properties": {"status": "Connected"}}), (200, {})]
        self.cm.ensure_connection("graph-delegated-a", "member-0123456789abcdef")
        self.assertEqual(["GET", "PUT"], [item.method for item in self.requests])
        with self.assertRaises(CmError):
            self.cm.ensure_connection("unconfigured", "member")
        self.assertEqual(2, len(self.requests))

    def test_failed_setup_reports_only_fixed_operation_status_and_error_category(self):
        for responses, expected in [
            ([(403, {"error": {"code": "AuthorizationFailed", "message": "private"}})],
             "read_connection http=403 category=AuthorizationFailed"),
            ([(404, {}), (400, {"error": {"code": "private", "message": "private"}})],
             "create_connection http=400 category=http_error"),
            ([(200, {}), (412, {"error": {"code": "PreconditionFailed"}})],
             "set_access_policy http=412 category=PreconditionFailed"),
            ([(200, {}), (500, "private")], "set_access_policy http=500 category=http_error"),
            ([(200, {}), (200, [])], "set_access_policy http=200 category=invalid_response"),
        ]:
            self.responses = responses
            with self.subTest(expected=expected), self.assertLogs("credential_broker.cm", "WARNING") as logs:
                with self.assertRaises(CmError):
                    self.cm.ensure_connection("graph-delegated-a", "private-member")
            self.assertEqual(["CM failure operation=" + expected], [entry.getMessage() for entry in logs.records])
            self.assertTrue(all(entry.exc_info is None for entry in logs.records))

    def test_policy_denial_reports_only_known_action_and_scope_categories(self):
        provider = SETTINGS.apim_resource_id + "/authorizationProviders/graph-delegated-a"
        connection = provider + "/authorizations/member-test"
        policy = connection + "/accessPolicies/" + PRINCIPAL
        prefix = "Microsoft.ApiManagement/service/authorizationProviders/authorizations/"
        for action, scope, expected in [
            (prefix + "accessPolicies/write", policy.upper() + "/", "access_policies_write scope=policy"),
            (prefix + "permission/write", connection, "permission_write scope=connection"),
            (prefix + "permission/read", provider, "permission_read scope=provider"),
            ("Microsoft.ApiManagement/service/read", SETTINGS.apim_resource_id, "service_read scope=service"),
            ("private-action", policy + "/private", "other scope=other"),
            (None, None, "unknown scope=unknown"),
        ]:
            with self.subTest(expected=expected):
                message = f"Private caller cannot perform action '{action}' over scope '{scope}'." if action else None
                self.responses = [(200, {}), (403, {"error": {"code": "AuthorizationFailed", "message": message}})]
                with self.assertLogs("credential_broker.cm", "WARNING") as logs, self.assertRaises(CmError):
                    self.cm.ensure_connection("graph-delegated-a", "member-test")
                self.assertEqual([entry.getMessage() for entry in logs.records], [
                    "CM failure operation=set_access_policy http=403 category=AuthorizationFailed action=" + expected])
                self.assertTrue(all(entry.exc_info is None for entry in logs.records))

    def test_login_link_failure_never_logs_url_or_transport_exception(self):
        redirect = SETTINGS.public_origin + "/auth/connections/browser/callback?state=private"
        self.responses = [(200, {"loginLink": "https://example.invalid/?code=private"})]
        with self.assertLogs("credential_broker.cm", "WARNING") as logs:
            with self.assertRaises(CmError):
                self.cm.login_link("graph-delegated-a", "private-member", redirect)
            with patch.object(self.cm.client, "request", side_effect=RuntimeError("private")):
                with self.assertRaises(CmError):
                    self.cm.login_link("graph-delegated-a", "private-member", redirect)
        self.assertEqual(["CM failure operation=login_link category=invalid_endpoint",
                          "CM failure operation=login_link http=0 category=transport"],
                         [entry.getMessage() for entry in logs.records])
        self.assertTrue(all(entry.exc_info is None for entry in logs.records))

    def test_regional_login_link_and_protocol_failures(self):
        good = "https://logic-apis-japaneast.consent.azure-apim.net/authorize?code=opaque"
        self.responses = [(200, {"loginLink": good})]
        result = self.cm.login_link("graph-delegated-a", "member", SETTINGS.public_origin + "/auth/connections/browser/callback?transactionId=x&state=y")
        self.assertEqual(good, result)
        self.assertEqual("POST", self.requests[0].method)
        for value in ["http://logic-apis-japaneast.consent.azure-apim.net", good.replace(".net", ".net.evil.example"),
                      "https://user@logic-apis-japaneast.consent.azure-apim.net", good + "#fragment",
                      "https://logic-apis-japaneast.consent.azure-apim.net:8443"]:
            self.assertFalse(allowed_login_url(value), value)
        with self.assertRaises(CmError):
            self.cm.login_link("graph-delegated-a", "member", "https://evil.example/auth/connections/browser/callback")
        self.responses = [(403, {"error": {"message": "secret-in-body"}})]
        with self.assertRaises(CmError) as error:
            self.cm.is_connected("graph-delegated-a", "member")
        self.assertNotIn("secret", str(error.exception))

    def test_only_explicit_cm_authentication_failures_request_reauthentication(self):
        cases = [
            (404, {}, "requires_reauthentication"),
            (200, {"properties": {"status": "Connected"}}, "connected"),
            (200, {"properties": {"status": "Disconnected"}}, "requires_reauthentication"),
            (200, {"properties": {"status": "Error", "error": {"code": "invalid_grant"}}}, "requires_reauthentication"),
            (200, {"properties": {"status": "Error", "error": {"code": "BackendTimeout"}}}, "unavailable"),
            (200, {"properties": {}}, "unavailable")]
        for status, payload, expected in cases:
            with self.subTest(expected=expected, status=status):
                self.responses = [(status, payload)]
                self.assertEqual(expected, self.cm.connection_status("graph-delegated-a", "member"))
        self.responses = [(503, {"error": {"message": "private-token"}})]
        with self.assertRaises(CmError):
            self.cm.connection_status("graph-delegated-a", "member")

    def test_cm_deletion_is_only_confirmed_when_get_returns_404(self):
        metadata = self.authorization_metadata()
        self.responses = [(200, metadata, {"ETag": '"one"'}), (202, {}), (200, metadata)]
        self.assertFalse(self.cm.delete_connection("graph-delegated-a", "member"))
        self.assertEqual('"one"', self.requests[1].headers["If-Match"])
        self.responses = [(200, metadata, {"ETag": 'W/"two"'}), (204, {}), (404, {})]
        self.assertTrue(self.cm.delete_connection("graph-delegated-a", "member"))
        self.assertEqual('W/"two"', self.requests[4].headers["If-Match"])
        self.responses = [(404, {})]
        self.assertTrue(self.cm.delete_connection("graph-delegated-a", "member"))

    def authorization_metadata(self):
        return {"id": SETTINGS.apim_resource_id + "/authorizationProviders/graph-delegated-a/authorizations/member",
                "name": "member", "type": "Microsoft.ApiManagement/service/authorizationProviders/authorizations",
                "properties": {"status": "Connected"}}

    def test_cm_deletion_rejects_invalid_etags_even_with_a_valid_sql_guard(self):
        metadata = self.authorization_metadata()
        for headers in ({"ETag": ""}, {"ETag": "*"}, {"ETag": '"*"'}, {"ETag": 'W/"*"'},
                        {"ETag": "unquoted"}, [("ETag", '"one"'), ("ETag", '"two"')]):
            with self.subTest(headers=headers):
                self.requests.clear()
                self.responses = [(200, metadata, headers)]
                self.assertFalse(self.cm.delete_connection("graph-delegated-a", "member", validate_claim=lambda: True))
                self.assertEqual(["GET"], [item.method for item in self.requests])

    def test_cm_deletion_requires_matching_metadata_before_any_wildcard_delete(self):
        metadata = self.authorization_metadata()
        for changed in ({"id": metadata["id"] + "-other"}, {"name": "other"}, {"type": "other"}, {"id": None}):
            with self.subTest(changed=changed):
                self.requests.clear()
                self.responses = [(200, dict(metadata, **changed))]
                self.assertFalse(self.cm.delete_connection("graph-delegated-a", "member", validate_claim=lambda: True))
                self.assertEqual(["GET"], [item.method for item in self.requests])

    def test_cm_deletion_without_etag_requires_an_explicit_current_sql_guard(self):
        metadata = self.authorization_metadata()
        for guard in (None, False, True, lambda: False, lambda: 1):
            with self.subTest(guard=guard):
                self.requests.clear()
                self.responses = [(200, metadata)]
                self.assertFalse(self.cm.delete_connection("graph-delegated-a", "member", validate_claim=guard))
                self.assertNotIn("DELETE", [item.method for item in self.requests])
        self.requests.clear()
        stages = []
        def current_claim():
            stages.append([item.method for item in self.requests])
            return True
        self.responses = [(200, metadata), (204, {}), (404, {})]
        self.assertTrue(self.cm.delete_connection("graph-delegated-a", "member", validate_claim=current_claim))
        self.assertEqual(["GET", "DELETE", "GET"], [item.method for item in self.requests])
        self.assertEqual("*", self.requests[1].headers["If-Match"])
        self.assertEqual([["GET"], ["GET", "DELETE", "GET"]], stages)

    def test_cm_wildcard_delete_keeps_pending_failed_or_superseded_claims_unconfirmed(self):
        metadata = self.authorization_metadata()
        for delete_status, final_status in ((202, 200), (204, 202), (503, None), (412, None)):
            with self.subTest(delete_status=delete_status, final_status=final_status):
                self.requests.clear()
                self.responses = [(200, metadata), (delete_status, {})]
                if final_status is not None:
                    self.responses.append((final_status, metadata))
                self.assertFalse(self.cm.delete_connection("graph-delegated-a", "member", validate_claim=lambda: True))
                self.assertEqual("*", self.requests[1].headers["If-Match"])
                self.assertEqual(3 if final_status is not None else 2, len(self.requests))
        states = iter([True, False])
        self.responses = [(200, metadata), (204, {}), (404, {})]
        self.assertFalse(self.cm.delete_connection("graph-delegated-a", "member", validate_claim=lambda: next(states)))

    def test_delayed_old_wildcard_delete_cannot_remove_a_new_distinct_connection(self):
        old_name, new_name = "member-" + "1" * 32, "member-" + "2" * 32
        prefix = SETTINGS.apim_resource_id + "/authorizationProviders/graph-delegated-a/authorizations/"
        def metadata(name):
            return dict(self.authorization_metadata(), id=prefix + name, name=name)
        resources = {old_name: metadata(old_name)}
        current = {"connectionId": old_name, "version": "old", "allocated": 1}
        def handler(request):
            self.requests.append(request)
            name = request.url.path.rsplit("/", 1)[1]
            if request.method == "DELETE":
                self.assertEqual(old_name, name)
                self.assertEqual("*", request.headers["If-Match"])
                # The old HTTP operation is already in flight when a later
                # allocation gets its different physical resource name.
                resources[new_name] = metadata(new_name)
                current.update(connectionId=new_name, version="new")
                resources.pop(name)
                return httpx.Response(204)
            return httpx.Response(200, json=resources[name]) if name in resources else httpx.Response(404)
        self.cm.client = httpx.Client(transport=httpx.MockTransport(handler))
        confirmed = self.cm.delete_connection("graph-delegated-a", old_name,
            validate_claim=lambda: current["connectionId"] == old_name and current["version"] == "old")
        if confirmed:
            current["allocated"] -= 1
        self.assertFalse(confirmed)
        self.assertEqual({new_name: metadata(new_name)}, resources)
        self.assertEqual(1, current["allocated"])
        self.assertTrue(all(item.url.path == prefix + old_name for item in self.requests))

    def test_cm_deletion_rechecks_guard_after_get_and_before_confirming_absence(self):
        metadata = self.authorization_metadata()
        # A stale SQL owner must not delete using a fresh network ETag.
        self.responses = [(200, metadata, {"ETag": '"one"'})]
        self.assertFalse(self.cm.delete_connection("graph-delegated-a", "member", validate_claim=lambda: False))
        self.assertEqual(["GET"], [item.method for item in self.requests])
        # Even absence is not authority to release a changed SQL mapping.
        self.responses = [(404, {})]
        self.assertFalse(self.cm.delete_connection("graph-delegated-a", "member", validate_claim=lambda: False))
        states = iter([True, False])
        self.responses = [(200, metadata, {"ETag": '"one"'}), (204, {}), (404, {})]
        self.assertFalse(self.cm.delete_connection("graph-delegated-a", "member", validate_claim=lambda: next(states)))

    def test_cm_deletion_preserves_mapping_on_unknown_http_result_and_sanitizes_exceptions(self):
        metadata = self.authorization_metadata()
        for status in (403, 412, 429, 500, 503):
            with self.subTest(status=status):
                self.requests.clear()
                self.responses = [(200, metadata, {"ETag": '"one"'}), (status, {"error": "private-body"})]
                self.assertFalse(self.cm.delete_connection("graph-delegated-a", "member", validate_claim=lambda: True))
                self.assertEqual(["GET", "DELETE"], [item.method for item in self.requests])
        self.responses = []
        with self.assertRaises(CmError) as failure:
            self.cm.delete_connection("graph-delegated-a", "member", validate_claim=lambda: True)
        self.assertEqual("Credential Manager operation failed", str(failure.exception))

    def test_cm_deletion_never_confirms_unknown_initial_or_final_get_results(self):
        metadata = self.authorization_metadata()
        for status in (202, 403, 429, 500):
            with self.subTest(stage="initial", status=status):
                self.requests.clear()
                self.responses = [(status, {})]
                self.assertFalse(self.cm.delete_connection("graph-delegated-a", "member", validate_claim=lambda: True))
                self.assertEqual(["GET"], [item.method for item in self.requests])
            with self.subTest(stage="final", status=status):
                self.requests.clear()
                self.responses = [(200, metadata, {"ETag": '"one"'}), (204, {}), (status, {})]
                self.assertFalse(self.cm.delete_connection("graph-delegated-a", "member", validate_claim=lambda: True))
                self.assertEqual(["GET", "DELETE", "GET"], [item.method for item in self.requests])


class SettingsTests(unittest.TestCase):
    def env(self):
        return {"BROKER_PUBLIC_ORIGIN": SETTINGS.public_origin, "BROKER_SHARED_KEY": "synthetic-shared-" * 3,
            "BROKER_PROFILES_JSON": json.dumps({PROFILE.name: {"tenantId": TENANT, "clientId": CLIENT,
                "identityEndpoint": PROFILE.identity_endpoint,
                "identityIdProperty": "id", "pools": [{"name": "graph-delegated-a", "capacity": 8000}]}}),
            "BROKER_OIDC_MANAGED_IDENTITY_CLIENT_ID": OIDC_IDENTITY, "AZURE_SUBSCRIPTION_ID": INFRA,
            "AZURE_RESOURCE_GROUP": "rg-test-svc", "APIM_NAME": "apim-test", "APIM_PRINCIPAL_ID": PRINCIPAL,
            "AZURE_TENANT_ID": TENANT, "AZURE_CLIENT_ID": CLIENT}

    def test_empty_profiles_need_no_oidc_identity_but_keep_infrastructure_validation(self):
        env = dict(self.env(), BROKER_PROFILES_JSON="{}")
        env.pop("BROKER_OIDC_MANAGED_IDENTITY_CLIENT_ID")
        before = copy.deepcopy(env)
        settings = Settings.from_environment(env)
        self.assertEqual(settings.profiles, {})
        self.assertEqual(env, before)
        self.assertEqual(settings.apim_principal_id, PRINCIPAL)
        for name in ("BROKER_SHARED_KEY", "APIM_PRINCIPAL_ID", "AZURE_CLIENT_ID"):
            missing = dict(env)
            missing.pop(name)
            with self.subTest(name=name), self.assertRaises(SettingsError):
                Settings.from_environment(missing)
        for value in ("[]", "null", '{"missing-pools":{}}'):
            with self.subTest(value=value), self.assertRaises(SettingsError):
                Settings.from_environment(dict(env, BROKER_PROFILES_JSON=value))

    def test_secret_not_in_repr_and_missing_config_or_ttl_fail_closed(self):
        env = self.env()
        value = Settings.from_environment(env)
        self.assertNotIn(env["BROKER_SHARED_KEY"], repr(value))
        self.assertEqual(value.oidc_managed_identity_client_id, OIDC_IDENTITY)
        self.assertEqual(10, value.login_calls_per_minute)
        self.assertEqual((604800, 2592000, 86400),
            (value.idle_timeout_seconds, value.absolute_lifetime_seconds, value.rotation_interval_seconds))
        self.assertEqual(600, value.session_policy["rotationCandidateTtlSeconds"])
        self.assertEqual(25, Settings.from_environment(dict(env, BROKER_LOGIN_CALLS_PER_MINUTE="25")).login_calls_per_minute)
        for changed in [{"BROKER_OIDC_MANAGED_IDENTITY_CLIENT_ID": ""},
                        {"BROKER_OIDC_MANAGED_IDENTITY_CLIENT_ID": CLIENT},
                        {"AZURE_TENANT_ID": INFRA}, {"BROKER_SHARED_KEY": "short"},
                        {"BROKER_PUBLIC_ORIGIN": "http://gateway.example"},
                        {"BROKER_IDLE_TIMEOUT_SECONDS": "60", "BROKER_ROTATION_INTERVAL_SECONDS": "61"},
                        {"BROKER_ABSOLUTE_LIFETIME_SECONDS": "60"},
                        {"BROKER_ROTATION_GRACE_SECONDS": "3601"},
                        {"BROKER_ROTATION_CANDIDATE_TTL_SECONDS": "0"}, {"APIM_PRINCIPAL_ID": "0" * 36},
                        {"BROKER_LOGIN_CALLS_PER_MINUTE": "0"}, {"BROKER_LOGIN_CALLS_PER_MINUTE": "10001"}]:
            with self.subTest(changed=changed), self.assertRaises(SettingsError):
                Settings.from_environment(dict(env, **changed))

    def test_settings_match_public_policy_bounds_and_allow_rotation_longer_than_idle(self):
        value = Settings.from_environment(dict(self.env(), BROKER_IDLE_TIMEOUT_SECONDS="600",
            BROKER_ABSOLUTE_LIFETIME_SECONDS="7200", BROKER_ROTATION_INTERVAL_SECONDS="3600",
            BROKER_ROTATION_GRACE_SECONDS="1200", BROKER_ROTATION_HANDOFF_SECONDS="600",
            BROKER_ROTATION_CANDIDATE_TTL_SECONDS="600"))
        self.assertEqual((600, 3600, 1200),
            (value.idle_timeout_seconds, value.rotation_interval_seconds, value.rotation_grace_seconds))
        for changed in [{"BROKER_ROTATION_INTERVAL_SECONDS": "2592000"},
                {"BROKER_ROTATION_INTERVAL_SECONDS": "300", "BROKER_ROTATION_GRACE_SECONDS": "300"},
                {"BROKER_ROTATION_CANDIDATE_TTL_SECONDS": "601"},
                {"BROKER_ROTATION_HANDOFF_SECONDS": "59"}]:
            with self.subTest(changed=changed), self.assertRaises(SettingsError):
                Settings.from_environment(dict(self.env(), **changed))

    def test_all_profiles_use_the_same_dedicated_application(self):
        env = self.env()
        profiles = json.loads(env["BROKER_PROFILES_JSON"])
        profiles["second-provider"] = {**profiles[PROFILE.name],
            "pools": [{"name": "second-provider-a", "capacity": 300}]}
        env["BROKER_PROFILES_JSON"] = json.dumps(profiles)
        self.assertEqual({profile.client_id for profile in Settings.from_environment(env).profiles.values()}, {CLIENT})
        for client in (INFRA, OIDC_IDENTITY):
            with self.subTest(client=client), self.assertRaises(SettingsError):
                profiles["second-provider"]["clientId"] = client
                Settings.from_environment(dict(env, BROKER_PROFILES_JSON=json.dumps(profiles)))


if __name__ == "__main__":
    unittest.main()
