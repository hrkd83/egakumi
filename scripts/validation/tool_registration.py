"""Responses のツール結果と、その直後にモデルが登録した画像・本文の業務判定を照合する。"""

import hashlib
import json
import re


class RegistrationError(ValueError):
    """送信記録とネイティブイベントから一意の登録を確認できない。"""


def require(condition, message):
    if not condition:
        raise RegistrationError(message)


def _content(parts):
    require(isinstance(parts, list) and parts, "missing tool output")
    normalized = []
    for part in parts:
        require(isinstance(part, dict), "invalid content item")
        kind = part.get("type")
        if kind in ("inputText", "input_text", "output_text", "text"):
            require(set(part) == {"type", "text"} and isinstance(part["text"], str), "invalid text item")
            normalized.append({"type": "inputText", "text": part["text"]})
        elif kind in ("inputImage", "input_image"):
            key = "imageUrl" if kind == "inputImage" else "image_url"
            require(set(part) <= {"type", key, "detail"} and isinstance(part.get(key), str), "invalid image item")
            image = {"type": "inputImage", "imageUrl": part[key]}
            if "detail" in part:
                require(part["detail"] in ("auto", "low", "high", "original"), "invalid image detail")
                image["detail"] = part["detail"]
            normalized.append(image)
        else:
            raise RegistrationError("unsupported content item")
    return normalized


def content_hash(parts):
    """型表記を揃えて順序・本文・画像と明示された画像解像度をハッシュに含める。"""
    encoded = json.dumps(_content(parts), ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def _forwarded_matches(source, forwarded):
    if isinstance(forwarded, str):
        forwarded = [{"type": "input_text", "text": forwarded}]
    expected, actual = _content(source), _content(forwarded)
    if len(actual) == len(expected) + 1:
        intro = forwarded[0]
        if (intro.get("type") == "input_text" and re.fullmatch(
                r"Script completed\nWall time \d+(?:\.\d+)? seconds\nOutput:\n", intro["text"])):
            actual = actual[1:]
    if len(expected) != len(actual):
        return False
    for sent, wanted, returned in zip(source, expected, actual):
        # この SDK の inputImage は imageUrl だけを受け取り、転送時に original を補う。
        if sent["type"] == "inputImage" and "detail" not in sent and returned.get("detail") == "original":
            returned.pop("detail")
        if wanted != returned:
            return False
    return True


def inventory_score(expected, actual):
    """画像の実数、本文の予約・発注数、引当可能数、出荷判断を個別に採点する。"""
    keys = ("observed", "reserved", "ordered")
    require(all(type(expected.get(k)) is int and expected[k] >= 0 for k in keys), "invalid expected count")
    available = max(0, expected["observed"] - expected["reserved"])
    decision = "ready" if available >= expected["ordered"] else "short"

    def count_matches(key, value):
        return type(actual.get(key)) is int and actual[key] == value

    note = actual.get("note")
    checks = {
        "fieldsMatchSchema": set(actual) == {*keys, "available", "decision", "note"},
        "observedCorrect": count_matches("observed", expected["observed"]),
        "textConditionsCorrect": all(count_matches(k, expected[k]) for k in ("reserved", "ordered")),
        "availableCorrect": count_matches("available", available),
        "decisionCorrect": actual.get("decision") == decision,
        "notePresent": isinstance(note, str) and bool(note.strip()),
    }
    return {**checks, "correct": all(checks.values()), "explicitUnknown": actual.get("decision") == "unknown"}


class NativeToolDelivery:
    """最初の呼び出しから実際の資料が返るまで、同じセルと1件のコールバックを追跡する。"""

    def __init__(self, *, allow_pragma_retries=False):
        self.allow_pragma_retries = allow_pragma_retries
        self.expected_pragma_error = None
        self.retry_pending = False
        self.outer_id = None
        self.output_kind = None
        self.tool_name = None
        self.cell = None
        self.content = None
        self.seen_calls = set()
        self.seen_cells = set()

    def start(self, call):
        identifier = call.get("call_id")
        require(self.outer_id is None and isinstance(identifier, str) and identifier
                and identifier not in self.seen_calls, "ambiguous native call")
        name = call.get("name")
        if self.cell is not None:
            require(call["type"] == "function_call" and name == "wait", "expected wait on yielded cell")
            args = call.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError as exc:
                    raise RegistrationError("invalid wait arguments") from exc
            require(isinstance(args, dict) and args.get("cell_id") == self.cell
                    and set(args) <= {"cell_id", "yield_time_ms", "max_tokens", "terminate"}
                    and args.get("terminate", False) is False
                    and all(type(args[k]) is int and args[k] >= 0 for k in ("yield_time_ms", "max_tokens") if k in args),
                    "different or terminated wait cell")
        else:
            require(name != "wait", "wait without yielded cell")
            if self.retry_pending:
                require(call["type"] == "custom_tool_call" and name == "exec", "expected retry of rejected exec")
        self.expected_pragma_error = None
        if (self.allow_pragma_retries and self.cell is None and call["type"] == "custom_tool_call"
                and name == "exec" and isinstance(call.get("input"), str)):
            first_line = call["input"].partition("\n")[0].strip()
            prefix = "// @exec:"
            if first_line.startswith(prefix):
                header = first_line[len(prefix):].strip()
                if header.isascii():
                    try:
                        json.loads(header)
                    except json.JSONDecodeError as exc:
                        if exc.msg == "Extra data" and exc.lineno == 1:
                            self.expected_pragma_error = (
                                "exec pragma must be valid JSON with supported fields "
                                f"`yield_time_ms` and `max_output_tokens`: trailing characters at line 1 column {exc.colno}"
                            )
        self.seen_calls.add(identifier)
        self.outer_id = identifier
        self.output_kind = call["type"] + "_output"
        self.tool_name = name

    def complete_callback(self, item, receipt):
        require(self.expected_pragma_error is None, "callback after malformed exec pragma")
        require((self.outer_id is not None or self.cell is not None) and self.content is None, "unbound dynamic call")
        args = item.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError as exc:
                raise RegistrationError("invalid callback arguments") from exc
        require(item.get("id") == receipt["callId"] and item.get("tool") == receipt.get("tool")
                and item.get("success") is True and isinstance(args, dict)
                and json.dumps(args, sort_keys=True) == json.dumps(receipt["arguments"], sort_keys=True)
                and content_hash(item.get("content_items")) == receipt.get("resultSha256"), "different callback")
        self.content = item["content_items"]

    def finish(self, result):
        require(self.outer_id is not None and result["type"] == self.output_kind
                and result.get("call_id") == self.outer_id, "unmatched native output")
        output = result.get("output")
        if (self.expected_pragma_error is not None and output == self.expected_pragma_error
                and self.content is None and self.cell is None):
            require(not self.retry_pending, "repeated exec pragma rejection")
            self.outer_id = self.expected_pragma_error = None
            self.retry_pending = True
            return "pragma-rejected"
        yielded = re.fullmatch(
            r"Script running with cell ID ([A-Za-z0-9][A-Za-z0-9:_-]{0,127})\nWall time \d+(?:\.\d+)? seconds\nOutput:\n",
            output) if isinstance(output, str) else None
        if yielded:
            cell = yielded.group(1)
            if self.cell is None:
                require(self.tool_name == "exec" and self.output_kind == "custom_tool_call_output"
                        and cell not in self.seen_cells, "invalid initial cell yield")
                self.seen_cells.add(cell)
            else:
                require(cell == self.cell, "wait yielded a different cell")
            self.cell = cell
            phase = "yield"
        else:
            require(self.content is not None, "unmatched native output")
            require(_forwarded_matches(self.content, output), "different forwarded output")
            phase = "wait" if self.cell is not None else "delivery"
            self.cell = self.content = None
        self.outer_id = None
        self.expected_pragma_error = None
        self.retry_pending = False
        return phase


def verify_tool_turn(thread, turn, model, registration_tool, fixtures, callbacks, events,
                     *, require_expected_image_count=False, response_steps=None, allow_pragma_retries=False):
    """送信時のコールバック列と、同じスレッド由来の公式イベントを1ターンだけ照合する。"""
    require(all(isinstance(x, str) and x for x in (thread, turn, model, registration_tool)), "missing scope")
    require(isinstance(fixtures, list) and fixtures and isinstance(callbacks, list)
            and len(callbacks) == len(fixtures) + 1, "missing callback")
    require(all(isinstance(c, dict) and isinstance(c.get("callId"), str) and c["callId"]
                and isinstance(c.get("tool"), str) and c["tool"]
                and isinstance(c.get("arguments"), dict) for c in callbacks), "invalid callback")
    require(len({c["callId"] for c in callbacks}) == len(callbacks), "duplicate callback id")
    require(all(c.get("tool") == registration_tool for c in callbacks[1:]), "unexpected registration tool")
    for f, delivery in zip(fixtures, callbacks):
        require(isinstance(f, dict) and isinstance(f.get("expected"), dict)
                and content_hash(f.get("contentItems")) == delivery.get("resultSha256"), "different pending fixture")
        if require_expected_image_count or "expectedImageCount" in f:
            planned = f.get("expectedImageCount")
            require(type(planned) is int and planned >= 0, "missing or invalid planned image count")
            sent = sum(part["type"] in ("inputImage", "input_image") for part in f["contentItems"])
            require(sent == planned, "sent image count differs from plan")

    require(isinstance(events, list), "invalid native trace")
    active = done = False
    closed = 0
    delivery = NativeToolDelivery(allow_pragma_retries=allow_pragma_retries)
    seen_responses = set()
    usage_id = None
    steps = []
    for ev in events:
        require(isinstance(ev, dict) and isinstance(ev.get("payload"), dict), "invalid event record")
        body = ev.get("payload") or {}
        kind, record = body.get("type"), ev.get("type")
        if record == "session_meta":
            require(body.get("id") == thread, "different session")
        if record == "event_msg" and kind == "task_started":
            require(not active, "overlapping turn")
            active = body.get("turn_id") == turn
            require(not (active and done), "repeated turn")
        if not active:
            continue
        if record == "event_msg" and kind == "task_complete":
            require(body.get("turn_id") == turn and not body.get("error") and delivery.outer_id is None
                    and delivery.cell is None and not delivery.retry_pending,
                    "unfinished turn")
            done, active = True, False
        elif record == "response_item" and kind in ("function_call", "custom_tool_call"):
            require(closed < len(callbacks), "ambiguous native call")
            delivery.start(body)
            usage_id = None
        elif record == "token_usage_record":
            response = body.get("response_id")
            require(body.get("thread_id") == thread and body.get("turn_id") == turn and body.get("model") == model
                    and isinstance(response, str) and response and response not in seen_responses, "ambiguous usage")
            seen_responses.add(response)
            if delivery.outer_id is not None:
                require(usage_id is None, "multiple model responses for one call")
                usage_id = response
            else:
                require(delivery.cell is None and not delivery.retry_pending and closed in (0, len(callbacks)),
                        "intervening model response")
        elif record == "event_msg" and kind == "item_completed":
            item = body.get("item") or {}
            require(isinstance(item, dict), "invalid completed item")
            if item.get("type") != "DynamicToolCall":
                continue
            require(closed < len(callbacks) and body.get("thread_id") == thread
                    and body.get("turn_id") == turn, "unbound dynamic call")
            delivery.complete_callback(item, callbacks[closed])
        elif record == "response_item" and kind in ("function_call_output", "custom_tool_call_output"):
            retrying = delivery.retry_pending
            phase = delivery.finish(body)
            require(usage_id is not None or (closed == 0 and phase == "delivery" and not retrying),
                    "unmatched native output")
            steps.append({"outerCallId": body["call_id"], "responseId": usage_id, "callbackIndex": closed, "phase": phase})
            if phase in ("delivery", "wait"):
                closed += 1
    require(done and not active and closed == len(callbacks), "incomplete native trace")
    scores = [inventory_score(f["expected"], c["arguments"]) for f, c in zip(fixtures, callbacks[1:])]
    if response_steps is not None:
        response_steps.extend(steps)
    return scores
