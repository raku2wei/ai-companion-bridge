"""先出し発話のペーシング(speech.done 待ち)検証テスト。

注: このテストは config.yaml で manager.pacing: true にした ai-companion-bridge 用。
デフォルト(pacing: false)では delta は待ちなしで連続送信されるため、
tests/test_streaming_sentences.py を使うこと。

ai-companion-bridge を起動した状態で AITuberKit クライアントを模して検証する:
  1. ツール実行を伴う発話で chat.delta が複数回に分かれて届くこと
  2. speech.done を返すまで次の delta が送られてこないこと(ペーシング)
  3. speech.done を返さなくてもタイムアウトで全 delta が届くこと(デッドロック防止)

使い方(ai-companion-bridge を起動した状態で):
    cd core
    .venv/bin/python tests/test_streaming_pacing.py [--url ws://localhost:8001/ws]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys
import time

import websockets

# ツール実行を挟んで複数の AssistantMessage を発生させる発話
MULTI_DELTA_TEXT = (
    "テストに協力して。まず「実行するね」とだけ一言返事してから、"
    "Bashで echo pacing-test を実行して、その結果をもう一言で報告して。"
)

# サーバー側ペーシングの最小タイムアウト(manager.py の PACING_BASE_TIMEOUT_SEC)
PACING_MIN_TIMEOUT = 5.0
# delta 直後にこの秒数だけ「次の delta が来ないこと」を確認する(< 最小タイムアウト)
HOLD_CHECK_SEC = 2.0


def _new_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time() * 1000):x}_{secrets.token_hex(4)}"


def _envelope(type_: str, payload: dict, session_id: str, request_id: str | None = None) -> dict:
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


async def _connect(url: str, session_id: str):
    ws = await websockets.connect(url)
    ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
    assert ready.get("type") == "session.ready", f"session.ready が来ない: {ready}"
    await ws.send(json.dumps(_envelope(
        "session.hello",
        {"protocolVersion": "2", "capabilities": ["ack", "chat.message"]},
        session_id,
    )))
    return ws


async def _next_event(ws, timeout: float) -> dict | None:
    try:
        return json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
    except (TimeoutError, asyncio.TimeoutError):
        return None


async def test_pacing_with_speech_done(url: str, timeout: float) -> list[str]:
    """(b) delta が複数届き、speech.done を返すと次の delta が解放される。"""
    errors: list[str] = []
    session_id = _new_id("session")
    ws = await _connect(url, session_id)
    async with ws:
        chat = _envelope("chat.message", {"text": MULTI_DELTA_TEXT}, session_id)
        await ws.send(json.dumps(chat))
        print(f"[test-b] 発話送信: requestId={chat['id']}")
        sent_at = time.monotonic()

        deltas: list[str] = []
        deadline = time.monotonic() + timeout
        while True:
            event = await _next_event(ws, deadline - time.monotonic())
            if event is None:
                errors.append("chat.done が届かなかった(タイムアウト)")
                break
            etype = event.get("type")
            payload = event.get("payload") or {}
            if etype == "chat.delta":
                dtext = payload.get("text", "")
                deltas.append(dtext)
                elapsed = time.monotonic() - sent_at
                print(f"[test-b] delta#{len(deltas)} (+{elapsed:.2f}s): "
                      f"[{payload.get('emotion')}] {dtext[:40]}")
                # speech.done を返す前に次の delta が来ないこと(ペーシング確認)
                held = await _next_event(ws, HOLD_CHECK_SEC)
                if held is not None and held.get("type") == "chat.delta":
                    errors.append(
                        f"speech.done 前に次の delta が届いた(ペーシング不成立): "
                        f"{held.get('payload', {}).get('text', '')[:30]!r}"
                    )
                    deltas.append(held.get("payload", {}).get("text", ""))
                    continue
                if held is not None and held.get("type") == "chat.done":
                    print(f"[test-b] chat.done 受信 (deltas={len(deltas)})")
                    break
                # 再生完了を返して次を解放
                await ws.send(json.dumps(_envelope(
                    "character.speech.done", {}, session_id, event.get("requestId")
                )))
                print(f"[test-b] speech.done 送信 → 次の delta を解放")
            elif etype == "chat.done":
                print(f"[test-b] chat.done 受信 (deltas={len(deltas)})")
                break
            elif etype == "chat.error":
                errors.append(f"chat.error: {payload.get('message')}")
                break

        if len(deltas) < 2:
            errors.append(f"delta が複数に分かれていない: {len(deltas)}件")
        else:
            print(f"[test-b] OK: delta {len(deltas)} 件がペーシングされて届いた")
    return errors


async def test_timeout_without_speech_done(url: str, timeout: float) -> list[str]:
    """(c) speech.done を返さなくても、タイムアウトで全 delta が届く。"""
    errors: list[str] = []
    session_id = _new_id("session")
    ws = await _connect(url, session_id)
    async with ws:
        chat = _envelope("chat.message", {"text": MULTI_DELTA_TEXT}, session_id)
        await ws.send(json.dumps(chat))
        print(f"[test-c] 発話送信(speech.done は一切返さない): requestId={chat['id']}")

        deltas: list[tuple[float, str]] = []
        deadline = time.monotonic() + timeout
        while True:
            event = await _next_event(ws, deadline - time.monotonic())
            if event is None:
                errors.append("chat.done が届かなかった(タイムアウト)")
                break
            etype = event.get("type")
            payload = event.get("payload") or {}
            if etype == "chat.delta":
                deltas.append((time.monotonic(), payload.get("text", "")))
                print(f"[test-c] delta#{len(deltas)}: {payload.get('text', '')[:40]}")
            elif etype == "chat.done":
                print(f"[test-c] chat.done 受信 (deltas={len(deltas)})")
                break
            elif etype == "chat.error":
                errors.append(f"chat.error: {payload.get('message')}")
                break

        if len(deltas) < 2:
            errors.append(f"delta が複数に分かれていない: {len(deltas)}件")
        else:
            # 2つ目以降の delta はペーシングタイムアウト経由なので、
            # 前の delta から最小タイムアウト以上の間隔が空いているはず
            gap = deltas[1][0] - deltas[0][0]
            print(f"[test-c] delta#1→#2 の間隔: {gap:.2f}s (>= {PACING_MIN_TIMEOUT}s 期待)")
            if gap < PACING_MIN_TIMEOUT - 0.5:
                errors.append(
                    f"タイムアウト前に次の delta が届いた(間隔 {gap:.2f}s)"
                )
            else:
                print("[test-c] OK: speech.done なしでもタイムアウトで全 delta が届いた")
    return errors


async def run_tests(url: str, timeout: float) -> int:
    errors = []
    errors += await test_pacing_with_speech_done(url, timeout)
    print()
    errors += await test_timeout_without_speech_done(url, timeout)
    if errors:
        print("[test] NG:", "; ".join(errors))
        return 1
    print()
    print("[test] === ペーシングテスト成功 ===")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="先出し発話ペーシング検証テスト")
    parser.add_argument("--url", default="ws://localhost:8000/ws")
    parser.add_argument("--timeout", type=float, default=240.0)
    args = parser.parse_args()
    sys.exit(asyncio.run(run_tests(args.url, args.timeout)))


if __name__ == "__main__":
    main()
