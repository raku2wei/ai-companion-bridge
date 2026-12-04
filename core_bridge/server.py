"""FastAPI + WebSocket サーバー本体。

AITuberKit(外部連携モード)からの接続を ws://<host>:<port>/ws で受け付け、
外部連携プロトコル v2 で対話する。将来のキャラ切替APIなどは FastAPI の
REST エンドポイントとしてここに追加していく。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect

from . import protocol
from .config import AppConfig
from .manager import ManagerSession
from .persona import load_persona

logger = logging.getLogger(__name__)

# 同一テキストの chat.message をこの秒数以内に再受信したら重複とみなして無視する。
# ブラウザ側(React StrictMode 等)の多重接続・二重送信への防御。
DUPLICATE_WINDOW_SEC = 2.0


def _is_local_non_browser(request: Request) -> bool:
    """同じマシンからの、ブラウザ以外(curl 等)の要求か。

    POST /rotate のような操作系のエンドポイントの最小の歯止め。
      - 送信元がループバック(127.0.0.1 / ::1)以外なら拒否する
        (server.host を 0.0.0.0 にしていても、LAN からは叩けない)
      - Origin ヘッダーが付いていれば拒否する。ブラウザは POST に必ず Origin を
        付けるため、開いている Web ページから fetch で叩かれるのを防げる
        (curl などは付けない)
    """
    if request.headers.get("origin") is not None:
        return False
    host = request.client.host if request.client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


class ConnectionHub:
    """接続中の AITuberKit クライアント管理(最後の接続のみ有効)。

    ブラウザ側の再マウント(React StrictMode)で古い WebSocket が閉じられずに
    残ることがあるため(多重接続を lsof で確認済み)、新規接続時は既存接続を
    サーバー側から閉じて常に1接続に保つ。
    """

    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    async def add(self, ws: WebSocket) -> None:
        async with self._lock:
            stale = [c for c in self._clients if c is not ws]
            self._clients = {ws}
        for old in stale:
            try:
                await old.close(code=1000, reason="superseded by newer connection")
            except Exception:
                pass
        if stale:
            logger.info("新規接続を優先し、旧接続 %d 件をクローズしました", len(stale))

    async def remove(self, ws: WebSocket) -> None:
        async with self._lock:
            self._clients.discard(ws)

    def has_clients(self) -> bool:
        return bool(self._clients)

    async def broadcast(self, event: dict[str, Any]) -> None:
        """全接続クライアントへイベントを送る(自発発話用)。"""
        async with self._lock:
            clients = list(self._clients)
        for ws in clients:
            try:
                await ws.send_text(json.dumps(event, ensure_ascii=False))
            except Exception:
                logger.warning("クライアントへの送信に失敗(切断済み?)", exc_info=True)


def create_app(config: AppConfig) -> FastAPI:
    persona = load_persona(config.character.dir, config.character.id)
    manager = ManagerSession(config, persona)
    hub = ConnectionHub()
    manager.broadcast = hub.broadcast
    # クライアント未接続時は delta のペーシング(speech.done待ち)をしない
    manager.has_clients = hub.has_clients

    # 直近に受理したユーザー発話(重複 chat.message 検出用)。
    # ブラウザ側の二重送信(同文・別requestIdが数ms差で届く)への防御。
    last_utterance = {"text": "", "at": 0.0}

    def _is_duplicate_utterance(text: str) -> bool:
        now = time.monotonic()
        # 音声認識由来の揺れ(末尾の句読点・記号の有無)を吸収して比較する
        normalized = text.strip().rstrip("。．.、,!?！？…～ 　")
        if not normalized:
            return False
        duplicate = (
            normalized == last_utterance["text"]
            and now - last_utterance["at"] < DUPLICATE_WINDOW_SEC
        )
        if not duplicate:
            last_utterance["text"] = normalized
            last_utterance["at"] = now
        return duplicate

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await manager.start()
        logger.info(
            "ai-companion-bridge 起動完了: ws://%s:%s%s (キャラ: %s)",
            config.server.host,
            config.server.port,
            config.server.ws_path,
            persona.name,
        )
        yield
        await manager.stop()

    app = FastAPI(title="ai-companion-bridge", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        """死活監視用。session_id は先頭8桁のみ公開する。"""
        return {
            "status": "ok",
            "character": persona.id,
            "session_id": (manager.session_id or "")[:8] or None,
            "resumed": manager.resumed,
            # 毎晩の入れ替え(config.yaml の daily_rotation)。無効時は null
            "daily_rotation": (
                manager.rotation_status()
                if config.daily_rotation.enabled
                else None
            ),
        }

    @app.post("/rotate")
    async def rotate(request: Request) -> dict[str, Any]:
        """セッションの入れ替えを予約する(curl -X POST http://127.0.0.1:8000/rotate)。

        マネージャーが退勤の挨拶を受けて引き継ぎメモを更新したあとに叩く想定。
        すぐには切り替えず、実行中のターン(この curl を叩いているマネージャーの
        応答)が終わり、部下タスクもなくなってから切り替える。ブリッジの
        プロセスは止まらず、Claude Code のセッションだけが新しくなる。
        daily_rotation が無効でも予約は受け付け、判定ループがなければその場で
        手すき待ちのタスクを起動する。

        同じマシンからのブラウザ以外の要求だけを受け付ける(_is_local_non_browser)。
        """
        if not _is_local_non_browser(request):
            logger.warning(
                "POST /rotate を拒否しました (client=%s, origin=%s)",
                request.client.host if request.client else None,
                request.headers.get("origin"),
            )
            raise HTTPException(status_code=403, detail="local non-browser requests only")
        result = manager.request_rotation(reason="POST /rotate")
        manager.ensure_rotation_worker()
        return result

    @app.websocket(config.server.ws_path)
    async def ws_endpoint(ws: WebSocket) -> None:
        await ws.accept()
        await hub.add(ws)
        session_id = "core"

        async def send(event: dict[str, Any]) -> None:
            await ws.send_text(json.dumps(event, ensure_ascii=False))

        # 接続直後に session.ready を送る → クライアントが v2 モードへ昇格し
        # session.hello を返してくる(externalLinkageProtocol.ts 参照)
        await send(protocol.session_ready(session_id))
        logger.info("AITuberKit クライアント接続")

        try:
            while True:
                raw = await ws.receive_text()
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    logger.warning("JSONでないメッセージを無視: %r", raw[:200])
                    continue
                await _handle_client_event(data, send)
        except WebSocketDisconnect:
            logger.info("AITuberKit クライアント切断")
        finally:
            await hub.remove(ws)

    async def _handle_client_event(data: dict[str, Any], send) -> None:
        # v2 エンベロープ
        if data.get("version") == "2":
            event_type = data.get("type")
            payload = data.get("payload") or {}
            if event_type == "ping":
                await send(protocol.pong("core"))
            elif event_type == "session.hello":
                logger.info(
                    "クライアント capabilities: %s", payload.get("capabilities")
                )
            elif event_type == "chat.message":
                text = (payload.get("text") or "").strip()
                request_id = data.get("id") or protocol.new_request_id()
                if not text:
                    return
                if _is_duplicate_utterance(text):
                    logger.warning(
                        "重複 chat.message を無視: %r (requestId=%s)",
                        text,
                        request_id,
                    )
                    await send(protocol.ack("core", request_id))
                    return
                await send(protocol.ack("core", request_id))
                await manager.handle_user_utterance(text, request_id, send)
            elif event_type == "control.cancel":
                # 最小版では未対応(将来: client.interrupt() を呼ぶ)
                logger.info("control.cancel 受信(未対応)")
            elif event_type in ("character.speech.done", "character.speech.error"):
                # 音声再生完了(またはエラー)。次の chat.delta の送信を解放する。
                # speech.error も done 扱いにしないと後続 delta が詰まる
                logger.info(
                    "lifecycle: %s (requestId=%s)", event_type, data.get("requestId")
                )
                manager.notify_speech_done()
            elif event_type and event_type.startswith("character."):
                # 発話ライフサイクル通知(受信・描画など)。ログのみ
                logger.debug("lifecycle: %s", event_type)
            else:
                logger.debug("未対応イベント: %s", event_type)
            return

        # レガシー形式 {content, type: "chat"} (v2 昇格前のフォールバック)
        if data.get("type") == "chat" and "content" in data:
            text = (data.get("content") or "").strip()
            if text and _is_duplicate_utterance(text):
                logger.warning("重複 chat.message(レガシー)を無視: %r", text)
                return
            if text:
                await manager.handle_user_utterance(
                    text, protocol.new_request_id(), send
                )

    return app
