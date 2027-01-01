"""Read back a previously released policy without replacing unrelated protected source."""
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
        self.changes = {
            self.responses: policies[self.responses].replace("fixture-old-body", "fixture-released-body"),
            FRAGMENT: OLD_FRAGMENT.replace('value="fixture"', 'value="released"'),
        }
        pins = mock.patch.multiple(
            publication,
            _IMAGE_LIMIT_FRAGMENT_DIGESTS=(publication._policy_digest(publication._xml(OLD_FRAGMENT, fragment=True)),
                                          publication._policy_digest(publication._xml(self.changes[FRAGMENT], fragment=True))),
            _IMAGE_LIMIT_REST_DIGESTS=(publication._image_limit_rest_signature(policies[self.responses])[0],
                                      publication._image_limit_rest_signature(self.changes[self.responses])[0]))
        pins.start()
        self.addCleanup(pins.stop)

    def test_verified_readback_only_changes_exactly_matching_policies(self):
        changes = self.changes
        verified = publication.verified_responses_image_limit_manifest
        self.assertIs(verified(self.current, self.transport), self.current)
        for rid in (self.responses, FRAGMENT):
            self.transport.refresh(rid, {"value": changes[rid]})
            current = verified(self.current, self.transport)
            self.assertEqual(current.policies[rid], changes[rid])
            self.assertEqual(current.policies[self.chat], self.original[self.chat])
        self.assertEqual(current.policies, {**self.original, **changes})
        self.assertEqual(self.current.policies, self.original)
        self.assertEqual({(m, p) for m, p, *_ in self.transport.calls}, {("GET", rid) for rid in changes})

    def test_drift_does_not_become_next_publication_source(self):
        changes = self.changes
        for rid, old, new in (
                (self.responses, "fixture-backend", "different-backend"),
                (self.responses, "fixture-released-body", "changed-body"),
                (FRAGMENT, "released", "unexpected")):
            with self.subTest(rid=rid, marker=old):
                altered = changes[rid].replace(old, new)
                self.assertNotEqual(altered, changes[rid])
                self.transport.refresh(rid, {"value": altered})
                current = publication.verified_responses_image_limit_manifest(self.current, self.transport)
                self.assertEqual(current.policies[rid], self.original[rid])
                with self.assertRaises(ValueError):
                    publication._same_xml(altered, current.policies[rid], fragment=rid == FRAGMENT)


if __name__ == "__main__":
    unittest.main()
