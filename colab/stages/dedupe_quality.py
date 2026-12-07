"""S2: Exact dedupe (SHA-256 + GlobalDedupeDB), 16x16 perceptual pHash cross-compression dedupe,
Live Photo companion pairing, screenshot UI detection, cull_score, and burst grouping (v3.1)."""

from __future__ import annotations

from datetime import datetime
import hashlib
from pathlib import Path
import re
from typing import Callable

from PIL import Image, ImageFilter, ImageOps, ImageStat

from colab.runtime_env import release_memory
from colab.stages.scan_metadata import save_resized_thumb
from shared.constants import DIR_THUMBS_COMPARE
from shared.global_dedupe_db import GlobalDedupeDB
from shared.rules_config import OrganizerRules
from shared.schemas import MediaItem

ProgressCallback = Callable[[int, int, str], None]

_CLEAN_LIVE_STEM_RE = re.compile(r"(?:\.mp|[-_](?:已編輯|edited)|~\d+)$", re.IGNORECASE)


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


def compute_phash_16(img: Image.Image) -> str:
    """128-bit dual-axis perceptual gradient + mean-block hash resilient to JPEG/Google Photos recompression."""
    gray = img.convert("L").resize((17, 17), Image.Resampling.LANCZOS)
    px = _flat_pixels(gray)
    bits = 0
    # 64 bits horizontal gradient (8x8 subsampled) + 64 bits vertical gradient (8x8 subsampled) = 128 bits
    for r in range(0, 16, 2):
        for c in range(0, 16, 2):
            idx = r * 17 + c
            bits = (bits << 1) | (1 if px[idx] > px[idx + 1] else 0)
    for r in range(0, 16, 2):
        for c in range(0, 16, 2):
            idx = r * 17 + c
            bits = (bits << 1) | (1 if px[idx] > px[idx + 17] else 0)
    return f"{bits:032x}"


def hamming_distance_hex(h1: str, h2: str) -> int:
    if not h1 or not h2 or len(h1) != len(h2):
        return 999
    try:
        return (int(h1, 16) ^ int(h2, 16)).bit_count()
    except ValueError:
        return 999


def detect_visual_ui_screenshot(img: Image.Image, camera_model: str) -> bool:
    """Detect mobile screenshots whose filename was renamed (e.g. saved from LINE) by UI flat-color & aspect profile."""
    if camera_model.strip():
        return False
    w, h = img.size
    if w < 500 or h < 500:
        return False
    ratio = max(w, h) / max(1, min(w, h))
    # Typical modern smartphone vertical screen aspect ratios (19:9 .. 22:9)
    if not (2.02 <= ratio <= 2.32 and h > w):
        return False
    small = img.convert("RGB").resize((64, 128), Image.Resampling.NEAREST)
    # Count exact identical adjacent pixel rows (status bar / app header / solid UI background)
    px = _flat_pixels(small)
    flat_rows = 0
    for r in range(128):
        row_vals = px[r * 64 : (r + 1) * 64]
        if len(set(row_vals)) <= 3:
            flat_rows += 1
    return flat_rows >= 28


def compute_cull_score_and_indoor(img: Image.Image) -> tuple[float, bool, bool]:
    """Return (cull_score 0..100, indoor_like, is_pocket_or_blank_junk)."""
    work = img.convert("RGB")
    work.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
    gray = work.convert("L")

    lap_kernel = ImageFilter.Kernel((3, 3), (-1, -1, -1, -1, 8, -1, -1, -1, -1), scale=1, offset=128)
    edges = gray.filter(lap_kernel)
    if edges.width > 4 and edges.height > 4:
        edges = edges.crop((2, 2, edges.width - 2, edges.height - 2))
    edge_std = ImageStat.Stat(edges).stddev[0]
    sharpness_score = min(100.0, (edge_std / 35.0) * 100.0)

    mean_luma = ImageStat.Stat(gray).mean[0]
    luma_std = ImageStat.Stat(gray).stddev[0]
    hist = gray.histogram()
    total_px = max(1, sum(hist))
    dark_ratio = sum(hist[:12]) / total_px
    bright_ratio = sum(hist[244:]) / total_px

    # Detect pitch-black pocket shots or solid overexposed accidental triggers
    is_pocket_junk = bool((mean_luma < 14.0 and luma_std < 10.0) or (dark_ratio > 0.92 and edge_std < 4.0))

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

    small = work.resize((64, 64), Image.Resampling.BILINEAR)
    top_band = small.crop((0, 0, 64, 22))
    r_m, g_m, b_m = ImageStat.Stat(small).mean
    tr, tg, tb = ImageStat.Stat(top_band).mean
    sky_like = (tb > tr + 14.0 and tb > 115.0) or (tr > 205 and tg > 205 and tb > 205)
    warm_dim = (mean_luma < 125.0 and r_m >= b_m - 2.0) or (r_m > b_m + 18.0 and mean_luma < 165.0)
    indoor_like = bool(warm_dim and not sky_like)
    return cull_score, indoor_like, is_pocket_junk


def _parse_dt(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _compare_thumb_path(working_dir: Path, relative_path: str) -> tuple[str, Path]:
    stem = hashlib.sha1(relative_path.encode("utf-8")).hexdigest()[:16]
    rel = f"{DIR_THUMBS_COMPARE}/{stem}.jpg"
    return rel, working_dir / rel


def _ensure_compare_thumb(item: MediaItem, photos_root: Path, working_dir: Path) -> None:
    if item.media_type != "photo" or item.compare_thumb_rel:
        return
    rel_cmp, abs_cmp = _compare_thumb_path(working_dir, item.relative_path)
    if not abs_cmp.exists():
        src_file = photos_root / item.relative_path
        if src_file.exists():
            try:
                with Image.open(src_file) as im:
                    im = ImageOps.exif_transpose(im)
                    save_resized_thumb(im, abs_cmp, max_side=960, quality=84)
                item.compare_thumb_rel = rel_cmp
            except Exception:
                pass
    else:
        item.compare_thumb_rel = rel_cmp


def _normalize_live_stem(orig_name: str) -> str:
    stem = Path(orig_name).stem
    return _CLEAN_LIVE_STEM_RE.sub("", stem).lower()


def run_dedupe_and_quality_stage(
    items: list[MediaItem],
    photos_root: Path,
    working_dir: Path,
    rules: OrganizerRules,
    global_dedupe_db: GlobalDedupeDB | None = None,
    batch_id: str = "",
    chunk_size: int = 16,
    on_progress: ProgressCallback | None = None,
) -> list[MediaItem]:
    """Compute SHA-256, pHash, dHash, Live Photo pairs, screenshot heuristics, cull_score, and bursts."""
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
                    item.phash = compute_phash_16(im)
                    score, indoor, pocket_junk = compute_cull_score_and_indoor(im)
                    item.cull_score = score
                    item.indoor_like = indoor
                    if pocket_junk:
                        item.is_temp_junk = True
                    if not item.is_screenshot and detect_visual_ui_screenshot(im, item.camera_model):
                        item.is_screenshot = True
            except Exception:
                item.cull_score = 0.0
                item.is_bad_quality = True
        else:
            sheet_path = working_dir / item.contact_sheet_rel if item.contact_sheet_rel else None
            if sheet_path and sheet_path.exists():
                try:
                    with Image.open(sheet_path) as sim:
                        item.dhash = compute_dhash(sim)
                        item.phash = compute_phash_16(sim)
                        score, indoor, pocket_junk = compute_cull_score_and_indoor(sim)
                        item.cull_score = score
                        item.indoor_like = indoor
                        if pocket_junk or (0.0 < item.duration_sec < 1.15 and score < 16.0):
                            item.is_bad_quality = True
                            item.is_temp_junk = True
                except Exception:
                    item.cull_score = 50.0
            else:
                item.cull_score = 50.0

        item.s2_done = True
        if idx % chunk_size == 0 or idx == total:
            release_memory()
            if on_progress:
                on_progress(idx, total, item.relative_path)

    # 2. Exact duplicates (within-batch SHA-256 + Cross-Batch GlobalDedupeDB!)
    # Prefer clean original filenames (without _copy / (1) / 副本) as the canonical surviving copy!
    def _dup_sort_key(it: MediaItem) -> tuple[int, int, str]:
        low_stem = Path(it.orig_name).stem.lower()
        is_copy_like = 1 if ("copy" in low_stem or "副本" in low_stem or "(" in low_stem) else 0
        return (is_copy_like, len(it.orig_name), it.relative_path)

    seen_sha: dict[str, MediaItem] = {}
    for item in sorted(items, key=_dup_sort_key):
        item.is_exact_dup = False
        item.is_global_dup = False
        item.is_near_dup = False
        item.dup_of_path = ""
        item.burst_group_id = ""
        item.is_best_in_burst = 1
        item.best_ref_src = ""
        item.best_ref_score = 0.0
        if item.media_type == "photo":
            item.is_bad_quality = False
        item.is_live_companion = False
        item.live_pair_path = ""

        if not item.sha256:
            continue
        if global_dedupe_db is not None:
            prior = global_dedupe_db.check_exact_sha256(item.sha256, exclude_batch_id=batch_id)
            if prior is not None:
                item.is_exact_dup = True
                item.is_global_dup = True
                item.dup_of_path = str(prior.get("final_relative_path") or prior.get("batch_id") or "global_seen")
                item.is_best_in_burst = 0
                continue

        if item.sha256 in seen_sha:
            item.is_exact_dup = True
            item.dup_of_path = seen_sha[item.sha256].relative_path
            item.is_best_in_burst = 0
        else:
            seen_sha[item.sha256] = item

    # 2.5 Cross-compression perceptual near-duplicates (e.g. Google Photos / LINE compressed copy of same shot)
    non_exact = [it for it in items if not it.is_exact_dup]
    if global_dedupe_db is not None:
        for it in non_exact:
            near_hit = global_dedupe_db.check_near_duplicate(
                it, max_phash_diff=rules.near_dup_phash_max_diff, exclude_batch_id=batch_id
            )
            if near_hit is not None:
                # Keep locally in 99_待清理回收桶/01_轉檔壓縮次佳副本 if lower res, else mark near_dup
                prior_pixels = int(near_hit.get("width", 0)) * int(near_hit.get("height", 0))
                curr_pixels = it.width * it.height
                if curr_pixels <= prior_pixels or prior_pixels == 0:
                    it.is_near_dup = True
                    it.dup_of_path = str(near_hit.get("final_relative_path") or "global_seen")
                    it.is_best_in_burst = 0

    # Within-batch re-compressed copies (exact same second + near-zero pHash diff, e.g. original + compressed copy)
    active_by_type = sorted(
        [it for it in items if not it.is_exact_dup and not it.is_near_dup],
        key=lambda x: (
            x.media_type,
            (x.taken_at or "9999")[:19],
            -(x.width * x.height),
            -x.size_bytes,
            x.relative_path,
        ),
    )
    kept_anchors: list[MediaItem] = []
    for cand in active_by_type:
        dt_c = _parse_dt(cand.taken_at)
        if dt_c is None or not cand.phash:
            kept_anchors.append(cand)
            continue
        matched_superior: MediaItem | None = None
        for anc in reversed(kept_anchors[-12:]):
            if anc.media_type != cand.media_type or not anc.phash:
                continue
            dt_a = _parse_dt(anc.taken_at)
            if dt_a is None or abs((dt_c - dt_a).total_seconds()) > 1.0:
                continue
            if cand.media_type == "video" and abs(cand.duration_sec - anc.duration_sec) > 0.3:
                continue
            pdiff = hamming_distance_hex(cand.phash, anc.phash)
            # Only treat as re-compressed copy if visually almost identical (pHash <= 4) AND same timestamp (<= 1s)
            if pdiff <= min(4, rules.near_dup_phash_max_diff):
                matched_superior = anc
                break
        if matched_superior is not None:
            cand.is_near_dup = True
            cand.dup_of_path = matched_superior.relative_path
            cand.is_best_in_burst = 0
        else:
            kept_anchors.append(cand)

    # 2.8 iPhone Live Photo / Android Motion Photo companion video pairing (short <= 3.6s clip matching a photo)
    if rules.move_live_companions_to_trash:
        live_candidates = [
            it
            for it in items
            if it.media_type == "video"
            and not it.is_exact_dup
            and not it.is_near_dup
            and 0.1 < it.duration_sec <= rules.live_photo_max_duration_sec
        ]
        if live_candidates:
            still_photos = [it for it in items if it.media_type == "photo"]
            stills_by_stem: dict[str, list[MediaItem]] = {}
            for sp in still_photos:
                stills_by_stem.setdefault(_normalize_live_stem(sp.orig_name), []).append(sp)

            for vid in live_candidates:
                v_stem = _normalize_live_stem(vid.orig_name)
                v_dt = _parse_dt(vid.taken_at)
                paired: MediaItem | None = None
                for sp in stills_by_stem.get(v_stem, []):
                    s_dt = _parse_dt(sp.taken_at)
                    if v_dt is None or s_dt is None or abs((v_dt - s_dt).total_seconds()) <= 5.0:
                        paired = sp
                        break
                if paired is not None:
                    vid.is_live_companion = True
                    vid.live_pair_path = paired.dup_of_path if paired.is_exact_dup and paired.dup_of_path else paired.relative_path

    # 3. Burst grouping for non-duplicate, non-screenshot camera photos sorted by taken_at
    # (Screenshots are never burst-culled against each other because scrolling chat pages look dHash-similar!)
    photos = [
        it
        for it in items
        if not it.is_exact_dup and not it.is_near_dup and it.media_type == "photo" and not it.is_screenshot
    ]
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

    # 4. Select best photo in each burst (accounting for favorited + face_quality_bonus), mark bad quality
    elect_burst_winners_and_quality(burst_groups, photos_root, working_dir, rules)

    # Ensure screenshots also have 960px compare thumbs so VLM can read text sharply!
    for it in items:
        if it.is_screenshot and it.media_type == "photo" and not it.is_exact_dup:
            _ensure_compare_thumb(it, photos_root, working_dir)

    if on_progress:
        on_progress(total, total, "done")
    return items


def elect_burst_winners_and_quality(
    burst_groups: list[list[MediaItem]],
    photos_root: Path,
    working_dir: Path,
    rules: OrganizerRules,
) -> None:
    """Elect the sharpest / best-face / favorited frame per burst group."""
    burst_seq = 0
    for group in burst_groups:
        def _rank_score(p: MediaItem) -> float:
            fav_boost = 50.0 if p.is_favorited else 0.0
            return p.cull_score + p.face_quality_bonus + fav_boost

        max_score = max(_rank_score(p) for p in group)
        near_ties = [p for p in group if (max_score - _rank_score(p)) <= rules.near_tie_margin]
        best = max(near_ties, key=lambda p: (round(_rank_score(p), 4), p.orig_name))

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
            if (
                member.is_best_in_burst == 1
                and not member.is_favorited
                and (member.cull_score < rules.blur_score_min or member.is_temp_junk)
            ):
                member.is_bad_quality = True
            else:
                member.is_bad_quality = False

            if is_multi_burst or member.is_bad_quality:
                _ensure_compare_thumb(member, photos_root, working_dir)
