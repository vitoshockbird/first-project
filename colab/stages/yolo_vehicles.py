"""S3: YOLO vehicle detection (motorcycle / car / truck / bicycle) with dynamic model loading."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from colab.runtime_env import release_memory
from shared.schemas import MediaItem, RuntimeInfo

ProgressCallback = Callable[[int, int, str], None]
# Optional injectable detector for offline testing: (image_path) -> (label, conf, area_ratio)
VehicleDetectorFn = Callable[[Path], tuple[str, float, float]]

# COCO vehicle class names
_VEHICLE_CLASS_NAMES = {"motorcycle", "car", "truck", "bus", "bicycle"}


def _build_ultralytics_detector(model_name: str, models_dir: Path, device: str) -> VehicleDetectorFn:
    from ultralytics import YOLO  # type: ignore

    models_dir.mkdir(parents=True, exist_ok=True)
    cached_weights = models_dir / model_name
    model_ref = str(cached_weights) if cached_weights.exists() else model_name
    model = YOLO(model_ref)
    # Persist downloaded weights into Drive models/ if newly fetched
    local_fetched = Path(model_name)
    if not cached_weights.exists() and local_fetched.exists():
        cached_weights.write_bytes(local_fetched.read_bytes())

    def detect(img_path: Path) -> tuple[str, float, float]:
        results = model.predict(source=str(img_path), device=device, verbose=False, conf=0.20)
        best_label = ""
        best_conf = 0.0
        best_area = 0.0
        for res in results:
            names = res.names or {}
            orig_h, orig_w = res.orig_shape
            img_area = max(1.0, float(orig_h * orig_w))
            if res.boxes is None:
                continue
            for box in res.boxes:
                cls_id = int(box.cls[0].item())
                label = str(names.get(cls_id, "")).lower()
                if label not in _VEHICLE_CLASS_NAMES:
                    continue
                conf = float(box.conf[0].item())
                x1, y1, x2, y2 = box.xyxy[0].tolist()
                area_ratio = max(0.0, (x2 - x1) * (y2 - y1)) / img_area
                # Prioritize motorcycle over car if both detected; otherwise largest conf*area
                score = conf * (1.25 if label == "motorcycle" else 1.0) * (0.5 + area_ratio)
                best_score = best_conf * (1.25 if best_label == "motorcycle" else 1.0) * (0.5 + best_area)
                if score > best_score:
                    best_label = label
                    best_conf = round(conf, 4)
                    best_area = round(area_ratio, 4)
        return best_label, best_conf, best_area

    return detect


def run_yolo_vehicles_stage(
    items: list[MediaItem],
    photos_root: Path,
    working_dir: Path,
    models_dir: Path,
    runtime_info: RuntimeInfo,
    detector_fn: VehicleDetectorFn | None = None,
    allow_cpu_yolo: bool = False,
    chunk_size: int = 16,
    on_progress: ProgressCallback | None = None,
) -> tuple[list[MediaItem], bool]:
    """Run YOLO vehicle detection on non-exact-duplicate items.

    Returns (items, completed_flag). If no GPU is available and no custom detector
    is injected (unless allow_cpu_yolo=True), returns completed_flag=False so the
    batch waits cleanly for a GPU session without writing shoddy results.
    """
    candidates = [it for it in items if not it.is_exact_dup]
    total = len(candidates)

    if detector_fn is None:
        if runtime_info.device != "cuda" and not allow_cpu_yolo:
            return items, False
        model_name = runtime_info.selected_yolo_model or "yolo11s.pt"
        device = "0" if runtime_info.device == "cuda" else "cpu"
        detector_fn = _build_ultralytics_detector(model_name, models_dir, device)

    for idx, item in enumerate(candidates, start=1):
        if item.s3_done:
            continue
        target_img: Path | None = None
        if item.media_type == "photo":
            cand_path = photos_root / item.relative_path
            target_img = cand_path if cand_path.exists() else None
        else:
            # For MP4, inspect the multi-frame contact sheet
            if item.contact_sheet_rel:
                sheet = working_dir / item.contact_sheet_rel
                target_img = sheet if sheet.exists() else None

        if target_img is not None:
            label, conf, area_ratio = detector_fn(target_img)
            item.yolo_has_vehicle = bool(label)
            item.yolo_vehicle_label = label
            item.yolo_vehicle_conf = conf
            item.yolo_vehicle_area_ratio = area_ratio

        item.s3_done = True
        if idx % chunk_size == 0 or idx == total:
            release_memory()
            if on_progress:
                on_progress(idx, total, item.relative_path)

    return items, True
