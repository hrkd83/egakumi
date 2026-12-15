"""構築前にVM・OSイメージ・モデルの利用可否とSQLのゾーン冗長アクセスを読む。

利用者の設定とAzureのSKU・モデル一覧・クォータ・提供容量を突き合わせ、
不明・不足・非対応の理由をコードで返す。呼出元がAzure CLI実行関数を渡す。
再実行では、同じ環境に既に存在する割当だけを差し引き、新たに必要な量を
計算する。単なるモデル一覧への表示を、配備可能という意味にはしない。
読取のみで、モデル配備、利用枠の予約・増枠、VM作成、推論は行わない。
結果は確認時点の情報であり、その後の実配備成功を保証するものではない。
"""
from __future__ import annotations

import math
import re
from collections import Counter
from datetime import date, datetime, timezone
from typing import Callable

from .foundry_accounts import (
    FOUNDRY_DEPLOYMENT_LIMIT, FOUNDRY_INITIAL_SKU, FOUNDRY_STANDARD_SKUS, MAX_MODEL_CAPACITY,
    ai_account_location, concrete_model_version, foundry_account_names, model_account,
)


class Unverified(ValueError):
    """不足・不整合のあるメタデータを、利用可能と誤認しないための内部例外。"""


class _ModelLifecycleUnverified(Unverified):
    """Azureの応答から新規配備または既存モデル維持の可否を判断できない。"""


class _ModelVersionOrderUnverified(Unverified):
    """候補の間で公開版の順序を確認できない。"""


def _number(value) -> float:
    """NaN・無限大・boolを拒否し、比較できる有限の数値へ揃える。"""
    if isinstance(value, bool):
        raise Unverified()
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        raise Unverified() from None
    if not math.isfinite(result) or result < 0:
        raise Unverified()
    return result


def _identifier(value) -> str:
    """利用枠名など、照合に使う空でない公開識別子を検査する。"""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}", value):
        raise Unverified()
    return value


def _entries(value) -> list:
    """一覧応答から配列を取り出し、不完全な形式を利用可能と扱わない。"""
    if isinstance(value, list):
        return value
    if (isinstance(value, dict) and isinstance(value.get("value"), list)
            and value.get("nextLink") in (None, "")):
        return value["value"]
    raise Unverified()


def _attributes(value) -> dict:
    """SKU機能一覧を辞書へ変換し、同じ機能名の矛盾を検出する。"""
    if isinstance(value, dict):
        return {str(key).lower(): item for key, item in value.items()}
    if not isinstance(value, list):
        raise Unverified()
    result = {}
    for item in value:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or "value" not in item:
            raise Unverified()
        key = item["name"].lower()
        if key in result and result[key] != item["value"]:
            raise Unverified()
        result[key] = item["value"]
    return result


def _tokens(value) -> set[str]:
    """カンマ区切りなどの機能値を、大小文字に依存しない比較用集合へ揃える。"""
    if not isinstance(value, str):
        raise Unverified()
    return {part.strip().lower() for part in value.split(",") if part.strip()}


def _true(value) -> bool:
    """Azureが文字列で返す有効値を、厳密に真偽として読む。"""
    return value is True or isinstance(value, str) and value.lower() == "true"


def _usage(records: list, name: str, requested: float) -> dict:
    """指定利用枠の現在値・上限から追加量が収まるか計算する。"""
    matches = []
    for record in records:
        if not isinstance(record, dict):
            raise Unverified()
        actual = record.get("name")
        actual = actual.get("value") if isinstance(actual, dict) else actual
        if isinstance(actual, str) and actual.lower() == name.lower():
            matches.append(record)
    if len(matches) != 1:
        raise Unverified()
    current, limit = _number(matches[0].get("currentValue")), _number(matches[0].get("limit"))
    remaining = max(0.0, limit - current)
    return {"name": name, "current": current, "limit": limit, "remaining": remaining,
            "requested": requested, "sufficient": remaining >= requested}


def _model_requirements(config: dict, deployment: dict) -> set[str]:
    """公開するAPI種別から、そのモデルに必要な機能の集合を求める。"""
    result = set()
    for api in config.get("apiDefinitions", []):
        constraints = api.get("authorization", {}).get("operationConstraints", {})
        for operation in api.get("operations", []):
            constraint = constraints.get(operation.get("name"), {})
            if deployment["name"] not in constraint.get("allowedModels", []):
                continue
            if constraint.get("kind") == "statelessResponses":
                result.add("responses")
            if "chat/completions" in operation.get("urlTemplate", "").lower():
                result.add("chatcompletion")
    return result


def _capacity_rules(limits: dict, requested: float) -> dict:
    """モデルSKUの最小・最大・刻み幅など、公開された容量制約を検査する。

    省略値やnullに勝手な標準値を与えず、実際に提示された境界だけを使う。
    """
    if not isinstance(limits, dict):
        raise Unverified()
    values = {key: None if limits.get(key) is None else _number(limits[key])
              for key in ("minimum", "maximum", "step", "default")}
    if any(value is not None and not value.is_integer() for value in values.values()):
        raise Unverified()
    if values["step"] == 0 or values["minimum"] is not None and values["maximum"] is not None and values["minimum"] > values["maximum"]:
        raise Unverified()
    allowed = limits.get("allowedValues")
    if allowed is not None:
        if not isinstance(allowed, list) or not allowed:
            raise Unverified()
        allowed = sorted({_number(value) for value in allowed})
        if any(not value.is_integer() for value in allowed):
            raise Unverified()
    sufficient = requested >= 1 and requested.is_integer()
    if values["minimum"] is not None:
        sufficient = sufficient and requested >= values["minimum"]
    if values["maximum"] is not None:
        sufficient = sufficient and requested <= values["maximum"]
    if allowed is not None:
        sufficient = sufficient and requested in allowed
    if values["step"] is not None and values["minimum"] is not None:
        sufficient = sufficient and (requested - values["minimum"]) % values["step"] == 0
    missing = [key for key in ("minimum", "maximum", "step") if values[key] is None]
    return {**values, "allowedValues": allowed, "notProvided": missing,
            "stepAlignmentVerified": values["minimum"] is not None and values["step"] is not None,
            "coverage": "published-constraints-only", "status": "partial" if missing else "verified",
            "sufficient": sufficient}


def minimum_model_capacity(limits: dict) -> int:
    """SKUで公開された制約を満たす、正の最小初期配備容量を求める。"""
    rules = _capacity_rules(limits, 1.0)
    allowed = rules["allowedValues"]
    if allowed is not None:
        for candidate in allowed:
            if _capacity_rules(limits, candidate)["sufficient"]:
                return int(candidate)
        raise Unverified()
    minimum, step = rules["minimum"], rules["step"]
    if minimum is None and step not in (None, 1):
        raise Unverified()
    candidate = step if minimum == 0 and step is not None else max(1.0, minimum or 1.0)
    if not _capacity_rules(limits, candidate)["sufficient"]:
        raise Unverified()
    return int(candidate)


def _inference_sku_choice(choice: dict) -> bool:
    """同じSKUに掲載される明示的なファインチューニング枠を除く。"""
    usage_name = choice.get("usageName")
    if not isinstance(usage_name, str) or not usage_name.casefold().endswith("-finetune"):
        return True
    _identifier(usage_name)
    return False


def model_sku_matches(available: list, deployment: dict) -> list[tuple[dict, dict]]:
    """対象モデルの名前・版・形式・SKUすべてに一致する通常推論の項目を選ぶ。"""
    matches = []
    for entry in available:
        metadata = entry.get("model") or {}
        if (metadata.get("name") != deployment["modelName"]
                or metadata.get("version") != deployment["modelVersion"]
                or metadata.get("format") != deployment["modelFormat"]):
            continue
        choices = entry.get("skus") or metadata.get("skus")
        if isinstance(choices, list):
            matches.extend((metadata, choice) for choice in choices
                           if choice.get("name") == deployment["skuName"] and _inference_sku_choice(choice))
    return matches


def _foundry_model_rows(available: list, deployment: dict):
    """対象リージョンのFoundry S0で同名・同形式のモデル行だけを照合する。"""
    if not isinstance(available, list):
        raise Unverified()
    for entry in available:
        if not isinstance(entry, dict) or not isinstance(entry.get("model"), dict):
            raise Unverified()
        metadata = entry["model"]
        name = metadata.get("name")
        if not isinstance(name, str) or not name:
            raise Unverified()
        if name != deployment["modelName"]:
            continue
        model_format = metadata.get("format")
        if not isinstance(model_format, str) or not model_format:
            raise Unverified()
        if model_format != deployment["modelFormat"]:
            continue
        kind, account_sku = entry.get("kind"), entry.get("skuName")
        if not all(isinstance(value, str) and value for value in (kind, account_sku)):
            raise Unverified()
        if kind.casefold() != "aiservices" or account_sku.casefold() != "s0":
            continue
        version = metadata.get("version")
        if not concrete_model_version(version):
            raise Unverified()
        yield entry, metadata


def _foundry_standard_skus(entry: dict, metadata: dict) -> list[dict]:
    outer_skus, inner_skus = entry.get("skus"), metadata.get("skus")
    if outer_skus is not None and inner_skus is not None and outer_skus != inner_skus:
        raise Unverified()
    choices = inner_skus if outer_skus is None else outer_skus
    if not isinstance(choices, list):
        raise Unverified()
    for option in choices:
        if not isinstance(option, dict) or not isinstance(option.get("name"), str) or not option["name"]:
            raise Unverified()
    return [option for option in choices if option["name"] in FOUNDRY_STANDARD_SKUS and _inference_sku_choice(option)]


def foundry_model_sku_candidates(available: list, deployment: dict) -> tuple[set[str], dict[str, list[tuple[dict, dict]]]]:
    """選択したリージョンから、Foundry S0に対応する指定版の標準SKUを集める。"""
    versions = set()
    candidates = {sku: [] for sku in FOUNDRY_STANDARD_SKUS}
    for entry, metadata in _foundry_model_rows(available, deployment):
        version = metadata["version"]
        versions.add(version)
        if version == deployment["modelVersion"]:
            for option in _foundry_standard_skus(entry, metadata):
                candidates[option["name"]].append((metadata, option))
    return versions, candidates


def _past_deprecation(value, now: datetime) -> bool:
    if value is None:
        return False
    if not isinstance(value, str):
        raise _ModelLifecycleUnverified()
    try:
        deadline = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        raise _ModelLifecycleUnverified() from None
    if deadline.tzinfo is None:
        raise _ModelLifecycleUnverified()
    return deadline <= now


def _model_lifecycle(metadata: dict, now: datetime) -> str:
    """Microsoftのライフサイクル対応表と推論終了日時を組み合わせる。"""
    status = metadata.get("lifecycleStatus")
    if status in ("Preview", "Deprecated"):
        return status
    deprecation = metadata.get("deprecation")
    if deprecation is not None and not isinstance(deprecation, dict):
        raise _ModelLifecycleUnverified()
    if _past_deprecation((deprecation or {}).get("inference"), now):
        return "Retired"
    if status not in ("GenerallyAvailable", "Deprecating", "Legacy", "Stable"):
        raise _ModelLifecycleUnverified()
    return status


def _active_foundry_sku_matches(matches: list, now: datetime, *, preserve: bool = False) -> tuple[str | None, list]:
    statuses = {_model_lifecycle(metadata, now) for metadata, _ in matches}
    if len(statuses) > 1:
        raise _ModelLifecycleUnverified()
    lifecycle = next(iter(statuses), None)
    if lifecycle != "GenerallyAvailable" and not (preserve and lifecycle in ("Deprecating", "Legacy")):
        return lifecycle, []
    active = [(metadata, option) for metadata, option in matches if not _past_deprecation(option.get("deprecationDate"), now)]
    if active and len(active) != len(matches):
        raise _ModelLifecycleUnverified()
    return lifecycle, active


def ga_foundry_sku_matches(available: list, deployment: dict) -> list[tuple[dict, dict]]:
    """指定した版とSKUがFoundry S0で現在GAの配備対象か確認する。"""
    _, candidates = foundry_model_sku_candidates(available, deployment)
    _, matches = _active_foundry_sku_matches(candidates.get(deployment["skuName"], []), datetime.now(timezone.utc))
    return matches


def _newest_version(versions: dict) -> tuple[str, str]:
    """同一モデルの公開日形式または整数版を比較し、曖昧な順序で配備しない。"""
    if len(versions) == 1:
        return next(iter(versions)), "sole-eligible-version"
    try:
        if all(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version) for version in versions):
            ranks = {version: date.fromisoformat(version) for version in versions}
            rule = "calendar-date"
        elif all(re.fullmatch(r"[0-9]+", version) for version in versions):
            ranks = {version: int(version) for version in versions}
            rule = "integer"
        else:
            raise _ModelVersionOrderUnverified()
    except ValueError:
        raise _ModelVersionOrderUnverified() from None
    if len(set(ranks.values())) != len(ranks):
        raise _ModelVersionOrderUnverified()
    return max(ranks, key=ranks.get), rule


def _ga_foundry_model_offers(available: list, deployment: dict, now: datetime) -> tuple[dict, dict, str | None]:
    """初期配備の GlobalStandard で提供中の GA 版を集める。"""
    offers = {}
    versions, ga_versions, unchecked_versions = set(), set(), set()
    states = {}
    for entry, metadata in _foundry_model_rows(available, deployment):
        version = metadata["version"]
        versions.add(version)
        declared = metadata.get("lifecycleStatus")
        choices = [] if declared in ("Preview", "Deprecating", "Deprecated", "Legacy", "Stable") else [
            option for option in _foundry_standard_skus(entry, metadata) if option["name"] == FOUNDRY_INITIAL_SKU
        ]
        try:
            lifecycle = declared if declared == "Deprecating" else _model_lifecycle(metadata, now)
        except _ModelLifecycleUnverified:
            if choices:
                raise
            unchecked_versions.add(version)
            continue
        if states.setdefault(version, lifecycle) != lifecycle:
            raise _ModelLifecycleUnverified()
        if lifecycle != "GenerallyAvailable":
            continue
        ga_versions.add(version)
        for option in choices:
            offers.setdefault(version, []).append((metadata, option))
    active = {}
    for version, matches in offers.items():
        if version in unchecked_versions:
            raise _ModelLifecycleUnverified()
        _, choices = _active_foundry_sku_matches(matches, now)
        if choices:
            active[version] = choices
    reason = None
    if not active:
        if not versions:
            reason = "model-not-listed"
        elif not ga_versions and not unchecked_versions:
            reason = "no-ga-version"
        else:
            reason = "configured-sku-not-listed"
    evidence = {"availableVersions": sorted(versions), "eligibleVersionsBySku": {FOUNDRY_INITIAL_SKU: sorted(active)}}
    return active, evidence, reason


def foundry_capacity_query(subscription: str, model: tuple[str, str, str]) -> list[str]:
    """Read the supported management-plane API for model-specific available capacity."""
    url = (f"https://management.azure.com/subscriptions/{subscription}/providers/"
           "Microsoft.CognitiveServices/modelCapacities?api-version=2025-06-01")
    # Keep the query arguments separate for Windows az.cmd.
    return ["az", "rest", "--method", "get", "--url", url, "--uri-parameters",
            f"modelFormat={model[0]}", f"modelName={model[1]}", f"modelVersion={model[2]}"]


def _deployment_capacity(records: list, deployment: dict, location: str, requested: float) -> dict:
    """通常のモデル配備用容量を調べ、別用途のfine-tuning容量を代用しない。"""
    matches = []
    for entry in records:
        if not isinstance(entry, dict):
            raise Unverified()
        properties = entry.get("properties") or {}
        actual = properties.get("model") or {}
        if (str(entry.get("location", "")).lower() == location.lower()
                and properties.get("skuName") == deployment["skuName"]
                and all(actual.get(key) == deployment["model" + key.title()] for key in ("format", "name", "version"))):
            matches.append(_number(properties.get("availableCapacity")))
    if not matches or len(set(matches)) != 1:
        raise Unverified()
    available = matches[0]
    return {"status": "verified" if available >= requested else "insufficient",
            "availableCapacity": available, "requested": requested, "sufficient": available >= requested,
            "source": "modelCapacities.availableCapacity", "reservation": False}


def _existing_allocations(config: dict, resources: dict | None) -> tuple[dict | None, dict, list]:
    """同一環境の既存ARM資源だけを検査し、追加必要量から差し引ける割当を求める。"""
    if resources is None:
        return None, {}, []
    issues, models = [], {}
    if not isinstance(resources, dict) or set(resources) - {"vm", "modelDeployments"}:
        return None, {}, [{"target": "existing", "code": "EXISTING_ALLOCATION_UNVERIFIED"}]
    try:
        stem = config["environmentName"] + "-" + config["productName"]
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", stem):
            raise Unverified()
        scope = "/subscriptions/" + config["subscriptionId"] + "/resourceGroups/rg-" + stem
        vm_id = scope + "-maint/providers/Microsoft.Compute/virtualMachines/vm-" + stem + "-management"
        vm = resources.get("vm")
        if vm is not None:
            if not isinstance(vm, dict) or str(vm.get("id", "")).lower() != vm_id.lower():
                raise Unverified()
            if str(vm.get("name", "")).lower() != ("vm-" + stem + "-management").lower():
                raise Unverified()
            if str(vm.get("type", "")).lower() != "microsoft.compute/virtualmachines" or vm.get("location", "").lower() != config["location"].lower():
                raise Unverified()
            if not isinstance(vm.get("properties", {}).get("hardwareProfile", {}).get("vmSize"), str):
                raise Unverified()
        deployments = resources.get("modelDeployments", [])
        if not isinstance(deployments, list):
            raise Unverified()
        # 同じ配備名でも割当は親アカウントごとに区別します。
        prefix = scope + "-svc/providers/Microsoft.CognitiveServices/accounts/"
        account_keys = {(prefix + name).casefold(): key for key, name in foundry_account_names(stem).items()}
        for deployment in deployments:
            if not isinstance(deployment, dict):
                raise Unverified()
            parent, _, suffix = str(deployment.get("id", "")).casefold().rpartition("/deployments/")
            if parent not in account_keys or not re.fullmatch(r"[a-z0-9_.-]+", suffix) or suffix != str(deployment.get("name", "")).casefold():
                raise Unverified()
            if str(deployment.get("type", "")).lower() != "microsoft.cognitiveservices/accounts/deployments":
                raise Unverified()
            key = (account_keys[parent], suffix)
            if key in models:
                raise Unverified()
            models[key] = deployment
        return vm, models, issues
    except (Unverified, KeyError, TypeError, AttributeError):
        return None, {}, [{"target": "existing", "code": "EXISTING_ALLOCATION_UNVERIFIED"}]


def _existing_model_capacity(existing: dict | None, deployment: dict) -> float | None:
    if existing is None:
        return None
    properties, sku = existing.get("properties", {}), existing.get("sku", {})
    model = properties.get("model", {})
    if (properties.get("provisioningState") == "Succeeded"
            and model.get("name") == deployment["modelName"]
            and model.get("version") == deployment["modelVersion"]
            and model.get("format") == deployment["modelFormat"]
            and sku.get("name") == deployment["skuName"]):
        return _number(sku.get("capacity"))
    return None


def _broker_sql_objective(capabilities, broker):
    """Match the deployed SQL server version, tier, Gen5 objective, and vCore count."""
    if not isinstance(capabilities, dict):
        return None
    try:
        server, = [entry for entry in capabilities["supportedServerVersions"] if entry.get("name") == "12.0"]
        edition, = [entry for entry in server["supportedEditions"] if entry.get("name") == broker["sqlTier"]]
        sku_name = broker["sqlSkuName"]
        capacity = broker["sqlCapacity"]
        objective, = [entry for entry in edition["supportedServiceLevelObjectives"] if entry.get("name") == sku_name]
        sku = objective["sku"]
        if (objective.get("status") not in ("Available", "Default")
                or sku.get("name") not in (sku_name, sku_name.removesuffix(f"_{capacity}"))
                or sku.get("family") != "Gen5" or type(sku.get("capacity")) is not int or sku["capacity"] != capacity
                or sku.get("tier", broker["sqlTier"]) != broker["sqlTier"]):
            return None
        return objective
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def _regional_vm_sku(query, location: str, size: str) -> dict:
    records = _entries(query(["az", "vm", "list-skus", "--location", location, "--size", size,
                              "--resource-type", "virtualMachines", "--all"]))
    matches = [entry for entry in records if isinstance(entry, dict)
               and entry.get("name") == size
               and entry.get("resourceType", "virtualMachines").lower() == "virtualmachines"]
    if len(matches) != 1:
        raise Unverified()
    sku = matches[0]
    if not isinstance(sku.get("locations"), list) or location.lower() not in [str(v).lower() for v in sku["locations"]]:
        raise Unverified()
    return sku


def _build_worker_capacity(query, location: str, windows: dict) -> dict:
    """Windows VMと同時に1台だけLinuxワーカーを追加できるか照合する。"""
    from .build_worker import BUILD_WORKER_IMAGE, BUILD_WORKER_SIZE

    sku = _regional_vm_sku(query, location, BUILD_WORKER_SIZE)
    restrictions = sku["restrictions"]
    if not isinstance(restrictions, list):
        raise Unverified()
    for restriction in restrictions:
        kind = restriction["type"].casefold()
        if kind == "zone":
            continue
        locations = ((restriction.get("restrictionInfo") or {}).get("locations")
                     or restriction.get("values") or [])
        if kind != "location" or not locations or location.casefold() in [place.casefold() for place in locations]:
            return {"status": "blocked", "size": BUILD_WORKER_SIZE, "location": location, "skuCompatible": False}
    capabilities = _attributes(sku.get("capabilities"))
    vcpus = _number(capabilities.get("vcpus"))
    if not vcpus.is_integer() or vcpus < 1:
        raise Unverified()
    reachable_sku = (
        "nvme" in _tokens(capabilities.get("diskcontrollertypes"))
        and "v2" in _tokens(capabilities.get("hypervgenerations"))
        and _true(capabilities.get("acceleratednetworkingenabled"))
        and _true(capabilities.get("encryptionathostsupported"))
    )
    urn = ":".join(BUILD_WORKER_IMAGE[key] for key in ("publisher", "offer", "sku", "version"))
    image = query(["az", "vm", "image", "show", "--location", location, "--urn", urn])
    properties = image.get("properties", image)
    image_ok = (image.get("name") == BUILD_WORKER_IMAGE["version"]
                and properties.get("hyperVGeneration") == "V2"
                and properties.get("architecture", "").casefold() == "x64"
                and properties.get("osDiskImage", {}).get("operatingSystem") == "Linux"
                and properties.get("imageDeprecationStatus", {}).get("imageState") != "Deprecated")
    family = _identifier(sku.get("family"))
    usage = _entries(query(["az", "vm", "list-usage", "--location", location]))
    add_windows = windows["additionalVcpus"]
    shared_family = family.casefold() == windows["family"].casefold()
    quota = [_usage(usage, family, vcpus + (add_windows if shared_family else 0)),
             _usage(usage, "cores", vcpus + add_windows)]
    ready = reachable_sku and image_ok and all(row["sufficient"] for row in quota)
    return {"status": "verified" if ready else "blocked", "size": BUILD_WORKER_SIZE,
            "location": location, "skuCompatible": reachable_sku, "imageCompatible": image_ok,
            "image": urn, "quota": quota}


def verify_capacity(config: dict, run_json: Callable[[list[str]], object], *,
                    existing_resources: dict | None = None, initialize_models: bool = False,
                    existing_broker_sql_zone_redundant: bool | None = None,
                    check_build_worker: bool = False, check_models: bool = True) -> dict:
    """VM互換性・利用枠・モデル機能・SQLゾーン冗長アクセスを読取で照合する。

    VMサイズだけでなくOS世代やNVMe、モデル版・SKU・利用枠プールも確認する。
    同じプールを複数モデルが使う場合は合計量で判定し、読めない値は成功にしない。
    標準の初回配備では GlobalStandard の最新 GA 版を最小容量で作成する。
    """
    subscription, location = config["subscriptionId"], config["location"]
    management = config["management"]
    report = {"status": "blocked", "operations": "read-only", "additionalAzureCostJPY": 0,
              "subscriptionId": subscription, "vm": {"status": "blocked", "location": location,
              "size": management["vmSize"]}, "models": [], "issues": []}
    existing_vm, existing_models, existing_issues = _existing_allocations(config, existing_resources)
    report["issues"].extend(existing_issues)

    def issue(target, code):
        """同じ問題コードが重複しないよう、結果のissuesへ追加する。"""
        entry = {"target": target, "code": code}
        if entry not in report["issues"]:
            report["issues"].append(entry)

    def query(arguments):
        """対象サブスクを明示して読取を実行し、秘密を含み得るCLI例外本文は引き継がない。"""
        try:
            return run_json(arguments + ["--subscription", subscription, "-o", "json"])
        except Exception:
            # CLIエラー本文には資格情報や応答内容が入り得るため、固定の確認不能へ変換する。
            raise Unverified() from None

    broker = config.get("credentialBroker", {})
    automatic_broker = broker.get("zoneRedundant") == "auto"
    zone_redundant_databases = [key for key in ("credentialBroker", "portalAuthentication")
                                if config.get(key, {}).get("zoneRedundant") is True]
    sql_zones = {"status": "not-requested", "location": location,
                 "databases": (["credentialBroker"] if automatic_broker else []) + zone_redundant_databases}
    report["sqlZoneRedundancy"] = sql_zones
    existing_broker = automatic_broker and type(existing_broker_sql_zone_redundant) is bool
    if existing_broker:
        sql_zones.update({"status": "existing", "brokerZoneRedundant": existing_broker_sql_zone_redundant,
                          "brokerDecisionSource": "existing-database"})
    if zone_redundant_databases or (automatic_broker and not existing_broker):
        url = (f"https://management.azure.com/subscriptions/{subscription}/providers/Microsoft.Sql/"
               f"locations/{location}/capabilities?api-version=2025-01-01")
        try:
            capabilities = query(["az", "rest", "--method", "get", "--url", url])
        except Unverified:
            capabilities = None
        allowed = capabilities.get("isZoneResilientProvisioningAllowed") if isinstance(capabilities, dict) else None
        # 許可フラグがない応答は、可否を未確認として記録する。
        sql_zones["status"] = "allowed" if allowed is True else "unavailable" if allowed is False else "unknown"
        if allowed is False and zone_redundant_databases:
            issue("sqlZoneRedundancy", "SQL_ZONE_REDUNDANCY_UNAVAILABLE")
        if automatic_broker and not existing_broker:
            objective = _broker_sql_objective(capabilities, broker)
            sku_mode = objective.get("zoneRedundant") if objective is not None else None
            both_allow = allowed is True and sku_mode is True
            explicit_denial = objective is not None and (allowed is False or sku_mode is False)
            if not (both_allow or explicit_denial):
                issue("sqlZoneRedundancy", "SQL_BROKER_ZONE_REDUNDANCY_UNVERIFIED")
            else:
                sql_zones.update({"brokerZoneRedundant": both_allow,
                                  "brokerSkuZoneRedundant": sku_mode if type(sku_mode) is bool else None,
                                  "brokerDecisionSource": "subscription-location-capabilities"})
    if any(row["target"] == "sqlZoneRedundancy" for row in report["issues"]):
        report["vm"]["status"] = "not-checked"
        report["modelStatus"] = "not-checked"
        return report

    # 1. VMの提供制限・CPU利用枠・ディスク方式を確認する。リージョン制限と
    # ゾーン限定の制限を分け、使わないゾーンの制限だけで誤って停止しない。
    vm = report["vm"]
    sku = None
    try:
        sku = _regional_vm_sku(query, location, management["vmSize"])
        restrictions = sku.get("restrictions")
        if not isinstance(restrictions, list):
            raise Unverified()
        vm["zoneOnlyRestrictions"] = []
        requested_zones = management.get("zones", []) or ([management["zone"]] if management.get("zone") else [])
        for restriction in restrictions:
            kind = restriction.get("type", "").lower()
            information = restriction.get("restrictionInfo") or {}
            places = information.get("locations") or restriction.get("values") or []
            if places and location.lower() not in [str(value).lower() for value in places]:
                continue
            if kind == "location":
                issue("vm", "VM_LOCATION_RESTRICTED")
            elif kind == "zone":
                zones = information.get("zones")
                if not isinstance(zones, list):
                    raise Unverified()
                vm["zoneOnlyRestrictions"].extend(str(zone) for zone in zones if str(zone).isdigit())
                if requested_zones and set(map(str, requested_zones)) & set(map(str, zones)):
                    issue("vm", "VM_ZONE_RESTRICTED")
            else:
                raise Unverified()
        capabilities = _attributes(sku.get("capabilities"))
        vcpus = _number(capabilities.get("vcpus"))
        if not vcpus.is_integer() or vcpus < 1:
            raise Unverified()
        family = _identifier(sku.get("family"))
        vm.update({"family": family, "vcpus": int(vcpus)})
        same_size = existing_vm is not None and existing_vm["properties"]["hardwareProfile"]["vmSize"].lower() == management["vmSize"].lower()
        additional_vcpus = 0 if same_size else vcpus
        vm.update({"additionalVcpus": int(additional_vcpus), "allocationCheck": "unchanged" if same_size else "full-new-size"})
        controller = management["diskControllerType"].lower()
        controller_types = capabilities.get("diskcontrollertypes")
        if ("diskcontrollertypes" not in capabilities and controller == "scsi"
                and sku["name"].casefold() == "standard_d2s_v5" and family.casefold() == "standarddsv5family"):
            # Dsv5 は SCSI 対応ですが、SKU API がこの項目を省略する場合があります。
            # https://learn.microsoft.com/azure/virtual-machines/nvme-overview#supportability
            controller_types = "SCSI"
            vm["diskControllerSource"] = "documented-standard-d2s-v5"
        if controller not in _tokens(controller_types):
            issue("vm", "VM_DISK_CONTROLLER_UNSUPPORTED")
        if controller == "nvme" and "v2" not in _tokens(capabilities.get("hypervgenerations")):
            issue("vm", "VM_GENERATION_UNSUPPORTED")
        for setting, capability, code in (
            ("encryptionAtHost", "encryptionathostsupported", "VM_HOST_ENCRYPTION_UNSUPPORTED"),
            ("enableAcceleratedNetworking", "acceleratednetworkingenabled", "VM_ACCELERATED_NETWORKING_UNSUPPORTED"),
        ):
            if management.get(setting) and not _true(capabilities.get(capability)):
                issue("vm", code)
        usage = _entries(query(["az", "vm", "list-usage", "--location", location]))
        vm["quota"] = [_usage(usage, key, additional_vcpus) for key in (family, "cores")]
        for quota in vm["quota"]:
            if not quota["sufficient"]:
                issue("vm", "VM_QUOTA_INSUFFICIENT")
    except (Unverified, KeyError, TypeError, AttributeError):
        issue("vm", "VM_AVAILABILITY_UNVERIFIED")

    # 2. Windows Serverの実イメージとVM SKUの互換性を照合する。
    try:
        image = dict(management["imageReference"])
        fields = ("publisher", "offer", "sku")
        if existing_vm is not None:
            current = existing_vm["properties"]["storageProfile"]["imageReference"]
            current_version = current.get("exactVersion") or current.get("version")
            if any(current.get(key, "").casefold() != image[key].casefold() for key in fields):
                issue("vm.image", "EXISTING_WINDOWS_IMAGE_DIFFERS")
            elif image["version"] == "latest":
                image["version"] = current_version
            elif image["version"] != current_version:
                issue("vm.image", "EXISTING_WINDOWS_IMAGE_VERSION_DIFFERS")
        if image["version"] == "latest":
            versions = _entries(query(["az", "vm", "image", "list", "--all", "--location", location,
                                       "--publisher", image["publisher"], "--offer", image["offer"],
                                       "--sku", image["sku"]]))
            # Azure CLI の SKU 指定は部分一致なので、対象イメージと一致する版だけから選びます。
            versions = [
                entry.get("version", "") for entry in versions
                if isinstance(entry, dict) and all(
                    isinstance(entry.get(field), str) and entry[field].casefold() == image[field].casefold()
                    for field in fields
                )
            ]
            versions = [version for version in versions if re.fullmatch(r"\d+\.\d+\.\d+", version)]
            if not versions:
                raise Unverified()
            image["version"] = max(versions, key=lambda version: tuple(map(int, version.split("."))))
        if not re.fullmatch(r"\d+\.\d+\.\d+", image["version"]):
            raise Unverified()
        urn = ":".join(image[key] for key in ("publisher", "offer", "sku", "version"))
        details = query(["az", "vm", "image", "show", "--location", location, "--urn", urn])
        if not isinstance(details, dict):
            raise Unverified()
        properties = details.get("properties", details)
        if not isinstance(properties, dict) or details.get("name") != image["version"]:
            raise Unverified()
        generation = properties.get("hyperVGeneration")
        if generation not in ("V1", "V2"):
            raise Unverified()
        features = _attributes(properties.get("features"))
        vm["image"] = {"status": "verified", "source": "marketplace", "urn": urn, "version": image["version"], "generation": generation}
        if properties.get("osDiskImage", {}).get("operatingSystem") != "Windows":
            issue("vm.image", "IMAGE_WINDOWS_REQUIRED")
        expected = ("microsoftwindowsserver", "windowsserver", "2022-datacenter-azure-edition-hotpatch")
        if tuple(image[key].casefold() for key in fields) != expected:
            issue("vm.image", "IMAGE_WINDOWS_SERVER_DESKTOP_REQUIRED")
        if properties.get("architecture", "").lower() != "x64" or generation != "V2":
            issue("vm.image", "IMAGE_WINDOWS_X64_GEN2_REQUIRED")
        if management["diskControllerType"] == "NVMe":
            if generation != "V2" or "nvme" not in _tokens(features.get("diskcontrollertypes")):
                issue("vm.image", "IMAGE_NVME_UNSUPPORTED")
        elif "diskcontrollertypes" in features and "scsi" not in _tokens(features["diskcontrollertypes"]):
            issue("vm.image", "IMAGE_DISK_CONTROLLER_UNSUPPORTED")
        if management.get("enableAcceleratedNetworking") and not _true(features.get("isacceleratednetworksupported")):
            issue("vm.image", "IMAGE_ACCELERATED_NETWORKING_UNVERIFIED")
        if sku is not None:
            capabilities = _attributes(sku.get("capabilities"))
            if generation.lower() not in _tokens(capabilities.get("hypervgenerations")):
                issue("vm.image", "IMAGE_VM_GENERATION_MISMATCH")
            architecture = properties.get("architecture")
            sku_architecture = capabilities.get("cpuarchitecturetype")
            if architecture is not None and sku_architecture is not None and architecture.lower() != sku_architecture.lower():
                issue("vm.image", "IMAGE_VM_ARCHITECTURE_MISMATCH")
        state = properties.get("imageDeprecationStatus", {}).get("imageState")
        if state == "Deprecated":
            issue("vm.image", "IMAGE_DEPRECATED")
    except (Unverified, KeyError, TypeError, AttributeError):
        vm["image"] = {"status": "blocked", "source": "marketplace"}
        issue("vm.image", "IMAGE_COMPATIBILITY_UNVERIFIED")

    if not any(value["target"].startswith("vm") for value in report["issues"]):
        vm["status"] = "verified"
    elif vm.get("image", {}).get("status") == "verified":
        vm["image"]["status"] = "blocked" if any(value["target"] == "vm.image" for value in report["issues"]) else "verified"

    if check_build_worker and vm["status"] == "verified":
        try:
            report["buildWorker"] = _build_worker_capacity(query, location, vm)
        except (Unverified, KeyError, TypeError, AttributeError):
            report["buildWorker"] = {"status": "unverified"}
        if report["buildWorker"]["status"] != "verified":
            issue("buildWorker", "BUILD_WORKER_CAPACITY_UNVERIFIED" if report["buildWorker"]["status"] == "unverified"
                  else "BUILD_WORKER_CAPACITY_INCOMPATIBLE")

    if check_models:
        _check_models(config, query, existing_models, report, issue, initialize_models=initialize_models)
    if not report["issues"]:
        report["status"] = "verified"
    return report


def check_foundry_models(config: dict, run_json: Callable[[list[str]], object], existing: list[dict]) -> dict:
    """Validate only model placement, GA selection, quotas, slots, and available capacity."""
    _, existing_models, issues = _existing_allocations(config, {"modelDeployments": existing})
    report = {"status": "blocked", "models": [], "issues": issues}

    def issue(target, code):
        entry = {"target": target, "code": code}
        if entry not in issues:
            issues.append(entry)

    def query(arguments):
        try:
            return run_json([*arguments, "--subscription", config["subscriptionId"], "-o", "json"])
        except Exception:
            raise Unverified() from None

    if not issues:
        _check_models(config, query, existing_models, report, issue, initialize_models=True,
                      individual_admission=True)
    if not issues:
        report["status"] = "verified"
    return report


def _check_models(config, query, existing_models, report, issue, *,
                  initialize_models: bool, individual_admission: bool = False):
    subscription = config["subscriptionId"]
    # 3. モデル名だけでなく、版・形式・SKU・必要API機能・利用枠プールまで揃える。
    # Azureにモデルが表示されても、要求したSKUや容量が使えるとは限らない。
    deployments = config.get("services", {}).get("modelDeployments", [])
    if deployments:
        regions = dict.fromkeys(ai_account_location(config, model_account(row)) for row in deployments)
        catalogs, usage_by_region = {}, {}
        for region in regions:
            try:
                catalogs[region] = _entries(query(["az", "cognitiveservices", "model", "list", "--location", region]))
            except Unverified:
                if individual_admission:
                    issue("foundry", "MODEL_CATALOG_UNVERIFIED")
                    return
                catalogs[region] = None
            try:
                usage_by_region[region] = _entries(query(["az", "cognitiveservices", "usage", "list", "--location", region]))
            except Unverified:
                usage_by_region[region] = None
        requested_by_usage = {}
        capacity_cache = {}
        now = datetime.now(timezone.utc)
        for deployment in deployments:
            account = model_account(deployment)
            model_location = ai_account_location(config, account)
            available, usage = catalogs[model_location], usage_by_region[model_location]
            automatic = "skuName" not in deployment
            model = {"status": "blocked", "location": model_location, "name": deployment["modelName"], "foundry": account,
                     "deploymentName": deployment["name"], "version": deployment.get("modelVersion"),
                     "sku": deployment.get("skuName"), "capacity": deployment["capacity"],
                     "capability": {"status": "unverified"}, "quota": {"status": "unverified"},
                     "availability": {"status": "unverified"}, "capacityRules": {"status": "unverified"}}
            report["models"].append(model)
            target = "model." + deployment["name"]
            try:
                if automatic != ("modelVersion" not in deployment):
                    issue(target, "MODEL_SELECTION_CONFIG_UNVERIFIED")
                    continue
                if initialize_models and not automatic and deployment["skuName"] != FOUNDRY_INITIAL_SKU:
                    issue(target, "MODEL_INITIAL_SKU_MISMATCH")
                    continue
                existing = existing_models.get((account, deployment["name"].casefold()))
                if initialize_models and existing is not None:
                    existing_sku = existing.get("sku", {}).get("name")
                    if isinstance(existing_sku, str) and existing_sku != FOUNDRY_INITIAL_SKU:
                        model.update(existingSku=existing_sku, requiredSku=FOUNDRY_INITIAL_SKU)
                        issue(target, "EXISTING_MODEL_SKU_MIGRATION_REQUIRED")
                        continue
                if automatic and existing is not None:
                    existing_sku = existing.get("sku", {}).get("name")
                    properties = existing.get("properties", {})
                    if properties.get("versionUpgradeOption") != deployment["versionUpgradeOption"]:
                        issue(target, "EXISTING_MODEL_UPGRADE_POLICY_MISMATCH")
                        continue
                    existing_version = properties.get("model", {}).get("version")
                    if existing_sku not in FOUNDRY_STANDARD_SKUS or not concrete_model_version(existing_version):
                        issue(target, "EXISTING_MODEL_DEPLOYMENT_UNVERIFIED")
                        continue
                    deployment = {**deployment, "skuName": existing_sku, "modelVersion": existing_version}
                    model.update(sku=existing_sku, version=existing_version)
                existing_capacity = _existing_model_capacity(existing, deployment)
                if initialize_models:
                    model["action"] = "preserve" if existing is not None else "create"
                    if existing is not None:
                        if existing_capacity is None or not 1 <= existing_capacity <= MAX_MODEL_CAPACITY or not existing_capacity.is_integer():
                            issue(target, "EXISTING_MODEL_DEPLOYMENT_UNVERIFIED")
                            continue
                        model["capacity"] = int(existing_capacity)
                model["existingCapacity"] = existing_capacity or 0.0
                if available is None:
                    if automatic:
                        issue(target, "MODEL_CATALOG_UNVERIFIED")
                        continue
                    raise Unverified()
                if automatic and existing is None:
                    try:
                        offers, evidence, reason = _ga_foundry_model_offers(available, deployment, now)
                        model["catalog"] = {"status": "unverified", "versionSelection": "latest-ga-within-global-standard", **evidence}
                        if not offers:
                            model["catalog"].update(status="unmatched", reason=reason)
                            model.update(status="skipped", action="skip", capacity=0, skipReason=reason)
                            continue
                        version, order = _newest_version(offers)
                    except _ModelVersionOrderUnverified:
                        issue(target, "MODEL_VERSION_ORDER_UNVERIFIED")
                        continue
                    except _ModelLifecycleUnverified:
                        issue(target, "MODEL_LIFECYCLE_UNVERIFIED")
                        continue
                    except Unverified:
                        issue(target, "MODEL_CATALOG_UNVERIFIED")
                        continue
                    model["catalog"].update(status="matched", availableSkus=[FOUNDRY_INITIAL_SKU], versionOrder=order,
                                            lifecycleStatus="GenerallyAvailable")
                    model.update(sku=FOUNDRY_INITIAL_SKU, version=version)
                    deployment = {**deployment, "skuName": FOUNDRY_INITIAL_SKU, "modelVersion": version}
                    matches = offers[version]
                elif automatic or (individual_admission and existing is not None):
                    try:
                        versions, candidates = foundry_model_sku_candidates(available, deployment)
                    except Unverified:
                        issue(target, "MODEL_CATALOG_UNVERIFIED")
                        continue
                    offered_skus = [sku for sku, choices in candidates.items() if choices]
                    chosen = model["sku"]
                    model["catalog"] = {"status": "unverified", "versionSelection": "existing-deployment",
                                        "availableVersions": sorted(versions), "availableSkus": offered_skus}
                    if chosen not in offered_skus:
                        reason = ("model-not-listed" if not versions else
                                  "configured-version-not-listed" if deployment["modelVersion"] not in versions else
                                  "existing-sku-not-listed")
                        model["catalog"].update(status="unmatched", reason=reason)
                        if individual_admission:
                            skip_reason = reason if reason != "existing-sku-not-listed" else "configured-sku-not-listed"
                            model.update(status="skipped", action="skip", skipReason=skip_reason)
                        else:
                            issue(target, "MODEL_AVAILABILITY_UNVERIFIED")
                        continue
                    try:
                        lifecycle, matches = _active_foundry_sku_matches(candidates[chosen], now, preserve=True)
                    except _ModelLifecycleUnverified:
                        issue(target, "MODEL_LIFECYCLE_UNVERIFIED")
                        continue
                    model["catalog"]["lifecycleStatus"] = lifecycle
                    if not matches:
                        model["catalog"].update(status="unmatched", reason="existing-version-or-sku-inactive")
                        if individual_admission:
                            model.update(status="skipped", action="skip", skipReason="no-ga-version")
                        else:
                            issue(target, "MODEL_EXISTING_VERSION_OR_SKU_INACTIVE")
                        continue
                    model["catalog"]["status"] = "matched"
                    if individual_admission and lifecycle != "GenerallyAvailable":
                        model.update(status="verified", preserveReason="existing-version-not-ga")
                        continue
                elif individual_admission and existing is None:
                    try:
                        matches = ga_foundry_sku_matches(available, deployment)
                    except Unverified:
                        issue(target, "MODEL_LIFECYCLE_UNVERIFIED")
                        continue
                    if not matches:
                        model.update(status="skipped", action="skip", capacity=0, skipReason="no-ga-version")
                        continue
                else:
                    matches = model_sku_matches(available, deployment)
                if not matches:
                    # 設定した版とSKUが一覧にない場合、提供容量の不足とは区別する。
                    # 別の版へ自動で切り替えず、公開カタログの候補だけを理由に残す。
                    same_model = [entry for entry in available if isinstance(entry, dict)
                                  and isinstance(entry.get("model"), dict)
                                  and entry["model"].get("name") == deployment["modelName"]
                                  and entry["model"].get("format") == deployment["modelFormat"]]
                    versions = sorted({entry["model"]["version"] for entry in same_model
                                       if isinstance(entry["model"].get("version"), str)})
                    model["catalog"] = {
                        "status": "unmatched",
                        "reason": ("model-not-listed" if not same_model else
                                   "configured-version-not-listed" if deployment["modelVersion"] not in versions else
                                   "configured-sku-not-listed"),
                        "availableVersions": versions,
                    }
                    raise Unverified()
                required = _model_requirements(config, deployment)
                capabilities_seen = []
                for metadata, _ in matches:
                    capabilities = _attributes(metadata.get("capabilities"))
                    capabilities_seen.append({capability: _true(capabilities.get(capability)) for capability in sorted(required)})
                model["capability"] = {"status": "verified" if all(all(value.values()) for value in capabilities_seen) else "unsupported",
                                       "required": sorted(required)}
                if model["capability"]["status"] != "verified":
                    issue(target, "MODEL_API_UNSUPPORTED")

                try:
                    usage_names = {_identifier(choice.get("usageName")) for _, choice in matches}
                except Unverified:
                    if not individual_admission:
                        raise
                    issue(target, "MODEL_QUOTA_USAGE_NOT_FOUND")
                    continue
                explicit_usage = deployment.get("quotaUsageName")
                selected = matches
                usage_name = None
                if explicit_usage is not None:
                    explicit_usage = _identifier(explicit_usage)
                    selected = [(metadata, choice) for metadata, choice in matches if choice.get("usageName") == explicit_usage]
                    if selected:
                        usage_name = explicit_usage
                    else:
                        model["quota"] = {"status": "unverified", "requestedUsageName": explicit_usage, "candidates": sorted(usage_names)}
                        issue(target, "MODEL_QUOTA_USAGE_NOT_FOUND")
                elif len(usage_names) == 1:
                    usage_name = next(iter(usage_names))
                else:
                    selected = []
                    model["quota"] = {"status": "ambiguous", "candidates": sorted(usage_names)}
                    issue(target, "MODEL_QUOTA_USAGE_AMBIGUOUS")

                if selected:
                    if initialize_models and existing is None:
                        try:
                            minimum = {minimum_model_capacity(choice.get("capacity")) for _, choice in selected}
                        except Unverified:
                            issue(target, "MODEL_MINIMUM_CAPACITY_UNVERIFIED")
                            continue
                        if len(minimum) != 1:
                            issue(target, "MODEL_CAPACITY_METADATA_CONFLICT")
                            continue
                        model["capacity"] = minimum.pop()
                        if model["capacity"] > MAX_MODEL_CAPACITY:
                            issue(target, "MODEL_MINIMUM_CAPACITY_UNVERIFIED")
                            continue
                    try:
                        capacity_rules = [_capacity_rules(choice.get("capacity"), _number(model["capacity"])) for _, choice in selected]
                    except Unverified:
                        if not individual_admission:
                            raise
                        issue(target, "MODEL_CAPACITY_METADATA_UNVERIFIED")
                        continue
                    # OpenAI/AIServicesで同じモデルが重複表示される場合も、容量制約は一致が必要。
                    # 省略とnullは同じ未提示の意味として比較する。
                    if any(value != capacity_rules[0] for value in capacity_rules[1:]):
                        issue(target, "MODEL_CAPACITY_METADATA_CONFLICT")
                        model["capacityRules"] = {"status": "conflicting"}
                    else:
                        model["capacityRules"] = capacity_rules[0]
                        if model.get("action") != "preserve" and not capacity_rules[0]["sufficient"]:
                            issue(target, "MODEL_CAPACITY_UNSUPPORTED")
                else:
                    model["capacityRules"] = {"status": "unverified", "reason": "quota-usage-not-selected"}
                existing_capacity = existing_capacity or 0.0
                additional_capacity = max(0.0, model["capacity"] - existing_capacity)
                model.update({"existingCapacity": existing_capacity, "additionalCapacity": additional_capacity})
                if usage_name is not None:
                    model["usageName"] = usage_name
                    usage_key = (model_location, usage_name.casefold())
                    requested_by_usage[usage_key] = requested_by_usage.get(usage_key, 0) + additional_capacity
                    try:
                        if usage is None:
                            raise Unverified()
                        model["quota"] = _usage(usage, usage_name, additional_capacity)
                        model["quota"]["status"] = "verified" if model["quota"]["sufficient"] else "insufficient"
                    except Unverified:
                        model["quota"] = {"status": "unverified", "name": usage_name}
                        issue(target, "MODEL_QUOTA_UNVERIFIED")

                if existing_capacity == model["capacity"] and not individual_admission:
                    # 正常な既存配備とモデル・版・形式・SKU・容量が同じなら、割当を再利用します。
                    # 新規配備用の空き容量は不要です。カタログ・利用枠の確認は上で行います。
                    model["availability"] = {"status": "not-required", "reason": "existing-deployment-unchanged",
                                             "source": "existing-deployment", "requested": 0.0, "reservation": False}
                else:
                    key = tuple(deployment["model" + name] for name in ("Format", "Name", "Version"))
                    try:
                        if key not in capacity_cache:
                            capacity_cache[key] = _entries(query(foundry_capacity_query(subscription, key)))
                        model["availability"] = _deployment_capacity(capacity_cache[key], deployment, model_location, additional_capacity)
                        if not model["availability"]["sufficient"] and not individual_admission:
                            issue(target, "MODEL_DEPLOYMENT_CAPACITY_INSUFFICIENT")
                    except (Unverified, KeyError, TypeError, AttributeError):
                        model["availability"] = {"status": "unverified"}
                        issue(target, "MODEL_DEPLOYMENT_CAPACITY_UNVERIFIED")
                model["status"] = "verified" if not any(value["target"] == target for value in report["issues"]) else "blocked"
            except (Unverified, KeyError, TypeError, AttributeError):
                issue(target, "MODEL_AVAILABILITY_UNVERIFIED")
        if not individual_admission:
            # 同じ利用枠を共有する配備を合計して最終判定する。1件ずつ空きに収まっても、
            # 全件を同時に作ると超過するケースをここで検出する。
            for model in report["models"]:
                if "usageName" not in model:
                    continue
                target = "model." + model["deploymentName"]
                usage = usage_by_region[model["location"]]
                usage_key = (model["location"], model["usageName"].casefold())
                try:
                    if usage is None:
                        raise Unverified()
                    model["quota"] = _usage(usage, model["usageName"], requested_by_usage[usage_key])
                    model["quota"]["status"] = "verified" if model["quota"]["sufficient"] else "insufficient"
                    if not model["quota"]["sufficient"]:
                        model["status"] = "blocked"
                        issue(target, "MODEL_QUOTA_INSUFFICIENT")
                except Unverified:
                    model["status"] = "blocked"
                    model["quota"]["status"] = "unverified"
                    issue(target, "MODEL_QUOTA_UNVERIFIED")
    else:
        report["modelStatus"] = "not-configured"
    if individual_admission:
        _classify_foundry_findings(report)
    elif initialize_models:
        # 手動配備も配備枠を消費します。非対応としてスキップした候補は数えません。
        requested = {(row["foundry"], row["deploymentName"].casefold()) for row in report["models"]
                     if row.get("action") == "create" and row["status"] == "verified"}
        slots = Counter(account for account, _ in existing_models.keys() | requested)
        for account, count in slots.items():
            if count > FOUNDRY_DEPLOYMENT_LIMIT:
                issue("foundry." + account, "MODEL_DEPLOYMENT_LIMIT_EXCEEDED")
    if not report["issues"] and initialize_models:
        rows = {(row["foundry"], row["deploymentName"]): row for row in report["models"]
                if row["status"] == "verified"}
        resolved, to_create = [], []
        for deployment in deployments:
            row = rows.get((model_account(deployment), deployment["name"]))
            if row is None:
                continue
            resolved_model = {**deployment, "skuName": row["sku"], "modelVersion": row["version"],
                              "capacity": row["capacity"]}
            if "usageName" in row:
                resolved_model["quotaUsageName"] = row["usageName"]
            resolved.append(resolved_model)
            if row["action"] == "create":
                to_create.append(resolved_model)
        report["resolvedModelDeployments"] = resolved
        report["modelDeploymentsToCreate"] = to_create


def _classify_foundry_findings(report: dict) -> None:
    """Defer per-model admission to the quota planner where limits are known."""
    capacity_reasons = {
        "MODEL_QUOTA_USAGE_NOT_FOUND": "quota-unverified",
        "MODEL_QUOTA_USAGE_AMBIGUOUS": "quota-unverified",
        "MODEL_QUOTA_UNVERIFIED": "quota-unverified",
        "MODEL_MINIMUM_CAPACITY_UNVERIFIED": "deployment-capacity-unverified",
        "MODEL_CAPACITY_METADATA_UNVERIFIED": "deployment-capacity-unverified",
        "MODEL_CAPACITY_METADATA_CONFLICT": "deployment-capacity-unverified",
        "MODEL_DEPLOYMENT_CAPACITY_UNVERIFIED": "deployment-capacity-unverified",
    }
    catalog_reasons = dict.fromkeys(("MODEL_VERSION_ORDER_UNVERIFIED", "MODEL_LIFECYCLE_UNVERIFIED",
                                     "MODEL_CATALOG_UNVERIFIED"), "ga-unverified")
    cleared = set()
    for row in report["models"]:
        target = "model." + row["deploymentName"]
        action = row.get("action")
        codes = {issue["code"] for issue in report["issues"] if issue["target"] == target}
        reasons = capacity_reasons | catalog_reasons
        if action not in ("create", "preserve") or not codes or not codes.issubset(reasons):
            continue
        # When more than one read fails, record the first prerequisite in evaluation order.
        reason = next(value for code, value in reasons.items() if code in codes)
        if action == "create" or codes.intersection(catalog_reasons):
            row.update(status="skipped", action="skip", skipReason=reason)
        else:
            row.update(status="verified", preserveReason=reason)
        cleared.add(target)
    # Keep the conditions that still block deployment (for example an unexpected existing identity).
    report["issues"][:] = [issue for issue in report["issues"] if issue["target"] not in cleared]
