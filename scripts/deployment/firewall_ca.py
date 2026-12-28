"""Orchestrate initial issuer and private runtime from the azd provision hooks."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import ipaddress
import json
import re
import ssl
import time
from urllib.parse import urlsplit
from uuid import uuid4

from operations.firewall_ca_shared import REHEARSAL_INTERVAL_DAYS, SLOT_NAMES, certificate_entry
from .arm_response import DeploymentError, require_success, same_azure_location
from .helpers.certificate_jobs import _next_url, _response_execution_id
from .helpers.configuration import build_bicep_configuration
from .helpers.diagnostics import DiagnosticPreservationError, ensure_firewall_ca_logs
from .helpers.key_vault_naming import intermediate_ca_vault_name, root_ca_vault_name
from .helpers.portal_gateway import gateway_id
from .helpers.registry_naming import registry_name
from .helpers.subnet_names import subnet_resource_id
from .helpers.tags import resource_tags
from .helpers.waf_names import POLICY_KEYS, policy_id

GROUP_API = "2022-09-01"
DEPLOYMENT_API = "2022-09-01"
NETWORK_API = "2025-01-01"
ACR_API = "2025-11-01"
APP_API = "2025-01-01"
PURPOSE = "firewall-tls-inspection-ca"
INITIAL_REFERENCE = "firewall-ca-initial-reference"
ARTIFACT = "ghcr.io/hrkd83/egakumi-firewall-ca"
# Publish Firewall CA worker: https://github.com/hrkd83/egakumi/actions/runs/51480438827
WORKER_IMAGE_DIGEST = "sha256:2172977829032f61109733d74e073082c9c0b8d75235f22726861a1a4f62a7ea"


# A released image must be explicitly reviewed and pinned before enabling its additional permissions.
ROOT_ROTATION_DIGESTS: frozenset[str] = frozenset({
    "sha256:2172977829032f61109733d74e073082c9c0b8d75235f22726861a1a4f62a7ea",
})


def _rotation_enabled(config, digest):
    enabled = config.get("network", {}).get("firewallRootRotationEnabled", False)
    if type(enabled) is not bool:
        raise DeploymentError("network.firewallRootRotationEnabled must be a boolean")
    if enabled and (digest != WORKER_IMAGE_DIGEST or digest not in ROOT_ROTATION_DIGESTS):
        raise DeploymentError("Root rotation requires an approved Firewall CA job image digest")
    return enabled


def selected_image(config=None):
    _rotation_enabled(config or {}, WORKER_IMAGE_DIGEST)
    return f"{ARTIFACT}@{WORKER_IMAGE_DIGEST}", WORKER_IMAGE_DIGEST


def rehearsal_policy(trust):
    profile = trust.get("capacityProfile")
    interval = REHEARSAL_INTERVAL_DAYS.get(profile)
    if interval is None or trust.get("environmentName") != profile:
        return {}
    return {"intervalDays": interval}


def _deployment_outputs(properties):
    outputs = properties.get("outputs")
    if outputs is None:
        return {}
    if not isinstance(outputs, dict) or any(
        not isinstance(output, dict) or "value" not in output for output in outputs.values()
    ):
        raise DeploymentError("Firewall CA deployment returned invalid outputs")
    return {key: output["value"] for key, output in outputs.items()}


@dataclass(frozen=True, repr=False)
class _FailedRenewal:
    parameters: dict

    def require_matching_inputs(self, expected):
        # ARM omits secure values. Rebuild caTrust only from the validated initial receipt.
        saved = self.parameters
        if (set(saved) - {"caTrust"} != set(expected) - {"caTrust"}
                or any(not isinstance(item, dict) for item in saved.values())):
            raise DeploymentError("Cannot confirm the failed Firewall CA renewal parameters")
        for name, item in saved.items():
            if name == "caTrust" and "value" not in item and str(item.get("type")).casefold() == "secureobject":
                continue
            if ("value" not in item or type(item["value"]) is not type(expected[name])
                    or item["value"] != expected[name]):
                raise DeploymentError("The failed Firewall CA renewal used different parameters")


class FirewallCa:
    def __init__(self, config, transport, run, infra, private_file, protected_json):
        self.config = config
        self.arm = transport
        self.run = run
        self.templates = infra / "modules" / "firewall-ca"
        self.parameters = private_file
        self.protected_json = protected_json
        self.subscription = config["subscriptionId"]
        self.stem = config["resourceStem"]
        self.group = config["resourceGroupNames"]["svc"]
        self.subscription_id = f"/subscriptions/{self.subscription}"
        self.group_id = f"{self.subscription_id}/resourceGroups/{self.group}"
        self.id_group = config["resourceGroupNames"]["id"]
        self.id_group_id = f"{self.subscription_id}/resourceGroups/{self.id_group}"
        self.tags = {**resource_tags(config, "svc"), "purpose": PURPOSE}
        self.nw_group = config["resourceGroupNames"]["nw"]
        self.nw = f"{self.subscription_id}/resourceGroups/{self.nw_group}"
        self.monitor = f"{self.subscription_id}/resourceGroups/{config['resourceGroupNames']['monitor']}"
        net = f"{self.nw}/providers/Microsoft.Network"
        self.policy_id = f"{net}/firewallPolicies/afwp-{self.stem}"
        self.firewall_id = f"{net}/azureFirewalls/afw-{self.stem}"
        self.app_gateway_id = gateway_id(config)

    def _az(self, *args):
        return self.run(["az", *args, "--subscription", self.subscription, "--only-show-errors"])

    def _arm(self, method, resource_id, api, *, body=None, ok=(200,)):
        response = self.arm.request(method, f"{resource_id}?api-version={api}", body=body)
        body = require_success(response, "Firewall CA protected resource operation", allowed=ok)
        return {**body, "statusCode": response["statusCode"]}

    def _get_group(self):
        group = self._arm("GET", self.group_id, GROUP_API, ok=(200, 404))
        if group["statusCode"] == 404:
            return False
        if (group.get("id", "").casefold() != self.group_id.casefold()
                or any(group.get("tags", {}).get(name) != self.tags[name] for name in ("azd-product", "azd-env-name"))
                or group.get("tags", {}).get("module") != "svc"):
            raise DeploymentError("The existing service group has different ownership")
        return True

    def _deployment(self, name, *, subscription=False):
        scope = self.subscription_id if subscription else self.group_id
        resource = f"{scope}/providers/Microsoft.Resources/deployments/{name}"
        item = self._arm("GET", resource, DEPLOYMENT_API, ok=(200, 404))
        if item["statusCode"] == 404:
            return None
        properties = item.get("properties", {})
        if properties.get("provisioningState") != "Succeeded":
            if name == "firewall-ca-renewal":
                if (properties.get("provisioningState") in ("Failed", "Canceled")
                        and str(item.get("id")).casefold() == resource.casefold()
                        and properties.get("mode") == "Incremental"
                        and isinstance(properties.get("parameters"), dict)):
                    return _FailedRenewal(properties["parameters"])
                raise DeploymentError("The existing Firewall CA runtime deployment is unresolved")
            return None
        return _deployment_outputs(properties)

    def _deploy(self, name, file, *, group=None, subscription=False, **params):
        values = {"$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
                  "contentVersion": "1.0.0.0", "parameters": {k: {"value": v} for k, v in params.items()}}
        self.protected_json(self.parameters, values)
        try:
            scope = ("sub", "create", "--location", self.config["location"]) if subscription else (
                "group", "create", "--resource-group", group or self.group)
            deployment = self._az("deployment", *scope,
                                  "--name", name, "--template-file", str(self.templates / file),
                                  "--parameters", "@" + str(self.parameters), "--output", "json")
        finally:
            self.parameters.unlink(missing_ok=True)
        properties = deployment["properties"]
        if properties["provisioningState"] != "Succeeded":
            raise DeploymentError("Firewall CA deployment did not reach Succeeded")
        return _deployment_outputs(properties)

    def _seed(self, bootstrap):
        config = self.config
        vault_prefix = self.group_id + "/providers/Microsoft.KeyVault/vaults/"
        for field, name in (("root", root_ca_vault_name(self.stem)),
                            ("certificate", intermediate_ca_vault_name(self.stem))):
            if (bootstrap[f"{field}VaultUri"].rstrip("/") != f"https://{name}.vault.azure.net"
                    or bootstrap[f"{field}VaultResourceId"].casefold() != (vault_prefix + name).casefold()):
                raise DeploymentError("An unexpected Key Vault was returned by CA provisioning")
        firewall_identity = (self.id_group_id + "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/"
                             + f"id-{self.stem}-firewall-ca")
        if bootstrap["firewallIdentityResourceId"].casefold() != firewall_identity.casefold():
            raise DeploymentError("Unexpected dedicated Firewall CA identity")
        return {
            **{key: config[key] for key in ("tenantId", "subscriptionId", "productName", "environmentName", "location")},
            "capacityProfile": config.get("capacityProfile"),
            "policyId": self.policy_id, "firewallId": self.firewall_id, "appGatewayId": self.app_gateway_id,
            "firewallIdentityResourceId": bootstrap["firewallIdentityResourceId"],
            "certificateVaultUrl": bootstrap["certificateVaultUri"].rstrip("/"),
            "rootVaultUrl": bootstrap["rootVaultUri"].rstrip("/"),
            "rootKeyType": "RSA", "slotNames": SLOT_NAMES,
            "auditEnabled": "relay" in config["network"]["subnetPrefixes"],
        }

    def _shared_ids(self):
        stem = self.stem.replace("-", "")
        return {
            "certificateRegistryId": self.group_id + "/providers/Microsoft.ContainerRegistry/registries/" + registry_name(self.stem),
            "certificateStorageAccountId": self.group_id + "/providers/Microsoft.Storage/storageAccounts/st" + stem + "cert",
            "logAnalyticsResourceId": self.monitor + "/providers/Microsoft.OperationalInsights/workspaces/log-" + self.stem,
            "imagePullIdentityId": self.id_group_id + "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-" + self.stem + "-cert-pull",
        }

    def _shared_arguments(self, dependencies):
        expected = self._shared_ids()
        if any(not isinstance(dependencies.get(key), str) or dependencies[key].casefold() != identifier.casefold()
               for key, identifier in expected.items()):
            raise DeploymentError("Firewall CA dependencies do not match the shared environment resources")
        return {key: dependencies[key] for key in expected} | {"idResourceGroup": self.id_group}

    def _runtime(self, dependencies, name, phase, image, trust, **options):
        params = self._runtime_inputs(dependencies, phase, image, trust, **options)
        return self._deploy(name, "runtime.bicep", **params)

    def _runtime_inputs(self, dependencies, phase, image, trust, *, nonce="", probe=None, rehearsal=None,
                        gateway_waf_policies=(), existing_alert_routes=()):
        rotate = phase == "runtime" and _rotation_enabled(self.config, image.rsplit("@", 1)[-1])
        return dict(
            **self._shared_arguments(dependencies),
            location=self.config["location"], resourceStem=self.stem, ownershipTags=self.tags,
            phase=phase, workerImage=image, caTrust=trust, bootstrapNonce=nonce,
            existingAlertRoutes=list(existing_alert_routes),
            firewallPolicyResourceId=self.policy_id, firewallResourceId=self.firewall_id,
            appGatewayResourceId=self.app_gateway_id, probeTarget=probe or {}, rehearsal=rehearsal or {},
            rootRotationEnabled=rotate, gatewayWafPolicyNames=list(gateway_waf_policies) if rotate else [])

    def _owned(self, identifier, api, module, *, location=None, optional=False):
        """Only look up IDs derived from the selected configuration."""
        resource = self._arm("GET", identifier, api, ok=(200, 404) if optional else (200,))
        if optional and resource["statusCode"] == 404:
            if (resource.get("error") or {}).get("code") not in ("ResourceNotFound", "NotFound", "ContainerAppJobNotFound"):
                raise DeploymentError("Cannot confirm the absence of a Firewall CA job")
            return None
        tags = resource.get("tags")
        props = resource.get("properties")
        kind = identifier.split("/providers/")[1].rsplit("/", 1)[0]
        if (str(resource.get("id")).casefold() != identifier.casefold()
                or str(resource.get("type")).casefold() != kind.casefold()
                or not same_azure_location(resource.get("location"), location or self.config["location"])
                or not isinstance(tags, dict) or tags.get("module") != module
                or any(tags.get(key) != self.tags[key] for key in ("azd-product", "azd-env-name"))
                or not isinstance(props, dict) or props.get("provisioningState", "Succeeded") != "Succeeded"):
            raise DeploymentError("Firewall CA resource ownership or readiness could not be confirmed")
        return resource

    def _registry_properties(self, dependencies):
        registry_id = self._shared_arguments(dependencies)["certificateRegistryId"]
        registry = self._owned(registry_id, ACR_API, "svc")
        props = registry["properties"]
        registry_server = registry_id.rsplit("/", 1)[1] + ".azurecr.io"
        if (props.get("publicNetworkAccess") != "Disabled"
                or props.get("adminUserEnabled") is not False or props.get("anonymousPullEnabled") is not False
                or props.get("networkRuleBypassAllowedForTasks") is not False or props.get("loginServer") != registry_server):
            raise DeploymentError("Unexpected shared registry network or authentication settings")
        return props

    def _seal_registry(self, dependencies):
        props = self._registry_properties(dependencies)
        if props["networkRuleBypassOptions"] == "AzureServices":
            name = dependencies["certificateRegistryId"].rsplit("/", 1)[1]
            self._az("acr", "update", "--name", name, "--resource-group", self.group,
                     "--allow-trusted-services", "false", "--output", "none")
            props = self._registry_properties(dependencies)
        if props["networkRuleBypassOptions"] != "None":
            raise DeploymentError("The CA registry import exception was not removed")
        return props

    def _import(self, dependencies, source, digest):
        self._seal_registry(dependencies)
        name = dependencies["certificateRegistryId"].rsplit("/", 1)[1]
        try:
            self._az("acr", "update", "--name", name, "--resource-group", self.group,
                     "--allow-trusted-services", "true", "--output", "none")
            self._az("acr", "import", "--name", name, "--resource-group", self.group,
                     "--source", source, "--image", "firewall-ca:sha-" + digest.removeprefix("sha256:"),
                     "--force", "--output", "none")
        finally:
            self._seal_registry(dependencies)
        return f"{name}.azurecr.io/firewall-ca@{digest}"

    def _verify_shared_services(self, dependencies):
        resources = self._shared_arguments(dependencies)
        storage_id = resources["certificateStorageAccountId"]
        storage = self._owned(storage_id, "2025-01-01", "svc")
        settings = storage["properties"]
        if (settings.get("publicNetworkAccess") != "Disabled"
                or settings.get("allowSharedKeyAccess") is not False or settings.get("allowBlobPublicAccess") is not False
                or settings.get("supportsHttpsTrafficOnly") is not True
                or settings.get("networkAcls", {}).get("bypass") != "None"):
            raise DeploymentError("Unexpected shared certificate Storage authentication or network settings")
        self._owned(resources["logAnalyticsResourceId"], "2023-09-01", "monitor")
        identity = self._owned(resources["imagePullIdentityId"], "2023-01-31", "id")
        if not identity["properties"].get("principalId"):
            raise DeploymentError("The Firewall CA pull identity could not be verified")
        return self._seal_registry(dependencies)

    @staticmethod
    def _bootstrap_execution_id(execution, job_id, image, nonce):
        execution_id = _response_execution_id(execution, job_id)
        if not execution_id:
            return None
        containers = execution.get("properties", {}).get("template", {}).get("containers") or []
        if (len(containers) == 1 and containers[0].get("image") == image
                and [item.get("value") for item in (containers[0].get("env") or [])
                     if item.get("name") == "EGAKUMI_CA_BOOTSTRAP_NONCE"] == [nonce]):
            return execution_id
        return None

    def _execution_rows(self, job_id):
        root = job_id + "/executions"
        path = root + "?api-version=" + APP_API
        seen = set()
        for _ in range(20):
            if path in seen:
                break
            seen.add(path)
            response = require_success(self.arm.request("GET", path), "List Firewall CA Job executions", allowed=(200,))
            rows = response.get("value")
            if not isinstance(rows, list):
                raise DeploymentError("Invalid Firewall CA Job execution list")
            yield from rows
            if not response.get("nextLink"):
                return
            try:
                path = _next_url(response["nextLink"], root)
            except ValueError:
                raise DeploymentError("Invalid Firewall CA Job execution list location") from None
        raise DeploymentError("The Firewall CA Job execution list could not be checked in full")

    def _find_bootstrap_execution(self, job_id, image, nonce):
        matches = {}
        for row in self._execution_rows(job_id):
            execution_id = self._bootstrap_execution_id(row, job_id, image, nonce)
            if execution_id:
                matches[execution_id.casefold()] = execution_id
        if len(matches) > 1:
            raise DeploymentError("Multiple Firewall CA Job executions used the same bootstrap nonce")
        return next(iter(matches.values()), None)

    def _ran_current_image(self, job_id, image, created):
        for row in self._execution_rows(job_id):
            execution_id = _response_execution_id(row, job_id)
            if not execution_id or not isinstance(row.get("properties"), dict):
                raise DeploymentError("Unexpected Firewall CA execution scope")
            props = row["properties"]
            if props.get("status") != "Succeeded":
                continue
            try:
                started = datetime.fromisoformat(props["startTime"].replace("Z", "+00:00"))
                if started <= created or started > datetime.now(timezone.utc):
                    continue
            except (KeyError, ValueError, TypeError, AttributeError):
                raise DeploymentError("Invalid Firewall CA execution time") from None
            if not (props.get("template") or {}).get("containers"):
                detail = self._arm("GET", execution_id, APP_API)
                if (_response_execution_id(detail, job_id) != execution_id
                        or detail["properties"].get("status") != "Succeeded"
                        or detail["properties"].get("startTime") != props["startTime"]):
                    raise DeploymentError("Firewall CA execution changed during verification")
                props = detail["properties"]
            containers = (props.get("template") or {}).get("containers") or []
            if (isinstance(containers, list) and len(containers) == 1 and isinstance(containers[0], dict)
                    and containers[0].get("image") == image):
                return True
        return False

    def _runtime_image_in_use(self, dependencies, image, registry):
        # A deployment output alone cannot prove an image was pulled from
        # this generation of the registry, even when its name is unchanged.
        try:
            created = datetime.fromisoformat(registry["creationDate"].replace("Z", "+00:00"))
            if created.tzinfo is None or created > datetime.now(timezone.utc):
                raise ValueError()
        except (KeyError, ValueError, TypeError, AttributeError):
            raise DeploymentError("Cannot verify the current Firewall CA registry generation") from None
        environment = self.group_id + "/providers/Microsoft.App/managedEnvironments/cae-" + self.stem + "-firewall-ca"
        pull = dependencies["imagePullIdentityId"].casefold()
        jobs = []
        for kind in ("scheduler", "issuer", "applier"):
            name = f"caj-{self.stem}-ca-{kind}"
            if len(name) > 31:
                name = f"caj-{self.stem}-{kind}"
            job_id = self.group_id + "/providers/Microsoft.App/jobs/" + name
            job = self._owned(job_id, APP_API, "svc", optional=True)
            if job is None:
                continue
            runner = (self.id_group_id + "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-"
                      + self.stem + "-ca-" + kind)
            props = job["properties"]
            config = props.get("configuration") or {}
            registries = config.get("registries") or []
            containers = (props.get("template") or {}).get("containers") or []
            assigned = (job.get("identity") or {}).get("userAssignedIdentities")
            if (job["tags"].get("purpose") != PURPOSE or props.get("provisioningState") != "Succeeded"
                    or str(props.get("environmentId")).casefold() != environment.casefold()
                    or not isinstance(assigned, dict) or {k.casefold() for k in assigned} != {runner.casefold(), pull}
                    or config.get("triggerType") != "Schedule"
                    or not isinstance(registries, list) or len(registries) != 1 or not isinstance(registries[0], dict)
                    or registries[0].get("username") or registries[0].get("passwordSecretRef")
                    or str(registries[0].get("identity")).casefold() != pull
                    or registries[0].get("server") != registry["loginServer"]
                    or not isinstance(containers, list) or len(containers) != 1 or not isinstance(containers[0], dict)
                    or containers[0].get("name") != "worker"
                    or containers[0].get("args") != ["-B", "/app/firewall_ca_worker.py", kind]):
                raise DeploymentError("Unexpected Firewall CA scheduled job ownership or configuration")
            if containers[0].get("image") == image:
                jobs.append(job_id)
        return len(jobs) == 3 and all(self._ran_current_image(job, image, created) for job in jobs)

    def _run_bootstrap(self, job_id, image, nonce):
        start = self.arm.request("POST", job_id + "/start?api-version=" + APP_API)
        start_body = require_success(start, "Start the initial Firewall CA Job", allowed=(200, 202))
        execution_id = _response_execution_id(start_body, job_id)
        if not execution_id and isinstance(start_body, dict) and not {"id", "name"} & start_body.keys():
            # A 202 Location can point to an opaque ARM operation. Only use an exact execution URL.
            for name, location in (start.get("headers") or {}).items():
                if name.casefold() != "location" or not isinstance(location, str):
                    continue
                try:
                    parsed = urlsplit(location)
                    if parsed.scheme == "https" and parsed.netloc.casefold() == "management.azure.com" and not parsed.fragment:
                        execution_id = _response_execution_id({"id": parsed.path}, job_id)
                except ValueError:
                    pass
                break

        deadline = time.monotonic() + 1200
        execution_succeeded = False
        while time.monotonic() < deadline:
            if not execution_id:
                execution_id = self._find_bootstrap_execution(job_id, image, nonce)
            if execution_id and not execution_succeeded:
                result = self._arm("GET", execution_id, APP_API, ok=(200, 404))
                if result["statusCode"] == 200:
                    observed = self._bootstrap_execution_id(result, job_id, image, nonce)
                    if not observed or observed.casefold() != execution_id.casefold():
                        raise DeploymentError("The initial Firewall CA Job execution did not match the started attempt")
                    state = result["properties"].get("status")
                    if state in ("Failed", "Stopped", "Degraded", "Canceled", "Cancelled"):
                        reason = result["properties"].get("reason")
                        detail = f", {reason}" if reason in ("BackoffLimitExceeded", "DeadlineExceeded") else ""
                        raise DeploymentError(f"The initial Firewall CA Job execution ended ({state}{detail}). Check the job logs.")
                    execution_succeeded = state == "Succeeded"
            if execution_succeeded:
                receipt = self._deployment(INITIAL_REFERENCE)
                if receipt:
                    value = receipt["reference"]
                    if value.get("bootstrapNonce") == nonce and "trust" in value:
                        return value
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(15, remaining))
        if execution_succeeded:
            raise DeploymentError("The initial Firewall CA Job succeeded but its authorized receipt was not confirmed within 20 minutes")
        raise DeploymentError("The exact initial Firewall CA Job execution did not reach Succeeded within 20 minutes")

    def _verify_initial(self, reference, seed):
        try:
            trust = reference["trust"]
            active = certificate_entry(reference["active"], seed["certificateVaultUrl"])
            data = base64.b64decode(trust["rootCaData"], validate=True)
        except (ValueError, TypeError, KeyError, RuntimeError):
            raise DeploymentError("Invalid protected initial Firewall CA receipt") from None
        root_version = re.escape(seed["rootVaultUrl"] + "/keys/firewall-inspection-root-ca/") + "[0-9a-f]{32}"
        if (any(trust.get(name) != value for name, value in seed.items()) or active["slot"] != "a"
                or set(trust) != {*seed, "rootCaData", "rootSha256", "rootKeyId"}
                or not isinstance(trust.get("rootKeyId"), str) or not re.fullmatch(root_version, trust["rootKeyId"])
                or sha256(data).hexdigest() != trust.get("rootSha256")):
            raise DeploymentError("The initial Firewall CA receipt does not match the selected ownership")
        return trust, active

    def _network_dependencies(self, recorded):
        # Keep the original subnet as an ownership check. Derive all new
        # destinations from the selected configuration and verify them in ARM.
        worker = subnet_resource_id(self.config, "inspection")
        pep = subnet_resource_id(self.config, "pep")
        if (not isinstance(recorded, dict)
                or str(recorded.get("workerSubnetResourceId")).casefold() != worker.casefold()):
            raise DeploymentError("Firewall CA prerequisite record returned a different subnet")
        net = self.nw + "/providers/Microsoft.Network/"
        ids = {
            **self._shared_ids(),
            "virtualNetworkResourceId": worker.rsplit("/subnets/", 1)[0],
            "privateEndpointSubnetResourceId": pep,
            "vaultPrivateDnsZoneResourceId": net + "privateDnsZones/privatelink.vaultcore.azure.net",
            "workerSubnetResourceId": worker,
            "workerSubnetPrefix": self.config["network"]["subnetPrefixes"]["inspection"],
            "workerRouteTableResourceId": net + "routeTables/rt-" + self.stem + "-inspection",
            "workerNetworkSecurityGroupResourceId": net + "networkSecurityGroups/nsg-" + self.stem + "-inspection",
            "registryPrivateEndpointResourceId": net + "privateEndpoints/pep-" + self.stem + "-acr",
            "blobPrivateEndpointResourceId": net + "privateEndpoints/pep-" + self.stem + "-certificate-blob",
        }
        for key in ("virtualNetworkResourceId", "workerRouteTableResourceId", "workerNetworkSecurityGroupResourceId"):
            self._owned(ids[key], NETWORK_API, "nw")
        self._owned(ids["vaultPrivateDnsZoneResourceId"], "2024-06-01", "nw", location="global")
        for role, identifier in (("inspection", worker), ("pep", pep)):
            subnet = self._arm("GET", identifier, NETWORK_API)
            props = subnet.get("properties")
            if (str(subnet.get("id")).casefold() != identifier.casefold() or not isinstance(props, dict)
                    or props.get("addressPrefix") != self.config["network"]["subnetPrefixes"][role]
                    or props.get("provisioningState") != "Succeeded"):
                raise DeploymentError("Firewall CA subnet differs from the selected address plan")
            if role == "inspection":
                for field, key in (("routeTable", "workerRouteTableResourceId"),
                                   ("networkSecurityGroup", "workerNetworkSecurityGroupResourceId")):
                    if str((props.get(field) or {}).get("id")).casefold() != ids[key].casefold():
                        raise DeploymentError("Firewall CA subnet has unexpected network bindings")
        for group, target in (("registry", "certificateRegistryId"), ("blob", "certificateStorageAccountId")):
            endpoint = self._owned(ids[group + "PrivateEndpointResourceId"], NETWORK_API, "nw")["properties"]
            links = endpoint.get("privateLinkServiceConnections")
            if (not isinstance(links, list) or len(links) != 1 or not isinstance(links[0], dict)
                    or endpoint.get("manualPrivateLinkServiceConnections")
                    or str((endpoint.get("subnet") or {}).get("id")).casefold() != pep.casefold()):
                raise DeploymentError("Unexpected Firewall CA private endpoint configuration")
            link = links[0].get("properties") or {}
            if (str(link.get("privateLinkServiceId")).casefold() != ids[target].casefold()
                    or link.get("groupIds") != [group]
                    or (link.get("privateLinkServiceConnectionState") or {}).get("status") != "Approved"):
                raise DeploymentError("Unverified Firewall CA private endpoint destination")
        return ids

    def _prerequisites(self, diagnostics=None):
        name = f"{self.stem}-firewall-ca-prerequisites"
        prior = self._deployment(name, subscription=True)
        if prior is not None:
            return self._network_dependencies(prior.get("dependencies"))
        if diagnostics is None:
            raise DeploymentError("The verified Firewall CA infrastructure preparation is missing")
        net = self.nw + "/providers/Microsoft.Network"

        def existing(kind, name):
            item = self._arm("GET", f"{net}/{kind}/{name}", NETWORK_API, ok=(200, 404))
            if item["statusCode"] == 404:
                return None
            if (item["id"].casefold() != f"{net}/{kind}/{name}".casefold()
                    or any(item.get("tags", {}).get(key) != self.tags[key] for key in ("azd-product", "azd-env-name"))):
                raise DeploymentError("An existing Firewall CA network dependency has different ownership")
            return item

        vnet = existing("virtualNetworks", f"vnet-{self.stem}")
        subnets = [item["name"] for item in vnet["properties"]["subnets"]] if vnet else []

        return self._deploy(
            name, "prerequisites.bicep", subscription=True,
            configuration=build_bicep_configuration(self.config), diagnosticSettingProperties=diagnostics,
            createVirtualNetwork=vnet is None, existingSubnetNames=subnets,
            existingNetworkSecurityGroupNames=[name for name in (f"nsg-{self.stem}-pep", f"nsg-{self.stem}-inspection")
                                               if existing("networkSecurityGroups", name)],
            existingRouteTableNames=[name for name in (f"rt-{self.stem}-inspection",) if existing("routeTables", name)],
        )["dependencies"]

    def prepare(self, image, diagnostics, *, initial_role_retry=None):
        source, digest = image
        previous_runtime = self._renewal_receipt(digest)
        if not self._get_group():
            raise DeploymentError("Create the shared resource groups before Firewall CA provisioning")
        dependencies = self._prerequisites(diagnostics)
        self._verify_shared_services(dependencies)
        bootstrap = self._deployment("firewall-ca-bootstrap") or self._deploy(
            "firewall-ca-bootstrap", "bootstrap.bicep", location=self.config["location"],
            resourceStem=self.stem, ownershipTags=self.tags, workerSubnetId=dependencies["workerSubnetResourceId"],
            **self._shared_arguments(dependencies),
        )
        seed = self._seed(bootstrap)
        try:
            ensure_firewall_ca_logs(self.config, self.arm)
        except DiagnosticPreservationError as error:
            raise DeploymentError(str(error)) from None
        previous = self._deployment(INITIAL_REFERENCE)
        if previous is None or "trust" not in previous["reference"]:
            if previous_runtime is not None:
                raise DeploymentError("Initial trust cannot be recreated for an existing Firewall CA runtime")
            self._deploy("firewall-ca-private-links", "private-endpoints.bicep", group=self.nw_group,
                         resourceStem=self.stem, location=self.config["location"], ownershipTags={**self.tags, "module": "nw"},
                         rootVaultResourceId=bootstrap["rootVaultResourceId"],
                         certificateVaultResourceId=bootstrap["certificateVaultResourceId"],
                         **{key: dependencies[key] for key in (
                             "privateEndpointSubnetResourceId", "vaultPrivateDnsZoneResourceId", "workerSubnetPrefix",
                             "workerNetworkSecurityGroupResourceId", "registryPrivateEndpointResourceId", "blobPrivateEndpointResourceId",
                         )})
            image_ref = self._import(dependencies, source, digest)
            nonce = uuid4().hex
            self._deploy(INITIAL_REFERENCE, "initial-reference.bicep", initialReference={"bootstrapNonce": nonce})
            ready = self._runtime(dependencies, "firewall-ca-first-job", "bootstrap", image_ref, seed, nonce=nonce)
            job_id = ready["bootstrapJobResourceId"]
            name = f"caj-{self.stem}-ca-bootstrap"
            if len(name) > 31:
                name = f"caj-{self.stem}-bootstrap"
            if job_id.casefold() != (self.group_id + "/providers/Microsoft.App/jobs/" + name).casefold():
                raise DeploymentError("Invalid initial Firewall CA Job reference")
            reference = self._run_bootstrap(job_id, image_ref, nonce)
        else:
            reference = previous["reference"]
        trust, active = self._verify_initial(reference, seed)
        self._cleanup_bootstrap(bootstrap)
        policy = self._arm("GET", self.policy_id, NETWORK_API, ok=(200, 404))
        create = policy["statusCode"] == 404
        if create and previous_runtime is not None:
            raise DeploymentError("The CA state belongs to a previously provisioned Firewall. Preserve it and use a new deployment environment.")
        if not create:
            active = self._live_pin(policy, seed)
        public_root = self.ingress_root(trust["rootCaData"], allow_new=previous_runtime is None,
                                        initial_role_retry=initial_role_retry)
        return {"managedIdentityResourceId": seed["firewallIdentityResourceId"], "rootCaData": public_root,
                "intermediateCaSecretId": active["secretId"], "intermediateCaName": SLOT_NAMES[active["slot"]],
                "createPolicy": create}

    def _renewal_receipt(self, digest, *, resume=False):
        rotate = _rotation_enabled(self.config, digest)
        previous = self._deployment("firewall-ca-renewal")
        if isinstance(previous, _FailedRenewal):
            if not resume:
                raise DeploymentError("Resume the failed Firewall CA runtime with finish-firewall-ca")
            return previous
        if previous and previous.get("rootRotationActive") and not rotate:
            raise DeploymentError("Confirm the live CA generation and retire the additional IAM grants before disabling root rotation")
        return previous

    def _owned_gateway(self, *, allow_new=False, initial_role_retry=None):
        gateway = self._arm("GET", self.app_gateway_id, NETWORK_API, ok=(200, 404))
        if allow_new and gateway["statusCode"] == 404:
            return None
        status = gateway.get("properties", {}).get("provisioningState")
        if (str(gateway.get("id")).casefold() != self.app_gateway_id.casefold()
                or str(gateway.get("type")).casefold() != "microsoft.network/applicationgateways"
                or str(gateway.get("location")).casefold() != self.config["location"].casefold()
                or any((gateway.get("tags") or {}).get(key) != self.tags[key] for key in ("azd-product", "azd-env-name"))
                or (status != "Succeeded" and not (status == "Failed" and allow_new and initial_role_retry))):
            raise DeploymentError("The existing gateway ownership or readiness cannot be confirmed")
        if status == "Failed":
            identity = self.id_group_id + "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-" + self.stem + "-certificate"
            assigned = gateway.get("identity", {}).get("userAssignedIdentities") or {}
            certificates = gateway["properties"].get("sslCertificates") or []
            if (str(initial_role_retry.get("certificateIdentityId")).casefold() != identity.casefold()
                    or {key.casefold() for key in assigned} != {identity.casefold()}
                    or not initial_role_retry.get("keyVaultCertificateSecretId")
                    or len(certificates) != 1
                    or certificates[0].get("properties", {}).get("keyVaultSecretId")
                    != initial_role_retry["keyVaultCertificateSecretId"]):
                raise DeploymentError("The failed initial Gateway certificate binding is unconfirmed")
        return gateway

    def ingress_root(self, prepared_root, *, allow_new=None, initial_role_retry=None):
        """Preserve the live single root, including on retries with old generated parameters."""
        if allow_new is None:
            allow_new = self._renewal_receipt(WORKER_IMAGE_DIGEST) is None
        gateway = self._owned_gateway(allow_new=allow_new, initial_role_retry=initial_role_retry)
        if gateway is None:
            return prepared_root
        current = self._gateway_root(gateway)
        if gateway["properties"]["provisioningState"] == "Failed" and current != prepared_root:
            raise DeploymentError("The failed initial Gateway does not trust the prepared root")
        return current

    def _gateway_root(self, gateway):
        expected = (self.app_gateway_id + "/trustedRootCertificates/firewall-inspection-root").casefold()
        try:
            props = gateway["properties"]
            root, = props["trustedRootCertificates"]
            data = root["properties"]["data"]
            if (root["name"] != "firewall-inspection-root" or root["id"].casefold() != expected
                    or root["properties"].get("keyVaultSecretId") or not isinstance(data, str)):
                raise ValueError()
            der = base64.b64decode(data, validate=True)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(cadata=der)
            if (not der or context.get_ca_certs(binary_form=True) != [der]
                    or base64.b64encode(der).decode("ascii") != data):
                raise ValueError()
            settings = props["backendHttpSettingsCollection"]
            if sorted(item["name"] for item in settings) != ["behttp-apim", "behttp-portal"]:
                raise ValueError()
            for item in settings:
                backend = item["properties"]
                if (backend.get("protocol") != "Https" or backend.get("port") != 443
                        or any(backend.get(k, True) is not True for k in ("validateCertChainAndExpiry", "validateSNI"))
                        or [ref["id"].casefold() for ref in backend["trustedRootCertificates"]] != [expected]):
                    raise ValueError()
        except (KeyError, AttributeError, TypeError, OSError, ValueError):
            raise DeploymentError("Cannot redeploy during a root transition or with unconfirmed gateway trust") from None
        return data

    def _gateway_waf_policies(self, plan):
        """Only previously attached, locally owned WAF policies may receive linked-resource permissions."""
        expected_identity = self.id_group_id + "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-" + self.stem + "-certificate"
        expected_ip = self.nw + "/providers/Microsoft.Network/publicIPAddresses/pip-agw-" + self.stem
        expected_subnet = subnet_resource_id(self.config, "agw")
        gateway = self._owned_gateway()
        self._gateway_root(gateway)
        props = gateway["properties"]
        try:
            ip_config, = props["gatewayIPConfigurations"]
            frontend, = props["frontendIPConfigurations"]
            if (set(k.casefold() for k in gateway["identity"]["userAssignedIdentities"]) != {expected_identity.casefold()}
                    or ip_config["properties"]["subnet"]["id"].casefold() != expected_subnet.casefold()
                    or frontend["properties"]["publicIPAddress"]["id"].casefold() != expected_ip.casefold()
                    or any(plan[name].casefold() != value.casefold() for name, value in (
                        ("subnetId", expected_subnet), ("publicIpId", expected_ip), ("certificateIdentityId", expected_identity)))):
                raise ValueError()
            portal, = (item["properties"] for item in props["backendHttpSettingsCollection"]
                       if item["name"] == "behttp-portal")
            pool, = (item["properties"] for item in props["backendAddressPools"] if item["name"] == "bepool-portal")
            peer, = pool["backendAddresses"]
            if (portal["hostName"].casefold() != plan["portalBackendHost"].casefold()
                    or peer["ipAddress"] != plan["portalBackendIp"]):
                raise ValueError()
            ids = (policy_id(self.config, key) for key in POLICY_KEYS)
            allowed = {identifier.casefold(): identifier.rsplit("/", 1)[1] for identifier in ids}
            policies = set()

            def collect(value):
                if isinstance(value, list):
                    for child in value:
                        collect(child)
                elif isinstance(value, dict):
                    if "firewallPolicy" in value:
                        policies.add(allowed[value["firewallPolicy"]["id"].casefold()])
                    for child in value.values():
                        collect(child)

            collect(props)
            if (plan["skuName"] == "WAF_v2") != bool(policies):
                raise ValueError()
        except (KeyError, AttributeError, TypeError, ValueError):
            raise DeploymentError("Unexpected Gateway identity, subnet, frontend IP, Portal or WAF binding") from None
        return sorted(policies)

    def _live_pin(self, policy, seed):
        props = policy["properties"]
        identities = policy.get("identity", {}).get("userAssignedIdentities", {})
        ca = props.get("transportSecurity", {}).get("certificateAuthority", {})
        url = seed["certificateVaultUrl"]
        slot = next((slot for slot, name in SLOT_NAMES.items() if name == ca.get("name")), None)
        if (policy.get("id", "").casefold() != self.policy_id.casefold()
                or props.get("provisioningState") != "Succeeded"
                or {key.casefold() for key in identities} != {seed["firewallIdentityResourceId"].casefold()}
                or not slot or not re.fullmatch(re.escape(f"{url}/secrets/{SLOT_NAMES[slot]}/") + r"[0-9a-f]{32}",
                                                ca.get("keyVaultSecretId", ""))):
            raise DeploymentError("The existing live Firewall Policy does not use the owned A/B CA")
        return {"slot": slot, "secretId": ca["keyVaultSecretId"]}

    def _cleanup_bootstrap(self, bootstrap):
        ready = self._deployment("firewall-ca-first-job")
        if not ready:
            raise DeploymentError("Initial job deployment identity and access receipts unavailable")
        job = ready["bootstrapJobResourceId"]
        self._delete_and_confirm(job, "2025-01-01")
        vault = bootstrap["certificateVaultResourceId"]
        url = f"{vault}/accessPolicies/remove"
        principal = ready["bootstrapIdentityPrincipalId"].casefold()

        def bootstrap_access_present():
            current = self._arm("GET", vault, "2026-02-01")
            return any(item["objectId"].casefold() == principal for item in current["properties"]["accessPolicies"])

        if bootstrap_access_present():
            self._arm("PUT", url, "2026-02-01", body={
                "properties": {"accessPolicies": [{
                    "tenantId": self.config["tenantId"], "objectId": ready["bootstrapIdentityPrincipalId"],
                    "permissions": {"certificates": ["Get", "Create"]},
                }]},
            }, ok=(200, 201))
            if bootstrap_access_present():
                raise DeploymentError("The temporary Firewall CA Key Vault access policy was not removed")
        for key in ("bootstrapSignerRoleAssignmentId", "bootstrapStateRoleAssignmentId", "bootstrapReceiptRoleAssignmentId"):
            self._delete_and_confirm(ready[key], "2022-04-01")
        for key in ("bootstrapSignerRoleDefinitionId", "bootstrapReceiptRoleDefinitionId"):
            self._delete_and_confirm(ready[key], "2022-04-01")
        self._delete_and_confirm(ready["bootstrapIdentityResourceId"], "2023-01-31")

    def _delete_and_confirm(self, resource_id, api):
        self._arm("DELETE", resource_id, api, ok=(200, 202, 204, 404))
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            if self._arm("GET", resource_id, api, ok=(200, 404))["statusCode"] == 404:
                return
            time.sleep(5)
        raise DeploymentError("Firewall CA resource deletion could not be confirmed")

    def deploy_renewal(self, image, outputs, *, existing_alert_routes=()):
        rotate = _rotation_enabled(self.config, image[1])
        previous_runtime = self._renewal_receipt(image[1], resume=True)
        bootstrap = self._deployment("firewall-ca-bootstrap")
        dependencies = self._prerequisites()
        failed = isinstance(previous_runtime, _FailedRenewal)
        registry = self._registry_properties(dependencies) if failed else self._verify_shared_services(dependencies)
        reference = self._deployment(INITIAL_REFERENCE)
        if not bootstrap or not reference:
            raise DeploymentError("Initial Firewall CA setup is required before deploying renewal")
        seed = self._seed(bootstrap)
        trust, _ = self._verify_initial(reference["reference"], seed)
        rehearsal = rehearsal_policy(trust)
        self._live_pin(self._arm("GET", self.policy_id, NETWORK_API), seed)
        plan = outputs["gatewayPlan"]
        path = "/__egakumi_audit_health" if trust["auditEnabled"] else "/status-0123456789abcdef"
        host = plan["auditBackendHost"] if trust["auditEnabled"] else plan["apimHostName"]
        ip = plan["auditBackendIp"] if trust["auditEnabled"] else plan["apimPrivateIp"]
        subnets = self.config["network"]["subnetPrefixes"]
        backend_network = ipaddress.IPv4Network(subnets["relay" if trust["auditEnabled"] else "apim"])
        if (not isinstance(host, str) or len(host) > 253
                or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}", host)
                or ipaddress.IPv4Address(ip) not in backend_network):
            raise DeploymentError("Firewall CA probe is outside the expected private backend")
        portal_probe = {}
        gateway_waf_policies = []
        if rotate:
            portal_host, portal_ip = plan["portalBackendHost"], plan["portalBackendIp"]
            portal_network = ipaddress.IPv4Network(subnets["portal"])
            if (not isinstance(portal_host, str) or len(portal_host) > 253
                    or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}", portal_host)
                    or ipaddress.IPv4Address(portal_ip) not in portal_network):
                raise DeploymentError("Firewall CA Portal probe is outside the expected private backend")
            portal_probe = {"host": portal_host, "ip": portal_ip}
            gateway_waf_policies = self._gateway_waf_policies(plan)
        firewall = self._arm("GET", self.firewall_id, NETWORK_API)
        firewall_ip, = (item["properties"]["privateIPAddress"] for item in firewall["properties"]["ipConfigurations"])
        probe = {"url": "https://" + host + path, "ip": ip, "subnetPrefix": str(backend_network),
                 "expectedBody": "" if trust["auditEnabled"] else None}
        if rotate:
            probe["portal"] = {"url": "https://" + portal_host + "/api/health",
                               "ip": portal_ip, "subnetPrefix": str(portal_network)}
        image_ref = f"{registry['loginServer']}/firewall-ca@{image[1]}"
        if failed:
            if not self._get_group():
                raise DeploymentError("Cannot resume Firewall CA renewal without the owned service group")
            if not rotate:
                self._gateway_root(self._owned_gateway())
            previous_runtime.require_matching_inputs(self._runtime_inputs(
                dependencies, "runtime", image_ref, trust, probe=probe, rehearsal=rehearsal,
                gateway_waf_policies=gateway_waf_policies, existing_alert_routes=existing_alert_routes))
            self._verify_shared_services(dependencies)
        reuse = not failed and self._runtime_image_in_use(dependencies, image_ref, registry)
        self._deploy("firewall-ca-probe", "probe.bicep", group=self.nw_group,
                     firewallPolicyId=self.policy_id, firewallIp=firewall_ip,
                     workerRouteTableId=dependencies["workerRouteTableResourceId"],
                     workerNsgId=dependencies["workerNetworkSecurityGroupResourceId"],
                     workerSubnetPrefix=dependencies["workerSubnetPrefix"], probeIp=ip, probeHost=host, probePath=path,
                     portalProbe=portal_probe)
        if not reuse:
            image_ref = self._import(dependencies, *image)
        self._runtime(dependencies, "firewall-ca-renewal", "runtime", image_ref, trust, probe=probe, rehearsal=rehearsal,
                      gateway_waf_policies=gateway_waf_policies, existing_alert_routes=existing_alert_routes)
