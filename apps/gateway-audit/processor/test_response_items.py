"""Synthetic byte-preservation tests for Responses input arrays."""

import unittest

from response_items import split_input


class ResponseItemTests(unittest.TestCase):
    def test_exact_slices_with_escaped_names_repeated_values_and_nested_json(self):
        first = '{"role":"user", "content":[{"text":"日本語 🧪, ] }"}]}'.encode()
        call = br'{"type":"function_call","call_id":"call_synthetic","arguments":"{\"x\":[1,2]}"}'
        result = br'{"type":"function_call_output","call_id":"call_synthetic","output":"\u3042"}'
        items = [first, call, result, first]
        gaps = [
            b' \r\n{ "tools":[{"input":["nested"]}], "in\\u0070ut" : [ \n',
            b' , ',
            b',\t',
            b'\n ,\r\n ',
            br' ], "instructions":"\"input\" : [],\n" }' + b'\r\n',
        ]
        body = b"".join(gap + item for gap, item in zip(gaps, items)) + gaps[-1]
        self.assertEqual(split_input(body), (gaps, items))

    def test_number_spelling_and_escapes_survive(self):
        items = [b"-0", b"1.00", b"1e+003", b"9" * 5000, b"null", b"true", br'"a\/b"', b'[false, 1]']
        body = b'{"input":[' + b",".join(items) + b"]}"
        gaps, actual = split_input(body)
        self.assertEqual(actual, items)
        self.assertEqual(gaps, [b'{"input":['] + [b","] * (len(items) - 1) + [b"]}"])

    def test_empty_array(self):
        body = b'{"input":[ \t\n ], "tools":[]}'
        self.assertEqual(split_input(body), ([body], []))

    def test_invalid_or_ambiguous_captures_do_not_expose_input(self):
        for body in (
            b"", b"[]", b"{}", b'{"input":"text"}', b'{"input":null}', b'{"data":{"input":[]}}',
            br'{"input":[],"in\u0070ut":[]}', b'{"input":[,]}', b'{"input":[1,]}', b'{"input":[01]}',
            b'{"input":[NaN]}', b'{"other":Infinity,"input":[]}', b'{"input":[1 2]}',
            b'{"input":[],"other":}', b'{"input":[],}', b'{"input":[]}\x0b', b'{"input":[]}{}',
            b'{"input":["\xff"]}', b'{"input":["synthetic\n"]}', b'{"input":[{"x":',
            b'{"input":[' + b"[" * 2000 + b"]" * 1999 + b"]}",
        ):
            with self.subTest(body=body[:32]):
                with self.assertRaises(ValueError) as caught:
                    split_input(body)
                self.assertEqual(str(caught.exception), "invalid or unsupported Responses input")
                self.assertIsNone(caught.exception.__context__)
