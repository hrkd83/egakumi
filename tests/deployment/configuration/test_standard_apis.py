"""標準APIの自動展開と、環境設定・明示APIを保持する境界を確認する。"""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests.support.configuration_fixtures import credential_login_fixture, profile_options
from tests.support.configuration_fixtures import CORE, api_fixture, fixture
from deployment.helpers import configuration
from deployment.helpers.foundry_accounts import DOCUMENT_ACCOUNT_KEY, ai_account_endpoint, ai_account_ids, ai_account_location, ai_account_names, foundry_account_ids
from deployment.helpers.foundry_receipt import publication_inventory, read_foundry_receipt
from deployment.helpers.paths import local_paths
from deployment.helpers.private_permissions import protect_new_path
from catalog import standard_apis


def standard_fixture(*, product_name=None):
    """公開例と合成した架空環境を使い、実在環境や秘密をテストへ持ち込まない。"""
    raw = fixture()
    if product_name is not None:
        raw["productName"] = product_name
    network_example = json.loads((CORE / "params/prod.example.json").read_text(encoding="utf-8"))["network"]
    options = profile_options("dev", CORE)
    raw["capacityProfile"] = "dev"
    for key in ("relay", "index"):
        raw["network"]["subnetPrefixes"][key] = network_example["subnetPrefixes"][key]
    raw["monitoring"].update({key: options["monitoring"][key] for key in ("auditImmutabilityMode", "auditRetentionDays")})
    raw["services"]["modelDeployments"] = options["services"]["modelDeployments"]
    raw["credentialProviders"] = [{
        "name": "graph-delegated", "displayName": "Fixture delegated Graph",
        "identityProvider": "aad", "clientId": "44444444-4444-4444-8444-444444444444",
        "oauthTenantId": raw["tenantId"],
        "resourceUri": "https://graph.microsoft.com",
        "connectionNames": [], "identityEndpoint": "https://graph.microsoft.com/v1.0/me",
        "identityIdProperty": "id", "pool": {"count": 12, "capacity": 8000},
    }]
    raw["gateway"]["authentication"]["credentialLogin"] = credential_login_fixture("graph-delegated")
    base = configuration.normalize_configuration(raw)
    ai_names = ai_account_names(base["resourceStem"])
    ai_ids = ai_account_ids(base)
    state = {key: copy.deepcopy(base[key]) for key in ("subscriptionId", "tenantId", "resourceStem", "resourceGroupNames")}
    state["serviceLocations"] = {key: ai_account_location(base, key) for key in ai_ids}
    state.update(foundryModels=[
        {**model, "modelVersion": "1", "skuName": "GlobalStandard", "quotaUsageName": "Fixture." + model["name"], "capacity": 1}
        for model in base["services"]["modelDeployments"]
    ], skippedFoundryModels=[], serviceResourceIds=ai_ids.copy(), outputs={
        "resourceGroups": copy.deepcopy(base["resourceGroupNames"]),
        "names": ai_names, "services": ai_ids,
        "endpoints": {**{key: ai_account_endpoint(key, name) for key, name in ai_names.items()},
                      "public": "https://" + base["gateway"]["publicHostName"]},
    })
    return raw, state


class StandardApiTests(unittest.TestCase):
    def setUp(self):
        self.raw, self.state = standard_fixture()

    def test_empty_array_resolves_all_finalized_apis_and_operations(self):
        result = standard_apis.resolve_publication_configuration(self.raw, self.state)
        self.assertEqual({api["name"] for api in result["apiDefinitions"]}, standard_apis.STANDARD_API_NAMES)
        self.assertNotRegex(json.dumps(result["apiDefinitions"]), r"__[A-Z][A-Z0-9_]+__")

    def test_input_objects_and_model_configuration_remain_unchanged(self):
        before = copy.deepcopy((self.raw, self.state))
        result = standard_apis.resolve_publication_configuration(self.raw, self.state)
        expected = configuration.normalize_configuration(self.raw)
        expected["services"]["modelDeployments"] = self.state["foundryModels"]
        self.assertEqual((self.raw, self.state), before)
        for key in ("services", "credentialProviders", "gateway", "network", "certificate", "management", "monitoring"):
            self.assertEqual(result[key], expected[key], key)
        self.assertFalse(result["publishApis"])

    def test_separate_foundry_receipt_takes_precedence_and_preserves_legacy_fallback(self):
        config = configuration.normalize_configuration(self.raw)
        accounts = foundry_account_ids(config)
        self.state["capacityProfile"] = config["capacityProfile"]
        admitted = "gpt-6.1-sol"
        reasons = {"text-embedding-3-small": "quota-unverified", "gpt-realtime-2.1-mini": "insufficient-deployment-capacity"}
        receipt = {**{key: config[key] for key in ("subscriptionId", "tenantId", "resourceStem", "capacityProfile", "foundryLocations")},
                   "status": "deployed", "serviceResourceIds": accounts,
                   "foundryModels": [model for model in self.state["foundryModels"] if model["name"] == admitted],
                   "skippedFoundryModels": [
                       {"name": model["name"], "reason": reasons.get(model["name"], "configured-sku-not-listed")}
                       for model in self.state["foundryModels"] if model["name"] != admitted
                   ]}
        original = copy.deepcopy(self.state)
        with tempfile.TemporaryDirectory() as directory, mock.patch("deployment.helpers.private_permissions._windows_owner_acl"):
            runtime = local_paths(config, Path(directory).resolve())
            runtime.ensure()
            path = runtime.state / "foundry-deployment.json"
            self.assertIsNone(read_foundry_receipt(runtime))
            legacy = standard_apis.resolve_publication_configuration(self.raw, self.state, foundry_receipt=None)
            self.assertEqual(legacy["services"]["modelDeployments"], original["foundryModels"])

            path.touch()
            protect_new_path(path)
            path.write_text(json.dumps(receipt), encoding="utf-8")
            resolved = standard_apis.resolve_publication_configuration(
                self.raw, self.state, foundry_receipt=read_foundry_receipt(runtime))
            self.assertEqual(resolved["services"]["modelDeployments"], receipt["foundryModels"])
            apis = {api["name"]: api for api in resolved["apiDefinitions"]}
            responses = apis["openai-inference-v1"]["authorization"]["operationConstraints"]["responses-create"]
            self.assertEqual(responses["allowedModels"], [admitted])
            self.assertNotIn("openai-embeddings-v1", apis)
            self.assertNotIn("openai-realtime-ws-v1", apis)
            self.assertIn("graph-profile-v1", apis)
            self.assertEqual(self.state, original)

            path.write_text("null", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "malformed"):
                read_foundry_receipt(runtime)
            if os.name != "nt":
                path.chmod(0o644)
                with self.assertRaisesRegex(ValueError, "could not be read"):
                    read_foundry_receipt(runtime)

    def test_separate_foundry_receipt_rejects_unverified_inventory(self):
        config = configuration.normalize_configuration(self.raw)
        accounts = foundry_account_ids(config)
        self.state["capacityProfile"] = config["capacityProfile"]
        receipt = {**{key: config[key] for key in ("subscriptionId", "tenantId", "resourceStem", "capacityProfile", "foundryLocations")},
                   "status": "deployed", "serviceResourceIds": accounts,
                   "foundryModels": self.state["foundryModels"], "skippedFoundryModels": []}
        changes = (
            {"status": "planned"}, {"capacityProfile": "prod"},
            {"foundryLocations": {**config["foundryLocations"], "foundryLanguage": "westus"}},
            {"subscriptionId": "dummy"}, {"tenantId": "dummy"}, {"resourceStem": "dummy"},
            {"serviceResourceIds": {**accounts, "unexpected": accounts["foundryLanguage"]}},
            {"serviceResourceIds": {**accounts, "foundryLanguage": accounts["foundryWorkflow"]}},
            {"foundryModels": receipt["foundryModels"][1:]}, {"skippedFoundryModels": None},
        )
        for change in changes:
            with self.subTest(field=next(iter(change))), self.assertRaises(ValueError):
                publication_inventory(config, self.state, {**receipt, **change})
        with self.assertRaisesRegex(ValueError, "foundation accounts"):
            publication_inventory(config, {**self.state, "serviceResourceIds": {}}, receipt)

        legacy_region = "japaneast"
        legacy_locations = dict.fromkeys(accounts, legacy_region)
        legacy_config = {**config, "foundryLocations": legacy_locations}
        legacy_state = {**self.state, "serviceLocations": legacy_locations}
        legacy_receipt = {key: value for key, value in receipt.items() if key != "foundryLocations"}
        legacy_receipt["foundryLocation"] = legacy_region
        self.assertEqual(publication_inventory(legacy_config, legacy_state, legacy_receipt)["foundryModels"],
                         receipt["foundryModels"])
        with self.assertRaisesRegex(ValueError, "foundation accounts"):
            publication_inventory(config, self.state, legacy_receipt)

    def retain_deployments(self, *names):
        self.state["skippedFoundryModels"] = [
            {"name": model["name"], "reason": "configured-sku-not-listed"}
            for model in self.state["foundryModels"] if model["name"] not in names
        ]
        self.state["foundryModels"] = [model for model in self.state["foundryModels"] if model["name"] in names]

    def test_skipped_models_remove_aliases_and_realtime_call_routes(self):
        self.retain_deployments("gpt-6.1-sol", "gpt-realtime-2.1-mini", "text-embedding-3-small", "Cohere-rerank-v4.0-fast")
        self.state["foundryModels"][0].update(skuName="DataZoneStandard", modelVersion="2")
        result = standard_apis.resolve_publication_configuration(self.raw, self.state)
        self.assertEqual(result["services"]["modelDeployments"], self.state["foundryModels"])
        apis = {api["name"]: api for api in result["apiDefinitions"]}
        self.assertNotIn("openai-realtime-control-v1", apis)
        self.assertNotIn("openai-realtime-observer-v1", apis)
        self.assertEqual(apis["openai-realtime-ws-v1"]["websocket"]["allowedModels"], ["gpt-realtime-2.1-mini"])
        self.assertEqual(apis["openai-realtime-ws-v1"]["websocket"]["defaultModel"], "gpt-realtime-2.1-mini")
        responses = apis["openai-inference-v1"]["authorization"]["operationConstraints"]["responses-create"]
        self.assertEqual(responses["allowedModels"], ["gpt-6.1-sol"])
        self.assertEqual(set(responses["maxOutputTokensByModel"]), {"gpt-6.1-sol"})
        self.assertEqual(set(responses["outputTokenLimitKinds"]), {"gpt-6.1-sol"})
        self.assertEqual(set(responses["modelSettings"]), {"gpt-6.1-sol"})
        self.assertNotIn("modelAliases", responses)
        embeddings = apis["openai-embeddings-v1"]["authorization"]["operationConstraints"]["embeddings"]
        self.assertEqual(set(embeddings["embeddingDimensionsByModel"]), {"text-embedding-3-small"})
        cohere = apis["cohere-inference-v1"]
        self.assertEqual([operation["name"] for operation in cohere["operations"]], ["rerank"])
        self.assertEqual(set(cohere["authorization"]["operationConstraints"]), {"rerank"})

    def test_codex_models_publish_only_confirmed_deployments_and_keep_unknown_limits(self):
        self.retain_deployments("gpt-6.2-astra", "gpt-6.2-sol")
        skipped = next(model for model in self.state["skippedFoundryModels"] if model["name"] == "gpt-6.3-astra")
        skipped["reason"] = "insufficient-quota"
        result = standard_apis.resolve_publication_configuration(self.raw, self.state)
        apis = {api["name"]: api for api in result["apiDefinitions"]}
        self.assertIn("graph-profile-v1", apis)
        text = apis["openai-inference-v1"]["authorization"]["operationConstraints"]
        models = ["gpt-6.2-astra", "gpt-6.2-sol"]
        for operation, setting in (("chat-completions", "chat"), ("responses-create", "response")):
            with self.subTest(operation=operation):
                constraint = text[operation]
                self.assertEqual(constraint["allowedModels"], models)
                self.assertEqual(constraint["maxOutputTokensByModel"], dict.fromkeys(models))
                self.assertEqual(constraint["outputTokenLimitKinds"], dict.fromkeys(models, "unverified"))
                self.assertIsNone(constraint["maxOutputTokens"])
                self.assertEqual(constraint["modelSettings"], {name: {"settingId": setting} for name in models})

    def test_cohere_publication_preserves_v4_rerank_and_excludes_unavailable_deployments(self):
        embedding_models = ["Cohere-Embed-V5-Fast", "Cohere-Embed-V5-Pro"]
        rerank_models = ["Cohere-rerank-v4.0-fast", "Cohere-rerank-v4.0-pro",
                         "Cohere-rerank-v5-fast", "Cohere-rerank-v5-pro"]
        embed_v5 = {"default": 2048, "maximum": 2048, "allowed": [256, 512, 768, 1024, 1536, 2048]}

        def resolve_cohere():
            config = standard_apis.resolve_publication_configuration(self.raw, self.state)
            return next(api for api in config["apiDefinitions"] if api["name"] == "cohere-inference-v1")

        cohere = resolve_cohere()
        self.assertEqual({operation["urlTemplate"]: operation["backendUrlTemplate"] for operation in cohere["operations"]},
                         {"/embed": "/providers/cohere/v2/embed", "/rerank": "/providers/cohere/v2/rerank"})
        constraints = cohere["authorization"]["operationConstraints"]
        self.assertEqual(constraints["cohere-embeddings"]["allowedModels"], embedding_models)
        self.assertEqual(constraints["cohere-embeddings"]["embeddingDimensionsByModel"],
                         dict.fromkeys(embedding_models, embed_v5))
        self.assertEqual(constraints["rerank"]["allowedModels"], rerank_models)

        self.retain_deployments(embedding_models[0], rerank_models[0], rerank_models[2])
        constraints = resolve_cohere()["authorization"]["operationConstraints"]
        self.assertEqual(constraints["cohere-embeddings"]["allowedModels"], embedding_models[:1])
        self.assertEqual(constraints["cohere-embeddings"]["embeddingDimensionsByModel"],
                         {embedding_models[0]: embed_v5})
        self.assertEqual(constraints["rerank"]["allowedModels"], [rerank_models[0], rerank_models[2]])

    def test_no_deployments_keeps_independent_apis_in_gateway_and_ingress(self):
        self.retain_deployments()
        independent = {
            "azure-speech-v1", "azure-voice-live-ws-v1", "azure-voice-live-webrtc-v1",
            "document-analysis-v1", "graph-profile-v1", "pii-v1",
        }
        result = standard_apis.resolve_publication_configuration(self.raw, self.state)
        apis = {api["name"]: api for api in result["apiDefinitions"]}
        self.assertEqual(set(apis), independent)
        self.assertEqual(apis["pii-v1"]["mcp"]["operationNames"], ["pii_redact_text"])
        self.assertEqual(apis["azure-voice-live-ws-v1"]["websocket"]["queryParameters"]["model"], "gpt-6.1-sol")
        ingress = standard_apis.infrastructure_api_definitions([], foundry_models=[])
        self.assertEqual({api["name"] for api in ingress}, independent)

    def test_publication_flag_is_preserved_for_both_values(self):
        for flag in (False, True):
            with self.subTest(flag=flag):
                self.raw["publishApis"] = flag
                result = standard_apis.resolve_publication_configuration(self.raw, self.state)
                self.assertIs(result["publishApis"], flag)

    def test_api_products_and_mcp_remain_canonical(self):
        result = standard_apis.resolve_publication_configuration(self.raw, self.state)
        apis = {api["name"]: api for api in result["apiDefinitions"]}
        canonical = {api["name"]: api for path in standard_apis.DEFINITION_FILES
                     for api in [json.loads(path.read_text(encoding="utf-8"))]}
        self.assertEqual({name: api["productId"] for name, api in apis.items()},
                         {name: api["productId"] for name, api in canonical.items()})
        self.assertEqual(apis["graph-profile-v1"]["productId"], "connection-users")
        self.assertEqual(apis["pii-v1"]["mcp"]["name"], "pii-v1-mcp")
        self.assertTrue(all(api["released"] is True for api in apis.values()))

    def test_backends_and_speech_defaults_use_selected_foundry(self):
        apis = {api["name"]: api for api in standard_apis.resolve_publication_configuration(self.raw, self.state)["apiDefinitions"]}
        name = self.state["outputs"]["names"]["foundryAudio"]
        creative = self.state["outputs"]["names"]["foundryCreative"]
        cognitive = "https://" + name + ".cognitiveservices.azure.com"
        realtime = "wss://" + name + ".openai.azure.com/openai/v1/realtime"
        self.assertEqual(apis["openai-images-v1"]["backendUrl"], "https://" + creative + ".openai.azure.com")
        self.assertEqual(apis["blackforest-images-v1"]["foundry"], "foundryCreative")
        for identifier in ("openai-embeddings-v1", "cohere-inference-v1", "microsoft-decision-v1"):
            self.assertEqual(apis[identifier]["foundry"], "foundryWorkflow")
        for identifier in ("openai-inference-v1", "pii-v1"):
            self.assertEqual(apis[identifier]["foundry"], "foundryLanguage")
        self.assertEqual(apis["document-analysis-v1"]["backendService"], DOCUMENT_ACCOUNT_KEY)
        self.assertNotIn("foundry", apis["document-analysis-v1"])
        self.assertEqual(apis["openai-audio-v1"]["backendUrl"], "https://" + name + ".openai.azure.com")
        for identifier in ("openai-realtime-ws-v1", "openai-realtime-observer-v1", "openai-transcription-ws-v1"):
            self.assertEqual(apis[identifier]["backendUrl"], realtime)
        self.assertEqual(apis["openai-live-ws-v1"]["backendUrl"], "wss://" + name + ".openai.azure.com/openai/v1/live/sessions")
        self.assertEqual(apis["openai-transcription-ws-v1"]["websocket"]["queryParameters"], {"intent": "transcription"})
        speech = apis["azure-speech-v1"]
        self.assertEqual(speech["backendUrl"], cognitive + "/tts")
        self.assertEqual(speech["backendAuthentication"]["resourceId"], self.state["outputs"]["services"]["foundryAudio"])
        stt = next(operation for operation in speech["operations"] if operation["name"] == "stt")
        self.assertEqual(stt["backendOverride"]["backendUrl"], cognitive + "/stt")
        self.assertIn("language=ja-JP", stt["backendUrlTemplate"])
        voice = apis["azure-voice-live-ws-v1"]
        calls = apis["azure-voice-live-webrtc-v1"]
        self.assertEqual(voice["backendUrl"], "wss://" + name + ".cognitiveservices.azure.com/voice-live/realtime")
        self.assertEqual(calls["backendUrl"], voice["backendUrl"] + "/calls")
        self.assertEqual(voice["websocket"]["queryParameters"], {"model": "gpt-6.1-sol", "api-version": "2026-04-10"})
        self.assertEqual(calls["websocket"]["queryParameters"], {"model": "gpt-6.1-sol", "api-version": "2026-01-01-preview"})
        for api in (voice, calls):
            constraint = api["authorization"]["operationConstraints"]["invoke"]
            self.assertEqual(constraint["maxOutputTokensByModel"], {"gpt-6.1-sol": 128000})

    def test_header_follows_environment_setting(self):
        self.raw["gateway"]["authentication"]["subscriptionKeyHeader"] = "X-Fixture-Key"
        result = standard_apis.resolve_publication_configuration(self.raw, self.state)
        self.assertTrue(all(api["subscriptionKeyHeader"] == "X-Fixture-Key" for api in result["apiDefinitions"]))

    def test_document_and_pii_normalization_rejects_alternate_accounts(self):
        cases = (
            ("pii-v1", {"foundry": "foundryWorkflow"}, "on the language Foundry"),
            ("document-analysis-v1", {"foundry": "foundryLanguage"}, "reserved for the document API"),
            ("document-analysis-v1", {"backendService": "foundryCognitive"}, "fixed managed-identity document API"),
        )
        for name, settings, error in cases:
            with self.subTest(api=name, settings=settings):
                definitions = standard_apis._definitions()
                next(api for api in definitions if api["name"] == name).update(settings)
                with mock.patch.object(standard_apis, "_definitions", return_value=definitions):
                    with self.assertRaisesRegex(configuration.ConfigurationError, error):
                        standard_apis.resolve_publication_configuration(self.raw, self.state)

    def test_custom_nonempty_api_is_normalized_without_standard_or_state_requirements(self):
        raw = api_fixture()
        before = copy.deepcopy(raw)
        with mock.patch.object(standard_apis, "_definitions", side_effect=AssertionError("unexpected template read")):
            result = standard_apis.resolve_publication_configuration(raw, {})
        self.assertEqual(result, configuration.normalize_configuration(raw))
        self.assertEqual(raw, before)

    def test_missing_cm_provider_or_shared_login_fails_without_dropping_graph(self):
        for remove in ("provider", "login"):
            with self.subTest(remove=remove):
                raw = copy.deepcopy(self.raw)
                if remove == "provider":
                    raw["credentialProviders"] = []
                    raw["gateway"]["authentication"].pop("credentialLogin")
                else:
                    raw["credentialProviders"][0].pop("pool")
                    raw["credentialProviders"][0]["connectionNames"] = ["fixture-existing"]
                    raw["gateway"]["authentication"].pop("credentialLogin")
                with self.assertRaisesRegex(ValueError, "graph-delegated CM profile"):
                    standard_apis.resolve_publication_configuration(raw, self.state)

    def test_other_environment_or_untrusted_endpoint_fails(self):
        cases = (
            (("subscriptionId",), "22222222-2222-4222-8222-222222222222"),
            (("tenantId",), "22222222-2222-4222-8222-222222222222"),
            (("resourceStem",), "other-fixture"),
            (("resourceGroupNames", "svc"), "rg-other-svc"),
            (("outputs", "names", "foundryLanguage"), "aif-other"),
            (("outputs", "services", "foundryLanguage"), "/subscriptions/other/resource"),
            (("serviceResourceIds", "foundryLanguage"), "/subscriptions/other/resource"),
            (("outputs", "endpoints", "foundryLanguage"), "https://other.example.com"),
            (("outputs", "services", "foundryAudio"), "/subscriptions/other/resource"),
            (("serviceResourceIds", "foundryWorkflow"), "/subscriptions/other/resource"),
            (("outputs", "endpoints", DOCUMENT_ACCOUNT_KEY), "https://other.example.com"),
            (("outputs", "services", DOCUMENT_ACCOUNT_KEY), "/subscriptions/other/resource"),
            (("outputs", "endpoints", "public"), "https://other.example.com"),
        )
        for path, value in cases:
            with self.subTest(path=path):
                state = copy.deepcopy(self.state)
                target = state
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                with self.assertRaisesRegex(ValueError, "differs|differ"):
                    standard_apis.resolve_publication_configuration(self.raw, state)

    def test_missing_deployment_record_fails(self):
        with self.assertRaisesRegex(ValueError, "completed infrastructure deployment record"):
            standard_apis.resolve_publication_configuration(self.raw, {})

    def test_unknown_binding_fails(self):
        definitions = standard_apis._definitions()
        definitions[0]["displayName"] = "__UNEXPECTED_PUBLIC_VALUE__"
        with mock.patch.object(standard_apis, "_definitions", return_value=definitions):
            with self.assertRaisesRegex(ValueError, "unsupported binding: UNEXPECTED_PUBLIC_VALUE"):
                standard_apis.resolve_publication_configuration(self.raw, self.state)

    def test_removed_or_extra_standard_api_is_rejected(self):
        document = {"apiDefinitions": [{"name": "unexpected"}]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "apis.json"
            path.write_text(json.dumps(document))
            with mock.patch.object(standard_apis, "DEFINITION_FILES", (path,)):
                with self.assertRaisesRegex(ValueError, "standard API file inventory"):
                    standard_apis.resolve_publication_configuration(self.raw, self.state)

    def test_reads_public_api_contracts_without_writing_files(self):
        original = Path.read_text
        reads = []
        def read(path, *args, **kwargs):
            reads.append(path)
            return original(path, *args, **kwargs)
        with mock.patch.object(Path, "read_text", read), \
                mock.patch.object(Path, "write_text", side_effect=AssertionError("unexpected write")), \
                mock.patch.object(Path, "write_bytes", side_effect=AssertionError("unexpected write")):
            standard_apis.resolve_publication_configuration(self.raw, self.state)
        templates = set(standard_apis.DEFINITION_FILES)
        # 正規化はモデル能力とWAF入力契約も検査します。読込回数・順序に
        # 依存せず、すべてのAPIと必要な公開正本だけを読む境界を守ります。
        contracts = {
            CORE / "apps/api-gateway/model-capabilities.json",
            CORE / "apps/api-gateway/waf-input-contracts.json",
        }
        self.assertEqual(set(reads).intersection(templates), templates)
        self.assertFalse(set(reads) - templates - contracts)

    def test_each_canonical_file_owns_only_its_named_api(self):
        for path in standard_apis.DEFINITION_FILES:
            with self.subTest(path=path.name):
                api = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(path.stem, api["name"])
                self.assertTrue({"services", "gateway", "network", "credentialProviders", "apiDefinitions"}.isdisjoint(api))
        directory_apis = standard_apis.load_api_definitions(standard_apis.API_DEFINITION_DIRECTORY)
        self.assertEqual({api["name"] for api in directory_apis}, standard_apis.STANDARD_API_NAMES)

    def test_directory_rejects_mismatched_filename_and_duplicate_api_names(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "first.json"
            path.write_text(json.dumps({"name": "wrong"}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "matching its filename"):
                standard_apis.load_api_definitions(Path(directory))
            path.write_text(json.dumps({"apiDefinitions": [{"name": "first"}, {"name": "first"}]}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unique API names"):
                standard_apis.load_api_definitions(path)


if __name__ == "__main__":
    unittest.main()
