"""合成の Azure 応答で構築中の限定許可と運用移管の順序を検証する。"""
from contextlib import ExitStack, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from uuid import NAMESPACE_URL, uuid5

from deployment.helpers import construction_sql as sql, construction_storage as storage, sql_migration
from deployment.helpers.paths import LocalPaths
from operations import construction_access as access
from operations.common import OperationContext


CONFIG = {"environmentName": "test", "productName": "sample", "resourceStem": "test-sample",
          "resourceGroupNames": {key: "rg-test-sample-" + key for key in ("svc", "maint", "monitor")},
          "tenantId": "<TENANT_ID>", "subscriptionId": "<SUBSCRIPTION_ID>", "location": "eastus",
          "services": {"apimInstanceId": "abc123"}, "sqlAdministration": {"entraDbaGroupId": "<DBA_GROUP>"}}
# 合成通信専用。公開ユニキャスト検査は専用の負例以外では置き換える。
SQL_SOURCE = "192.0.2.14"
HTTPS_SOURCE = "198.51.100.9"


class SyntheticSql:
    def __init__(self):
        self.rules = []
        self.changes = []
        self.vnets = []
        self.id = sql.server_id(CONFIG)
        self.properties = {"publicNetworkAccess": "Disabled", "state": "Ready", "minimalTlsVersion": "1.2",
                           "fullyQualifiedDomainName": f"sql-{CONFIG['resourceStem']}.database.windows.net",
                           "administrators": {"principalType": "Group", "sid": "<DBA_GROUP>",
                                              "azureADOnlyAuthentication": True, "tenantId": "<TENANT_ID>"}}

    def request(self, method, path, body=None, **kwargs):
        target = path.split("?")[0]
        if method == "GET":
            if target == self.id:
                result = {"id": self.id, "type": "Microsoft.Sql/servers", "properties": dict(self.properties),
                          "location": CONFIG["location"], "tags": {"azd-product": "sample", "azd-env-name": "test",
                                                                  "module": "svc"}}
            elif target == self.id + "/connectionPolicies/default":
                result = {"id": target, "properties": {"connectionType": "Proxy"}}
            elif target == self.id + "/firewallRules":
                result = {"value": self.rules}
            elif target == self.id + "/virtualNetworkRules":
                result = {"value": self.vnets}
            else:
                raise AssertionError("unexpected target")
            return {"statusCode": 200, "body": result}
        if method == "PATCH" and target == self.id:
            self.properties.update(body["properties"])
            self.changes.append(self.properties["publicNetworkAccess"])
        elif target.startswith(self.id + "/firewallRules/" + sql.RULE) and method in ("DELETE", "PUT"):
            self.changes.append(method)
            self.rules = [rule for rule in self.rules if rule["id"] != target]
            if method == "PUT":
                self.rules.append({"id": target, **body})
        else:
            raise AssertionError("unexpected write")
        return {"statusCode": 200}


class ConstructionSqlTests(unittest.TestCase):
    def test_wide_prefix_must_not_cover_private_address_space(self):
        from deployment.helpers.configuration import RFC1918_CIDRS
        from ipaddress import IPv4Network

        for private in RFC1918_CIDRS:
            network = IPv4Network(private).supernet(prefixlen_diff=3)
            with self.assertRaises(ValueError):
                sql.public_sources([str(network)])

    def test_private_reserved_ranges_and_multiple_addresses_fail(self):
        for ip in ("", None, 1, "0.0.0.0", "127.0.0.1", "192.0.2.1", "2001:db8::1",
                   "192.0.2.1/32", "192.0.2.1,192.0.2.2"):
            with self.subTest(ip=ip), self.assertRaises(ValueError):
                sql.public_ipv4(ip)

    def test_only_specific_driver_denials_count(self):
        message = f"Client with IP address '{SQL_SOURCE}' is not allowed to access the server."
        self.assertNotIsInstance(sql_migration._network_error(message), sql.NetworkDenied)
        self.assertNotIsInstance(sql_migration._network_error("unrelated (40615)"), sql.NetworkDenied)
        self.assertEqual(sql_migration._network_error(message + " (40615)").address, SQL_SOURCE)
        self.assertEqual(sql_migration._network_error("public disabled (47073)").code, 47073)

    def test_sql_permit_is_one_host_and_removed_before_disabling(self):
        arm = SyntheticSql()
        with patch.object(sql, "public_ipv4", side_effect=lambda value: value), patch.object(
                sql, "dba_connection", side_effect=sql.NetworkDenied(40615, SQL_SOURCE)):
            ip = sql.prepare_sources(CONFIG, arm)
            self.assertEqual(ip, SQL_SOURCE)
            sql.allow(CONFIG, arm, ip)
            self.assertEqual(arm.rules[0]["properties"], {"startIpAddress": ip, "endIpAddress": ip})
            self.assertEqual(sql.inspect(CONFIG, arm, ip), "open")
            sql.close(CONFIG, arm, ip)
            sql.close(CONFIG, arm, ip)
            self.assertEqual(arm.changes, ["Enabled", "PUT", "DELETE", "Disabled"])

    def test_unsafe_initial_conditions_block_activation(self):
        for field in ("rules", "auth", "vnets", "tls"):
            arm = SyntheticSql()
            if field == "rules":
                arm.rules.append({})
            if field == "auth":
                arm.properties["administrators"]["azureADOnlyAuthentication"] = False
            if field == "tls":
                arm.properties["minimalTlsVersion"] = "1.0"
            if field == "vnets":
                arm.vnets = [{}]
            with self.subTest(field=field), self.assertRaises(ValueError):
                sql.prepare_sources(CONFIG, arm)
            self.assertFalse(arm.changes)

    def test_foreign_rule_is_preserved_but_public_access_is_stopped_on_recovery(self):
        arm = SyntheticSql()
        arm.properties["publicNetworkAccess"] = "Enabled"
        arm.rules = [{"id": "foreign"}]
        with patch.object(sql, "public_ipv4", side_effect=lambda value: value), self.assertRaises(ValueError):
            sql.close(CONFIG, arm, SQL_SOURCE)
        self.assertEqual(arm.changes, ["Disabled"])
        self.assertEqual(arm.rules, [{"id": "foreign"}])

    def test_rejection_needs_specific_public_access_error_for_each_database(self):
        with patch.object(sql, "dba_connection", side_effect=sql.NetworkDenied(47073)) as connection:
            sql.check_databases(CONFIG, public=True, denied=True)
            self.assertEqual(connection.call_count, 2)
        for error in (sql.NetworkDenied(40615, SQL_SOURCE), ValueError("sign-in error")):
            with patch.object(sql, "dba_connection", side_effect=error), self.assertRaises(ValueError):
                sql.check_databases(CONFIG, public=True, denied=True)

    def test_unrecorded_public_server_cannot_be_used_for_migration(self):
        arm = SyntheticSql()
        arm.properties["publicNetworkAccess"] = "Enabled"
        with patch.object(sql, "read_record", return_value={"status": "new"}), self.assertRaises(ValueError):
            sql.require_open(CONFIG, arm, arm.id)


class SourceTests(unittest.TestCase):
    def test_private_storage_rejects_a_second_or_unapproved_endpoint(self):
        endpoint = {"properties": {"privateLinkServiceConnectionState": {"status": "Approved"},
                                   "privateEndpoint": {"id": "/subscriptions/<SUBSCRIPTION_ID>/resourceGroups/"
                                                       "rg-test-sample-nw/providers/Microsoft.Network/"
                                                       "privateEndpoints/pep-test-sample-ops"}}}
        connections = [endpoint]
        with patch.object(storage, "_owned", return_value={"properties": {"privateEndpointConnections": connections}}):
            storage._verify_endpoint(CONFIG, None)
            connections.append(endpoint)
            with self.assertRaises(ValueError):
                storage._verify_endpoint(CONFIG, None)
            connections.pop()
            endpoint["properties"]["privateLinkServiceConnectionState"]["status"] = "Pending"
            with self.assertRaises(ValueError):
                storage._verify_endpoint(CONFIG, None)

    def test_only_the_current_denied_list_operation_yields_a_source(self):
        nonce = str(uuid5(NAMESPACE_URL, "https://example.invalid/request"))
        workspace = {"properties": {"customerId": str(uuid5(NAMESPACE_URL, "https://example.invalid/workspace"))}}
        with patch.object(storage, "_probe", return_value=(False, nonce)), patch.object(
                storage, "_auth", return_value={}), patch.object(storage, "_owned", return_value=workspace), patch(
                "operations.firewall_ca_shared.AzureHttp") as http, patch.object(
                storage, "public_ipv4", side_effect=lambda value: value), patch.object(storage.time, "sleep"):
            response = lambda rows: (200, {}, json.dumps({"tables": [{"rows": rows}]}).encode())
            request = http.return_value.request
            request.side_effect = [response([]), response([[HTTPS_SOURCE + ":443"]])]
            self.assertEqual(storage.observed_source(CONFIG, None), HTTPS_SOURCE)
            query = json.loads(request.call_args.kwargs["body"])["query"]
            for field in (nonce, "sttestsampleops", "ListBlobs", "403", "CallerIpAddress"):
                self.assertIn(field, query)
            request.side_effect = [response([[HTTPS_SOURCE], [SQL_SOURCE]])]
            with self.assertRaises(ValueError):
                storage.observed_source(CONFIG, None)

    def test_seal_is_scoped_and_survives_a_missing_local_record(self):
        arm = MagicMock()
        identifier = storage.resource_id(CONFIG, "maintenance") + storage.MARKER
        arm.request.return_value = {"statusCode": 200, "body": {"id": identifier, "properties": {
            "publicAccess": "None", "metadata": {"stage": "finalized", "instance": "abc123"}}}}
        self.assertTrue(storage.sealed(CONFIG, arm))
        with self.assertRaises(ValueError):
            storage.sealed({**CONFIG, "services": {"apimInstanceId": "abc124"}}, arm)
        with patch.object(sql, "read_record", return_value={"status": "new"}), self.assertRaises(access.AccessError):
            access.run(SimpleNamespace(config=CONFIG, transport=arm, workspace=None), "open", execute=True)
        self.assertTrue(all(call.args[0] == "GET" for call in arm.request.call_args_list))


class ConstructionFlowTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        workspace = LocalPaths(Path(stack.enter_context(TemporaryDirectory())), "test")
        workspace.ensure()
        self.arm = SyntheticSql()
        self.ctx = OperationContext(workspace.params, CONFIG, {}, workspace, self.arm)
        self.events = []
        self.permits = {}
        self.out = stack.enter_context(redirect_stdout(StringIO()))
        mock = lambda obj, name, **kw: stack.enter_context(patch.object(obj, name, **kw))
        mock(sql, "public_ipv4", side_effect=lambda ip: ip)
        self.probe = mock(sql, "dba_connection", side_effect=sql.NetworkDenied(40615, SQL_SOURCE))
        self.db = mock(sql, "check_databases")
        self.marker = mock(storage, "sealed", return_value=False)
        mock(storage, "seal", side_effect=lambda *a: self.events.append("seal"))
        mock(storage, "verify_store")
        mock(access, "verify_fixed_nsg_after_deployment")
        self.https = mock(storage, "observed_source", return_value=HTTPS_SOURCE)
        mock(storage, "wait_for_access", side_effect=lambda *a, allowed: self.events.append(("access", allowed)))
        mock(access.maintenance_records, "validate_handoff")
        self.save = mock(access.maintenance_records, "prepare_handoff", side_effect=self.handoff)
        mock(access.services, "inspect_service", side_effect=lambda c, t, n, ip: "open" if n in self.permits else "closed")
        mock(access.services, "open_service", side_effect=lambda c, t, n, ip: self.permits.update({n: ip}))
        mock(access.services, "close_service", side_effect=lambda c, t, n, ip: self.permits.pop(n, None))

    def handoff(self, *args):
        self.assertEqual(self.permits["maintenance"], HTTPS_SOURCE)
        self.events.append("save-and-compare")
        return 1

    def record(self):
        return sql.read_record(self.ctx.workspace, CONFIG)

    def test_plan_changes_neither_azure_nor_protected_records(self):
        access.run(self.ctx, "open")
        access.run(self.ctx, "finalize")
        self.assertEqual(self.record()["status"], "new")
        self.assertFalse(self.arm.changes or self.permits or self.events)

    def test_close_is_independent_of_the_completion_marker(self):
        access.run(self.ctx, "open", requested=("sql", "foundry-language"), execute=True)
        self.marker.reset_mock()
        self.marker.side_effect = PermissionError
        access.run(self.ctx, "close")
        self.assertEqual(self.record()["status"], "open")
        self.assertEqual(self.arm.changes, ["Enabled", "PUT"])
        self.assertIn("foundry-language", self.permits)
        access.run(self.ctx, "close", execute=True)
        self.marker.assert_not_called()
        self.assertEqual(self.arm.changes, ["Enabled", "PUT", "DELETE", "Disabled"])
        self.assertFalse(self.permits)
        self.assertEqual(self.record()["status"], "closed")

    def test_redeployment_recovers_only_recorded_access_and_keeps_construction_open(self):
        access.close_for_redeployment(self.ctx)
        self.assertEqual(self.record()["status"], "new")
        access.run(self.ctx, "open", requested=("sql", "audit-blob"), execute=True)
        access.close_for_redeployment(self.ctx)
        self.assertEqual(self.record()["status"], "closed")
        self.assertTrue(self.record()["sqlUsed"])
        self.assertFalse(self.permits or self.events)
        access.close_for_redeployment(self.ctx)
        self.assertEqual(self.arm.changes, ["Enabled", "PUT", "DELETE", "Disabled"])
        access.run(self.ctx, "open", requested=("sql",), execute=True)
        self.assertEqual(self.record()["status"], "open")
        self.assertEqual(self.arm.changes[-2:], ["Enabled", "PUT"])

    def test_redeployment_rejects_an_unrecorded_rule_before_any_change(self):
        access.run(self.ctx, "open", requested=("sql", "audit-blob"), execute=True)
        self.arm.rules.append({"id": self.arm.id + "/firewallRules/foreign", "properties": {}})
        with self.assertRaisesRegex(ValueError, "Unexpected SQL firewall rules"):
            access.close_for_redeployment(self.ctx)
        self.assertEqual(self.arm.changes, ["Enabled", "PUT"])
        self.assertIn("audit-blob", self.permits)
        self.assertEqual(self.record()["status"], "open")

    def test_redeployment_resumes_after_lost_close_receipt_but_never_finalizes(self):
        access.run(self.ctx, "open", requested=("sql",), execute=True)
        with patch.object(access, "_save", side_effect=OSError), self.assertRaises(OSError):
            access.close_for_redeployment(self.ctx)
        self.assertEqual(self.record()["status"], "open")
        access.close_for_redeployment(self.ctx)
        self.assertEqual(self.record()["status"], "closed")
        self.assertEqual(self.arm.changes, ["Enabled", "PUT", "DELETE", "Disabled"])
        for stage in ("opening", "finalizing"):
            access._save(self.ctx, stage)
            with self.assertRaises(access.AccessError):
                access.close_for_redeployment(self.ctx)
        access._save(self.ctx, "finalized")
        access.close_for_redeployment(self.ctx)
        self.assertEqual(self.record()["status"], "finalized")
        self.assertFalse(self.events)

    def test_unverified_storage_does_not_prevent_recovery_and_keeps_the_record(self):
        access.run(self.ctx, "open", requested=("sql", "audit-blob"), execute=True)
        record = self.record()

        def inspect(config, transport, name, address):
            if name == access.services.MAINTENANCE:
                raise TimeoutError
            return "closed"

        with patch.object(access.services, "inspect_service", side_effect=inspect), self.assertRaises(TimeoutError):
            access.run(self.ctx, "close", execute=True)
        self.assertEqual(self.record(), record)
        self.assertFalse(self.permits)
        self.assertEqual(self.arm.changes, ["Enabled", "PUT", "DELETE", "Disabled"])
        access.run(self.ctx, "close", execute=True)
        self.assertEqual(self.record()["status"], "closed")

    def test_failed_finalize_checks_recover_permissions_only_in_execute_mode(self):
        for module, name in ((storage, "sealed"), (access.maintenance_records, "validate_handoff"),
                             (storage, "verify_store"), (access, "verify_fixed_nsg_after_deployment")):
            with self.subTest(check=name):
                access.run(self.ctx, "open", requested=("sql", "audit-blob"), execute=True)
                record = self.record()
                with patch.object(module, name, side_effect=ValueError("preflight")):
                    with self.assertRaisesRegex(ValueError, "preflight"):
                        access.run(self.ctx, "finalize")
                    self.assertEqual(self.record(), record)
                    self.assertEqual(self.arm.properties["publicNetworkAccess"], "Enabled")
                    self.assertIn("audit-blob", self.permits)
                    with self.assertRaisesRegex(ValueError, "preflight"):
                        access.run(self.ctx, "finalize", execute=True)
                self.assertEqual(self.arm.properties["publicNetworkAccess"], "Disabled")
                self.assertFalse(self.arm.rules or self.permits or self.events)
                self.assertEqual(self.record()["status"], "closed")
                self.assertTrue(self.record()["sqlUsed"])
                self.save.assert_not_called()

    def test_completed_handoff_cannot_be_reopened_by_close_or_repeated_finalize(self):
        self.marker.return_value = True
        access.run(self.ctx, "finalize", execute=True)
        record = self.record()
        self.assertEqual(record["status"], "finalized")
        access.run(self.ctx, "close", execute=True)
        access.run(self.ctx, "finalize", execute=True)
        self.assertEqual(self.record(), record)
        self.marker.return_value = False
        with self.assertRaises(access.AccessError):
            access.run(self.ctx, "open", execute=True)
        self.assertFalse(self.arm.changes or self.permits or self.events)
        self.save.assert_not_called()

    def test_initial_open_handoff_cleanup_and_seal(self):
        access.run(self.ctx, "open", requested=("sql", "foundry-language"), execute=True)
        self.assertEqual(self.record()["sources"], {"sql": SQL_SOURCE, "foundry-language": HTTPS_SOURCE})
        self.assertEqual(self.arm.changes, ["Enabled", "PUT"])
        access.run(self.ctx, "finalize", execute=True)
        self.assertEqual(self.events, [("access", True), "save-and-compare", ("access", False), "seal"])
        self.assertEqual(self.arm.changes, ["Enabled", "PUT", "DELETE", "Disabled"])
        self.assertFalse(self.permits)
        self.assertEqual(self.record()["status"], "finalized")
        self.assertNotIn("sources", self.record())
        for ip in (SQL_SOURCE, HTTPS_SOURCE):
            self.assertNotIn(ip, self.out.getvalue())

    def test_failure_before_sql_address_is_known_closes_access(self):
        with patch.object(sql, "dba_connection", side_effect=ValueError("no route")), self.assertRaises(ValueError):
            access.run(self.ctx, "open", execute=True)
        self.assertEqual(self.arm.changes, ["Enabled", "Disabled"])
        self.assertEqual(self.record()["status"], "closed")

    def test_two_proxy_prefixes_allow_both_addresses_and_never_autodetect(self):
        prefixes = ["192.0.2.20/31", "198.51.100.22/31"]
        self.ctx.config = {**CONFIG, "constructionAccess": {"sourceIps": prefixes}}
        access.run(self.ctx, "open", requested=("sql", "foundry-language"), execute=True)
        self.assertEqual(self.permits["foundry-language"], prefixes)
        self.assertEqual([item["properties"] for item in self.arm.rules], [
            {"startIpAddress": "192.0.2.20", "endIpAddress": "192.0.2.21"},
            {"startIpAddress": "198.51.100.22", "endIpAddress": "198.51.100.23"}])
        self.assertEqual(self.record()["sources"]["sql"], prefixes)
        self.arm.rules.reverse()
        access.run(self.ctx, "status")
        self.save.side_effect = lambda *args: self.assertEqual(self.permits["maintenance"], prefixes) or 1
        access.run(self.ctx, "finalize", execute=True)
        self.probe.assert_not_called()
        self.https.assert_not_called()
        self.assertFalse(self.arm.rules or self.permits)
        self.assertEqual(self.record()["status"], "finalized")
        for item in prefixes:
            self.assertNotIn(item, self.out.getvalue())

    def test_partial_sql_activation_is_never_accepted_and_can_be_removed_after_input_changes(self):
        prefixes = ["192.0.2.20/31", "198.51.100.22/31"]
        self.ctx.config = {**CONFIG, "constructionAccess": {"sourceIps": prefixes}}
        access.run(self.ctx, "open", execute=True)
        self.arm.rules.pop()
        self.assertEqual(sql.inspect(CONFIG, self.arm, prefixes), "partial")
        with self.assertRaises(access.AccessError):
            access.run(self.ctx, "status")
        self.ctx.config = CONFIG
        access.run(self.ctx, "close", execute=True)
        self.assertFalse(self.arm.rules)
        self.assertEqual(self.arm.properties["publicNetworkAccess"], "Disabled")

    def test_shared_list_does_not_open_unselected_services(self):
        prefixes = ["198.51.100.22/31", "192.0.2.10"]
        self.ctx.config = {**CONFIG, "constructionAccess": {"sourceIps": prefixes}}
        access.run(self.ctx, "open", requested=("audit-blob",), execute=True)
        self.assertEqual(self.permits, {"audit-blob": prefixes})
        self.assertFalse(self.arm.changes)
        self.probe.assert_not_called()
        self.https.assert_not_called()
        self.assertEqual(self.record()["sources"], {"audit-blob": prefixes})
        access.run(self.ctx, "close", execute=True)

    def test_foundry_limit_is_checked_before_opening_sql_and_only_for_foundry(self):
        prefixes = [f"192.0.2.{i}/31" for i in range(0, 102, 2)]
        self.ctx.config = {**CONFIG, "constructionAccess": {"sourceIps": prefixes}}
        with self.assertRaises(access.AccessError):
            access.run(self.ctx, "open", requested=("sql", "foundry-language"), execute=True)
        self.assertFalse(self.arm.changes or self.permits)
        access.run(self.ctx, "open", execute=True)
        self.assertEqual(len(self.arm.rules), len(prefixes))
        self.assertFalse(self.permits)
        access.run(self.ctx, "close", execute=True)

    def test_migration_checks_common_list_but_close_uses_the_recorded_rules(self):
        self.ctx.config = {**CONFIG, "constructionAccess": {"sourceIps": ["192.0.2.20/31"]}}
        access.run(self.ctx, "open", execute=True)
        with patch.object(sql, "local_paths", return_value=self.ctx.workspace):
            sql.require_open(self.ctx.config, self.arm, self.arm.id)
            self.ctx.config["constructionAccess"]["sourceIps"] = ["192.0.2.22/31"]
            with self.assertRaises(ValueError):
                sql.require_open(self.ctx.config, self.arm, self.arm.id)
        access.run(self.ctx, "close", execute=True)
        self.assertEqual(self.arm.properties["publicNetworkAccess"], "Disabled")
        self.assertFalse(self.arm.rules)

    def test_unconfirmed_handoff_closes_access_without_sealing_and_rechecks_denial(self):
        access.run(self.ctx, "open", execute=True)
        self.save.side_effect = ValueError("network error")
        with self.assertRaises(ValueError):
            access.run(self.ctx, "finalize", execute=True)
        self.assertFalse(self.permits)
        self.assertEqual(self.record()["status"], "closed")
        self.assertNotIn("seal", self.events)
        self.save.side_effect = self.handoff
        self.db.side_effect = ValueError("no rejection yet")
        with self.assertRaises(ValueError):
            access.run(self.ctx, "finalize", execute=True)
        self.assertNotIn("seal", self.events)
        self.assertTrue(self.db.call_args.kwargs["denied"])

    def test_interrupted_close_preserves_state_until_verified(self):
        access.run(self.ctx, "open", requested=("sql", "audit-blob"), execute=True)
        with patch.object(access.services, "close_service", side_effect=TimeoutError), self.assertRaises(access.AccessError):
            access.run(self.ctx, "close", execute=True)
        self.assertEqual(self.arm.properties["publicNetworkAccess"], "Disabled")
        self.assertIn("audit-blob", self.record()["sources"])
        access.run(self.ctx, "close", execute=True)
        self.assertEqual(self.record()["status"], "closed")
