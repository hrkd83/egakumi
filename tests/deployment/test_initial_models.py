"""Validate the shared model candidates before Azure resolves version and SKU."""
import json
import unittest

from tests.support.configuration_fixtures import CORE, configuration, profile_options, public_parameters
from catalog.standard_apis import API_DEFINITION_DIRECTORY, load_api_definitions


PROFILES = ("prod", "stg", "dev")


class InitialModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.models = {
            name: profile_options(name)["services"]["modelDeployments"]
            for name in PROFILES
        }

    def test_environments_share_unique_deployments(self):
        expected = self.models["prod"]
        self.assertTrue(expected)
        for name, models in self.models.items():
            with self.subTest(file=name):
                self.assertEqual(models, expected)
                self.assertEqual(len({model["name"].casefold() for model in models}), len(models))

    def test_model_version_sku_and_capacity_are_resolved_at_deployment(self):
        catalog = json.loads((CORE / "apps/foundry/models.json").read_text(encoding="utf-8"))
        deployments = catalog["common"]["services"]["modelDeployments"]
        self.assertTrue(all(not {"capacity", "modelVersion", "skuName", "quotaUsageName"} & model.keys() for model in deployments))
        for model in self.models["prod"]:
            with self.subTest(model=model["name"]):
                self.assertEqual(model["versionUpgradeOption"], "NoAutoUpgrade")
                self.assertNotIn("modelVersion", model)
                self.assertNotIn("skuName", model)
                self.assertNotIn("quotaUsageName", model)
                self.assertIs(type(model["capacity"]), int)
                self.assertEqual(model["capacity"], 1)

    def test_image_embedding_and_rerank_candidates_list_newer_generations_first(self):
        cases = (
            (("gpt-image-",), (
                "gpt-image-2.6-flare", "gpt-image-2.6-sunburst",
                "gpt-image-2.5-flare", "gpt-image-2.5-sunburst", "gpt-image-2",
            )),
            (("Cohere-Embed-", "text-embedding-"), (
                "Cohere-Embed-V5-Fast", "Cohere-Embed-V5-Pro",
                "text-embedding-3-large", "text-embedding-3-small",
            )),
            (("Cohere-rerank-",), (
                "Cohere-rerank-v5-fast", "Cohere-rerank-v5-pro",
                "Cohere-rerank-v4.0-fast", "Cohere-rerank-v4.0-pro",
            )),
        )
        names = [model["name"] for model in self.models["dev"]]
        for prefixes, expected in cases:
            with self.subTest(prefixes=prefixes):
                self.assertEqual(tuple(name for name in names if name.startswith(prefixes)), expected)

    def test_chat_capabilities_match_the_initial_deployment_candidates(self):
        definition, = load_api_definitions(API_DEFINITION_DIRECTORY / "openai-inference-v1.json")
        capabilities = json.loads((CORE / "apps/foundry/model-capabilities.json").read_text(encoding="utf-8"))
        constraints = definition["authorization"]["operationConstraints"]
        self.assertEqual(set(constraints), {"chat-completions", "responses-create", "codex-models"})
        self.assertEqual(constraints["codex-models"]["kind"], "registeredOperation")
        self.assertEqual(constraints["responses-create"]["kind"], "statelessResponses")
        self.assertEqual(constraints["chat-completions"]["kind"], "bodyModel")
        expected = [entry["modelId"] for entry in capabilities["entries"]
                    if definition["name"] in entry["apiIds"] and "chat-completions" in entry["operationIds"]]
        self.assertTrue(expected)
        self.assertEqual(constraints["chat-completions"]["allowedModels"], expected)
        for name, models in self.models.items():
            with self.subTest(file=name):
                deployment_names = {model["name"] for model in models}
                self.assertTrue(set(expected) <= deployment_names)

    def test_each_environment_catalog_passes_public_configuration_validation(self):
        for name, models in self.models.items():
            with self.subTest(file=name):
                source = CORE / "params" / f"{name}.example.json"
                raw = configuration._compose_configuration_source(source, public_parameters(name), foundation_only=True)
                actual = configuration.normalize_configuration(raw, base_directory=source.parent)
                self.assertEqual(actual["services"]["modelDeployments"], models)


if __name__ == "__main__":
    unittest.main()
