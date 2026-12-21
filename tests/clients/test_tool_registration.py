"""独立した架空の出荷票で、正答と呼び出しの取り違えを別々に検査する。"""

from copy import deepcopy
import base64
from itertools import groupby
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from validation.coverage_client import example_tool_turn, verify_registration_capture
from validation.tool_registration import RegistrationError, content_hash, verify_tool_turn
from deployment.helpers.private_permissions import protect_new_path


def two_cards():
    capture = example_tool_turn()
    second = deepcopy(capture["fixtures"][0])
    second["contentItems"][0]["text"] += " Use the second display tray."
    capture["fixtures"].append(second)
    callbacks = capture["callbacks"]
    last = {**deepcopy(callbacks[-1]), "callId": "second-submission"}
    callbacks[-1]["resultSha256"] = content_hash(second["contentItems"])
    callbacks.append(last)

    # 登録するツールの返値が、最後の受領証から次の票に変わる。
    events = capture["events"]
    close = events.pop()
    preceding = events[-4:]
    final = deepcopy(preceding)
    preceding[2]["payload"]["item"]["content_items"] = second["contentItems"]
    preceding[3]["payload"]["output"] = [
        {"type": "input_text", "text": second["contentItems"][0]["text"]},
        {"type": "input_image", "image_url": second["contentItems"][1]["imageUrl"]},
    ]
    final[0]["payload"]["call_id"] = final[3]["payload"]["call_id"] = "outside-final"
    final[1]["payload"]["response_id"] = "last-usage"
    final[2]["payload"]["item"]["id"] = last["callId"]
    events.extend([*final, close])
    return capture


def yielded_turn(repeat=False):
    """2枚目を返す処理が、同じセルの待機を経て完了する架空の公式記録。"""
    capture = two_cards()
    events = capture["events"]
    outer, usage, callback, output = events[6:10]
    outer["payload"]["name"] = "exec"
    steps = [outer, usage]
    running = "Script running with cell ID mock-cell\nWall time 2.5 seconds\nOutput:\n"
    for index in range(2 if repeat else 1):
        call = steps[-2]["payload"]
        steps.append({"type": "response_item", "payload": {
            "type": call["type"] + "_output", "call_id": call["call_id"], "output": running}})
        wait = {"type": "function_call", "name": "wait", "call_id": f"wait-call-{index}",
                "arguments": json.dumps({"cell_id": "mock-cell", "yield_time_ms": 1000})}
        steps.append({"type": "response_item", "payload": wait})
        steps.append({"type": "token_usage_record", "payload": {**usage["payload"], "response_id": f"wait-usage-{index}"}})
    output["payload"].update(type="function_call_output", call_id=wait["call_id"])
    events[6:10] = [*steps, callback, output]
    return capture


PRAGMA_DIAGNOSTIC = (
    "exec pragma must be valid JSON with supported fields "
    "`yield_time_ms` and `max_output_tokens`: trailing characters at line 1 column 4"
)


def insert_pragma_rejection(capture, before, attempt="rejected"):
    """外側のexecが先頭行のJSON直後に余分な文字を検出した架空の記録。"""
    events = capture["events"]
    call = events[before]["payload"]
    call.update(name="exec", input="text('dispatch');")
    # 「{} x」の x は、1始まりの4文字目。
    rejected = {**call, "call_id": attempt, "input": "// @exec: {} x\ntext('dispatch');"}
    usage = {**events[before + 1]["payload"], "response_id": attempt + "-usage"}
    events[before:before] = [
        {"type": "response_item", "payload": rejected},
        {"type": "token_usage_record", "payload": usage},
        {"type": "response_item", "payload": {
            "type": "custom_tool_call_output", "call_id": attempt, "output": PRAGMA_DIAGNOSTIC}},
    ]


class ToolRegistrationTests(unittest.TestCase):
    def test_one_corrected_exec_preserves_every_registration_and_distinct_usage(self):
        for capture, before in ((two_cards(), 2), (two_cards(), 6), (yielded_turn(repeat=True), 6)):
            with self.subTest(before=before, events=len(capture["events"])):
                insert_pragma_rejection(capture, before)
                with self.assertRaises(RegistrationError):
                    verify_tool_turn(**capture)
                steps = []
                scores = verify_tool_turn(**capture, allow_pragma_retries=True, require_expected_image_count=True,
                                          response_steps=steps)
                self.assertEqual([s["correct"] for s in scores], [True, True])
                failed, = [s for s in steps if s["phase"] == "pragma-rejected"]
                self.assertEqual((failed["outerCallId"], failed["responseId"]), ("rejected", "rejected-usage"))
                following = steps[steps.index(failed) + 1]
                self.assertIn(following["phase"], ("delivery", "yield"))
                self.assertEqual(failed["callbackIndex"], following["callbackIndex"])
                completed = [s for s in steps if s["phase"] in ("delivery", "wait")]
                self.assertEqual([s["callbackIndex"] for s in completed], [0, 1, 2])
                self.assertEqual(len({s["outerCallId"] for s in steps}), len(steps))
                self.assertEqual(len({s["responseId"] for s in steps}), len(steps))
                self.assertNotIn(None, [s["responseId"] for s in steps])

    def assert_pragma_trace_rejected(self, capture):
        steps = []
        with self.assertRaises(RegistrationError):
            verify_tool_turn(**capture, allow_pragma_retries=True, response_steps=steps)
        self.assertEqual(steps, [])

    def test_only_exact_pragma_diagnostic_for_the_failed_header_can_be_retried(self):
        source = two_cards()
        insert_pragma_rejection(source, 6)
        for event, fields in (
            (6, {"name": "other-tool"}), (6, {"type": "function_call"}),
            (6, {"input": "text('dispatch');"}), (6, {"input": "// @exec: {}\ntext('dispatch');"}),
            (6, {"input": "// @exec: {\ntext('dispatch');"}), (6, {"input": "// @exec: {}  x\ntext('dispatch');"}),
            (8, {"output": "Error: " + PRAGMA_DIAGNOSTIC}), (8, {"output": PRAGMA_DIAGNOSTIC + "\n"}),
            (8, {"output": "TypeError: invalid argument"}), (8, {"output": [{"type": "text", "text": PRAGMA_DIAGNOSTIC}]}),
            (8, {"call_id": "another-exec"}), (8, {"type": "function_call_output"}),
            (9, {"name": "different-tool"}), (9, {"call_id": "rejected"}),
            (10, {"thread_id": "another-thread"}), (7, {"turn_id": "another-turn"}),
            (7, {"model": "another-model"}), (10, {"response_id": "rejected-usage"}),
        ):
            with self.subTest(event=event, fields=fields):
                capture = deepcopy(source)
                capture["events"][event]["payload"].update(fields)
                self.assert_pragma_trace_rejected(capture)

        # 診断と同文の資料本文は、通常の転送としてハッシュで照合される。
        capture = two_cards()
        parts = capture["fixtures"][1]["contentItems"]
        parts[0]["text"] = PRAGMA_DIAGNOSTIC
        capture["callbacks"][1]["resultSha256"] = content_hash(parts)
        capture["events"][9]["payload"]["output"][0]["text"] = PRAGMA_DIAGNOSTIC
        steps = []
        verify_tool_turn(**capture, allow_pragma_retries=True, response_steps=steps)
        self.assertEqual([s["phase"] for s in steps], ["delivery"] * 3)

    def test_pragma_retry_cannot_skip_evidence_or_discard_a_pending_callback(self):
        for before in (2, 6):
            for mutation in ("missing failed usage", "missing retry usage", "two usages", "late usage",
                             "unresolved", "second rejection", "callback before rejection",
                             "duplicate retry callback", "swapped card", "missing image"):
                with self.subTest(before=before, mutation=mutation):
                    capture = two_cards()
                    insert_pragma_rejection(capture, before)
                    events = capture["events"]
                    if mutation == "missing failed usage":
                        del events[before + 1]
                    elif mutation == "missing retry usage":
                        del events[before + 4]
                    elif mutation in ("two usages", "late usage"):
                        extra = deepcopy(events[before + 1])
                        extra["payload"]["response_id"] = "surplus-usage"
                        events.insert(before + (2 if mutation == "two usages" else 3), extra)
                    elif mutation == "unresolved":
                        del events[before + 3:-1]
                    elif mutation == "second rejection":
                        insert_pragma_rejection(capture, before + 3, "second-failure")
                    elif mutation == "callback before rejection":
                        events.insert(before + 2, events.pop(before + 5))
                    elif mutation == "duplicate retry callback":
                        events.insert(before + 6, deepcopy(events[before + 5]))
                    elif mutation == "swapped card":
                        events[before + 6]["payload"]["output"] = [{"type": "input_text", "text": "Another tray."}]
                    else:
                        events[before + 6]["payload"]["output"].pop()
                    self.assert_pragma_trace_rejected(capture)

        capture = yielded_turn()
        capture["events"][12]["payload"]["output"] = PRAGMA_DIAGNOSTIC
        self.assert_pragma_trace_rejected(capture)

    def test_callback_may_finish_anywhere_between_exec_and_final_typed_output(self):
        for source in (two_cards(), yielded_turn(), yielded_turn(repeat=True)):
            events = source["events"]
            callback = next(e for e in events if e["payload"].get("item", {}).get("id") == "file-count")
            events.remove(callback)
            start = next(i for i, e in enumerate(events) if e["payload"].get("call_id") == "outer-1")
            finish = next(i for i, e in enumerate(events[start+1:], start+1)
                          if e["payload"].get("type", "").endswith("_output") and isinstance(e["payload"].get("output"), list))
            for position in range(start + 1, finish + 1):
                with self.subTest(final=finish, position=position):
                    capture = {**source, "events": [*events[:position], callback, *events[position:]]}
                    steps = []
                    scores = verify_tool_turn(**capture, require_expected_image_count=True, response_steps=steps)
                    self.assertTrue(all(s["correct"] for s in scores))
                    self.assertEqual(sum(s["phase"] != "yield" for s in steps), len(capture["callbacks"]))
                    self.assertEqual([s["callbackIndex"] for s in steps if s["phase"] != "yield"], [0, 1, 2])

            for position in (start, finish + 1):
                with self.subTest(outside=position), self.assertRaises(RegistrationError):
                    verify_tool_turn(**{**source, "events": [*events[:position], callback, *events[position:]]})
            duplicate = [*events[:start+1], callback, *events[start+1:finish], deepcopy(callback), *events[finish:]]
            with self.subTest(duplicate=finish), self.assertRaisesRegex(RegistrationError, "unbound dynamic call"):
                verify_tool_turn(**{**source, "events": duplicate})

    def test_callback_in_wait_gap_still_checks_identity_arguments_and_full_image(self):
        source = yielded_turn()
        callback = source["events"].pop(11)
        source["events"].insert(9, callback)
        for field, value in (("id", "unrelated-receipt"), ("tool", "unrelated-tool"),
                             ("success", False), ("arguments", {}), ("content_items", callback["payload"]["item"]["content_items"][:1])):
            with self.subTest(field=field), self.assertRaises(RegistrationError):
                capture = deepcopy(source)
                capture["events"][9]["payload"]["item"][field] = value
                verify_tool_turn(**capture)

    def test_same_cell_wait_delivers_once_and_subsequent_card_resumes(self):
        for repeat in (False, True):
            with self.subTest(repeat=repeat):
                capture = yielded_turn(repeat)
                steps = []
                scores = verify_tool_turn(**capture, require_expected_image_count=True, response_steps=steps)
                self.assertEqual([row["correct"] for row in scores], [True, True])
                self.assertEqual([(s["callbackIndex"], s["phase"]) for s in steps],
                                 [(0, "delivery"), (1, "yield")] + ([(1, "yield")] if repeat else [])
                                 + [(1, "wait"), (2, "delivery")])
                self.assertEqual(len(steps), len({s["outerCallId"] for s in steps}))
                self.assertEqual(len(steps), len({s["responseId"] for s in steps}))

    def test_invalid_cell_continuation_never_publishes_partial_steps(self):
        def wrong_wait_args(args):
            return (9, {"arguments": json.dumps(args)})

        changes = [
            (6, {"name": "unrelated-tool"}),
            (8, {"output": "Script running with cell ID mock-cell\nWall time 2.5 seconds\nOutput:\nextra"}),
            (8, {"call_id": "different-call"}),
            (9, {"name": "exec"}), (9, {"type": "custom_tool_call"}),
            (9, {"arguments": "incomplete JSON"}),
            wrong_wait_args({"cell_id": "different-cell"}),
            wrong_wait_args({"cell_id": "mock-cell", "terminate": True}),
            wrong_wait_args({"cell_id": "mock-cell", "other": "unexpected"}),
            (10, {"response_id": "reply-1"}),
            (11, {"type": "unrelated-event"}),
            (12, {"type": "custom_tool_call_output"}), (12, {"call_id": "different-wait"}),
            (12, {"output": "incomplete card"}),
        ]
        for position, fields in changes:
            with self.subTest(position=position, fields=fields):
                capture = yielded_turn()
                capture["events"][position]["payload"].update(fields)
                steps = []
                with self.assertRaises(RegistrationError):
                    verify_tool_turn(**capture, response_steps=steps)
                self.assertEqual(steps, [])

        capture = yielded_turn(repeat=True)
        repeated = capture["events"][11]["payload"]
        repeated["output"] = repeated["output"].replace("mock-cell", "other-cell")
        with self.assertRaisesRegex(RegistrationError, "different cell"):
            verify_tool_turn(**capture)

        capture = yielded_turn()
        capture["events"][9:] = capture["events"][-1:]
        with self.assertRaisesRegex(RegistrationError, "unfinished turn"):
            verify_tool_turn(**capture)

    def test_offline_cli_example_checks_each_business_field(self):
        result = verify_registration_capture(None)
        self.assertTrue(result["succeeded"])
        self.assertEqual(result["registrations"], 1)
        self.assertNotIn("data:image", json.dumps(result))
        self.assertNotIn("tile-thread", json.dumps(result))

    def test_same_values_in_two_distinct_calls_are_attributed(self):
        trace = two_cards()
        self.assertNotEqual(content_hash(trace["fixtures"][0]["contentItems"]), content_hash(trace["fixtures"][1]["contentItems"]))
        self.assertEqual(trace["fixtures"][0]["expected"], trace["fixtures"][1]["expected"])
        self.assertEqual([r["correct"] for r in verify_tool_turn(**trace)], [True, True])

    def test_stored_capture_requires_matching_session_and_returns_no_identifiers(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "fixture.json"
            path.touch()
            protect_new_path(path)
            capture = two_cards()
            path.write_text(json.dumps(capture), encoding="utf-8")
            summary = verify_registration_capture(path)
            self.assertEqual(summary["registrations"], 2)
            self.assertNotIn("second-submission", json.dumps(summary))
            self.assertTrue(verify_registration_capture(path, require_expected_image_count=True)["succeeded"])
            del capture["fixtures"][1]["expectedImageCount"]
            path.write_text(json.dumps(capture), encoding="utf-8")
            self.assertTrue(verify_registration_capture(path)["succeeded"])
            with self.assertRaisesRegex(RegistrationError, "missing or invalid planned image count"):
                verify_registration_capture(path, require_expected_image_count=True)
            capture["events"].pop(0)
            path.write_text(json.dumps(capture), encoding="utf-8")
            with self.assertRaises(ValueError):
                verify_registration_capture(path)

    def test_planned_image_detects_omission_before_receipts_and_events(self):
        capture = example_tool_turn()
        fixture = capture["fixtures"][0]
        text = {"type": "inputText", "text": "Three seals are in the tray. Reserved: 1. Ordered: 2."}
        fixture["contentItems"] = [text]
        capture["callbacks"][0]["resultSha256"] = content_hash([text])
        capture["events"][4]["payload"]["item"]["content_items"] = [dict(text)]
        capture["events"][5]["payload"]["output"] = [{"type": "input_text", "text": text["text"]}]
        for strict in (False, True):
            with self.subTest(strict=strict), self.assertRaisesRegex(RegistrationError, "sent image count differs"):
                verify_tool_turn(**capture, require_expected_image_count=strict)

        fixture["expectedImageCount"] = 0
        self.assertTrue(verify_tool_turn(**capture, require_expected_image_count=True)[0]["correct"])
        for invalid in (None, False, -1, 0.0):
            fixture["expectedImageCount"] = invalid
            with self.subTest(invalid=invalid), self.assertRaisesRegex(RegistrationError, "invalid planned image count"):
                verify_tool_turn(**capture)

    def test_short_nonblank_note_is_valid(self):
        for note, valid in (("済", True), (" \t\n", False)):
            with self.subTest(note=note):
                capture = example_tool_turn()
                capture["callbacks"][1]["arguments"]["note"] = note
                capture["events"][8]["payload"]["item"]["arguments"]["note"] = note
                row, = verify_tool_turn(**capture)
                self.assertEqual(row["notePresent"], valid)
                self.assertEqual(row["correct"], valid)

    def test_wrong_semantics_remain_attributable_and_independently_scored(self):
        for field, value, check in (("observed", 2, "observedCorrect"), ("reserved", True, "textConditionsCorrect"),
                                    ("ordered", 3, "textConditionsCorrect"), ("available", 0, "availableCorrect"),
                                    ("decision", "short", "decisionCorrect"), ("note", "", "notePresent")):
            with self.subTest(field=field):
                c = example_tool_turn()
                c["callbacks"][-1]["arguments"][field] = value
                c["events"][-3]["payload"]["item"]["arguments"][field] = value
                row, = verify_tool_turn(**c)
                self.assertFalse(row["correct"])
                self.assertFalse(row[check])
                self.assertEqual(sum(not row[k] for k in ("observedCorrect", "textConditionsCorrect",
                                                          "availableCorrect", "decisionCorrect", "notePresent")), 1)

    def test_crossed_calls_and_changed_content_are_rejected(self):
        def foreign_output(c):
            c["events"][9]["payload"]["output"] = deepcopy(c["events"][5]["payload"]["output"])

        def missing_image(c):
            c["events"][5]["payload"]["output"].pop()

        def other_outer(c):
            c["events"][9]["payload"]["call_id"] = c["events"][5]["payload"]["call_id"]

        def other_inner(c):
            c["events"][8]["payload"]["item"]["id"] = c["events"][12]["payload"]["item"]["id"]

        def other_thread(c):
            c["events"][0]["payload"]["id"] = "foreign-thread"

        def no_completion(c):
            c["events"].pop()

        def extra_usage(c):
            u = deepcopy(c["events"][3])
            u["payload"]["response_id"] = "unbound-response"
            c["events"].insert(6, u)

        for alter in (foreign_output, missing_image, other_outer, other_inner, other_thread, no_completion, extra_usage):
            with self.subTest(mutation=alter.__name__):
                capture = two_cards()
                alter(capture)
                with self.assertRaises(RegistrationError):
                    verify_tool_turn(**capture)

    def test_independent_drawing_and_text_changes_catch_a_stale_answer(self):
        original = example_tool_turn()
        fewer = example_tool_turn(seals=2)
        held = example_tool_turn(reserved=2)
        cards = [c["fixtures"][0]["contentItems"] for c in (original, fewer, held)]
        self.assertEqual(cards[0][0], cards[1][0])
        self.assertEqual(cards[0][1], cards[2][1])
        self.assertNotEqual(cards[0][0], cards[2][0])
        for parts, expected in zip(cards, (3, 2, 3)):
            png = base64.b64decode(parts[1]["imageUrl"].partition(",")[2], validate=True)
            offset = png.index(b"IDAT")
            size = int.from_bytes(png[offset - 4:offset], "big")
            raw = zlib.decompress(png[offset + 4:offset + 4 + size])
            width = int.from_bytes(png[16:20], "big")
            row = (1 + width * 3) * 10
            ink = [raw[row + 1 + 3 * x] < 100 for x in range(width)]
            self.assertEqual(sum(1 for dark, _ in groupby(ink) if dark), expected)
        for variant, image_correct, text_correct in ((fewer, False, True), (held, True, False)):
            row, = verify_tool_turn(**variant)
            self.assertTrue(row["correct"])
            stale = original["callbacks"][1]["arguments"]
            variant["callbacks"][1]["arguments"] = stale
            variant["events"][8]["payload"]["item"]["arguments"] = dict(stale)
            row, = verify_tool_turn(**variant)
            self.assertEqual(row["observedCorrect"], image_correct)
            self.assertEqual(row["textConditionsCorrect"], text_correct)
            self.assertFalse(row["decisionCorrect"])
            self.assertFalse(row["correct"])

    def test_only_native_original_is_compatible_with_omitted_sdk_detail(self):
        for source, wire, accepted in ((None, "original", True), (None, "auto", False), (None, "low", False),
                                       ("low", "low", True), ("low", "high", False), ("high", "low", False),
                                       ("auto", "original", False)):
            with self.subTest(source=source, wire=wire):
                c = example_tool_turn()
                parts = c["fixtures"][0]["contentItems"]
                if source:
                    parts[1]["detail"] = source
                c["callbacks"][0]["resultSha256"] = content_hash(parts)
                c["events"][5]["payload"]["output"][1]["detail"] = wire
                if accepted:
                    self.assertTrue(verify_tool_turn(**c)[0]["correct"])
                else:
                    with self.assertRaises(RegistrationError):
                        verify_tool_turn(**c)
