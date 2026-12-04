"""現在時刻の前置(manager.inject_current_time)の単体テスト。

Claude Code には時計が無く、長い会話の後半で体感の時刻がずれることがあるため、
ブリッジがマネージャーへ送る本文の先頭行に「[現在時刻 YYYY-MM-DD HH:MM JST]」を
付ける。その付与関数と送信経路を、SDK クライアントの代役(フェイク)で検証する。

ほかのテスト(tests/test_roundtrip.py など)と違い、ai-companion-bridge の起動は
不要で、Claude Code も呼ばない(利用枠を使わない)。state_path は一時ディレクトリへ
向けるため、手元の state.json にも触れない。

検証内容:
  1. current_time_line / with_current_time の書式(UTC・他TZ からの変換、日付またぎ)
  2. ユーザー発話の先頭行に付く
  3. inject_current_time: false なら付かない
  4. current_time_timezone でタイムゾーンを変えられる
  5. config.yaml の読み込み(未指定=有効・Asia/Tokyo / 明示指定)

使い方:
    .venv/bin/python tests/test_current_time_unit.py
"""

from __future__ import annotations

import asyncio
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core_bridge.config import AppConfig, ManagerConfig, TtsWarmupConfig, load_config
from core_bridge.manager import ManagerSession, current_time_line, with_current_time
from core_bridge.persona import CharacterPersona

LINE_RE = re.compile(r"^\[現在時刻 (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) JST\]$")
JST = ZoneInfo("Asia/Tokyo")


class _FakeClient:
    """ClaudeSDKClient の代役(query を記録するだけ)。"""

    def __init__(self) -> None:
        self.queries: list[str] = []

    async def query(self, text: str) -> None:
        self.queries.append(text)


def _make_session(**manager_kwargs) -> ManagerSession:
    # state_path は必ず一時ディレクトリへ(手元の state.json を触らない)
    config = AppConfig(
        manager=ManagerConfig(**manager_kwargs),
        tts_warmup=TtsWarmupConfig(enabled=False),
        state_path=Path(tempfile.mkdtemp(prefix="current-time-unit-")) / "state.json",
    )
    persona = CharacterPersona(id="test", name="テスト", persona_text="テスト", raw={})
    session = ManagerSession(config, persona)
    session._client = _FakeClient()  # type: ignore[assignment]
    return session


async def _noop_send(_: dict) -> None:
    pass


def _assert_now_line(line: str) -> None:
    """時刻行の書式と、値が今の JST(前後2分)であることを確かめる。"""
    m = LINE_RE.match(line)
    assert m, line
    stamped = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=JST)
    now = datetime.now(JST)
    assert abs(now - stamped) < timedelta(minutes=2), (line, now)


def test_format() -> None:
    utc = datetime(2026, 10, 27, 12, 45, 59, tzinfo=timezone.utc)
    assert current_time_line(utc) == "[現在時刻 2026-10-27 21:45 JST]"
    # JST で日付をまたぐ(UTC 15:00 = JST 翌 0:00)
    assert current_time_line(datetime(2026, 10, 27, 15, 0, tzinfo=timezone.utc)) == (
        "[現在時刻 2026-10-28 00:00 JST]"
    )
    # 他のタイムゾーンの値も JST に直す
    ny = datetime(2026, 10, 27, 8, 45, tzinfo=ZoneInfo("America/New_York"))
    assert current_time_line(ny) == "[現在時刻 2026-10-27 21:45 JST]"
    # タイムゾーンを指定すると、その現地時刻と略称になる
    assert current_time_line(utc, "UTC") == "[現在時刻 2026-10-27 12:45 UTC]"
    assert with_current_time("こんにちは", utc) == "[現在時刻 2026-10-27 21:45 JST]\nこんにちは"
    _assert_now_line(current_time_line())
    print("[test] OK: 書式(JST 変換・日付またぎ・タイムゾーン指定)")


async def test_user_utterance() -> None:
    session = _make_session()
    client: _FakeClient = session._client  # type: ignore[assignment]
    await session.handle_user_utterance("こんにちは", "req1", _noop_send)
    first, rest = client.queries[-1].split("\n", 1)
    _assert_now_line(first)
    assert rest == "こんにちは", client.queries[-1]
    print("[test] OK: ユーザー発話の先頭行に付く")


async def test_disabled() -> None:
    session = _make_session(inject_current_time=False)
    client: _FakeClient = session._client  # type: ignore[assignment]
    await session.handle_user_utterance("こんにちは", "req1", _noop_send)
    assert client.queries == ["こんにちは"], client.queries
    print("[test] OK: inject_current_time: false なら付かない")


async def test_timezone_option() -> None:
    session = _make_session(current_time_timezone="UTC")
    client: _FakeClient = session._client  # type: ignore[assignment]
    await session.handle_user_utterance("hello", "req1", _noop_send)
    first = client.queries[-1].split("\n", 1)[0]
    assert re.match(r"^\[現在時刻 \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC\]$", first), first
    print("[test] OK: current_time_timezone で時刻行のタイムゾーンを変えられる")


def test_config_load() -> None:
    d = Path(tempfile.mkdtemp(prefix="current-time-config-"))
    default = d / "default.yaml"
    default.write_text("manager:\n  cwd: /tmp\n", encoding="utf-8")
    m = load_config(default).manager
    assert m.inject_current_time is True and m.current_time_timezone == "Asia/Tokyo", m
    custom = d / "custom.yaml"
    custom.write_text(
        "manager:\n  inject_current_time: false\n  current_time_timezone: UTC\n",
        encoding="utf-8",
    )
    m = load_config(custom).manager
    assert m.inject_current_time is False and m.current_time_timezone == "UTC", m
    # タイムゾーン名の書き間違いは、発話のたびでなく読み込み時にエラーにする
    bad = d / "bad.yaml"
    bad.write_text('manager:\n  current_time_timezone: "Asia/Tokio"\n', encoding="utf-8")
    try:
        load_config(bad)
    except ValueError as e:
        assert "current_time_timezone" in str(e), e
    else:
        raise AssertionError("不正なタイムゾーン名が通った")
    # 同梱の設定サンプルも読めること
    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    m = load_config(example).manager
    assert m.inject_current_time is True and m.current_time_timezone == "Asia/Tokyo", m
    print("[test] OK: config の読み込み(未指定=有効・Asia/Tokyo / 明示指定 / サンプル)")


def main() -> None:
    test_format()
    asyncio.run(test_user_utterance())
    asyncio.run(test_disabled())
    asyncio.run(test_timezone_option())
    test_config_load()
    print()
    print("[test] === 全テスト成功 ===")


if __name__ == "__main__":
    main()
