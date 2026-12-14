"""Exercise the shared PII expression against Azure with synthetic data only."""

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
from validation.pii.policy import masking_api_policy, masking_policy, probe_policy
from validation.pii_verification import APIM_API, REPO, VerificationError, arm_ok, group_id


CURRENT_API = "2025-11-01"
LATER_API = "2026-05-01"
MODEL = "2026-05-01"
TEST_API = "pii-validation"
USERNAME = "pii-verification-client"
OPERATIONS = {
    "language-current": CURRENT_API, "language-later": LATER_API,
    "responses": CURRENT_API, "responses-later": LATER_API, "chat": CURRENT_API, "image": CURRENT_API,
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fixture_rows():
    path = REPO / "docs/reference/gateway/pii-masking-categories.md"
    reference = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("| `"):
            tag, label, mark, justification = [value.strip() for value in line[1:-1].split("|")]
            tag = tag.strip("`")
            if tag in reference or mark not in ("", "●") or bool(justification) == bool(mark):
                raise VerificationError("The category reference table shape or decision is invalid")
            reference[tag] = {"mask": bool(mark), "inCurrentSchema": not label.endswith("†")}

    fixture_dir = REPO / "tests/fixtures/pii"
    cases = {}
    for fixture in ("language-common-samples.json", "language-government-samples.json"):
        entries = json.loads((fixture_dir / fixture).read_text(encoding="utf-8"))
        if cases.keys() & entries.keys():
            raise VerificationError("Duplicate synthetic sample category")
        cases.update(entries)
    if len(reference) != 195 or cases.keys() != reference.keys():
        raise VerificationError("Synthetic samples must cover the complete category reference table")
    for tag, sample in cases.items():
        if (not isinstance(sample.get("text"), str) or not sample["text"].strip()
                or len(sample["text"].encode("utf-16-le")) > 9600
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
    put(api + "/policies/policy", {"properties": {"format": "rawxml", "value": masking_api_policy()}},
        "Install shared PII verification preparation policy")
    subscription = apim + "/subscriptions/" + USERNAME
    put(subscription, {"properties": {"displayName": "PII verification client", "scope": "/apis/" + TEST_API,
                                      "state": "active"}}, "Create dedicated API subscription")
    keep = {tag for tag, case in fixture_rows().items() if not case["mask"]}
    for operation, version in OPERATIONS.items():
        operation_path = api + "/operations/" + operation
        put(operation_path, {"properties": {"displayName": operation, "method": "POST", "urlTemplate": "/" + operation,
                                            "templateParameters": [], "responses": []}},
            f"Create test operation {operation}")
        policy = (probe_policy(language_name, version) if operation.startswith("language-")
                  else masking_policy(language_name, keep=keep, api_version=version, operation_id=operation))
        put(operation_path + "/policies/policy", {"properties": {"format": "rawxml", "value": policy}},
            f"Install test policy {operation}")
    return connect_gateway(arm, apim, base)


class Gateway:
    def __init__(self, base, key):
        self.base = base
        self.key = key

    def post(self, operation, body, masking=None):
        headers = {"Content-Type": "application/json", "Ocp-Apim-Subscription-Key": self.key}
        if masking is not None:
            headers["X-PII-Masking"] = masking
        req = Request(self.base + "/" + operation, headers=headers,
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


def expected_mask(text, entities, keep):
    original = text.encode("utf-16-le")
    units = [original[i:i+2] for i in range(0, len(original), 2)]
    result = units.copy()
    for entity in entities:
        if entity.get("category") not in keep:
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
    if any(entity.get("category") == tag for entity in overlap):
        return "expected_tag_detected"
    if overlap:
        return "different_tag_on_target"
    return "target_not_detected"


def batch_run(gateway, operation, items, keep, masking=None):
    request = {"input": [{"content": case["text"]} for _, case in items]}
    response = gateway.post(operation, request, masking)
    record = response.get("body")
    data = record if isinstance(record, dict) else {}
    output = data.get("body")
    if isinstance(output, str):
        output = json.loads(output)
    documents = {str(doc["id"]): doc for doc in data.get("documents", [])}
    observed_rows = {}
    for position, (tag, case) in enumerate(items):
        observed = documents.get(str(position))
        entities = observed.get("entities") if observed else None
        masked = output["input"][position]["content"] if isinstance(output, dict) else None
        detected = detection_status(tag, case, entities) if isinstance(entities, list) else "service_error"
        if response["status"] != 200 or masked is None:
            policy = "not_observed"
        elif masking == "false":
            policy = "passed" if not documents and masked == case["text"] else "mismatch"
            detected = "bypass"
        elif not isinstance(entities, list):
            policy = "not_observed"
        else:
            policy = "passed" if masked == expected_mask(case["text"], entities, keep) else "mismatch"
        observed_rows[tag] = {"gatewayStatus": response["status"], "detectorStatus": detected,
                              "entities": entities or [], "afterMasking": masked, "policyCheck": policy}
    return observed_rows, response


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


def run_batches(gateway, operation, items, keep, report, evidence, field):
    with ThreadPoolExecutor(max_workers=4) as executor:
        outcomes = executor.map(lambda batch: batch_run(gateway, operation, batch, keep), batches(items))
        for rows, response in outcomes:
            for tag, row in rows.items():
                report["results"][tag][field] = row
            report["operationResponses"].append({"operation": operation, "tags": list(rows), "response": response})
            save_report(evidence, report)


def probe(gateway, operation, tag, case):
    request = {"kind": "PiiEntityRecognition", "analysisInput": {"documents": [
        {"id": "0", "language": case["language"], "text": case["text"]}]},
        "parameters": {"loggingOptOut": True, "modelVersion": MODEL, "stringIndexType": "Utf16CodeUnit",
                       "piiCategories": [tag]}}
    response = gateway.post(operation, request)
    if response["status"] != 200:
        return {"detectorStatus": "service_error", "response": response}
    documents = response.get("body", {}).get("results", {}).get("documents", [])
    if len(documents) != 1:
        return {"detectorStatus": "document_error", "response": response}
    row = documents[0]
    return {"detectorStatus": detection_status(tag, case, row.get("entities", [])),
            "entities": row.get("entities", []), "providerRedactedText": row.get("redactedText"),
            "response": response}


def save_summary(report, evidence):
    rows = report["results"]
    summary = {field: dict(Counter(row.get(field, {}).get("detectorStatus", "not_run") for row in rows.values()))
               for field in ("currentDefault", "laterDefault", "explicitCategoryProbe")}
    summary["currentPolicyCheck"] = dict(Counter(row.get("currentDefault", {}).get("policyCheck", "not_run")
                                                  for row in rows.values()))
    summary["laterPolicyCheck"] = dict(Counter(row.get("laterDefault", {}).get("policyCheck", "not_run")
                                                for row in rows.values()))
    protected_json(evidence / "summary.json", summary)

    labels = {"currentDefault": "現行 API の既定検出", "laterDefault": "新 API の既定検出",
              "explicitCategoryProbe": "カテゴリ指定の追加確認", "currentPolicyCheck": "現行 API の APIM 判定",
              "laterPolicyCheck": "新 API の APIM 判定"}
    outcomes = {"expected_tag_detected": "想定タグを検出", "different_tag_on_target": "別タグを検出",
                "target_not_detected": "対象箇所を未検出", "no_safe_fixture": "安全な番号例なし",
                "service_error": "サービスエラー", "document_error": "文書エラー", "not_run": "未実施",
                "passed": "APIM の結果が期待どおり", "mismatch": "APIM の結果が期待と不一致",
                "not_observed": "マスク後本文を観測できず"}
    lines = ["# PII マスキングの実サービス検証", "",
             f"現行 API `{CURRENT_API}`、追加確認 API `{LATER_API}`、検出モデル `{MODEL}`。入力は合成データです。",
             "", "| 確認項目 | 判定 | 件数 |", "| --- | --- | ---: |"]
    for phase, values in summary.items():
        for result, count in values.items():
            lines.append(f"| {labels[phase]} | {outcomes.get(result, result)} | {count} |")
    lines.extend(["", "## 現行 API でのタグ別の実測", "",
                  "追加確認の詳細、実際に返った検出範囲、比較に使った応答は [results.json](results.json) にあります。", "",
                  "| 想定タグ | 合成文 | 検出タグ | マスキング後の本文 | 検出判定 |", "| --- | --- | --- | --- | --- |"])

    def cell(value):
        return (str(value) if value is not None else "").replace("&", "&amp;").replace("<", "&lt;") \
            .replace(">", "&gt;").replace("|", "&#124;").replace("\r", " ").replace("\n", " ")

    for tag, row in rows.items():
        primary = row.get("currentDefault", {})
        observed = ", ".join(dict.fromkeys(entity.get("category") or "(欠落)" for entity in primary.get("entities", [])))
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


def retry_unobserved(gateway, cases, keep, report, evidence):
    recovered = 0
    retryable = {None, 408, 429, 502, 503, 504}
    for field, operation in (("currentDefault", "responses"), ("laterDefault", "responses-later")):
        for tag, result in report["results"].items():
            previous = result.get(field)
            if not previous or previous["policyCheck"] != "not_observed" or previous["gatewayStatus"] not in retryable:
                continue
            for _ in range(2):
                rows, response = batch_run(gateway, operation, [(tag, cases[tag])], keep)
                report["operationResponses"].append({"operation": operation, "tags": [tag],
                                                     "attempt": "retry", "response": response})
                result[field] = rows[tag]
                save_report(evidence, report)
                if result[field]["policyCheck"] != "not_observed":
                    recovered += 1
                    break
    print(f"Recovered model-bound bodies from individual retries: {recovered}.", flush=True)


def verify(arm, state, evidence):
    cases = fixture_rows()
    keep = {tag for tag, case in cases.items() if not case["mask"]}
    report_path = evidence / "results.json"
    previous_report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    if previous_report.get("operationResponses"):
        report = previous_report
        if {tag: row["sample"] for tag, row in report["results"].items()} != cases:
            raise VerificationError("Stored verification samples differ from the current fixtures")
        apim, base = gateway_target(arm, state, evidence)
        gateway = connect_gateway(arm, apim, base)
        print("Resuming from protected verification results.", flush=True)
    else:
        report = {"currentApi": CURRENT_API, "laterApi": LATER_API, "modelVersion": MODEL,
                  "results": {tag: {"sample": case} for tag, case in cases.items()}, "operationResponses": []}
        save_report(evidence, report)
        gateway = deploy_api(arm, state, evidence)
        print("Verification API and isolated subscription deployed.", flush=True)
    warm = [("Email", cases["Email"])]
    if not report["operationResponses"]:
        for attempt in range(18):
            rows, response = batch_run(gateway, "responses", warm, keep)
            if rows["Email"]["policyCheck"] == "passed":
                break
            if attempt == 17:
                protected_json(evidence / "warmup-failure.json", response)
                raise VerificationError("Isolated gateway or Language failed initial verification")
            time.sleep(10)
    current = [(tag, case) for tag, case in cases.items() if "currentDefault" not in report["results"][tag]]
    run_batches(gateway, "responses", current, keep, report, evidence, "currentDefault")
    print("Current API default runs recorded for all 195 categories.", flush=True)
    later = [(tag, case) for tag, case in cases.items()
             if not case["inCurrentSchema"] and "laterDefault" not in report["results"][tag]]
    run_batches(gateway, "responses-later", later, keep, report, evidence, "laterDefault")
    retry_unobserved(gateway, cases, keep, report, evidence)
    pending = []
    for tag, case in cases.items():
        if case.get("status") == "no_safe_fixture" or "explicitCategoryProbe" in report["results"][tag]:
            continue
        field, operation = (("currentDefault", "language-current") if case["inCurrentSchema"]
                            else ("laterDefault", "language-later"))
        if report["results"][tag][field]["detectorStatus"] != "expected_tag_detected":
            pending.append((operation, tag, case))
    with ThreadPoolExecutor(max_workers=4) as executor:
        for (_, tag, _), outcome in zip(pending, executor.map(lambda args: probe(gateway, *args), pending)):
            report["results"][tag]["explicitCategoryProbe"] = outcome
            save_report(evidence, report)
    controls = {}
    for operation, field in (("chat", "messages"), ("image", "prompt")):
        sample = cases["Email"]["text"]
        body = {field: [{"role": "user", "content": sample}] if operation == "chat" else sample}
        response = gateway.post(operation, body, "true")
        report["operationResponses"].append({"operation": operation, "tags": ["Email"], "response": response})
        value = response.get("body") or {}
        output = json.loads(value["body"]) if value.get("body") else {}
        masked = output.get(field)
        if operation == "chat" and masked:
            masked = masked[0]["content"]
        documents = value.get("documents", [])
        entities = documents[0].get("entities") if documents else None
        controls[operation] = {"status": response["status"], "afterMasking": masked,
                               "matchesExpected": response["status"] == 200 and isinstance(entities, list)
                               and masked == expected_mask(sample, entities, keep)}
    bypass_rows, bypass = batch_run(gateway, "responses", warm, keep, "false")
    report["operationResponses"].append({"operation": "responses", "mode": "false", "tags": ["Email"], "response": bypass})
    report["controls"] = {**controls, "responsesFalse": bypass_rows["Email"]}
    save_report(evidence, report)
    save_summary(report, evidence)
    print("Verification results saved in the protected evidence directory.", flush=True)

    failed = [(tag, field) for tag, row in report["results"].items()
              for field in ("currentDefault", "laterDefault")
              if (field == "currentDefault" or not cases[tag]["inCurrentSchema"])
              and row.get(field, {}).get("policyCheck") != "passed"]
    if failed or not all(control["matchesExpected"] for control in controls.values()) or bypass_rows["Email"]["policyCheck"] != "passed":
        raise VerificationError("APIM masking did not match the observed entities or the verification response was unavailable")
