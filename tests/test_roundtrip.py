"""AITuberKit クライアントを模した往復テスト。

AITuberKit を起動せずに ai-companion-bridge の動作を検証する。
外部連携プロトコル v2 のクライアント側挙動
(aituber-kit/src/components/useExternalLinkage.tsx)を再現し、
「テキスト発話 → マネージャー応答が感情タグ付き delta で返る」を確認する。

使い方(ai-companion-bridge を起動した状態で):
    cd core
    .venv/bin/python tests/test_roundtrip.py [--url ws://localhost:8000/ws] [--text "こんにちは"]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys
import time

import websockets

ALLOWED_EMOTIONS = {"neutral", "happy", "angry", "sad", "relaxed", "surprised"}


def _new_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time() * 1000):x}_{secrets.token_hex(4)}"


def _envelope(
    type_: str, payload: dict, session_id: str, request_id: str | None = None
) -> dict:
    event = {
        "version": "2",
        "id": _new_id("msg"),
        "type": type_,
        "sessionId": session_id,
        "timestamp": "2026-01-01T00:00:00Z",
        "payload": payload,
    }
    if request_id:
        event["requestId"] = request_id
    return event


async def run_test(url: str, text: str, timeout: float) -> int:
    session_id = _new_id("session")
    print(f"[test] 接続: {url}")
    async with websockets.connect(url) as ws:
        # 1. サーバーからの session.ready を待つ
        ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        assert ready.get("version") == "2" and ready.get("type") == "session.ready", (
            f"session.ready が来ない: {ready}"
        )
        print(f"[test] session.ready 受信 (capabilities={ready['payload']['capabilities']})")

        # 2. session.hello を返す(AITuberKit と同じ挙動)
        await ws.send(json.dumps(_envelope(
            "session.hello",
            {"protocolVersion": "2", "capabilities": ["ack", "chat.message"]},
            session_id,
        )))

        # 3. ping → pong の確認
        await ws.send(json.dumps(_envelope("ping", {}, session_id)))
        pong = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        assert pong.get("type") == "pong", f"pong が来ない: {pong}"
        print("[test] ping → pong OK")

        # 4. ユーザー発話 chat.message を送る
        chat = _envelope("chat.message", {"text": text}, session_id)
        request_id = chat["id"]
        await ws.send(json.dumps(chat))
        sent_at = time.monotonic()
        first_delta_at: float | None = None
        print(f"[test] 発話送信: {text!r} (requestId={request_id})")

        # 5. ack → chat.start → chat.delta* → chat.done を収集
        got_ack = False
        got_start = False
        deltas: list[tuple[str, str]] = []  # (emotion, text)
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                print("[test] タイムアウト: chat.done が届かなかった")
                return 1
            event = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
            etype = event.get("type")
            payload = event.get("payload") or {}
            if etype == "ack":
                got_ack = True
                print(f"[test] ack 受信 (requestId={event.get('requestId')})")
            elif etype == "chat.start":
                got_start = True
                print("[test] chat.start 受信")
            elif etype == "chat.delta":
                if first_delta_at is None:
                    first_delta_at = time.monotonic()
                    print(f"[test] 最初の delta まで {first_delta_at - sent_at:.2f} 秒")
                emotion = payload.get("emotion", "?")
                dtext = payload.get("text", "")
                deltas.append((emotion, dtext))
                print(f"[test] chat.delta: [{emotion}] {dtext}")
                # AITuberKit と同様に、再生完了(speech.done)を返して
                # 次の delta の送信を解放する
                await ws.send(json.dumps(_envelope(
                    "character.speech.done", {}, session_id, request_id
                )))
            elif etype == "chat.error":
                print(f"[test] chat.error: {payload.get('message')}")
                return 1
            elif etype == "chat.done":
                print(f"[test] chat.done 受信 (requestId={event.get('requestId')})")
                break
            else:
                print(f"[test] (その他イベント: {etype})")

        # 6. 検証
        errors = []
        if not got_ack:
            errors.append("ack が届いていない")
        if not got_start:
            errors.append("chat.start が届いていない")
        if not deltas:
            errors.append("chat.delta が1件も届いていない")
        for emotion, _ in deltas:
            if emotion not in ALLOWED_EMOTIONS:
                errors.append(f"不正な感情値: {emotion}")

        if errors:
            print("[test] NG:", "; ".join(errors))
            return 1

        full_text = "".join(t for _, t in deltas)
        print()
        print("[test] === 往復テスト成功 ===")
        print(f"[test] 応答({len(deltas)}文): {full_text}")
        print(f"[test] 感情: {[e for e, _ in deltas]}")
        return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="ai-companion-bridge 往復テスト")
    parser.add_argument("--url", default="ws://localhost:8000/ws")
    parser.add_argument("--text", default="こんにちは、聞こえてる?今どんなタスクを管理してるか一言で教えて。")
    parser.add_argument("--timeout", type=float, default=180.0,
                        help="chat.done 待ちのタイムアウト秒(マネージャー初回応答は時間がかかる)")
    args = parser.parse_args()
    sys.exit(asyncio.run(run_test(args.url, args.text, args.timeout)))


if __name__ == "__main__":
    main()
