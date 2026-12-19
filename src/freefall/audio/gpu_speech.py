"""Speech-to-text on this computer's NVIDIA GPU: Whisper through faster-whisper
(CTranslate2). Windows and Linux; on a Mac use the ONNX catalog in local_speech.

Spec: `faster-whisper:turbo` (large-v3-turbo, int8 weights, float16 maths,
about 1.6 GB on disk and 1.5-2 GB of video memory) or `faster-whisper:<size>`
for any size faster-whisper knows (small, medium, distil-large-v3, ...).

Needs `faster-whisper` plus NVIDIA's pip wheels `nvidia-cublas-cu12` and
`nvidia-cudnn-cu12` (no system CUDA install). Without a usable GPU it runs on
the CPU in int8, slower, and says so once. The weights come from Hugging Face
on first use into ~/.freefall/models/faster-whisper-<size>.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import os
import sys
from pathlib import Path

VENDOR = "faster-whisper"
ALIASES = {"turbo": "large-v3-turbo", "": "large-v3-turbo"}
RATE = 16_000
# Whisper's stock lines for silence, noise and far-off voices. Never a
# request to this agent, so dropped even with voice behind them.
HALLUCINATIONS = {
    "you",
    "thank you",
    "thank you very much",
    "thanks",
    "thanks for watching",
    "thank you for watching",
    "merci d'avoir regardé cette vidéo",
    "bye",
    "bye bye",
}
MIN_LOGPROB = -1.0  # below this mean token log-probability Whisper was guessing


def is_gpu(spec: str) -> bool:
    return spec.split(":", 1)[0] == VENDOR


def size(spec: str) -> str:
    name = spec.split(":", 1)[1] if ":" in spec else ""
    return ALIASES.get(name, name)


def folder(spec: str) -> Path:
    from .local_speech import models_root

    return models_root() / f"faster-whisper-{size(spec)}"


def problem(spec: str) -> str | None:
    try:
        importlib.metadata.distribution("faster-whisper")
    except importlib.metadata.PackageNotFoundError:
        return (
            "faster-whisper is not installed. In the Freefall folder run: "
            '.venv\\Scripts\\python -m pip install -e ".[gpu-stt]"'
        )
    return None


# Words a desktop agent hears often that Whisper tends to mishear
# ("Windows Swift S", "lead code").
HOTWORDS = "Ctrl Shift Alt Win Tab Esc Enter Windows Chrome LinkedIn LeetCode Gmail YouTube screenshot"


def _cuda_dlls() -> None:
    """Put the pip-installed cuBLAS and cuDNN DLLs where CTranslate2 finds them."""
    if sys.platform != "win32":
        return
    for pkg in ("nvidia.cublas", "nvidia.cudnn", "nvidia.cuda_nvrtc"):
        try:
            spec = importlib.util.find_spec(pkg)
        except ModuleNotFoundError:
            continue
        for root in spec.submodule_search_locations if spec and spec.submodule_search_locations else []:
            bin_dir = os.path.join(root, "bin")
            if os.path.isdir(bin_dir):
                os.add_dll_directory(bin_dir)
                if bin_dir not in os.environ.get("PATH", ""):
                    os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")


class Model:
    def __init__(self, spec: str):
        _cuda_dlls()
        import numpy as np
        from faster_whisper import WhisperModel

        self.np, self.spec = np, spec
        root = folder(spec)
        root.mkdir(parents=True, exist_ok=True)
        try:
            self.model = WhisperModel(size(spec), device="cuda", compute_type="int8_float16", download_root=str(root))
            self.device = "cuda"
            # The first CUDA call compiles kernels: pay it now, not on the first sentence.
            self._recognize(np.zeros(RATE, np.float32), "en")
        except Exception as exc:  # no NVIDIA GPU, driver, or DLLs
            print(f"note: {spec} cannot use the GPU ({type(exc).__name__}: {exc}); running on the CPU", file=sys.stderr)
            self.model = WhisperModel(size(spec), device="cpu", compute_type="int8", download_root=str(root))
            self.device = "cpu"

    def _recognize(self, wave, lang: str | None) -> str:
        segments, _ = self.model.transcribe(
            wave,
            language=lang,
            beam_size=1,
            condition_on_previous_text=False,
            vad_filter=False,  # freefall's VAD already cut the utterance
            without_timestamps=True,
            hotwords=HOTWORDS if lang in (None, "en") else None,
        )
        segments = list(segments)
        if not segments:
            return ""
        if sum(seg.avg_logprob for seg in segments) / len(segments) < MIN_LOGPROB:
            return ""
        return " ".join(seg.text.strip() for seg in segments).strip()

    def transcribe(self, pcm: bytes, rate: int, language_hint: str = "") -> str:
        np = self.np
        wave = np.frombuffer(pcm[: len(pcm) // 2 * 2], np.int16).astype(np.float32) / 32768
        if rate != RATE and len(wave):
            at = np.arange(int(len(wave) * RATE / rate)) * rate / RATE
            wave = np.interp(at, np.arange(len(wave)), wave).astype(np.float32)
        if len(wave) < RATE // 10 or np.max(np.abs(wave)) < 0.001:
            return ""
        # Short commands make Whisper's language guess unreliable: English unless told.
        text = self._recognize(wave, language_hint or "en")
        if text.lower().strip(" .!?,") in HALLUCINATIONS:
            return ""
        letters = [c for c in text if c.isalpha()]
        foreign = sum(not c.isascii() for c in letters)
        if (language_hint or "en") == "en" and foreign >= 2 and foreign >= len(letters) / 10:
            return ""  # forced to English, another language comes out as gibberish
        return text
