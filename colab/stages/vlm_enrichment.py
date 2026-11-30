"""S5: Dynamic Multimodal VLM enrichment (v2.2: strict anti-false-positive family_issues,
unified family vocabulary, null/junk filtering, 3-image group landmark consensus, & Tier-3 vehicle voting).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import defaultdict
import json
from pathlib import Path
import re
from typing import Any, Callable

from colab.runtime_env import release_memory
from colab.stages.geocoder import is_road_or_address_only
from shared.rules_config import OrganizerRules
from shared.schemas import MediaItem, RuntimeInfo

ProgressCallback = Callable[[int, int, str], None]

_EXCLUDE_VEHICLE_LABELS = {"非自家車", "車展", "無", "none", "unknown", "other"}
_NULL_TOKENS = {"無", "無。", "沒有", "未知", "不明", "不詳", "none", "null", "n/a", "na", "-", "—", "無明顯招牌"}
_VALID_VISUAL_FAMILY_REASONS = ("小孩大哭", "明顯受傷", "物品摔碎", "激烈衝突")
_SLEEP_FALSE_POSITIVE_HINTS = ("睡覺", "睡著", "午睡", "小睡", "休息", "推車", "閉眼", "看起來", "不舒服", "發呆")
_GENERIC_PLACE_HINTS = {"購物中心", "商場", "賣場", "室內", "戶外", "室外", "街道", "馬路", "房間", "家裡", "家中"}

# In-process cache so multi-batch Colab runs reuse the loaded VLM weights without reloading
_VLM_BACKEND_CACHE: dict[tuple[str, str], VLMBackend] = {}


def clean_vlm_text(raw: Any, max_len: int = 24) -> str:
    """Strip punctuation/whitespace and return '' for literal '無'/'none'/'未知' placeholders."""
    text = str(raw or "").strip().strip("。.,!！?？;；:：\"'「」")
    if not text or text.lower() in _NULL_TOKENS:
        return ""
    return text[:max_len]


def is_meaningful_place_hint(hint: str) -> bool:
    """Keep only useful Chinese landmark/venue names; filter short English acronyms & generic words."""
    h = clean_vlm_text(hint, max_len=16)
    if not h or h in _GENERIC_PLACE_HINTS or is_road_or_address_only(h):
        return False
    # Reject noisy short ASCII logos/signs like 'JW', 'OK', 'NEW DONUTS!'
    has_cjk = bool(re.search(r"[\u4e00-\u9fff]", h))
    if not has_cjk:
        return False
    return len(h) >= 2


def normalize_memory_phrase(text: str, child_term: str = "小孩") -> str:
    """Normalize inconsistent child/activity synonyms so the entire album uses clean unified words."""
    s = clean_vlm_text(text, max_len=24)
    if not s:
        return ""
    # Remove any accidental leading '無' artifact
    if s.startswith("無") and len(s) >= 3 and not s.startswith(("無人", "無敵")):
        s = s[1:]
    # Strip noisy English/exclamation tokens accidentally prepended (e.g. 'JW兒童', 'NEW_DONUTS!')
    s = re.sub(r"^[A-Za-z0-9!_.\-\s]{1,14}(?=[\u4e00-\u9fff])", "", s).strip()

    replacements = [
        ("睡著的嬰兒", f"{child_term}睡覺"),
        ("睡著的寶寶", f"{child_term}睡覺"),
        ("使用電子產品", "看平板"),
        ("小朋友", child_term),
        ("兒童", child_term),
        ("孩子", child_term),
        ("幼童", child_term),
        ("嬰兒", child_term),
        ("寶寶", child_term),
        ("睡著", "睡覺"),
        ("午睡", "睡覺"),
        ("玩樂區", "遊戲區"),
        ("遊樂場", "遊戲區"),
        ("塑料袋", "塑膠袋"),
    ]
    for old, new in replacements:
        s = s.replace(old, new)
    # Collapse accidental doubled child_term (e.g. 小孩小孩 -> 小孩)
    s = s.replace(f"{child_term}{child_term}", child_term)
    return s.strip("_ ")[:22]


def validate_visual_family_issue(
    is_issue: bool,
    reason_raw: str,
    confidence: float,
    min_confidence: float = 0.85,
) -> tuple[bool, str]:
    """Enforce strict anti-false-positive rules: block sleeping/stroller misclassifications."""
    if not is_issue or confidence < min_confidence:
        return False, ""
    reason = clean_vlm_text(reason_raw, max_len=30)
    if not reason:
        return False, ""
    if any(fp in reason for fp in _SLEEP_FALSE_POSITIVE_HINTS):
        return False, ""
    for canonical in _VALID_VISUAL_FAMILY_REASONS:
        if canonical in reason:
            return True, canonical
    # Map obvious short synonyms to canonical labels, reject vague essays
    if "哭" in reason:
        return True, "小孩大哭"
    if "傷" in reason or "流血" in reason or "撞" in reason or "摔傷" in reason:
        return True, "明顯受傷"
    if "碎" in reason or "摔破" in reason or "摔壞" in reason:
        return True, "物品摔碎"
    if "吵架" in reason or "衝突" in reason or "推擠" in reason:
        return True, "激烈衝突"
    return False, ""


class VLMBackend(ABC):
    """Abstract interface for Colab multimodal VLM backends."""

    @abstractmethod
    def analyze_media(self, image_path: Path, is_video_sheet: bool) -> dict[str, Any]:
        """Return structured semantic dict for one media item."""

    @abstractmethod
    def identify_vehicle_cluster(self, image_paths: list[Path], known_garage: list[str]) -> str:
        """Return short vehicle model name, or '非自家車' / '車展' to exclude."""

    def identify_group_landmark(self, image_paths: list[Path], gps_hint: str) -> str:
        """Optional: inspect 2-3 group photos + GPS hint to infer a major landmark/mall/park name."""
        del image_paths, gps_hint
        return ""


class QwenVLBackend(VLMBackend):
    """Auto-selected Qwen2.5-VL (7B BF16 on L4/A100, 3B FP16 on T4), cached on Colab local SSD."""

    def __init__(self, model_id: str, quant: str, models_dir: Path, child_term: str = "小孩") -> None:
        del models_dir
        import os
        import tempfile
        import torch  # type: ignore
        from transformers import AutoProcessor, Qwen2_5_VLForConditionalGeneration  # type: ignore

        self.child_term = child_term
        colab_cache = Path("/content/hf_cache")
        cache_path = colab_cache if (colab_cache.parent.exists() and os.name != "nt") else Path(tempfile.gettempdir()) / "hf_cache"
        cache_path.mkdir(parents=True, exist_ok=True)
        cache_dir = str(cache_path)

        self.processor = AutoProcessor.from_pretrained(model_id, cache_dir=cache_dir)
        load_kwargs: dict[str, Any] = {
            "cache_dir": cache_dir,
            "device_map": "auto",
            "low_cpu_mem_usage": True,
        }
        if quant == "4bit":
            from transformers import BitsAndBytesConfig  # type: ignore

            load_kwargs["quantization_config"] = BitsAndBytesConfig(
                load_in_4bit=True,
                bnb_4bit_compute_dtype=torch.float16,
                bnb_4bit_quant_type="nf4",
            )
        elif quant == "fp16":
            load_kwargs["torch_dtype"] = torch.float16
        else:
            load_kwargs["torch_dtype"] = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16

        self.model = Qwen2_5_VLForConditionalGeneration.from_pretrained(model_id, **load_kwargs)
        self.model.eval()

    def _generate(self, image_paths: list[Path], prompt: str, max_new_tokens: int = 200) -> str:
        from PIL import Image
        import torch  # type: ignore

        pil_images = []
        for p in image_paths:
            with Image.open(p) as im:
                c = im.convert("RGB")
                c.thumbnail((768, 768))
                pil_images.append(c.copy())

        content: list[dict[str, Any]] = [{"type": "image", "image": im} for im in pil_images]
        content.append({"type": "text", "text": prompt})
        messages = [{"role": "user", "content": content}]
        text = self.processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = self.processor(text=[text], images=pil_images, padding=True, return_tensors="pt").to(
            self.model.device
        )
        with torch.inference_mode():
            out_ids = self.model.generate(**inputs, max_new_tokens=max_new_tokens, do_sample=False)
        trimmed = out_ids[:, inputs.input_ids.shape[1] :]
        return self.processor.batch_decode(trimmed, skip_special_tokens=True)[0].strip()

    @staticmethod
    def _extract_json(text: str) -> dict[str, Any]:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return {}
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            return {}

    def analyze_media(self, image_path: Path, is_video_sheet: bool) -> dict[str, Any]:
        kind = "這是一段家庭影片抽樣拼成的 2x2 畫面" if is_video_sheet else "這是一張家庭相簿照片"
        c = self.child_term
        prompt = (
            f"{kind}。請用繁體中文嚴格只輸出 JSON（沒有資訊就填 \"\" 空字串，禁止填「無」）：\n"
            '{"place_hint": "僅填明確中文場所名如木育森林、公園、餐廳，不確定或路過英文招牌請填\\"\\"", '
            f'"subject_tag": "2到7字具體畫面記憶點，小朋友一律稱『{c}』，例如{c}溜滑梯、{c}玩玩具、{c}睡覺、{c}爬繩索、小熊合照", '
            '"event_theme": "2到4字大主題如親子出遊、餐廳聚餐、騎車出遊、公園玩耍，不確定填\\"\\"", '
            '"keywords": ["3到5個繁體中文搜尋關鍵詞"], '
            '"indoor_like": true或false, '
            '"is_family_issue": true或false（嚴格規則：只有清楚看到『小孩大哭(張嘴流淚) / 明顯受傷 / 物品摔碎 / 激烈衝突』才為true；小孩睡覺、推車午睡、閉眼休息、發呆、微皺眉、正常玩耍吃飯一律必須為false！）, '
            '"family_issue_reason": "若is_family_issue為true只能從 小孩大哭 / 明顯受傷 / 物品摔碎 / 激烈衝突 四選一，否則填\\"\\"", '
            '"confidence": 0.0到1.0}'
        )
        raw = self._generate([image_path], prompt, max_new_tokens=200)
        parsed = self._extract_json(raw)
        place_hint = clean_vlm_text(parsed.get("place_hint", ""), max_len=16)
        subject_tag = normalize_memory_phrase(parsed.get("subject_tag", parsed.get("scene_tag", "")), c)
        event_theme = clean_vlm_text(parsed.get("event_theme", ""), max_len=12)
        kws_raw = parsed.get("keywords", [])
        keywords = [clean_vlm_text(k, 16) for k in kws_raw if clean_vlm_text(k, 16)][:8] if isinstance(kws_raw, list) else []
        return {
            "scene_tag": subject_tag or place_hint,
            "place_hint": place_hint if is_meaningful_place_hint(place_hint) else "",
            "subject_tag": subject_tag,
            "event_theme": event_theme,
            "keywords": keywords,
            "indoor_like": bool(parsed.get("indoor_like", False)),
            "is_family_issue": bool(parsed.get("is_family_issue", False)),
            "family_issue_reason": clean_vlm_text(parsed.get("family_issue_reason", ""), max_len=30),
            "confidence": float(parsed.get("confidence", 0.7)),
        }

    def identify_group_landmark(self, image_paths: list[Path], gps_hint: str) -> str:
        prompt = (
            f"這 {len(image_paths)} 張照片於同一天同地點拍攝，GPS 區域為「{gps_hint}」。"
            "請結合室內建築中庭配置、大型裝置（例如裕隆城大型兔子展、木育森林、誠品等）與台灣常見商場/公園/景點，"
            "判斷最明確的單一地標名稱（例如「新店裕隆城」、「大安森林公園」）。"
            '若無法確定具體地標請填 "" 空字串，嚴禁猜測或填馬路名。只輸出 JSON：{"landmark": ""}'
        )
        raw = self._generate(image_paths, prompt, max_new_tokens=64)
        parsed = self._extract_json(raw)
        cand = clean_vlm_text(parsed.get("landmark", ""), max_len=18)
        return "" if is_road_or_address_only(cand) else cand

    def identify_vehicle_cluster(self, image_paths: list[Path], known_garage: list[str]) -> str:
        garage_hint = "、".join(known_garage)
        prompt = (
            f"這幾張是同一時間段拍攝的車輛照片。使用者的歷代車庫參考包含：{garage_hint}。"
            "請判斷這是否是使用者的自家車或機車並給出簡短車款名稱（例如 CBR500R、Street Triple 675 等）。"
            "若明顯是路人車輛、車展或展示間車輛，請直接回覆「非自家車」或「車展」。"
            '嚴格只輸出 JSON：{"vehicle_name": "車款名稱或非自家車或車展"}'
        )
        raw = self._generate(image_paths, prompt, max_new_tokens=64)
        parsed = self._extract_json(raw)
        return clean_vlm_text(parsed.get("vehicle_name", "非自家車"), max_len=40)


def _pick_image_for_vlm(item: MediaItem, photos_root: Path, working_dir: Path) -> tuple[Path | None, bool]:
    if item.media_type == "video":
        if item.contact_sheet_rel:
            p = working_dir / item.contact_sheet_rel
            return (p if p.exists() else None), True
        return None, True
    if item.compare_thumb_rel:
        p = working_dir / item.compare_thumb_rel
        if p.exists():
            return p, False
    p = photos_root / item.relative_path
    return (p if p.exists() else None), False


def run_vlm_enrichment_stage(
    items: list[MediaItem],
    photos_root: Path,
    working_dir: Path,
    models_dir: Path,
    rules: OrganizerRules,
    runtime_info: RuntimeInfo,
    vlm_backend: VLMBackend | None = None,
    chunk_size: int = 2,
    on_progress: ProgressCallback | None = None,
) -> tuple[list[MediaItem], bool]:
    """Run VLM enrichment, strict family_issues gating, 3-image group landmark consensus, and Tier-3 vehicles."""
    targets = [it for it in items if it.is_kept_media]
    total = len(targets)

    if vlm_backend is None:
        if runtime_info.device != "cuda" or not runtime_info.selected_vlm_model:
            for it in targets:
                if it.vlm_status != "done":
                    it.vlm_status = "pending_gpu"
            return items, False
        cache_key = (runtime_info.selected_vlm_model, runtime_info.selected_vlm_quant)
        vlm_backend = _VLM_BACKEND_CACHE.get(cache_key)
        if vlm_backend is None:
            vlm_backend = QwenVLBackend(
                model_id=runtime_info.selected_vlm_model,
                quant=runtime_info.selected_vlm_quant,
                models_dir=models_dir,
                child_term=rules.child_term,
            )
            _VLM_BACKEND_CACHE[cache_key] = vlm_backend

    # 1. Per-item single-pass rich VLM extraction (flushes every `chunk_size=2` items for smooth progress!)
    for idx, item in enumerate(targets, start=1):
        if item.vlm_status == "done":
            continue
        img_path, is_sheet = _pick_image_for_vlm(item, photos_root, working_dir)
        if img_path is None:
            item.vlm_status = "skipped"
            continue

        result = vlm_backend.analyze_media(img_path, is_video_sheet=is_sheet)
        raw_hint = clean_vlm_text(result.get("place_hint", ""), max_len=16)
        item.place_hint = raw_hint if is_meaningful_place_hint(raw_hint) else ""
        item.subject_tag = normalize_memory_phrase(
            result.get("subject_tag") or result.get("scene_tag") or "", rules.child_term
        )
        item.event_theme = clean_vlm_text(result.get("event_theme", ""), max_len=12)

        kws_list = [clean_vlm_text(k, 16) for k in (result.get("keywords") or []) if clean_vlm_text(k, 16)]
        if raw_hint and raw_hint not in kws_list and not is_meaningful_place_hint(raw_hint):
            # Keep background signs like 'NEW DONUTS' in searchable keywords, NOT in filenames
            kws_list.append(raw_hint)
        if kws_list:
            item.keywords_json = json.dumps(list(dict.fromkeys(kws_list))[:10], ensure_ascii=False)

        item.scene_tag = item.subject_tag or item.place_hint

        if item.lat is None and result.get("indoor_like") is not None:
            item.indoor_like = bool(result["indoor_like"])
            if rules.enable_other_home_inference and item.indoor_like and not item.place_name:
                item.is_other_home = True
                item.place_name = "其他住家"

        conf = float(result.get("confidence", 0.0))
        valid_issue, canonical_reason = validate_visual_family_issue(
            bool(result.get("is_family_issue", False)),
            str(result.get("family_issue_reason", "")),
            confidence=conf,
            min_confidence=rules.family_issue_min_confidence,
        )
        if valid_issue:
            item.is_family_issue = True
            tag = f"vlm:{canonical_reason}"
            if tag not in item.family_issue_reason:
                item.family_issue_reason = (
                    f"{item.family_issue_reason};{tag}" if item.family_issue_reason else tag
                )

        item.vlm_confidence = conf
        item.vlm_status = "done"

        if idx % chunk_size == 0 or idx == total:
            release_memory()
            if on_progress:
                on_progress(idx, total, item.relative_path)

    # 2. Fast 3-image group landmark consensus (1 VLM call per event group whose GPS only gave a district)
    event_groups: dict[str, list[MediaItem]] = defaultdict(list)
    for item in targets:
        if item.event_group_id and not item.is_home and not item.is_custom_place and not item.vehicle_name:
            event_groups[item.event_group_id].append(item)

    for _gid, members in sorted(event_groups.items()):
        if len(members) < 2:
            continue
        current_geo = next((m.geo_place_name for m in members if m.geo_place_name), "")
        # Skip if Photon already gave a concrete landmark (like 裕隆城/公園/百貨/園區/樂園)
        if any(tok in current_geo for tok in ("城", "公園", "百貨", "園區", "樂園", "廣場", "館", "山", "湖", "寺")):
            continue
        if not current_geo:
            continue
        # Pick up to 3 representative photos (prioritize those with place_hint/landmarks & high quality)
        ranked = sorted(
            [m for m in members if m.media_type == "photo"],
            key=lambda m: (0 if m.place_hint else 1, -m.cull_score, m.relative_path),
        )
        rep_paths: list[Path] = []
        for m in ranked[:3]:
            p, _ = _pick_image_for_vlm(m, photos_root, working_dir)
            if p is not None:
                rep_paths.append(p)
        if not rep_paths:
            continue
        inferred = clean_vlm_text(vlm_backend.identify_group_landmark(rep_paths, current_geo), max_len=18)
        if inferred and not is_road_or_address_only(inferred):
            for m in members:
                if not m.is_home and not m.is_custom_place:
                    m.geo_place_name = inferred
                    m.place_name = inferred
        release_memory()

    # 3. Tier-3 Vehicle Group Voting (top 2-3 highest quality & largest vehicle box shots per cluster)
    clusters: dict[str, list[MediaItem]] = defaultdict(list)
    for item in items:
        if item.vehicle_tier3_candidate and item.vehicle_cluster_id and item.vehicle_tier == 0:
            clusters[item.vehicle_cluster_id].append(item)

    known_garage = [v.name for v in rules.bike_garage]
    for _cid, members in sorted(clusters.items()):
        ranked = sorted(
            members,
            key=lambda m: (-(m.yolo_vehicle_area_ratio * 100.0 + m.cull_score), m.relative_path),
        )
        rep_paths = []
        for m in ranked[:3]:
            p, _ = _pick_image_for_vlm(m, photos_root, working_dir)
            if p is not None:
                rep_paths.append(p)
        if not rep_paths:
            continue
        identified = clean_vlm_text(vlm_backend.identify_vehicle_cluster(rep_paths, known_garage), max_len=40)
        if identified and identified.lower() not in _EXCLUDE_VEHICLE_LABELS:
            for m in members:
                m.vehicle_name = identified
                m.vehicle_tier = 3
        release_memory()

    return items, True
