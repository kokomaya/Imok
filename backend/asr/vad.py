"""VAD 语音活动检测 — 封装 Silero-VAD，检测语音段边界。

单一职责：接收音频流，输出完整的语音段（AudioSegment）。
不负责 ASR 推理、翻译或任何下游处理。

核心逻辑：
1. 持续接收音频 chunk（来自 AudioSource.read_chunk）
2. Silero-VAD 逐帧判断是否有语音
3. 检测到语音起始 → 开始累积音频数据
4. 检测到静音超过 min_silence_ms → 输出一个完整 AudioSegment
5. 累积时长超过 max_segment_s → 强制截断输出
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import List, Optional

import numpy as np
import torch

logger = logging.getLogger(__name__)

# Silero-VAD 要求的固定采样率和帧尺寸
_SILERO_SAMPLE_RATE = 16000
_SILERO_WINDOW_SIZES = {16000: 512, 8000: 256}  # 采样率 → 每帧样本数

# ── 自适应断句 ──────────────────────────────────────────────
# 语速连贯时句间几乎没有 >=300ms 的停顿，旧逻辑会一直累积到 max_segment_s（15s）
# 才硬切，导致字幕「一大段一下子蹦出来」，最早的词要等十几秒。
# 新逻辑：段长超过「软上限」后，只需一个短停顿（换气级，~100ms）即可断句；
# 真到硬上限时，在最近一段里挑语音概率最低的位置切（避免切断单词），余下部分留给下一段。
_SHORT_SILENCE_MS = 100          # 软上限之后的断句静音阈值
_SOFT_SEGMENT_RATIO = 1 / 3      # 软上限 = max_segment_s × 比例，再钳制到下面的范围
_SOFT_SEGMENT_MIN_S = 2.5
_SOFT_SEGMENT_MAX_S = 6.0
_HARD_CUT_LOOKBACK_S = 2.0       # 硬截断时向前搜索最佳切点的范围
# 软上限之后的「能量低谷」断句：语流连贯时 Silero 概率常一直 >0.9，没有静音可用，
# 但词与词之间通常有短暂的能量低谷。连续 N 个窗口能量低于本段中位数的一定比例即视为断点。
ENERGY_DIP_RATIO = 0.2
ENERGY_DIP_WINDOWS = 2           # 2 × 32ms = 64ms
# 低谷之后需再持续说话这么久才确认切分：若其间出现真正的停顿，则整句自然结束，
# 避免切出一个零点几秒的小尾巴（Whisper 对极短音频容易幻听出 "Thanks for watching"）
ENERGY_DIP_CONFIRM_MS = 320


@dataclass
class AudioSegment:
    """一段完整的语音数据 — VAD 检测到的一句话。

    Attributes:
        audio_data: mono float32 音频数据，采样率为 sample_rate。
        sample_rate: 采样率 (Hz)。
        start_time: 相对于 VAD 启动的起始时间 (秒)。
        end_time: 相对于 VAD 启动的结束时间 (秒)。
        duration_s: 时长 (秒)，自动计算。
        source_name: 产生此段落的音频源名称（如 "wasapi"、"mic"）。
    """

    audio_data: np.ndarray
    sample_rate: int
    start_time: float
    end_time: float
    source_name: str = ""
    duration_s: float = field(init=False)

    def __post_init__(self) -> None:
        self.duration_s = self.end_time - self.start_time


def load_silero_model():
    """通过 torch.hub 加载 Silero-VAD 模型（本地有缓存时不联网）。"""
    model, _utils = torch.hub.load(
        repo_or_dir="snakers4/silero-vad",
        model="silero_vad",
        trust_repo=True,
    )
    return model


class VoiceActivityDetector:
    """Silero-VAD 封装 — 流式语音活动检测。

    使用方式：
        vad = VoiceActivityDetector(threshold=0.5, min_silence_ms=300, max_segment_s=15)
        for chunk in audio_source:
            segments = vad.feed(chunk.data)
            for seg in segments:
                # seg 是一个完整的语音段，可以送入 ASR
                asr.transcribe(seg.audio_data)

    参数由 config.ASRSettings 提供，也可直接传入。
    """

    def __init__(
        self,
        sample_rate: int = 16000,
        threshold: float = 0.5,
        min_silence_ms: int = 300,
        max_segment_s: float = 15.0,
        *,
        model=None,
    ) -> None:
        """
        Args:
            model: 可选，已加载的 Silero-VAD 模型（由 ModelCache 复用）。
                为 None 时通过 torch.hub 加载（耗时 1~4s）。
                注意 Silero 模型带内部状态，同一模型不能被两个并发音频源共享。
        """
        if sample_rate not in _SILERO_WINDOW_SIZES:
            raise ValueError(
                f"Silero-VAD only supports sample rates {list(_SILERO_WINDOW_SIZES)}, "
                f"got {sample_rate}"
            )

        self._sample_rate = sample_rate
        self._window_size = _SILERO_WINDOW_SIZES[sample_rate]
        self.configure(threshold, min_silence_ms, max_segment_s)

        # 加载 Silero-VAD 模型（或复用已加载的模型）
        if model is None:
            model = load_silero_model()
        self._model = model
        self._model.eval()

        # 内部状态
        self._reset_state()

        logger.info(
            "VAD initialized: sr=%d, threshold=%.2f, min_silence=%dms, max_segment=%.1fs",
            sample_rate,
            threshold,
            min_silence_ms,
            max_segment_s,
        )

    def configure(
        self, threshold: float, min_silence_ms: int, max_segment_s: float
    ) -> None:
        """更新检测参数（复用实例时调用，无需重新加载模型）。"""
        sr = self._sample_rate
        self._threshold = threshold
        self._min_silence_samples = int(min_silence_ms * sr / 1000)
        self._max_segment_samples = int(max_segment_s * sr)
        soft_s = min(max(max_segment_s * _SOFT_SEGMENT_RATIO, _SOFT_SEGMENT_MIN_S), _SOFT_SEGMENT_MAX_S)
        self._soft_segment_samples = min(int(soft_s * sr), self._max_segment_samples)
        self._short_silence_samples = int(min(min_silence_ms, _SHORT_SILENCE_MS) * sr / 1000)
        self._hard_cut_lookback_windows = max(1, int(_HARD_CUT_LOOKBACK_S * sr / self._window_size))
        self._dip_confirm_windows = max(1, int(ENERGY_DIP_CONFIRM_MS * sr / 1000 / self._window_size))

    def feed(self, audio_chunk: np.ndarray) -> List[AudioSegment]:
        """输入一段音频，返回检测到的完整语音段列表。

        Args:
            audio_chunk: mono float32 音频数据，采样率必须匹配构造时的 sample_rate。

        Returns:
            0 或多个 AudioSegment。大多数调用返回空列表，
            只有在检测到语音段结束（静音或超长截断）时才会返回。
        """
        self._buffer = np.concatenate([self._buffer, audio_chunk])
        completed_segments: List[AudioSegment] = []

        # 逐窗口送入 VAD 模型
        while len(self._buffer) >= self._window_size:
            window = self._buffer[: self._window_size]
            self._buffer = self._buffer[self._window_size :]

            # Silero-VAD 推理
            speech_prob = self._get_speech_prob(window)
            is_speech = speech_prob >= self._threshold

            self._total_samples_fed += self._window_size

            if not self._in_speech:
                if not is_speech:
                    continue
                # 语音开始
                self._in_speech = True
                self._speech_start_sample = self._total_samples_fed - self._window_size
                self._speech_buffer = []
                self._speech_probs = []
                self._speech_rms = []
                self._speech_samples = 0
                self._silence_counter = 0

            # 语音段内的静音窗口也保留（可能只是短暂停顿）
            self._speech_buffer.append(window)
            self._speech_probs.append(speech_prob)
            self._speech_rms.append(float(np.sqrt(np.mean(window * window))))
            self._speech_samples += self._window_size
            self._silence_counter = 0 if is_speech else self._silence_counter + self._window_size

            # 断句静音阈值随段长自适应：短段要求完整停顿，长段遇到换气即可切
            required_silence = (
                self._min_silence_samples
                if self._speech_samples < self._soft_segment_samples
                else self._short_silence_samples
            )
            if self._silence_counter > 0 and self._silence_counter >= required_silence:
                completed_segments.append(self._finalize_segment())
            elif self._speech_samples >= self._max_segment_samples:
                if self._pending_cut is not None:
                    completed_segments.append(self._split_at(self._pending_cut))
                else:
                    completed_segments.append(self._split_at_best_point())
            elif self._pending_cut is not None:
                # 低谷后语音仍在继续 → 确认在低谷处切分
                if len(self._speech_buffer) - 1 - self._pending_cut >= self._dip_confirm_windows:
                    completed_segments.append(self._split_at(self._pending_cut))
            elif self._speech_samples >= self._soft_segment_samples:
                self._pending_cut = self._energy_dip_end()

        return completed_segments

    def flush(self) -> Optional[AudioSegment]:
        """强制输出当前累积的语音段（如果有）。

        用于会议结束时，确保最后一段语音不丢失。
        """
        if self._in_speech and self._speech_buffer:
            return self._finalize_segment()
        return None

    def reset(self) -> None:
        """重置所有内部状态，准备处理新的音频流。"""
        self._reset_state()
        self._model.reset_states()
        logger.debug("VAD state reset.")

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    def _reset_state(self) -> None:
        """重置内部跟踪变量。"""
        self._buffer = np.array([], dtype=np.float32)
        self._in_speech = False
        self._speech_buffer: List[np.ndarray] = []
        self._speech_probs: List[float] = []  # 与 _speech_buffer 一一对应的语音概率
        self._speech_rms: List[float] = []    # 与 _speech_buffer 一一对应的窗口能量
        self._pending_cut: Optional[int] = None  # 待确认的能量低谷切点（窗口下标）
        self._speech_samples = 0
        self._speech_start_sample = 0
        self._silence_counter = 0
        self._total_samples_fed = 0

    def _get_speech_prob(self, window: np.ndarray) -> float:
        """对单个窗口执行 VAD 推理，返回语音概率。"""
        tensor = torch.from_numpy(window)
        with torch.no_grad():
            prob = self._model(tensor, self._sample_rate).item()
        return prob

    def _energy_dip_end(self) -> Optional[int]:
        """若段尾出现能量低谷（词间间隙），返回低谷中点的窗口下标，否则 None。"""
        k = ENERGY_DIP_WINDOWS
        if len(self._speech_rms) <= k:
            return None
        ref = float(np.median(self._speech_rms))
        if ref <= 0:
            return None
        tail = self._speech_rms[-k:]
        if max(tail) >= ref * ENERGY_DIP_RATIO:
            return None
        return len(self._speech_rms) - 1 - k // 2

    def _split_at_best_point(self) -> AudioSegment:
        """达到硬上限：在最近 _HARD_CUT_LOOKBACK_S 内找最像「词间间隙」的位置切分。

        评分 = 语音概率 + 相对能量（都越低越像间隙），尽量不切断单词。
        """
        n = len(self._speech_buffer)
        lo = max(1, n - self._hard_cut_lookback_windows)
        ref = float(np.median(self._speech_rms)) or 1e-6
        score = [
            self._speech_probs[i] + min(self._speech_rms[i] / ref, 2.0)
            for i in range(n)
        ]
        cut = min(range(lo, n), key=lambda i: score[i])
        return self._split_at(cut)

    def _split_at(self, cut: int) -> AudioSegment:
        """在第 cut 个窗口之后切分：之前输出为完整段，之后保留为下一段开头（不丢音频）。"""
        head, tail = self._speech_buffer[: cut + 1], self._speech_buffer[cut + 1 :]
        tail_probs = self._speech_probs[cut + 1 :]
        tail_rms = self._speech_rms[cut + 1 :]
        start_sample = self._speech_start_sample
        self._pending_cut = None

        self._speech_buffer = head
        self._silence_counter = 0  # 不裁尾：切点在语流中间
        segment = self._finalize_segment()

        if tail:
            # 剩余部分作为新段继续累积
            self._in_speech = True
            self._speech_start_sample = start_sample + (cut + 1) * self._window_size
            self._speech_buffer = tail
            self._speech_probs = tail_probs
            self._speech_rms = tail_rms
            self._speech_samples = len(tail) * self._window_size
            trailing = 0
            for p in reversed(tail_probs):
                if p >= self._threshold:
                    break
                trailing += self._window_size
            self._silence_counter = trailing
        return segment

    def _finalize_segment(self) -> AudioSegment:
        """将当前累积的语音数据打包为 AudioSegment 并重置状态。"""
        audio_data = np.concatenate(self._speech_buffer)

        # 如果末尾有过多静音，裁掉尾部静音（保留少量以避免截断感）
        keep_tail_samples = min(
            self._min_silence_samples // 2,
            len(audio_data),
        )
        if self._silence_counter > 0:
            trim_samples = max(0, self._silence_counter - keep_tail_samples)
            if trim_samples > 0 and trim_samples < len(audio_data):
                audio_data = audio_data[: len(audio_data) - trim_samples]

        start_time = self._speech_start_sample / self._sample_rate
        end_time = start_time + len(audio_data) / self._sample_rate

        segment = AudioSegment(
            audio_data=audio_data,
            sample_rate=self._sample_rate,
            start_time=start_time,
            end_time=end_time,
        )

        logger.debug(
            "VAD segment: %.2f-%.2f s (%.2f s, %d samples)",
            start_time,
            end_time,
            segment.duration_s,
            len(audio_data),
        )

        # 重置语音段状态
        self._in_speech = False
        self._speech_buffer = []
        self._speech_probs = []
        self._speech_rms = []
        self._speech_samples = 0
        self._silence_counter = 0
        self._pending_cut = None

        return segment
