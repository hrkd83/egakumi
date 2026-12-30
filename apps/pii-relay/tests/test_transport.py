"""ループバックで実際に Upgrade と SSE を行う。Azure には接続しない。"""

import asyncio
from contextlib import asynccontextmanager
import json
import socket
from time import time
import unittest

import httpx
import uvicorn
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from pii_relay.app import create_app
from pii_relay.runtime import FixedConnection, MAX_EVENT, Runtime
from test_relay import CREATE, Credential, Detector, REST, WS


class Stream(httpx.AsyncByteStream):
    def __init__(self):
        self.release = asyncio.Event()
        self.closed = asyncio.Event()

    async def __aiter__(self):
        yield b"data: first\n\n"
        await self.release.wait()
        yield b"data: [DONE]\n\n"

    async def aclose(self):
        self.closed.set()


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sent = []
        self.stream = Stream()
        self.headers = {"X-Core-Pii-Key": "t" * 32, "X-Core-Pii-Caller": "subscription:synthetic",
                        "X-Core-Pii-Mask": "true", "X-Core-Pii-Expires": str(int(time()) + 120)}

        async def receive(peer):
            async for raw in peer:
                self.sent.append(json.loads(raw))
                if len(self.sent) == 2:
                    await peer.send(json.dumps({"type": "error", "status": 400,
                                                "error": {"code": "previous_response_not_found"}}))
                else:
                    await peer.send(['{"type":"response.completed",', '"response":{"id":"test"}}'])

        async def rest(request):
            self.sent.append(json.loads(request.content))
            return httpx.Response(200, stream=self.stream, headers={"content-type": "text/event-stream"})

        foundry = await self.enterAsyncContext(serve(receive, "localhost", 0, family=socket.AF_INET))
        ws_port = foundry.sockets[0].getsockname()[1]

        def loopback(url, **kwargs):
            return FixedConnection(f"ws://localhost:{ws_port}", **kwargs)

        @asynccontextmanager
        async def factory():
            async with httpx.AsyncClient(transport=httpx.MockTransport(rest)) as client:
                yield Runtime("t" * 32, Detector(), Credential(), client, {"language": "https://example.invalid"},
                              loopback)

        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.bind(("localhost", 0))
        self.host = f"localhost:{sock.getsockname()[1]}"
        self.server = uvicorn.Server(uvicorn.Config(create_app(factory), ws="websockets-sansio",
            ws_per_message_deflate=False, ws_max_size=MAX_EVENT, access_log=False, log_level="error"))
        self.task = asyncio.create_task(self.server.serve(sockets=[sock]))
        self.addAsyncCleanup(self.shutdown)
        async with asyncio.timeout(5):
            while not self.server.started:
                if self.task.done():
                    self.task.result()
                    self.fail("server did not start")
                await asyncio.sleep(0.01)

    async def shutdown(self):
        self.stream.release.set()
        self.server.should_exit = True
        await asyncio.wait_for(self.task, 5)

    async def test_sse_first_event_before_completion(self):
        async with asyncio.timeout(5), httpx.AsyncClient(trust_env=False) as client:
            async with client.stream("POST", "http://" + self.host + REST + "responses-create",
                                     json={"input": "sample"}, headers=self.headers) as result:
                self.assertEqual(result.status_code, 200)
                lines = result.aiter_lines()
                self.assertEqual(await anext(lines), "data: first")
                self.assertFalse(self.stream.closed.is_set())
                self.stream.release.set()
                self.assertIn("data: [DONE]", [line async for line in lines])
            await self.stream.closed.wait()
            self.assertEqual(self.sent[0]["input"], "******")

    async def test_fragmented_event_and_foundry_cache_miss(self):
        async with asyncio.timeout(5), connect("ws://" + self.host + WS, additional_headers=self.headers,
                                               proxy=None) as ws:
            raw = json.dumps(CREATE | {"instructions": "x" * 70000})
            await ws.send([raw[:500], raw[500:]])
            self.assertEqual(json.loads(await ws.recv())["response"]["id"], "test")
            await ws.send(json.dumps(CREATE | {"previous_response_id": "test"}))
            self.assertEqual(json.loads(await ws.recv())["error"]["code"], "previous_response_not_found")
            self.assertEqual(len(self.sent), 2)
            self.assertEqual(self.sent[0]["input"], "******")
            self.assertEqual(self.sent[1]["previous_response_id"], "test")

    async def test_expiry(self):
        self.headers["X-Core-Pii-Expires"] = str(int(time()) + 2)
        async with asyncio.timeout(5), connect("ws://" + self.host + WS, additional_headers=self.headers,
                                               proxy=None) as ws:
            self.assertEqual(json.loads(await ws.recv())["error"]["code"], "websocket_connection_limit_reached")
            with self.assertRaises(ConnectionClosed):
                await ws.recv()
        self.assertFalse(self.sent)
