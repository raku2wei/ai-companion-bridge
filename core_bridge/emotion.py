"""感情タグのパースと文分割。

マネージャー応答は「[happy]こんにちは。元気よ。」のように文頭に感情タグを
付けるルール(manager/CLAUDE.md 参照)。これを AITuberKit の外部連携形式
(delta ごとの emotion フィールド)へ変換する。
"""

from __future__ import annotations

import re

# AITuberKit の EmotionType (src/features/messages/messages.ts の EMOTIONS)
ALLOWED_EMOTIONS = {"neutral", "happy", "angry", "sad", "relaxed", "surprised"}

_TAG_RE = re.compile(r"\[([a-zA-Z]+)\]")
# 文末記号(。!?)+直後の閉じ記号を1文の区切りとする。改行も区切り扱い。
_SENTENCE_RE = re.compile(r"[^。!?!?\n]+[。!?!?]?[」』)】]?")


def _normalize_emotion(tag: str) -> str:
    tag = tag.lower()
    return tag if tag in ALLOWED_EMOTIONS else "neutral"


def split_sentences(text: str) -> list[str]:
    """日本語テキストをおおまかに文単位へ分割する。"""
    return [s.strip() for s in _SENTENCE_RE.findall(text) if s.strip()]


def parse_emotion_whole(text: str) -> tuple[str, str]:
    """感情タグ付きテキストを (代表感情, タグ除去済み全文) に変換する。

    1応答=1delta 方式(manager.py の _speak)用。
    - 代表感情は応答中に最初に現れたタグ(なければ neutral)
    - 文中を含むすべての感情タグを除去した全文を返す
    - 未知のタグは neutral に落とす(タグ自体は除去)
    """
    first = _TAG_RE.search(text)
    emotion = _normalize_emotion(first.group(1)) if first else "neutral"
    clean = _TAG_RE.sub("", text).strip()
    return emotion, clean


def parse_emotion_segments(text: str) -> list[tuple[str, str]]:
    """感情タグ付きテキストを (emotion, 文) のリストへ変換する。

    - タグは出現位置から次のタグまでの区間に適用される
    - 先頭にタグがない場合は neutral 扱い
    - 未知のタグは neutral に落とす(タグ自体は除去)
    """
    segments: list[tuple[str, str]] = []
    current_emotion = "neutral"
    pos = 0

    for match in _TAG_RE.finditer(text):
        chunk = text[pos : match.start()]
        for sentence in split_sentences(chunk):
            segments.append((current_emotion, sentence))
        current_emotion = _normalize_emotion(match.group(1))
        pos = match.end()

    for sentence in split_sentences(text[pos:]):
        segments.append((current_emotion, sentence))

    return segments
