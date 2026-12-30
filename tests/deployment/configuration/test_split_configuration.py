"""paramsと標準configの読込・合成とSchemaを検証する。

各JSONを基準にしたパス解決、オブジェクトの再帰合成、配列の置換、循環参照・多段参照・未知項目の拒否を確認する。
"""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from uuid import UUID
from tests.support.schema_helpers import local_schema_validator, read_schema, schema_path
from tests.support.configuration_fixtures import bind_credential_fixture_id, fixture, profile_options, public_parameters
from tests import REPOSITORY

CORE = REPOSITORY
from deployment.helpers.capacity_profiles import compose_capacity_options
from deployment.helpers.apim_authentication import entra_authentication_settings
from deployment.helpers.configuration import (ConfigurationError, build_bicep_configuration,
                           load_configuration, load_configuration_source,
                           normalize_configuration, PARAMETER_OWNED_PATHS)
from deployment.helpers.foundry_accounts import DOCUMENT_ACCOUNT_KEY, ai_account_location, foundry_account_locations
from deployment.helpers import construction_sql
from deployment.lifecycle import parameters as deployment_parameters


NETWORK_IP_KEYS = ("addressSpaces", "subnetPrefixes")
FIREWALL_IP_KEYS = ("snatPrivateRanges", "idpsPrivateRanges", "bypassTrafficSettings")


def adopt_azure_dns_references(document):
    """公開例の置換必須IDを、実環境から独立した合成登録情報へ置き換える。"""
    dns = fixture()["certificate"]
    for key in ("azureDnsSubscriptionId", "azureDnsManagedIdentityResourceId", "azureDnsValidationZoneResourceId", "azureDnsChallengeAliases"):
        document["certificate"][key] = dns[key]
    document["services"]["apimInstanceId"] = "abc123"
    document["sqlAdministration"]["entraDbaGroupId"] = str(UUID(int=12, version=4))
    providers = document.get("credentialProviders", {})
    if isinstance(providers, dict):
        bind_credential_fixture_id(document)
        providers = document["credentialProviders"]
        providers["graphDelegated"]["clientId"] = "66666666-6666-4666-8666-666666666666"
    else:
        for provider in providers:
            if provider["name"] == "graph-delegated":
                provider["clientId"] = "66666666-6666-4666-8666-666666666666"
                provider["oauthTenantId"] = document["tenantId"]


class SplitConfigurationTests(unittest.TestCase):
    """paramsと標準configの読込・合成とSchemaを検証するためのケースをまとめる。正常系と拒否・失敗系を分け、実機確認と混同しない。"""
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.options = self.root / "defaults" / "config.json"
        self.parameters = self.root / "inputs" / "test.local.json"

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def sources(self, options=None, parameters=None):
        self.write(self.options, options or {})
        raw = copy.deepcopy(parameters or {})
        gateway = raw.setdefault("gateway", {})
        if isinstance(gateway, dict):
            auth = gateway.setdefault("authentication", {})
            if isinstance(auth, dict):
                defaults = public_parameters()["gateway"]["authentication"]
                auth.setdefault("entra", defaults["entra"])
                auth.setdefault("credentialLogin", defaults["credentialLogin"])
        self.write(self.parameters, {"configFile": "../defaults/config.json", **raw})
        return load_configuration_source(self.parameters)

    def standard_parameters(self, profile):
        parameters = public_parameters(profile)
        parameters["configFile"] = str(CORE / "infra/config" / f"{profile}.json")
        return parameters

    def test_nested_parameters_merge_without_erasing_platform_options(self):
        result = self.sources(
            {"services": {"apimSkuName": "Developer", "apimCapacity": 1}},
            {"services": {"publisherName": "Example", "publisherEmail": "owner@example.com"}},
        )
        self.assertEqual(result["services"], {
            "apimSkuName": "Developer", "publisherName": "Example",
            "apimCapacity": 1, "publisherEmail": "owner@example.com",
        })
        self.assertNotIn("configFile", result)

    def test_common_key_is_fixed_and_personal_login_options_belong_to_config(self):
        authentication = {"credentialLogin": {
            "providerNames": ["graph-personal"], "idleTimeoutSeconds": 604800,
            "transactionLifetimeSeconds": 300, "loginCallsPerMinute": 10}}
        result = self.sources({"gateway": {"skuName": "WAF_v2", "authentication": authentication}})
        login = result["gateway"]["authentication"]["credentialLogin"]
        for key, value in authentication["credentialLogin"].items():
            self.assertEqual(login[key], value)
        self.assertEqual(result["gateway"]["authentication"]["subscriptionKeyHeader"], "api-key")
        self.assertEqual(result["gateway"]["skuName"], "WAF_v2")
        with self.assertRaisesRegex(ConfigurationError, "unsupported field"):
            self.sources(parameters={"gateway": {"authentication": authentication}})
        for owner in ("options", "parameters"):
            with self.subTest(owner=owner), self.assertRaisesRegex(ConfigurationError, "retired initial input"):
                self.sources(**{owner: {"gateway": {"authentication": {"subscriptionKeyHeader": "api-key"}}}})

    def test_initial_api_selection_is_fixed(self):
        self.assertEqual(self.sources()["apiDefinitions"], [])
        with self.assertRaisesRegex(ConfigurationError, "retired initial input"):
            self.sources(parameters={"apiDefinitions": []})

    def test_operator_login_grants_cannot_be_supplied_during_deployment(self):
        for owner in ("options", "parameters"):
            with self.subTest(owner=owner), self.assertRaisesRegex(
                ConfigurationError, r"management\.loginAssignments: retired initial input"
            ):
                self.sources(**{owner: {"management": {"loginAssignments": []}}})

    def test_azure_dns_ids_and_provider_tenant_are_preserved(self):
        dns = {key: value for key, value in fixture()["certificate"].items()
               if key in ("azureDnsSubscriptionId", "azureDnsManagedIdentityResourceId", "azureDnsValidationZoneResourceId", "azureDnsChallengeAliases")}
        graph_options = {"displayName": "Synthetic Graph", "pool": {"count": 1, "capacity": 1}}
        result = self.sources(
            {"certificate": {"mode": "dnsPlugin"}, "credentialProviders": {"graphDelegated": graph_options}},
            {"certificate": dns,
             "tenantId": "99999999-9999-4999-8999-999999999999",
             "credentialProviders": {"graphDelegated": {
                 "clientId": "66666666-6666-4666-8666-666666666666"}}},
        )
        # AzureのリソースIDは端末上のファイルパスへ変換しない。
        self.assertEqual(result["certificate"]["azureDnsManagedIdentityResourceId"], dns["azureDnsManagedIdentityResourceId"])
        self.assertEqual(result["certificate"]["azureDnsSubscriptionId"], dns["azureDnsSubscriptionId"])
        self.assertEqual(result["credentialProviders"][0]["oauthTenantId"], result["tenantId"])

    def test_unknown_manifest_metadata_is_rejected(self):
        with self.assertRaisesRegex(ConfigurationError, "unsupported field.*configFiles"):
            self.sources(parameters={"configFiles": []})

    def test_platform_settings_do_not_silently_expand_parameters_surface(self):
        for settings in ({"network": {"operatorPorts": ["22"]}},
                         {"network": {"firewall": {"sku": "Premium"}}},
                         {"services": {"apimSkuName": "Premium"}},
                         {"services": {"unexpectedSetting": "synthetic"}}):
            with self.subTest(settings=settings), self.assertRaises(ConfigurationError):
                self.sources(parameters=settings)

    def test_no_recursive_includes_or_cycles(self):
        for reference in ("../inputs/test.local.json", "other.json"):
            with self.subTest(reference=reference), self.assertRaisesRegex(ConfigurationError, "must not include another"):
                self.sources(options={"configFile": reference})

    def test_self_reference_is_rejected(self):
        with self.assertRaisesRegex(ConfigurationError, "itself"):
            self.sources(parameters={"configFile": "test.local.json"})

    def test_invalid_reference_is_rejected_without_network_or_value_echo(self):
        for reference in (None, [], "", "https://example.com/config.json", "settings.txt", "secret\x00.json"):
            self.write(self.parameters, {"configFile": reference})
            with self.subTest(reference=reference), self.assertRaises(ConfigurationError):
                load_configuration_source(self.parameters)

    def test_missing_file_and_invalid_json_are_actionable_errors(self):
        for path in (self.parameters, self.options):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{invalid-private-content", encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "cannot read a valid JSON") as caught:
                load_configuration_source(path)
            self.assertNotIn("invalid-private-content", str(caught.exception))

    def test_unrecognized_standard_config_fields_fail_before_merge(self):
        with self.assertRaisesRegex(ConfigurationError, "unsupported field.*unknown"):
            self.sources(options={"unknown": "value"})

    def test_public_examples_load_and_normalize_both_modes(self):
        for name in ("prod", "stg", "dev"):
            raw = self.standard_parameters(name)
            self.write(self.parameters, raw)
            with self.subTest(name=name):
                loaded = load_configuration(self.parameters)
                self.assertEqual(loaded["services"]["projectDisplayName"], "egakumi")
                self.assertTrue(loaded["services"]["grantApimFoundryModelsAccess"])
                arm = build_bicep_configuration(loaded)
                self.assertNotIn("configFile", arm)
                self.assertNotIn("$schema", arm)
                self.assertNotIn("pluginArgumentsFile", arm["certificate"])

    def test_project_defaults_use_egakumi_display_name(self):
        raw = load_configuration_source(CORE / "params/dev.example.json")
        raw.pop("constructionAccess")
        raw["subscriptionId"] = "11111111-1111-4111-8111-111111111111"
        raw["tenantId"] = "99999999-9999-4999-8999-999999999999"
        adopt_azure_dns_references(raw)
        raw["services"].pop("projectDisplayName")
        raw["services"].pop("projectDescription")
        normalized = normalize_configuration(raw)
        self.assertEqual(normalized["services"]["projectDisplayName"], "egakumi")
        self.assertEqual(normalized["services"]["projectDescription"],
                         "Shared project for model, agent, and tool capabilities.")

    def test_ip_parameters_merge_with_operational_config_and_fixed_ranges(self):
        result = self.sources({"network": {"firewall": {"sku": "Premium", "idpsMode": "Deny"}}},
                              {"network": {"addressSpaces": ["10.70.0.0/16"]}})
        self.assertEqual(result["network"]["firewall"]["sku"], "Premium")
        self.assertEqual(result["network"]["firewall"]["idpsPrivateRanges"],
                         ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "10.70.0.0/16"])
        self.assertNotIn("dnsServers", result["network"])
        self.assertNotIn("addressSpaces", self.sources(parameters={"network": {}})["network"])

    def test_azure_dns_input_is_rejected_in_both_split_files_even_when_empty(self):
        for owner in ("config", "params"):
            for nested in (False, True):
                for value in ([], ["192.0.2.53"]):
                    network = {"firewall": {"dnsServers": value}} if nested else {"dnsServers": value}
                    with self.subTest(owner=owner, nested=nested, value=value), self.assertRaisesRegex(ConfigurationError, "unsupported field.*(?:dnsServers|firewall)"):
                        self.sources(options={"network": network} if owner == "config" else {}, parameters={"network": network} if owner == "params" else {})

    def test_ip_fields_in_config_are_rejected_even_when_empty_or_overridden_by_params(self):
        # 誤った環境のIPを隠して継承しない。値そのものを例外へ表示しません。
        for keys, nested in ((NETWORK_IP_KEYS, False),):
            for key in keys:
                for value in ([], ["PRIVATE-INPUT-SENTINEL"]):
                    network = {"firewall": {key: value}} if nested else {key: value}
                    with self.subTest(key=key, nested=nested, value=value):
                        with self.assertRaisesRegex(ConfigurationError, "move.*params.network") as caught:
                            self.sources({"network": network}, {"network": network})
                        self.assertNotIn("PRIVATE-INPUT-SENTINEL", str(caught.exception))
        for owner in ("options", "parameters"):
            for key in FIREWALL_IP_KEYS:
                with self.subTest(owner=owner, key=key), self.assertRaisesRegex(ConfigurationError, "retired initial input"):
                    self.sources(**{owner: {"network": {"firewall": {key: []}}}})
            with self.assertRaisesRegex(ConfigurationError, "retired initial input"):
                self.sources(**{owner: {"monitoring": {"auditAllowedIpAddresses": []}}})

    def test_complete_split_configuration_requires_environment_cidrs(self):
        options = profile_options("dev", CORE)
        parameters = json.loads((CORE / "params/dev.example.json").read_text())
        parameters.pop("constructionAccess")
        for key in ("tenantId", "subscriptionId"): parameters[key] = "11111111-1111-4111-8111-111111111111"
        adopt_azure_dns_references(parameters)
        parameters.pop("configFile")
        parameters.pop("capacity")
        for key in ("addressSpaces", "subnetPrefixes"):
            missing = copy.deepcopy(parameters); del missing["network"][key]
            with self.subTest(missing=key):
                merged = self.sources(options, missing)
                with self.assertRaisesRegex(ConfigurationError, "network." + key): normalize_configuration(merged)

    def test_combined_internal_ip_configuration_is_not_subject_to_split_ownership_rules(self):
        internal = {"network": {"addressSpaces": ["10.0.0.0/16"], "firewall": {"snatPrivateRanges": ["10.0.0.0/16"]}},
                    "monitoring": {"auditAllowedIpAddresses": ["198.51.100.1/32"]}}
        self.write(self.parameters, internal)
        self.assertEqual(load_configuration_source(self.parameters), internal)

    def test_fixed_network_fields_are_absent_from_normalized_configuration(self):
        normalized = normalize_configuration(fixture())
        for key in ("clientAddressPrefixes", "certificatePublicProbeEnabled", "operatorAddressPrefixes", "managementAdditionalSecurityRules", "dnsServers", "ntpFqdns", "ntpAddressPrefixes", "apimKeyVaultAccessEnabled"):
            self.assertNotIn(key, normalized["network"])
        self.assertNotIn("dnsServers", normalized["network"]["firewall"])
        self.assertEqual(normalized["monitoring"]["auditAllowedIpAddresses"], [])

    def test_appgw_rule_inputs_are_rejected_in_split_files_even_with_fixed_values(self):
        options = profile_options("dev", CORE)
        # この合成configには標準プロファイル指定がなく、本文監査にはLockedが必要です。
        options["monitoring"]["auditImmutabilityMode"] = "Locked"
        options["services"].pop("modelDeployments")
        parameters = json.loads((CORE / "params/dev.example.json").read_text())
        parameters.pop("constructionAccess")
        parameters.pop("configFile")
        parameters.pop("capacity")
        for key in ("tenantId", "subscriptionId"):
            parameters[key] = fixture()[key]
        adopt_azure_dns_references(parameters)
        self.sources(options, parameters)
        loaded = load_configuration(self.parameters)
        for output in (loaded, build_bicep_configuration(loaded)):
            for key in ("clientAddressPrefixes", "certificatePublicProbeEnabled"):
                self.assertNotIn(key, output["network"])
        cases = (
            {"clientAddressPrefixes": ["0.0.0.0/0"]},
            {"clientAddressPrefixes": ["203.0.113.10/32", "198.51.100.0/24"]},
            {"clientAddressPrefixes": []},
            {"clientAddressPrefixes": "PRIVATE-INPUT-SENTINEL"},
            {"certificatePublicProbeEnabled": True},
            {"certificatePublicProbeEnabled": False},
            {"certificatePublicProbeEnabled": None},
            {"clientAddressPrefixes": ["0.0.0.0/0"],
             "certificatePublicProbeEnabled": True},
        )
        for owner in ("params", "config"):
            for settings in cases:
                selected_options = copy.deepcopy(options)
                selected_parameters = copy.deepcopy(parameters)
                target = selected_parameters if owner == "params" else selected_options
                target["network"].update(settings)
                self.write(self.options, selected_options)
                self.write(self.parameters, {
                    "configFile": "../defaults/config.json", **selected_parameters,
                })
                with self.subTest(owner=owner, settings=settings):
                    with self.assertRaisesRegex(ConfigurationError,
                                                r"network.*unsupported field") as caught:
                        load_configuration(self.parameters)
                    for key in settings:
                        self.assertIn(key, str(caught.exception))
                    self.assertNotIn("PRIVATE-INPUT-SENTINEL", str(caught.exception))

    def test_public_environment_cidrs_stay_in_params_and_fixed_ranges_are_absent(self):
        for name in ("prod", "stg", "dev"):
            parameters = json.loads((CORE / "params" / (name + ".example.json")).read_text())
            options = profile_options(name, CORE)
            with self.subTest(sample=name):
                self.assertLessEqual(set(NETWORK_IP_KEYS), parameters["network"].keys())
                self.assertNotIn("firewall", parameters["network"])
                self.assertNotIn("auditAllowedIpAddresses", parameters["monitoring"])
                self.assertFalse(set(NETWORK_IP_KEYS) & set(options["network"]))
                self.assertNotIn("dnsServers", options["network"])
                self.assertNotIn("dnsServers", parameters["network"])
                self.assertFalse(set(FIREWALL_IP_KEYS) & set(options["network"]["firewall"]))
                self.assertNotIn("dnsServers", options["network"]["firewall"])
                self.assertNotIn("auditAllowedIpAddresses", options["monitoring"])
                self.assertEqual(options["network"]["firewall"]["sku"], "Premium")
                self.assertEqual(options["network"]["firewall"]["idpsMode"], "Deny")
                self.assertNotIn("operatorPorts", options["network"])
                for key in ("clientAddressPrefixes", "certificatePublicProbeEnabled"):
                    self.assertNotIn(key, options["network"])
                    self.assertNotIn(key, parameters["network"])

    def test_every_environment_field_is_rejected_in_config_even_if_parameters_override_it(self):
        for path in PARAMETER_OWNED_PATHS:
            portal_section = path == ("portal",)
            region_section = path == ("foundryLocations",)
            if portal_section:
                values = ({}, {"publicHostName": "portal.ENTERPRISE-VALUE-SENTINEL.example.com"})
            elif region_section:
                values = ({}, {"foundryAudio": "ENTERPRISE-VALUE-SENTINEL"})
            else:
                values = ([], "ENTERPRISE-VALUE-SENTINEL")
            for value in values:
                options, parameters = {}, {}
                for target in (options, parameters):
                    for key in path[:-1]:
                        target = target.setdefault(key, {})
                    target[path[-1]] = copy.deepcopy(value)
                if portal_section:
                    # Portal の配置制約を検査する前に、params の型で拒否されないようにします。
                    parameters["portal"] = {"publicHostName": "portal.example.com"}
                if path == ("codex",):
                    # paramsを有効なオブジェクトにしてconfig側の配置制約まで到達させます。
                    parameters["codex"] = {"clientId": fixture()["subscriptionId"]}
                if path == ("sqlAdministration",):
                    parameters["sqlAdministration"] = public_parameters()["sqlAdministration"]
                if path == ("constructionAccess",):
                    parameters["constructionAccess"] = {}
                if region_section:
                    parameters["foundryLocations"] = public_parameters()["foundryLocations"]
                with self.subTest(path=".".join(path), empty=not value):
                    with self.assertRaisesRegex(ConfigurationError, r"move.*params\.") as caught:
                        self.sources(options, parameters)
                    self.assertNotIn("ENTERPRISE-VALUE-SENTINEL", str(caught.exception))

    def test_nested_params_expose_only_environment_fields_and_not_platform_options(self):
        for settings in ({"gateway": {"authentication": {"entra": {"userLimits": {"enabled": False}}}}},
                         {"certificate": {"renewBeforeDays": 10}},
                         {"monitoring": {"enableLogAlerts": True}}):
            with self.subTest(settings=settings), self.assertRaises(ConfigurationError):
                self.sources(parameters=settings)

    def test_params_cannot_select_grpc_switch_or_ports_even_with_fixed_values(self):
        for key, values in (("enabled", (True, False)),
                            ("publicPort", (8443, 9443)),
                            ("backendPort", (443, 8443))):
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ConfigurationError, r"gateway.*unsupported field.*grpc"):
                    self.sources(parameters={"gateway": {"grpc": {key: value}}})

    def test_environment_regions_do_not_silently_fall_back_to_another_region(self):
        raw = load_configuration_source(CORE / "params/dev.example.json")
        raw.pop("constructionAccess")
        for key in ("subscriptionId", "tenantId"):
            raw[key] = "11111111-1111-4111-8111-111111111111"
        adopt_azure_dns_references(raw)
        for key in ("location", "documentIntelligenceLocation", "foundryLocations"):
            missing = copy.deepcopy(raw)
            del missing[key]
            with self.subTest(missing=key), self.assertRaisesRegex(ConfigurationError, key):
                normalize_configuration(missing)

    def test_foundry_account_regions_are_explicit_and_independent_of_document_intelligence(self):
        parameters = self.standard_parameters("dev")
        parameters["location"] = "japaneast"
        parameters["documentIntelligenceLocation"] = "centralus"
        selected = {
            "foundryLanguage": "japaneast", "foundryAudio": "eastus2",
            "foundryCreative": "westus3", "foundryWorkflow": "japanwest",
        }
        self.write(self.parameters, {**parameters, "foundryLocations": selected})
        config = load_configuration(self.parameters)

        self.assertEqual(foundry_account_locations(config), selected)
        self.assertEqual(config["location"], "japaneast")
        self.assertEqual(ai_account_location(config, DOCUMENT_ACCOUNT_KEY), "centralus")
        self.assertEqual(build_bicep_configuration(config)["foundryLocations"], selected)

    def test_invalid_foundry_account_regions_are_rejected_before_deployment(self):
        parameters = self.standard_parameters("dev")
        selected = parameters["foundryLocations"]
        invalid_locations = [
            None, [], {}, {**selected, "documentIntelligence": "japaneast"},
            {**selected, "foundryAudio": "East US 2"}, {**selected, "foundryCreative": ""},
            {**selected, "foundryWorkflow": 2},
            *({key: region for key, region in selected.items() if key != missing} for missing in selected),
        ]
        for invalid in invalid_locations:
            with self.subTest(foundryLocations=invalid):
                self.write(self.parameters, {**parameters, "foundryLocations": invalid})
                with self.assertRaisesRegex(ConfigurationError, "foundryLocations"):
                    load_configuration(self.parameters)

    def test_each_capacity_profile_has_its_own_standard_entrypoint(self):
        for profile in ("prod", "stg", "dev"):
            path = CORE / "infra/config" / f"{profile}.json"
            raw = json.loads(path.read_text())
            self.assertEqual(raw.pop("capacityProfile"), profile)
            with self.subTest(profile=profile), self.assertRaisesRegex(ValueError, "must declare its capacityProfile"):
                compose_capacity_options(path, raw)

    def test_standard_staging_and_production_use_the_same_entra_contract(self):
        for profile in ("stg", "prod"):
            with self.subTest(profile=profile):
                parameters = self.standard_parameters(profile)
                portal_client_id = str(UUID(int=123, version=4))
                parameters["portal"]["authentication"] = {"clientId": portal_client_id}
                self.write(self.parameters, parameters)

                config = load_configuration(self.parameters)
                gateway = entra_authentication_settings(config)

                self.assertEqual(config["capacityProfile"], profile)
                self.assertTrue(gateway["enabled"])
                self.assertEqual(gateway["requiredScope"], "Gateway.Invoke")
                self.assertEqual(gateway["tenantId"], config["tenantId"])
                self.assertEqual(config["portal"]["authentication"], {"clientId": portal_client_id})

    def test_standard_capacity_rejects_missing_values_instead_of_falling_back(self):
        paths = (
            ("capacity",),
            ("capacity", "applicationGateway"),
            ("capacity", "applicationGateway", "maxInstances"),
            ("capacity", "apim", "units"),
            ("capacity", "credentialBroker", "minReplicas"),
            ("capacity", "brokerSql", "maxDataGiB"),
        )
        for path in paths:
            parameters = self.standard_parameters("prod")
            target = parameters
            for part in path[:-1]:
                target = target[part]
            del target[path[-1]]
            self.write(self.parameters, parameters)
            with self.subTest(path=path), self.assertRaisesRegex(ConfigurationError, "capacity"):
                load_configuration(self.parameters)

    def test_short_audit_tiering_requires_an_archive_compatible_storage_sku(self):
        self.write(self.parameters, self.standard_parameters("stg"))
        raw = load_configuration_source(self.parameters)
        raw["monitoring"]["auditStorageSku"] = "Standard_ZRS"

        with self.assertRaisesRegex(ConfigurationError, r"monitoring\.auditStorageSku.*Archive tier"):
            normalize_configuration(raw)

    def test_standard_nonproduction_audit_never_requests_a_locked_policy(self):
        for profile in ("stg", "dev"):
            with self.subTest(profile=profile):
                self.write(self.parameters, self.standard_parameters(profile))
                raw = load_configuration_source(self.parameters)
                self.assertEqual(normalize_configuration(raw)["monitoring"]["auditImmutabilityMode"], "Unlocked")
                raw["monitoring"]["auditImmutabilityMode"] = "Locked"
                with self.assertRaisesRegex(ConfigurationError, r"monitoring\.auditImmutabilityMode.*cannot use Locked"):
                    normalize_configuration(raw)

    def test_standard_capacity_rejects_unsupported_sizing_and_unowned_settings(self):
        invalid = (
            ("prod", ("applicationGateway", "minInstances"), 31),
            ("prod", ("applicationGateway", "maxInstances"), 126),
            ("prod", ("apim", "units"), 1),
            ("dev", ("apim", "units"), 2),
            ("stg", ("apim", "units"), True),
            ("prod", ("apim", "skuName"), "Developer"),
            ("prod", ("credentialBroker", "maxReplicas"), 4),
            ("prod", ("brokerSql", "vCores"), 3),
            ("prod", ("brokerSql", "maxDataGiB"), 1025),
            ("prod", ("foundry",), {"gpt-6.1-sol": 9}),
        )
        for profile, path, value in invalid:
            parameters = self.standard_parameters(profile)
            target = parameters["capacity"]
            for part in path[:-1]:
                target = target[part]
            target[path[-1]] = value
            self.write(self.parameters, parameters)
            with self.subTest(profile=profile, path=path), self.assertRaisesRegex(ConfigurationError, "capacity"):
                load_configuration(self.parameters)

    def test_standard_capacity_requires_the_designed_subnet_sizes(self):
        parameters = self.standard_parameters("prod")
        parameters["capacity"]["applicationGateway"]["maxInstances"] = 125
        parameters["capacity"]["apim"]["units"] = 12
        for subnet, smaller in (("agw", "10.40.0.0/25"), ("apim", "10.40.2.64/28")):
            selected = copy.deepcopy(parameters)
            selected["network"]["subnetPrefixes"][subnet] = smaller
            self.write(self.parameters, selected)
            with self.subTest(subnet=subnet), self.assertRaisesRegex(ConfigurationError, r"network\.subnetPrefixes\." + subnet):
                load_configuration(self.parameters)


class SplitSchemaTests(unittest.TestCase):
    """paramsと標準configの読込・合成とSchemaを検証するためのケースをまとめる。正常系と拒否・失敗系を分け、実機確認と混同しない。"""

    def test_all_input_schemas_reject_appgw_rule_settings_including_fixed_values(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is available in the integration venv")
        for name in ("params", "options", "configuration"):
            schema = read_schema(name)
            if name == "params":
                document = json.loads((CORE / "params/dev.example.json").read_text())
                for key in ("subscriptionId", "tenantId"):
                    document[key] = fixture()[key]
                adopt_azure_dns_references(document)
            elif name == "options":
                document = profile_options("dev", CORE)
            else:
                document = fixture()
            validator = local_schema_validator(schema)
            validator.validate(document)
            for key in ("clientAddressPrefixes", "certificatePublicProbeEnabled"):
                self.assertNotIn(key, schema["properties"]["network"]["properties"])
                self.assertNotIn(key, document["network"])
            for settings in (
                {"clientAddressPrefixes": ["0.0.0.0/0"]},
                {"clientAddressPrefixes": ["203.0.113.10/32", "198.51.100.0/24"]},
                {"clientAddressPrefixes": ["203.0.113.10"]},
                {"clientAddressPrefixes": []},
                {"clientAddressPrefixes": None},
                {"clientAddressPrefixes": "synthetic"},
                {"certificatePublicProbeEnabled": True},
                {"certificatePublicProbeEnabled": False},
                {"certificatePublicProbeEnabled": None},
                {"certificatePublicProbeEnabled": []},
                {"certificatePublicProbeEnabled": "synthetic"},
                {"clientAddressPrefixes": ["0.0.0.0/0"],
                 "certificatePublicProbeEnabled": True},
            ):
                selected = copy.deepcopy(document)
                selected["network"].update(settings)
                with self.subTest(schema=name, settings=settings):
                    self.assertFalse(validator.is_valid(selected))

    def test_schema_editor_defaults_match_the_files_that_use_them(self):
        # エディターが挿入するschema既定値も、JSON利用元から新配置へ解決します。
        for name, example_paths in (
            ("params", ("params/prod.example.json", "params/stg.example.json", "params/dev.example.json")),
            ("options", ("infra/config/prod.json", "infra/config/stg.json", "infra/config/dev.json")),
        ):
            default = read_schema(name)["properties"]["$schema"]["default"]
            for relative in example_paths:
                document_path = CORE / relative
                document = json.loads(document_path.read_text(encoding="utf-8"))
                with self.subTest(document=relative):
                    self.assertEqual(schema_path(name).parent, document_path.parent)
                    for reference in (default, document["$schema"]):
                        self.assertEqual((document_path.parent / reference).resolve(), schema_path(name))
        combined = read_schema("configuration")
        # 合成出力先はCLIで変更できるため、不正確な固定相対パスを勧めません。
        self.assertNotIn("default", combined["properties"]["$schema"])

    def test_schemas_do_not_accept_apim_resource_name_overrides(self):
        """サービス設定は既知の公開フィールドだけを受け付ける。"""
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is available in the integration venv")
        for name in ("options", "configuration"):
            schema = read_schema(name)
            service = schema["properties"]["services"]
            self.assertFalse(service.get("additionalProperties", True))
            validator = jsonschema.Draft202012Validator(service)
            self.assertFalse(validator.is_valid({"unexpectedSetting": "synthetic"}))

    def test_samples_and_merged_configs_match_their_separate_schemas(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is available in the integration venv")
        for name in ("prod", "stg", "dev"):
            for kind in ("params", "config"):
                path = CORE / (f"params/{name}.example.json" if kind == "params" else f"infra/config/{name}.json")
                value = json.loads(path.read_text())
                if kind == "params":
                    for key in ("subscriptionId", "tenantId"):
                        value[key] = "11111111-1111-4111-8111-111111111111"
                    adopt_azure_dns_references(value)
                schema = json.loads((path.parent / value["$schema"]).read_text())
                with self.subTest(name=name, kind=kind):
                    jsonschema.Draft202012Validator.check_schema(schema)
                    local_schema_validator(schema).validate(value)
            merged = load_configuration_source(CORE / f"params/{name}.example.json")
            for key in ("subscriptionId", "tenantId"):
                merged[key] = "11111111-1111-4111-8111-111111111111"
            adopt_azure_dns_references(merged)
            schema = json.loads((CORE / "infra/config/configuration.schema.json").read_text())
            with self.subTest(name=name, kind="merged"):
                local_schema_validator(schema).validate(merged)

    def test_common_construction_sources_do_not_enter_deployment_parameters(self):
        # 文書用範囲を公開アドレスとして受け入れるのは、この合成試験のスタブ内だけ。
        sources = ["192.0.2.1", "192.0.2.8/31", "192.0.2.16/32", "198.51.100.0/26", "198.51.100.64/26"]
        for selected in (None, {}, {"sourceIps": sources}):
            with self.subTest(selected=selected), mock.patch.object(
                    construction_sql, "public_sources", side_effect=list) as check:
                params = public_parameters()
                if selected is not None:
                    params["constructionAccess"] = selected
                params["configFile"] = str(CORE / "infra/config/dev.json")
                with tempfile.TemporaryDirectory() as folder:
                    path = Path(folder) / "synthetic.json"
                    path.write_text(json.dumps(params), encoding="utf-8")
                    config = load_configuration(path, foundation_only=True)
                self.assertEqual(config["constructionAccess"], selected or {})
                self.assertEqual(check.call_args_list, [mock.call(sources)] if selected else [])
                for generated in (build_bicep_configuration(config), deployment_parameters(config, "core")):
                    text = json.dumps(generated)
                    self.assertNotIn("constructionAccess", text)
                    for entry in sources:
                        self.assertNotIn(entry, text)
                self.assertEqual(config["constructionAccess"], selected or {})

    def test_construction_sources_reject_invalid_addresses_without_echoing_input(self):
        raw = fixture()
        for settings in (None, [], {"other": []}):
            with self.subTest(settings=settings), self.assertRaisesRegex(ConfigurationError, "constructionAccess"):
                normalize_configuration({**raw, "constructionAccess": settings})
        for invalid in (None, [], "192.0.2.1", ["192.0.2.1"], ["2001:db8::1"], ["192.0.2.1/24"],
                        ["192.0.2.0/25", "192.0.2.1"], ["192.0.2.1", "192.0.2.1"],
                        [f"192.0.2.{i}" for i in range(101)]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                    ConfigurationError, r"constructionAccess\.sourceIps") as caught:
                normalize_configuration({**raw, "constructionAccess": {"sourceIps": invalid}})
            self.assertNotIn("192.0.2.", str(caught.exception))
            self.assertNotIn("2001:db8", str(caught.exception))

    def test_construction_source_schemas_check_shape_count_and_duplicates(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is available in the integration venv")
        for name in ("params", "configuration"):
            sample = (public_parameters() if name == "params"
                      else load_configuration_source(CORE / "params/dev.example.json"))
            source = public_parameters()
            for key in ("tenantId", "subscriptionId"):
                sample[key] = source[key]
            adopt_azure_dns_references(sample)
            validator = local_schema_validator(read_schema(name))
            hundred = [f"192.0.2.{i}" for i in range(100)]
            for valid in (["192.0.2.1"], hundred, ["192.0.2.0/25", "192.0.2.128/31", "192.0.2.130/32"]):
                with self.subTest(schema=name, count=len(valid)):
                    sample["constructionAccess"] = {"sourceIps": valid}
                    validator.validate(sample)
            with self.subTest(schema=name), self.assertRaises(jsonschema.ValidationError):
                validator.validate({**sample, "constructionAccess": {"other": hundred}})
            for invalid in ([], hundred + ["192.0.2.100"], ["192.0.2.1", "192.0.2.1"],
                            ["192.0.2.0/33"], ["192.0.2.0/0"], ["192.0.2.256"], ["2001:db8::1"]):
                with self.subTest(schema=name, invalid=invalid), self.assertRaises(jsonschema.ValidationError):
                    sample["constructionAccess"]["sourceIps"] = invalid
                    validator.validate(sample)

    def test_monitoring_recipients_match_in_both_input_schemas(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is available in the integration venv")
        addresses = [f"operator-{index}@example.com" for index in range(49)]
        addresses.append("a" * 52 + "@example.com")
        for name in ("params", "configuration"):
            sample = (json.loads((CORE / "params/dev.example.json").read_text()) if name == "params"
                      else load_configuration_source(CORE / "params/dev.example.json"))
            for key in ("subscriptionId", "tenantId"):
                sample[key] = "11111111-1111-4111-8111-111111111111"
            adopt_azure_dns_references(sample)
            validator = local_schema_validator(read_schema(name))
            sample["monitoring"]["operatorEmailAddresses"] = addresses
            with self.subTest(name=name):
                validator.validate(sample)
            for invalid in ([], addresses + ["*****************"], ["a" + addresses[-1]],
                            ["****************", "****************"], ["ops"]):
                with self.subTest(name=name, invalid=invalid), self.assertRaises(jsonschema.ValidationError):
                    sample["monitoring"]["operatorEmailAddresses"] = invalid
                    validator.validate(sample)

    def test_environment_and_product_name_lengths_match_across_input_schemas(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is available in the integration venv")
        for path in ("params/params.schema.json", "infra/config/configuration.schema.json"):
            properties = json.loads((CORE / path).read_text())["properties"]
            for field, limit in (("environmentName", 4), ("productName", 12)):
                with self.subTest(schema=path, field=field):
                    validator = jsonschema.Draft202012Validator(properties[field])
                    self.assertTrue(validator.is_valid("a" * limit))
                    self.assertFalse(validator.is_valid("a" * (limit + 1)))

    def test_params_network_cidrs_are_required_and_firewall_inputs_are_removed(self):
        try: import jsonschema
        except ImportError: self.skipTest("jsonschema is available in the integration venv")
        schema = json.loads((CORE / "params/params.schema.json").read_text())
        sample = json.loads((CORE / "params/dev.example.json").read_text())
        for key in ("tenantId", "subscriptionId"): sample[key] = "11111111-1111-4111-8111-111111111111"
        adopt_azure_dns_references(sample)
        for key in ("network", "addressSpaces", "subnetPrefixes"):
            invalid = copy.deepcopy(sample)
            if key == "network": del invalid[key]
            else: del invalid["network"][key]
            with self.subTest(missing=key), self.assertRaises(jsonschema.ValidationError): local_schema_validator(schema).validate(invalid)
        self.assertNotIn("firewall", schema["properties"]["network"]["properties"])
        for value in ({}, {"sku": "Premium"}, {"idpsPrivateRanges": []}, {"bypassTrafficSettings": []}):
            invalid = copy.deepcopy(sample)
            invalid["network"]["firewall"] = value
            with self.subTest(firewall=value), self.assertRaises(jsonschema.ValidationError):
                local_schema_validator(schema).validate(invalid)

    def test_options_schema_rejects_every_enterprise_owned_field_including_empty_values(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is available in the integration venv")
        schema = json.loads((CORE / "infra/config/options.schema.json").read_text())
        validator = jsonschema.Draft202012Validator(schema)
        for path in PARAMETER_OWNED_PATHS:
            for empty in ([], {}, ""):
                document = {}
                target = document
                for key in path[:-1]:
                    target = target.setdefault(key, {})
                target[path[-1]] = empty
                with self.subTest(path=".".join(path), empty=empty):
                    self.assertFalse(validator.is_valid(document))

    def test_parameters_schema_requires_explicit_deployment_regions(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is available in the integration venv")
        schema = json.loads((CORE / "params/params.schema.json").read_text())
        sample = json.loads((CORE / "params/dev.example.json").read_text())
        for key in ("tenantId", "subscriptionId"):
            sample[key] = "11111111-1111-4111-8111-111111111111"
        adopt_azure_dns_references(sample)
        for region in ("location", "documentIntelligenceLocation", "foundryLocations"):
            missing = copy.deepcopy(sample)
            del missing[region]
            with self.subTest(region=region), self.assertRaises(jsonschema.ValidationError):
                local_schema_validator(schema).validate(missing)

    def test_parameters_schema_requires_all_four_foundry_regions(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is available in the integration venv")
        validator = local_schema_validator(read_schema("params"))
        sample = public_parameters()
        validator.validate(sample)
        selected = sample["foundryLocations"]
        for invalid in ({}, {"foundryLanguage": "japaneast", "foundryAudio": "eastus2"},
                        {**selected, "documentIntelligence": "japaneast"}, {**selected, "foundryCreative": "East US 2"},
                        {**selected, "foundryWorkflow": None}):
            with self.subTest(foundryLocations=invalid), self.assertRaises(jsonschema.ValidationError):
                validator.validate({**sample, "foundryLocations": invalid})

    def test_options_schema_rejects_ip_fields_and_merged_schema_keeps_sku_conditions(self):
        try: import jsonschema
        except ImportError: self.skipTest("jsonschema is available in the integration venv")
        options = json.loads((CORE / "infra/config/options.schema.json").read_text())
        for key in NETWORK_IP_KEYS:
            with self.subTest(network=key), self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate({"network": {key: []}}, options)
        for key in FIREWALL_IP_KEYS:
            with self.subTest(firewall=key), self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate({"network": {"firewall": {key: []}}}, options)
        with self.assertRaises(jsonschema.ValidationError): jsonschema.validate({"monitoring": {"auditAllowedIpAddresses": []}}, options)
        internal = json.loads((CORE / "infra/config/configuration.schema.json").read_text())
        firewall = internal["properties"]["network"]["properties"]["firewall"]
        for key, nonempty in (("bypassTrafficSettings", [{}]), ("idpsPrivateRanges", ["10.0.0.0/8"]), ("signatureOverrides", [{}])):
            with self.subTest(key=key):
                jsonschema.validate({"sku": "Premium", "idpsMode": "Alert", key: nonempty}, firewall)
                with self.assertRaises(jsonschema.ValidationError): jsonschema.validate({"sku": "Standard", "idpsMode": "Off", key: nonempty}, firewall)


if __name__ == "__main__":
    unittest.main()
