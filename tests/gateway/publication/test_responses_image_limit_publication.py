"""One-off image limit publication and subsequent source-verified reconciliation."""
import base64
from dataclasses import replace
import json
import unittest
from unittest import mock

from .test_entra_publication import APIM, SyntheticTransport, fixture, publication, response


FRAGMENT = APIM + "/policyFragments/core-api-target-validation"
OLD_FRAGMENT = '<fragment><set-variable name="target" value="fixture" /></fragment>'


def old_policy(operation_kind):
    control = {"operationConstraints": {"responses": {"kind": operation_kind}}}
    encoded = base64.b64encode(("http\n{}\n" + json.dumps(control)).encode()).decode()
    return f"""<policies>
  <inbound>
    <set-variable name="gatewayApiSettingsSource" value="{encoded}" />
    <include-fragment id="core-api-settings" fragment-id="core-api-settings" />
    <base />
    <!-- Preserve this per-API routing and comment. -->
    <set-backend-service backend-id="fixture-backend"/>
    <choose id="core-api-target-validation-selection">
      <when condition="@(true)"><include-fragment fragment-id="core-api-target-validation" /></when>
    </choose>
    <choose>
      <when condition="@((bool)context.Variables[&quot;gatewayStatelessResponses&quot;])">
        <set-body>fixture-old-body</set-body>
      </when>
    </choose>
  </inbound><backend><base /></backend><outbound><base /></outbound><on-error><base /></on-error>
</policies>"""


class ImageLimitPublicationTests(unittest.TestCase):
    def setUp(self):
        manifest, _ = fixture()
        self.responses, self.chat = [api + "/policies/policy" for api in manifest.operations]
        policies = {**manifest.policies, FRAGMENT: OLD_FRAGMENT,
                    self.responses: old_policy("statelessResponses"), self.chat: old_policy("bodyModel")}
        self.current = replace(manifest, policies=policies)
        self.original = dict(policies)
        self.transport = SyntheticTransport({rid: response(rid, {"value": value}) for rid, value in policies.items()})
        pins = mock.patch.multiple(
            publication,
            _IMAGE_LIMIT_FRAGMENT_DIGESTS=(publication._policy_digest(publication._xml(OLD_FRAGMENT, fragment=True)),
                                          publication._IMAGE_LIMIT_FRAGMENT_DIGESTS[1]),
            _IMAGE_LIMIT_REST_DIGESTS=(publication._image_limit_rest_signature(policies[self.responses])[0],
                                      publication._IMAGE_LIMIT_REST_DIGESTS[1]))
        pins.start()
        self.addCleanup(pins.stop)

    def test_exact_source_patch_and_partial_readback(self):
        changes = publication.responses_image_limit_patch_candidates(self.current)
        self.assertEqual(set(changes), {self.responses, FRAGMENT})
        self.assertIn('backend-id="fixture-backend"', changes[self.responses])
        self.assertIn("Preserve this per-API routing", changes[self.responses])
        self.assertIn("omitToolImages", changes[self.responses])
        self.assertIn("RESPONSES_IMAGE_LIMIT_EXCEEDED", changes[FRAGMENT])
        verified = publication.verified_responses_image_limit_manifest
        self.assertIs(verified(self.current, self.transport), self.current)
        for rid in (self.responses, FRAGMENT):
            self.transport.refresh(rid, {"value": changes[rid]})
            current = verified(self.current, self.transport)
            self.assertEqual(current.policies[rid], changes[rid])
            self.assertEqual(current.policies[self.chat], self.original[self.chat])
        self.assertEqual(current.policies, {**self.original, **changes})
        self.assertEqual(publication.responses_image_limit_patch_candidates(current), {})
        self.assertEqual(self.current.policies, self.original)
        self.assertEqual({(m, p) for m, p, *_ in self.transport.calls}, {("GET", rid) for rid in changes})

    def test_each_responses_api_retains_its_own_configuration_regardless_of_xml_layout(self):
        other = self.original[self.responses].replace("fixture-backend", "other-backend")
        other = other.replace("    <choose", "<choose").replace("    </choose>", "</choose>")
        other = other.replace("&quot;gatewayStatelessResponses&quot;", "&#34;gatewayStatelessResponses&#34;")
        manifest = replace(self.current, policies={**self.original, self.chat: other})
        changes = publication.responses_image_limit_patch_candidates(manifest)
        self.assertEqual(set(changes), {self.responses, self.chat, FRAGMENT})
        self.assertIn("other-backend", changes[self.chat])
        self.assertNotIn("fixture-backend", changes[self.chat])
        self.assertIn("fixture-backend", changes[self.responses])

    def test_patch_reproduces_only_the_released_explanation_and_keeps_the_pin(self):
        path = (publication.REPOSITORY / "apps/api-gateway/policies/fragments/request"
                / "core-api-target-validation/core-api-target-validation.xml")
        template = path.read_text(encoding="utf-8")
        current = publication.render_audit_policy(template)
        released = publication.responses_image_limit_patch_candidates(self.current)[FRAGMENT]
        explanation, = [line for line in released.splitlines(keepends=True)
                        if line.lstrip().startswith("/* モデル別設定とalias")]
        self.assertEqual(released.replace(explanation, "", 1), current)
        self.assertEqual(publication._policy_digest(publication._xml(released, fragment=True)),
                         publication._IMAGE_LIMIT_FRAGMENT_DIGESTS[1])
        self.assertEqual(publication.render_audit_policy(template), current)

    def test_patch_rejects_any_further_change_in_the_rendered_fragment(self):
        render = publication.render_audit_policy

        def changed(template):
            return render(template).replace("omitToolImages", "unrecognized")

        with mock.patch.object(publication, "render_audit_policy", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "differs from the pinned image limit patch"):
                publication.responses_image_limit_patch_candidates(self.current)

    def test_drift_does_not_become_next_publication_source(self):
        changes = publication.responses_image_limit_patch_candidates(self.current)
        for rid, old, new in (
                (self.responses, "fixture-backend", "different-backend"),
                (self.responses, "Earlier tool image", "changed image"),
                (self.responses, "Too many input images", "other"),
                (FRAGMENT, "omitToolImages", "unexpected")):
            with self.subTest(rid=rid, marker=old):
                altered = changes[rid].replace(old, new)
                self.assertNotEqual(altered, changes[rid])
                self.transport.refresh(rid, {"value": altered})
                current = publication.verified_responses_image_limit_manifest(self.current, self.transport)
                self.assertEqual(current.policies[rid], self.original[rid])
                with self.assertRaises(ValueError):
                    publication._same_xml(altered, current.policies[rid], fragment=rid == FRAGMENT)

    def test_unrecognized_origin_and_no_responses_scope(self):
        policies = {**self.original, self.responses: self.original[self.responses].replace("fixture-old-body", "unknown")}
        with self.assertRaisesRegex(ValueError, "supported image limit patch version"):
            publication.responses_image_limit_patch_candidates(replace(self.current, policies=policies))
        policies[self.responses] = self.original[self.chat]
        self.assertEqual(publication.responses_image_limit_patch_candidates(replace(self.current, policies=policies)), {})


if __name__ == "__main__":
    unittest.main()
