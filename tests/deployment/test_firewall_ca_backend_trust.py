"""Exercise both inspected HTTPS routes during root rotation with synthetic Azure and socket responses."""
import base64
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from operations import firewall_ca_apply as apply
from operations import firewall_ca_shared as shared


GATEWAY = "/synthetic/gateway"
VAULT = "https://" + "example-ca" + ".vault.azure.net"
ROOTS = {apply.CERTIFICATE_NAME: "a", apply.CERTIFICATE_NAME + "-next": "b"}
ROUTES = {
    "apim": ("api.example.com", "192.0.2.4", "/status-0123456789abcdef"),
    "portal": ("portal.example.com", "198.51.100.4", "/api/health"),
}


def root(slot):
    return {"rootKeyId": VAULT + "/keys/firewall-inspection-root-ca/" + slot * 32,
            "rootCaData": base64.b64encode(slot.encode()).decode(),
            "rootSha256": hashlib.sha256(slot.encode()).hexdigest()}


def entry(slot):
    return {"slot": slot, "secretId": f"{VAULT}/secrets/{shared.SLOT_NAMES[slot]}/{slot * 32}",
            "certificateSha256": hashlib.sha256(("ca-" + slot).encode()).hexdigest()}


def probe(role):
    hostname, ip, path = ROUTES[role]
    return {"url": "https://" + hostname + path, "ip": ip, "subnetPrefix": ip.rsplit(".", 1)[0] + ".0/24"}


class GatewayBackendTrustTests(unittest.TestCase):
    def setUp(self):
        self.time = 0
        self.calls = []
        self.writes = []
        self.portal_stale = False
        self.day = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.trust = {"rootVaultUrl": VAULT, "certificateVaultUrl": VAULT, **root("a"),
                      "slotNames": shared.SLOT_NAMES, "auditEnabled": False,
                      "productName": "example", "environmentName": "dev", "location": "sample"}
        self.doc = {**shared.new_state(self.trust), "active": entry("a"), "candidate": entry("b"),
                    "rootRotation": {"phase": "trusted", "startedAt": self.day.isoformat(),
                                     "keyId": root("b")["rootKeyId"], "nextRoot": root("b")}}
        self.state = Mock()
        self.state.lease.return_value = nullcontext(self.state)
        self.state.read.side_effect = lambda: shared.Snapshot(self.doc, "example")
        self.state.replace.side_effect = self.replace
        self.policy = {"properties": {"provisioningState": "Succeeded", "transportSecurity": {
            "certificateAuthority": {"name": shared.SLOT_NAMES["a"], "keyVaultSecretId": entry("a")["secretId"]}}},
            "identity": {"type": "UserAssigned", "userAssignedIdentities": {"synthetic": {}}}, "etag": "initial"}
        props = {"provisioningState": "Succeeded", "trustedRootCertificates": [],
                 "backendHttpSettingsCollection": [], "probes": [], "backendAddressPools": []}
        self.gateway = {"properties": props, "etag": "example", "location": "sample",
                        "tags": {"azd-product": "example", "azd-env-name": "dev"}}
        self.health = {"backendAddressPools": []}
        for name, slot in ROOTS.items():
            props["trustedRootCertificates"].append({"name": name, "properties": {"data": root(slot)["rootCaData"]}})
        for role, (hostname, ip, path) in ROUTES.items():
            pool_id = f"{GATEWAY}/backendAddressPools/bepool-{role}"
            probe_id = f"{GATEWAY}/probes/probe-{role}"
            setting_id = f"{GATEWAY}/backendHttpSettingsCollection/behttp-{role}"
            props["probes"].append({"id": probe_id, "properties": {
                "protocol": "Https", "port": 443, "host": hostname, "path": path,
                "match": {"statusCodes": ["200" if role == "portal" else "200-399"]}}})
            props["backendAddressPools"].append({"id": pool_id, "properties": {"backendAddresses": [{"ipAddress": ip}]}})
            props["backendHttpSettingsCollection"].append({"id": setting_id, "properties": {
                "protocol": "Https", "port": 443, "hostName": hostname, "probe": {"id": probe_id},
                "trustedRootCertificates": [{"id": GATEWAY + "/trustedRootCertificates/" + name}
                                            for name in reversed(ROOTS)]}})
            self.health["backendAddressPools"].append({"backendAddressPool": {"id": pool_id},
                "backendHttpSettingsCollection": [{"backendHttpSettings": {"id": setting_id},
                                                   "servers": [{"address": ip, "health": "Healthy"}]}]})

    def replace(self, snapshot, document):
        self.assertIs(snapshot.document, self.doc)
        self.doc = shared.validate_state(document, self.trust)
        return self.state.read()

    def write_policy(self, context, resource_id, body):
        self.assertEqual(resource_id, context.ids[0])
        self.policy = {**deepcopy(body), "etag": "write-" + str(len(self.writes))}
        self.policy["properties"]["provisioningState"] = "Succeeded"
        self.writes.append(apply._pin(self.policy))

    def context(self, trust, *_):
        ctx = Mock(trust=trust, root=base64.b64decode(trust["rootCaData"]), appgw=GATEWAY, ids=("policy", "firewall"))
        ctx.verify_resource.side_effect = lambda *_args, **_kwargs: deepcopy(self.gateway)
        ctx.backend_health.return_value = self.health
        tls = ctx.ssl_context.return_value
        tls.get_ca_certs.return_value = [{"notAfter": "Jan  1 00:00:00 2031 GMT"}]
        tls.wrap_socket.side_effect = self.tls_socket
        return ctx

    def tls_socket(self, address, *, server_hostname):
        role = next(key for key, (hostname, _, _) in ROUTES.items() if hostname == server_hostname)
        self.assertEqual(address, (ROUTES[role][1], 443))
        slot = "b" if apply._pin(self.policy) == entry("b")["secretId"] else "a"
        if role == "portal" and self.portal_stale:
            slot = "a"
        self.calls.append((role, slot))
        socket = Mock()
        socket.getpeercert.return_value = b"leaf"
        socket.get_verified_chain.return_value = [b"leaf", ("ca-" + slot).encode(), slot.encode()]
        return nullcontext(socket)

    def connection(self, hostname, **_):
        expected_path = next(path for name, _, path in ROUTES.values() if name == hostname)
        connection = Mock()
        connection.request.side_effect = lambda method, path, **kwargs: self.assertEqual((method, path), ("GET", expected_path))
        connection.getresponse.return_value = nullcontext(SimpleNamespace(status=200))
        return connection

    def switch(self, *, portal=None):
        def advance(delay):
            self.time += delay

        target = {**probe("apim"), "portal": probe("portal") if portal is None else portal}
        with (patch.object(apply, "_ApplyContext", side_effect=self.context),
              patch.object(apply, "_utc_now", return_value=self.day),
              patch.object(apply, "_policy", side_effect=lambda *_: deepcopy(self.policy)),
              patch.object(apply, "_write", side_effect=self.write_policy),
              patch.object(apply, "_read_slot", side_effect=lambda _, item, **kw: (("ca-" + item["slot"]).encode(), {})),
              patch.object(apply.time, "monotonic", side_effect=lambda: self.time),
              patch.object(apply.time, "sleep", side_effect=advance),
              patch.object(apply.socket, "create_connection", side_effect=lambda address, **kw: nullcontext(address)),
              patch.object(apply.http.client, "HTTPConnection", side_effect=self.connection)):
            return apply.apply_candidate(self.state, self.trust, token=Mock(), probe_target=target,
                                         root_enabled=True, verify_root=Mock())["status"]

    def test_both_routes_present_the_new_chain_before_observing(self):
        self.assertEqual(self.switch(), "root-observing")
        self.assertEqual(self.calls, [("apim", "a"), ("portal", "a"), ("apim", "b"), ("portal", "b")])
        self.assertEqual(self.writes, [entry("b")["secretId"]])
        self.assertEqual(self.doc["activeRoot"], root("b"))

    def test_stale_portal_chain_forces_rollback_even_when_both_backends_report_healthy(self):
        self.portal_stale = True
        self.assertEqual(self.switch(), "restored")
        self.assertEqual(self.calls[2:4], [("apim", "b"), ("portal", "a")])
        self.assertEqual(self.calls[-2:], [("apim", "a"), ("portal", "a")])
        self.assertEqual(self.writes, [entry("b")["secretId"], entry("a")["secretId"]])
        self.assertEqual(self.doc["rootRotation"]["phase"], "reverting")
        self.assertEqual(self.doc["active"], entry("a"))

    def test_each_backend_must_trust_both_roots_before_policy_write(self):
        for index, role in enumerate(ROUTES):
            settings = self.gateway["properties"]["backendHttpSettingsCollection"][index]["properties"]
            refs = settings["trustedRootCertificates"]
            for keep in refs:
                settings["trustedRootCertificates"] = [keep]
                with self.subTest(role=role, reference=keep), self.assertRaises(apply.ApplyError):
                    self.switch()
            settings["trustedRootCertificates"] = refs
        self.assertEqual(self.calls, [])
        self.assertEqual(self.writes, [])

    def test_portal_probe_rejects_wrong_path_or_backend_binding_before_any_request(self):
        for override in ({"url": "https://portal.example.com/private"}, {"ip": "198.51.100.5"},
                         {"url": "https://other.example.com/api/health"}):
            with self.subTest(override=override), self.assertRaises(apply.ApplyError):
                self.switch(portal={**probe("portal"), **override})
        self.assertEqual(self.calls, [])
        self.assertEqual(self.writes, [])
