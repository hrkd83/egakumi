"""Orchestrate initial issuer and private runtime from the azd provision hooks."""
from __future__ import annotations

import base64
from hashlib import sha256
import ipaddress
import json
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4

from operations.firewall_ca_shared import REHEARSAL_INTERVAL_DAYS, SLOT_NAMES, certificate_entry
from .arm_response import DeploymentError, require_success
from .helpers.certificate_jobs import _next_url, _response_execution_id
from .helpers.configuration import build_bicep_configuration
from .helpers.diagnostics import DiagnosticPreservationError, ensure_firewall_ca_logs
from .helpers.key_vault_naming import intermediate_ca_vault_name, root_ca_vault_name
from .helpers.portal_gateway import gateway_id

GROUP_API = "2022-09-01"
DEPLOYMENT_API = "2022-09-01"
NETWORK_API = "2025-01-01"
ACR_API = "2025-11-01"
APP_API = "2025-01-01"
PURPOSE = "firewall-tls-inspection-ca"
INITIAL_REFERENCE = "firewall-ca-initial-reference"
ARTIFACT = "ghcr.io/hrkd83/egakumi-firewall-ca"
# Publish Firewall CA worker: https://github.com/hrkd83/egakumi/actions/runs/47052296492
WORKER_IMAGE_DIGEST = "sha256:29b7e7e11e4ee38b2bb7c436904fcdf20ef9f72525e69e03cc12bb89cac319d2"


def selected_image():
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
        self.tags = {"product": config["productName"], "environment": config["environmentName"],
                     "azd-env-name": config["environmentName"], "purpose": PURPOSE}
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
                or any(group.get("tags", {}).get(name) != self.tags[name] for name in ("product", "environment"))
                or group.get("tags", {}).get("layer") != "svc"):
            raise DeploymentError("The existing service group has different ownership")
        return True

    def _deployment(self, name, *, subscription=False):
        scope = self.subscription_id if subscription else self.group_id
        item = self._arm("GET", f"{scope}/providers/Microsoft.Resources/deployments/{name}",
                         DEPLOYMENT_API, ok=(200, 404))
        if item["statusCode"] == 404:
            return None
        properties = item.get("properties", {})
        if properties.get("provisioningState") != "Succeeded":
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
            "auditEnabled": "audit" in config["network"]["subnetPrefixes"],
        }

    def _shared_arguments(self, dependencies):
        stem = self.stem.replace("-", "")
        expected = {
            "certificateRegistryId": self.group_id + "/providers/Microsoft.ContainerRegistry/registries/acr" + stem,
            "certificateStorageAccountId": self.group_id + "/providers/Microsoft.Storage/storageAccounts/st" + stem + "cert",
            "logAnalyticsResourceId": self.monitor + "/providers/Microsoft.OperationalInsights/workspaces/law-" + self.stem,
            "imagePullIdentityId": self.id_group_id + "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-" + self.stem + "-cert-pull",
        }
        if any(not isinstance(dependencies.get(key), str) or dependencies[key].casefold() != identifier.casefold()
               for key, identifier in expected.items()):
            raise DeploymentError("Firewall CA dependencies do not match the shared environment resources")
        return {key: dependencies[key] for key in expected} | {"idResourceGroup": self.id_group}

    def _runtime(self, dependencies, name, phase, image, trust, *, nonce="", probe=None, rehearsal=None):
        return self._deploy(name, "runtime.bicep",
                            **self._shared_arguments(dependencies),
                            location=self.config["location"], resourceStem=self.stem, ownershipTags=self.tags,
                            phase=phase, workerImage=image, caTrust=trust, bootstrapNonce=nonce,
                            firewallPolicyResourceId=self.policy_id, firewallResourceId=self.firewall_id,
                            appGatewayResourceId=self.app_gateway_id, probeTarget=probe or {},
                            rehearsal=rehearsal or {},
                            operationsActionGroupResourceId=(
                                f"{self.monitor}/providers/Microsoft.Insights/actionGroups/ag-{self.stem}-ops"
                                if phase == "runtime" else ""
                            ))

    def _registry_properties(self, dependencies):
        registry_id = self._shared_arguments(dependencies)["certificateRegistryId"]
        registry = self._arm("GET", registry_id, ACR_API)
        props = registry["properties"]
        registry_server = registry_id.rsplit("/", 1)[1] + ".azurecr.io"
        if (registry["id"].casefold() != registry_id.casefold() or props["publicNetworkAccess"] != "Disabled"
                or props["adminUserEnabled"] is not False or props["anonymousPullEnabled"] is not False
                or props["networkRuleBypassAllowedForTasks"] is not False or props["loginServer"] != registry_server
                or any(registry.get("tags", {}).get(key) != self.tags[key] for key in ("product", "environment"))):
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
        self._seal_registry(dependencies)
        storage_id = resources["certificateStorageAccountId"]
        storage = self._arm("GET", storage_id, "2025-01-01")
        settings = storage["properties"]
        if (storage["id"].casefold() != storage_id.casefold()
                or settings.get("publicNetworkAccess") != "Disabled"
                or settings.get("allowSharedKeyAccess") is not False or settings.get("allowBlobPublicAccess") is not False
                or settings.get("supportsHttpsTrafficOnly") is not True
                or settings.get("networkAcls", {}).get("bypass") != "None"):
            raise DeploymentError("Unexpected shared certificate Storage authentication or network settings")
        workspace_id = resources["logAnalyticsResourceId"]
        workspace = self._arm("GET", workspace_id, "2023-09-01")
        if workspace["id"].casefold() != workspace_id.casefold():
            raise DeploymentError("The selected monitoring workspace could not be verified")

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

    def _find_bootstrap_execution(self, job_id, image, nonce):
        root = job_id + "/executions"
        path = root + "?api-version=" + APP_API
        seen = set()
        matches = {}
        for _ in range(20):
            if path in seen:
                break
            seen.add(path)
            response = require_success(self.arm.request("GET", path), "List Firewall CA Job executions", allowed=(200,))
            rows = response.get("value", [])
            if not isinstance(rows, list):
                raise DeploymentError("Invalid Firewall CA Job execution list")
            for row in rows:
                execution_id = self._bootstrap_execution_id(row, job_id, image, nonce)
                if execution_id:
                    matches[execution_id.casefold()] = execution_id
            if not response.get("nextLink"):
                if len(matches) > 1:
                    raise DeploymentError("Multiple Firewall CA Job executions used the same bootstrap nonce")
                return next(iter(matches.values()), None)
            try:
                path = _next_url(response["nextLink"], root)
            except ValueError:
                raise DeploymentError("Invalid Firewall CA Job execution list location") from None
        raise DeploymentError("The Firewall CA Job execution list could not be checked in full")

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

    def _prerequisites(self, diagnostics=None):
        name = f"{self.stem}-firewall-ca-prerequisites"
        prior = self._deployment(name, subscription=True)
        if prior is not None:
            dependencies = prior["dependencies"]
            worker_subnet = dependencies["workerSubnetResourceId"]
            expected_subnet = self.nw + f"/providers/Microsoft.Network/virtualNetworks/vnet-{self.stem}/subnets/FirewallCaJobSubnet"
            if not isinstance(worker_subnet, str) or worker_subnet.casefold() != expected_subnet.casefold():
                raise DeploymentError("Firewall CA prerequisite record returned a different subnet")
            subnet = self._arm("GET", worker_subnet, NETWORK_API)
            if (subnet["id"].casefold() != expected_subnet.casefold()
                    or subnet["properties"].get("addressPrefix") != self.config["network"]["subnetPrefixes"]["firewallCa"]):
                raise DeploymentError("Firewall CA subnet differs from the selected address plan")
            return dependencies
        if diagnostics is None:
            raise DeploymentError("The verified Firewall CA infrastructure preparation is missing")
        net = self.nw + "/providers/Microsoft.Network"

        def existing(kind, name):
            item = self._arm("GET", f"{net}/{kind}/{name}", NETWORK_API, ok=(200, 404))
            if item["statusCode"] == 404:
                return None
            if (item["id"].casefold() != f"{net}/{kind}/{name}".casefold()
                    or any(item.get("tags", {}).get(key) != self.tags[key] for key in ("product", "environment"))):
                raise DeploymentError("An existing Firewall CA network dependency has different ownership")
            return item

        vnet = existing("virtualNetworks", f"vnet-{self.stem}")
        subnets = [item["name"] for item in vnet["properties"]["subnets"]] if vnet else []

        return self._deploy(
            name, "prerequisites.bicep", subscription=True,
            configuration=build_bicep_configuration(self.config), diagnosticSettingProperties=diagnostics,
            createVirtualNetwork=vnet is None, existingSubnetNames=subnets,
            existingNetworkSecurityGroupNames=[name for name in (f"nsg-{self.stem}-pep", f"nsg-{self.stem}-firewall-ca")
                                               if existing("networkSecurityGroups", name)],
            existingRouteTableNames=[name for name in (f"rt-{self.stem}-firewall-ca",) if existing("routeTables", name)],
        )["dependencies"]

    def prepare(self, image, diagnostics):
        source, digest = image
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
            self._deploy("firewall-ca-private-links", "private-endpoints.bicep", group=self.nw_group,
                         resourceStem=self.stem, location=self.config["location"], ownershipTags=self.tags,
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
        if create and self._deployment("firewall-ca-renewal") is not None:
            raise DeploymentError("The CA state belongs to a previously provisioned Firewall. Preserve it and use a new deployment environment.")
        if not create:
            self._live_pin(policy, seed)
        return {"managedIdentityResourceId": seed["firewallIdentityResourceId"], "rootCaData": trust["rootCaData"],
                "intermediateCaSecretId": active["secretId"], "intermediateCaName": SLOT_NAMES[active["slot"]],
                "createPolicy": create}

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

    def deploy_renewal(self, image, outputs):
        bootstrap = self._deployment("firewall-ca-bootstrap")
        dependencies = self._prerequisites()
        self._verify_shared_services(dependencies)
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
        backend_network = ipaddress.IPv4Network(subnets["audit" if trust["auditEnabled"] else "apim"])
        if (not isinstance(host, str) or len(host) > 253
                or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}", host)
                or ipaddress.IPv4Address(ip) not in backend_network):
            raise DeploymentError("Firewall CA probe is outside the expected private backend")
        firewall = self._arm("GET", self.firewall_id, NETWORK_API)
        firewall_ip, = (item["properties"]["privateIPAddress"] for item in firewall["properties"]["ipConfigurations"])
        self._deploy("firewall-ca-probe", "probe.bicep", group=self.nw_group,
                     firewallPolicyId=self.policy_id, firewallIp=firewall_ip,
                     workerRouteTableId=dependencies["workerRouteTableResourceId"],
                     workerNsgId=dependencies["workerNetworkSecurityGroupResourceId"],
                     workerSubnetPrefix=dependencies["workerSubnetPrefix"], probeIp=ip, probeHost=host, probePath=path)
        probe = {"url": "https://" + host + path, "ip": ip, "subnetPrefix": str(backend_network),
                 "expectedBody": "" if trust["auditEnabled"] else None}
        known = (self._deployment("firewall-ca-renewal"), self._deployment("firewall-ca-first-job"))
        image_ref = f"{bootstrap['registryLoginServer']}/firewall-ca@{image[1]}"
        if not any(item and item.get("image") == image_ref for item in known):
            image_ref = self._import(dependencies, *image)
        self._runtime(dependencies, "firewall-ca-renewal", "runtime", image_ref, trust, probe=probe, rehearsal=rehearsal)
