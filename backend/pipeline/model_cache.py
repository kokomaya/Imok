"""模型缓存 — 在多次「开始会议」之间复用已加载的模型，并支持后台预热。

背景（实测，T1200 GPU / medium int8_float16）：
    import torch（冷启动）  ~28s   首次开始会议时才发生（后端懒加载）
    Silero VAD 加载         1~4s   每次开始都重新加载，双源模式加载两次
    Whisper 模型加载        8~15s  每次开始都新建引擎重新加载（含联网查版本）
    说话人模型 ECAPA        ~19s   懒加载，在第一段语音识别后才加载，阻塞首条字幕

本模块：
- 进程内只加载一次，配置不变时直接复用（再次开始会议几乎零等待）
- 后端就绪后在后台预热（用户还没点「开始」时就把模型加载好）
- 每个阶段带耗时上报，供前端展示「正在做什么 / 用了多久」

线程模型：所有 get_* / warmup 都是阻塞调用，需在线程池中执行；内部用锁保证
同一模型不会被并发重复加载（预热进行中点击开始，会等待同一次加载完成）。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# 进度回调：(step, label, state, elapsed_ms, detail)
#   state: running | done | cached | error | skipped
ProgressCallback = Callable[[str, str, str, int, str], None]


def _noop_progress(step: str, label: str, state: str, elapsed_ms: int, detail: str) -> None:
    pass


class StepTimer:
    """上报 running → done/error，并记录耗时。"""

    def __init__(self, progress: ProgressCallback, step: str, label: str, detail: str = "") -> None:
        self._progress = progress
        self.step = step
        self.label = label
        self.detail = detail
        self._t0 = 0.0

    def __enter__(self) -> "StepTimer":
        self._t0 = time.monotonic()
        self._progress(self.step, self.label, "running", 0, self.detail)
        return self

    @property
    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self._t0) * 1000)

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            self._progress(self.step, self.label, "done", self.elapsed_ms, self.detail)
        else:
            self._progress(self.step, self.label, "error", self.elapsed_ms, str(exc)[:200])
        logger.info(
            "[timing] %s: %dms%s", self.step, self.elapsed_ms,
            "" if exc_type is None else f" (failed: {exc})",
        )
        return False  # 不吞异常


class ModelCache:
    """VAD / Whisper / 说话人模型的进程级缓存。"""

    def __init__(self) -> None:
        self._torch_lock = threading.Lock()
        self._torch_ready = False

        self._asr_lock = threading.Lock()
        self._asr = None  # WhisperEngine
        self._asr_key: Optional[tuple] = None

        self._vad_lock = threading.Lock()
        self._vads: Dict[str, object] = {}  # slot -> VoiceActivityDetector

        self._spk_lock = threading.Lock()
        self._spk = None  # SpeakerEmbedder
        self._spk_failed = False

    # ------------------------------------------------------------------
    # 单项获取（阻塞）
    # ------------------------------------------------------------------

    def ensure_torch(self, progress: ProgressCallback = _noop_progress) -> None:
        """导入 torch（冷启动可达 20~30s，是首次开始会议最大的单项耗时）。"""
        if self._torch_ready:
            return
        # 计时包含「等待其他线程（后台预热）完成」的时间，界面上不会出现无反馈的空档
        with StepTimer(progress, "torch", "加载 PyTorch 运行库"):
            with self._torch_lock:
                if not self._torch_ready:
                    import torch  # noqa: F401

                    self._torch_ready = True

    def get_asr(self, asr_settings, progress: ProgressCallback = _noop_progress):
        """返回已加载的 WhisperEngine；模型/设备/精度不变时复用。"""
        from backend.asr.whisper_engine import WhisperEngine

        resolved = asr_settings.resolve_with_gpu()
        key = (resolved.model_size, resolved.device, resolved.compute_type)
        detail = f"{resolved.model_size} · {resolved.device} · {resolved.compute_type}"
        label = "加载语音识别模型"

        # 快路径：已加载（不拿锁也安全，引用赋值是原子的）
        if self._asr is not None and self._asr_key == key:
            self._asr.update_runtime(resolved)
            progress("asr", label, "cached", 0, detail)
            return self._asr

        # 计时包含等锁时间：预热进行中点击开始时，会显示为同一步骤「进行中」
        with StepTimer(progress, "asr", label, detail):
            with self._asr_lock:
                # 可能刚好在等锁期间被预热任务加载完成
                if self._asr is not None and self._asr_key == key:
                    self._asr.update_runtime(resolved)
                    return self._asr

                # 配置变了：先释放旧模型（显存有限，4GB 卡放不下两个 medium）
                if self._asr is not None:
                    logger.info("ASR config changed %s -> %s, reloading model.", self._asr_key, key)
                    self._asr = None
                    self._asr_key = None
                    self._release_gpu_memory()

                engine = WhisperEngine(resolved)
                engine.load()
                self._asr = engine
                self._asr_key = key
                return engine

    def peek_asr(self):
        """返回当前已加载的引擎（可能为 None），不触发加载。"""
        return self._asr

    def get_vad(self, slot: str, progress: ProgressCallback = _noop_progress):
        """按「音频源槽位」返回 VAD 实例（每个并发音频源需要独立实例，模型带状态）。

        复用时只更新参数并 reset 状态，不重新加载模型。
        """
        from backend.asr.vad import VoiceActivityDetector
        from backend.config import get_settings

        s = get_settings()
        step = f"vad_{slot}"
        label = "加载语音活动检测模型" + ("（麦克风）" if slot == "mic" else "")

        with self._vad_lock:
            vad = self._vads.get(slot)
            if vad is not None:
                vad.configure(
                    s.asr.vad_threshold, s.asr.vad_min_silence_ms, s.asr.vad_max_segment_s
                )
                vad.reset()
                progress(step, label, "cached", 0, "")
                return vad

            with StepTimer(progress, step, label, "Silero VAD"):
                vad = VoiceActivityDetector(
                    sample_rate=s.audio.sample_rate,
                    threshold=s.asr.vad_threshold,
                    min_silence_ms=s.asr.vad_min_silence_ms,
                    max_segment_s=s.asr.vad_max_segment_s,
                )
            self._vads[slot] = vad
            return vad

    def get_speaker_embedder(self, progress: ProgressCallback = _noop_progress):
        """返回已加载的说话人嵌入模型；不可用时返回 None。"""
        label = "加载说话人识别模型"
        if self._spk is not None:
            progress("speaker", label, "cached", 0, "")
            return self._spk
        if self._spk_failed:
            progress("speaker", label, "skipped", 0, "不可用")
            return None

        try:
            with StepTimer(progress, "speaker", label, "ECAPA-TDNN"):
                with self._spk_lock:
                    if self._spk is None and not self._spk_failed:
                        try:
                            from backend.speaker.embedder import SpeakerEmbedder

                            emb = SpeakerEmbedder()
                            emb.load()
                            self._spk = emb
                        except Exception:
                            self._spk_failed = True
                            raise
        except Exception:
            logger.warning("Speaker embedder unavailable, continuing without.", exc_info=True)
        return self._spk

    @property
    def speaker_ready(self) -> bool:
        return self._spk is not None

    # ------------------------------------------------------------------
    # 批量预热
    # ------------------------------------------------------------------

    def warmup(
        self,
        asr_settings,
        *,
        vad_slots: Tuple[str, ...] = ("main", "mic"),
        with_speaker: bool = True,
        progress: ProgressCallback = _noop_progress,
    ) -> None:
        """后台预热：依次加载 torch → VAD → Whisper → 说话人模型。单项失败不中断后续。"""
        steps = [("torch", lambda: self.ensure_torch(progress))]
        for slot in vad_slots:
            steps.append((f"vad_{slot}", lambda slot=slot: self.get_vad(slot, progress)))
        steps.append(("asr", lambda: self.get_asr(asr_settings, progress)))
        if with_speaker:
            steps.append(("speaker", lambda: self.get_speaker_embedder(progress)))

        for name, fn in steps:
            try:
                fn()
            except Exception:
                logger.exception("Warmup step '%s' failed.", name)

    # ------------------------------------------------------------------

    @staticmethod
    def _release_gpu_memory() -> None:
        try:
            import gc

            gc.collect()
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
