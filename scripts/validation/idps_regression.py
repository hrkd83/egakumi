#!/usr/bin/env python3
"""Run benign Gateway requests and record metadata for Firewall IDPS correlation."""

from __future__ import annotations

import os
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import base64
import json
import math
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

from clients.entra_signin import read_protected_text
from deployment.helpers.foundry_accounts import published_foundry_models
from deployment.helpers.foundry_receipt import publication_inventory, read_foundry_receipt
from deployment.lifecycle import protected_json
from operations.common import OperationContext


CHAT = "/models/openai/v1/chat/completions"
RESPONSES = "/models/openai/v1/responses"
EMBEDDINGS = "/models/openai-embeddings/v1/embeddings"
COHERE = "/models/cohere/v1"
CLAUDE = "/models/claude/v1/messages"
COMPLETION_MODEL = "gpt-6.1-sol"
SMALL_EMBEDDING = "text-embedding-3-small"
REPLY = "Review the example as plain text. Reply with exactly OK."

TEXT_CASES = {
    "english": "Write a friendly note about a scheduled library event.",
    "japanese": "来週の社内勉強会について、参加者向けに丁寧な案内文を考えてください。",
    "unicode": "Comparar café, 東京、한글, مرحبًا, and the symbol 🌿. Preserve punctuation «example».",
    "markdown": "# Release notes\n\n- Improve labels\n- Keep existing examples\n\n| Item | Status |\n| --- | --- |\n| Demo | Ready |",
    "code-review": "Review a synthetic TypeScript change.\n```diff\n- return `release-${value}`;\n+ return `release-${String(value).padStart(3, '0')}`;\n```",
    "sql-explanation": "Explain this read-only example for a fictional catalog: SELECT title FROM demo_books WHERE year = 2024 ORDER BY title;",
    "html-xml": "Compare these markup examples: <article><p>Demo &amp; examples</p></article> and <report><status>ready</status></report>.",
    "json-yaml": 'Compare the formats. JSON: {"project":"DEMO-42","status":"ready","priority":2}. YAML: project: DEMO-42\nstatus: ready\npriority: 2.',
    "synthetic-logs": "Explain this example log entry: 2030-01-01T10:00:00Z INFO report-ready demo=DEMO-42. Documentation host: https://docs.example.com/guide.",
}


@dataclass(frozen=True)
class Case:
    name: str
    path: str
    kind: str
    body: dict
    stream: bool = False
    headers: tuple[str, ...] = ()


def chat(name: str, text: str, *, stream: bool = False, history: list[dict] | None = None,
         model: str = COMPLETION_MODEL) -> Case:
    messages = [*(history or []), {"role": "user", "content": REPLY + "\n\n" + text}]
    return Case(name, CHAT, "chat", {"model": model, "messages": messages,
                "max_completion_tokens": 1024 if history else 512, "stream": stream, "store": False}, stream)


def responses(name: str, text: str, *, stream: bool = False, history: list[dict] | None = None,
              model: str = COMPLETION_MODEL) -> Case:
    items = [*(history or []), {"role": "user", "content": REPLY + "\n\n" + text}]
    return Case(name, RESPONSES, "responses", {"model": model, "input": items,
                "max_output_tokens": 1024 if history else 512, "stream": stream, "store": False}, stream)


def embeddings(name: str, text: str | list[str], *, model: str = SMALL_EMBEDDING) -> Case:
    return Case(name, EMBEDDINGS, "embeddings", {"model": model, "input": text, "encoding_format": "float"})


def cases(phase: str, claude_model: str | None = None, models: tuple[str, ...] = (COMPLETION_MODEL,)) -> list[Case]:
    seed = "A synthetic note for the gateway compatibility check."
    if phase == "baseline":
        return [responses("responses-control-before", seed), chat("chat-base", seed),
                embeddings("embeddings-base", seed), responses("responses-control-after", seed)]
    if phase == "corpus":
        return [request for i, (name, text) in enumerate(TEXT_CASES.items()) for request in
                (chat("chat-" + name, text, model=models[i % len(models)]),
                 responses("responses-" + name, text, model=models[i % len(models)]), embeddings("embed-" + name, text))]
    if phase == "workflows":
        history = [
            {"role": "user", "content": "The fictional release uses the label DEMO-42."},
            {"role": "assistant", "content": "I noted the fictional label DEMO-42."},
            {"role": "user", "content": "The following is a synthetic release checklist.\n" +
                "\n".join(f"Item {i:03d}: Confirm the documentation and example label." for i in range(1, 91))},
        ]
        schema = {"type": "object", "properties": {"status": {"type": "string", "enum": ["ready"]},
                  "priority": {"type": "integer"}}, "required": ["status", "priority"], "additionalProperties": False}
        review_model, chat_history_model, responses_history_model, structured_model = (models[i % len(models)] for i in range(1, 5))
        formatted = {"model": structured_model, "store": False, "max_output_tokens": 1024,
                     "input": "For a fictional project, return status ready and priority 2.",
                     "text": {"format": {"type": "json_schema", "name": "demo_status", "strict": True, "schema": schema}}}
        compatible_chat = {"model": "DeepSeek-V4-Flash", "max_tokens": 1024, "stream": False,
                           "messages": [{"role": "user", "content": REPLY + "\n\n" + TEXT_CASES["code-review"]}]}
        return [chat("chat-code-sse", TEXT_CASES["code-review"], stream=True),
                responses("codex-style-code-sse", TEXT_CASES["code-review"], stream=True, model=review_model),
                chat("chat-long-history-sse", seed, stream=True, history=history, model=chat_history_model),
                responses("codex-style-long-history-sse", seed, stream=True, history=history, model=responses_history_model),
                Case("deepseek-chat-code-review", CHAT, "chat", compatible_chat),
                Case("responses-structured-output", RESPONSES, "structured", formatted),
                embeddings("embeddings-batch", list(TEXT_CASES.values())),
                embeddings("embeddings-large", [TEXT_CASES["japanese"], TEXT_CASES["code-review"]],
                           model="text-embedding-3-large")]
    if phase == "web-search":
        return [Case("codex-style-cached-web-search", RESPONSES, "web-search", {"model": COMPLETION_MODEL,
                     "input": "Find IANA's official Example Domains page and cite it in one brief sentence.",
                     "store": False, "max_output_tokens": 2048, "tool_choice": "required",
                     "tools": [{"type": "web_search", "external_web_access": False}]})]
    if phase == "controls":
        return [Case("cohere-embed-control", COHERE + "/embed", "cohere", {"model": "Cohere-Embed-V5-Fast",
                    "texts": [TEXT_CASES["japanese"], TEXT_CASES["english"]], "input_type": "search_document",
                    "embedding_types": ["float"]}),
                Case("cohere-rerank-control", COHERE + "/rerank", "rerank", {"model": "Cohere-rerank-v4.0-fast",
                    "query": "Which document is about public libraries?", "top_n": 2,
                    "documents": ["The public library has extended its hours.", "A recipe for vegetable soup."]}),
                Case("pii-redaction-control", "/tools/pii/v1/redact", "pii", {"language": "en",
                     "text": "Send the fictional note to demo.reader@example.com."})]
    if phase == "claude" and claude_model:
        return [Case("claude-style-" + name, CLAUDE, "claude", {"model": claude_model, "max_tokens": 256,
                    "messages": [{"role": "user", "content": REPLY + "\n\n" + TEXT_CASES[name]}], "stream": stream},
                    stream, ("anthropic-version: 2023-06-01",))
                for name, stream in (("code-review", False), ("japanese", True))]
    return []


def response_text(value: dict) -> str:
    return "".join(part.get("text", "") for item in value.get("output", []) if item.get("type") == "message"
                   for part in item.get("content", []) if part.get("type") == "output_text")


def reply_ok(text: str) -> bool:
    return text.strip().strip("`*.").strip().upper() == "OK"


def finite_vectors(vectors: list, sizes: int, dimensions: int | None = None) -> bool:
    return (len(vectors) == sizes and all(isinstance(vector, list) and vector and
            all(type(item) in (int, float) and math.isfinite(item) for item in vector) for vector in vectors)
            and len({len(vector) for vector in vectors}) == 1 and (dimensions is None or len(vectors[0]) == dimensions))


def sse_details(wire: bytes, kind: str) -> dict:
    frames = []
    done = False
    for row in wire.decode("utf-8-sig").splitlines():
        if not row.startswith("data:"):
            continue
        data = row[5:].strip()
        if data == "[DONE]":
            done = True
        elif data:
            frames.append(json.loads(data))
    failures = [f for f in frames if f.get("error") or f.get("type") in ("error", "response.failed", "response.incomplete")]
    if kind == "chat":
        choices = [c for f in frames for c in f.get("choices", [])]
        normal = done and any(x.get("finish_reason") == "stop" for x in choices)
        text = "".join(c.get("delta", {}).get("content") or "" for c in choices)
    elif kind == "claude":
        normal = any(f.get("type") == "message_stop" for f in frames) and any(
            f.get("type") == "message_delta" and f.get("delta", {}).get("stop_reason") == "end_turn" for f in frames)
        text = "".join(f.get("delta", {}).get("text", "") for f in frames if f.get("type") == "content_block_delta")
    else:
        normal = any(f.get("type") == "response.completed" and f.get("response", {}).get("status") == "completed" for f in frames)
        text = "".join(f.get("delta", "") for f in frames if f.get("type") == "response.output_text.delta")
    result = {"shapeValid": normal and not failures and reply_ok(text), "normalTerminal": normal, "events": len(frames)}
    for failure in failures:
        response = failure.get("response") or {}
        error = failure.get("error") or response.get("error") or {}
        code = error.get("code") or error.get("type") or failure.get("code")
        if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", code):
            result["providerErrorCode"] = code
            break
    return result


def inspect(case: Case, wire: bytes) -> tuple[dict, dict]:
    if case.stream:
        return sse_details(wire, case.kind), {}
    value = json.loads(wire)
    if not isinstance(value, dict) or value.get("error") is not None:
        return {"shapeValid": False}, {}
    if case.kind == "chat":
        good = any(c.get("finish_reason") == "stop" and reply_ok(c.get("message", {}).get("content") or "")
                   for c in value.get("choices", []))
    elif case.kind == "claude":
        good = value.get("stop_reason") == "end_turn" and reply_ok("".join(x.get("text", "") for x in value.get("content", [])))
    elif case.kind == "claude-function":
        matches = [x for x in value.get("content", []) if x.get("type") == "tool_use" and x.get("name") == "lookup_demo_status"]
        good = (value.get("stop_reason") == "tool_use" and len(matches) == 1 and
                re.fullmatch(r"[A-Za-z0-9_-]{1,160}", matches[0].get("id", "")) is not None and
                matches[0].get("input") == {"project": "DEMO-42"})
        return {"shapeValid": good, "functionCallObserved": good}, {"call": matches[0]} if good else {}
    elif case.kind == "embeddings":
        found = value.get("data", [])
        vectors = [entry.get("embedding") for entry in found]
        count = len(case.body["input"]) if isinstance(case.body["input"], list) else 1
        dimensions = 1536 if case.body["model"] == SMALL_EMBEDDING else 3072
        good = {entry.get("index") for entry in found} == set(range(count)) and finite_vectors(vectors, count, dimensions)
        return {"shapeValid": good, "vectors": len(vectors), "dimensions": len(vectors[0]) if good else None}, {}
    elif case.kind == "cohere":
        vectors = value.get("embeddings", {}).get("float", [])
        good = finite_vectors(vectors, len(case.body["texts"]))
    elif case.kind == "rerank":
        results = value.get("results", [])
        good = len(results) == 2 and results[0].get("index") == 0 and {r.get("index") for r in results} == {0, 1}
    elif case.kind == "pii":
        redacted = value.get("redactedText", "")
        good = isinstance(redacted, str) and bool(redacted) and "demo.reader@example.com" not in redacted
    elif case.kind == "function":
        matches = [x for x in value.get("output", []) if x.get("type") == "function_call" and x.get("name") == "lookup_demo_status"]
        good = (value.get("status") == "completed" and len(matches) == 1 and
                re.fullmatch(r"[A-Za-z0-9_-]{1,160}", matches[0].get("call_id", "")) is not None and
                json.loads(matches[0].get("arguments", "{}")) == {"project": "DEMO-42"})
        return {"shapeValid": good, "functionCallObserved": good}, {"call": matches[0]} if good else {}
    elif case.kind == "structured":
        good = value.get("status") == "completed" and json.loads(response_text(value)) == {"status": "ready", "priority": 2}
    elif case.kind == "web-search":
        items = value.get("output", [])
        call = any(item.get("type") == "web_search_call" and item.get("status") == "completed" for item in items)
        quoted = any(annotation.get("type") == "url_citation" and isinstance(annotation.get("url"), str)
                     for item in items if item.get("type") == "message" for part in item.get("content", [])
                     for annotation in part.get("annotations", []))
        good = value.get("status") == "completed" and call and quoted
        return {"shapeValid": good, "searchCompleted": call, "citationPresent": quoted}, {}
    else:
        good = value.get("status") == "completed" and reply_ok(response_text(value))
    return {"shapeValid": good}, {}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def probe(curl: str, origin: str, token: str, case: Case) -> tuple[dict, dict]:
    def option(key, value):
        return key + " = " + json.dumps(value, ensure_ascii=False) + "\n"

    media = "text/event-stream" if case.stream else "application/json"
    body = json.dumps(case.body, ensure_ascii=False, separators=(",", ":"))
    cfg = option("url", origin + case.path) + option("request", "POST") + option("data-binary", body)
    for header in ("Authorization: Bearer " + token, "Content-Type: application/json", "Accept: " + media,
                   "Expect:", "Connection: close", *case.headers):
        cfg += option("header", header)
    marker = "__IDPS_REGRESSION_RESULT__"
    cfg += option("write-out", r"\n" + marker + r"%{http_code}|%{time_starttransfer}|%{time_total}|%header{apim-request-id}|%header{content-type}|%header{retry-after}|%header{retry-after-ms}\n")
    result = {"case": case.name, "operation": case.path, "startedAtUtc": now(),
              "requestBytes": len(body.encode("utf-8")), "streaming": case.stream,
              "model": case.body.get("model"), "status": "failed"}
    try:
        sent = subprocess.run([curl, "--disable", "--config", "-", "--silent", "--show-error", "--proto", "=https", "--http1.1",
                               "--connect-timeout", "15", "--max-time", "150", "--max-filesize", "8000000"],
                              input=cfg.encode("utf-8"), capture_output=True, timeout=158)
        binary, delim, tail = sent.stdout.rpartition(marker.encode("ascii"))
        fields = tail.strip().decode("ascii").split("|") if delim else ("0", "0", "0", "", "", "", "")
        status, first, total, corr, content_type, retry, retry_ms = fields
        result.update(httpStatus=int(status or 0), elapsedSeconds=float(total or 0), firstResponseSeconds=float(first or 0),
                      curlExit=sent.returncode, apimRequestId=corr if re.fullmatch(r"[A-Fa-f0-9-]{36}", corr) else None)
        if result["httpStatus"] != 200 or sent.returncode != 0:
            if retry.isdigit():
                result["retryAfterSeconds"] = int(retry)
            elif retry_ms.isdigit():
                result["retryAfterSeconds"] = math.ceil(int(retry_ms) / 1000)
            try:
                error = json.loads(binary).get("error", {})
                code = error.get("code") or error.get("type")
                if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", code):
                    result["providerErrorCode"] = code
            except (ValueError, TypeError, AttributeError):
                pass
            return result, {}
        if case.stream and not content_type.startswith("text/event-stream"):
            return result, {}
        checks, ref = inspect(case, binary)
        result.update(checks, status="passed" if checks["shapeValid"] else "failed")
        return result, ref
    except (ValueError, TypeError, KeyError, AttributeError, OSError, subprocess.TimeoutExpired) as error:
        result["errorClass"] = type(error).__name__
        return result, {}
    finally:
        result["finishedAtUtc"] = now()


def function_cases(send, model: str = COMPLETION_MODEL) -> list[dict]:
    tool = {"type": "function", "name": "lookup_demo_status", "description": "Read the state of a fictional project.",
            "strict": True, "parameters": {"type": "object", "properties": {"project": {"type": "string"}},
            "required": ["project"], "additionalProperties": False}}
    original = [{"role": "user", "content": "Call lookup_demo_status for the fictional project DEMO-42."}]
    payload = {"model": model, "input": original, "store": False, "max_output_tokens": 1024,
               "tools": [tool], "tool_choice": {"type": "function", "name": tool["name"]}}
    start, private = send(Case("codex-style-function-call", RESPONSES, "function", payload))
    if start["status"] != "passed":
        return [start, {"case": "codex-style-function-result", "status": "blockedByFirstStep"}]
    # The function is a fixture. No command or service is executed with model-provided arguments.
    call = private["call"]
    output = {"type": "function_call_output", "call_id": call["call_id"], "output": '{"status":"ready"}'}
    follow = {**payload, "input": [*original, call, output, {"role": "user", "content": "Reply with exactly OK."}],
              "tool_choice": "none"}
    return [start, send(Case("codex-style-function-result", RESPONSES, "responses", follow))[0]]


def claude_function_cases(send, model: str) -> list[dict]:
    tool = {"name": "lookup_demo_status", "description": "Read the state of a fictional project.",
            "input_schema": {"type": "object", "properties": {"project": {"type": "string"}},
                             "required": ["project"], "additionalProperties": False}}
    messages = [{"role": "user", "content": "Call lookup_demo_status for the fictional project DEMO-42."}]
    context = {"model": model, "messages": messages, "max_tokens": 256, "tools": [tool]}
    headers = ("anthropic-version: 2023-06-01",)
    body = {**context, "tool_choice": {"type": "tool", "name": tool["name"]}}
    start, private = send(Case("claude-style-function-call", CLAUDE, "claude-function", body, headers=headers))
    if start["status"] != "passed":
        return [start, {"case": "claude-style-function-result", "status": "blockedByFirstStep"}]
    call = private["call"]
    turn = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": '{"status":"ready"}'},
                                        {"type": "text", "text": "Reply with exactly OK."}]}
    follow = {**context, "messages": [*messages, {"role": "assistant", "content": [call]}, turn], "tool_choice": {"type": "none"}}
    return [start, send(Case("claude-style-function-result", CLAUDE, "claude", follow, headers=headers))[0]]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--params", required=True, type=Path)
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument("--phase", required=True, choices=("baseline", "corpus", "workflows", "controls", "tools", "web-search", "claude"))
    parser.add_argument("--parallel", type=int, choices=(1, 2, 3), default=1)
    parser.add_argument("--claude-model")
    parser.add_argument("--retry-throttled", action="store_true")
    parser.add_argument("--label", default="", help="Optional suffix for a separate protected evidence file")
    args = parser.parse_args()
    if args.label and not re.fullmatch(r"[a-z0-9-]{1,32}", args.label):
        parser.error("Use a simple lowercase label")
    if args.retry_throttled and args.parallel != 1:
        parser.error("Retry throttled cases serially")
    if (args.phase == "claude") != bool(args.claude_model):
        parser.error("--claude-model is required only for the published Claude phase")
    ctx = OperationContext.load(args.params)
    token = read_protected_text(ctx.workspace.checked(args.token_file)).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2}", token):
        parser.error("The protected Gateway user token is invalid")
    encoded = token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        entra = ctx.config["gateway"]["authentication"]["entra"]
        if (claims["tid"] != ctx.config["tenantId"] or claims["aud"] not in (entra["audience"], "api://" + entra["audience"])
                or entra["requiredScope"] not in claims["scp"].split() or (claims["exp"] - time.time()) < 160):
            parser.error("Use a current delegated token for the selected Gateway")
    except (ValueError, TypeError, KeyError, AttributeError):
        parser.error("Use a current delegated token for the selected Gateway")
    origin = "https://" + ctx.config["gateway"]["publicHostName"]
    target = urlsplit(origin)
    if target.scheme != "https" or not target.hostname or target.username or target.path or target.query or target.fragment:
        parser.error("The selected Gateway origin is invalid")
    curl = shutil.which("curl.exe") or shutil.which("curl")
    if not curl:
        parser.error("curl is required")

    def send(case):
        data, follow = probe(curl, origin, token, case)
        throttled = []
        while (args.retry_throttled and len(throttled) < 2 and (data.get("httpStatus") == 429 or
               data.get("providerErrorCode", "").casefold() in ("rate_limit_exceeded", "ratelimitreached", "too_many_requests"))):
            delay = data.get("retryAfterSeconds", 45) + 1
            if delay > 125 or claims["exp"] < time.time() + delay + 160:
                break
            throttled.append(data)
            print(json.dumps({"case": case.name, "status": "retrying", "httpStatus": data.get("httpStatus")}), flush=True)
            time.sleep(delay)
            data, follow = probe(curl, origin, token, case)
        if throttled:
            data["throttledAttempts"] = throttled
        print(json.dumps({k: data[k] for k in ("case", "status", "httpStatus") if k in data}), flush=True)
        if args.parallel == 1:
            time.sleep(0.4)
        return data, follow

    models = (COMPLETION_MODEL,)
    if args.phase in ("corpus", "workflows", "tools"):
        inventory = publication_inventory(ctx.config, ctx.state, read_foundry_receipt(ctx.workspace))
        published = {item.get("name") for item in published_foundry_models(ctx.config, inventory)}
        candidates = (COMPLETION_MODEL, "gpt-6-sol", "gpt-5.6-sol", "gpt-6-luna", "gpt-6-astra")
        models = tuple(name for name in candidates if name in published)
        if not models:
            parser.error("No compatible text deployment is published for this phase")
    if args.phase == "tools":
        results = function_cases(send, models[1 % len(models)])
    else:
        with ThreadPoolExecutor(max_workers=args.parallel) as pool:
            results = [data for data, _ in pool.map(send, cases(args.phase, args.claude_model, models))]
        if args.phase == "claude":
            results.extend(claude_function_cases(send, args.claude_model))
    suffix = "-" + args.label if args.label else ""
    evidence = ctx.workspace.checked(ctx.workspace.root / "evidence" / f"chapter-13-idps-regression-{args.phase}{suffix}.json")
    protected_json(evidence, {"observedAtUtc": now(), "phase": args.phase, "concurrency": args.parallel, "cases": results})
    return 0 if results and all(row["status"] == "passed" for row in results) else 2


if __name__ == "__main__":
    raise SystemExit(main())
