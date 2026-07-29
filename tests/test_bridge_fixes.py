"""先出し発話(AssistantMessage単位のdelta) と 多重接続・二重送信防御 の検証テスト。

test_roundtrip.py と同様に AITuberKit クライアントを模して検証する:
  1. 単一接続化: 2本目の接続が確立すると1本目がサーバーから閉じられる
  2. 先出し発話: 応答が AssistantMessage 単位の chat.delta で届き(1件以上)、
     chat.start は1回だけで、読み上げテキストに感情タグが残らない
  3. 重複排除: 同一テキストの chat.message を2秒以内に2回送っても応答は1回だけ

各 chat.delta には AITuberKit と同様に character.speech.done を返す
(返さないとサーバー側ペーシングのタイムアウト待ちが発生する)。

使い方(ai-companion-bridge を起動した状態で):
    cd core
    .venv/bin/python tests/test_bridge_fixes.py [--url ws://localhost:8000/ws]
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


async def _recv_ready(ws) -> None:
    ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
    assert ready.get("type") == "session.ready", f"session.ready が来ない: {ready}"


async def _collect_response(ws, timeout: float, session_id: str = "test") -> dict:
    """ack/chat.start/chat.delta/chat.done を chat.done まで収集する。

    chat.delta には speech.done を返し、次の delta の送信を解放する。
    """
    result = {"acks": [], "starts": 0, "deltas": [], "done": None}
    deadline = asyncio.get_event_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_event_loop().time()
        if remaining <= 0:
            raise TimeoutError("chat.done が届かなかった")
        event = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
        etype = event.get("type")
        payload = event.get("payload") or {}
        if etype == "ack":
            result["acks"].append(event.get("requestId"))
        elif etype == "chat.start":
            result["starts"] += 1
        elif etype == "chat.delta":
            result["deltas"].append((payload.get("emotion"), payload.get("text")))
            done = _envelope("character.speech.done", {}, session_id)
            done["requestId"] = event.get("requestId")
            await ws.send(json.dumps(done))
        elif etype == "chat.error":
            raise AssertionError(f"chat.error: {payload.get('message')}")
        elif etype == "chat.done":
            result["done"] = event.get("requestId")
            return result


async def run_tests(url: str, timeout: float) -> int:
    errors: list[str] = []
    session_id = _new_id("session")

    # --- テスト1: 単一接続化(新規接続で旧接続が閉じられる) ---------------
    print(f"[test] 接続1: {url}")
    ws1 = await websockets.connect(url)
    await _recv_ready(ws1)
    print(f"[test] 接続2: {url}")
    ws2 = await websockets.connect(url)
    await _recv_ready(ws2)

    try:
        await asyncio.wait_for(ws1.recv(), timeout=5)
        errors.append("旧接続(ws1)が閉じられていない(イベントを受信した)")
    except websockets.ConnectionClosed:
        print("[test] OK: 新規接続の確立で旧接続がサーバーから閉じられた")
    except (TimeoutError, asyncio.TimeoutError):
        errors.append("旧接続(ws1)が5秒経っても閉じられない")
    finally:
        await ws1.close()

    async with ws2:
        await ws2.send(json.dumps(_envelope(
            "session.hello",
            {"protocolVersion": "2", "capabilities": ["ack", "chat.message"]},
            session_id,
        )))

        # --- テスト2: 応答が delta(1件以上)で届き、タグが残らない ---------
        # 仕様変更(2026-07-21): 1応答=1delta(案A)から AssistantMessage 単位の
        # 先出し発話へ変更。単純応答は通常1delta、ツール実行を挟むと複数delta。
        text = "元気?今日の天気の話でもして。必ず3文以上で答えてね。"
        chat = _envelope("chat.message", {"text": text}, session_id)
        await ws2.send(json.dumps(chat))
        print(f"[test] 発話送信: {text!r} (requestId={chat['id']})")
        res = await _collect_response(ws2, timeout, session_id)
        full = "".join(t for _, t in res["deltas"])
        print(f"[test] 応答: starts={res['starts']} deltas={len(res['deltas'])}")
        for emotion, dtext in res["deltas"]:
            print(f"[test]   chat.delta: [{emotion}] {dtext}")
        if len(res["deltas"]) < 1:
            errors.append("chat.delta が1件も届いていない")
        if res["starts"] != 1:
            errors.append(f"chat.start が1つでない: {res['starts']}件")
        if _TAG_RE.search(full):
            errors.append(f"読み上げテキストに感情タグが残っている: {full!r}")
        if not errors:
            print("[test] OK: 応答delta受信(タグ除去済み・start1回)")

        # --- テスト3: 同一テキストの二重送信は1回しか処理されない ----------
        dup_text = "重複送信のテストよ。聞こえてる?"
        chat1 = _envelope("chat.message", {"text": dup_text}, session_id)
        chat2 = _envelope("chat.message", {"text": dup_text}, session_id)
        await ws2.send(json.dumps(chat1))
        await ws2.send(json.dumps(chat2))  # 数ms差の二重送信を再現
        print(f"[test] 二重送信: {dup_text!r} (requestId={chat1['id']}, {chat2['id']})")
        res = await _collect_response(ws2, timeout, session_id)
        if len(res["acks"]) != 2:
            errors.append(f"ack が2件届いていない: {res['acks']}")
        if res["starts"] != 1 or len(res["deltas"]) < 1:
            errors.append(
                f"二重送信で応答が複数処理された(または応答なし): "
                f"starts={res['starts']} deltas={len(res['deltas'])}"
            )
        # chat.done 後、2件目に対する応答が始まらないことを確認
        try:
            event = json.loads(await asyncio.wait_for(ws2.recv(), timeout=15))
            if event.get("type") in ("chat.start", "chat.delta"):
                errors.append(f"2件目への応答が届いた: {event.get('type')}")
        except (TimeoutError, asyncio.TimeoutError):
            pass
        if not any("二重送信" in e or "2件目" in e for e in errors):
            print("[test] OK: 二重送信は1回しか処理されない(2件目はack後に無視)")

    if errors:
        print("[test] NG:", "; ".join(errors))
        return 1
    print()
    print("[test] === 全テスト成功 ===")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="ai-companion-bridge 修正検証テスト")
    parser.add_argument("--url", default="ws://localhost:8000/ws")
    parser.add_argument("--timeout", type=float, default=180.0)
    args = parser.parse_args()
    sys.exit(asyncio.run(run_tests(args.url, args.timeout)))


if __name__ == "__main__":
    main()
