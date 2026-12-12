"""Offline tests for the fixed Graph on-behalf-of exchange and Broker boundary."""
import base64
import json
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs
from uuid import NAMESPACE_DNS, uuid5

import httpx
import jwt
from fastapi.testclient import TestClient

from _broker_support import BrokerTestCase, CLIENT, KEY, OWNER, TENANT
from credential_broker.app import create_app
from credential_broker.caller import UserCaller
from credential_broker.obo import TOKEN_EXCHANGE_SCOPE, GraphOboClient, GraphOboError
from credential_broker.settings import GraphOboSettings, SettingsError


OBO_IDENTITY = str(uuid5(NAMESPACE_DNS, "obo-identity.example.com"))
RUNTIME_IDENTITY = str(uuid5(NAMESPACE_DNS, "broker-runtime.example.com"))
MI_ASSERTION = "synthetic.managed-identity.token"
GRAPH_TOKEN = "synthetic.graph.token"
CALLER = UserCaller(TENANT, OWNER)
ISSUER = f"https://login.microsoftonline.com/{TENANT}/v2.0"
TOKEN_URL = f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
SETTINGS = GraphOboSettings(TENANT, CLIENT, OBO_IDENTITY)


def assertion(**changes):
    claims = {"tid": TENANT, "oid": OWNER, "aud": CLIENT, "iss": ISSUER, "ver": "2.0", "scp": "Gateway.Invoke"}
    return jwt.encode({**claims, **changes}, b"synthetic-jwt-signing-material!!", algorithm="HS256")


class TestGraphOboSettings(unittest.TestCase):
    def test_enabled_configuration_binds_dedicated_identity_in_the_same_tenant(self):
        env = {
            "BROKER_OBO_TENANT_ID": TENANT, "BROKER_OBO_CLIENT_ID": CLIENT,
            "BROKER_OBO_MANAGED_IDENTITY_CLIENT_ID": OBO_IDENTITY,
            "AZURE_TENANT_ID": TENANT, "AZURE_CLIENT_ID": RUNTIME_IDENTITY,
        }
        self.assertIsNone(GraphOboSettings.from_environment({}))
        self.assertEqual(GraphOboSettings.from_environment(env), SETTINGS)
        for key in env:
            with self.subTest(key=key), self.assertRaises(SettingsError):
                GraphOboSettings.from_environment({k: v for k, v in env.items() if k != key})
        for change in ({"AZURE_TENANT_ID": OWNER}, {"BROKER_OBO_MANAGED_IDENTITY_CLIENT_ID": RUNTIME_IDENTITY},
                       {"BROKER_OBO_MANAGED_IDENTITY_CLIENT_ID": "invalid"}):
            with self.subTest(change=change), self.assertRaises(SettingsError):
                GraphOboSettings.from_environment({**env, **change})

    def test_constructs_a_credential_for_the_obo_identity(self):
        with patch("credential_broker.obo.ManagedIdentityCredential") as credential:
            instance = GraphOboClient.from_settings(SimpleNamespace(graph_obo=SETTINGS))
            self.addCleanup(instance.close)
            credential.assert_called_once_with(client_id=OBO_IDENTITY, retry_total=0)


class TestGraphOboExchange(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.mi_scopes = []
        self.token_status = 200
        self.token_result = {"token_type": "Bearer", "scope": "User.Read", "expires_in": 1000, "access_token": GRAPH_TOKEN}
        self.mi_token = MI_ASSERTION
        self.mi_error = None
        client = httpx.Client(transport=httpx.MockTransport(self.route), follow_redirects=False)
        self.addCleanup(client.close)
        self.obo = GraphOboClient(SETTINGS, client, SimpleNamespace(get_token=self.get_token))

    def get_token(self, scope):
        self.mi_scopes.append(scope)
        if self.mi_error:
            raise self.mi_error
        return SimpleNamespace(token=self.mi_token)

    def route(self, request):
        self.calls.append(request)
        self.assertEqual(str(request.url), TOKEN_URL)
        self.assertIsNone(request.headers.get("Authorization"))
        return httpx.Response(self.token_status, json=self.token_result)

    def test_exchanges_validated_assertion_using_dedicated_managed_identity(self):
        supplied = assertion()
        self.assertEqual(self.obo.exchange(supplied, CALLER), self.token_result["access_token"])
        self.assertEqual(self.mi_scopes, [TOKEN_EXCHANGE_SCOPE])
        form = parse_qs(self.calls[0].content.decode("ascii"))
        self.assertEqual(set(form), {"requested_token_use", "client_id", "scope", "assertion", "grant_type",
                                     "client_assertion", "client_assertion_type", "claims"})
        self.assertEqual(form["grant_type"], ["urn:ietf:params:oauth:grant-type:jwt-bearer"])
        self.assertEqual(form["client_assertion_type"], ["urn:ietf:params:oauth:client-assertion-type:jwt-bearer"])
        self.assertEqual(form["requested_token_use"], ["on_behalf_of"])
        self.assertEqual(form["client_id"], [CLIENT])
        self.assertEqual(form["assertion"], [supplied])
        self.assertEqual(form["client_assertion"], [MI_ASSERTION])
        self.assertEqual(form["scope"], ["https://graph.microsoft.com/.default"])
        self.assertEqual(json.loads(form["claims"][0]), {"access_token": {"xms_cc": {"values": ["cp1"]}}})

    def test_uses_current_identity_token_without_caching_user_tokens(self):
        inputs = [assertion(jti=f"request-{number}") for number in range(2)]
        tokens = [MI_ASSERTION, MI_ASSERTION + "-renewed"]
        for mi_token, user_assertion in zip(tokens, inputs):
            self.mi_token = mi_token
            self.assertEqual(self.obo.exchange(user_assertion, CALLER), GRAPH_TOKEN)
        forms = [parse_qs(call.content.decode("ascii")) for call in self.calls]
        self.assertEqual([form["assertion"][0] for form in forms], inputs)
        self.assertEqual([form["client_assertion"][0] for form in forms], tokens)
        self.assertEqual(self.mi_scopes, [TOKEN_EXCHANGE_SCOPE] * 2)

    def test_recovers_after_identity_failure_without_reusing_a_stale_token(self):
        user_assertion = assertion()
        self.assertEqual(self.obo.exchange(user_assertion, CALLER), GRAPH_TOKEN)
        self.mi_error = RuntimeError("synthetic-private-identity-error")
        with self.assertLogs("credential_broker.obo", "WARNING") as log, self.assertRaises(GraphOboError) as error:
            self.obo.exchange(user_assertion, CALLER)
        self.assertEqual(error.exception.status, 503)
        self.assertNotIn("synthetic-private-identity-error", str(error.exception))
        self.assertEqual(log.output, ["WARNING:credential_broker.obo:Graph OBO exchange failed "
                                      "[stage=managed_identity, entra_status=None, aadsts_code=None]"])
        self.assertEqual(len(self.calls), 1)
        self.mi_error = None
        self.assertEqual(self.obo.exchange(user_assertion, CALLER), GRAPH_TOKEN)
        self.assertEqual(self.mi_scopes, [TOKEN_EXCHANGE_SCOPE] * 3)

    def test_binding_rejections_do_not_request_an_identity_token_or_exchange(self):
        for args in ({"oid": CLIENT}, {"tid": CLIENT}, {"aud": OWNER}, {"iss": "https://issuer.example.com"},
                     {"scp": ""}, {"scp": "Gateway.Invoke.Other"}, {"scp": "Other.Scope"},
                     {"idtyp": "app"}, {"ver": "1.0"}):
            with self.subTest(args=args), self.assertRaises(GraphOboError) as error:
                self.obo.exchange(assertion(**args), CALLER)
            self.assertEqual(error.exception.status, 403)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.mi_scopes, [])

    def test_invalid_identity_token_is_not_exchanged_and_wrong_scope_is_rejected(self):
        self.mi_token = ""
        with self.assertRaises(GraphOboError) as error:
            self.obo.exchange(assertion(), CALLER)
        self.assertEqual(error.exception.status, 503)
        self.assertEqual(self.calls, [])
        self.mi_token = MI_ASSERTION
        self.token_result["scope"] = "User.Read Mail.Read"
        with self.assertLogs("credential_broker.obo", "WARNING") as log, self.assertRaises(GraphOboError) as error:
            self.obo.exchange(assertion(), CALLER)
        self.assertEqual(error.exception.status, 503)
        self.assertEqual(log.output, ["WARNING:credential_broker.obo:Graph OBO exchange failed "
                                      "[stage=entra_token_scope, entra_status=200, aadsts_code=None]"])

    def test_entra_failure_logs_only_the_status_and_numeric_error_code(self):
        self.token_status = 400
        self.token_result = {"error": "invalid_client", "error_codes": [70021],
                             "error_description": "synthetic-private-detail", "claims": "synthetic-private-claims",
                             "access_token": GRAPH_TOKEN, "trace_id": "synthetic-private-trace"}
        with self.assertLogs("credential_broker.obo", "WARNING") as log, self.assertRaises(GraphOboError) as error:
            self.obo.exchange(assertion(), CALLER)
        self.assertEqual((error.exception.status, error.exception.claims), (503, ""))
        self.assertEqual(log.output, ["WARNING:credential_broker.obo:Graph OBO exchange failed "
                                      "[stage=entra_http, entra_status=400, aadsts_code=70021]"])
        self.token_result["error_codes"] = ["synthetic-private-detail"]
        with self.assertLogs("credential_broker.obo", "WARNING") as log, self.assertRaises(GraphOboError):
            self.obo.exchange(assertion(), CALLER)
        self.assertEqual(log.output, ["WARNING:credential_broker.obo:Graph OBO exchange failed "
                                      "[stage=entra_http, entra_status=400, aadsts_code=None]"])

    def test_malformed_entra_response_logs_no_response_content(self):
        response = httpx.Response(200, content=b"synthetic-private-response")
        with (patch.object(self.obo.client, "stream", return_value=nullcontext(response)),
              self.assertLogs("credential_broker.obo", "WARNING") as log,
              self.assertRaises(GraphOboError) as error):
            self.obo.exchange(assertion(), CALLER)
        self.assertEqual(error.exception.status, 503)
        self.assertEqual(log.output, ["WARNING:credential_broker.obo:Graph OBO exchange failed "
                                      "[stage=entra_response_format, entra_status=200, aadsts_code=None]"])

    def test_interactive_claims_are_bounded_and_other_oauth_details_stay_internal(self):
        self.token_status = 400
        valid = '{"access_token":{"acrs":{"essential":true,"values":["synthetic-step-up"]}}}'
        for raw in (valid, '{"access_token":{"bad":{"value":"\\r\\nInjected"}}}', '{"id_token":{"acrs":null}}'):
            with (self.subTest(raw=raw), self.assertNoLogs("credential_broker.obo", "WARNING"),
                  self.assertRaises(GraphOboError) as error):
                self.token_result = {"error": "interaction_required", "claims": raw, "error_description": "synthetic-private-detail"}
                self.obo.exchange(assertion(), CALLER)
            self.assertEqual(error.exception.status, 401)
            self.assertNotIn("synthetic-private-detail", str(error.exception))
            if raw == valid:
                self.assertEqual(json.loads(base64.b64decode(error.exception.claims)), json.loads(valid))
            else:
                self.assertEqual(error.exception.claims, "")
        self.token_result["error"] = "invalid_client"
        with self.assertRaises(GraphOboError) as error:
            self.obo.exchange(assertion(), CALLER)
        self.assertEqual((error.exception.status, error.exception.claims), (503, ""))


class TestGraphOboHttp(BrokerTestCase):
    def test_trusted_broker_route_rejects_other_callers_and_caches_no_tokens(self):
        exchanges = []
        self.service.graph_obo = SimpleNamespace(exchange=lambda token, caller: exchanges.append((token, caller)) or GRAPH_TOKEN)
        path = "/v1/graph/obo"
        authorized = {"X-Core-Broker-Key": KEY, "X-Core-Caller-Id": CALLER.caller_id}
        with TestClient(create_app(self.service)) as client:
            self.assertEqual(client.post(path, json={"assertion": "user-token"}).status_code, 401)
            self.assertEqual(client.post(path, json={"assertion": "user-token"}, headers={
                "X-Core-Broker-Key": KEY, "X-Core-Subscription-Id": "example"}).status_code, 403)
            self.assertEqual(client.post(path, json={"assertion": "user-token", "scope": "other"}, headers=authorized).status_code, 400)
            self.assertEqual(client.post(path + "?resource=other", json={"assertion": "user-token"}, headers=authorized).status_code, 400)
            self.assertEqual(exchanges, [])
            result = client.post(path, json={"assertion": "user-token"}, headers=authorized)
            self.assertEqual(result.json(), {"accessToken": GRAPH_TOKEN})
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            self.assertEqual(exchanges, [("user-token", CALLER)])
            self.service.graph_obo = None
            result = client.post(path, json={"assertion": "user-token"}, headers=authorized)
            self.assertEqual(result.status_code, 503)
            self.assertEqual(result.json()["error"], {"code": "GraphOboUnavailable"})
