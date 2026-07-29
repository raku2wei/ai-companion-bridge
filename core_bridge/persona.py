"""キャラプリセット(characters/<id>.yaml + <id>.system.md)の読み込みと
システムプロンプト追加文の合成。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass
class CharacterPersona:
    id: str
    name: str
    persona_text: str
    raw: dict

    def build_append_prompt(self) -> str:
        """Claude Code のシステムプロンプトに追記するキャラ指示を合成する。"""
        return (
            "\n\n# キャラクター口調モード(音声会話)\n\n"
            "現在、あなたの応答は ai-companion-bridge 経由で AITuberKit のアバターの声として"
            "読み上げられている。タスクマネージャーとしての役割はそのままに、"
            "**以下のキャラクター設定の口調・人格で応答すること**。\n"
            "応答の冒頭には必ず感情タグ([neutral] [happy] [sad] [surprised] [angry] のいずれか1つ)を付けること。\n\n"
            "---\n\n"
            f"{self.persona_text.strip()}\n"
        )


def load_persona(characters_dir: Path, character_id: str) -> CharacterPersona:
    """characters/<id>.yaml と persona_file(<id>.system.md)を読み込む。"""
    yaml_path = characters_dir / f"{character_id}.yaml"
    if not yaml_path.exists():
        raise FileNotFoundError(f"キャラ定義が見つかりません: {yaml_path}")
    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}

    persona_file = raw.get("persona_file", f"{character_id}.system.md")
    persona_path = characters_dir / persona_file
    if not persona_path.exists():
        raise FileNotFoundError(f"ペルソナファイルが見つかりません: {persona_path}")

    return CharacterPersona(
        id=raw.get("id", character_id),
        name=raw.get("name", character_id),
        persona_text=persona_path.read_text(encoding="utf-8"),
        raw=raw,
    )
