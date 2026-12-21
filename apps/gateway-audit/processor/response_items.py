"""Split a captured Responses request without reserializing JSON values."""

import json
import re


class UnsupportedRequest(ValueError):
    """The sanitized request must remain in the full archive."""


def _reject_constant(_):
    # The standard decoder also accepts NaN and Infinity by default.
    raise ValueError


_JSON = json.JSONDecoder(parse_int=str, parse_float=str, parse_constant=_reject_constant)
_SPACE = re.compile(r"[ \t\r\n]*")


def _split(text, max_items):
    def skip(offset):
        return _SPACE.match(text, offset).end()

    def take(offset, token):
        if not text.startswith(token, offset):
            raise ValueError
        return skip(offset + 1)

    # raw_decode returns character positions. UTF-8 is reversible here because
    # the slices refer to the original text, including all JSON escape sequences.
    pos = take(skip(0), "{")
    found = False
    gaps, items = [], []
    last = 0
    while True:
        if not text.startswith('"', pos):
            raise ValueError
        name, end = _JSON.raw_decode(text, pos)
        pos = take(skip(end), ":")
        if name == "input":
            if found:
                raise ValueError
            found = True
            pos = take(pos, "[")
            if not text.startswith("]", pos):
                while True:
                    if len(items) >= max_items:
                        raise ValueError
                    _, end = _JSON.raw_decode(text, pos)
                    gaps.append(text[last:pos].encode("utf-8"))
                    items.append(text[pos:end].encode("utf-8"))
                    last = end
                    pos = skip(end)
                    if text.startswith("]", pos):
                        break
                    pos = take(pos, ",")
            pos = take(pos, "]")
        else:
            _, end = _JSON.raw_decode(text, pos)
            pos = skip(end)
        if text.startswith("}", pos):
            break
        pos = take(pos, ",")
    if take(pos, "}") != len(text) or not found:
        raise ValueError
    gaps.append(text[last:].encode("utf-8"))
    return gaps, items


def split_input(body: bytes, *, max_items: int = 4096) -> tuple[list[bytes], list[bytes]]:
    """Return alternating gaps and input items, including a final trailing gap."""
    if isinstance(body, bytes):
        try:
            return _split(body.decode("utf-8"), max_items)
        except (ValueError, RecursionError):
            # A decoder exception can retain the entire request in its context.
            pass
    raise UnsupportedRequest("invalid or unsupported Responses input")
