"""合成文の Language 検出と、専用中継でのローカル処理を検証する。"""

import asyncio
import json
import os
import re
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from deployment.lifecycle import protected_json
from deployment.helpers.paths import private_parent
from deployment.helpers.private_permissions import protect_new_path
from validation.pii.policy import pii_rules, probe_policy
from validation.pii_verification import APIM_API, REPO, VerificationError, arm_ok, group_id
from pii_relay.pii_language import mask_ranges
from pii_relay.pii_reuse import MAX_DOCUMENT_UNITS, PiiDetectionError
from pii_relay.requests import Rejected, encode, parse
from pii_relay.runtime import Authorization, Runtime


TEST_API = "pii-language-probe"
USERNAME = "pii-language-probe-client"
PROBE = "language-current"
VERIFICATION_METHOD = "local-pii-relay-v1"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fixture_rows():
    path = REPO / "docs/reference/gateway/pii-masking-categories.md"
    reference = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("| `"):
            tag, _, mark, justification = [value.strip() for value in line[1:-1].split("|")]
            tag = tag.strip("`")
            if tag in reference or mark not in ("", "●") or bool(justification) == bool(mark):
                raise VerificationError("The category reference table shape or decision is invalid")
            reference[tag] = {"mask": bool(mark)}

    fixture_dir = REPO / "tests/fixtures/pii"
    cases = {}
    for fixture in ("language-common-samples.json", "language-government-samples.json"):
        entries = json.loads((fixture_dir / fixture).read_text(encoding="utf-8"))
        if cases.keys() & entries.keys():
            raise VerificationError("Duplicate synthetic sample category")
        cases.update(entries)
    if len(reference) != 195 or cases.keys() != reference.keys():
        raise VerificationError("Synthetic samples must cover the complete category reference table")
    retained = {tag for tag, row in reference.items() if not row["mask"]}
    if retained != pii_rules.PRESERVED:
        raise VerificationError("The category table differs from the inference policy")
    for tag, sample in cases.items():
        if (not isinstance(sample.get("text"), str) or not sample["text"].strip()
                or u16_length(sample["text"]) > MAX_DOCUMENT_UNITS
                or ("target" in sample and sample["text"].count(sample["target"]) != 1)
                or sample.get("status") not in (None, "no_safe_fixture")):
            raise VerificationError(f"Invalid synthetic sample shape: {tag}")
    return {tag: {**sample, **reference[tag]} for tag, sample in cases.items()}


def gateway_target(arm, state, evidence):
    apim_name = state.get("apimName", "")
    language_name = state.get("languageName", "")
    if (not re.fullmatch(r"egakumi-pii-apim-[a-z0-9]{13}", apim_name)
            or not re.fullmatch(r"egakumi-pii-lang-[a-z0-9]{13}", language_name)):
        raise VerificationError("Complete deployment status verification before running samples")
    apim = group_id(state) + f"/providers/Microsoft.ApiManagement/service/{apim_name}"
    query = f"?api-version={APIM_API}"
    service = arm_ok(arm, "GET", apim + query, action="Read dedicated APIM gateway", evidence=evidence)["body"]
    parsed = urlsplit(service["properties"]["gatewayUrl"])
    if (parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), parsed.query, parsed.fragment) != (
            "https", f"{apim_name}.azure-api.net", "", "", ""):
        raise VerificationError("The test gateway URL is outside the dedicated APIM instance")
    return apim, f"https://{parsed.netloc}/{TEST_API}"


def connect_gateway(arm, apim, base):
    path = apim + f"/subscriptions/{USERNAME}/listSecrets?api-version={APIM_API}"
    response = arm_ok(arm, "POST", path, action="Read test API key")
    key = response.get("body", {}).get("primaryKey")
    if not isinstance(key, str) or not key:
        raise VerificationError("APIM did not return a usable dedicated API key")
    return Gateway(base, key)


def deploy_api(arm, state, evidence):
    apim, base = gateway_target(arm, state, evidence)
    language_name = state["languageName"]
    query = f"?api-version={APIM_API}"

    def put(path, body, action):
        existing = arm_ok(arm, "GET", path + query, action=f"Read resource before: {action}",
                          accepted=(200, 404), evidence=evidence)
        headers = {"If-Match": "*"} if existing["statusCode"] == 200 else None
        return arm_ok(arm, "PUT", path + query, body=body, headers=headers, action=action, evidence=evidence)

    api = apim + "/apis/" + TEST_API
    put(api, {"properties": {"displayName": "PII verification", "path": TEST_API, "protocols": ["https"],
                             "subscriptionRequired": True}}, "Create isolated test API")
    operation = api + "/operations/" + PROBE
    put(operation, {"properties": {"displayName": PROBE, "method": "POST", "urlTemplate": "/" + PROBE,
                                   "templateParameters": [], "responses": []}}, "Create Language probe")
    put(operation + "/policies/policy", {"properties": {"format": "rawxml", "value": probe_policy(language_name)}},
        "Install Language probe policy")
    subscription = apim + "/subscriptions/" + USERNAME
    put(subscription, {"properties": {"displayName": "PII verification client", "scope": "/apis/" + TEST_API,
                                      "state": "active"}}, "Create dedicated API subscription")
    return connect_gateway(arm, apim, base)


class Gateway:
    def __init__(self, base, key):
        self.base = base
        self.key = key

    def post(self, body):
        headers = {"Content-Type": "application/json", "Ocp-Apim-Subscription-Key": self.key}
        req = Request(self.base + "/" + PROBE, headers=headers,
                      data=json.dumps(body, ensure_ascii=False).encode(), method="POST")
        try:
            with build_opener(NoRedirect()).open(req, timeout=45) as response:
                return {"status": response.status, "body": json.load(response)}
        except HTTPError as exc:
            with exc:
                try:
                    return {"status": exc.code, "body": json.load(exc)}
                except ValueError:
                    return {"status": exc.code, "body": None}
        except (URLError, TimeoutError, ValueError) as exc:
            return {"status": None, "error": type(exc).__name__}


def u16_length(text):
    return len(text.encode("utf-16-le")) // 2


def expected_mask(text, entities):
    original = text.encode("utf-16-le")
    units = [original[i:i+2] for i in range(0, len(original), 2)]
    result = units.copy()
    for entity in entities:
        if not pii_rules.is_preserved(entity):
            start, end = entity["offset"], entity["offset"] + entity["length"]
            if not 0 <= start < end <= len(units):
                raise VerificationError("Language returned an entity range outside the synthetic sample")
            if start > 0 and 0xDC <= units[start][1] <= 0xDF:
                start -= 1
            if end < len(units) and 0xDC <= units[end][1] <= 0xDF:
                end += 1
            result[start:end] = [b"*\0"] * (end - start)
    return b"".join(result).decode("utf-16-le")


def detection_status(tag, case, entities):
    span = case.get("target")
    if span:
        begin = u16_length(case["text"].split(span, 1)[0])
        end = begin + u16_length(span)
        overlap = [entity for entity in entities
                   if entity["offset"] < end and entity["offset"] + entity["length"] > begin]
    else:
        overlap = entities
    if case.get("status") == "no_safe_fixture":
        return "no_safe_fixture"
    if any(tag in (entity.get("category"), entity.get("type")) for entity in overlap):
        return "expected_tag_detected"
    if overlap:
        return "different_tag_on_target"
    return "target_not_detected"


def language_request(documents, *, category=None):
    parameters = dict(pii_rules.PARAMETERS)
    if category is not None:
        parameters["piiCategories"] = [category]
    return {"kind": "PiiEntityRecognition", "analysisInput": {"documents": [
        {"id": str(index), "language": language, "text": text}
        for index, (language, text) in enumerate(documents)]}, "parameters": parameters}


class ProbeBackend:
    """合成文は1件1断片。検査記録を使わず、検出範囲は専用中継と同じ方法で検証する。"""

    def __init__(self, gateway, texts):
        self.gateway = gateway
        self.texts = texts
        self.response = None
        self.entities = {}

    def inspect(self, caller, documents, *, deadline, budget):
        if self.response is not None or [text for _, text in documents] != self.texts:
            raise PiiDetectionError()
        self.response = self.gateway.post(language_request(documents))
        if self.response["status"] != 200:
            raise PiiDetectionError()
        reply = self.response.get("body")
        ranges = mask_ranges(reply, documents)
        self.entities = {int(doc["id"]): doc["entities"] for doc in reply["results"]["documents"]}
        return ranges


def batch_run(gateway, items, *, profile="responses", mask=True):
    texts = [case["text"] for _, case in items]
    if not 1 <= len(texts) <= 5 or (profile == "prompt" and len(texts) != 1):
        raise VerificationError("Use one Language request per synthetic batch")
    field = {"responses": "input", "chat": "messages", "prompt": "prompt"}[profile]
    body = {field: texts[0] if profile == "prompt" else [{"role": "user", "content": text} for text in texts]}
    backend = ProbeBackend(gateway, texts)
    # 認証済みの合成主体から転送直前の本文まで。推論先や実行 ID への接続は作らない。
    relay = Runtime(None, backend, None, None, {})
    auth = Authorization("subscription:synthetic", mask, time.monotonic() + 180)
    output, error = None, None
    try:
        prepared, *_ = asyncio.run(relay.process(encode(body), auth, profile))
        output = parse(prepared)
    except Rejected as exc:
        error = exc.status

    probe_status = backend.response["status"] if backend.response is not None else None
    rows = {}
    for position, (tag, case) in enumerate(items):
        entities = backend.entities.get(position)
        masked = None
        if output is not None:
            masked = output[field] if profile == "prompt" else output[field][position]["content"]
        detected = "document_error" if probe_status == 200 else "service_error"
        policy = "not_observed"
        if not mask:
            detected = "bypass"
            policy = "passed" if backend.response is None and masked == case["text"] else "mismatch"
        elif entities is not None and masked is not None:
            detected = detection_status(tag, case, entities)
            policy = "passed" if masked == expected_mask(case["text"], entities) else "mismatch"
        rows[tag] = {"probeStatus": probe_status, "relayErrorStatus": error, "detectorStatus": detected,
                     "entities": entities or [], "afterMasking": masked, "policyCheck": policy}
    return rows, {"languageProbe": backend.response, "localOutput": output, "relayErrorStatus": error}


def batches(items, size=5):
    return [items[offset:offset+size] for offset in range(0, len(items), size)]


def save_report(evidence, report):
    for delay in (0, 0.25, 0.5, 1, 2):
        time.sleep(delay)
        try:
            protected_json(evidence / "results.json", report)
            return
        except PermissionError:
            if delay == 2:
                raise


def run_batches(gateway, items, report, evidence):
    with ThreadPoolExecutor(max_workers=4) as executor:
        outcomes = executor.map(lambda batch: batch_run(gateway, batch), batches(items))
        for rows, response in outcomes:
            for tag, row in rows.items():
                report["results"][tag]["inference"] = row
            report["operationResponses"].append({"operation": "responses", "tags": list(rows), "response": response})
            save_report(evidence, report)


def probe(gateway, tag, case):
    documents = [(case["language"], case["text"])]
    response = gateway.post(language_request(documents, category=tag))
    if response["status"] != 200:
        return {"detectorStatus": "service_error", "response": response}
    try:
        mask_ranges(response.get("body"), documents)
    except (PiiDetectionError, ValueError):
        return {"detectorStatus": "document_error", "response": response}
    row = response["body"]["results"]["documents"][0]
    return {"detectorStatus": detection_status(tag, case, row["entities"]),
            "entities": row["entities"], "providerRedactedText": row.get("redactedText"),
            "response": response}


def save_summary(report, evidence):
    rows = report["results"]
    summary = {field: dict(Counter(row.get(field, {}).get("detectorStatus", "not_run") for row in rows.values()))
               for field in ("inference", "explicitCategoryProbe")}
    summary["policyCheck"] = dict(Counter(row["inference"]["policyCheck"] for row in rows.values()))
    protected_json(evidence / "summary.json", {"verificationMethod": VERIFICATION_METHOD, **summary,
                                               "controls": {name: row["policyCheck"]
                                                            for name, row in report["controls"].items()}})

    labels = {"inference": "Language の既定条件での検出", "explicitCategoryProbe": "カテゴリ単独の追加確認",
              "policyCheck": "専用中継のローカル処理"}
    outcomes = {"expected_tag_detected": "想定タグを検出", "different_tag_on_target": "別タグを検出",
                "target_not_detected": "対象箇所を未検出", "no_safe_fixture": "安全な番号例なし",
                "service_error": "サービスエラー", "document_error": "文書エラー", "not_run": "未実施",
                "passed": "検出範囲と置換結果が一致", "mismatch": "検出範囲と置換結果が不一致",
                "not_observed": "マスク後本文を観測できず"}
    lines = ["# Azure Language の検出と PII 専用中継のローカル検証", "",
             f"API `{pii_rules.API_VERSION}`、検出モデル `{pii_rules.MODEL_VERSION}`。入力は合成データです。",
             "検証用 APIM は Language に接続します。専用中継のコードが手元で本文を処理します。"
             "配備先の APIM・ACA・Cosmos DB・推論モデルは検証対象外です。",
             "", "| 確認項目 | 判定 | 件数 |", "| --- | --- | ---: |"]
    for phase, values in summary.items():
        for result, count in values.items():
            lines.append(f"| {labels[phase]} | {outcomes.get(result, result)} | {count} |")
    lines.extend(["", "## 合成文による動作確認", ""])
    for name, label in (("chat", "Chat"), ("image", "画像生成のプロンプト"), ("responsesFalse", "Responses の検査無効時")):
        check = report["controls"][name]["policyCheck"]
        lines.append(f"- {label}　{'合格' if check == 'passed' else '不合格'}")
    lines.extend(["", "## 現行 API でのタグ別の実測", "",
                  "検出タグ欄には `category` を示し、`type` が異なる場合は括弧内に併記します。"
                  "対象箇所に重なる検出の `category` または `type` が想定タグと一致すれば「想定タグを検出」と判定します。",
                  "追加確認の詳細、実際に返った検出範囲、比較に使った応答は [results.json](results.json) にあります。", "",
                  "| 想定タグ | 合成文 | 検出タグ | 専用中継での処理後の本文 | 検出判定 |", "| --- | --- | --- | --- | --- |"])

    def cell(value):
        return (str(value) if value is not None else "").replace("&", "&amp;").replace("<", "&lt;") \
            .replace(">", "&gt;").replace("|", "&#124;").replace("\r", " ").replace("\n", " ")

    for tag, row in rows.items():
        primary = row["inference"]
        tags = []
        for entity in primary.get("entities", []):
            category = entity.get("category") or "(欠落)"
            subtype = entity.get("type")
            tags.append(f"{category} ({subtype})" if subtype and subtype != category else category)
        observed = ", ".join(dict.fromkeys(tags))
        verdict = outcomes[primary.get("detectorStatus", "not_run")]
        values = (f"`{tag}`", row["sample"]["text"], observed, primary.get("afterMasking"), verdict)
        lines.append("| " + " | ".join(map(cell, values)) + " |")

    target = private_parent(evidence / "results.md")
    fd, name = tempfile.mkstemp(prefix=".pii-", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            protect_new_path(type(target)(name))
            stream.write("\n".join(lines) + "\n")
        os.replace(name, target)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def retry_unobserved(gateway, cases, report, evidence):
    recovered = 0
    retryable = {None, 408, 429, 502, 503, 504}
    for tag, result in report["results"].items():
        previous = result["inference"]
        if previous["policyCheck"] != "not_observed" or previous["probeStatus"] not in retryable:
            continue
        for _ in range(2):
            rows, response = batch_run(gateway, [(tag, cases[tag])])
            report["operationResponses"].append({"operation": "responses", "tags": [tag],
                                                 "attempt": "retry", "response": response})
            result["inference"] = rows[tag]
            save_report(evidence, report)
            if rows[tag]["policyCheck"] != "not_observed":
                recovered += 1
                break
    print(f"Recovered local relay results from individual retries: {recovered}.", flush=True)


def verification_report(path, cases, *, run_id=None):
    conditions = {"verificationMethod": VERIFICATION_METHOD, "verificationRun": run_id,
                  "currentApi": pii_rules.API_VERSION, "modelVersion": pii_rules.MODEL_VERSION,
                  "policy": pii_rules.POLICY}
    if not path.is_file():
        return {**conditions, "results": {tag: {"sample": case} for tag, case in cases.items()},
                "operationResponses": []}
    report = json.loads(path.read_text(encoding="utf-8"))
    if any(report.get(key) != value for key, value in conditions.items()):
        raise VerificationError("Stored results require the same verification method, run and policy. Use a new verification environment")
    if {tag: row["sample"] for tag, row in report["results"].items()} != cases:
        raise VerificationError("Stored verification samples differ from the current fixtures")
    return report


def verify(arm, state, evidence):
    cases = fixture_rows()
    report = verification_report(evidence / "results.json", cases, run_id=state["nonce"])
    if report["operationResponses"]:
        apim, base = gateway_target(arm, state, evidence)
        gateway = connect_gateway(arm, apim, base)
        print("Resuming from protected verification results.", flush=True)
    else:
        save_report(evidence, report)
        gateway = deploy_api(arm, state, evidence)
        print("Verification API and isolated subscription deployed.", flush=True)
    warm = [("Email", cases["Email"])]
    if not report["operationResponses"]:
        for attempt in range(18):
            rows, response = batch_run(gateway, warm)
            if rows["Email"]["policyCheck"] == "passed":
                break
            if attempt == 17:
                protected_json(evidence / "warmup-failure.json", response)
                raise VerificationError("Isolated gateway or Language failed initial verification")
            time.sleep(10)
    current = [(tag, case) for tag, case in cases.items() if "inference" not in report["results"][tag]]
    run_batches(gateway, current, report, evidence)
    print(f"Local relay results recorded for all {len(cases)} categories.", flush=True)
    retry_unobserved(gateway, cases, report, evidence)
    pending = []
    for tag, case in cases.items():
        result = report["results"][tag]
        if (case.get("status") != "no_safe_fixture" and "explicitCategoryProbe" not in result
                and result["inference"]["detectorStatus"] != "expected_tag_detected"):
            pending.append((tag, case))
    with ThreadPoolExecutor(max_workers=4) as executor:
        for (tag, _), outcome in zip(pending, executor.map(lambda args: probe(gateway, *args), pending)):
            report["results"][tag]["explicitCategoryProbe"] = outcome
            save_report(evidence, report)
    controls = {}
    for name, profile, enabled in (("chat", "chat", True), ("image", "prompt", True),
                                   ("responsesFalse", "responses", False)):
        rows, response = batch_run(gateway, warm, profile=profile, mask=enabled)
        report["operationResponses"].append({"operation": profile, "mask": enabled, "tags": ["Email"],
                                             "response": response})
        controls[name] = rows["Email"]
    report["controls"] = controls
    save_report(evidence, report)
    save_summary(report, evidence)
    print("Verification results saved in the protected evidence directory.", flush=True)

    failed = any(row["inference"]["policyCheck"] != "passed" for row in report["results"].values())
    if failed or any(row["policyCheck"] != "passed" for row in controls.values()):
        raise VerificationError("Local relay processing failed or differed from the observed Language entities")
