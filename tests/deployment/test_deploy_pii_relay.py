"""PII 個別配備の段階境界を合成 ARM と公開イメージ入力で検査する。"""
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch, call
from uuid import UUID

from deployment import deploy_pii_relay as release
from deployment.helpers import pii_image
from deployment.helpers.paths import private_parent
from deployment.helpers.private_permissions import protect_new_path
from tests.deployment.test_pii_relay_bicep import CONFIG, PLATFORM


DIGEST = "sha256:" + "b" * 64


class InitialKeyTests(unittest.TestCase):
    """合成した管理プレーンだけで、初回作成と応答消失後の再開を検査する。"""

    def setUp(self):
        self.config = deepcopy(CONFIG)
        self.config.update(environmentName="test", resourceStem="test-test")
        self.progress = Mock()
        self.sleep = Mock()
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.workspace = release.LocalPaths(root, self.config["environmentName"])
        self.record = self.workspace.state / release.KEY_PENDING
        svc = release._prefix(self.config, "svc")
        self.ids = {k: svc + "Microsoft.KeyVault/vaults/" + k for k in ("apimVault", "keyVault")}
        self.ids["apim"] = svc + "Microsoft.ApiManagement/service/fixture"
        self.paths = [self.ids[v] + "/secrets/" + k for v, k in release.KEYS]
        self.enterContext(patch.object(release, "base_state", return_value={"serviceResourceIds": self.ids}))
        self.generate = self.enterContext(patch.object(release.secrets, "token_urlsafe",
                                                      side_effect=["a" * 43, "b" * 43]))
        self.transport = Mock()
        self.transport.request.side_effect = self.request
        self.vaults = {}
        for vault in ("apimVault", "keyVault"):
            rid = self.ids[vault]
            self.vaults[rid] = {"id": rid, "type": "Microsoft.KeyVault/vaults", "location": self.config["location"],
                                "tags": release.managed_resource_tags(self.config, "svc"),
                                "properties": {"provisioningState": "Succeeded"}}
        self.existing = {}
        self.reads = []
        self.writes = []
        self.app = False
        self.named = 404
        self.absent = {"statusCode": 404, "body": {"error": {"code": "ResourceNotFound"}}}
        self.hook = None

    def metadata(self, rid, tags=None):
        return {"id": rid, "type": "Microsoft.KeyVault/vaults/secrets", "tags": tags or {},
                "properties": {"attributes": {"enabled": True}}}

    def request(self, method, url, body=None, headers=None):
        rid = url.split("?")[0]
        if method == "GET":
            self.reads.append(rid)
            if rid in self.vaults:
                return {"statusCode": 200, "body": self.vaults[rid]}
            if "/containerApps/" in rid:
                if not self.app:
                    return {"statusCode": 404}
                return {"statusCode": 200, "body": dict(self.vaults[self.ids["keyVault"]], id=rid,
                                                       type="Microsoft.App/containerApps")}
            if rid == self.ids["apim"] + "/namedValues/" + release.PII_KEY:
                return {"statusCode": self.named}
            self.assertIn(rid, self.paths)
            if rid in self.existing:
                return {"statusCode": 200, "body": self.existing[rid]}
            return self.absent
        self.assertEqual(method, "PUT")
        self.assertEqual(headers, {"If-None-Match": "*"})
        self.assertIn(rid, self.paths)
        self.assertNotIn(rid, self.existing)
        self.assertEqual(self.reads[-1], rid)
        self.assertEqual(json.loads(self.record.read_text(encoding="utf-8")),
                         {"resource": rid, "generation": body["tags"][release.GENERATION]})
        self.writes.append((rid, body))
        if self.hook:
            return self.hook(rid, body)
        self.existing[rid] = self.metadata(rid, body["tags"])
        return {"statusCode": 201}

    def prepare(self, execute=True):
        release.prepare_keys(self.config, self.transport, self.workspace, execute=execute,
                             progress=self.progress, sleep=self.sleep)

    def test_plan_reads_both_vaults_and_does_not_generate_or_record(self):
        self.prepare(False)
        self.assertTrue(set(self.paths + list(self.vaults)) <= set(self.reads))
        self.assertIn("2 件", self.progress.call_args.args[0])
        self.generate.assert_not_called()
        self.assertFalse(self.writes)
        self.assertFalse(self.workspace.state.exists())

    def test_separate_initial_values_read_back_without_logging_or_reissuing(self):
        self.prepare()
        self.assertEqual([p for p, _ in self.writes], self.paths)
        self.assertEqual(self.generate.call_args_list, [call(32), call(32)])
        self.assertEqual(len({b["properties"]["value"] for _, b in self.writes}), 2)
        for path, body in self.writes:
            self.assertEqual(self.reads.count(path), 3)
            self.assertNotIn(body["properties"]["value"], str(self.progress.call_args_list))
        self.prepare()
        self.assertEqual(len(self.writes), 2)
        self.assertFalse(self.record.exists())

    def test_one_existing_is_preserved_and_only_missing_key_created(self):
        self.config["gateway"] = {"piiRelayEnabled": False, "responsesWebSocketEnabled": True}
        first, second = self.paths
        self.existing[first] = self.metadata(first)
        self.prepare()
        self.assertEqual([rid for rid, _ in self.writes], [second])

    def test_wrong_vault_or_invalid_second_key_stops_before_first_write(self):
        tags = self.vaults[self.ids["keyVault"]]["tags"]
        with patch.dict(tags, {"module": "other"}), self.assertRaises(ValueError):
            self.prepare()
        last = self.paths[-1]
        self.existing[last] = self.metadata(last)
        self.existing[last]["properties"]["attributes"]["enabled"] = False
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse(self.writes)

    def test_missing_key_after_use_or_unavailable_inventory_never_creates(self):
        with patch.dict(self.config, gateway={"piiRelayEnabled": True}), self.assertRaises(ValueError):
            self.prepare()
        self.app = True
        with self.assertRaises(ValueError):
            self.prepare()
        self.app = False
        for self.named in (200, 403, 503):
            with self.assertRaises((ValueError, release.DeploymentError)):
                self.prepare()
        self.named = 404
        for self.absent in ({"statusCode": 403}, {"statusCode": 500}, {"statusCode": 404},
                            {"statusCode": 404, "body": {"error": {"code": "ParentResourceNotFound"}}}):
            with self.assertRaises(release.DeploymentError):
                self.prepare()
        self.generate.assert_not_called()
        self.assertFalse(self.writes)

    def test_competing_creation_before_put_stops(self):
        first = self.paths[0]
        self.progress.side_effect = lambda _: self.existing.update({first: self.metadata(first)})
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse(self.writes)

    def test_rejection_never_repeats_a_put_or_prints_the_body(self):
        for status in (403, 409, 412):
            self.hook = lambda *_: {"statusCode": status, "body": {"error": "synthetic-private-detail"}}
            self.generate.side_effect = ["a" * 43]
            with self.assertRaises(release.DeploymentError) as error:
                self.prepare()
            self.assertNotIn("synthetic-private-detail", str(error.exception))
            self.assertFalse(self.record.exists())
        self.assertEqual(len(self.writes), 3)

    def test_lost_response_blocks_reissue_until_generation_is_observed(self):
        self.hook = Mock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            self.prepare()
        first, body = self.writes[0]
        for metadata in (None, self.metadata(first)):
            if metadata:
                self.existing[first] = metadata
            with self.assertRaises(release.DeploymentError):
                self.prepare()
        self.assertEqual(len(self.writes), 1)
        self.existing[first] = self.metadata(first, body["tags"])
        self.hook = None
        self.prepare(False)
        self.assertTrue(self.record.exists())
        self.prepare()
        self.assertFalse(self.record.exists())
        self.assertEqual([rid for rid, _ in self.writes], self.paths)

    def test_unconfirmed_put_only_retries_get(self):
        self.hook = lambda *_: {"statusCode": 202}
        with self.assertRaises(release.DeploymentError):
            self.prepare()
        self.assertEqual(self.sleep.call_count, 5)
        self.assertEqual(len(self.writes), 1)
        self.assertTrue(self.record.exists())


class DeployPiiTests(unittest.TestCase):
    def setUp(self):
        self.config = deepcopy(CONFIG)
        self.config.update(services={"apimInstanceId": "abc123", "grantApimFoundryModelsAccess": True},
                           apiDefinitions=[{"name": "openai-inference-v1", "backendService": "foundryOpenAi",
                                            "path": "models/openai/v1",
                                            "operations": [{"name": "responses-create", "urlTemplate": "/responses"}]}],
                           publishApis=True)
        self.transport = Mock()
        self.args = SimpleNamespace(stage="app", image_digest=None, execute=True)
        self.workspace = Mock(state=Path("state"))

    def replace(self, name, **kwargs):
        return self.enterContext(patch.object(release, name, **kwargs))

    def stub_dependencies(self):
        self.config["gateway"] = {"piiRelayEnabled": True, "responsesWebSocketEnabled": True}
        self.audit = self.replace("audit_socket_ready", return_value=True)
        self.active = self.replace("responses_socket_open", return_value=False)
        self.switch = self.replace("switch_socket")
        self.replace("normalize_configuration", return_value=self.config)
        self.replace("run", return_value={"resources": []})
        self.replace("dependencies", return_value={})
        self.replace("_owned", return_value=None)
        self.replace("read_pii_environment", return_value=PLATFORM)
        self.check = self.replace("check_app")
        self.verify = self.replace("verify_pii_platform", return_value=PLATFORM)
        self.routing = self.replace("verify_routing", return_value={"released": True, "entraEnabled": False})
        self.save = self.replace("protected_json")
        self.deploy = self.replace("_deploy")
        self.enterContext(patch.object(pii_image, "registry_state", return_value={}))
        self.build = self.enterContext(patch.object(pii_image, "build", return_value=DIGEST))

    def apply(self):
        release.apply_stage(self.config, self.args, self.workspace, self.transport)

    def test_public_bundle_nested_modules_and_startup_check(self):
        data, digest = pii_image.bundle()
        self.assertEqual(digest, hashlib.sha256(data).hexdigest())
        root = pii_image.REPOSITORY / "apps" / "pii-relay"
        names = {"Dockerfile", "requirements.txt"} | {
            path.relative_to(root).as_posix() for path in (root / "pii_relay").glob("*.py")}
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            self.assertEqual(set(archive.getnames()), names)
            self.assertTrue(all(m.isfile() and m.mode == 0o600 for m in archive))
            dockerfile = archive.extractfile("Dockerfile").read()
            self.assertIn(b"--chown=10001:10001", dockerfile)
            self.assertIn(b'CMD ["python", "-B", "-m", "pii_relay.server"]', dockerfile)
        script = pii_image.render({"tenantId": str(UUID(int=1))}, {"registryServer": "synthetic.azurecr.io"},
                                  data, digest, "build-" + "c" * 32)
        self.assertIn("/pii-relay:build-", script)
        self.assertIn("import os, pii_relay.app, pii_relay.pii_backend, pii_relay.server", script)
        subprocess.run(["bash", "-n"], input=script.encode(), capture_output=True, check=True)

    @unittest.skipUnless(os.name == "posix", "Linux VM のシェル実行試験")
    def test_guest_mounts_trust_only_for_the_build_and_checks_the_image_without_network(self):
        data, digest = pii_image.bundle()
        script = pii_image.render({"tenantId": str(UUID(int=1))}, {"registryServer": "synthetic.azurecr.io"},
                                  data, digest, "build-" + "c" * 32)
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        script = script.replace('[ "$EUID" = 0 ]', ':').replace('. /etc/os-release', 'ID=ubuntu; VERSION_ID=24.04')
        script = script.replace('exec 9>/run/lock/egakumi-private-image.lock', 'exec 9>' + shlex.quote(str(root / 'lock')))
        script = script.replace('/var/tmp/egakumi-private-image.XXXXXXXX', shlex.quote(str(root / 'work.XXXXXXXX')))
        script = script.replace('/etc/ssl/certs/ca-certificates.crt', shlex.quote(str(root / 'fixture.crt')))
        (root / 'fixture.crt').write_text('synthetic test input')
        for name, body in {
            "systemctl": "test \"$*\" = 'start docker'",
            "apt-get": 'printf "%s\\n" "$*" >> "$CALLS"',
            "docker": r'''
case "$1" in
    buildx) test "$HAS_BUILDX" = yes ;;
    info) : ;;
    build)
        test "$DOCKER_BUILDKIT" = 1
        [[ " $* " == *" --secret id=build_ca,src=$FIXTURE_CA "* ]]
        source="${@: -1}"
        test -s "$source/pii_relay/app.py"
        grep -q -- '--mount=type=secret,id=build_ca' "$source/Dockerfile"
        test -z "$(find "$source" -name '*.crt' -o -name '*.whl')"
        echo build >> "$CALLS" ;;
    run)
        [[ "$*" == "run --rm --network none "* && "$*" != *"$FIXTURE_CA"* ]]
        echo run >> "$CALLS" ;;
    image) printf 'sha256:%064d\n' 1 ;;
    *) exit 2 ;;
esac''',
        }.items():
            target = root / name
            target.write_text("#!/usr/bin/env bash\nset -eu\n" + body + "\n")
            target.chmod(0o700)
        for installed in ("yes", "no"):
            with self.subTest(buildx_installed=installed):
                log = root / ("calls-" + installed)
                env = dict(os.environ, PATH=str(root) + os.pathsep + os.environ["PATH"],
                           HAS_BUILDX=installed, CALLS=str(log), FIXTURE_CA=str(root / "fixture.crt"))
                result = subprocess.run(["bash"], input=script.encode(), env=env, capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 0)
                calls = log.read_text().splitlines()
                self.assertEqual(calls[-2:], ["build", "run"])
                self.assertEqual(any("docker-buildx" in line for line in calls), installed == "no")
                self.assertFalse(list(root.glob("work.*")))

    def test_plan_verifies_without_mutation(self):
        self.stub_dependencies()
        keys = self.replace("prepare_keys")
        self.args.execute = False
        for self.args.stage in release.STAGES:
            self.apply()
        keys.assert_called_once()
        self.assertFalse(keys.call_args.kwargs["execute"])
        self.switch.assert_called_once_with(self.config, self.transport, execute=False)
        self.build.assert_not_called()
        self.deploy.assert_not_called()
        self.save.assert_not_called()
        self.assertEqual([c.kwargs for c in self.routing.call_args_list], [
            {"provision_socket": False, "after": False}, {"provision_socket": True, "after": False}])

    def test_app_then_rollback_by_digest(self):
        self.stub_dependencies()
        self.apply()
        self.build.assert_called_once()
        values = self.deploy.call_args.args[-1]
        self.assertEqual(values["imageDigest"], DIGEST)
        self.assertEqual(values["apimPrefix"], self.config["network"]["subnetPrefixes"]["apim"])
        self.assertTrue(values["grantCreativeModelsAccess"])
        self.assertEqual(self.check.call_args.kwargs["expected_digest"], DIGEST)
        self.args.image_digest = "sha256:" + "f" * 64
        self.apply()
        self.build.assert_called_once()
        self.assertEqual(self.deploy.call_args.args[-1]["imageDigest"], self.args.image_digest)
        self.routing.assert_not_called()

    def test_only_verified_settings_are_sent(self):
        self.stub_dependencies()
        for stage, socket in (("rest", False), ("websocket", True)):
            self.args.stage = stage
            self.apply()
            self.assertEqual(self.deploy.call_args.args[-1],
                             {"stem": self.config["resourceStem"], "apimInstanceId": "abc123",
                              "released": True, "entraEnabled": False, "provisionResponsesSocket": socket})
            steps = [call(self.config, self.transport, PLATFORM, provision_socket=socket, after=False)]
            if socket:
                steps.append(call(self.config, self.transport, PLATFORM, provision_socket=True,
                                  after=True, closed_required=True))
                self.switch.assert_called_once_with(self.config, self.transport, open_host=PLATFORM["backendHost"],
                                                    execute=True)
            steps.append(call(self.config, self.transport, PLATFORM, provision_socket=socket, after=True))
            self.assertEqual(self.routing.call_args_list[-len(steps):], steps)
        self.build.assert_not_called()
        self.assertFalse(self.save.call_args.args[-1]["runtimeVerified"])

    def test_open_only_after_audit_and_closed_policy_readback(self):
        self.stub_dependencies()
        self.args.stage = "websocket"
        self.audit.side_effect = [False, True, False, True, True]
        for _ in range(2):
            with self.assertRaises(ValueError):
                self.apply()
        self.routing.side_effect = [{"released": True}, {"released": False}]
        with self.assertRaises(ValueError):
            self.apply()
        self.switch.assert_not_called()
        self.save.assert_not_called()

    def test_active_socket_is_verified_without_interrupting_it(self):
        self.stub_dependencies()
        self.args.stage = "websocket"
        self.active.return_value = True
        self.apply()
        self.routing.assert_called_once_with(self.config, self.transport, PLATFORM, provision_socket=True, after=True)
        self.deploy.assert_not_called()
        self.switch.assert_not_called()

    def test_stop_does_not_require_foundry_or_pii(self):
        self.stub_dependencies()
        self.args.stage = "websocket-stop"
        self.config.update(publishApis=False, gateway={})
        self.apply()
        release.dependencies.assert_not_called()
        self.verify.assert_not_called()
        self.switch.assert_called_once_with(self.config, self.transport, execute=True)

    def test_no_success_record_on_changed_readback(self):
        self.stub_dependencies()
        self.args.stage = "websocket"
        self.verify.side_effect = [PLATFORM, dict(PLATFORM, privateIp="203.0.113.4")]
        with self.assertRaises(ValueError):
            self.apply()
        self.save.assert_not_called()

    def test_conflict_or_unready_dependency_prevents_writes(self):
        self.stub_dependencies()
        self.args.image_digest = "latest"
        with self.assertRaises(ValueError):
            self.apply()
        self.args.image_digest = None
        self.check.side_effect = ValueError("other application")
        with self.assertRaises(ValueError):
            self.apply()
        self.args.stage = "rest"
        self.routing.side_effect = ValueError("ownership mismatch")
        with self.assertRaises(ValueError):
            self.apply()
        self.deploy.assert_not_called()
        self.build.assert_not_called()

    def test_immutable_image_and_environment_readback(self):
        app = {"properties": {"environmentId": PLATFORM["environmentId"], "template": {"containers": [
            {"name": "pii-relay", "image": release.registry_name(self.config["resourceStem"])
             + ".azurecr.io/pii-relay@" + DIGEST}]}}}
        self.replace("_owned", return_value=app)
        release.check_app(self.config, self.transport, PLATFORM, expected_digest=DIGEST)
        with self.assertRaises(ValueError):
            release.check_app(self.config, self.transport, PLATFORM, expected_digest="sha256:" + "e" * 64)
        container = app["properties"]["template"]["containers"][0]
        container["name"] = "different-app"
        with self.assertRaises(ValueError):
            release.check_app(self.config, self.transport, PLATFORM)
        container["name"] = "pii-relay"
        app["properties"]["environmentId"] = "other"
        with self.assertRaises(ValueError):
            release.check_app(self.config, self.transport, PLATFORM)

    def test_inputs_checked_before_read_and_execution_takes_lock(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.replace("REPOSITORY", new=root)
        path = private_parent(root / ".local" / "test" / "params.local.json", root)
        path.touch()
        protect_new_path(path)
        source = self.replace("load_configuration_source", return_value={"environmentName": "test"})
        self.replace("normalize_configuration", return_value=self.config)
        self.replace("ArmTransport", return_value=self.transport)
        self.replace("assert_current_instance")
        apply = self.replace("apply_stage")
        lock = self.replace("lock_environment")
        self.enterContext(patch.object(release.LocalPaths, "check_selection"))
        def run(config_path, *options):
            return release.main(["--config", str(config_path), "--stage", "app", *options])
        for other in (root / "test" / path.name, path.with_name("other.json")):
            with self.assertRaises(ValueError):
                run(other)
        source.assert_not_called()
        self.assertEqual(run(path), 0)
        lock.assert_not_called()
        self.assertEqual(run(path, "--execute"), 0)
        lock.return_value.__enter__.assert_called_once()
        self.assertEqual(apply.call_count, 2)
        source.return_value = {"environmentName": "diff"}
        with self.assertRaises(ValueError):
            run(path, "--execute")
        self.assertEqual(apply.call_count, 2)

    def test_metadata_only_and_validity_for_both_keys_and_selected_subnet(self):
        state = {"serviceResourceIds": {k: "/" + k for k in
                 ("apimVault", "keyVault", "foundryLanguage", "foundryCreative")},
                 "serviceLocations": {"foundryLanguage": "fixture", "foundryCreative": "fixture"}}
        self.replace("base_state", return_value=state)
        self.replace("_owned")
        self.replace("verify_receipt_store")
        self.replace("verify_foundry_account")
        self.enterContext(patch.object(release.time, "time", return_value=1000))
        subnet = {"provisioningState": "Succeeded",
                  "addressPrefix": self.config["network"]["subnetPrefixes"]["apim"]}
        keys = {"/apimVault/secrets/core-pii-ingress-key": {"enabled": True},
                "/keyVault/secrets/core-pii-receipt-key": {"enabled": True, "nbf": 995, "exp": 1010}}
        seen = set()

        def request(method, url):
            self.assertEqual(method, "GET")
            rid = url.split("?")[0]
            body = {"id": rid}
            if "/secrets/" in rid:
                seen.add(rid)
                body.update(type="Microsoft.KeyVault/vaults/secrets", properties={"attributes": keys[rid]})
            elif "/subnets/" in rid:
                body["properties"] = subnet
            return {"statusCode": 200, "body": body}

        self.transport.request.side_effect = request
        self.assertIs(release.dependencies(self.config, self.transport), state)
        self.assertEqual(seen, set(keys))
        for key, original in list(keys.items()):
            for changed in ({"enabled": False}, {"nbf": 1001}, {"exp": 1000}):
                keys[key] = original | changed
                with self.assertRaises(ValueError):
                    release.dependencies(self.config, self.transport)
            keys[key] = original
        subnet["addressPrefix"] = self.config["network"]["subnetPrefixes"]["pii"]
        with self.assertRaises(ValueError):
            release.dependencies(self.config, self.transport)

    def test_websocket_resolves_standard_inventory_before_policy_check(self):
        self.stub_dependencies()
        self.args.stage = "websocket"
        selected = self.config["apiDefinitions"]
        self.config.update(apiDefinitions=[])
        self.config["gateway"]["publicHostName"] = "gateway.example.invalid"
        state = {"outputs": {"endpoints": {}}}
        release.dependencies.return_value = state
        resolved = dict(self.config, apiDefinitions=selected)
        resolve = self.replace("resolve_websocket_source", return_value=resolved)
        self.apply()
        resolve.assert_called_once_with(self.config, self.transport, self.config, state)
        self.assertIs(self.routing.call_args.args[0], resolved)
        self.config["publishApis"] = False
        with self.assertRaises(ValueError):
            self.apply()
        self.deploy.assert_called_once()

    def test_websocket_rejects_nonstandard_responses_targets_before_publication(self):
        self.stub_dependencies()
        self.args.stage = "websocket"
        api, = self.config["apiDefinitions"]
        operation, = api["operations"]
        for target, changed in ((api, {"foundry": "foundryCreative"}), (api, {"operations": []}),
                                (operation, {"backendOverride": {"url": "https://another.invalid"}})):
            with self.subTest(fields=list(changed)), patch.dict(target, changed), self.assertRaises(ValueError):
                self.apply()
        self.routing.assert_not_called()
        self.deploy.assert_not_called()

    def test_arm_waits_for_accepted_deployment_to_be_visible_without_repeating_put(self):
        sleep = Mock()

        def request(method, url, body=None):
            if method == "PUT":
                return {"statusCode": 202}
            if self.transport.request.call_count == 2:
                return {"statusCode": 404}
            return {"statusCode": 200, "body": {"id": url.split("?")[0],
                                                "properties": {"provisioningState": "Succeeded"}}}

        self.transport.request.side_effect = request
        release._deploy(self.config, self.transport, "app", {}, {}, sleep=sleep)
        self.assertEqual([item.args[0] for item in self.transport.request.call_args_list], ["PUT", "GET", "GET"])
        sleep.assert_called_once()

    def test_arm_tracks_only_current_deployment(self):
        def request(method, url, body=None):
            if method == "PUT":
                self.assertEqual(body["properties"]["mode"], "Incremental")
                return {"statusCode": 202}
            return {"statusCode": 200, "body": {"id": url.split("?")[0],
                                                "properties": {"provisioningState": "Succeeded"}}}
        self.transport.request.side_effect = request
        for _ in range(2):
            release._deploy(self.config, self.transport, "app", {}, {})
        calls = self.transport.request.call_args_list
        self.assertEqual([a.args[0] for a in calls], ["PUT", "GET", "PUT", "GET"])
        self.assertNotEqual(calls[0].args[1], calls[2].args[1])
