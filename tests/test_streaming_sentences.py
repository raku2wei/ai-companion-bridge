"""文単位ストリーミング(ペーシング無効時)の検証テスト。

manager.pacing: false(デフォルト)の ai-companion-bridge を起動した状態で
AITuberKit クライアントを模して検証する:
  1. 複数文の応答が文数ぶんの chat.delta で届くこと(2件以上)
  2. speech.done を一切返さなくても、delta が「待ちなしに」連続で届くこと
     (連続する delta の間隔がペーシング最小タイムアウトより十分短い)
  3. 各 delta のテキストに感情タグが残っておらず、emotion が正しく付くこと

注: このテストは manager.pacing: false 用。pacing: true の検証は
test_streaming_pacing.py を使うこと。

使い方(ai-companion-bridge を起動した状態で):
    cd core
    .venv/bin/python tests/test_streaming_sentences.py [--url ws://localhost:8000/ws]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import secrets
import sys
import time

import websockets

_TAG_RE = re.compile(r"\[([a-zA-Z]+)\]")
ALLOWED_EMOTIONS = {"neutral", "happy", "angry", "sad", "relaxed", "surprised"}

# 確実に複数文の応答を引き出す発話
MULTI_SENTENCE_TEXT = (
    "テストに協力して。ツールは使わず、3つの短い文で自己紹介して。"
    "文はそれぞれ「。」で終えること。"
)

# ペーシング最小タイムアウト(manager.py の PACING_BASE_TIMEOUT_SEC)。
# 「待ちなし」= 同一 AssistantMessage 内の連続 delta の間隔がこれより十分短いこと
PACING_MIN_TIMEOUT = 5.0
NO_WAIT_THRESHOLD_SEC = 2.0


def _new_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time() * 1000):x}_{secrets.token_hex(4)}"


def _envelope(type_: str, payload: dict, session_id: str) -> dict:
    return {
        "version": "2",
        "id": _new_id("msg"),
        "type": type_,
        "sessionId": session_id,
        "timestamp": "2026-01-01T00:00:00Z",
        "payload": payload,
    }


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


async def test_sentence_streaming(url: str, timeout: float) -> list[str]:
    errors: list[str] = []
    session_id = _new_id("session")
    ws = await _connect(url, session_id)
    async with ws:
        chat = _envelope("chat.message", {"text": MULTI_SENTENCE_TEXT}, session_id)
        await ws.send(json.dumps(chat))
        print(f"[test] 発話送信(speech.done は一切返さない): requestId={chat['id']}")

        deltas: list[tuple[float, str, str]] = []  # (時刻, emotion, text)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                errors.append("chat.done が届かなかった(タイムアウト)")
                break
            try:
                event = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
            except (TimeoutError, asyncio.TimeoutError):
                errors.append("chat.done が届かなかった(タイムアウト)")
                break
            etype = event.get("type")
            payload = event.get("payload") or {}
            if etype == "chat.delta":
                deltas.append((
                    time.monotonic(),
                    payload.get("emotion", ""),
                    payload.get("text", ""),
                ))
                print(f"[test] delta#{len(deltas)}: "
                      f"[{payload.get('emotion')}] {payload.get('text', '')[:40]}")
            elif etype == "chat.done":
                print(f"[test] chat.done 受信 (deltas={len(deltas)})")
                break
            elif etype == "chat.error":
                errors.append(f"chat.error: {payload.get('message')}")
                break

        # 1. 文数ぶんの delta(複数)
        if len(deltas) < 2:
            errors.append(f"delta が文単位に分かれていない: {len(deltas)}件")

        # 2. 待ちなし: 連続 delta の最大間隔がペーシング相当の待ちより十分短い
        if len(deltas) >= 2:
            gaps = [b[0] - a[0] for a, b in zip(deltas, deltas[1:])]
            max_gap = max(gaps)
            print(f"[test] delta 間隔: max={max_gap:.3f}s "
                  f"(すべて {NO_WAIT_THRESHOLD_SEC}s 未満なら待ちなし)")
            if max_gap >= NO_WAIT_THRESHOLD_SEC:
                errors.append(
                    f"delta の間に待ちが入っている(最大間隔 {max_gap:.2f}s)。"
                    f"manager.pacing が true になっていないか確認"
                )

        # 3. 感情タグの除去と emotion の妥当性
        for _, emotion, text in deltas:
            if _TAG_RE.search(text):
                errors.append(f"delta テキストに感情タグが残っている: {text[:40]!r}")
            if emotion not in ALLOWED_EMOTIONS:
                errors.append(f"不正な emotion: {emotion!r}")

    return errors


async def run_tests(url: str, timeout: float) -> int:
    errors = await test_sentence_streaming(url, timeout)
    if errors:
        print("[test] NG:", "; ".join(errors))
        return 1
    print()
    print("[test] === 文単位ストリーミングテスト成功 ===")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="文単位ストリーミング検証テスト")
    parser.add_argument("--url", default="ws://localhost:8000/ws")
    parser.add_argument("--timeout", type=float, default=240.0)
    args = parser.parse_args()
    sys.exit(asyncio.run(run_tests(args.url, args.timeout)))


if __name__ == "__main__":
    main()
