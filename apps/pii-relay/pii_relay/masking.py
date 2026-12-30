"""APIM 認証後の入力だけを検査し、全断片の検査が成功した場合に置換結果を返す。"""
from copy import deepcopy
from dataclasses import dataclass
from itertools import islice
import json
import re
from time import monotonic
from uuid import UUID

from .pii_reuse import (
    InspectionBudget, MAX_DOCUMENT_UNITS, PiiDetectionError, PiiLimitError,
    PiiUnavailable, checked_spans,
)


class MaskError(Exception):
    """原文やサービスの応答を例外本文へ含めない。"""

    def __init__(self, status_code: int):
        super().__init__("PII inspection failed")
        self.status_code = status_code


def create_backend():
    from .pii_backend import create_backend as connect
    return connect()


_TEXT = frozenset("""
    text content input output arguments instructions summary reasoning_content reasoning refusal
    stdout stderr command commands diff query queries description title url domain domains
    pattern path workdir working_directory filename quote title_text
""".split())
_STRUCTURE = frozenset("""
    annotations action sources container tool_calls function function_call operation execution outcome
""".split())
_MAPS = {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"}
_LISTS = {"allOf", "anyOf", "oneOf", "prefixItems", "items"}
_CHILDREN = {
    "items", "contains", "not", "if", "then", "else", "additionalProperties", "additionalItems",
    "unevaluatedItems", "unevaluatedProperties", "propertyNames", "contentSchema",
}
_LOCATION = ("city", "country", "region", "timezone")
_JAPANESE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
_OVERLAP = 256
_RESPONSE_BATCH = 64


def _check_subject(value):
    if isinstance(value, str):
        if re.fullmatch(r"subscription:[A-Za-z0-9._-]{1,256}", value):
            return
        if re.fullmatch(r"user:[a-f0-9-]{36}:[a-f0-9-]{36}", value):
            try:
                ids = value.split(":")[1:]
                if all(str(UUID(v)) == v and UUID(v).int for v in ids):
                    return
            except ValueError:
                pass
    raise MaskError(403)


def _obj(value):
    return value if isinstance(value, dict) else {}


def _objects(value):
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


@dataclass
class _Target:
    parent: dict | list
    key: str | int
    fixed: bool = False
    masked: bytearray | None = None

    def apply(self, start, text, last, ranges):
        # Language は UTF-16 座標を返す。伏せ字も同じ単位にして重複部分の位置を保つ。
        for offset, length in checked_spans(ranges, text.encode("utf-16-le")):
            if self.fixed:
                raise MaskError(422)
            if self.masked is None:
                self.masked = bytearray(self.parent[self.key], "utf-16-le")
            pos = (start + offset) * 2
            self.masked[pos:pos + length * 2] = b"*\x00" * length
        if not last or self.masked is None:
            return
        value = self.masked.decode("utf-16-le")
        self.masked = None
        if self.key == "arguments" and self.parent[self.key].lstrip().startswith(("{", "[")):
            try:
                json.loads(value)
            except (ValueError, RecursionError):
                raise MaskError(422) from None
        self.parent[self.key] = value


def _direct(obj, *fields):
    for key in fields:
        if isinstance(obj.get(key), str):
            yield _Target(obj, key)


def _strings(parent, key, *, fixed=False):
    value = parent[key]
    if isinstance(value, str):
        yield _Target(parent, key, fixed)
    elif isinstance(value, (list, dict)):
        for child in value if isinstance(value, dict) else range(len(value)):
            yield from _strings(value, child, fixed=fixed)


def _message(node, search=False):
    # 未知の枝、入力ファイル、暗号化された項目には降りない。
    if isinstance(node, list):
        for item in node:
            yield from _message(item)
    elif isinstance(node, dict):
        for key, value in node.items():
            if search and key == "arguments" and isinstance(value, dict):
                yield from _strings(node, key)
            elif key in _TEXT or key in _STRUCTURE:
                if key in _TEXT:
                    if isinstance(value, str):
                        yield _Target(node, key)
                    elif isinstance(value, list):
                        for index, part in enumerate(value):
                            if isinstance(part, str):
                                yield _Target(value, index)
                yield from _message(value)


def _schema_targets(schemas):
    # 説明・用例の置換だけを許可。定数・列挙値等は変更が必要なら転送を止める。
    for schema in schemas:
        for key, value in schema.items():
            if key in _MAPS and isinstance(value, dict):
                schemas.extend(s for s in value.values() if isinstance(s, dict))
            elif key in _LISTS and isinstance(value, list):
                schemas.extend(_objects(value))
            elif key in _CHILDREN and isinstance(value, dict):
                schemas.append(value)
            elif key not in ("type", "required", "$ref", "$dynamicRef"):
                descriptive = key in ("title", "description", "$comment", "examples")
                yield from _strings(schema, key, fixed=not descriptive)


def _targets(body, profile):
    meta = _obj(body.get("client_metadata"))
    yield from _direct(meta, *meta)
    if profile == "prompt":
        yield from _direct(body, "prompt")
        return
    if profile == "chat":
        location = _obj(_obj(body.get("web_search_options")).get("user_location"))
        yield from _direct(_obj(location.get("approximate")), *_LOCATION)
        yield from _direct(_obj(body.get("prediction")), "content")
        source = body.get("messages")
    else:
        yield from _direct(body, "instructions", "input")
        source = body.get("input")

    tools, schemas = [], []
    for item in _objects(source):
        if item.get("type") in ("tool_search_output", "additional_tools"):
            tools.extend(_objects(item.get("tools")))
        yield from _message(item, search=item.get("type") == "tool_search_call")

    for key in ("tools", "functions"):
        tools.extend(_objects(body.get(key)))
    for tool in tools:
        tools.extend(_objects(tool.get("tools")))
        signature = tool["function"] if isinstance(tool.get("function"), dict) else tool
        if isinstance(signature.get("parameters"), dict):
            schemas.append(signature["parameters"])
        yield from _direct(tool, "description")
        if signature is not tool:
            yield from _direct(signature, "description")
        yield from _direct(_obj(tool.get("format")), "definition")
        yield from _direct(_obj(tool.get("user_location")), *_LOCATION)
        domains = _obj(tool.get("filters")).get("allowed_domains")
        if isinstance(domains, list):
            for i, value in enumerate(domains):
                if isinstance(value, str):
                    yield _Target(domains, i)
    for fmt in (_obj(body.get("text")).get("format"), body.get("response_format")):
        if isinstance(fmt, dict):
            options = fmt["json_schema"] if isinstance(fmt.get("json_schema"), dict) else fmt
            yield from _direct(options, "description")
            if isinstance(options.get("schema"), dict):
                schemas.append(options["schema"])
    yield from _schema_targets(schemas)


def _parts(text):
    # 元の大きな本文を UTF-16 に一括複製せず、サロゲートの境界で断片長を調整。
    index = start = 0
    while index < len(text):
        raw = text[index:index + MAX_DOCUMENT_UNITS].encode("utf-16-le")
        end = min(len(raw), MAX_DOCUMENT_UNITS * 2)
        if end < len(raw) and 0xdc <= raw[end + 1] <= 0xdf:
            end -= 2
        part = raw[:end].decode("utf-16-le")
        last = index + len(part) == len(text)
        yield start, part, last
        if last:
            return
        advance = end - 2 * _OVERLAP
        if 0xdc <= raw[advance + 1] <= 0xdf:
            advance -= 2
        index += len(raw[:advance].decode("utf-16-le"))
        start += advance // 2


def _documents(body, profile):
    for target in _targets(body, profile):
        text = target.parent[target.key]
        if not text or text.isspace():
            continue
        language = "ja" if _JAPANESE.search(text) else "en"
        for start, part, last in _parts(text):
            yield (language, part), target, start, last


def mask_payload(payload: dict, profile: str, caller_id: str, backend, *, deadline: float) -> dict:
    """各 REST 要求・response.create・response.inject に届いた入力を一度だけ検査する。"""
    if profile not in ("responses", "chat", "prompt"):
        raise MaskError(500)
    if not isinstance(payload, dict):
        raise MaskError(400)
    _check_subject(caller_id)
    if monotonic() >= deadline:
        raise MaskError(503)
    try:
        body = deepcopy(payload)
        documents = _documents(body, profile)
        budget = InspectionBudget()
        # Chat と画像生成は要求全体で新規検査数を判定。Responses はバッチ単位。
        count = _RESPONSE_BATCH if profile == "responses" else 4097
        while batch := list(islice(documents, count)):
            if len(batch) > 4096:
                raise MaskError(413)
            if monotonic() >= deadline:
                raise MaskError(503)
            rows = backend.inspect(caller_id, [doc for doc, *_ in batch], deadline=deadline, budget=budget)
            if not isinstance(rows, (list, tuple)) or len(rows) != len(batch):
                raise MaskError(502)
            for ((_, text), target, start, last), spans in zip(batch, rows):
                target.apply(start, text, last, spans)
        if monotonic() >= deadline:
            raise MaskError(503)
        return body
    except MaskError:
        raise
    except PiiLimitError:
        raise MaskError(413) from None
    except (PiiUnavailable, TimeoutError):
        raise MaskError(503) from None
    except PiiDetectionError as error:
        raise MaskError(error.status_code) from None
    except (UnicodeError, RecursionError, ValueError):
        raise MaskError(400) from None
    except Exception:
        raise MaskError(502) from None
