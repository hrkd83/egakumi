"""Uvicorn の受付停止後、進行中の Responses だけに終了猶予を与える。"""

import uvicorn
from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol

from .runtime import MAX_EVENT


class ResponsesProtocol(WebSocketsSansIOProtocol):
    # ACA 既定の 30 秒のうち、残りを Close と上流・検査資源の解放に充てる。
    drain_seconds = 20

    def shutdown(self):
        # 標準の shutdown はタスクの終了待ちより先に 1012 を送信する。
        # ASGI の接続別 state は relay と同じイベントループ上で更新する。
        if self.handshake_complete and not self.close_sent and not self.disconnected:
            state = self.scope["state"]
            state["stopping"] = True
            deadline = state.get("drain_deadline")
            if state.get("responding") and deadline is not None:
                if deadline.when() is None:
                    deadline.reschedule(self.loop.time() + self.drain_seconds)
                return
        super().shutdown()


def server(app="pii_relay.app:app", *, log_level="info"):
    return uvicorn.Server(uvicorn.Config(
        app, host="0.0.0.0", port=8080, access_log=False, proxy_headers=False,
        ws=ResponsesProtocol, ws_max_size=MAX_EVENT, ws_per_message_deflate=False,
        log_level=log_level))


if __name__ == "__main__":
    server().run()
