#!/usr/bin/env python3
"""Probe published Gateway media, document, Graph OBO and PII MCP operations.

Use only synthetic fixtures and a protected Gateway user credential. Invoking a
probe calls the deployed service and may incur usage charges. Evidence contains
only response checks and correlation metadata.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import json
import re
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4
import wave
import zlib

from catalog.standard_apis import API_DEFINITION_DIRECTORY, load_api_definitions
from clients.integration_client import auth_headers, correlations, json_shape, synthetic_body
from deployment.helpers.foundry_accounts import published_foundry_models
from deployment.helpers.foundry_receipt import publication_inventory, read_foundry_receipt
from deployment.lifecycle import protected_json
from operations.common import OperationContext, OperationError


DOCUMENT = "/tools/documents/v1"
SPEECH = "/models/azure-speech/v1"
TRANSCRIBE = "/models/openai-audio/v1/deployments/gpt-transcribe/transcriptions"
OPENAI_IMAGE = "/models/openai-images/v1"
GRAPH = "/tools/graph/v1/me"
MCP = "/tools/pii-v1-mcp/mcp"
PNG = b"\x89PNG\r\n\x1a\n"
MAX_RESPONSE = 24 * 1024 * 1024
PROMPT = "Illustrate a simple green leaf on a solid blue background. No lettering."
PHASES = ("document", "speech", "images", "graph", "mcp")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def json_bytes(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def pdf_fixture() -> bytes:
    """Generate a valid text PDF with byte offsets and no dependency on local files."""
    content = b"BT /F1 28 Tf 72 718 Td (SYNTHETIC LIBRARY TEST) Tj ET\n"
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream",
    )
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, item in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(b"%d 0 obj\n" % number + item + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        pdf.extend(b"%010d 00000 n \n" % offset)
    pdf.extend(b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref)
    return bytes(pdf)


def png_fixture() -> bytes:
    """Generate a small RGB illustration for both editing contracts."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    size = 512
    background = b"\x74\xa3\xc5"
    square = b"\x3a\x83\x53"
    plain_row = b"\0" + background * size
    drawn_row = b"\0" + background * 128 + square * 256 + background * 128
    pixels = plain_row * 128 + drawn_row * 256 + plain_row * 128
    return (PNG + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


def multipart(fields: dict[str, str], file: tuple[str, str, str, bytes]) -> tuple[str, bytes]:
    boundary = uuid4().hex
    head = f"--{boundary}\r\n".encode()
    chunks = []
    for name, value in fields.items():
        chunks.extend((head, f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(), value.encode(), b"\r\n"))
    name, filename, content_type, body = file
    chunks.extend((head, f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode(),
                   f"Content-Type: {content_type}\r\n\r\n".encode(), body, f"\r\n--{boundary}--\r\n".encode()))
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def object_body(wire: bytes) -> dict:
    value = json.loads(wire)
    if not isinstance(value, dict) or value.get("error") is not None:
        raise ValueError("Expected a successful JSON object")
    return value


def wav_shape(wire: bytes) -> bool:
    try:
        with wave.open(io.BytesIO(wire), "rb") as audio:
            frames = audio.getnframes()
            return ((audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (1, 2, 16000)
                    and frames > 0 and len(audio.readframes(frames)) == 2 * frames)
    except (wave.Error, EOFError):
        return False


def image_shape(value: dict) -> bool:
    images = value.get("data")
    if not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], dict):
        return False
    item = images[0]
    if "b64_json" in item:
        decoded = base64.b64decode(item["b64_json"], validate=True)
        return len(decoded) > 32 and decoded.startswith((PNG, b"\xff\xd8\xff"))
    url = urlsplit(item["url"])
    return url.scheme == "https" and bool(url.hostname) and not (url.username or url.password or url.fragment)


@dataclass
class Reply:
    status: int
    headers: dict[str, str]

    def getheader(self, key, default=None):
        return self.headers.get(key.lower(), default)


class Probe:
    """Send one HTTPS request at a time through curl without redirects or retries."""

    def __init__(self, origin: str, headers: dict, timeout: int):
        self.origin = origin
        self.headers = headers
        self.curl = shutil.which("curl.exe") or shutil.which("curl")
        if not self.curl:
            raise RuntimeError("curl is required")
        self.timeout = timeout
        self.rows = []

    def send(self, method, target, request_headers, body):
        def option(key, value):
            return f"{key} = {json.dumps(value, ensure_ascii=False)}\n"

        marker = b"\n__EGAKUMI_MEDIA_CURL__\n"
        config = option("url", self.origin + target) + option("request", method)
        config += "".join(option("header", f"{key}: {value}") for key, value in request_headers.items())
        config += option("header", "Expect:")
        config += option("write-out", marker.decode("ascii") + "%{json}\n%{header_json}\n")
        # Only generated fixtures enter this file. Credentials and response data stay in memory.
        with TemporaryDirectory(prefix="egakumi-media-") as directory:
            if body is not None:
                upload = Path(directory) / "synthetic-body"
                upload.write_bytes(body)
                config += option("data-binary", "@" + str(upload))
            received = subprocess.run(
                [self.curl, "--disable", "--config", "-", "--silent", "--show-error", "--proto", "=https",
                 "--http1.1", "--connect-timeout", "15", "--max-time", str(self.timeout),
                 "--max-filesize", str(MAX_RESPONSE)], input=config.encode("utf-8"), capture_output=True,
                timeout=self.timeout + 5,
            )
        wire, separator, fields = received.stdout.rpartition(marker)
        if not separator:
            return None, b"", {}, received.returncode
        # curl's header JSON may contain newlines between header fields.
        raw_metrics, newline, raw_headers = fields.partition(b"\n")
        if not newline:
            raise ValueError("curl did not return its header metadata")
        metrics = json.loads(raw_metrics)
        headers = {key: values[0] for key, values in json.loads(raw_headers).items() if len(values) == 1}
        return Reply(metrics["http_code"], headers), wire, metrics, received.returncode

    def request(self, label, method, target, *, body=None, media=None, headers=None, operation=None, check):
        identifier = str(uuid4())
        row = {"case": label, "operation": operation or target, "startedAtUtc": now(), "status": "failed",
               "requestId": identifier, "requestBytes": len(body) if body is not None else 0}
        request_headers = {**self.headers, "Connection": "close",
                           "x-request-id": identifier, "x-ms-client-request-id": identifier, **(headers or {})}
        if media:
            request_headers["Content-Type"] = media
        start = time.monotonic()
        try:
            response, wire, metrics, exit_code = self.send(method, target, request_headers, body)
            row["curlExitCode"] = exit_code
            if response is not None:
                row.update(httpStatus=response.status or None, correlationIds=correlations(response.headers),
                           firstHeaderSeconds=metrics["time_starttransfer"], uploadedBytes=metrics["size_upload"],
                           responseBytes=len(wire))
            if exit_code or response is None:
                return None
            result = check(response, wire)
            if result:
                row["status"] = "passed"
            return result
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, AttributeError, KeyError) as error:
            row["failureClass"] = type(error).__name__
            return None
        finally:
            row.update(finishedAtUtc=now(), elapsedSeconds=round(time.monotonic() - start, 4))
            self.rows.append(row)
            print(json.dumps({key: row[key] for key in ("case", "status", "httpStatus") if key in row}), flush=True)

    def json(self, label, method, target, *, body=None, check):
        return self.request(label, method, target, body=json_bytes(body) if body is not None else None,
                            media="application/json" if body is not None else None,
                            check=lambda response, wire: response.status == 200 and check(object_body(wire)))

    def unavailable(self, label, reason):
        self.rows.append({"case": label, "status": reason})


def accepted_document(response, wire):
    if response.status != 202:
        return None
    value = object_body(wire)
    identifier = str(UUID(value["operationId"]))
    expected = f"{DOCUMENT}/operations/{identifier}"
    ticket = value["ticket"]
    if (value.get("status") != "running" or value.get("model") != "prebuilt-read" or value["statusPath"] != expected
            or not re.fullmatch(r"[!-~]{1,4096}", ticket)):
        return None
    return expected, ticket


def document_result(response, wire):
    if response.status == 202 and object_body(wire).get("status") == "running":
        delay = response.getheader("Retry-After", "2")
        return "pending", max(1, min(int(delay), 15)) if re.fullmatch(r"[0-9]{1,4}", delay) else 2
    if response.status == 200:
        value = object_body(wire)
        result = value.get("analyzeResult") or {}
        content = " ".join(result.get("content", "").upper().split())
        if (result.get("apiVersion") == "2024-11-30" and result.get("modelId") == "prebuilt-read"
                and result.get("pages") and "SYNTHETIC LIBRARY TEST" in content):
            return "succeeded", 0
    return None


def document_cases(probe):
    result = probe.request("document-analyze", "POST", DOCUMENT + "/analyze?model=prebuilt-read",
                           body=pdf_fixture(), media="application/pdf", check=accepted_document)
    if not result:
        probe.unavailable("document-poll", "blockedByFirstStep")
        return
    target, ticket = result
    time.sleep(2)
    for _ in range(8):
        outcome = probe.request("document-poll", "GET", target, operation=DOCUMENT + "/operations/{operationId}",
                                headers={"X-Core-Document-Ticket": ticket}, check=document_result)
        if not outcome or outcome[0] == "succeeded":
            return
        time.sleep(outcome[1])
    probe.unavailable("document-result", "missingTerminalResponse")


def speech_cases(probe, models):
    ssml = ('<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="ja-JP">'
            '<voice name="ja-JP-NanamiNeural">これは合成音声の確認です。</voice></speak>').encode()
    probe.request("speech-tts", "POST", SPEECH + "/synthesize", body=ssml, media="application/ssml+xml",
                  headers={"Accept": "audio/wav"},
                  check=lambda response, wire: response.status == 200 and wav_shape(wire))
    wav = (Path(__file__).resolve().parents[2] / "apps/portal/public/samples/speech-ja-jp.wav").read_bytes()
    if not wav_shape(wav):
        raise ValueError("The bundled speech fixture is invalid")

    def speech_recognized(response, wire):
        if response.status != 200:
            return False
        value = object_body(wire)
        display = value.get("DisplayText") or (value.get("NBest") or [{}])[0].get("Display")
        return value.get("RecognitionStatus") == "Success" and isinstance(display, str) and bool(display.strip())

    probe.request("speech-stt", "POST", SPEECH + "/recognize", body=wav, media="audio/wav",
                  check=speech_recognized)
    if "gpt-transcribe" in models:
        media, body = multipart({}, ("file", "synthetic.wav", "audio/wav", wav))
        probe.request("openai-transcription", "POST", TRANSCRIBE, body=body, media=media,
                      check=lambda response, wire: response.status == 200 and bool(object_body(wire)["text"].strip()))
    else:
        probe.unavailable("openai-transcription", "noPublishedModelInState")


def image_cases(probe, models):
    openai = [name for name in ("gpt-image-2", "gpt-image-2.5-flare", "gpt-image-2.5-sunburst") if name in models]
    fixture = png_fixture()
    if openai:
        common = {"prompt": PROMPT, "size": "1024x1024", "quality": "low", "output_format": "png"}
        probe.json("openai-image-generate", "POST", OPENAI_IMAGE + "/generations",
                   body={"model": openai[0], "n": 1, **common}, check=image_shape)
        media, body = multipart(common, ("image[]", "synthetic.png", "image/png", fixture))
        edit_model = openai[min(1, len(openai) - 1)]
        probe.request("openai-image-edit", "POST", f"{OPENAI_IMAGE}/deployments/{edit_model}/edits", body=body, media=media,
                      check=lambda response, wire: response.status == 200 and image_shape(object_body(wire)))
    else:
        probe.unavailable("openai-image-generate", "noPublishedModelInState")
        probe.unavailable("openai-image-edit", "noPublishedModelInState")
    # 配備名はFoundryの候補、公開パスは同じ操作の定義から取得する。
    api, = load_api_definitions(API_DEFINITION_DIRECTORY / "blackforest-images-v1.json")
    paths = {op["name"]: "/" + api["path"] + op["urlTemplate"] for op in api["operations"]}
    constraints = api["authorization"]["operationConstraints"]
    for action, variants in (("generate", ("pro", "flex")), ("edit", ("flex", "pro"))):
        case = "flux-image-" + action
        for variant in variants:
            operation = f"flux2-{variant}-{action}"
            model, = constraints[operation]["allowedModels"]
            if model not in models:
                continue
            body = {"model": model, "prompt": PROMPT, "output_format": "jpeg"}
            if action == "edit":
                body["input_image"] = base64.b64encode(fixture).decode("ascii")
            probe.json(case, "POST", paths[operation], body=body, check=image_shape)
            break
        else:
            probe.unavailable(case, "noPublishedModelInState")


def graph_case(probe, subject):
    probe.json("graph-obo-me", "GET", GRAPH, check=lambda value: str(UUID(value["id"])) == subject)


def mcp_result(response, wire, identifier):
    if response.status != 200:
        return None
    media = response.getheader("Content-Type", "").split(";", 1)[0].lower()
    if media == "application/json":
        messages = [object_body(wire)]
    elif media == "text/event-stream":
        normalized = wire.decode("utf-8-sig").replace("\r\n", "\n")
        messages = []
        for event in normalized.split("\n\n"):
            data = "\n".join(line[5:].lstrip(" ") for line in event.splitlines() if line.startswith("data:"))
            if data and data != "[DONE]":
                messages.append(object_body(data.encode()))
    else:
        return None
    matches = [message for message in messages if message.get("id") == identifier and message.get("jsonrpc") == "2.0"]
    if len(matches) == 1 and isinstance(matches[0].get("result"), dict):
        return matches[0]["result"]
    return None


def mcp_case(probe):
    headers = {"Accept": "application/json, text/event-stream"}
    protocol = "2025-06-18"

    def send(method, params, check, identifier=None):
        value = {"jsonrpc": "2.0", "method": method, "params": params}
        if identifier is not None:
            value["id"] = identifier
        return probe.request("pii-mcp-" + method.replace("/", "-"), "POST", MCP, body=json_bytes(value),
                             media="application/json", headers=headers, check=check)

    def initialized(response, wire):
        result = mcp_result(response, wire, 1)
        if not result or not isinstance(result.get("capabilities", {}).get("tools"), dict):
            return None
        version = result.get("protocolVersion")
        if version not in ("2025-03-26", "2025-06-18", "2025-11-25"):
            return None
        session = response.getheader("Mcp-Session-Id")
        return (version, session) if session is None or re.fullmatch(r"[!-~]{1,256}", session) else None

    def advertised(response, wire):
        result = mcp_result(response, wire, 2) or {}
        return any(tool.get("name") == "pii_redact_text"
                   and set(tool.get("inputSchema", {}).get("properties", {})) == {"text", "language"}
                   for tool in result.get("tools", []))

    def masked(response, wire):
        result = mcp_result(response, wire, 3)
        if not result or result.get("isError"):
            return False
        value = result.get("structuredContent")
        if not isinstance(value, dict):
            text = [part.get("text") for part in result.get("content", []) if part.get("type") == "text"]
            value = object_body(text[0].encode()) if len(text) == 1 and isinstance(text[0], str) else None
        return json_shape("pii", value) and value["detectedCount"] > 0 and "alice@example.com" not in value["redactedText"]

    session = send("initialize", {"protocolVersion": protocol, "capabilities": {},
                                  "clientInfo": {"name": "egakumi-idps-regression", "version": "1.0"}}, initialized, 1)
    if session:
        headers["MCP-Protocol-Version"] = session[0]
        if session[1]:
            headers["Mcp-Session-Id"] = session[1]
        ready = send("notifications/initialized", {}, lambda response, wire: response.status in (200, 202, 204) and not wire)
        if ready and send("tools/list", {}, advertised, 2):
            send("tools/call", {"name": "pii_redact_text", "arguments": synthetic_body("pii", None, 0)}, masked, 3)
            return
    probe.unavailable("pii-mcp-tools-call", "blockedByFirstStep")


def target_identity(config, headers, timeout):
    origin = "https://" + config["gateway"]["publicHostName"]
    parsed = urlsplit(origin)
    if not parsed.hostname or parsed.username or parsed.path or parsed.query or parsed.fragment or parsed.port is not None:
        raise ValueError("Invalid Gateway origin")
    token = headers["Authorization"].removeprefix("Bearer ")
    if not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2}", token):
        raise ValueError("Invalid token format")
    encoded = token.split(".")[1]
    claims = object_body(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    entra = config["gateway"]["authentication"]["entra"]
    audience = entra["audience"]
    if (claims["tid"] != config["tenantId"] or claims["aud"] not in (audience, "api://" + audience)
            or entra["requiredScope"] not in claims["scp"].split() or claims["exp"] <= time.time() + timeout):
        raise ValueError("Use a current delegated token for the selected Gateway")
    return origin, str(UUID(claims["oid"]))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--params", required=True, type=Path)
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument("--phase", choices=(*PHASES, "all"), default="all")
    parser.add_argument("--timeout", type=int, default=150, help="Per-connection timeout in seconds")
    parser.add_argument("--label", required=True, help="Unique lowercase suffix for protected evidence")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9-]{1,32}", args.label) or not 10 <= args.timeout <= 300:
        parser.error("Use a simple lowercase label and a timeout from 10 to 300 seconds")
    try:
        ctx = OperationContext.load(args.params)
        headers = auth_headers(bearer_file=ctx.workspace.checked(args.token_file))
        origin, subject = target_identity(ctx.config, headers, args.timeout)
        phases = PHASES if args.phase == "all" else (args.phase,)
        models = set()
        if set(phases) & {"speech", "images"}:
            inventory = publication_inventory(ctx.config, ctx.state, read_foundry_receipt(ctx.workspace))
            models = {item["name"] for item in published_foundry_models(ctx.config, inventory)}
        evidence = ctx.workspace.checked(ctx.workspace.root / "evidence" / f"chapter-13-idps-media-{args.phase}-{args.label}.json")
        probe = Probe(origin, headers, args.timeout)
        handlers = {"document": document_cases, "speech": lambda current: speech_cases(current, models),
                    "images": lambda current: image_cases(current, models), "graph": lambda current: graph_case(current, subject),
                    "mcp": mcp_case}
        for phase in phases:
            try:
                handlers[phase](probe)
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
                probe.rows.append({"case": phase, "status": "failed", "failureClass": type(error).__name__})
        protected_json(evidence, {"observedAtUtc": now(), "phase": args.phase, "concurrency": 1, "cases": probe.rows})
        return 0 if probe.rows and all(row["status"] == "passed" for row in probe.rows) else 2
    except (OperationError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as error:
        print(json.dumps({"phase": args.phase, "status": "failed", "failureClass": type(error).__name__}), flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
