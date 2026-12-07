"""Fast 2-stage MP4 audio scolding/conflict detector for `family_issues`.

Stage A (~0.1s/video): Extract 16kHz mono WAV via ffmpeg and scan peak RMS loudness (dBFS).
                       Silent / no-audio clips are skipped immediately.
Stage B (~1.0s/video): Lightweight GPU `faster-whisper` (small, vad_filter=True) transcribes
                       Traditional Chinese speech and matches `rules.audio_issue_keywords`.
Frees GPU VRAM immediately upon completion so Qwen2.5-VL gets full VRAM.
"""

from __future__ import annotations

import array
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Callable
import wave

from colab.runtime_env import release_memory
from shared.rules_config import OrganizerRules
from shared.schemas import MediaItem, RuntimeInfo

# Injectable transcriber for offline testing: (video_path) -> (transcript_text, peak_db)
AudioTranscriberFn = Callable[[Path], tuple[str, float]]


def _extract_wav_and_peak_db(video_path: Path, wav_path: Path) -> tuple[bool, float, bytes]:
    """Extract 16kHz mono 16-bit PCM WAV and return (ok, peak_dbfs, raw_pcm_bytes)."""
    if not shutil.which("ffmpeg"):
        return False, -90.0, b""
    proc = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(video_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "wav",
            str(wav_path),
        ],
        capture_output=True,
        check=False,
        timeout=25,
    )
    if proc.returncode != 0 or not wav_path.exists() or wav_path.stat().st_size < 1024:
        return False, -90.0, b""

    try:
        with wave.open(str(wav_path), "rb") as wf:
            n_frames = wf.getnframes()
            sr = wf.getframerate() or 16000
            raw = wf.readframes(n_frames)
        samples = array.array("h")
        samples.frombytes(raw)
        if not samples:
            return False, -90.0, b""

        step = max(1, sr // 2)  # 0.5s sliding windows
        peak_rms = 0.0
        for i in range(0, len(samples), step):
            chunk = samples[i : i + step]
            if not chunk:
                continue
            mean_sq = sum(s * s for s in chunk) / len(chunk)
            rms = math.sqrt(mean_sq) / 32768.0
            if rms > peak_rms:
                peak_rms = rms
        peak_db = round(20.0 * math.log10(max(peak_rms, 1e-6)), 1)
        return True, peak_db, raw
    except Exception:
        return False, -90.0, b""


def _build_faster_whisper_transcriber(device: str) -> AudioTranscriberFn:
    from faster_whisper import WhisperModel  # type: ignore
    import numpy as np  # type: ignore

    compute_type = "float16" if device == "cuda" else "int8"
    model = WhisperModel("small", device=device, compute_type=compute_type)

    def transcribe(video_path: Path) -> tuple[str, float]:
        with tempfile.TemporaryDirectory(prefix="mp4_audio_") as tmp:
            wav_path = Path(tmp) / "audio.wav"
            ok, peak_db, raw_pcm = _extract_wav_and_peak_db(video_path, wav_path)
            if not ok or peak_db < -42.0 or not raw_pcm:
                return "", peak_db
            # Pass pre-decoded 16kHz float32 NumPy waveform directly so faster-whisper bypasses PyAV av.open()!
            audio_np = np.frombuffer(raw_pcm, dtype=np.int16).astype(np.float32) / 32768.0
            segments, _info = model.transcribe(
                audio_np,
                language="zh",
                beam_size=1,
                vad_filter=True,
                initial_prompt="這是台灣家庭日常對話，請使用繁體中文轉錄。",
            )
            text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
            return text[:300], peak_db

    return transcribe


def run_audio_issues_stage(
    items: list[MediaItem],
    photos_root: Path,
    rules: OrganizerRules,
    runtime_info: RuntimeInfo,
    transcriber_fn: AudioTranscriberFn | None = None,
) -> list[MediaItem]:
    """Scan MP4 videos for scolding/shouting keywords and store transcripts for UI review."""
    if not rules.enable_audio_issue_detection:
        return items

    mp4_items = [
        it
        for it in items
        if it.media_type == "video" and not it.is_exact_dup and not it.audio_transcript
    ]
    if not mp4_items:
        return items

    if transcriber_fn is None:
        if runtime_info.device != "cuda":
            return items
        try:
            transcriber_fn = _build_faster_whisper_transcriber("cuda")
        except Exception as exc:
            print(f"[WARN] faster-whisper unavailable, skipping MP4 audio check: {exc}")
            return items

    keywords = [kw.strip() for kw in rules.audio_issue_keywords if kw.strip()]
    try:
        for item in mp4_items:
            video_path = photos_root / item.relative_path
            if not video_path.exists():
                continue
            try:
                transcript, peak_db = transcriber_fn(video_path)
            except Exception as exc:
                print(f"[WARN] Audio transcription failed for {item.relative_path}: {exc}")
                continue

            item.audio_transcript = transcript
            item.audio_peak_db = peak_db

            matched_kws = [kw for kw in keywords if kw in transcript]
            if matched_kws:
                item.is_family_issue = True
                item.is_kept_media = True
                reason = f"audio:語音衝突({matched_kws[0]})"
                if reason not in item.family_issue_reason:
                    item.family_issue_reason = (
                        f"{item.family_issue_reason};{reason}" if item.family_issue_reason else reason
                    )
    finally:
        transcriber_fn = None
        release_memory()

    return items
