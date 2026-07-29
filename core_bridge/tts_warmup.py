"""AivisSpeech エンジンのウォームアップ。

AivisSpeech はしばらく合成リクエストがないとモデルがアイドル状態になり、
次の合成の初回レイテンシが大きくなる。これを避けるため、
  - ai-companion-bridge 起動時
  - 最終発話から一定時間(config: tts_warmup.idle_minutes)経過後の次の発話前
に短いダミーテキストの audio_query + synthesis を localhost:10101 へ直接投げて
エンジンを温める(生成した音声は捨てる)。

エンジン未起動などで失敗しても ai-companion-bridge の動作には影響させない
(WARNING ログを残して握りつぶす)。
"""

from __future__ import annotations

import asyncio
import logging
import time

import httpx

from .config import TtsWarmupConfig

logger = logging.getLogger(__name__)

# audio_query + synthesis 全体のタイムアウト。コールドスタート時の
# モデルロードに時間がかかることがあるため長めに取る。
REQUEST_TIMEOUT_SEC = 60.0


class TtsWarmup:
    """AivisSpeech ウォームアップの状態管理(発話時刻の記録と重複実行防止)。"""

    def __init__(self, config: TtsWarmupConfig, speaker: int | None) -> None:
        self._config = config
        self._speaker = speaker
        # 最後にエンジンが温まっていたと分かる時刻(monotonic)。
        # 0.0 は「一度も発話/ウォームアップしていない」を表す。
        self._last_warm = 0.0
        self._task: asyncio.Task | None = None
        if config.enabled and speaker is None:
            logger.warning(
                "voice.speaker が未設定のため TTS ウォームアップを無効化します"
            )

    def note_speech(self) -> None:
        """実発話(chat.delta 送信)のたびに呼ぶ。エンジンは温まったとみなす。"""
        self._last_warm = time.monotonic()

    def schedule(self, *, force: bool = False) -> None:
        """バックグラウンドでウォームアップを開始する(必要な場合のみ)。

        force=False の場合、最終発話(またはウォームアップ成功)から
        idle_minutes 以内なら何もしない。実行中の重複起動もしない。
        発話処理をブロックしないよう fire-and-forget で走らせる。
        """
        if not self._config.enabled or self._speaker is None:
            return
        if self._task is not None and not self._task.done():
            return
        idle_sec = self._config.idle_minutes * 60.0
        if (
            not force
            and self._last_warm > 0.0
            and time.monotonic() - self._last_warm < idle_sec
        ):
            return
        self._task = asyncio.create_task(self._warmup())

    async def _warmup(self) -> None:
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(
                base_url=self._config.url, timeout=REQUEST_TIMEOUT_SEC
            ) as client:
                query = await client.post(
                    "/audio_query",
                    params={"text": self._config.text, "speaker": self._speaker},
                )
                query.raise_for_status()
                synthesis = await client.post(
                    "/synthesis",
                    params={"speaker": self._speaker},
                    json=query.json(),
                )
                synthesis.raise_for_status()
            # 結果の音声は捨てる。成功したのでエンジンは温まったとみなす
            self._last_warm = time.monotonic()
            logger.info(
                "AivisSpeech ウォームアップ完了: %.2f秒 (speaker=%s, %dバイト破棄)",
                time.monotonic() - started,
                self._speaker,
                len(synthesis.content),
            )
        except Exception as exc:
            # エンジン未起動などでも ai-companion-bridge は正常動作を続ける
            logger.warning(
                "AivisSpeech ウォームアップに失敗しました(エンジン未起動?): %s: %s",
                type(exc).__name__,
                exc,
            )
