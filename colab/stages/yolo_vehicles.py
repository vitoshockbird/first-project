"""S3: Two-Wheeler ONLY detection (Scooter & Geared Motorcycle, excluding cars!) + Visual Signature (v3.1)."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Callable

from PIL import Image, ImageOps

from colab.runtime_env import release_memory
from colab.stages.scan_metadata import save_resized_thumb
from shared.constants import DIR_THUMBS_VEHICLES
from shared.schemas import MediaItem, RuntimeInfo

ProgressCallback = Callable[[int, int, str], None]
# Injectable detector for offline testing:
# Returns either (label, conf, area_ratio) OR (label, conf, area_ratio, bbox_xyxy)
VehicleDetectorFn = Callable[..., tuple]

# Strictly Two-Wheelers ONLY (in COCO, both scooters 速克達 and motorcycles 檔車/重機 map to 'motorcycle')
_TWO_WHEELER_CLASS_NAMES = {"motorcycle"}
_LEGACY_ALL_VEHICLE_CLASS_NAMES = {"motorcycle", "car", "truck", "bus", "bicycle"}


def compute_bike_visual_signature(img: Image.Image, bbox: tuple[int, int, int, int] | None = None) -> list[float]:
    """Compute a compact 48-dim L2-normalized paint-color + spatial-zone signature for a motorcycle crop.

    Captures fairing/tank color distribution (upper vs lower half, center vs outer) + aspect geometry
    so shots of the SAME scooter/motorcycle across days cluster tightly while different bikes separate!
    """
    rgb = ImageOps.exif_transpose(img).convert("RGB")
    w, h = rgb.size
    if bbox is not None:
        x1, y1, x2, y2 = bbox
        x1, y1 = max(0, min(w - 1, x1)), max(0, min(h - 1, y1))
        x2, y2 = max(x1 + 1, min(w, x2)), max(y1 + 1, min(h, y2))
        crop = rgb.crop((x1, y1, x2, y2))
    else:
        # Center 70% region fallback when detector didn't supply exact bbox
        mx, my = int(w * 0.15), int(h * 0.15)
        crop = rgb.crop((mx, my, max(mx + 1, w - mx), max(my + 1, h - my)))

    hsv = crop.convert("HSV").resize((32, 32), Image.Resampling.BILINEAR)
    pixels = list(hsv.get_flattened_data()) if hasattr(hsv, "get_flattened_data") else list(hsv.getdata())

    # Split into Upper zone (fairing/tank/windscreen) and Lower zone (wheels/exhaust/engine)
    # 12 Hue bins + 6 Saturation/Value bins + 6 neutral/metallic dark-white-silver bins = 24 dims per zone -> 48 dims
    vec = [0.0] * 48
    for idx, (hue, sat, val) in enumerate(pixels):
        zone_offset = 0 if idx < 512 else 24
        if val < 45:
            # Matte/gloss black
            vec[zone_offset + 18] += 1.2
        elif sat < 38 and val > 195:
            # Pearl white / bright silver
            vec[zone_offset + 19] += 1.2
        elif sat < 45:
            # Grey / titanium / metallic midtone
            bin_g = min(3, (val - 45) // 40)
            vec[zone_offset + 20 + bin_g] += 1.0
        else:
            # Smooth circular Hue soft-binning (0..256 wraps seamlessly around 0/360 red!)
            pos = (hue / 256.0) * 12.0
            b0 = int(pos) % 12
            b1 = (b0 + 1) % 12
            frac = pos - int(pos)
            vec[zone_offset + b0] += 1.35 * (1.0 - frac)
            vec[zone_offset + b1] += 1.35 * frac
            s_bin = min(2, int(sat * 3 / 256))
            v_bin = min(2, int(val * 3 / 256))
            vec[zone_offset + 12 + s_bin] += 0.5
            vec[zone_offset + 15 + v_bin] += 0.5

    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-9:
        return [0.0] * 48
    return [round(v / norm, 5) for v in vec]


def _build_ultralytics_detector(
    model_name: str,
    models_dir: Path,
    device: str,
    two_wheeler_only: bool = True,
) -> VehicleDetectorFn:
    from ultralytics import YOLO  # type: ignore

    allowed_classes = _TWO_WHEELER_CLASS_NAMES if two_wheeler_only else _LEGACY_ALL_VEHICLE_CLASS_NAMES
    models_dir.mkdir(parents=True, exist_ok=True)
    cached_weights = models_dir / model_name
    model_ref = str(cached_weights) if cached_weights.exists() else model_name
    model = YOLO(model_ref)
    local_fetched = Path(model_name)
    if not cached_weights.exists() and local_fetched.exists():
        cached_weights.write_bytes(local_fetched.read_bytes())

    def detect(img_path: Path) -> tuple[str, float, float, tuple[int, int, int, int] | None]:
        results = model.predict(source=str(img_path), device=device, verbose=False, conf=0.22)
        best_label = ""
        best_conf = 0.0
        best_area = 0.0
        best_bbox: tuple[int, int, int, int] | None = None
        distinct_bike_boxes = 0

        for res in results:
            names = res.names or {}
            orig_h, orig_w = res.orig_shape
            img_area = max(1.0, float(orig_h * orig_w))
            if res.boxes is None:
                continue
            for box in res.boxes:
                cls_id = int(box.cls[0].item())
                label = str(names.get(cls_id, "")).lower()
                if label not in allowed_classes:
                    continue
                conf = float(box.conf[0].item())
                x1, y1, x2, y2 = box.xyxy[0].tolist()
                area_ratio = max(0.0, (x2 - x1) * (y2 - y1)) / img_area
                if area_ratio >= 0.03 and conf >= 0.35:
                    distinct_bike_boxes += 1

                # Weight central subject framing higher than edge-clipped street traffic
                cx = ((x1 + x2) * 0.5) / max(1.0, float(orig_w))
                cy = ((y1 + y2) * 0.5) / max(1.0, float(orig_h))
                center_dist = math.hypot(cx - 0.5, cy - 0.5)
                center_weight = max(0.65, 1.15 - center_dist * 0.7)

                score = conf * (0.4 + area_ratio * 2.0) * center_weight
                best_score = best_conf * (0.4 + best_area * 2.0)
                if score > best_score:
                    best_label = label
                    best_conf = round(conf, 4)
                    best_area = round(area_ratio, 4)
                    best_bbox = (int(x1), int(y1), int(x2), int(y2))

        # Reject dense street-traffic / scooter-parking-row shots (>= 5 tiny scooters in one frame and main < 12%)
        if distinct_bike_boxes >= 5 and best_area < 0.12:
            return "", 0.0, 0.0, None
        return best_label, best_conf, best_area, best_bbox

    return detect


def run_yolo_vehicles_stage(
    items: list[MediaItem],
    photos_root: Path,
    working_dir: Path,
    models_dir: Path,
    runtime_info: RuntimeInfo,
    detector_fn: VehicleDetectorFn | None = None,
    allow_cpu_yolo: bool = False,
    two_wheeler_only: bool = True,
    chunk_size: int = 16,
    on_progress: ProgressCallback | None = None,
) -> tuple[list[MediaItem], bool]:
    """Run two-wheeler (`motorcycle`) detection + visual paint/shape signature extraction."""
    candidates = [it for it in items if not it.is_exact_dup and not it.is_near_dup and not it.is_screenshot]
    total = len(candidates)

    if detector_fn is None:
        if runtime_info.device != "cuda" and not allow_cpu_yolo:
            return items, False
        model_name = runtime_info.selected_yolo_model or "yolo11s.pt"
        device = "0" if runtime_info.device == "cuda" else "cpu"
        detector_fn = _build_ultralytics_detector(
            model_name, models_dir, device, two_wheeler_only=two_wheeler_only
        )

    allowed = _TWO_WHEELER_CLASS_NAMES if two_wheeler_only else _LEGACY_ALL_VEHICLE_CLASS_NAMES

    for idx, item in enumerate(candidates, start=1):
        if item.s3_done:
            continue
        target_img: Path | None = None
        if item.media_type == "photo":
            cand_path = photos_root / item.relative_path
            target_img = cand_path if cand_path.exists() else None
        else:
            if item.contact_sheet_rel:
                sheet = working_dir / item.contact_sheet_rel
                target_img = sheet if sheet.exists() else None

        if target_img is not None:
            raw_res = detector_fn(target_img)
            label = str(raw_res[0] or "").lower()
            conf = float(raw_res[1] or 0.0)
            area_ratio = float(raw_res[2] or 0.0)
            bbox = raw_res[3] if len(raw_res) >= 4 else None

            if label and label in allowed:
                item.yolo_has_vehicle = True
                item.yolo_vehicle_label = label
                item.yolo_vehicle_conf = conf
                item.yolo_vehicle_area_ratio = area_ratio
                try:
                    with Image.open(target_img) as im:
                        sig = compute_bike_visual_signature(im, bbox=bbox)
                        item.vehicle_signature_json = json.dumps(sig)
                        # Save 240px bike crop thumb for potential Vehicle Roster UI display
                        if conf >= 0.35 and area_ratio >= 0.04:
                            stem = hashlib.sha1(item.relative_path.encode("utf-8")).hexdigest()[:14]
                            vthumb_abs = working_dir / DIR_THUMBS_VEHICLES / f"{stem}.jpg"
                            if not vthumb_abs.exists():
                                rgb = ImageOps.exif_transpose(im).convert("RGB")
                                crop = rgb.crop(bbox) if bbox else rgb
                                save_resized_thumb(crop, vthumb_abs, max_side=240, quality=82)
                except Exception:
                    pass
            else:
                item.yolo_has_vehicle = False
                item.yolo_vehicle_label = ""
                item.yolo_vehicle_conf = 0.0
                item.yolo_vehicle_area_ratio = 0.0

        item.s3_done = True
        if idx % chunk_size == 0 or idx == total:
            release_memory()
            if on_progress:
                on_progress(idx, total, item.relative_path)

    return items, True
