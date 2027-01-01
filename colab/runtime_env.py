"""Dynamic hardware detection, model auto-selection (Quality-First 7B VLM), rolling ETA, and memory hygiene."""

from __future__ import annotations

from collections import deque
import gc
import os
from pathlib import Path
import tempfile
import time

from shared.schemas import RuntimeInfo


def _detect_ram_gb() -> tuple[float, float]:
    try:
        import psutil  # type: ignore

        vm = psutil.virtual_memory()
        gb = 1024 ** 3
        return round(vm.total / gb, 2), round(vm.available / gb, 2)
    except Exception:
        pass

    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        values: dict[str, int] = {}
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split(":")
            if len(parts) == 2:
                key = parts[0].strip()
                num = parts[1].strip().split()[0]
                if num.isdigit():
                    values[key] = int(num)
        kb_per_gb = 1024 ** 2
        total = round(values.get("MemTotal", 0) / kb_per_gb, 2)
        avail = round(values.get("MemAvailable", values.get("MemFree", 0)) / kb_per_gb, 2)
        return total, avail

    return 0.0, 0.0


def _detect_gpu() -> tuple[str, str, float]:
    try:
        import torch  # type: ignore

        if torch.cuda.is_available():
            props = torch.cuda.get_device_properties(0)
            vram_gb = round(props.total_memory / (1024 ** 3), 2)
            return "cuda", str(props.name), vram_gb
    except Exception:
        pass
    return "cpu", "", 0.0


def select_model_plan(
    device: str,
    vram_gb: float,
    ram_available_gb: float,
    prefer_7b_on_t4: bool = True,
) -> tuple[int, str, str, str]:
    """Return (batch_size, yolo_model, vlm_model, vlm_quant) tailored to Colab hardware.

    v3.1 Quality-First upgrade:
    - On L4 / A100 (>= 20 GB VRAM): Qwen2.5-VL-7B-Instruct in BF16.
    - On T4 (14-16 GB VRAM): Qwen2.5-VL-7B-Instruct in NF4 4-bit (~6.2 GB VRAM) when
      `prefer_7b_on_t4=True`, delivering 7B reasoning accuracy safely within 12GB system RAM!
    """
    if device != "cuda":
        return 8, "", "", "cpu_skip"

    if vram_gb >= 20.0:
        batch_size = 24
        yolo_model = "yolo11m.pt"
        vlm_model = "Qwen/Qwen2.5-VL-7B-Instruct"
        vlm_quant = "bf16"
    elif vram_gb >= 12.0:
        batch_size = 12
        yolo_model = "yolo11s.pt"
        if prefer_7b_on_t4:
            vlm_model = "Qwen/Qwen2.5-VL-7B-Instruct"
            vlm_quant = "4bit"
        else:
            vlm_model = "Qwen/Qwen2.5-VL-3B-Instruct"
            vlm_quant = "fp16"
    else:
        batch_size = 8
        yolo_model = "yolo11n.pt"
        vlm_model = "Qwen/Qwen2.5-VL-3B-Instruct"
        vlm_quant = "4bit"

    if 0 < ram_available_gb < 5.0:
        batch_size = min(batch_size, 4)
    elif 0 < ram_available_gb < 8.0:
        batch_size = min(batch_size, 8)
    return batch_size, yolo_model, vlm_model, vlm_quant


def detect_runtime_info(prefer_7b_on_t4: bool = True) -> RuntimeInfo:
    """Inspect current Colab/local hardware and auto-select the best model stack."""
    device, gpu_name, vram_gb = _detect_gpu()
    ram_total_gb, ram_available_gb = _detect_ram_gb()
    batch_size, yolo_model, vlm_model, vlm_quant = select_model_plan(
        device, vram_gb, ram_available_gb, prefer_7b_on_t4=prefer_7b_on_t4
    )
    return RuntimeInfo(
        device=device,
        gpu_name=gpu_name,
        vram_gb=vram_gb,
        ram_total_gb=ram_total_gb,
        ram_available_gb=ram_available_gb,
        recommended_batch_size=batch_size,
        selected_yolo_model=yolo_model,
        selected_vlm_model=vlm_model,
        selected_vlm_quant=vlm_quant,
    )


def release_memory() -> None:
    """Explicitly reclaim Python and CUDA memory between stages and chunks."""
    gc.collect()
    try:
        import torch  # type: ignore

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def get_ephemeral_scratch_dir(batch_id: str) -> Path:
    """Use /content/tmp on Colab (fast local SSD) or OS temp locally."""
    colab_tmp = Path("/content/tmp")
    base = colab_tmp if colab_tmp.parent.exists() and os.name != "nt" else Path(tempfile.gettempdir())
    scratch = base / "photo_organizer" / batch_id
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch


class RollingETATracker:
    """Estimate smooth throughput and ETA using a sliding window of (timestamp, processed) samples."""

    def __init__(self, window_size: int = 50) -> None:
        self._samples: deque[tuple[float, int]] = deque(maxlen=window_size)
        self._started_at: float = time.monotonic()
        self._last_processed: int = 0

    def tick(self, processed: int | None = None) -> None:
        if processed is None:
            self._last_processed += 1
            processed = self._last_processed
        else:
            self._last_processed = processed
        self._samples.append((time.monotonic(), processed))

    def stats(self, processed: int, total: int) -> tuple[float, float | None]:
        """Return (items_per_sec, eta_seconds)."""
        if processed >= total:
            return 0.0, 0.0
        now = time.monotonic()
        if len(self._samples) >= 2:
            elapsed = self._samples[-1][0] - self._samples[0][0]
            count = self._samples[-1][1] - self._samples[0][1]
        else:
            elapsed = now - self._started_at
            count = processed
        if elapsed <= 0.001 or count <= 0:
            return 0.0, None
        rate = count / elapsed
        remaining = max(0, total - processed)
        return round(rate, 2), round(remaining / rate, 1)
