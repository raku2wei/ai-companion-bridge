"""毎晩のセッションの入れ替え(daily_rotation・POST /rotate)の単体テスト。

ほかのテスト(tests/test_roundtrip.py など)と違い、ai-companion-bridge の起動は
不要で、Claude Code も呼ばない(利用枠を使わない)。SDK クライアントを代役
(フェイク)に差し替え、履歴ファイルは一時ディレクトリに作る。state_path も
一時ディレクトリへ向けるため、手元の state.json には触れない。

検証内容:
  1. 履歴 jsonl からの開始時刻・直近の文脈トークン数(部下・疑似応答は除外)
  2. cwd → 履歴ディレクトリ名の変換
  3. config.yaml の daily_rotation の読み込み(未指定=無効 / 明示指定 / サンプル)
  4. 部下タスクの開始・終了の記録(task_started / task_notification / task_updated)
  5. POST /rotate の予約は、ターン終了・部下タスクなしを待って実行される
  6. 夕方以降の無操作で引き継ぎの注記 → 応答が終わったら切り替え
  7. 朝の保険と、切り替え済みの判定(営業日の夕方が境界)・見送りの条件
  8. rotate_session: state.json 退避 → 新規セッション → 開始指示、失敗時は旧セッションへ復帰
  9. HTTP の POST /rotate と /health(サーバーは起動せず FastAPI のテストクライアントで)

使い方:
    .venv/bin/python tests/test_rotation_unit.py
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from claude_agent_sdk import ResultMessage, SystemMessage

from core_bridge.config import (
    AppConfig,
    DailyRotationConfig,
    ManagerConfig,
    TtsWarmupConfig,
    load_config,
)
from core_bridge.manager import ManagerSession
from core_bridge.persona import CharacterPersona
from core_bridge.rotation import (
    last_context_tokens,
    project_history_dir,
    session_started_at,
)

REPO = Path(__file__).resolve().parents[1]
JST = ZoneInfo("Asia/Tokyo")
TIME_LINE_RE = re.compile(r"^\[現在時刻 \d{4}-\d{2}-\d{2} \d{2}:\d{2} JST\]$")


# ---- 履歴ファイルの読み取り(rotation.py) ------------------------------------


def _usage_line(ctx: int, *, sidechain: bool = False, model: str = "claude-model") -> str:
    return json.dumps(
        {
            "type": "assistant",
            "isSidechain": sidechain,
            "timestamp": "2026-09-30T00:00:00Z",
            "message": {
                "model": model,
                "usage": {
                    "input_tokens": 3,
                    "cache_read_input_tokens": ctx - 1003,
                    "cache_creation_input_tokens": 1000,
                    "output_tokens": 50,
                },
            },
        }
    )


def test_history_helpers(tmp: Path) -> None:
    path = tmp / "ctx.jsonl"
    # 最後のメイン応答は 400k。後ろに部下(sidechain)と疑似応答が続いても無視する
    path.write_text(
        "\n".join(
            [
                json.dumps({"type": "user", "timestamp": "2026-09-30T00:00:00Z"}),
                _usage_line(120_000),
                _usage_line(400_000),
                _usage_line(50_000, sidechain=True),
                _usage_line(10, model="<synthetic>"),
                json.dumps({"type": "user", "message": {"content": "x"}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert last_context_tokens(path) == 400_000, last_context_tokens(path)
    assert session_started_at(path) == datetime(2026, 9, 30, tzinfo=timezone.utc)

    # 先頭に timestamp が無くても、ファイルの作成日時へフォールバックする
    nots = tmp / "nots.jsonl"
    nots.write_text("not-json\n" + "y" * 100, encoding="utf-8")
    started = session_started_at(nots)
    assert started is not None
    assert datetime.now(timezone.utc) - started < timedelta(minutes=5), started
    assert last_context_tokens(nots) is None
    # 無いファイル
    assert last_context_tokens(tmp / "missing.jsonl") is None
    assert session_started_at(tmp / "missing.jsonl") is None
    print("[test] OK: 履歴から開始時刻・文脈トークン数を取る(部下・疑似応答は除外)")


def test_history_dir_munging(tmp: Path) -> None:
    cwd = tmp / "my.workspace"
    cwd.mkdir()
    p = project_history_dir(cwd, Path("/base"))
    expected = re.sub(r"[^A-Za-z0-9]", "-", str(cwd.resolve()))
    assert p == Path("/base/projects") / expected, p
    assert p.name.endswith("-my-workspace") and "/" not in p.name, p.name
    print("[test] OK: cwd → 履歴ディレクトリ名の変換")


def test_config_loading(tmp: Path) -> None:
    base = "server:\n  port: 8000\nmanager:\n  cwd: /tmp\n"
    p = tmp / "a.yaml"
    p.write_text(base, encoding="utf-8")
    dr = load_config(p).daily_rotation
    assert dr.enabled is False and dr.evening_start == "18:00" and dr.idle_minutes == 40.0, dr
    assert dr.business_days == [1, 2, 3, 4, 5] and dr.handoff_path == "notes/handoff.md", dr
    assert "{handoff_path}" in dr.handoff_note and "CLAUDE.md" in dr.startup_prompt, dr

    p = tmp / "b.yaml"
    p.write_text(
        base
        + "daily_rotation:\n"
        + "  enabled: true\n"
        + "  business_days: [1, 2, 3, 4, 5, 6]\n"
        + '  evening_start: "17:30"\n'
        + "  idle_minutes: 20\n"
        + "  min_context_tokens: 5\n"
        + '  handoff_path: "memo/handoff.md"\n'
        + '  startup_prompt: "はじめて"\n',
        encoding="utf-8",
    )
    dr = load_config(p).daily_rotation
    assert dr.enabled is True and dr.evening_start == "17:30" and dr.idle_minutes == 20.0, dr
    assert dr.business_days == [1, 2, 3, 4, 5, 6] and dr.min_context_tokens == 5, dr
    assert dr.handoff_path == "memo/handoff.md" and dr.startup_prompt == "はじめて", dr

    # 同梱の設定サンプルも読めること(既定は無効)
    dr = load_config(REPO / "config.example.yaml").daily_rotation
    assert dr.enabled is False and dr.handoff_path == "notes/handoff.md", dr
    print("[test] OK: daily_rotation 設定の読み込み")


# ---- ManagerSession の入れ替え ------------------------------------------------


class _FakeClient:
    """ClaudeSDKClient の代役(Claude Code を起動しない)。"""

    def __init__(self, options=None) -> None:
        self.options = options
        self.queries: list[str] = []
        self.disconnected = False

    async def query(self, text: str) -> None:
        self.queries.append(text)

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        self.disconnected = True

    def receive_messages(self):
        async def gen():
            # 何も届かないまま待ち続ける(受信ループを静かに走らせておく)
            await asyncio.Event().wait()
            yield  # pragma: no cover

        return gen()


def _make_session(*, inject_time: bool = False, cwd: str = "/tmp", **daily) -> ManagerSession:
    # state_path は必ず一時ディレクトリへ(手元の state.json を触らない)。
    # 送信本文を完全一致で見るため、既定では現在時刻の前置を切る
    config = AppConfig(
        manager=ManagerConfig(cwd=Path(cwd), inject_current_time=inject_time),
        tts_warmup=TtsWarmupConfig(enabled=False),
        daily_rotation=DailyRotationConfig(enabled=True, **daily),
        state_path=Path(tempfile.mkdtemp(prefix="rotation-unit-")) / "state.json",
    )
    persona = CharacterPersona(id="test", name="テスト", persona_text="テスト", raw={})
    session = ManagerSession(config, persona)
    session._client = _FakeClient()  # type: ignore[assignment]
    return session


def _stub_daily(session: ManagerSession, *, started, tokens=300_000, lag=0.5, idle=3600.0) -> dict:
    """入れ替えの判定材料(実ファイル)を差し替え、rotate_session を記録に置き換える。"""
    calls: dict = {"rotate": [], "started": started, "tokens": tokens, "lag": lag, "idle": idle}
    session._current_context_tokens = lambda: calls["tokens"]  # type: ignore[assignment]
    session._handoff_lag_hours = lambda: calls["lag"]  # type: ignore[assignment]
    session._transcript_idle_seconds = lambda: calls["idle"]  # type: ignore[assignment]
    session.session_started_at = lambda: calls["started"]  # type: ignore[assignment]

    async def fake_rotate(reason: str) -> bool:
        calls["rotate"].append(reason)
        return True

    session.rotate_session = fake_rotate  # type: ignore[assignment]
    return calls


def _turn_finished(session: ManagerSession) -> None:
    """ターンが終わって猶予も過ぎた状態にする。"""
    session._turn_active = False
    session._last_turn_end = 0.0


def _result(session_id: str = "sess-new") -> ResultMessage:
    return ResultMessage(
        subtype="success", duration_ms=0, duration_api_ms=0, is_error=False,
        num_turns=1, session_id=session_id,
    )


def _task(subtype: str, task_id: str, **data) -> SystemMessage:
    return SystemMessage(subtype=subtype, data={"task_id": task_id, **data})


def _jst(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=JST)


async def test_track_tasks() -> None:
    session = _make_session()
    session._save_session_id = lambda _sid: None  # type: ignore[assignment]
    await session._dispatch(_task("task_started", "t1", description="作業1"))
    await session._dispatch(_task("task_started", "t2", description="作業2"))
    await session._dispatch(_task("task_started", "t3", description="作業3"))
    assert session.running_task_count() == 3
    await session._dispatch(_task("task_notification", "t1", status="completed", summary="done"))
    # 途中経過の task_updated では外さない。終了状態なら外す
    await session._dispatch(_task("task_updated", "t2", patch={"status": "running"}))
    assert session.running_task_count() == 2
    await session._dispatch(_task("task_updated", "t2", patch={"status": "killed"}))
    assert session.running_task_count() == 1
    # 終了通知を取りこぼした古い記録は外す
    session._running_tasks["t3"] -= 7 * 3600
    assert session.running_task_count() == 0
    print("[test] OK: 部下タスクの開始・終了を記録する(古い記録は外す)")


async def test_rotate_request() -> None:
    """POST /rotate の予約は、ターン終了・部下タスクなしになってから実行される。"""
    session = _make_session()
    calls = _stub_daily(session, started=_jst(2026, 9, 30, 9, 0))
    now = _jst(2026, 9, 30, 20, 0)
    # マネージャーが curl を叩いている最中(ターン進行中)は切り替えない
    session._turn_active = True
    result = session.request_rotation("POST /rotate")
    assert result["accepted"] is True
    await session._daily_rotation_tick(now)
    assert calls["rotate"] == []
    # ターンが終わっても、部下タスクの実行中は待つ
    _turn_finished(session)
    session._track_task(_task("task_started", "t1", description="作業"))
    await session._daily_rotation_tick(now)
    assert calls["rotate"] == []
    session._track_task(_task("task_notification", "t1", status="completed"))
    await session._daily_rotation_tick(now)
    assert calls["rotate"] == ["POST /rotate"] and session._rotation_requested is None

    # daily_rotation が無効でも予約だけは実行する(夕方の無操作判定はしない)
    session = _make_session()
    session._config.daily_rotation.enabled = False
    calls = _stub_daily(session, started=_jst(2026, 9, 30, 9, 0), idle=7200.0)
    await session._daily_rotation_tick(now)
    assert calls["rotate"] == [] and session._client.queries == []  # type: ignore[attr-defined]
    session.request_rotation("POST /rotate")
    await session._daily_rotation_tick(now)
    assert calls["rotate"] == ["POST /rotate"]
    print("[test] OK: POST /rotate はターン終了・部下タスクなしを待って切り替える")


async def test_evening_idle_rotation() -> None:
    """夕方以降の無操作で引き継ぎを頼み、その応答が終わったら切り替える。"""
    session = _make_session(inject_time=True)
    session._save_session_id = lambda _sid: None  # type: ignore[assignment]
    calls = _stub_daily(session, started=_jst(2026, 9, 30, 9, 0), idle=50 * 60)
    client: _FakeClient = session._client  # type: ignore[assignment]
    # evening_start 前は無操作でも何もしない
    await session._daily_rotation_tick(_jst(2026, 9, 30, 17, 59))
    assert client.queries == []
    # 無操作が idle_minutes 未満なら何もしない
    calls["idle"] = 30 * 60
    await session._daily_rotation_tick(_jst(2026, 9, 30, 18, 30))
    assert client.queries == []
    # 40分以上 → 引き継ぎの注記を送り、切り替えを予約する
    calls["idle"] = 50 * 60
    await session._daily_rotation_tick(_jst(2026, 9, 30, 18, 50))
    assert len(client.queries) == 1, client.queries
    first, note = client.queries[0].split("\n", 1)
    assert TIME_LINE_RE.match(first), first  # 注記にも現在時刻が付く
    assert "notes/handoff.md" in note and "{handoff_path}" not in note, note
    assert session._rotation_requested == "evening-idle"
    # 引き継ぎの応答中は切り替えない・注記も二重に送らない
    await session._daily_rotation_tick(_jst(2026, 9, 30, 18, 51))
    assert calls["rotate"] == [] and len(client.queries) == 1
    # 応答が終わったら切り替える
    await session._dispatch(_result())
    _turn_finished(session)
    await session._daily_rotation_tick(_jst(2026, 9, 30, 18, 52))
    assert calls["rotate"] == ["evening-idle"], calls["rotate"]

    # ユーザーとの会話が進行中なら注記を送らない(割り込まない)
    session = _make_session()
    calls = _stub_daily(session, started=_jst(2026, 9, 30, 9, 0), idle=50 * 60)

    async def send(_: dict) -> None:
        pass

    await session.handle_user_utterance("まだいるよ", "req1", send)
    _turn_finished(session)
    assert await session.inject_note("注記") is False
    print("[test] OK: 夕方以降の無操作で引き継ぎ → 応答後に切り替え")


async def test_morning_fallback_and_boundaries() -> None:
    # 前日の夕方より前に始まったセッション → 翌朝、手すきになった時点で切り替える
    session = _make_session()
    calls = _stub_daily(session, started=_jst(2026, 9, 30, 9, 0), idle=12 * 3600)
    await session._daily_rotation_tick(_jst(2026, 10, 1, 8, 59))
    assert calls["rotate"] == ["morning-fallback"], calls["rotate"]
    # 会話中(ターン進行中)は待つ
    session = _make_session()
    calls = _stub_daily(session, started=_jst(2026, 9, 30, 9, 0))
    session._turn_active = True
    await session._daily_rotation_tick(_jst(2026, 10, 1, 9, 0))
    assert calls["rotate"] == []
    # 引き継ぎメモが最後の会話より古い → 見送り(理由を記録)
    session = _make_session()
    calls = _stub_daily(session, started=_jst(2026, 9, 30, 9, 0), lag=5.0)
    await session._daily_rotation_tick(_jst(2026, 10, 1, 8, 59))
    assert calls["rotate"] == [] and "handoff.md" in (session.last_rotation_skip or "")
    # 引き継ぎメモが無い → 見送り
    session = _make_session()
    calls = _stub_daily(session, started=_jst(2026, 9, 30, 9, 0), lag=None)
    await session._daily_rotation_tick(_jst(2026, 10, 1, 8, 59))
    assert calls["rotate"] == [] and session.last_rotation_skip
    # 朝の保険を切っていれば何もしない
    session = _make_session(morning_fallback=False)
    calls = _stub_daily(session, started=_jst(2026, 9, 30, 9, 0))
    await session._daily_rotation_tick(_jst(2026, 10, 1, 8, 59))
    assert calls["rotate"] == []
    # 前日の夕方以降に切り替え済み → 何もしない(再起動しても二重に切り替えない)
    session = _make_session()
    calls = _stub_daily(session, started=_jst(2026, 9, 30, 19, 30))
    await session._daily_rotation_tick(_jst(2026, 10, 1, 8, 59))
    assert calls["rotate"] == []
    # 金曜の夜に切り替えたセッション → 月曜の朝は切り替えない(境界は直近の営業日)
    session = _make_session()
    calls = _stub_daily(session, started=_jst(2026, 10, 2, 20, 0))
    await session._daily_rotation_tick(_jst(2026, 10, 5, 8, 59))
    assert calls["rotate"] == []
    # 木曜の夜から使っていて金曜の夕方に切り替えなかった → 月曜の朝に切り替える
    session = _make_session()
    calls = _stub_daily(session, started=_jst(2026, 10, 1, 19, 0))
    await session._daily_rotation_tick(_jst(2026, 10, 5, 8, 59))
    assert calls["rotate"] == ["morning-fallback"], calls["rotate"]
    # 文脈が小さい・休日・新規セッション(履歴なし)は何もしない
    for started, tokens, now in (
        (_jst(2026, 9, 30, 9, 0), 40_000, _jst(2026, 10, 1, 8, 59)),
        (_jst(2026, 9, 30, 9, 0), 300_000, _jst(2026, 10, 3, 10, 0)),
        (None, 300_000, _jst(2026, 10, 1, 8, 59)),
    ):
        session = _make_session()
        calls = _stub_daily(session, started=started, tokens=tokens)
        await session._daily_rotation_tick(now)
        assert calls["rotate"] == [], (started, tokens, now)
    print("[test] OK: 朝の保険・切り替え済みの判定(営業日の夕方が境界)・見送り条件")


async def test_handoff_lag(tmp: Path) -> None:
    """引き継ぎメモの古さ(manager.cwd 基準の相対パス)を履歴の mtime と比べる。"""
    import os
    import time

    cwd = tmp / "workspace"
    (cwd / "notes").mkdir(parents=True)
    session = _make_session(cwd=str(cwd))
    history = tmp / "history.jsonl"
    history.write_text("{}\n", encoding="utf-8")
    session._history_path = lambda: history  # type: ignore[assignment]
    # 引き継ぎメモが無い → None
    assert session._handoff_lag_hours() is None
    handoff = cwd / "notes" / "handoff.md"
    handoff.write_text("現況\n", encoding="utf-8")
    now = time.time()
    # 引き継ぎメモが会話より新しい → 0
    os.utime(history, (now - 600, now - 600))
    os.utime(handoff, (now, now))
    assert session._handoff_lag_hours() == 0.0
    # 会話のほうが 5 時間新しい → 5
    os.utime(handoff, (now - 600 - 5 * 3600, now - 600 - 5 * 3600))
    lag = session._handoff_lag_hours()
    assert lag is not None and abs(lag - 5.0) < 0.01, lag
    print("[test] OK: 引き継ぎメモの古さを会話の最終更新と比べる")


async def test_rotate_session() -> None:
    import core_bridge.manager as manager_mod

    created: list[_FakeClient] = []

    class _NewClient(_FakeClient):
        fail = False

        def __init__(self, options=None) -> None:
            super().__init__(options)
            created.append(self)

        async def connect(self) -> None:
            if _NewClient.fail and self.options.resume is None:
                raise RuntimeError("接続失敗(テスト)")

    original = manager_mod.ClaudeSDKClient
    manager_mod.ClaudeSDKClient = _NewClient  # type: ignore[assignment]
    try:
        session = _make_session(inject_time=True)
        old = session._client
        state = session._config.state_path
        state.write_text('{"session_id": "old-sid"}', encoding="utf-8")
        session.session_id = "old-sid"
        session._running_tasks["stale"] = 0.0
        session._reader_task = asyncio.create_task(session._reader_loop())

        assert await session.rotate_session(reason="test") is True
        # state.json は退避され、新規セッション(resume なし)で始まる
        assert not state.exists()
        assert list(state.parent.glob("state.json.bak-*")), list(state.parent.iterdir())
        assert old.disconnected is True  # type: ignore[attr-defined]
        assert created[-1].options.resume is None
        assert session.session_id is None and session._running_tasks == {}
        assert session.last_rotated_at is not None
        # 開始指示が(現在時刻を付けて)新しいセッションへ送られる
        assert len(created[-1].queries) == 1, created[-1].queries
        first, prompt = created[-1].queries[0].split("\n", 1)
        assert TIME_LINE_RE.match(first), first
        assert prompt == session._config.daily_rotation.startup_prompt, prompt
        assert session._reader_task is not None and not session._reader_task.done()
        session._reader_task.cancel()

        # 新規セッションの開始に失敗したら state.json を戻して旧セッションへ resume する
        _NewClient.fail = True
        session = _make_session()
        state = session._config.state_path
        state.write_text('{"session_id": "old-sid"}', encoding="utf-8")
        session.session_id = "old-sid"
        assert await session.rotate_session(reason="test") is False
        assert state.exists() and session.session_id == "old-sid"
        assert created[-1].options.resume == "old-sid" and session.resumed is True
        assert created[-1].queries == []  # 旧セッションには開始指示を送らない
        session._reader_task.cancel()  # type: ignore[union-attr]
    finally:
        manager_mod.ClaudeSDKClient = original  # type: ignore[assignment]
    print("[test] OK: rotate_session は退避 → 新規セッション → 開始指示、失敗時は旧セッションへ復帰")


def test_http_endpoints(tmp: Path) -> None:
    """POST /rotate と /health(サーバーは起動しない。lifespan も走らせない)。

    POST /rotate は判定ループを起動し、手すきならすぐ rotate_session を呼ぶ。
    Claude Code を起動しないよう、SDK クライアントと rotate_session を代役にする。
    """
    import time

    from fastapi.testclient import TestClient

    import core_bridge.manager as manager_mod
    from core_bridge.server import create_app

    rotated: list[str] = []

    async def fake_rotate(self, reason: str) -> bool:
        rotated.append(reason)
        return True

    original_client = manager_mod.ClaudeSDKClient
    original_rotate = ManagerSession.rotate_session
    manager_mod.ClaudeSDKClient = _FakeClient  # type: ignore[assignment]
    ManagerSession.rotate_session = fake_rotate  # type: ignore[assignment]
    try:
        for enabled in (False, True):
            rotated.clear()
            config = AppConfig(
                manager=ManagerConfig(cwd=tmp),
                tts_warmup=TtsWarmupConfig(enabled=False),
                daily_rotation=DailyRotationConfig(enabled=enabled, check_seconds=0.05),
                state_path=tmp / f"state-{enabled}.json",
            )
            config.character.dir = REPO / "examples" / "characters"
            app = create_app(config)
            client = TestClient(app)  # with を使わない=lifespan(manager.start)を走らせない
            health = client.get("/health").json()
            if enabled:
                assert health["daily_rotation"]["enabled"] is True, health
                assert health["daily_rotation"]["rotation_requested"] is None, health
            else:
                assert health["daily_rotation"] is None, health
            res = client.post("/rotate").json()
            assert res == {"accepted": True, "reason": "POST /rotate", "running_tasks": 0}, res
            # 手すきなので、判定ループがすぐ切り替える
            deadline = time.monotonic() + 3.0
            while not rotated and time.monotonic() < deadline:
                time.sleep(0.02)
            assert rotated == ["POST /rotate"], rotated
            if enabled:
                health = client.get("/health").json()
                assert health["daily_rotation"]["rotation_requested"] is None, health
            client.close()
    finally:
        manager_mod.ClaudeSDKClient = original_client  # type: ignore[assignment]
        ManagerSession.rotate_session = original_rotate  # type: ignore[assignment]
    print("[test] OK: POST /rotate で予約され、判定ループが切り替える(/health に状態)")


def main() -> None:
    with tempfile.TemporaryDirectory() as d:
        test_history_helpers(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_history_dir_munging(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_config_loading(Path(d))
    asyncio.run(test_track_tasks())
    asyncio.run(test_rotate_request())
    asyncio.run(test_evening_idle_rotation())
    asyncio.run(test_morning_fallback_and_boundaries())
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(test_handoff_lag(Path(d)))
    asyncio.run(test_rotate_session())
    with tempfile.TemporaryDirectory() as d:
        test_http_endpoints(Path(d))
    print()
    print("[test] === 全テスト成功 ===")


if __name__ == "__main__":
    main()
