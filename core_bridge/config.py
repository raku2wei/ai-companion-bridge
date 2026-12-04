"""config.yaml の読み込み。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml


@dataclass
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8000
    ws_path: str = "/ws"


@dataclass
class CharacterConfig:
    id: str = "sample"
    dir: Path = Path("./characters")


@dataclass
class ManagerConfig:
    # マネージャーセッションの作業ディレクトリ(CLAUDE.md がある場所)。
    # config.yaml の manager.cwd で必ず環境に合わせて指定すること。
    cwd: Path = Path(".")
    model: str | None = None
    permission_mode: str = "acceptEdits"
    # セッションがアクセスできる追加ディレクトリ。settings.local.json の
    # additionalDirectories は SDK セッションに反映されないため、ここで明示する。
    add_dirs: list[str] = field(default_factory=list)
    # 起動時に state.json のセッションIDから会話履歴を復元するかどうか。
    # False なら常に新規セッション(記憶リセット)。
    resume: bool = True
    # 思考モード。"adaptive"(モデルが必要時のみ思考) / "disabled"(思考なし)。
    # None なら SDK に渡さない(従来どおりモデルのデフォルト)。
    thinking: str | None = None
    # MCPサーバーの許可リスト。None なら制限なし(従来どおり全コネクタ注入)。
    # 空リストなら全ブロック。要素は claude.ai コネクタ名("Slack" 等、
    # manager.py の対応表参照)/ URLパターン("https://..." を含む文字列)/
    # ローカルMCPサーバー名。
    mcp_allow: list[str] | None = None
    # delta ごとに character.speech.done を待つペーシングを行うかどうか。
    # セッションIDパッチ(local/external-linkage-session-fix)適用済みの
    # AITuberKit では不要のため False が新デフォルト。パッチ未適用の
    # AITuberKit に戻す場合の保険として True にできる。
    pacing: bool = False
    # マネージャーへ送るすべての本文(ユーザー発話・引き継ぎの注記・
    # 入れ替え後の開始指示)の先頭行に「[現在時刻 YYYY-MM-DD HH:MM JST]」を
    # 付けるかどうか。Claude Code には時計が無く、長い会話の後半で
    # 体感の時刻がずれることへの対策。False で付けない。
    inject_current_time: bool = True
    # 上の時刻行のタイムゾーン(IANA 名)。実行環境の TZ には依存しない
    current_time_timezone: str = "Asia/Tokyo"


@dataclass
class DailyRotationConfig:
    """毎晩のセッションの入れ替え(manager.py の _daily_rotation_loop)。

    会話が長く続いたセッションは、翌朝の最初のやり取りで大きな文脈を
    読み直すことになる。業務の終わりに引き継ぎメモを書かせてから新しい
    セッションへ切り替え、翌朝を小さいセッションで迎えるための仕組み。

    切り替えのきっかけは3つ。
      1. 退勤の挨拶: マネージャーが引き継ぎメモを更新して POST /rotate を叩く
         (ターン終了・部下タスクなしを待って切り替える。ほかの条件は見ない)
      2. 夕方以降の無操作: evening_start 以降に idle_minutes 無操作なら
         引き継ぎを頼む注記を送り、その応答が終わったら切り替える
      3. 朝の保険: 夜に切り替わらなかった日は、翌営業日以降に idle_minutes
         無操作になった時点で切り替える(引き継ぎメモが最後の会話より古ければ見送る)
    2 と 3 は enabled が True のときだけ、「今のセッションが直近の営業日の
    evening_start より前に始まっている」場合に動く(ブリッジを再起動しても
    二重には切り替わらない)。どれも会話中(ターン進行中)と部下タスクの実行中は待つ。

    enabled が False でも、POST /rotate の予約だけは受け付けて実行する。
    """

    enabled: bool = False
    # 営業日(ISO の曜日番号。1=月 … 7=日)
    business_days: list[int] = field(default_factory=lambda: [1, 2, 3, 4, 5])
    # 判定に使うタイムゾーン(IANA 名)
    timezone: str = "Asia/Tokyo"
    # この時刻(現地 "HH:MM")より後を「業務終了の可能性がある時間帯」とみなす
    evening_start: str = "18:00"
    # evening_start 以降、この分数だけ会話も部下の作業もなければ退勤とみなす。
    # プロンプトキャッシュの有効期限(1時間)より短くしておくと、引き継ぎの
    # 応答がキャッシュの作り直しにならない
    idle_minutes: float = 40.0
    # 判定間隔(秒)
    check_seconds: float = 60.0
    # 直近の文脈(トークン)がこれ未満なら切り替えない(効果が小さく、
    # 会話の記憶を失うだけになるため)。0 なら常に切り替え対象
    min_context_tokens: int = 100_000
    # 朝の保険を使うか
    morning_fallback: bool = True
    # 引き継ぎメモ(manager.cwd 基準の相対パス、または絶対パス)
    handoff_path: str = "notes/handoff.md"
    # 朝の保険: 引き継ぎメモの更新が会話の最終更新よりこの時間以上古ければ
    # 切り替えない(引き継いでいない内容を失わないため)
    handoff_max_lag_hours: float = 3.0
    # 夕方の無操作で送る注記。{handoff_path} は上の値に置き換わる。
    # マネージャーの応答は自発発話として読み上げられる
    handoff_note: str = (
        "[システム注記: 業務終了の引き継ぎ] しばらく操作がないため、この応答が"
        "終わったらブリッジがセッションを新しくする。{handoff_path} を現況"
        "(進行中タスク/懸案/直近の方針/旧セッションID)に更新すること。"
        "POST /rotate は不要。ユーザーへの発話は一言でよい]"
    )
    # 新しいセッションへ最初に送る指示
    startup_prompt: str = (
        "[システム注記: 定期の入れ替え] ブリッジが新しいセッションに切り替えた。"
        "CLAUDE.md の「セッション開始時にやること」を実行すること。"
        "ユーザーへの発話は一言でよい]"
    )


@dataclass
class TtsWarmupConfig:
    # AivisSpeech エンジンのウォームアップ(起動時+アイドル明けの発話前)
    enabled: bool = True
    # 最終発話からこの分数を超えて経過していたら、次の発話前に温め直す
    idle_minutes: float = 10.0
    # AivisSpeech エンジン(VOICEVOX互換API)のURL
    url: str = "http://127.0.0.1:10101"
    # ウォームアップに使う短いダミーテキスト(結果は捨てる)
    text: str = "ん"


@dataclass
class AppConfig:
    server: ServerConfig = field(default_factory=ServerConfig)
    character: CharacterConfig = field(default_factory=CharacterConfig)
    manager: ManagerConfig = field(default_factory=ManagerConfig)
    tts_warmup: TtsWarmupConfig = field(default_factory=TtsWarmupConfig)
    daily_rotation: DailyRotationConfig = field(default_factory=DailyRotationConfig)
    spontaneous_enabled: bool = True
    # マネージャーセッションIDの永続化先(config.yaml と同じディレクトリ)
    state_path: Path = Path("state.json")


def _load_daily_rotation(raw: dict) -> DailyRotationConfig:
    """config.yaml の daily_rotation セクションを読む(未指定なら無効)。"""
    d = DailyRotationConfig()
    return DailyRotationConfig(
        enabled=bool(raw.get("enabled", d.enabled)),
        business_days=[int(x) for x in raw.get("business_days") or d.business_days],
        timezone=str(raw.get("timezone", d.timezone)),
        evening_start=str(raw.get("evening_start", d.evening_start)),
        idle_minutes=float(raw.get("idle_minutes", d.idle_minutes)),
        check_seconds=float(raw.get("check_seconds", d.check_seconds)),
        min_context_tokens=int(raw.get("min_context_tokens", d.min_context_tokens)),
        morning_fallback=bool(raw.get("morning_fallback", d.morning_fallback)),
        handoff_path=str(raw.get("handoff_path", d.handoff_path)),
        handoff_max_lag_hours=float(
            raw.get("handoff_max_lag_hours", d.handoff_max_lag_hours)
        ),
        handoff_note=str(raw.get("handoff_note") or d.handoff_note),
        startup_prompt=str(raw.get("startup_prompt") or d.startup_prompt),
    )


def _validate(config: "AppConfig") -> None:
    """書き間違えると実行中に毎回例外になる設定値を、起動時に確かめる。"""
    for key, tz in (
        ("manager.current_time_timezone", config.manager.current_time_timezone),
        ("daily_rotation.timezone", config.daily_rotation.timezone),
    ):
        try:
            ZoneInfo(tz)
        except Exception as e:
            raise ValueError(f"{key} のタイムゾーン名が不正です: {tz!r}") from e
    try:
        dtime.fromisoformat(config.daily_rotation.evening_start)
    except ValueError as e:
        raise ValueError(
            "daily_rotation.evening_start は \"HH:MM\" で書いてください: "
            f"{config.daily_rotation.evening_start!r}"
        ) from e
    bad_days = [d for d in config.daily_rotation.business_days if not 1 <= d <= 7]
    if bad_days:
        raise ValueError(f"daily_rotation.business_days は 1〜7 で書いてください: {bad_days}")


def load_config(path: Path) -> AppConfig:
    """config.yaml を読み込む。相対パスは config.yaml の位置を基準に解決する。"""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    base = path.parent

    def _resolve(p: str) -> Path:
        pp = Path(p).expanduser()
        return pp if pp.is_absolute() else (base / pp).resolve()

    server_raw = raw.get("server") or {}
    character_raw = raw.get("character") or {}
    manager_raw = raw.get("manager") or {}
    tts_warmup_raw = raw.get("tts_warmup") or {}
    spontaneous_raw = raw.get("spontaneous") or {}

    config = AppConfig(
        server=ServerConfig(
            host=server_raw.get("host", "0.0.0.0"),
            port=int(server_raw.get("port", 8000)),
            ws_path=server_raw.get("ws_path", "/ws"),
        ),
        character=CharacterConfig(
            id=character_raw.get("id", "sample"),
            dir=_resolve(character_raw.get("dir", "./characters")),
        ),
        manager=ManagerConfig(
            cwd=_resolve(manager_raw.get("cwd", ".")),
            model=manager_raw.get("model"),
            permission_mode=manager_raw.get("permission_mode", "acceptEdits"),
            add_dirs=[str(_resolve(d)) for d in manager_raw.get("add_dirs", [])],
            resume=bool(manager_raw.get("resume", True)),
            thinking=manager_raw.get("thinking"),
            mcp_allow=(
                [str(x) for x in manager_raw["mcp_allow"]]
                if manager_raw.get("mcp_allow") is not None
                else None
            ),
            pacing=bool(manager_raw.get("pacing", False)),
            inject_current_time=bool(
                manager_raw.get(
                    "inject_current_time", ManagerConfig.inject_current_time
                )
            ),
            current_time_timezone=str(
                manager_raw.get(
                    "current_time_timezone", ManagerConfig.current_time_timezone
                )
            ),
        ),
        tts_warmup=TtsWarmupConfig(
            enabled=bool(tts_warmup_raw.get("enabled", True)),
            idle_minutes=float(tts_warmup_raw.get("idle_minutes", 10.0)),
            url=str(tts_warmup_raw.get("url", "http://127.0.0.1:10101")),
            text=str(tts_warmup_raw.get("text", "ん")),
        ),
        daily_rotation=_load_daily_rotation(raw.get("daily_rotation") or {}),
        spontaneous_enabled=bool(spontaneous_raw.get("enabled", True)),
        state_path=_resolve(raw.get("state_path", "state.json")),
    )
    _validate(config)
    return config
