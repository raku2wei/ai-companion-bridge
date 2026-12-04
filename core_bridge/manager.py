"""タスクマネージャー(Claude Code)常駐セッション。

Claude Agent SDK の ClaudeSDKClient(ストリーミング入力)で1セッションを維持する。
`claude -p` の使い捨て実行ではなく常駐接続のため、マネージャーが起動した
バックグラウンドの部下エージェントがプロセス終了で道連れになることはない。

応答の受信は receive_response() ではなく receive_messages() を常駐タスクで
回し続ける方式にしている。理由:
  - ユーザー発話への応答だけでなく、部下タスク完了通知
    (TaskNotificationMessage)を受けてマネージャーが自発的に発話した
    AssistantMessage も同じストリームに流れてくるため。
  - これにより「部下タスク完了 → マネージャーが一言報告 → アバターが喋る」
    という自発発話が追加の仕掛けなしで実現できる。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    SystemMessage,
    TextBlock,
)

from . import protocol
from .config import AppConfig
from .emotion import parse_emotion_segments
from .persona import CharacterPersona
from .rotation import last_context_tokens, project_history_dir, session_started_at
from .tts_warmup import TtsWarmup

logger = logging.getLogger(__name__)

# AITuberKit へイベント(dict)を送る関数。server.py が接続中クライアントへの
# ブロードキャスト関数を渡してくる。
SendFn = Callable[[dict[str, Any]], Awaitable[None]]

# claude.ai コネクタ名 → MCPサーバーURL の対応表(get_mcp_status で実測)。
# config.yaml の manager.mcp_allow に書かれた名前を allowedMcpServers の
# serverUrl パターンへ変換するのに使う。末尾に "*" を付けてパス差異を吸収する。
CLAUDE_AI_CONNECTOR_URLS: dict[str, str] = {
    "Slack": "https://mcp.slack.com/",
    "Gmail": "https://gmailmcp.googleapis.com/",
    "Google Calendar": "https://calendarmcp.googleapis.com/",
    "Google Drive": "https://drivemcp.googleapis.com/",
    "Notion": "https://mcp.notion.com/",
    "Linear": "https://mcp.linear.app/",
    "Asana": "https://mcp.asana.com/",
    "Atlassian": "https://mcp.atlassian.com/",
    "Box": "https://mcp.box.com/",
    "Canva": "https://mcp.canva.com/",
    "Figma": "https://mcp.figma.com/",
    "HubSpot": "https://mcp.hubspot.com/",
    "Intercom": "https://mcp.intercom.com/",
    "freee": "https://mcp.freee.co.jp/",
    "monday.com": "https://mcp.monday.com/",
}

# speech.done 待ちタイムアウトの係数(デッドロック防止)。
# manager.pacing: true の場合のみ使われる。
PACING_BASE_TIMEOUT_SEC = 5.0
PACING_PER_CHAR_SEC = 0.15
PACING_MAX_TIMEOUT_SEC = 60.0

# 入れ替え: ターン完了(ResultMessage)からこの秒数は切り替えない
# (CLI が待ち行列の次のターンを続けて始めることがあるため)
ROTATION_TURN_GRACE_SEC = 5.0
# 部下タスクの開始通知からこの秒数を過ぎたものは、終了通知を取りこぼしたとみなして
# 「作業中」の判定から外す(切り替えが永久に止まらないようにするため)
RUNNING_TASK_STALE_SEC = 6 * 3600.0
# 部下タスクの終了を表す状態(task_updated の patch.status)
TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "stopped", "killed"})
# 「ターン進行中」のまま SDK から何も届かずにこの秒数が過ぎたら、ResultMessage の
# 取りこぼしなどで進行中の印が残ったとみなす(入れ替えが永久に止まらないようにするため)
TURN_STALE_SEC = 30 * 60.0
# 受信したときに「ターン進行中」とみなすメッセージの型(名前で見る。SDK の版で
# 型の有無が違うため)。RateLimitEvent などターンの外でも届きうるものは含めない
_TURN_MESSAGE_TYPES = frozenset({"AssistantMessage", "UserMessage", "StreamEvent"})
# 切り替えの最中に届いた発話へ返す文言
ROTATING_MESSAGE = "セッションを切り替え中です。少し待ってから、もう一度話しかけてください。"


def current_time_line(now: datetime | None = None, tz: str = "Asia/Tokyo") -> str:
    """マネージャーへ添える現在時刻の1行(例: [現在時刻 2026-10-27 21:45 JST])。

    now は aware な datetime(タイムゾーン付き)を想定し、tz へ変換して分まで
    出す。None なら現在時刻。末尾はタイムゾーンの略称(Asia/Tokyo なら JST)。
    """
    current = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(tz))
    return f"[現在時刻 {current:%Y-%m-%d %H:%M} {current:%Z}]"


def with_current_time(
    text: str, now: datetime | None = None, tz: str = "Asia/Tokyo"
) -> str:
    """本文の先頭行に現在時刻の1行を付ける。"""
    return f"{current_time_line(now, tz)}\n{text}"


@dataclass
class _PendingRequest:
    """処理中のユーザー発話リクエスト(AITuberKit の requestId 単位)。"""

    request_id: str
    send: SendFn
    # 発話送信時刻(応答レイテンシ計測用)
    created_at: float = field(default_factory=time.monotonic)
    # chat.start 送信済みか(最初の delta の直前に送る)
    started: bool = False
    # 送信済み delta 数
    delta_count: int = 0


@dataclass
class _SendJob:
    """送信キュー(FIFO)の1ジョブ。kind: "delta" | "done"。"""

    kind: str
    request: _PendingRequest
    text: str = ""
    emotion: str = "neutral"


class ManagerSession:
    """Claude Code マネージャーの常駐セッション。"""

    def __init__(self, config: AppConfig, persona: CharacterPersona) -> None:
        self._config = config
        self._persona = persona
        self._client: ClaudeSDKClient | None = None
        self._reader_task: asyncio.Task | None = None
        self._sender_task: asyncio.Task | None = None
        # ユーザー発話は送信順に処理される前提で FIFO 管理する
        self._pending: deque[_PendingRequest] = deque()
        # AITuberKit への送信ジョブキュー(FIFO)。単一の sender タスクが
        # 消費するため、複数ターンが重なっても送信順序は崩れない
        self._send_queue: asyncio.Queue[_SendJob] = asyncio.Queue()
        # ペーシング: 直前に送った delta の再生完了(character.speech.done)待ち。
        # config.manager.pacing: false(デフォルト)の場合は使われない
        self._speech_done = asyncio.Event()
        self._awaiting_speech = False
        self._awaiting_text_len = 0
        # AivisSpeech ウォームアップ(起動時+アイドル明けの発話前)
        voice_raw = persona.raw.get("voice") or {}
        speaker = voice_raw.get("speaker")
        self._tts_warmup = TtsWarmup(
            config.tts_warmup, speaker if isinstance(speaker, int) else None
        )
        # 接続中クライアントの有無(server.py が設定)。未接続時はペーシングしない
        self.has_clients: Callable[[], bool] = lambda: False
        # 自発発話(pending なしで届いた応答)の送り先。server.py が設定する
        self.broadcast: SendFn | None = None
        self._spontaneous: _PendingRequest | None = None
        # 現在のセッションID(system init / ResultMessage から捕捉)と、
        # 前回セッションからの復元(resume)に成功したかどうか
        self.session_id: str | None = None
        self.resumed: bool = False
        # ターン進行中か(送信〜ResultMessage)と、最後にターンが終わった時刻
        self._turn_active: bool = False
        self._last_turn_end: float = 0.0
        # SDK から最後に何か受信した時刻(進行中の印が残ったときの上限判定用)
        self._last_message_at: float = 0.0
        # 入れ替えの最中か(この間に届いた発話は受け付けない)
        self._rotating: bool = False
        # 自動の入れ替え(夕方・朝)に失敗した夕方の境界(ISO 文字列)。
        # 同じ境界の間は自動ではやり直さない(失敗を毎分繰り返さないため)
        self._rotation_failed_boundary: str | None = None
        # 実行中の部下タスク(task_id → 開始通知を受けた monotonic 時刻)。
        # 入れ替えは CLI プロセスを切り替えるため、部下が走っている間は待つ
        # (プロセスごと部下が止まってしまう)
        self._running_tasks: dict[str, float] = {}
        # 毎晩の入れ替え(daily_rotation)の常駐タスクと状態
        self._daily_task: asyncio.Task | None = None
        # 予約された入れ替え(POST /rotate・夕方の引き継ぎ後)の理由
        self._rotation_requested: str | None = None
        # 夕方の引き継ぎ注記を送った夕方(evening_start の ISO 文字列。1夕方1回)
        self.handoff_requested_at: str | None = None
        self.last_rotated_at: str | None = None
        self.last_rotation_skip: str | None = None

    # ---- ライフサイクル -------------------------------------------------

    def _build_mcp_settings(self) -> str | None:
        """mcp_allow(許可リスト)を Claude Code の allowedMcpServers 設定へ変換する。

        allowedMcpServers はリストにないMCPサーバーを全スコープでブロックする
        設定で、claude.ai アカウント連携のコネクタ(claudeai-proxy)にも効く。
        ブロックされたコネクタはフェッチ自体が行われず、ツール定義がプロンプトに
        載らない。None(config.yaml で null)なら従来どおり無制限。
        """
        allow = self._config.manager.mcp_allow
        if allow is None:
            return None
        entries: list[dict[str, Any]] = []
        for name in allow:
            if name in CLAUDE_AI_CONNECTOR_URLS:
                # 既知の claude.ai コネクタ名 → URLパターンで許可
                entries.append({"serverUrl": CLAUDE_AI_CONNECTOR_URLS[name] + "*"})
            elif "://" in name:
                # URLパターンをそのまま指定(ワイルドカード可)
                entries.append({"serverUrl": name})
            else:
                # ローカル/プロジェクト定義のMCPサーバー名
                entries.append({"serverName": name})
        return json.dumps({"allowedMcpServers": entries}, ensure_ascii=False)

    def _build_options(self, resume: str | None) -> ClaudeAgentOptions:
        thinking = None
        if self._config.manager.thinking:
            # "adaptive"(モデルが必要時のみ思考)/ "disabled"(思考なし)
            thinking = {"type": self._config.manager.thinking}
        return ClaudeAgentOptions(
            cwd=str(self._config.manager.cwd),
            permission_mode=self._config.manager.permission_mode,  # type: ignore[arg-type]
            model=self._config.manager.model,
            add_dirs=list(self._config.manager.add_dirs),
            # 前回セッションのIDを渡すと会話履歴を復元して続きから始める
            resume=resume,
            # cwd の CLAUDE.md(マネージャー役割定義)と設定を読み込ませる。
            # "local" を含めないと .claude/settings.local.json(権限許可)が
            # 読み込まれないことに注意。
            setting_sources=["user", "project", "local"],
            # Claude Code 標準プロンプトにキャラ口調指示を追記
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": self._persona.build_append_prompt(),
            },
            # アダプティブ思考(config.yaml の manager.thinking)。
            # 一言応答では思考を省き、応答レイテンシを短縮する
            thinking=thinking,  # type: ignore[arg-type]
            # MCP許可リスト(config.yaml の manager.mcp_allow)。
            # claude.ai コネクタの自動注入を許可したものだけに絞る
            settings=self._build_mcp_settings(),
        )

    async def start(self) -> None:
        resume_id: str | None = None
        if self._config.manager.resume:
            resume_id = self._load_saved_session_id()

        if resume_id:
            try:
                client = ClaudeSDKClient(options=self._build_options(resume_id))
                await client.connect()
                self._client = client
                self.resumed = True
                logger.info(
                    "前回セッションを復元しました: resume=%s", resume_id
                )
            except Exception:
                logger.warning(
                    "セッション復元に失敗したため新規セッションで起動します"
                    " (resume=%s)",
                    resume_id,
                    exc_info=True,
                )
        if self._client is None:
            self._client = ClaudeSDKClient(options=self._build_options(None))
            await self._client.connect()
            self.resumed = False

        self._reader_task = asyncio.create_task(self._reader_loop())
        self._sender_task = asyncio.create_task(self._sender_loop())
        # 毎晩の入れ替え(夕方の引き継ぎ注記+切り替え、朝の保険)
        if self._config.daily_rotation.enabled:
            self._daily_task = asyncio.create_task(self._daily_rotation_loop())
        # 起動直後に AivisSpeech を温めておく(失敗しても起動は継続)
        self._tts_warmup.schedule(force=True)
        logger.info(
            "マネージャーセッション開始: cwd=%s persona=%s(%s) resumed=%s",
            self._config.manager.cwd,
            self._persona.name,
            self._persona.id,
            self.resumed,
        )

    # ---- セッションIDの永続化(state.json) --------------------------------

    def _load_saved_session_id(self) -> str | None:
        path = self._config.state_path
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except Exception:
            logger.warning("state.json の読み込みに失敗しました: %s", path, exc_info=True)
            return None
        session_id = raw.get("session_id")
        return session_id if isinstance(session_id, str) and session_id else None

    def _save_session_id(self, session_id: str) -> None:
        path = self._config.state_path
        try:
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "session_id": session_id,
                        "saved_at": datetime.now(timezone.utc).isoformat(),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            tmp.replace(path)
        except Exception:
            logger.warning("state.json の保存に失敗しました: %s", path, exc_info=True)

    def _capture_session_id(self, session_id: str | None, *, persist: bool) -> None:
        if not session_id:
            return
        if session_id != self.session_id:
            self.session_id = session_id
            logger.info("セッションIDを捕捉: %s", session_id)
        if persist:
            self._save_session_id(session_id)

    # ---- 毎晩のセッションの入れ替え(daily_rotation) ------------------------
    #
    # 切り替えのきっかけは3つ。
    #   1. 退勤の挨拶: マネージャーが引き継ぎメモを更新して POST /rotate
    #      → ターン終了・部下タスクなしを待って切り替え(ほかの条件は見ない)
    #   2. 夕方以降の無操作: evening_start 以降に idle_minutes 無操作なら引き継ぎ注記
    #      → その応答が終わったら切り替え
    #   3. 朝の保険: 夜に切り替わらなかった日は、翌営業日以降に idle_minutes 無操作に
    #      なった時点で切り替える(引き継ぎメモが最後の会話より古ければ見送り)
    # 2 と 3 は「今のセッションが直近の営業日の夕方より前に始まっている」ときだけ動く
    # (日付の記録を持たないので、再起動しても二重には動かない)。

    def _track_task(self, message: Any) -> None:
        """部下タスクの開始・終了を記録する(入れ替えを待つかどうかの判定用)。

        SDK の版によって TaskStartedMessage などの型の有無や継承関係が違うため、
        型ではなく subtype と data(無ければ同名の属性)で見る。
        """
        subtype = getattr(message, "subtype", None)
        if subtype not in ("task_started", "task_notification", "task_updated"):
            return
        data = getattr(message, "data", None)
        data = data if isinstance(data, dict) else {}

        def field_of(name: str) -> Any:
            value = data.get(name)
            return value if value is not None else getattr(message, name, None)

        task_id = field_of("task_id")
        if not isinstance(task_id, str) or not task_id:
            return
        if subtype == "task_started":
            self._running_tasks[task_id] = time.monotonic()
            logger.info("部下タスク開始: id=%s %s", task_id, field_of("description"))
        elif subtype == "task_notification":
            # 部下タスクの完了通知。CLI がこの通知をマネージャー本人にも渡し、
            # マネージャーの自発応答(AssistantMessage)が続けて流れてくる
            self._running_tasks.pop(task_id, None)
            logger.info(
                "部下タスク通知: id=%s status=%s summary=%s",
                task_id,
                field_of("status"),
                field_of("summary"),
            )
        else:  # task_updated
            # 終了が task_updated だけで届くこともある(TaskStop など)
            patch = field_of("patch")
            if isinstance(patch, dict) and patch.get("status") in TERMINAL_TASK_STATUSES:
                self._running_tasks.pop(task_id, None)

    def running_task_count(self) -> int:
        """実行中とみなす部下タスクの数(古すぎる記録は取りこぼしとして除外)。"""
        now = time.monotonic()
        for task_id, started in list(self._running_tasks.items()):
            if now - started > RUNNING_TASK_STALE_SEC:
                logger.warning(
                    "部下タスク %s の終了通知が %.0f 時間届かないため実行中の判定から外します",
                    task_id,
                    RUNNING_TASK_STALE_SEC / 3600,
                )
                del self._running_tasks[task_id]
        return len(self._running_tasks)

    def _history_path(self) -> Path | None:
        """今のセッションの履歴 jsonl(無ければ None)。"""
        # 起動直後は最初のターンまで session_id が捕捉されないため、
        # state.json に保存された ID(resume 先)で補う
        session_id = self.session_id or self._load_saved_session_id()
        if not session_id:
            return None
        path = project_history_dir(self._config.manager.cwd) / f"{session_id}.jsonl"
        return path if path.exists() else None

    def _current_context_tokens(self) -> int | None:
        path = self._history_path()
        return last_context_tokens(path) if path is not None else None

    def session_started_at(self) -> datetime | None:
        """今のセッションの開始時刻(履歴が無ければ None)。"""
        path = self._history_path()
        return session_started_at(path) if path is not None else None

    def _transcript_idle_seconds(self) -> float | None:
        """履歴 jsonl が最後に更新されてからの経過秒(取れなければ None)。

        Claude Code はターンの進行にあわせて履歴へ追記するため、ユーザーとの
        会話・自発発話・部下の完了報告のどれがあっても mtime が動く。
        """
        path = self._history_path()
        if path is None:
            return None
        try:
            return max(time.time() - path.stat().st_mtime, 0.0)
        except OSError:
            return None

    def _handoff_path(self) -> Path:
        path = Path(self._config.daily_rotation.handoff_path).expanduser()
        return path if path.is_absolute() else Path(self._config.manager.cwd) / path

    def _handoff_lag_hours(self) -> float | None:
        """会話履歴の最終更新から見て、引き継ぎメモの更新がどれだけ古いか(時間)。

        引き継ぎメモが会話より新しければ 0。どちらかが取れなければ None。
        """
        idle = self._transcript_idle_seconds()
        try:
            handoff_mtime = self._handoff_path().stat().st_mtime
        except OSError:
            return None
        if idle is None:
            return None
        transcript_mtime = time.time() - idle
        return max(transcript_mtime - handoff_mtime, 0.0) / 3600.0

    def _is_idle_for_rotation(self) -> bool:
        """ターンが終わっていて、切り替えてよい状態か(部下タスクは別途見る)。"""
        if self._rotating or self._pending or self._spontaneous is not None:
            return False
        if self._turn_active:
            if time.monotonic() - self._last_message_at < TURN_STALE_SEC:
                return False
            # ResultMessage の取りこぼし・CLI の停止などで進行中の印が残った
            logger.warning(
                "SDK から %.0f 分受信が無いため、ターン進行中の印を外します",
                TURN_STALE_SEC / 60,
            )
            self._turn_active = False
        # 応答完了直後に CLI が待ち行列の次のターンを始めることがあるため少し待つ
        return time.monotonic() - self._last_turn_end >= ROTATION_TURN_GRACE_SEC

    def _evening_boundary(self, now: datetime) -> datetime:
        """直近の営業日の evening_start(now 以前で最も新しいもの)。"""
        cfg = self._config.daily_rotation
        start = dtime.fromisoformat(cfg.evening_start)
        day = now.date()
        for _ in range(8):
            candidate = datetime.combine(day, start, now.tzinfo)
            if candidate <= now and candidate.isoweekday() in cfg.business_days:
                return candidate
            day -= timedelta(days=1)
        return datetime.combine(now.date(), start, now.tzinfo) - timedelta(days=7)

    def _needs_rotation(self, now: datetime) -> bool:
        """今のセッションが直近の営業日の夕方より前に始まっているか。"""
        started = self.session_started_at()
        if started is None:
            # 新規セッションで履歴がまだない=切り替えたばかり
            return False
        return started < self._evening_boundary(now)

    def request_rotation(self, reason: str) -> dict[str, Any]:
        """入れ替えを予約する(POST /rotate)。実行はターン終了後。

        マネージャー自身が Bash で POST /rotate を叩く場合、すぐ切り替えると
        その Bash を実行中の CLI を落とすことになり、応答が途中で消える。
        そこで予約だけして、ターンが終わり手すきになってから切り替える。
        """
        self._rotation_requested = reason
        running = self.running_task_count()
        logger.info(
            "セッションの入れ替えを予約しました (reason=%s, 部下タスク実行中=%d)",
            reason,
            running,
        )
        return {"accepted": True, "reason": reason, "running_tasks": running}

    def rotation_status(self) -> dict[str, Any]:
        """/health に載せる入れ替えの状態。"""
        started = self.session_started_at()
        return {
            "enabled": self._config.daily_rotation.enabled,
            # 今のセッションの開始時刻(直近の営業日の evening_start より前なら切り替え対象)
            "session_started_at": started.isoformat() if started else None,
            "rotation_requested": self._rotation_requested,
            "handoff_requested_at": self.handoff_requested_at,
            "last_rotated_at": self.last_rotated_at,
            "last_skip": self.last_rotation_skip,
            "running_tasks": self.running_task_count(),
        }

    async def _daily_rotation_tick(self, now: datetime) -> None:
        """入れ替えの1回分の判定(now は daily_rotation.timezone の現地時刻)。"""
        cfg = self._config.daily_rotation

        # 1. 予約済み(POST /rotate・夕方の引き継ぎ後)→ 手すきになったら切り替える
        if self._rotation_requested is not None:
            if self.running_task_count() or not self._is_idle_for_rotation():
                return
            reason = self._rotation_requested
            self._rotation_requested = None
            if not await self.rotate_session(reason=reason):
                self.last_rotation_skip = f"{now:%Y-%m-%d %H:%M}: 切り替え失敗({reason})"
                if reason == "evening-idle":
                    self._rotation_failed_boundary = self._evening_boundary(now).isoformat()
            return

        if not cfg.enabled:
            # 無効時は予約(POST /rotate)の実行だけを担う
            return
        if now.isoweekday() not in cfg.business_days or not self._needs_rotation(now):
            return
        if self._rotation_failed_boundary == self._evening_boundary(now).isoformat():
            # この夕方の境界で一度失敗している。次の境界まで自動ではやり直さない
            # (POST /rotate による手動の予約は受け付ける)
            return
        tokens = self._current_context_tokens()
        if tokens is not None and tokens < cfg.min_context_tokens:
            return
        if self.running_task_count() or not self._is_idle_for_rotation():
            return
        idle = self._transcript_idle_seconds()
        if idle is None:
            return
        evening = datetime.combine(
            now.date(), dtime.fromisoformat(cfg.evening_start), now.tzinfo
        )

        # 2. 夕方以降の無操作 → 引き継ぎを頼み、その応答が終わったら切り替える
        if now >= evening:
            if (
                idle >= cfg.idle_minutes * 60
                and self.handoff_requested_at != evening.isoformat()
            ):
                note = cfg.handoff_note.replace("{handoff_path}", cfg.handoff_path)
                if await self.inject_note(note):
                    self.handoff_requested_at = evening.isoformat()
                    self._rotation_requested = "evening-idle"
                    logger.info(
                        "夕方以降 %.0f 分無操作のため引き継ぎ注記を送りました(応答後に切り替え)",
                        idle / 60,
                    )
            return

        # 3. 朝の保険: 夜に切り替わらなかった → しばらく無操作で、引き継ぎが新しければ
        #    切り替える。無操作を条件にしないと、日付をまたいだ深夜や昼間の会話の
        #    合間(ターン終了から数秒)でも切り替わってしまう
        if not cfg.morning_fallback or idle < cfg.idle_minutes * 60:
            return
        lag = self._handoff_lag_hours()
        if lag is None or lag > cfg.handoff_max_lag_hours:
            lag_text = f"{lag:.1f}" if lag is not None else "?"
            skip = (
                f"{now:%Y-%m-%d}: 朝の切り替えを見送り"
                f"({cfg.handoff_path} が最後の会話より {lag_text} 時間古いか、見つからない)"
            )
            if self.last_rotation_skip != skip:
                self.last_rotation_skip = skip
                logger.warning("%s", skip)
            return
        if not await self.rotate_session(reason="morning-fallback"):
            self._rotation_failed_boundary = self._evening_boundary(now).isoformat()
            self.last_rotation_skip = (
                f"{now:%Y-%m-%d %H:%M}: 切り替え失敗(morning-fallback)。"
                "次の夕方の境界まで自動ではやり直さない"
            )

    def ensure_rotation_worker(self) -> None:
        """予約を実行する判定ループが動いていなければ起動する(daily_rotation 無効時用)。"""
        if self._daily_task is None or self._daily_task.done():
            self._daily_task = asyncio.create_task(self._daily_rotation_loop())

    async def _daily_rotation_loop(self) -> None:
        cfg = self._config.daily_rotation
        tz = ZoneInfo(cfg.timezone)
        try:
            while True:
                try:
                    await self._daily_rotation_tick(datetime.now(tz))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("入れ替えの判定中にエラー(処理は継続)")
                await asyncio.sleep(cfg.check_seconds)
        except asyncio.CancelledError:
            return

    def _backup_state_file(self) -> Path | None:
        """state.json を state.json.bak-YYYYMMDD-HHMMSS へ退避する。"""
        path = self._config.state_path
        if not path.exists():
            return None
        backup = path.with_name(
            f"{path.name}.bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        )
        path.replace(backup)
        return backup

    async def rotate_session(self, reason: str) -> bool:
        """プロセスを落とさずに新しいマネージャーセッションへ切り替える。

        受信ループ停止 → 旧クライアント切断 → state.json を退避 → 新規セッション
        → daily_rotation.startup_prompt を送ってセッション開始時の手順を実行させる。
        新しいセッションの開始に失敗したら、state.json を戻して旧セッションへ
        resume で戻る。AITuberKit との接続は切れない。
        切り替えの最中に届いた発話には「切り替え中」のエラーを返す
        (旧セッションへ送って応答が消える・新しいセッションの返事と取り違える、を防ぐ)。
        """
        # await より前に立てる(判定を通ってから切り替え始めるまでの隙間を作らない)
        self._rotating = True
        try:
            return await self._rotate_session(reason)
        finally:
            self._rotating = False

    async def _rotate_session(self, reason: str) -> bool:
        old_client = self._client
        old_session_id = self.session_id or self._load_saved_session_id()
        logger.warning(
            "セッションの入れ替えを開始します (reason=%s, 旧session_id=%s, 文脈=%s)",
            reason,
            old_session_id,
            self._current_context_tokens(),
        )
        if self._reader_task:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None
        self._client = None
        if old_client is not None:
            try:
                await old_client.disconnect()
            except Exception:
                logger.warning("旧クライアントの切断に失敗しました", exc_info=True)
        backup = self._backup_state_file()

        # 新しいセッションの状態へリセット
        self._running_tasks.clear()
        self.session_id = None

        try:
            client = ClaudeSDKClient(options=self._build_options(None))
            await client.connect()
        except Exception:
            logger.exception("新しいセッションの開始に失敗したため旧セッションへ戻します")
            if backup is not None:
                backup.replace(self._config.state_path)
            self.session_id = old_session_id
            try:
                client = ClaudeSDKClient(options=self._build_options(old_session_id))
                await client.connect()
            except Exception:
                logger.error(
                    "旧セッションへの復帰にも失敗しました。ai-companion-bridge の再起動が必要です",
                    exc_info=True,
                )
                return False
            self._client = client
            self.resumed = old_session_id is not None
            self._reader_task = asyncio.create_task(self._reader_loop())
            return False
        self._client = client
        self.resumed = False
        self._turn_active = False
        self.last_rotated_at = datetime.now(timezone.utc).isoformat()
        self._reader_task = asyncio.create_task(self._reader_loop())
        logger.warning(
            "新しいセッションへ切り替えました (旧session_id=%s, 退避=%s)",
            old_session_id,
            backup,
        )
        prompt = self._config.daily_rotation.startup_prompt
        if prompt:
            try:
                await self._query(client, prompt)
                self._turn_active = True
            except Exception:
                logger.exception("新しいセッションへの開始指示の送信に失敗しました")
        return True

    async def stop(self) -> None:
        if self._daily_task:
            self._daily_task.cancel()
            self._daily_task = None
        if self._reader_task:
            self._reader_task.cancel()
            self._reader_task = None
        if self._sender_task:
            self._sender_task.cancel()
            self._sender_task = None
        if self._client:
            await self._client.disconnect()
            self._client = None

    # ---- マネージャーへの送信(共通の出口) -------------------------------

    async def _query(self, client: Any, text: str) -> None:
        """マネージャーへ本文を送る唯一の出口。

        manager.inject_current_time が有効なら、送信の直前に
        「[現在時刻 YYYY-MM-DD HH:MM JST]」を先頭行に付ける。
        マネージャーへ送る経路を増やすときは、必ずここを通すこと。
        """
        if self._config.manager.inject_current_time:
            text = with_current_time(
                text, tz=self._config.manager.current_time_timezone
            )
        await client.query(text)
        # 送った時点からターンが始まる(進行中の印が残ったときの上限判定の起点)
        self._last_message_at = time.monotonic()

    # ---- ユーザー発話 ---------------------------------------------------

    async def handle_user_utterance(
        self, text: str, request_id: str, send: SendFn
    ) -> None:
        """AITuberKit から届いたユーザー発話をマネージャーへ渡す。"""
        if self._rotating:
            await send(protocol.chat_error("core", request_id, ROTATING_MESSAGE))
            return
        if self._client is None:
            await send(protocol.chat_error("core", request_id, "マネージャー未起動"))
            return
        if self._rotation_requested == "evening-idle":
            # 夕方の引き継ぎ注記のあとにユーザーが戻ってきた。切り替えは取り消す
            # (引き継ぎメモは更新済みなので、次は朝の保険が判定する)
            self._rotation_requested = None
            logger.info("夕方の引き継ぎ後にユーザーの発話があったため、切り替えの予約を取り消しました")
        # マネージャーが考えている間に AivisSpeech を温める(アイドル明けのみ)
        self._tts_warmup.schedule()
        self._pending.append(_PendingRequest(request_id=request_id, send=send))
        await self._query(self._client, text)
        self._turn_active = True
        logger.info("ユーザー発話をマネージャーへ送信: %r (requestId=%s)", text, request_id)

    # ---- ユーザー発話を介さない注記(引き継ぎの依頼など) -------------------

    async def inject_note(self, text: str) -> bool:
        """ユーザー発話を介さずにマネージャーへ注記を送る。

        _PendingRequest を作らずに送るだけなので、返ってきた応答は
        部下タスクの完了報告と同じ自発発話の経路で読み上げられる。

        戻り値 False は「今は送らなかった(呼び出し側で持ち越して)」の意味:
          - マネージャー未接続
          - 自発発話が無効(config の spontaneous.enabled: false)
          - ユーザーとの会話が進行中(応答に割り込まないため)
        """
        if self._client is None or self._rotating:
            logger.warning("注記の送信を要求されましたがマネージャー未接続(または切り替え中)です")
            return False
        if not self._config.spontaneous_enabled:
            logger.info("自発発話が無効なため注記を送りません")
            return False
        if self._pending:
            logger.info(
                "ユーザーとの会話が進行中のため注記の送信を見送ります(%d件処理中)",
                len(self._pending),
            )
            return False
        try:
            await self._query(self._client, text)
        except Exception:
            logger.exception("注記の送信に失敗しました")
            return False
        self._turn_active = True
        logger.info("注記を送りました(%d文字, 先頭: %r)", len(text), text[:40])
        return True

    # ---- 応答ストリームの常駐処理 -----------------------------------------

    async def _reader_loop(self) -> None:
        assert self._client is not None
        try:
            async for message in self._client.receive_messages():
                try:
                    await self._dispatch(message)
                except Exception:
                    logger.exception("応答メッセージ処理中のエラー")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("マネージャー応答ストリームが停止しました")

    async def _dispatch(self, message: Any) -> None:
        # ターンの進行(部下の完了報告などの自発ターンは CLI が自分で始めるため、
        # 応答・ツール結果・init の受信で進行中とみなす)。入れ替えの判定に使う
        self._last_message_at = time.monotonic()
        if isinstance(message, ResultMessage):
            self._turn_active = False
            self._last_turn_end = time.monotonic()
        elif type(message).__name__ in _TURN_MESSAGE_TYPES or (
            isinstance(message, SystemMessage) and message.subtype == "init"
        ):
            self._turn_active = True
        # 部下タスクの開始・終了(task_started / task_notification / task_updated)
        self._track_task(message)
        if isinstance(message, SystemMessage):
            # サブタイプ init のシステムメッセージに現行セッションIDが載っている
            if message.subtype == "init":
                self._capture_session_id(
                    message.data.get("session_id"), persist=True
                )
            return
        if isinstance(message, AssistantMessage):
            # 部下エージェント内部の発話(parent_tool_use_id あり)は読み上げない
            if message.parent_tool_use_id:
                return
            text = "".join(
                block.text for block in message.content if isinstance(block, TextBlock)
            ).strip()
            if text:
                await self._speak(text)
        elif isinstance(message, ResultMessage):
            # ターン完了ごとに最新のセッションIDを state.json に保存する
            self._capture_session_id(message.session_id, persist=True)
            await self._finish_current()

    def _current(self) -> _PendingRequest | None:
        if self._pending:
            return self._pending[0]
        return self._spontaneous

    async def _speak(self, text: str) -> None:
        """AssistantMessage 1件分のテキストを文単位の chat.delta として送信キューへ積む。

        ターン終了(ResultMessage)を待たず、届いたメッセージから順に発話させる
        (先出し発話)。parse_emotion_segments で文単位に分割し、文ごとの
        感情タグを活かして delta を連続送信する。AITuberKit 側は同一 requestId の
        delta を同一発話セッションとして順次再生する
        (aituber-kit の local/external-linkage-session-fix パッチ)。
        """
        current = self._current()
        if current is None:
            # ユーザー発話起因ではない自発発話(部下タスク完了報告など)
            if not self._config.spontaneous_enabled or self.broadcast is None:
                return
            current = _PendingRequest(
                request_id=protocol.new_request_id(), send=self.broadcast
            )
            self._spontaneous = current
            logger.info("自発発話を開始: requestId=%s", current.request_id)

        # 自発発話でもアイドル明けならエンジンを温める
        self._tts_warmup.schedule()
        for emotion, sentence in parse_emotion_segments(text):
            await self._send_queue.put(_SendJob("delta", current, sentence, emotion))

    async def _finish_current(self) -> None:
        current = self._current()
        if current is None:
            return
        if self._pending and current is self._pending[0]:
            self._pending.popleft()
        else:
            self._spontaneous = None
        # delta が1件もなくても requestId は必ず完了させる(chat.done)
        await self._send_queue.put(_SendJob("done", current))

    # ---- 送信キュー(先出し発話+ペーシング) -----------------------------

    def notify_speech_done(self) -> None:
        """AITuberKit からの character.speech.done / speech.error を受け取る。

        直前の chat.delta の音声再生が完了した合図。次の delta の送信を解放する。
        server.py が受信時に呼ぶ。
        """
        self._speech_done.set()

    async def _pace_before_delta(self) -> None:
        """前の delta の再生完了を待つ(2つ目以降の delta 送信前に呼ぶ)。

        パッチ未適用の AITuberKit は WebSocket メッセージごとに発話セッションIDを
        発行し、セッションIDが変わると未再生音声を破棄する。前の delta の
        character.speech.done を待ってから次を送ることで音声破棄を防ぐ。
        speech.done が来ない場合(切断・再生エラー等)に備え、テキスト長に
        応じたタイムアウトで先へ進む。クライアント未接続ならペーシングしない。
        セッションIDパッチ適用済みなら不要のため、config.yaml の
        manager.pacing: false(デフォルト)でこの待ちは行われない。
        """
        if not self._awaiting_speech:
            return
        self._awaiting_speech = False
        if not self.has_clients():
            return
        timeout = min(
            PACING_BASE_TIMEOUT_SEC + PACING_PER_CHAR_SEC * self._awaiting_text_len,
            PACING_MAX_TIMEOUT_SEC,
        )
        try:
            await asyncio.wait_for(self._speech_done.wait(), timeout)
        except (TimeoutError, asyncio.TimeoutError):
            logger.warning(
                "speech.done が %.1f 秒以内に届かなかったため次の delta を送信します",
                timeout,
            )

    async def _sender_loop(self) -> None:
        """送信キューを直列に消費する常駐タスク(FIFO保証)。"""
        while True:
            job = await self._send_queue.get()
            try:
                await self._process_job(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("イベント送信中のエラー(処理は継続)")

    async def _process_job(self, job: _SendJob) -> None:
        req = job.request
        if job.kind == "delta":
            if self._config.manager.pacing:
                # 前の delta の再生完了待ち(最初の delta は待たない)
                await self._pace_before_delta()
                self._speech_done.clear()
            if not req.started:
                await req.send(protocol.chat_start("core", req.request_id))
                req.started = True
            await req.send(
                protocol.chat_delta("core", req.request_id, job.text, job.emotion)
            )
            req.delta_count += 1
            if req.delta_count == 1:
                logger.info(
                    "最初の chat.delta 送信: 発話から %.2f 秒 (requestId=%s)",
                    time.monotonic() - req.created_at,
                    req.request_id,
                )
            logger.info(
                "chat.delta 送信(%d): text=%r emotion=%s requestId=%s",
                req.delta_count,
                job.text[:20],
                job.emotion,
                req.request_id,
            )
            if self._config.manager.pacing:
                self._awaiting_speech = True
                self._awaiting_text_len = len(job.text)
            # 実発話が発生したのでエンジンは温まったとみなす
            self._tts_warmup.note_speech()
        else:  # "done"
            await req.send(protocol.chat_done("core", req.request_id))
            logger.info(
                "応答完了: deltas=%d requestId=%s", req.delta_count, req.request_id
            )
