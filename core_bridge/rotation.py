"""セッションの入れ替え(daily_rotation)の判定材料を、ローカルの履歴ファイルから取る。

素の Python でファイルを読むだけで、マネージャー(LLM)にはターンを回さない
(判定のために利用枠を使わない)。

履歴の実体(Claude Code がセッションごとに書く会話の記録):
    ~/.claude/projects/<cwd を変換したディレクトリ名>/<セッションID>.jsonl

ここから次の3つを取る。
  - セッションの開始時刻: 最初の行の timestamp(取れなければファイルの作成日時)
  - 直近の文脈の大きさ: 末尾にある直近のメイン応答の message.usage
  - 最後の更新からの経過秒: ファイルの mtime(manager.py 側で stat する)
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

# 最初の行に timestamp がない場合に備えて先頭から何行まで探すか
_MAX_SCAN_LINES = 20

# 直近の文脈サイズを探すときに履歴 jsonl の末尾から読むバイト数。
# 1行(1メッセージ)が大きいこともあるため余裕を持たせる
_TAIL_BYTES = 2 * 1024 * 1024


def project_history_dir(cwd: Path | str, claude_dir: Path | None = None) -> Path:
    """マネージャー cwd に対応する Claude Code の履歴ディレクトリを返す。

    Claude Code は cwd のパス中の英数字以外を "-" に変換したディレクトリ名を使う
    (例: /home/user/manager-workspace → -home-user-manager-workspace)。
    CLI は symlink 解決済みの実パスを使うため resolve() してから変換する
    (macOS では /var → /private/var など)。
    """
    base = claude_dir if claude_dir is not None else Path.home() / ".claude"
    munged = re.sub(r"[^A-Za-z0-9]", "-", str(Path(cwd).resolve()))
    return base / "projects" / munged


def _first_timestamp(path: Path) -> datetime | None:
    """履歴 jsonl の先頭付近の行から最初の timestamp を取り出す。"""
    try:
        with path.open("r", encoding="utf-8") as f:
            for _ in range(_MAX_SCAN_LINES):
                line = f.readline()
                if not line:
                    break
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                raw = record.get("timestamp")
                if not isinstance(raw, str):
                    continue
                try:
                    # "2026-08-03T07:25:49.118Z" 形式(Z対応)
                    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return parsed
    except OSError:
        logger.warning("履歴 jsonl の読み込みに失敗しました: %s", path, exc_info=True)
    return None


def _file_created_at(path: Path) -> datetime | None:
    """フォールバック: ファイルの作成日時(macOS)または最終変更日時。"""
    try:
        stat = path.stat()
    except OSError:
        return None
    ts = getattr(stat, "st_birthtime", None) or stat.st_mtime
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def session_started_at(path: Path) -> datetime | None:
    """セッションの開始時刻(履歴 jsonl の最初の timestamp、なければ作成日時)。

    resume で新しいセッションIDに切り替わっても履歴は引き継がれるため、
    最初の行の timestamp が「会話の始まり」をいちばん正確に表す。
    """
    return _first_timestamp(path) or _file_created_at(path)


def last_context_tokens(path: Path) -> int | None:
    """履歴 jsonl の末尾から、直近のメイン応答が読み込んだ文脈のトークン数を返す。

    Claude Code は応答ごとに message.usage を記録する。その
    input_tokens + cache_read_input_tokens + cache_creation_input_tokens が
    「そのターンでモデルに渡った文脈の大きさ」になる。部下エージェントの
    応答(isSidechain)と CLI の疑似応答(model="<synthetic>")は除外する。
    """
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(size - _TAIL_BYTES, 0))
            chunk = f.read()
    except OSError:
        logger.warning("履歴 jsonl の読み込みに失敗しました: %s", path, exc_info=True)
        return None
    for raw in reversed(chunk.splitlines()):
        try:
            record = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            # 先頭の途中から読んだ行など
            continue
        if record.get("type") != "assistant" or record.get("isSidechain"):
            continue
        message = record.get("message") or {}
        usage = message.get("usage")
        if not isinstance(usage, dict) or message.get("model") == "<synthetic>":
            continue
        return sum(
            int(usage.get(key) or 0)
            for key in (
                "input_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            )
        )
    return None
