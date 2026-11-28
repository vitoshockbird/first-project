"""S2: Exact dedupe (SHA-256), dHash, cull_score (0-100), indoor_like, burst grouping & best_ref."""

from __future__ import annotations

from datetime import datetime
import hashlib
from pathlib import Path
from typing import Callable

from PIL import Image, ImageFilter, ImageOps, ImageStat

from colab.runtime_env import release_memory
from colab.stages.scan_metadata import save_resized_thumb
from shared.constants import DIR_THUMBS_COMPARE
from shared.rules_config import OrganizerRules
from shared.schemas import MediaItem

ProgressCallback = Callable[[int, int, str], None]


def compute_sha256(file_path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        while True:
            block = fh.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _flat_pixels(img: Image.Image) -> list[int]:
    if hasattr(img, "get_flattened_data"):
        return list(img.get_flattened_data())
    return list(img.getdata())


def compute_dhash(img: Image.Image, hash_size: int = 8) -> str:
    gray = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
    pixels = _flat_pixels(gray)
    bits = 0
    for row in range(hash_size):
        base = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | (1 if pixels[base + col] > pixels[base + col + 1] else 0)
    hex_len = (hash_size * hash_size) // 4
    return f"{bits:0{hex_len}x}"


def hamming_distance_hex(h1: str, h2: str) -> int:
    if not h1 or not h2 or len(h1) != len(h2):
        return 999
    return (int(h1, 16) ^ int(h2, 16)).bit_count()


def compute_cull_score_and_indoor(img: Image.Image) -> tuple[float, bool]:
    """Return (cull_score 0..100, indoor_like) on a standardized resolution image.

    - Sharpness: edge/Laplacian energy on max 1024px grayscale image so high-MP
      and low-MP cameras share the same scale.
    - Exposure penalty: penalizes severe underexposure (crushed blacks) and
      overexposure (blown highlights).
    - Indoor heuristic: checks upper-frame sky-blue ratio, warm-lighting bias,
      and overall luminance.
    """
    work = img.convert("RGB")
    work.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
    gray = work.convert("L")

    # 1. Sharpness via 3x3 Laplacian kernel energy (crop 2px border where Pillow leaves pixels unfiltered)
    lap_kernel = ImageFilter.Kernel((3, 3), (-1, -1, -1, -1, 8, -1, -1, -1, -1), scale=1, offset=128)
    edges = gray.filter(lap_kernel)
    if edges.width > 4 and edges.height > 4:
        edges = edges.crop((2, 2, edges.width - 2, edges.height - 2))
    edge_std = ImageStat.Stat(edges).stddev[0]
    # Map edge_std (~0..55+) smoothly onto 0..100
    sharpness_score = min(100.0, (edge_std / 35.0) * 100.0)

    # 2. Brightness & over/under exposure penalties
    mean_luma = ImageStat.Stat(gray).mean[0]
    hist = gray.histogram()
    total_px = max(1, sum(hist))
    dark_ratio = sum(hist[:12]) / total_px
    bright_ratio = sum(hist[244:]) / total_px

    penalty = 0.0
    if dark_ratio > 0.35:
        penalty += (dark_ratio - 0.35) * 60.0
    if bright_ratio > 0.25:
        penalty += (bright_ratio - 0.25) * 60.0
    if mean_luma < 28.0:
        penalty += (28.0 - mean_luma) * 0.8
    elif mean_luma > 235.0:
        penalty += (mean_luma - 235.0) * 1.2

    cull_score = round(max(0.0, min(100.0, sharpness_score - penalty)), 2)

    # 3. Indoor heuristic: check top 35% for daylight/sky blue vs warm/dim indoor light
    small = work.resize((64, 64), Image.Resampling.BILINEAR)
    top_band = small.crop((0, 0, 64, 22))
    r_m, g_m, b_m = ImageStat.Stat(small).mean
    tr, tg, tb = ImageStat.Stat(top_band).mean
    sky_like = (tb > tr + 14.0 and tb > 115.0) or (tr > 205 and tg > 205 and tb > 205)
    warm_dim = (mean_luma < 125.0 and r_m >= b_m - 2.0) or (r_m > b_m + 18.0 and mean_luma < 165.0)
    indoor_like = bool(warm_dim and not sky_like)
    return cull_score, indoor_like


def _parse_dt(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _compare_thumb_path(working_dir: Path, relative_path: str) -> tuple[str, Path]:
    stem = hashlib.sha1(relative_path.encode("utf-8")).hexdigest()[:16]
    rel = f"{DIR_THUMBS_COMPARE}/{stem}.webp"
    return rel, working_dir / rel


def run_dedupe_and_quality_stage(
    items: list[MediaItem],
    photos_root: Path,
    working_dir: Path,
    rules: OrganizerRules,
    chunk_size: int = 16,
    on_progress: ProgressCallback | None = None,
) -> list[MediaItem]:
    """Compute SHA-256, dHash, cull_score, indoor_like, burst grouping, and best_ref."""
    total = len(items)

    # 1. Per-item hash & visual quality analysis (resumable)
    for idx, item in enumerate(items, start=1):
        if item.s2_done:
            continue
        file_path = photos_root / item.relative_path
        if not file_path.exists():
            item.s2_done = True
            continue

        item.sha256 = compute_sha256(file_path)

        if item.media_type == "photo":
            try:
                with Image.open(file_path) as im:
                    im = ImageOps.exif_transpose(im)
                    item.dhash = compute_dhash(im)
                    score, indoor = compute_cull_score_and_indoor(im)
                    item.cull_score = score
                    item.indoor_like = indoor
            except Exception:
                item.cull_score = 0.0
                item.is_bad_quality = True
        else:
            # For MP4, evaluate indoor_like & visual score from sampled contact sheet if available
            sheet_path = working_dir / item.contact_sheet_rel if item.contact_sheet_rel else None
            if sheet_path and sheet_path.exists():
                try:
                    with Image.open(sheet_path) as sim:
                        score, indoor = compute_cull_score_and_indoor(sim)
                        item.cull_score = score
                        item.indoor_like = indoor
                except Exception:
                    item.cull_score = 50.0
            else:
                item.cull_score = 50.0

        item.s2_done = True
        if idx % chunk_size == 0 or idx == total:
            release_memory()
            if on_progress:
                on_progress(idx, total, item.relative_path)

    # 2. Exact duplicates by SHA-256 (first sorted relative_path kept)
    seen_sha: dict[str, MediaItem] = {}
    for item in sorted(items, key=lambda x: x.relative_path):
        item.is_exact_dup = False
        item.dup_of_path = ""
        item.burst_group_id = ""
        item.is_best_in_burst = 1
        item.best_ref_src = ""
        item.best_ref_score = 0.0
        item.is_bad_quality = False

        if not item.sha256:
            continue
        if item.sha256 in seen_sha:
            item.is_exact_dup = True
            item.dup_of_path = seen_sha[item.sha256].relative_path
            item.is_best_in_burst = 0
        else:
            seen_sha[item.sha256] = item

    # 3. Burst grouping for non-exact-duplicate photos sorted by taken_at
    photos = [it for it in items if not it.is_exact_dup and it.media_type == "photo"]
    photos.sort(key=lambda x: (x.taken_at or "9999", x.relative_path))

    burst_groups: list[list[MediaItem]] = []
    for photo in photos:
        if not burst_groups:
            burst_groups.append([photo])
            continue
        prev = burst_groups[-1][-1]
        anchor = burst_groups[-1][0]
        dt_curr = _parse_dt(photo.taken_at)
        dt_prev = _parse_dt(prev.taken_at)
        same_burst = False
        if dt_curr is not None and dt_prev is not None:
            delta_sec = abs((dt_curr - dt_prev).total_seconds())
            diff_prev = hamming_distance_hex(photo.dhash, prev.dhash)
            diff_anchor = hamming_distance_hex(photo.dhash, anchor.dhash)
            if (
                delta_sec <= rules.burst_seconds
                and diff_prev <= rules.hash_diff_threshold
                and diff_anchor <= rules.burst_anchor_max_diff
            ):
                same_burst = True
        if same_burst:
            burst_groups[-1].append(photo)
        else:
            burst_groups.append([photo])

    # 4. Select best photo in each burst, record best_ref_src/score, mark bad quality, create compare thumbs
    burst_seq = 0
    for group in burst_groups:
        max_score = max(p.cull_score for p in group)
        near_ties = [p for p in group if (max_score - p.cull_score) <= rules.near_tie_margin]
        best = max(near_ties, key=lambda p: (round(p.cull_score, 4), p.orig_name))

        is_multi_burst = len(group) > 1
        if is_multi_burst:
            burst_seq += 1
            gid = f"BURST_{burst_seq:04d}"
        else:
            gid = ""

        for member in group:
            member.burst_group_id = gid
            member.is_best_in_burst = 1 if member.relative_path == best.relative_path else 0
            member.best_ref_src = best.relative_path
            member.best_ref_score = best.cull_score
            if member.is_best_in_burst == 1 and member.cull_score < rules.blur_score_min:
                member.is_bad_quality = True

            # Generate higher-res 960px compare thumbnails for bursts & bad quality items
            if is_multi_burst or member.is_bad_quality:
                rel_cmp, abs_cmp = _compare_thumb_path(working_dir, member.relative_path)
                if not abs_cmp.exists():
                    src_file = photos_root / member.relative_path
                    if src_file.exists():
                        try:
                            with Image.open(src_file) as im:
                                im = ImageOps.exif_transpose(im)
                                save_resized_thumb(im, abs_cmp, max_side=960, quality=84)
                            member.compare_thumb_rel = rel_cmp
                        except Exception:
                            pass
                else:
                    member.compare_thumb_rel = rel_cmp

    if on_progress:
        on_progress(total, total, "done")
    return items
