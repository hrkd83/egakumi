"""Codex CLI 0.177.0 以降で Gateway のカタログと App Server の候補・送信内容を照合する。

一時ホーム、合成の認証情報、ループバック HTTP のみを使う。Desktop や配備済みの API には接続しない。
"""

import asyncio
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.dont_write_bytecode = True
BROKER = Path(__file__).resolve().parents[2] / "apps" / "credential-broker"
sys.path.insert(0, str(BROKER))
from credential_broker.codex_catalog import models_response


CODEX = shutil.which("codex")
CATALOG = BROKER / "credential_broker" / "codex_models.json"
PROFILES = {entry["slug"]: entry for entry in json.loads(CATALOG.read_text(encoding="utf-8"))["models"]}
ASTRA = {"name": "gpt-6.3-astra", "model": "gpt-6.3-astra", "version": "1"}
ROUTER = {"name": "model-router", "model": "model-router", "version": "1"}
ROUTER_ALIAS = dict(ROUTER, name="synthetic-routing", model="Model-Router")
FAST_VERSIONS = {"gpt-6-sol": "2026-09-22", "gpt-5.6-sol": "2026-07-09",
                 "gpt-5.6-terra": "2026-07-09", "gpt-5.5": "2026-04-24"}
FAST = {"name": "synthetic-sol", "model": "gpt-6-sol", "version": FAST_VERSIONS["gpt-6-sol"],
        "sku": "GlobalStandard", "location": "japaneast"}
GENERIC = {"name": "synthetic-deployment", "model": "synthetic-base", "version": "1"}
CATALOG_PATH = "/models/openai/v1/codex/models"


def isolated_env(home, origin):
    """実ユーザーのセッション、プロバイダ設定、認証用環境変数を引き継がない。"""
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "PATHEXT", "COMSPEC") if k in os.environ}
    env.update({k: str(home) for k in ("CODEX_HOME", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMP", "TEMP")})
    env.update(HTTP_PROXY=origin, HTTPS_PROXY=origin, NO_PROXY="127.0.0.1,localhost",
               EXAMPLE_CATALOG_KEY="synthetic-client", PYTHONDONTWRITEBYTECODE="1")
    return env


def response_events(index, model, *, call_tool):
    """ツール試験では初回に合成ツールを呼び、次の要求で回答を終える。"""
    if index == 1 and call_tool:
        item = {"id": "ct_call", "type": "custom_tool_call", "status": "completed",
                "name": "exec", "call_id": "call_1", "input": 'text(await tools.automation_update({x:"demo"}))'}
    else:
        item = {"id": "msg_ok", "type": "message", "status": "completed", "role": "assistant",
                "content": [{"type": "output_text", "text": "OK"}]}
    response = {"id": f"resp_{index}", "model": model, "object": "response"}
    events = [
        {"type": "response.created", "response": {**response, "status": "in_progress"}},
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": {**response, "status": "completed", "output": [item]}},
    ]
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


async def run_turn(proc, send, calls, model, overrides):
    # 最上位に anyOf を持つ動的ツール。実サービスには接続せず、呼び出しもここで処理する。
    dynamic_tool = {
        "name": "automation_update",
        "description": "Synthetic tool for schema check.",
        "inputSchema": {"type": "object", "properties": {"x": {"type": "string"}, "y": {"type": "string"}},
                        "anyOf": [{"required": ["x"]}, {"required": ["y"]}]},
    }
    use_catalog_default = overrides.pop("use_catalog_default", False)
    thread = await send("thread/start", {
        "modelProvider": "example", "ephemeral": True,
        **({} if use_catalog_default else {"model": model}),
        "approvalPolicy": "never", "sandbox": "read-only", "dynamicTools": [dynamic_tool] if calls is not None else [],
    }, 5)
    if thread["model"] != model:
        raise AssertionError("Unexpected model selected at thread start")
    await send("turn/start", {"threadId": thread["thread"]["id"], "input": [{"type": "text", "text": "hello"}],
                              **overrides}, 6)
    while line := await proc.stdout.readline():
        event = json.loads(line)
        if event.get("method") == "item/tool/call":
            params = event["params"]
            calls.append((params["tool"], params["arguments"]))
            result = {"contentItems": [{"type": "inputText", "text": "synthetic-tool-result"}], "success": True}
            proc.stdin.write(json.dumps({"id": event["id"], "result": result}).encode() + b"\n")
            await proc.stdin.drain()
        elif event.get("method") == "turn/completed":
            if event["params"]["turn"]["status"] != "completed":
                raise AssertionError("Synthetic turn failed")
            return
    raise AssertionError("Codex closed before the synthetic turn completed")


async def query_models(env, tool_calls, model, overrides):
    proc = await asyncio.create_subprocess_exec(
        CODEX, "app-server", "--stdio", cwd=env["CODEX_HOME"], env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        limit=1 << 22,
    )

    async def send(method, params, number=None):
        rpc = {"method": method, "params": params}
        if number is not None:
            rpc["id"] = number
        proc.stdin.write(json.dumps(rpc).encode() + b"\n")
        await proc.stdin.drain()
        if number is None:
            return
        while line := await proc.stdout.readline():
            message = json.loads(line)
            if message.get("id") == number and "method" not in message:
                if "error" in message:
                    raise AssertionError(f"{method} failed with code {message['error']['code']}")
                return message["result"]
        raise AssertionError(f"Codex closed before {method} returned")

    try:
        initialize = {"clientInfo": {"name": "catalog_test", "version": "1.0.0"}}
        if model:
            initialize["capabilities"] = {"experimentalApi": True}
        await send("initialize", initialize, 1)
        await send("initialized", {})
        default = await send("model/list", {}, 2)
        visible = await send("model/list", {"modelProvider": "example"}, 3)
        all_models = await send("model/list", {"modelProvider": "example", "includeHidden": True}, 4)
        if model:
            await run_turn(proc, send, tool_calls, model, overrides)
        return default, visible, all_models
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()


@unittest.skipUnless(CODEX, "Codex CLI がインストールされていません")
class CatalogIntegrationTests(unittest.TestCase):
    def test_model_picker_follows_inventory_order_and_deployment_names(self):
        self.check_model_picker([GENERIC, ASTRA])

    def test_deployed_profiles_keep_official_labels_and_efforts_with_eligible_fast_tiers(self):
        # 公開カタログ内の一覧用モデルだけを同名で配備する合成例。
        items = [dict(FAST, name=base, model=base, version=FAST_VERSIONS.get(base, "1"))
                 for base, profile in PROFILES.items() if profile["visibility"] == "list"]
        self.check_model_picker(items, fast_names=set(FAST_VERSIONS))

    def test_generic_deployment_can_be_the_only_candidate(self):
        self.check_model_picker([GENERIC])

    def test_empty_inventory(self):
        self.check_model_picker([])

    def test_router_and_alias_are_omitted_and_astra_becomes_default(self):
        sol = dict(GENERIC, name="gpt-5.6-sol", model="gpt-5.6-sol")
        for websockets in (False, True):
            with self.subTest(websockets=websockets):
                post, = self.check_model_picker(
                    [ROUTER, ROUTER_ALIAS, ASTRA, sol], expected_models=[ASTRA, sol],
                    websockets=websockets, model=ASTRA["name"], use_catalog_default=True,
                )
                self.assertEqual(post["model"], ASTRA["name"])

    def test_router_only_inventory_has_no_candidates(self):
        for websockets in (False, True):
            with self.subTest(websockets=websockets):
                self.check_model_picker([ROUTER, ROUTER_ALIAS], expected_models=[], websockets=websockets)

    def test_astra_new_thread_round_trips_dynamic_tool(self):
        calls = []
        posts = self.check_model_picker([ASTRA], model=ASTRA["name"], tool_calls=calls)
        self.assertEqual(calls, [("automation_update", {"x": "demo"})])
        self.assertEqual(len(posts), 2)
        self.assertTrue(any(item.get("call_id") == "call_1" and "synthetic-tool-result" in json.dumps(item)
                            for item in posts[1]["input"]))
        for body in posts:
            self.assertEqual(body["model"], ASTRA["name"])
            self.assertEqual(body["reasoning"]["effort"], PROFILES[ASTRA["model"]]["default_reasoning_level"])
            # Responses Lite はツール定義を入力内の additional_tools に載せる。
            tools = list(body.get("tools", []))
            for item in body["input"]:
                if item["type"] == "additional_tools":
                    tools.extend(item["tools"])
            tools = [tool for entry in tools
                     for tool in (entry["tools"] if entry["type"] == "namespace" else [entry])]
            self.assertTrue(any(t["type"] == "custom" and t["name"] == "exec" for t in tools))
            for tool in tools:
                if tool["type"] == "function":
                    self.assertNotEqual(tool["name"], "automation_update")
                    self.assertEqual(tool["parameters"]["type"], "object")
                    self.assertFalse({"oneOf", "anyOf", "allOf", "enum", "const", "not"} & tool["parameters"].keys())

    def test_astra_explicit_effort(self):
        for effort in ("low", "high", "xhigh", "max"):
            with self.subTest(effort=effort):
                posts = self.check_model_picker([ASTRA], model=ASTRA["name"], tool_calls=[], effort=effort)
                self.assertEqual([body["reasoning"]["effort"] for body in posts], [effort, effort])

    def test_ultra_sends_the_model_specific_multi_agent_effort(self):
        astra = dict(GENERIC, model="gpt-6.2-astra", name="astra-alias")
        for item, expected in ((astra, "xhigh"), (FAST, "max")):
            with self.subTest(model=item["model"]):
                posts = self.check_model_picker([item], model=item["name"], effort="ultra",
                                                fast_names={FAST["name"]} if item == FAST else set())
                self.assertTrue(posts)
                for post in posts:
                    self.assertEqual(post["model"], item["name"])
                    self.assertEqual(post["reasoning"]["effort"], expected)
                    self.assertNotIn("service_tier", post)

    def test_reasoning_and_images_without_priority_placement(self):
        bases = ("gpt-6.2-astra", "gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.1-terra",
                 "gpt-6-astra", "gpt-6-sol", "gpt-6-luna", "gpt-5.6-sol", "gpt-5.6-terra",
                 "gpt-5.6-luna", "gpt-5.5")
        items = [dict(GENERIC, name=f"synthetic-{i}", model=base) for i, base in enumerate(bases)]
        # 合成の赤い 1 ピクセルを PNG にする。
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

        header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
        png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
               + chunk(b"IDAT", zlib.compress(bytes([0, 255, 0, 0]))) + chunk(b"IEND", b""))
        image = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        post, = self.check_model_picker(items, model=items[0]["name"],
                                        effort="high", input=[{"type": "text", "text": "describe"},
                                                              {"type": "image", "url": image}])
        self.assertEqual(post["reasoning"]["effort"], "high")
        self.assertTrue(any(part.get("type") == "input_image" and part["image_url"] == image
                            for msg in post["input"] if msg["type"] == "message" for part in msg["content"]))
        self.assertNotIn("service_tier", post)

    def test_fast_selection_sends_priority_and_preserves_standard_by_default(self):
        for overrides in ({}, {"serviceTier": "priority"}):
            with self.subTest(overrides=overrides):
                post, = self.check_model_picker([FAST, ASTRA], fast_names={FAST["name"]},
                                                model=FAST["name"], **overrides)
                self.assertEqual(post["model"], FAST["name"])
                self.assertEqual(post["reasoning"]["effort"], "medium")
                self.assertEqual(post.get("service_tier"), overrides.get("serviceTier"))

    def check_model_picker(self, deployments, *, expected_models=None, websockets=False,
                           fast_names=(), tool_calls=None, model=None, **overrides):
        if expected_models is None:
            expected_models = deployments
        requests = []
        posts = []

        class CatalogHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                url = urlsplit(self.path)
                authorized = self.headers.get("Authorization") == "Bearer synthetic-client"
                params = parse_qs(url.query, keep_blank_values=True)
                requests.append((url.path, params, authorized))
                if not authorized or url.path != CATALOG_PATH or params != {"client_version": [client_version]}:
                    self.send_error(403)
                    return
                self.reply("application/json", payload)

            def do_POST(self):
                if (not model or urlsplit(self.path).path != "/models/openai/v1/responses"
                        or self.headers.get("Authorization") != "Bearer synthetic-client"):
                    self.send_error(403)
                    return
                posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.reply("text/event-stream", response_events(len(posts), model, call_tool=tool_calls is not None))

            def reply(self, content_type, body):
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), CatalogHandler) as http:
            home = Path(folder)
            origin = f"http://127.0.0.1:{http.server_port}"
            env = isolated_env(home, origin)
            version = subprocess.check_output([CODEX, "--version"], cwd=home, env=env,
                                              stderr=subprocess.DEVNULL, timeout=15).decode()
            client_version = re.search(r"\d+\.\d+\.\d+", version).group()
            if tuple(map(int, client_version.split("."))) < (0, 177, 0):
                self.skipTest("Codex CLI 0.177.0 以降で検証してください")
            inventory = json.dumps({"schemaVersion": 1, "models": deployments})
            # 両方の配信設定を検査する。合成の推論経路はループバックの HTTP に限定する。
            with patch.dict(os.environ, {"FOUNDRY_RESPONSES_CATALOG": inventory,
                                         "RESPONSES_WEBSOCKET_ENABLED": "true" if websockets else "false"}):
                catalog = models_response(client_version)
            self.assertEqual([item["slug"] for item in catalog["models"]], [item["name"] for item in expected_models])
            for item in catalog["models"]:
                self.assertIs(item["prefer_websockets"], websockets)
            payload = json.dumps(catalog).encode()
            # モデルの既定値を指定せず、カタログだけで候補が決まることを確認する。
            (home / "config.toml").write_text(
                'model_provider = "example"\n'
                'cli_auth_credentials_store = "file"\n'
                'check_for_update_on_startup = false\n'
                'web_search = "disabled"\n'
                '[analytics]\nenabled = false\n'
                '[model_providers.example]\n'
                'name = "Example"\nwire_api = "responses"\n'
                'env_key = "EXAMPLE_CATALOG_KEY"\n'
                'request_max_retries = 0\nstream_max_retries = 0\n'
                f'base_url = "{origin}/models/openai/v1"\n'
                f'model_catalog_url = "{origin}{CATALOG_PATH}"\n'
                '[model_providers.example.http_headers]\n"X-PII-Masking" = "true"\n',
                encoding="utf-8",
            )
            server = threading.Thread(target=http.serve_forever, daemon=True)
            server.start()
            try:
                results = asyncio.run(asyncio.wait_for(query_models(env, tool_calls, model, overrides), timeout=30))
            finally:
                http.shutdown()
                server.join()

        self.assertTrue(requests)
        for request in requests:
            self.assertEqual(request, (CATALOG_PATH, {"client_version": [client_version]}, True))
        for result in results:
            self.assertIsNone(result["nextCursor"])
            self.assertEqual([m["model"] for m in result["data"]], [entry["name"] for entry in expected_models])
            for index, item in enumerate(result["data"]):
                self.assertFalse(item["hidden"])
                self.assertEqual(item["isDefault"], index == 0)
                fast = item["model"] in fast_names
                self.assertEqual([tier["id"] for tier in item.get("serviceTiers", [])], ["priority"] if fast else [])
                self.assertEqual(item.get("additionalSpeedTiers", []), ["fast"] if fast else [])
                self.assertIsNone(item.get("defaultServiceTier"))
                base = expected_models[index]["model"]
                name = expected_models[index]["name"]
                profile = PROFILES.get(base)
                label = profile["display_name"] if profile and base == name else name
                self.assertEqual(item["displayName"], label)
                self.assertEqual("image" in item["inputModalities"], base != GENERIC["model"])
                if base == GENERIC["model"]:
                    expected = []
                else:
                    self.assertIsNotNone(profile, base)
                    self.assertEqual(item["defaultReasoningEffort"], profile["default_reasoning_level"], base)
                    expected = [level["effort"] for level in profile["supported_reasoning_levels"]]
                self.assertEqual([v["reasoningEffort"] for v in item["supportedReasoningEfforts"]], expected, base)
        return posts


if __name__ == "__main__":
    unittest.main()
