"""AITuberKit 外部連携プロトコル v2 のイベント生成。

プロトコル仕様の根拠(AITuberKit 実装):
  - aituber-kit/src/features/externalLinkage/externalLinkageProtocol.ts
  - aituber-kit/src/components/useExternalLinkage.tsx
  - aituber-kit/src/features/chat/externalLinkageReceiver.ts

エンベロープ形式(双方向共通):
  {
    "version": "2",
    "id": "msg_...",
    "type": "<イベント種別>",
    "sessionId": "...",
    "timestamp": "ISO8601",
    "payload": {...},
    "requestId": "..."   # 任意
  }

サーバー → クライアント(本モジュールが生成):
  - session.ready : 接続直後に送る。payload.capabilities を含む。
                    これを受けたクライアントは v2 モードへ昇格し session.hello を返す
  - pong          : クライアントの ping (15秒間隔) への応答
  - ack           : chat.message 受理通知(requestId 必須)
  - chat.start    : 応答開始。payload {text:"", role:"assistant", emotion}
  - chat.delta    : 応答本文(文単位)。payload {text, role:"assistant", emotion}
                    → クライアント側で speakCharacter() により音声再生される
  - chat.done     : 応答終了。type:"end" として処理され requestId が完了する
  - chat.error    : エラー通知。payload.message

クライアント → サーバー(server.py で処理):
  - session.hello         : capabilities 通知
  - ping                  : ハートビート
  - chat.message          : ユーザー発話。payload {text, image?}
  - character.*           : 発話ライフサイクル通知(受信・描画・再生完了など)
  - control.cancel        : 応答キャンセル要求
  (レガシー形式 {content, type:"chat"} は v2 昇格前のフォールバック)
"""

from __future__ import annotations

import secrets
import time
from datetime import datetime, timezone
from typing import Any

SERVER_CAPABILITIES = [
    "ack",
    "ping",
    "pong",
    "chat.message",
    "chat.start",
    "chat.delta",
    "chat.done",
    "chat.error",
]


def _new_id(prefix: str = "msg") -> str:
    return f"{prefix}_{int(time.time() * 1000):x}_{secrets.token_hex(4)}"


def new_request_id() -> str:
    """サーバー起点(自発発話)のリクエストID。"""
    return _new_id("req")


def _envelope(
    session_id: str,
    type_: str,
    payload: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "version": "2",
        "id": _new_id(),
        "type": type_,
        "sessionId": session_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "payload": payload or {},
    }
    if request_id:
        event["requestId"] = request_id
    return event


def session_ready(session_id: str) -> dict[str, Any]:
    return _envelope(session_id, "session.ready", {"capabilities": SERVER_CAPABILITIES})


def pong(session_id: str) -> dict[str, Any]:
    return _envelope(session_id, "pong")


def ack(session_id: str, request_id: str) -> dict[str, Any]:
    return _envelope(session_id, "ack", {"requestId": request_id}, request_id)


def chat_start(session_id: str, request_id: str) -> dict[str, Any]:
    return _envelope(
        session_id,
        "chat.start",
        {"text": "", "role": "assistant", "emotion": "neutral"},
        request_id,
    )


def chat_delta(
    session_id: str, request_id: str, text: str, emotion: str = "neutral"
) -> dict[str, Any]:
    return _envelope(
        session_id,
        "chat.delta",
        {"text": text, "role": "assistant", "emotion": emotion},
        request_id,
    )


def chat_done(session_id: str, request_id: str) -> dict[str, Any]:
    return _envelope(
        session_id,
        "chat.done",
        {"text": "", "role": "assistant", "emotion": "neutral", "requestId": request_id},
        request_id,
    )


def chat_error(session_id: str, request_id: str | None, message: str) -> dict[str, Any]:
    return _envelope(
        session_id,
        "chat.error",
        {"message": message, "role": "assistant"},
        request_id,
    )
