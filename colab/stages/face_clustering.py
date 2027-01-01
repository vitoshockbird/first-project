"""S3b: Multi-member Frequent Face Discovery, Incremental Clustering & Roster Resolution (v3.1).

Workflow designed for large family libraries & partial-member batches:
1. Automatically detects clear foreground faces in photos and video contact sheets (ignoring tiny
   distant crowd faces) via InsightFace `buffalo_l` (512-D ArcFace) on Colab GPU, or an injected
   detector, plus Google Takeout `people` sidecar tags.
2. Merges incrementally with `models/face_discovery.json` across batches so batches that only
   contain *some* family members still recognize known members and discover new ones cleanly.
3. Saves crisp 180x180 avatar crops in `thumbs/faces/` so the user can open the Local UI
   '常見人臉點名簿', check who to include, and type their name (e.g. 女兒 / 老婆 / 自己 / 阿公).
4. Supports multi-age cluster merging: naming two clusters (e.g. baby + toddler) '女兒' merges
   both into multi-prototype anchors for '女兒'.
5. Adds `face_quality_bonus` so burst-culling prefers clear frontal faces over blurry/turned heads.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Callable

from PIL import Image, ImageOps

from colab.runtime_env import release_memory
from colab.stages.dedupe_quality import elect_burst_winners_and_quality
from colab.stages.scan_metadata import save_resized_thumb
from shared.constants import (
    DIR_THUMBS_FACES,
    FILE_FACE_DISCOVERY,
    FILE_FACE_ROSTER,
)
from shared.rules_config import OrganizerRules, PersonProfile
from shared.schemas import FaceClusterInfo, MediaItem, RuntimeInfo, read_json, write_json_atomic

ProgressCallback = Callable[[int, int, str], None]


@dataclass
class DetectedFace:
    """Single detected face in an image or video contact sheet."""

    bbox: tuple[int, int, int, int]  # (x1, y1, x2, y2) in pixel coordinates
    det_score: float
    embedding: list[float]  # L2-normalized face embedding
    quality_score: float = 0.0  # Frontal clarity / open-eye bonus (0..15)


FaceDetectorFn = Callable[[Path], list[DetectedFace]]

_INSIGHTFACE_CACHE: dict[str, FaceDetectorFn] = {}


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 1e-9:
        return vec
    return [round(x / norm, 6) for x in vec]


def cosine_similarity(v1: list[float], v2: list[float]) -> float:
    if not v1 or not v2 or len(v1) != len(v2):
        return 0.0
    dot = sum(a * b for a, b in zip(v1, v2))
    n1 = math.sqrt(sum(a * a for a in v1))
    n2 = math.sqrt(sum(b * b for b in v2))
    if n1 <= 1e-9 or n2 <= 1e-9:
        return 0.0
    return dot / (n1 * n2)


def _average_embeddings(vectors: list[list[float]]) -> list[float]:
    if not vectors:
        return []
    dim = len(vectors[0])
    acc = [0.0] * dim
    valid = 0
    for v in vectors:
        if len(v) != dim:
            continue
        for i, val in enumerate(v):
            acc[i] += val
        valid += 1
    if valid == 0:
        return []
    return _l2_normalize([x / valid for x in acc])


def _build_insightface_detector(models_dir: Path, device: str) -> FaceDetectorFn | None:
    """Load InsightFace `buffalo_l` on CUDA/CPU if installed; return None cleanly if unavailable."""
    cache_key = f"{models_dir}:{device}"
    if cache_key in _INSIGHTFACE_CACHE:
        return _INSIGHTFACE_CACHE[cache_key]
    try:
        from insightface.app import FaceAnalysis  # type: ignore
        import numpy as np  # type: ignore
    except Exception:
        return None

    providers = (
        ["CUDAExecutionProvider", "CPUExecutionProvider"]
        if device == "cuda"
        else ["CPUExecutionProvider"]
    )
    root_dir = models_dir / "insightface"
    root_dir.mkdir(parents=True, exist_ok=True)
    try:
        # Load ONLY detection + recognition (skip 3 unused models: 1k3d68, 2d106det, genderage -> ~2.5x faster!)
        try:
            app = FaceAnalysis(
                name="buffalo_l",
                root=str(root_dir),
                providers=providers,
                allowed_modules=["detection", "recognition"],
            )
        except TypeError:
            app = FaceAnalysis(name="buffalo_l", root=str(root_dir), providers=providers)
        ctx_id = 0 if device == "cuda" else -1
        app.prepare(ctx_id=ctx_id, det_size=(640, 640))
    except Exception:
        return None

    def detect(img_path: Path) -> list[DetectedFace]:
        try:
            with Image.open(img_path) as im:
                rgb = ImageOps.exif_transpose(im).convert("RGB")
                w, h = rgb.size
                # Convert RGB -> BGR numpy array expected by InsightFace
                arr = np.asarray(rgb)[:, :, ::-1].copy()
        except Exception:
            return []

        raw_faces = app.get(arr)
        min_img_area = max(1.0, float(w * h))
        detected: list[DetectedFace] = []
        for f in raw_faces:
            score = float(getattr(f, "det_score", 0.0))
            if score < 0.58:
                continue
            box = getattr(f, "bbox", None)
            emb = getattr(f, "normed_embedding", None)
            if box is None or emb is None:
                continue
            x1, y1, x2, y2 = [int(round(float(v))) for v in box[:4]]
            bw, bh = max(0, x2 - x1), max(0, y2 - y1)
            # Filter tiny background crowd faces (< 34px or < 0.18% of image area)
            if bw < 34 or bh < 34 or (bw * bh) / min_img_area < 0.0018:
                continue
            area_bonus = min(6.0, ((bw * bh) / min_img_area) * 45.0)
            q_score = round(min(15.0, (score - 0.55) * 20.0 + area_bonus), 2)
            detected.append(
                DetectedFace(
                    bbox=(max(0, x1), max(0, y1), min(w, x2), min(h, y2)),
                    det_score=round(score, 4),
                    embedding=_l2_normalize([float(v) for v in emb.tolist()]),
                    quality_score=q_score,
                )
            )
        return detected

    _INSIGHTFACE_CACHE[cache_key] = detect
    return detect


def _crop_face_avatar(src_img_path: Path, bbox: tuple[int, int, int, int], dest_path: Path) -> bool:
    """Save a padded square 180x180 portrait thumbnail around `bbox`."""
    try:
        with Image.open(src_img_path) as im:
            rgb = ImageOps.exif_transpose(im).convert("RGB")
            w, h = rgb.size
            x1, y1, x2, y2 = bbox
            bw, bh = max(1, x2 - x1), max(1, y2 - y1)
            cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
            half = max(bw, bh) * 0.85  # generous head+shoulders context
            left = int(max(0, round(cx - half)))
            top = int(max(0, round(cy - half)))
            right = int(min(w, round(cx + half)))
            bottom = int(min(h, round(cy + half)))
            crop = rgb.crop((left, top, right, bottom))
            save_resized_thumb(crop, dest_path, max_side=180, quality=84)
            return True
    except Exception:
        return False


def _pick_source_for_face(item: MediaItem, photos_root: Path, working_dir: Path) -> Path | None:
    if item.media_type == "video":
        if item.contact_sheet_rel:
            p = working_dir / item.contact_sheet_rel
            return p if p.exists() else None
        return None
    if item.compare_thumb_rel:
        p = working_dir / item.compare_thumb_rel
        if p.exists():
            return p
    p = photos_root / item.relative_path
    return p if p.exists() else None


def resolve_item_person_names(
    cluster_ids: list[str],
    takeout_people: list[str],
    roster: list[PersonProfile],
) -> list[str]:
    """Map face cluster IDs + Google Takeout people tags to canonical user-chosen family names."""
    if not roster:
        return []

    cluster_to_person: dict[str, str] = {}
    alias_to_person: dict[str, str] = {}
    for prof in roster:
        pname = prof.name.strip()
        if not pname:
            continue
        alias_to_person[pname.lower()] = pname
        for cid in prof.cluster_ids:
            if cid.strip():
                cluster_to_person[cid.strip()] = pname
        for al in prof.google_people_aliases:
            if al.strip():
                alias_to_person[al.strip().lower()] = pname

    matched: list[str] = []
    for cid in cluster_ids:
        hit = cluster_to_person.get(cid)
        if hit and hit not in matched:
            matched.append(hit)
    for gname in takeout_people:
        hit = alias_to_person.get(gname.strip().lower())
        if hit and hit not in matched:
            matched.append(hit)
    return matched


def load_global_people_roster(models_dir: Path, rules: OrganizerRules) -> list[PersonProfile]:
    """Merge rules.people_roster with persistent Drive `models/face_roster.json` if present."""
    by_name: dict[str, PersonProfile] = {p.name: p for p in rules.people_roster if p.name.strip()}
    roster_file = models_dir / FILE_FACE_ROSTER
    if roster_file.exists():
        try:
            raw = read_json(roster_file)
            entries = raw.get("people_roster", raw) if isinstance(raw, dict) else raw
            if isinstance(entries, list):
                for item in entries:
                    if isinstance(item, dict) and item.get("name"):
                        prof = PersonProfile.from_dict(item)
                        if prof.name in by_name:
                            # Merge cluster_ids & aliases cleanly
                            existing = by_name[prof.name]
                            existing.cluster_ids = list(dict.fromkeys(existing.cluster_ids + prof.cluster_ids))
                            existing.google_people_aliases = list(
                                dict.fromkeys(existing.google_people_aliases + prof.google_people_aliases)
                            )
                            existing.include_in_highlights = prof.include_in_highlights
                            if prof.prototype_embeddings:
                                existing.prototype_embeddings = prof.prototype_embeddings
                        else:
                            by_name[prof.name] = prof
        except Exception:
            pass
    return list(by_name.values())


def run_face_clustering_stage(
    items: list[MediaItem],
    photos_root: Path,
    working_dir: Path,
    models_dir: Path,
    rules: OrganizerRules,
    runtime_info: RuntimeInfo,
    face_detector: FaceDetectorFn | None = None,
    chunk_size: int = 16,
    on_progress: ProgressCallback | None = None,
) -> tuple[list[MediaItem], list[FaceClusterInfo]]:
    """Detect faces, cluster incrementally across batches, fuse Takeout people tags, and map family names."""
    roster = load_global_people_roster(models_dir, rules)
    rules.people_roster = roster

    # Load previously discovered global clusters so IDs remain stable across batches!
    global_disc_path = models_dir / FILE_FACE_DISCOVERY
    clusters_by_id: dict[str, FaceClusterInfo] = {}
    if global_disc_path.exists():
        try:
            raw_disc = read_json(global_disc_path)
            if isinstance(raw_disc, list):
                for entry in raw_disc:
                    if isinstance(entry, dict) and entry.get("cluster_id"):
                        fc = FaceClusterInfo.from_dict(entry)
                        clusters_by_id[fc.cluster_id] = fc
        except Exception:
            pass

    # Also reload any batch-level face_discovery.json from an interrupted S3b run
    batch_disc_path = working_dir / FILE_FACE_DISCOVERY
    if batch_disc_path.exists():
        try:
            raw_bdisc = read_json(batch_disc_path)
            if isinstance(raw_bdisc, list):
                for entry in raw_bdisc:
                    if isinstance(entry, dict) and entry.get("cluster_id"):
                        fc = FaceClusterInfo.from_dict(entry)
                        if fc.cluster_id not in clusters_by_id:
                            clusters_by_id[fc.cluster_id] = fc
        except Exception:
            pass

    if face_detector is None:
        face_detector = _build_insightface_detector(models_dir, runtime_info.device)

    candidates = [it for it in items if not it.is_exact_dup and not it.is_near_dup and not it.is_screenshot]
    total = len(candidates)

    # Track per-cluster embeddings & candidate crop sources in this batch
    cluster_new_vecs: dict[str, list[list[float]]] = defaultdict(list)
    cluster_people_votes: dict[str, Counter[str]] = defaultdict(Counter)
    cluster_crop_candidates: dict[str, list[tuple[float, Path, tuple[int, int, int, int], str]]] = defaultdict(list)

    next_seq = 1
    for cid in clusters_by_id:
        if cid.startswith("FACE_") and cid[5:].isdigit():
            next_seq = max(next_seq, int(cid[5:]) + 1)

    sim_thresh = rules.face_match_cosine_threshold
    newly_processed = 0

    for idx, item in enumerate(candidates, start=1):
        # True mid-stage resume: skip items already face-clustered before a Colab disconnect!
        if item.s3b_face_done:
            if (idx % (chunk_size * 4) == 0 or idx == total) and on_progress:
                on_progress(idx, total, item.relative_path)
            continue

        newly_processed += 1
        try:
            takeout_people = [str(x) for x in json.loads(item.takeout_people_json or "[]") if x]
        except Exception:
            takeout_people = []

        item_cids: list[str] = []
        src_img = _pick_source_for_face(item, photos_root, working_dir)

        if face_detector is not None and src_img is not None:
            faces = face_detector(src_img)
            item.face_count = len(faces)
            item.face_quality_bonus = round(max((f.quality_score for f in faces), default=0.0), 2)

            for f in faces:
                best_cid = ""
                best_sim = -1.0
                # Match against existing global/batch face cluster centroids
                for cid, fc in clusters_by_id.items():
                    if not fc.centroid_embedding:
                        continue
                    sim = cosine_similarity(f.embedding, fc.centroid_embedding)
                    if sim >= sim_thresh and sim > best_sim:
                        best_sim = sim
                        best_cid = cid

                # Also check user's multi-age prototype embeddings in roster
                if not best_cid:
                    for prof in roster:
                        for proto in prof.prototype_embeddings:
                            sim = cosine_similarity(f.embedding, proto)
                            if sim >= sim_thresh and prof.cluster_ids:
                                best_cid = prof.cluster_ids[0]
                                break
                        if best_cid:
                            break

                if not best_cid:
                    best_cid = f"FACE_{next_seq:03d}"
                    next_seq += 1
                    clusters_by_id[best_cid] = FaceClusterInfo(
                        cluster_id=best_cid,
                        occurrence_count=0,
                        centroid_embedding=f.embedding,
                        first_seen_date=(item.taken_at or "")[:10],
                        last_seen_date=(item.taken_at or "")[:10],
                    )

                fc_obj = clusters_by_id[best_cid]
                fc_obj.occurrence_count += 1
                day_str = (item.taken_at or "")[:10]
                if day_str:
                    if not fc_obj.first_seen_date or day_str < fc_obj.first_seen_date:
                        fc_obj.first_seen_date = day_str
                    if not fc_obj.last_seen_date or day_str > fc_obj.last_seen_date:
                        fc_obj.last_seen_date = day_str

                cluster_new_vecs[best_cid].append(f.embedding)
                # Update running centroid smoothly so subsequent items in same batch match accurately
                if len(cluster_new_vecs[best_cid]) <= 25:
                    base_vecs = [fc_obj.centroid_embedding] + cluster_new_vecs[best_cid]
                    fc_obj.centroid_embedding = _average_embeddings(base_vecs)

                if len(faces) == 1 and len(takeout_people) == 1:
                    cluster_people_votes[best_cid][takeout_people[0]] += 1

                cluster_crop_candidates[best_cid].append((f.quality_score + item.cull_score * 0.1, src_img, f.bbox, item.relative_path))
                if best_cid not in item_cids:
                    item_cids.append(best_cid)

        elif takeout_people:
            # Pure Takeout metadata fallback when running without InsightFace GPU runtime
            for gname in takeout_people:
                safe_key = f"FACE_GP_{abs(hash(gname)) % 10000:04d}"
                if safe_key not in clusters_by_id:
                    clusters_by_id[safe_key] = FaceClusterInfo(
                        cluster_id=safe_key,
                        occurrence_count=0,
                        google_people_hint=gname,
                    )
                clusters_by_id[safe_key].occurrence_count += 1
                if item.grid_thumb_rel and len(clusters_by_id[safe_key].sample_thumbs) < 4:
                    clusters_by_id[safe_key].sample_thumbs.append(item.grid_thumb_rel)
                if safe_key not in item_cids:
                    item_cids.append(safe_key)
            item.face_count = max(item.face_count, len(takeout_people))

        item.face_cluster_ids_json = json.dumps(item_cids, ensure_ascii=False)
        resolved_names = resolve_item_person_names(item_cids, takeout_people, roster)
        item.person_names_json = json.dumps(resolved_names, ensure_ascii=False)
        item.s3b_face_done = True

        if idx % chunk_size == 0 or idx == total:
            if newly_processed % (chunk_size * 6) == 0:
                release_memory()
                # Checkpoint discovered face clusters incrementally so mid-stage resume preserves centroids
                try:
                    write_json_atomic(
                        batch_disc_path,
                        [c.to_dict() for c in clusters_by_id.values()],
                    )
                except Exception:
                    pass
            if on_progress:
                on_progress(idx, total, item.relative_path)

    # Re-elect burst winners if face_quality_bonus broke ties inside multi-shot bursts!
    burst_map: dict[str, list[MediaItem]] = defaultdict(list)
    singles: list[list[MediaItem]] = []
    for it in items:
        if it.media_type == "photo" and not it.is_exact_dup and not it.is_near_dup and not it.is_screenshot:
            if it.burst_group_id:
                burst_map[it.burst_group_id].append(it)
            else:
                singles.append([it])
    if burst_map:
        all_groups = list(burst_map.values()) + singles
        all_groups.sort(key=lambda g: (g[0].taken_at or "9999", g[0].relative_path))
        elect_burst_winners_and_quality(all_groups, photos_root, working_dir, rules)

    # Filter frequent clusters (>= min_occurrences OR named OR has Google people tag) & save avatar crops
    min_occ = max(1, rules.face_discovery_min_occurrences)
    named_cids = {cid for prof in roster for cid in prof.cluster_ids}
    cid_to_assigned = {cid: prof.name for prof in roster for cid in prof.cluster_ids}
    cid_to_hl = {cid: prof.include_in_highlights for prof in roster for cid in prof.cluster_ids}

    significant_clusters: list[FaceClusterInfo] = []
    for cid, fc in sorted(clusters_by_id.items(), key=lambda kv: (-kv[1].occurrence_count, kv[0])):
        if cluster_people_votes[cid] and not fc.google_people_hint:
            fc.google_people_hint = cluster_people_votes[cid].most_common(1)[0][0]
        if cid in cid_to_assigned:
            fc.assigned_name = cid_to_assigned[cid]
            fc.include_in_highlights = cid_to_hl.get(cid, True)

        if fc.occurrence_count < min_occ and cid not in named_cids and not fc.google_people_hint:
            continue

        # Generate up to 5 crisp avatar crops for this batch & global models/thumbs/faces/
        ranked_crops = sorted(cluster_crop_candidates.get(cid, []), key=lambda x: -x[0])[:5]
        new_thumbs: list[str] = list(fc.sample_thumbs)
        for k, (_sc, src_p, bbox, _rel) in enumerate(ranked_crops, start=1):
            rel_avatar = f"{DIR_THUMBS_FACES}/{cid}_{k}.jpg"
            batch_avatar = working_dir / rel_avatar
            global_avatar = models_dir / rel_avatar
            if _crop_face_avatar(src_p, bbox, batch_avatar):
                global_avatar.parent.mkdir(parents=True, exist_ok=True)
                try:
                    global_avatar.write_bytes(batch_avatar.read_bytes())
                except Exception:
                    pass
                if rel_avatar not in new_thumbs:
                    new_thumbs.append(rel_avatar)
        fc.sample_thumbs = new_thumbs[:6]
        significant_clusters.append(fc)

    # Persist discovered clusters to both batch working_dir and global Drive models_dir
    payload = [c.to_dict() for c in significant_clusters]
    write_json_atomic(working_dir / FILE_FACE_DISCOVERY, payload)
    write_json_atomic(global_disc_path, payload)
    release_memory()
    return items, significant_clusters
