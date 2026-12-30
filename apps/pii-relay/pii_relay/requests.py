"""REST と Responses WebSocket で共有する入力制約。"""

import json


class Rejected(Exception):
    def __init__(self, status=400, code="invalid_request"):
        super().__init__(code)
        self.status = status
        self.code = code


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise Rejected()
    return data


def _invalid_number(_):
    raise Rejected()


def parse(raw):
    try:
        value = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"),
                           object_pairs_hook=_unique, parse_constant=_invalid_number)
    except (ValueError, RecursionError):
        raise Rejected() from None
    if not isinstance(value, dict):
        raise Rejected()
    return value


def encode(body):
    try:
        return json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    except (ValueError, RecursionError):
        raise Rejected() from None


def _objects(items):
    if isinstance(items, list):
        yield from (v for v in items if isinstance(v, dict))


def _kind(item):
    return item.get("type") if isinstance(item, dict) else None


def _local(tool):
    return _kind(tool.get("environment")) == "local"


def _tools(declared, choice):
    local_shell = False
    for tool in declared:
        kind = _kind(tool)
        if kind in ("code_interpreter", "file_search", "mcp"):
            raise Rejected(403, "forbidden_tool")
        if kind == "namespace":
            declared.extend(_objects(tool.get("tools")))
        if kind == "shell":
            if not _local(tool):
                raise Rejected(403, "forbidden_tool")
            local_shell = True
        mask = tool.get("input_image_mask")
        if isinstance(mask, dict) and mask.get("file_id") is not None:
            raise Rejected(403, "forbidden_reference")
    if isinstance(choice, dict):
        selected = _objects(choice.get("tools")) if _kind(choice) == "allowed_tools" else [choice]
        for tool in selected:
            if _kind(tool) in ("code_interpreter", "file_search", "mcp"):
                raise Rejected(403, "forbidden_tool")
            if _kind(tool) == "shell" and (not local_shell or (
                    tool.get("environment") is not None and not _local(tool))):
                raise Rejected(403, "forbidden_tool")


def responses(body, prior_images=0):
    """共有資源の参照を検査してから、古いツール出力の画像だけを省略する。"""
    if any(body.get(k) is not None for k in ("prompt", "agent_reference", "agent_session_id")):
        raise Rejected(403, "forbidden_reference")
    tools = list(_objects(body.get("tools")))
    total = prior_images
    replaceable = []
    latest = 0
    for item in _objects(body.get("input")):
        kind = _kind(item)
        if kind in ("item_reference", "code_interpreter_call", "mcp_call", "mcp_list_tools",
                    "mcp_approval_request", "mcp_approval_response") or (
                kind is None and item.get("id") is not None):
            raise Rejected(403, "forbidden_reference")
        if kind == "shell_call" and not _local(item):
            raise Rejected(403, "forbidden_tool")
        if kind in ("additional_tools", "tool_search_output"):
            tools.extend(_objects(item.get("tools")))
        output = item.get("output")
        content = item.get("content")
        for part in (item, *_objects(content), *_objects(output), output):
            if isinstance(part, dict) and part.get("file_id") is not None:
                raise Rejected(403, "forbidden_reference")
        if kind == "message" or (kind is None and "role" in item):
            total += sum(_kind(p) == "input_image" for p in _objects(content))
        elif kind in ("function_call_output", "custom_tool_call_output"):
            images = [p for p in _objects(output) if _kind(p) == "input_image"]
            if images:
                total += len(images)
                latest = len(images)
                replaceable.extend(images)
        elif kind == "computer_call_output" and _kind(output) == "computer_screenshot":
            total += 1
            latest = 0
    _tools(tools, body.get("tool_choice"))
    if total > 50:
        if prior_images or total - 50 > len(replaceable) - latest:
            raise Rejected(400, "RESPONSES_IMAGE_LIMIT_EXCEEDED")
        for image in replaceable[:total - 50]:
            image.clear()
            image.update(type="input_text", text="[Earlier tool image omitted by the gateway.]")
    return min(total, 50)


def rest(body, profile):
    if profile == "responses":
        if body.get("previous_response_id") is not None:
            raise Rejected(403, "forbidden_reference")
        responses(body)
        if "conversation" in body:
            body["conversation"] = None
        if "background" in body:
            body["background"] = False
    if profile in ("responses", "chat"):
        body["store"] = False
