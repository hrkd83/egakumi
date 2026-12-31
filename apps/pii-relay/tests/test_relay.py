"""合成の検出器と推論先を使う。認証情報や Azure 接続は不要。"""

import asyncio
from contextlib import asynccontextmanager
import json
from threading import Barrier, Thread
from time import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import httpx
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from pii_relay.app import create_app
from pii_relay.requests import Rejected
from pii_relay.runtime import Authorization, MIB, Runtime
from pii_relay.session import Session, logger, serve

WS = "/internal/responses-ws"
REST = "/internal/pii/"
CREATE = {"type": "response.create", "model": "example", "input": "sample", "store": True}


class Detector:
    def __init__(self):
        self.documents = []
        self.barrier = None
        self.error = False

    def inspect(self, caller, documents, **_):
        if self.error:
            raise TimeoutError()
        if self.barrier:
            self.barrier.wait(5)
        self.documents.extend((caller, text) for _, text in documents)
        return [[(text.index("sample"), 6)] if "sample" in text else [] for _, text in documents]


class Credential:
    async def get_token(self, scope):
        return SimpleNamespace(token="synthetic")


class Upstream:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.received = []

    async def recv(self):
        return await self.queue.get()

    async def send(self, data, *, text):
        assert text
        body = json.loads(data)
        self.received.append(body)
        rid = body.get("response_id", "example-" + str(len(self.received)))
        if body["type"] == "response.create":
            await self.queue.put(json.dumps({"type": "response.created", "response": {"id": rid}}))
        if body.get("input") != "wait":
            response = {"id": rid}
            if body["type"] == "response.interrupt":
                response["status"] = "completed"
            await self.queue.put(json.dumps({"type": "response.completed", "response": response}))


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.backend = Detector()
        self.headers = {
            "X-Core-Pii-Key": "k" * 40, "X-Core-Pii-Mask": "true",
            "X-Core-Pii-Caller": "subscription:example", "X-Core-Pii-Expires": str(int(time()) + 600),
        }
        self.sockets = []
        self.requests = []
        self.fail_open = False

        @asynccontextmanager
        async def connect(url, **kwargs):
            if self.fail_open:
                raise OSError()
            self.assertEqual(url, "wss://language.invalid/openai/v1/responses")
            self.assertIsNone(kwargs["proxy"])
            self.assertEqual(list(kwargs["additional_headers"]), ["Authorization"])
            upstream = Upstream()
            self.sockets.append(upstream)
            yield upstream

        async def foundry(request):
            self.requests.append(request)
            return httpx.Response(200, headers={"content-type": "text/event-stream", "set-cookie": "ignored"},
                                  content=b"data: part\n\ndata: [DONE]\n\n")

        @asynccontextmanager
        async def factory():
            async with httpx.AsyncClient(transport=httpx.MockTransport(foundry)) as client:
                origins = {name: "https://" + name + ".invalid" for name in ("language", "creative", "flux")}
                yield Runtime("k" * 40, self.backend, Credential(), client, origins, connect)

        self.client = self.enterContext(TestClient(create_app(factory)))

    def open_socket(self, **headers):
        return self.client.websocket_connect(WS, headers=self.headers | headers)

    def post(self, payload, op="responses-create", **headers):
        return self.client.post(REST + op, headers=self.headers | headers, json=payload)

    def turn(self, ws, **values):
        ws.send_json(CREATE | values)
        self.assertEqual(ws.receive_json()["type"], "response.created")
        event = ws.receive_json()
        self.assertEqual(event["type"], "response.completed")
        return event["response"]["id"]

    def test_continuation_and_reconnect(self):
        with self.open_socket() as ws:
            warm = self.turn(ws, generate=False, instructions="sample")
            first = self.turn(ws, previous_response_id=warm)
            self.turn(ws, previous_response_id=first, input=[
                {"type": "function_call_output", "call_id": "test", "output": "sample"}])
            ws.send_json(CREATE | {"previous_response_id": first})
            self.assertEqual(ws.receive_json()["error"]["code"], "previous_response_not_found")
        sent = self.sockets[0].received
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[0]["instructions"], "******")
        self.assertFalse(sent[0]["generate"])
        self.assertFalse(sent[1]["store"])
        self.assertEqual(sent[1]["input"], "******")
        self.assertEqual(sent[2]["previous_response_id"], first)
        self.assertEqual(sent[2]["input"][0]["output"], "******")
        with self.open_socket() as ws:
            ws.send_json(CREATE | {"previous_response_id": first})
            self.assertEqual(ws.receive_json()["error"]["param"], "previous_response_id")
        self.assertFalse(self.sockets[1].received)
        with self.open_socket() as ws:
            resumed = self.turn(ws, input=[{"role": "user", "content": "sample"}])
            self.turn(ws, previous_response_id=resumed, input="next")
        self.assertEqual(self.sockets[2].received[0]["input"][0]["content"], "******")
        self.assertNotIn("previous_response_id", self.sockets[2].received[0])
        self.assertEqual(self.sockets[2].received[1], CREATE | {
            "previous_response_id": resumed, "input": "next", "store": False})

    def test_inject_and_overlap(self):
        with self.open_socket() as ws:
            ws.send_json(CREATE | {"input": "wait"})
            rid = ws.receive_json()["response"]["id"]
            ws.send_json({"type": "response.inject", "response_id": rid, "input": [
                {"type": "function_call_output", "call_id": "example", "output": "sample"}]})
            self.assertEqual(ws.receive_json()["type"], "response.completed")
            self.assertEqual(self.sockets[0].received[1]["input"][0]["output"], "******")
            ws.send_json(CREATE | {"input": "wait"})
            ws.receive_json()
            ws.send_json(CREATE)
            self.assertEqual(ws.receive_json()["error"]["code"], "response_in_progress")
        self.assertEqual(len(self.sockets[0].received), 3)

    def test_cancel_terminal_allows_next_turn_but_cannot_be_referenced(self):
        for kind in ("response.cancelled", "response.canceled"):
            with self.subTest(kind=kind):
                session = Session(active=True, current="pending", images=4)
                cancel = {"type": "response.cancel", "response_id": "pending"}
                session.commit(cancel["type"], cancel["response_id"], session.prepare(cancel))
                session.observe({"type": kind, "response": {"id": "pending"}})
                self.assertIsNone(session.current)
                self.assertEqual(session.images, 0)
                with self.assertRaises(Rejected) as error:
                    session.prepare(CREATE | {"previous_response_id": "pending"})
                self.assertEqual(error.exception.code, "previous_response_not_found")
                self.assertEqual(session.prepare(CREATE.copy()), 0)

    def test_completed_interrupt_allows_masked_continuation_on_same_socket(self):
        with self.open_socket() as ws:
            ws.send_json(CREATE | {"input": "wait"})
            rid = ws.receive_json()["response"]["id"]
            ws.send_json({"type": "response.interrupt", "response_id": rid, "mode": "discard_partial_items"})
            self.assertEqual(ws.receive_json(), {"type": "response.completed",
                                                "response": {"id": rid, "status": "completed"}})
            next_id = self.turn(ws, previous_response_id=rid)
            self.turn(ws, previous_response_id=next_id)
            ws.send_json(CREATE | {"previous_response_id": rid})
            self.assertEqual(ws.receive_json()["error"]["code"], "previous_response_not_found")
        self.assertEqual(len(self.sockets), 1)
        sent = self.sockets[0].received
        self.assertEqual(len(sent), 4)
        self.assertEqual(sent[2], CREATE | {"previous_response_id": rid, "input": "******", "store": False})

    def test_interrupt_rejects_mismatched_ids_and_repeated_controls(self):
        session = Session(active=True, current="pending", images=3)
        interrupt = {"type": "response.interrupt", "response_id": "pending", "mode": "discard_partial_items"}
        with self.assertRaises(Rejected):
            session.prepare(interrupt | {"response_id": "other"})
        session.commit(interrupt["type"], "pending", session.prepare(interrupt))
        with self.assertRaises(Rejected):
            session.prepare(interrupt)
        with self.assertRaises(Rejected) as error:
            session.observe({"type": "response.completed", "response": {"id": "other", "status": "completed"}})
        self.assertEqual(error.exception.code, "invalid_upstream_event")
        self.assertIsNone(session.previous)
        session.observe({"type": "response.completed", "response": {"id": "pending", "status": "completed"}})
        self.assertEqual(session.prepare(CREATE | {"previous_response_id": "pending"}), 3)

    def test_unsuccessful_interrupt_and_cancel_cannot_be_referenced(self):
        interrupt = {"type": "response.interrupt", "mode": "discard_partial_items", "response_id": "pending"}
        cancel = {"type": "response.cancel", "response_id": "pending"}
        for control, terminal, status in (
            (cancel, "response.completed", "completed"),
            (interrupt, "response.completed", None),
            (interrupt, "response.completed", "cancelled"),
            (interrupt, "response.completed", "incomplete"),
            (interrupt, "response.completed", "failed"),
            (interrupt, "response.failed", "failed"),
            (interrupt, "response.incomplete", "incomplete"),
            (interrupt, "response.cancelled", "cancelled"),
        ):
            with self.subTest(control=control["type"], terminal=terminal, status=status):
                session = Session(active=True, current="pending", images=4)
                session.commit(control["type"], "pending", session.prepare(control))
                response = {"id": "pending"}
                if status is not None:
                    response["status"] = status
                session.observe({"type": terminal, "response": response})
                self.assertEqual(session.images, 0)
                with self.assertRaises(Rejected) as error:
                    session.prepare(CREATE | {"previous_response_id": "pending"})
                self.assertEqual(error.exception.code, "previous_response_not_found")
                self.assertEqual(session.prepare(CREATE.copy()), 0)

    def test_rest_and_ws_match(self):
        payload = {"input": "sample", "store": True, "model": "example"}
        reply = self.post(payload, **{"Authorization": "Bearer ignored", "api-key": "ignored"})
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.text, "data: part\n\ndata: [DONE]\n\n")
        self.assertNotIn("set-cookie", reply.headers)
        req = self.requests[0]
        self.assertEqual(req.headers["authorization"], "Bearer synthetic")
        self.assertFalse(set(req.headers).intersection({"x-core-pii-key", "api-key", "x-core-pii-caller"}))
        with self.open_socket() as ws:
            self.turn(ws, **payload)
        self.assertEqual(json.loads(req.content) | {"type": "response.create"}, self.sockets[0].received[0])
        self.assertEqual(self.post(payload | {"previous_response_id": "example"}).status_code, 403)
        self.assertEqual(len(self.requests), 1)

    def test_routes_and_explicit_opt_out(self):
        for operation, endpoint in (
            ("image-generate", "creative.invalid/openai/v1/images/generations"),
            ("flux2-flex-generate", "flux.invalid/providers/blackforestlabs/v1/flux-2-flex"),
            ("flux2-pro-generate", "flux.invalid/providers/blackforestlabs/v1/flux-2-pro"),
        ):
            self.assertEqual(self.post({"prompt": "sample"}, operation).status_code, 200)
            self.assertEqual(str(self.requests[-1].url), "https://" + endpoint + "?api-version=preview")
            self.assertEqual(json.loads(self.requests[-1].content)["prompt"], "******")
        self.assertEqual(self.post({"messages": [{"content": "sample"}]}, "chat-completions",
                                   **{"X-Core-Pii-Mask": "false"}).status_code, 200)
        self.assertEqual(json.loads(self.requests[-1].content)["messages"][0]["content"], "sample")
        self.assertEqual(self.post({}, "image-edit").status_code, 404)

    def test_fail_closed(self):
        for value in ({"X-Core-Pii-Mask": "False"}, {"X-Core-Pii-Key": "wrong"},
                      {"X-Core-Pii-Caller": ""}, {"X-Core-Pii-Expires": "1"}):
            self.assertIn(self.post({}, **value).status_code, (401, 403))
            with self.assertRaises(WebSocketDisconnect), self.open_socket(**value):
                self.fail("handshake was accepted")
        self.fail_open = True
        with self.assertRaises(WebSocketDisconnect), self.open_socket():
            self.fail("accepted before upstream handshake")
        self.fail_open = False
        self.backend.error = True
        self.assertEqual(self.post({"input": "sample"}).status_code, 503)
        with self.open_socket() as ws:
            ws.send_json(CREATE)
            self.assertEqual(ws.receive_json()["status"], 503)
        self.assertFalse(self.requests)
        self.assertFalse(self.sockets[0].received)

    def test_raw_input_and_shared_references(self):
        for raw in ('{"input":"sample","input":1}', '{"input":NaN}', '[]'):
            result = self.client.post(REST + "responses-create", content=raw,
                                      headers=self.headers | {"Content-Type": "application/json"})
            self.assertEqual(result.status_code, 400)
        self.assertEqual(self.post({"prompt": " " * (4 * MIB)}, "image-generate").status_code, 413)
        for fields in ({"tools": [{"type": "namespace", "tools": [{"type": "mcp"}]}]},
                       {"input": [{"type": "item_reference"}]}, {"conversation": "example"},
                       {"input": [{"type": "message", "content": [{"type": "input_image"}] * 51}]},
                       {"type": "response.unknown"}):
            with self.open_socket() as ws:
                ws.send_json(CREATE | fields)
                self.assertEqual(ws.receive_json()["type"], "error")
            self.assertFalse(self.sockets[-1].received)
        self.assertFalse(self.requests)

    def test_five_active_inspections_with_idle_sockets(self):
        idle = [self.enterContext(self.open_socket()) for _ in range(5)]
        self.backend.barrier = Barrier(5)
        codes = []
        workers = [Thread(target=lambda: codes.append(self.post({"input": "sample"}).status_code))
                   for _ in idle]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(8)
        self.assertEqual(codes, [200] * 5)
        self.assertEqual(len(self.backend.documents), 5)


class DisconnectLogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def wait():
            await asyncio.Future()

        self.socket = AsyncMock()
        self.socket.scope = {}
        self.socket.receive.side_effect = wait
        self.upstream = AsyncMock()
        self.upstream.recv.side_effect = wait
        self.runtime = AsyncMock()
        self.auth = Authorization("synthetic-caller", True, asyncio.get_running_loop().time() + 30)

    async def check_exit(self, reason, detail):
        with self.assertLogs(logger, level="INFO") as logs:
            async with asyncio.timeout(3):
                await serve(self.socket, self.upstream, self.auth, self.runtime)
        self.assertEqual([record.getMessage() for record in logs.records],
                         [f"PII Responses WebSocket closed reason={reason} detail={detail}"])
        self.assertIsNone(logs.records[0].exc_info)

    async def test_client_disconnect_does_not_log_reason_or_private_code(self):
        for code, reason, detail in ((1000, "client_closed", "1000"), (1012, "client_disconnected", "1012"),
                                     (4321, "client_disconnected", "other")):
            with self.subTest(code=code):
                self.socket.receive.side_effect = [{"type": "websocket.disconnect", "code": code,
                                                    "reason": "synthetic-private-text"}]
                await self.check_exit(reason, detail)

    async def test_upstream_disconnect_does_not_log_exception(self):
        self.upstream.recv.side_effect = ConnectionClosedError(Close(1011, "synthetic-private-text"), None)
        await self.check_exit("upstream_disconnected", "1011")

    async def test_receive_error_identifies_peer(self):
        for method, reason in ((self.socket.receive, "client_error"), (self.upstream.recv, "upstream_error")):
            with self.subTest(reason=reason):
                wait = method.side_effect
                method.side_effect = OSError("synthetic-private-text")
                await self.check_exit(reason, "receive")
                self.socket.close.assert_awaited_with(code=1011)
                method.side_effect = wait

    async def test_connection_deadline(self):
        self.auth = SimpleNamespace(validate=lambda: None, deadline=0)
        await self.check_exit("expired", "websocket_connection_limit_reached")
        self.socket.close.assert_awaited_with(code=1008)

    async def test_task_cancellation_is_logged_and_propagated(self):
        self.upstream.recv.side_effect = asyncio.CancelledError()
        with self.assertLogs(logger, level="INFO") as logs, self.assertRaises(asyncio.CancelledError):
            await serve(self.socket, self.upstream, self.auth, self.runtime)
        self.assertEqual([record.getMessage() for record in logs.records],
                         ["PII Responses WebSocket closed reason=cancelled detail=task"])

    async def test_upstream_errors_distinguish_cache_miss_and_hide_unknown_codes(self):
        for code, detail in (("previous_response_not_found", "previous_response_not_found"),
                             ("synthetic-private-text", "other")):
            with self.subTest(code=code):
                raw = json.dumps({"type": "error", "error": {"code": code, "message": "synthetic-private-text"}})
                self.upstream.recv.side_effect = [raw]
                await self.check_exit("upstream_error", detail)
                self.socket.send_text.assert_awaited_with(raw)

    async def test_rejection_survives_cleanup_errors(self):
        self.socket.send_json.side_effect = WebSocketDisconnect(1006, "synthetic-private-text")
        self.socket.close.side_effect = OSError("synthetic-private-text")
        for code, reason, detail in (("previous_response_not_found", "rejected", "previous_response_not_found"),
                                     ("synthetic-private-text", "rejected", "other"),
                                     ("authorization_expired", "expired", "authorization_expired")):
            with self.subTest(code=code):
                self.socket.receive.side_effect = [{"type": "websocket.receive", "text": "synthetic-private-text"}]
                self.runtime.process.side_effect = Rejected(400, code)
                await self.check_exit(reason, detail)
                self.socket.close.assert_awaited_with(code=1008)

    async def test_internal_error_does_not_log_exception(self):
        self.socket.receive.side_effect = ValueError("synthetic-private-text")
        await self.check_exit("relay_error", "other")
