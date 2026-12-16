"""S5: Dynamic Multimodal VLM enrichment (v3.1: Qwen2.5-VL-7B ready, screenshot 5-way sub-classifier,
expired temp-junk detector, audio-assisted video naming, anti-restaurant hallucination guard,
bidirectional consistency smoothing, and Two-Wheeler ONLY model identification).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import defaultdict
from datetime import datetime
import hashlib
import inspect
import json
import math
from pathlib import Path
import re
from typing import Any, Callable

from colab.runtime_env import release_memory
from colab.stages.geocoder import (
    is_road_or_address_only,
    is_utility_or_generic_building,
    normalize_landmark_title,
)
from shared.constants import (
    DIR_THUMBS_VEHICLES,
    FILE_VEHICLE_DISCOVERY,
    SCREENSHOT_CAT_BILLING,
    SCREENSHOT_CAT_CHAT,
    SCREENSHOT_CAT_ID_DOC,
    SCREENSHOT_CAT_INFO,
    SCREENSHOT_CAT_OTHER,
    SCREENSHOT_CAT_TEMP_JUNK,
)
from shared.rules_config import OrganizerRules
from shared.schemas import MediaItem, RuntimeInfo, read_json, write_json_atomic

ProgressCallback = Callable[[int, int, str], None]

_EXCLUDE_VEHICLE_LABELS = {"非自家車", "車展", "汽車", "四輪汽車", "路人車", "無", "none", "unknown", "other"}
_NULL_TOKENS = {"無", "無。", "沒有", "未知", "不明", "不詳", "none", "null", "n/a", "na", "-", "—", "無明顯招牌"}
_VALID_VISUAL_FAMILY_REASONS = ("小孩大哭", "明顯受傷", "物品摔碎", "激烈衝突")
_SLEEP_FALSE_POSITIVE_HINTS = ("睡覺", "睡著", "午睡", "小睡", "休息", "推車", "閉眼", "看起來", "不舒服", "發呆")
_DISTRESS_EVIDENCE_WORDS = (
    "大哭", "哭泣", "流淚", "眼淚", "淚水", "崩潰", "尖叫",
    "流血", "血跡", "傷口", "擦傷", "紅腫", "包紮", "瘀青", "OK繃", "摔傷", "跌倒受傷",
    "摔碎", "碎片", "破掉", "砸毀", "摔壞", "打翻碎",
    "爭吵", "吵架", "推擠", "拉扯", "怒吼", "生氣罵", "打架",
)
_CALM_REJECTION_WORDS = (
    "沒有明顯", "無明顯", "沒看到", "看不清", "並未", "並非", "沒有受傷", "沒有哭",
    "沒有大哭", "沒有眼淚", "無眼淚", "無淚水", "正常玩耍", "微笑", "開心", "笑著",
    "大笑", "笑到", "瞇眼", "眯眼", "張嘴笑", "興奮", "平靜", "睡覺", "午睡", "發呆",
)
_PRIVATE_HOME_ONLY_SUBJECT_WORDS = ("洗澡", "泡澡", "浴盆", "浴缸", "浴室", "刷牙", "穿睡衣")
_BIKE_SESSION_SUBJECT_CUES = (
    "機車", "摩托車", "重機", "檔車", "騎車", "騎行",
    "夜晚街道", "夜間停車場", "牌照", "手把", "附包", "標籤",
)
_CALM_SUBJECT_HINTS = ("玩耍", "玩玩具", "雕像前", "滑梯", "喝飲料", "睡覺", "微笑", "整理玩具", "看書")
_GENERIC_PLACE_HINTS = {"購物中心", "商場", "賣場", "室內", "戶外", "室外", "街道", "馬路", "房間", "家裡", "家中"}
_DINING_TOKENS = ("餐廳", "用餐", "聚餐", "食堂", "美食街", "飯廳")
_FOOD_EVIDENCE_WORDS = (
    "食物", "餐點", "餐具", "飲料", "菜單", "便當", "火鍋", "拉麵", "蛋糕", "麵包",
    "點心", "咖啡", "奶茶", "冰淇淋", "盤子", "碗", "筷子", "湯匙", "叉子", "漢堡",
    "披薩", "壽司", "燒肉", "牛排", "早午餐", "主餐", "湯品", "吃飯", "吃東西",
    "吃麵", "吃點心", "吃蛋糕", "吃冰", "喝飲料", "喝水", "喝湯",
)

# Deterministic screenshot keyword buckets (backs up VLM classification)
_SCREENSHOT_TEMP_JUNK_WORDS = (
    "驗證碼", "otp", "取貨碼", "取件碼", "取貨條碼", "停車格", "車位號碼", "車位照",
    "外送進度", "訂單配送中", "排隊號碼", "叫號單", "測速測試", "鬧鐘截圖", "鎖定畫面誤觸",
)
_SCREENSHOT_BILLING_WORDS = (
    "帳單", "收據", "發票", "訂單", "轉帳", "匯款", "刷卡", "交易明細", "付款成功",
    "結帳", "購物車", "蝦皮", "momo", "pchome", "繳費", "稅單", "報價單", "估價單",
)
_SCREENSHOT_CHAT_WORDS = (
    "對話", "聊天", "訊息", "群組", "line", "messenger", "whatsapp", "ig限動",
    "貼文截圖", "留言截圖", "朋友圈", "動態截圖",
)
_SCREENSHOT_ID_DOC_WORDS = (
    "身分證", "健保卡", "護照", "駕照", "行照", "戶口名簿", "合約", "契約", "保單",
    "診斷證明", "收據正本", "畢業證書", "獎狀", "存摺",
)
_SCREENSHOT_INFO_WORDS = (
    "課表", "聯絡簿", "學校通知", "幼兒園", "托嬰", "門診表", "掛號", "衛教",
    "疫苗", "食譜", "教學", "攻略", "筆記", "行程表", "地圖路線", "營業資訊",
)

_VALID_SCREENSHOT_CATS = {
    SCREENSHOT_CAT_BILLING,
    SCREENSHOT_CAT_CHAT,
    SCREENSHOT_CAT_INFO,
    SCREENSHOT_CAT_ID_DOC,
    SCREENSHOT_CAT_OTHER,
    SCREENSHOT_CAT_TEMP_JUNK,
}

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
    has_cjk = bool(re.search(r"[\u4e00-\u9fff]", h))
    if not has_cjk:
        return False
    return len(h) >= 2


def normalize_memory_phrase(text: str, child_term: str = "小孩") -> str:
    """Normalize inconsistent child/activity synonyms so the entire album uses clean unified words."""
    s = clean_vlm_text(text, max_len=24)
    if not s:
        return ""
    if s.startswith("無") and len(s) >= 3 and not s.startswith(("無人", "無敵")):
        s = s[1:]
    s = re.sub(r"^[A-Za-z0-9!_.\-\s]{1,14}(?=[\u4e00-\u9fff])", "", s).strip()

    pre_replacements = [
        ("嬰兒推車", "推車"),
        ("寶寶推車", "推車"),
        ("兒童推車", "推車"),
        ("嬰兒車", "推車"),
        ("兒童車", "推車"),
        ("小孩車", "推車"),
        ("兒童餐椅", "餐椅"),
        ("兒童遊戲區", "__KIDS_ZONE__"),
        ("兒童樂園", "__KIDS_PARK__"),
    ]
    for old, new in pre_replacements:
        s = s.replace(old, new)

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
    s = s.replace("__KIDS_ZONE__", "兒童遊戲區").replace("__KIDS_PARK__", "兒童樂園")
    s = s.replace(f"{child_term}{child_term}", child_term)
    return s.strip("_ ")[:22]


def classify_screenshot_category(
    raw_vlm_category: str,
    subject_tag: str,
    keywords: list[str],
    orig_name: str = "",
) -> str:
    """Resolve screenshot sub-category via VLM structured field + deterministic keyword rules."""
    cat = clean_vlm_text(raw_vlm_category, max_len=20).lower()
    joined = " ".join([subject_tag or "", *(keywords or []), orig_name or ""]).lower()

    if cat == SCREENSHOT_CAT_TEMP_JUNK or any(w in joined for w in _SCREENSHOT_TEMP_JUNK_WORDS):
        return SCREENSHOT_CAT_TEMP_JUNK
    if cat == SCREENSHOT_CAT_ID_DOC or any(w in joined for w in _SCREENSHOT_ID_DOC_WORDS):
        return SCREENSHOT_CAT_ID_DOC
    if cat == SCREENSHOT_CAT_BILLING or any(w in joined for w in _SCREENSHOT_BILLING_WORDS):
        return SCREENSHOT_CAT_BILLING
    if cat == SCREENSHOT_CAT_CHAT or any(w in joined for w in _SCREENSHOT_CHAT_WORDS):
        return SCREENSHOT_CAT_CHAT
    if cat == SCREENSHOT_CAT_INFO or any(w in joined for w in _SCREENSHOT_INFO_WORDS):
        return SCREENSHOT_CAT_INFO
    if cat in _VALID_SCREENSHOT_CATS:
        return cat
    return SCREENSHOT_CAT_OTHER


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
    if "哭" in reason:
        return True, "小孩大哭"
    if "傷" in reason or "流血" in reason or "撞" in reason or "摔傷" in reason:
        return True, "明顯受傷"
    if "碎" in reason or "摔破" in reason or "摔壞" in reason:
        return True, "物品摔碎"
    if "吵架" in reason or "衝突" in reason or "推擠" in reason:
        return True, "激烈衝突"
    return False, ""


def validate_verified_family_issue(
    confirmed: bool,
    reason_raw: str,
    evidence_raw: str,
    issue_confidence: float,
    subject_tag: str = "",
    min_confidence: float = 0.90,
) -> tuple[bool, str]:
    """Strict 2nd-stage visual gate: require explicit distress evidence and reject calm-scene contradictions."""
    if not confirmed or issue_confidence < min_confidence:
        return False, ""
    ok, canonical = validate_visual_family_issue(
        True, reason_raw, confidence=issue_confidence, min_confidence=min_confidence
    )
    if not ok:
        return False, ""

    evidence = clean_vlm_text(evidence_raw, max_len=120)
    if not evidence:
        return False, ""
    if any(fp in evidence for fp in _CALM_REJECTION_WORDS):
        return False, ""
    if any(fp in evidence for fp in _SLEEP_FALSE_POSITIVE_HINTS):
        return False, ""
    has_distress = any(w in evidence for w in _DISTRESS_EVIDENCE_WORDS)
    if not has_distress:
        return False, ""

    if any(calm in (subject_tag or "") for calm in _CALM_SUBJECT_HINTS) and issue_confidence < 0.94:
        return False, ""
    return True, canonical


def _has_dining_token(text: str) -> bool:
    return any(tok in (text or "") for tok in _DINING_TOKENS)


def sanitize_dining_hallucination(
    place_hint: str,
    subject_tag: str,
    event_theme: str,
    keywords: list[str],
    has_food_or_dining: bool | None = None,
    child_term: str = "小孩",
) -> tuple[str, str, str]:
    """Strip false-positive '餐廳/用餐' guesses caused by warm wood cabinets/tables when no actual food exists."""
    joined_evidence = " ".join([subject_tag or "", *(keywords or [])])
    has_food_evidence = any(w in joined_evidence for w in _FOOD_EVIDENCE_WORDS)
    confirmed_dining = (has_food_or_dining is True and has_food_evidence) or (
        has_food_or_dining is None and has_food_evidence
    )
    if confirmed_dining:
        return place_hint, subject_tag, event_theme

    clean_hint = "" if _has_dining_token(place_hint) else place_hint
    clean_theme = "" if _has_dining_token(event_theme) else event_theme
    vague_dining_subjects = {
        "餐廳",
        "用餐",
        "餐廳用餐",
        f"{child_term}在餐廳",
        f"{child_term}用餐",
        "小孩在餐廳",
        "小孩用餐",
        "在餐廳",
    }
    clean_subj = "" if (subject_tag in vague_dining_subjects or _has_dining_token(subject_tag)) else subject_tag
    return clean_hint, clean_subj, clean_theme


def _parse_iso_dt(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _dhash_distance(h1: str, h2: str) -> int | None:
    if not h1 or not h2 or len(h1) != len(h2):
        return None
    try:
        return (int(h1, 16) ^ int(h2, 16)).bit_count()
    except ValueError:
        return None


def apply_temporal_consistency(items: list[MediaItem], child_term: str = "小孩") -> None:
    """Bidirectional temporal smoothing within each event group to keep adjacent shots/videos consistent."""
    generic_subjects = {
        "",
        "紀錄",
        f"{child_term}在拍照",
        f"{child_term}拍照",
        f"{child_term}在餐廳",
        f"{child_term}用餐",
        f"{child_term}活動",
        "小孩在拍照",
        "小孩活動",
    }

    groups: dict[str, list[MediaItem]] = defaultdict(list)
    for it in items:
        if it.is_kept_media and it.event_group_id and not it.is_screenshot:
            groups[it.event_group_id].append(it)

    for _gid, members in groups.items():
        if len(members) < 2:
            continue
        ordered = sorted(members, key=lambda x: (x.taken_at or "9999", x.relative_path))
        dts = [_parse_iso_dt(m.taken_at) for m in ordered]

        for idx, it in enumerate(ordered):
            if not _has_dining_token(it.place_hint) or dts[idx] is None:
                continue
            near_dining = 0
            near_non_dining = 0
            best_neighbor_hint = ""
            best_hint_delta = 999999.0
            for j, other in enumerate(ordered):
                if j == idx or dts[j] is None:
                    continue
                delta = abs((dts[idx] - dts[j]).total_seconds())  # type: ignore[operator]
                if delta > 180.0:
                    continue
                if _has_dining_token(other.place_hint) or _has_dining_token(other.event_theme):
                    near_dining += 1
                else:
                    near_non_dining += 1
                    if other.place_hint and delta < best_hint_delta and (
                        other.subject_tag == it.subject_tag or delta <= 45.0
                    ):
                        best_neighbor_hint = other.place_hint
                        best_hint_delta = delta
            if near_dining == 0 and near_non_dining >= 1:
                it.place_hint = best_neighbor_hint
                if _has_dining_token(it.event_theme):
                    it.event_theme = ""

        for idx, it in enumerate(ordered):
            if it.subject_tag not in generic_subjects or dts[idx] is None:
                continue
            best_subj = ""
            best_hint = ""
            best_score = 999999.0
            for j, other in enumerate(ordered):
                if j == idx or dts[j] is None:
                    continue
                if other.subject_tag in generic_subjects or _has_dining_token(other.subject_tag):
                    continue
                delta = abs((dts[idx] - dts[j]).total_seconds())  # type: ignore[operator]
                if delta > 240.0:
                    continue
                both_videos = it.media_type == "video" and other.media_type == "video"
                d_dist = _dhash_distance(it.dhash, other.dhash)
                same_visual = d_dist is not None and d_dist <= 22
                tight_gap = delta <= 60.0 and it.indoor_like == other.indoor_like
                if not (both_videos or same_visual or tight_gap):
                    continue
                score = delta - (40.0 if both_videos else 0.0)
                if score < best_score:
                    best_score = score
                    best_subj = other.subject_tag
                    best_hint = other.place_hint
            if best_subj:
                it.subject_tag = best_subj
                if not it.place_hint and best_hint and "公園" not in best_hint:
                    it.place_hint = best_hint

        for idx, it in enumerate(ordered):
            if not it.place_hint and it.subject_tag and dts[idx] is not None:
                for j, other in enumerate(ordered):
                    if j == idx or dts[j] is None or not other.place_hint or "公園" in other.place_hint:
                        continue
                    delta = abs((dts[idx] - dts[j]).total_seconds())  # type: ignore[operator]
                    if delta <= 45.0 and other.subject_tag == it.subject_tag:
                        it.place_hint = other.place_hint
                        break
            it.scene_tag = it.subject_tag or it.place_hint


class VLMBackend(ABC):
    """Abstract interface for Colab multimodal VLM backends."""

    @abstractmethod
    def analyze_media(
        self,
        image_path: Path,
        is_video_sheet: bool,
        prev_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return structured semantic dict for one media item."""

    def analyze_media_batch(
        self,
        batch_specs: list[tuple[Path, bool, dict[str, Any] | None]],
    ) -> list[dict[str, Any]]:
        """Batch-analyze multiple media items; defaults to sequential `analyze_media` for custom backends."""
        accepts_ctx = "prev_context" in inspect.signature(self.analyze_media).parameters
        out: list[dict[str, Any]] = []
        for img_p, is_sheet, prev_ctx in batch_specs:
            if accepts_ctx:
                out.append(self.analyze_media(img_p, is_video_sheet=is_sheet, prev_context=prev_ctx))
            else:
                out.append(self.analyze_media(img_p, is_video_sheet=is_sheet))
        return out

    @abstractmethod
    def identify_vehicle_cluster(self, image_paths: list[Path], known_garage: list[str]) -> str:
        """Return short two-wheeler model name, or '非自家車' / '車展' to exclude."""

    def identify_group_landmark(self, image_paths: list[Path], gps_hint: str) -> str:
        del image_paths, gps_hint
        return ""

    def verify_family_issue(self, image_path: Path, suspected_reason: str, subject_tag: str) -> dict[str, Any]:
        del image_path, subject_tag
        return {
            "confirmed": True,
            "reason": suspected_reason,
            "evidence": suspected_reason,
            "issue_confidence": 0.95,
        }


class QwenVLBackend(VLMBackend):
    """Auto-selected Qwen2.5-VL-7B (BF16 on L4/A100, 4-bit NF4 on T4) with SDPA & GPU Mini-Batching."""

    def __init__(self, model_id: str, quant: str, models_dir: Path, child_term: str = "小孩") -> None:
        del models_dir
        import os
        import tempfile
        import torch  # type: ignore
        from transformers import AutoProcessor, Qwen2_5_VLForConditionalGeneration  # type: ignore

        self.child_term = child_term
        colab_cache = Path("/content/hf_cache")
        cache_path = (
            colab_cache
            if (colab_cache.parent.exists() and os.name != "nt")
            else Path(tempfile.gettempdir()) / "hf_cache"
        )
        cache_path.mkdir(parents=True, exist_ok=True)
        cache_dir = str(cache_path)

        # Bound visual token count (224..560 patches) so 7B attention runs 2.5x faster with full sign/action clarity
        self.processor = AutoProcessor.from_pretrained(
            model_id,
            cache_dir=cache_dir,
            min_pixels=224 * 28 * 28,
            max_pixels=560 * 28 * 28,
        )
        if hasattr(self.processor, "tokenizer") and self.processor.tokenizer is not None:
            self.processor.tokenizer.padding_side = "left"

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

        try:
            self.model = Qwen2_5_VLForConditionalGeneration.from_pretrained(
                model_id, attn_implementation="sdpa", **load_kwargs
            )
        except Exception:
            self.model = Qwen2_5_VLForConditionalGeneration.from_pretrained(model_id, **load_kwargs)
        self.model.eval()

    @staticmethod
    def _load_resized_rgb(path: Path, max_side: int = 560) -> Any:
        from PIL import Image, ImageOps

        with Image.open(path) as im:
            c = ImageOps.exif_transpose(im).convert("RGB")
            c.thumbnail((max_side, max_side), Image.Resampling.BILINEAR)
            return c.copy()

    def _generate(self, image_paths: list[Path], prompt: str, max_new_tokens: int = 160) -> str:
        import torch  # type: ignore

        pil_images = [self._load_resized_rgb(p, max_side=640) for p in image_paths]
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

    def _build_media_prompt(self, is_video_sheet: bool, prev_context: dict[str, Any] | None = None) -> str:
        kind = "這是一段家庭影片抽樣拼成的 2x2 畫面" if is_video_sheet else "這是一張相簿影像"
        c = self.child_term
        context_note = ""
        if prev_context:
            prev_parts = [p for p in (prev_context.get("place_hint"), prev_context.get("subject_tag")) if p]
            audio_hint = str(prev_context.get("audio_hint", "") or "").strip()
            notes: list[str] = []
            if prev_parts:
                delta_s = int(prev_context.get("delta_sec", 0))
                notes.append(f"{delta_s} 秒前同地剛拍過「{' / '.join(prev_parts)}」")
            if audio_hint:
                notes.append(f"本段影片語音提到：「{audio_hint[:45]}」")
            if notes:
                context_note = f"\n（輔助脈絡：{'；'.join(notes)}。）"

        return (
            f"{kind}。{context_note}\n"
            "請用繁體中文嚴格只輸出 JSON（沒有資訊就填 \"\" 空字串，禁止填「無」）：\n"
            '{"is_screenshot_or_doc": true或false（手機螢幕截圖、網購訂單、對話畫面、翻拍帳單/證件/車位號碼牌為true，一般攝影照片為false）, '
            '"screenshot_category": "若is_screenshot_or_doc為true，從 billing / chat / parenting_info / id_contract / temp_junk / other_screen 六選一，否則填\\"\\"", '
            '"is_useless_junk": true或false（口袋誤觸全黑、純地板/鞋子誤觸、嚴重失焦廢片、或一次性車位號碼牌為true，正常照片一律false）, '
            '"has_food_or_dining": true或false（只有清楚看到真實食物、飲料、餐具、菜單或正在進食才為true；木頭展示櫃、玩具桌一律false）, '
            '"place_hint": "若畫面有明確中文品牌或機構招牌（如木育森林、東京威力、誠品書店）請填招牌名，否則填\\"\\"", '
            f'"subject_tag": "2到8字精簡主體動作或截圖摘要，小朋友稱『{c}』，例如{c}騎木馬、{c}吹蠟燭、{c}開心大笑、爸爸抱{c}、看大型畫作、蝦皮訂單明細", '
            '"event_theme": "2到4字活動主題如親子出遊、慶生派對、除夕圍爐、公園玩耍、博物館參觀；不確定填\\"\\"", '
            '"keywords": ["3個繁體中文具體關鍵詞"], '
            '"indoor_like": true或false, '
            '"is_family_issue": true或false（極重要：幼童開懷大笑常會『笑到眼睛瞇起來、張大嘴、握拳興奮』，若無清楚看到臉頰滑落真實淚水或流血外傷，一律視為開心大笑填false！只有真的看到眼淚滑落大哭 / 明顯受傷 / 物品摔碎 / 激烈衝突才為true）, '
            '"family_issue_reason": "若is_family_issue為true只能從 小孩大哭 / 明顯受傷 / 物品摔碎 / 激烈衝突 四選一，否則填\\"\\"", '
            '"confidence": 0.0到1.0}'
        )

    def _parse_media_output(self, raw: str) -> dict[str, Any]:
        c = self.child_term
        parsed = self._extract_json(raw)
        has_food_raw = parsed.get("has_food_or_dining")
        has_food: bool | None = bool(has_food_raw) if isinstance(has_food_raw, bool) else None
        place_hint = clean_vlm_text(parsed.get("place_hint", ""), max_len=16)
        subject_tag = normalize_memory_phrase(parsed.get("subject_tag", parsed.get("scene_tag", "")), c)
        event_theme = clean_vlm_text(parsed.get("event_theme", ""), max_len=12)
        kws_raw = parsed.get("keywords", [])
        keywords = (
            [clean_vlm_text(k, 16) for k in kws_raw if clean_vlm_text(k, 16)][:8]
            if isinstance(kws_raw, list)
            else []
        )
        place_hint, subject_tag, event_theme = sanitize_dining_hallucination(
            place_hint,
            subject_tag,
            event_theme,
            keywords,
            has_food_or_dining=has_food,
            child_term=c,
        )
        return {
            "is_screenshot_or_doc": bool(parsed.get("is_screenshot_or_doc", False)),
            "screenshot_category": clean_vlm_text(parsed.get("screenshot_category", ""), max_len=20),
            "is_useless_junk": bool(parsed.get("is_useless_junk", False)),
            "has_food_or_dining": has_food,
            "scene_tag": subject_tag or place_hint,
            "place_hint": place_hint if is_meaningful_place_hint(place_hint) else "",
            "subject_tag": subject_tag,
            "event_theme": event_theme,
            "keywords": keywords,
            "indoor_like": bool(parsed.get("indoor_like", False)),
            "is_family_issue": bool(parsed.get("is_family_issue", False)),
            "family_issue_reason": clean_vlm_text(parsed.get("family_issue_reason", ""), max_len=30),
            "confidence": float(parsed.get("confidence", 0.75)),
        }

    def analyze_media(
        self,
        image_path: Path,
        is_video_sheet: bool,
        prev_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        prompt = self._build_media_prompt(is_video_sheet, prev_context)
        raw = self._generate([image_path], prompt, max_new_tokens=155)
        return self._parse_media_output(raw)

    def analyze_media_batch(
        self,
        batch_specs: list[tuple[Path, bool, dict[str, Any] | None]],
    ) -> list[dict[str, Any]]:
        """Parallel Drive-FUSE image prefetch + left-padded GPU mini-batch generation (4-6x faster on L4/T4)."""
        if not batch_specs:
            return []
        if len(batch_specs) == 1:
            p, s, ctx = batch_specs[0]
            return [self.analyze_media(p, is_video_sheet=s, prev_context=ctx)]

        from concurrent.futures import ThreadPoolExecutor
        import torch  # type: ignore

        try:
            def _load_one(spec: tuple[Path, bool, dict[str, Any] | None]) -> Any:
                img_p, is_sheet, _ = spec
                low_nm = img_p.name.lower()
                side = 728 if (is_sheet or "screen" in low_nm or "截圖" in low_nm) else 560
                return self._load_resized_rgb(img_p, max_side=side)

            with ThreadPoolExecutor(max_workers=min(4, len(batch_specs))) as pool:
                pil_images = list(pool.map(_load_one, batch_specs))

            texts: list[str] = []
            for (_img_p, is_sheet, prev_ctx), pil_im in zip(batch_specs, pil_images):
                prompt = self._build_media_prompt(is_sheet, prev_ctx)
                messages = [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image", "image": pil_im},
                            {"type": "text", "text": prompt},
                        ],
                    }
                ]
                texts.append(self.processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True))

            inputs = self.processor(
                text=texts,
                images=pil_images,
                padding=True,
                return_tensors="pt",
            ).to(self.model.device)
            with torch.inference_mode():
                out_ids = self.model.generate(**inputs, max_new_tokens=155, do_sample=False)
            trimmed = out_ids[:, inputs.input_ids.shape[1] :]
            decoded = self.processor.batch_decode(trimmed, skip_special_tokens=True)
            return [self._parse_media_output(txt.strip()) for txt in decoded]
        except Exception:
            # Safe fallback to sequential inference if an unexpected OOM or processor edge case occurs
            release_memory()
            return [self.analyze_media(p, is_video_sheet=s, prev_context=ctx) for p, s, ctx in batch_specs]

    def verify_family_issue(self, image_path: Path, suspected_reason: str, subject_tag: str) -> dict[str, Any]:
        prompt = (
            f"你是一位極度嚴格的家庭相簿複核員。初審懷疑這張照片屬於「{suspected_reason}」（初審場景：{subject_tag or '一般畫面'}）。\n"
            "請先客觀觀察照片裡人物的表情、臉頰是否有真實水滴眼淚、距離與周圍環境（如博物館/手扶梯/公園），寫出具體可見證據（evidence）：\n"
            "- 【最重要防誤判】幼童在博物館、遊樂場、手扶梯玩耍時，『開懷大笑／笑到瞇眼張大嘴／興奮握拳』外觀極像大哭！只要臉頰沒有清楚滑落的真實眼淚水滴，一律判定為開心大笑 -> confirmed 必須為 false！\n"
            "- 若人物在正常玩耍、微笑、大笑瞇眼、看展覽、喝水吃東西、坐推車、睡覺、或人物太遠看不清眼淚 -> confirmed 必須為 false！\n"
            "- 只有『近距離且非常清楚看到臉頰滑落真實眼淚/鼻涕悲傷哭泣』、明顯外傷流血/紅腫包紮、物品摔碎散落、或大人激烈爭吵推擠 -> confirmed 才可為 true！\n"
            '嚴格只輸出 JSON：{"evidence": "簡短客觀描述實際看到的人物表情與是否有真實眼淚", '
            '"confirmed": true或false, '
            '"reason": "若confirmed為true只能從 小孩大哭 / 明顯受傷 / 物品摔碎 / 激烈衝突 四選一，否則填\\"\\"", '
            '"issue_confidence": 0.0到1.0}'
        )
        raw = self._generate([image_path], prompt, max_new_tokens=160)
        parsed = self._extract_json(raw)
        return {
            "confirmed": bool(parsed.get("confirmed", False)),
            "reason": clean_vlm_text(parsed.get("reason", ""), max_len=30),
            "evidence": clean_vlm_text(parsed.get("evidence", ""), max_len=120),
            "issue_confidence": float(parsed.get("issue_confidence", 0.0)),
        }

    def identify_group_landmark(self, image_paths: list[Path], gps_hint: str) -> str:
        prompt = (
            f"這 {len(image_paths)} 張照片於同一天同地點拍攝，目前粗略 GPS 標籤為「{gps_hint}」。\n"
            "請觀察建築外觀（如古典希臘柱博物館、現代美術館、宮殿建築、企業招牌文字）與室內展廳特徵，"
            "判斷最準確的『大型主場館或企業地標名稱』（例如「故宮博物院」、「台北美術館」、「台灣博物館」、「新竹東京威力」、「新店裕隆城」）。\n"
            "注意：若 GPS 標籤只是旁邊的小附屬點（如台北故事館、後樂園、節孝坊、拖吊場），請修正為真正的主場館或公司名稱！"
            '若無法確定具體地標請填 "" 空字串，嚴禁猜測或填馬路名。只輸出 JSON：{"landmark": ""}'
        )
        raw = self._generate(image_paths, prompt, max_new_tokens=64)
        parsed = self._extract_json(raw)
        cand = normalize_landmark_title(clean_vlm_text(parsed.get("landmark", ""), max_len=18))
        return "" if (is_road_or_address_only(cand) or is_utility_or_generic_building(cand)) else cand

    def identify_vehicle_cluster(self, image_paths: list[Path], known_garage: list[str]) -> str:
        garage_hint = "、".join(known_garage)
        prompt = (
            f"這幾張照片已經過系統確認為車主連續拍攝的同一台自家二輪機車（或夜騎視角）。車主歷代車庫名單包含：{garage_hint}。\n"
            "辨識提示：\n"
            "- 紅色全整流罩仿賽跑車（車側有 Apache / RR 310 字樣、金色前叉或直立式長方形數位儀表）-> 請填「TVS RR310」（若為 Honda 雙眼紅白/紅黑跑車填「CBR500R」）。\n"
            "- 白色街車（Triumph 油箱字樣、雙眼頭燈、座墊下雙出排氣管）-> 請填「Street Triple 675」。\n"
            "- 其他車款請優先從車庫名單比對，或辨識具體型號（如 SYM DRG、MMBCU、MT-07、CB300R、Gixxer SF250、SFV650、Leoncino 250）；若夜間太暗看不出確切型號，請依外觀填「自家紅跑車」或「自家白街車」等，不要輕易填非自家車。\n"
            "- 只有當畫面主體真的是『四輪汽車/貨車』或『路邊一整排5台以上陌生買菜速克達』時，才回覆「非自家車」。\n"
            '嚴格只輸出 JSON：{"vehicle_name": "二輪車款名稱"}'
        )
        raw = self._generate(image_paths, prompt, max_new_tokens=64)
        parsed = self._extract_json(raw)
        return clean_vlm_text(parsed.get("vehicle_name", ""), max_len=40)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def suppress_outing_laugh_cry_false_positives(items: list[MediaItem], child_term: str = "小孩") -> None:
    """Reject isolated single-frame `vlm:小孩大哭` false positives caused by toddlers laughing hard
    (squinted eyes + open mouth) during an otherwise calm/happy museum/park/playground outing.
    """
    dated = [(it, _parse_iso_dt(it.taken_at)) for it in items if not it.is_exact_dup and not it.is_near_dup]
    for it, dt in dated:
        if not it.is_family_issue or it.family_issue_reason != "vlm:小孩大哭" or dt is None:
            continue
        if it.vlm_confidence > 0.94:
            continue
        calm_neighbors = 0
        other_issues_nearby = 0
        for other, o_dt in dated:
            if other.relative_path == it.relative_path or o_dt is None:
                continue
            if abs((dt - o_dt).total_seconds()) > 1200.0:
                continue
            if other.is_family_issue:
                other_issues_nearby += 1
            elif other.is_kept_media and not other.is_screenshot:
                calm_neighbors += 1
        if other_issues_nearby == 0 and calm_neighbors >= 2:
            it.is_family_issue = False
            it.family_issue_reason = ""
            it.is_kept_media = True
            if "哭" in (it.subject_tag or ""):
                it.subject_tag = f"{child_term}開心大笑"
                it.scene_tag = it.subject_tag


def isolate_private_home_no_gps_activities(items: list[MediaItem], rules: OrganizerRules) -> None:
    """Prevent no-GPS private home activities (e.g. evening kid bath `小孩洗澡`) from being absorbed
    into an earlier museum/park outing on the same day, unless the family is on an out-of-town trip (>20km).
    """
    gps_items = [
        (it, _parse_iso_dt(it.taken_at))
        for it in items
        if it.lat is not None and it.lon is not None and not it.is_exact_dup
    ]
    for it in items:
        if it.is_screenshot or it.is_home or it.lat is not None:
            continue
        combined = f"{it.subject_tag or ''} {it.place_hint or ''}"
        if not any(w in combined for w in _PRIVATE_HOME_ONLY_SUBJECT_WORDS):
            continue
        if any(hotel_w in combined for hotel_w in ("飯店", "酒店", "溫泉", "民宿", "泳池")):
            continue

        dt = _parse_iso_dt(it.taken_at)
        out_of_town = False
        if dt is not None and rules.home_places:
            for g_it, g_dt in gps_items:
                if g_dt is None or abs((dt - g_dt).total_seconds()) > 3.5 * 3600.0:
                    continue
                min_home_km = min(
                    _haversine_km(g_it.lat, g_it.lon, hp.lat, hp.lon)  # type: ignore[arg-type]
                    for hp in rules.home_places
                )
                if min_home_km > 20.0:
                    out_of_town = True
                    break

        if not out_of_town:
            it.is_home = True
            it.is_other_home = False
            it.is_custom_place = False
            it.place_name = "住家"
            it.geo_place_name = ""
            it.event_group_id = ""


def infer_item_bike_paint_color(item: MediaItem, working_dir: Path) -> str:
    """Return dominant motorcycle fairing paint color ('red', 'white', 'blue', 'yellow', or 'other')."""
    from PIL import Image

    stem = hashlib.sha1(item.relative_path.encode("utf-8")).hexdigest()[:14]
    vthumb = working_dir / DIR_THUMBS_VEHICLES / f"{stem}.jpg"
    if vthumb.exists():
        try:
            with Image.open(vthumb) as im:
                rgb = im.convert("RGB").resize((40, 40))
                w, h = rgb.size
                crop = rgb.crop((int(w * 0.18), int(h * 0.18), int(w * 0.82), int(h * 0.82)))
                px = list(crop.get_flattened_data()) if hasattr(crop, "get_flattened_data") else list(crop.getdata())
                total_px = max(1, len(px))
                red_c = sum(1 for r, g, b in px if r > 120 and r > g * 1.42 and r > b * 1.42)
                white_c = sum(
                    1 for r, g, b in px if r > 165 and g > 165 and b > 165 and (max(r, g, b) - min(r, g, b)) < 34
                )
                blue_c = sum(1 for r, g, b in px if b > 125 and b > r * 1.35 and b > g * 1.18)
                yellow_c = sum(1 for r, g, b in px if r > 155 and g > 135 and b < 90)
                if red_c / total_px >= 0.035 and red_c >= white_c * 0.7:
                    return "red"
                if white_c / total_px >= 0.08:
                    return "white"
                if blue_c / total_px >= 0.06:
                    return "blue"
                if yellow_c / total_px >= 0.06:
                    return "yellow"
        except Exception:
            pass
    subj = item.subject_tag or ""
    if "紅" in subj:
        return "red"
    if "白" in subj:
        return "white"
    return "other"


def _item_has_family_faces(item: MediaItem) -> bool:
    if item.person_names_json and item.person_names_json != "[]":
        return True
    if item.face_cluster_ids_json and item.face_cluster_ids_json != "[]":
        return True
    return False


def propagate_two_wheeler_riding_sessions(
    items: list[MediaItem],
    working_dir: Path,
    rules: OrganizerRules | None = None,
) -> None:
    """Strip incidental background scooters, prune stale vehicle_discovery thumbnails,
    and propagate confirmed `vehicle_name` across continuous solo motorcycle riding/shoot sessions.
    Never pulls no-YOLO 4-wheel cars/sports cars (e.g. '紅色跑車') into 03_歷代愛車紀錄.
    """
    del rules
    # 1. Strip incidental low-area street-food/kid-outing background scooters out of vehicle clusters
    by_event: dict[str, list[MediaItem]] = defaultdict(list)
    for it in items:
        if it.event_group_id and not it.is_exact_dup:
            by_event[it.event_group_id].append(it)

    for it in items:
        if not it.yolo_has_vehicle and it.vehicle_name and "跑車" in (it.subject_tag or ""):
            it.vehicle_name = ""
            it.vehicle_tier = 0
            continue
        if it.vehicle_tier in (0, 2, 3) and it.yolo_vehicle_area_ratio < 0.18 and it.vehicle_cluster_id:
            subj = it.subject_tag or ""
            is_bike_subj = any(k in subj for k in _BIKE_SESSION_SUBJECT_CUES)
            ev_peers = by_event.get(it.event_group_id, [])
            kid_outing = sum(1 for p in ev_peers if _item_has_family_faces(p) or "小孩" in (p.subject_tag or "")) >= 2
            if not is_bike_subj and kid_outing:
                it.vehicle_name = ""
                it.vehicle_tier = 0
                it.vehicle_cluster_id = ""
                it.vehicle_tier3_candidate = False

    # 1b. Keep vehicle_discovery.json thumbnails & counts in sync with surviving cluster members
    # (ranks largest hero motorcycle crop first and drops stripped street scooters from cover thumbs)
    vdisc_path = working_dir / FILE_VEHICLE_DISCOVERY
    if vdisc_path.exists():
        try:
            vdisc_list = read_json(vdisc_path)
            if isinstance(vdisc_list, list):
                by_vcid: dict[str, list[MediaItem]] = defaultdict(list)
                for it in items:
                    if it.vehicle_cluster_id and not it.is_exact_dup and not it.is_near_dup:
                        by_vcid[it.vehicle_cluster_id].append(it)
                updated_vdisc: list[dict[str, Any]] = []
                for entry in vdisc_list:
                    if not isinstance(entry, dict):
                        continue
                    cid = str(entry.get("cluster_id") or "")
                    members = by_vcid.get(cid, [])
                    if not members:
                        continue
                    ranked_m = sorted(members, key=lambda m: (-m.yolo_vehicle_area_ratio, m.relative_path))
                    thumbs: list[str] = []
                    for m in ranked_m[:4]:
                        stem = hashlib.sha1(m.relative_path.encode("utf-8")).hexdigest()[:14]
                        rel_vt = f"{DIR_THUMBS_VEHICLES}/{stem}.jpg"
                        if (working_dir / rel_vt).exists():
                            thumbs.append(rel_vt)
                        elif m.grid_thumb_rel:
                            thumbs.append(m.grid_thumb_rel)
                    distinct_days = sorted({
                        dt.date().isoformat()
                        for m in members
                        if (dt := _parse_iso_dt(m.taken_at)) is not None
                    })
                    span_txt = (
                        f"{distinct_days[0]} ~ {distinct_days[-1]}"
                        if len(distinct_days) >= 2
                        else (distinct_days[0] if distinct_days else str(entry.get("date_span") or "未定日期"))
                    )
                    entry["occurrence_count"] = len(members)
                    entry["distinct_days"] = max(1, len(distinct_days))
                    entry["date_span"] = span_txt
                    if thumbs:
                        entry["sample_thumbs"] = thumbs
                    updated_vdisc.append(entry)
                write_json_atomic(vdisc_path, updated_vdisc)
        except Exception:
            pass

    # 2. Chained forward + backward propagation across continuous solo motorcycle riding/detail sessions (<=90 min)
    solo_candidates = sorted(
        [
            it
            for it in items
            if not it.is_exact_dup
            and not it.is_near_dup
            and not it.is_screenshot
            and not it.is_family_issue
            and not it.is_home
            and it.yolo_vehicle_label != "car"
            and not _item_has_family_faces(it)
            and _parse_iso_dt(it.taken_at) is not None
        ],
        key=lambda x: (x.taken_at or "9999", x.relative_path),
    )

    changed = True
    while changed:
        changed = False
        for i, cand in enumerate(solo_candidates):
            if cand.vehicle_name:
                continue
            subj = cand.subject_tag or ""
            if "汽車" in subj or ("跑車" in subj and not cand.yolo_has_vehicle):
                continue
            is_moto_related = cand.yolo_has_vehicle or any(k in subj for k in _BIKE_SESSION_SUBJECT_CUES)
            if not is_moto_related:
                continue
            c_dt = _parse_iso_dt(cand.taken_at)
            assert c_dt is not None
            nearest_bike = ""
            nearest_gap = float("inf")
            for j, other in enumerate(solo_candidates):
                if i == j or not other.vehicle_name:
                    continue
                o_dt = _parse_iso_dt(other.taken_at)
                assert o_dt is not None
                gap = abs((c_dt - o_dt).total_seconds())
                if gap <= 90 * 60.0 and gap < nearest_gap:
                    nearest_gap = gap
                    nearest_bike = other.vehicle_name
            if nearest_bike:
                cand.vehicle_name = nearest_bike
                cand.vehicle_tier = 2
                changed = True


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
    """Run VLM enrichment, screenshot 5-way sub-classification, family_issues verification, and 2-wheeler naming."""
    targets = [it for it in items if (it.is_kept_media or it.is_screenshot) and not it.is_exact_dup and not it.is_near_dup]
    total = len(targets)

    if vlm_backend is None:
        if runtime_info.device != "cuda" or not runtime_info.selected_vlm_model:
            # Even without GPU, run deterministic keyword screenshot classification for screenshot items
            for it in targets:
                if it.is_screenshot and not it.screenshot_category:
                    it.screenshot_category = classify_screenshot_category("", it.subject_tag, [], it.orig_name)
                    if it.screenshot_category == SCREENSHOT_CAT_TEMP_JUNK:
                        it.is_temp_junk = True
                        it.is_kept_media = False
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

    ordered_targets = sorted(
        targets,
        key=lambda x: (x.event_group_id or "", x.taken_at or "9999", x.relative_path),
    )
    is_gpu_qwen = isinstance(vlm_backend, QwenVLBackend)
    if runtime_info.vram_gb >= 20.0:
        vlm_batch_size = 6
    elif runtime_info.vram_gb >= 12.0:
        vlm_batch_size = 4
    else:
        vlm_batch_size = 2
    flush_every = max(8, chunk_size)

    def _apply_vlm_result(item: MediaItem, img_path: Path, result: dict[str, Any]) -> None:
        raw_hint = clean_vlm_text(result.get("place_hint", ""), max_len=16)
        raw_subj = normalize_memory_phrase(
            result.get("subject_tag") or result.get("scene_tag") or "", rules.child_term
        )
        raw_theme = clean_vlm_text(result.get("event_theme", ""), max_len=12)
        kws_list = [clean_vlm_text(k, 16) for k in (result.get("keywords") or []) if clean_vlm_text(k, 16)]

        # Screenshot & temporary junk classification
        if bool(result.get("is_screenshot_or_doc", False)) and not item.camera_model:
            item.is_screenshot = True
        if item.is_screenshot:
            item.screenshot_category = classify_screenshot_category(
                str(result.get("screenshot_category", "")),
                raw_subj,
                kws_list,
                item.orig_name,
            )
            if item.screenshot_category == SCREENSHOT_CAT_TEMP_JUNK:
                item.is_temp_junk = True
                item.is_kept_media = False
        elif bool(result.get("is_useless_junk", False)) and not item.is_favorited and not item.is_family_issue:
            item.is_temp_junk = True
            item.is_bad_quality = True
            item.is_kept_media = False

        has_food_raw = result.get("has_food_or_dining")
        has_food: bool | None = bool(has_food_raw) if isinstance(has_food_raw, bool) else None
        san_hint, san_subj, san_theme = sanitize_dining_hallucination(
            raw_hint,
            raw_subj,
            raw_theme,
            kws_list,
            has_food_or_dining=has_food,
            child_term=rules.child_term,
        )

        item.place_hint = san_hint if is_meaningful_place_hint(san_hint) else ""
        item.subject_tag = san_subj
        item.event_theme = san_theme

        if raw_hint and raw_hint not in kws_list and not is_meaningful_place_hint(raw_hint) and not _has_dining_token(raw_hint):
            kws_list.append(raw_hint)
        if kws_list:
            item.keywords_json = json.dumps(list(dict.fromkeys(kws_list))[:10], ensure_ascii=False)

        item.scene_tag = item.subject_tag or item.place_hint

        if not item.is_screenshot and item.lat is None and result.get("indoor_like") is not None:
            item.indoor_like = bool(result["indoor_like"])
            if rules.enable_other_home_inference and item.indoor_like and not item.place_name:
                item.is_other_home = True
                item.place_name = "其他住家"

        conf = float(result.get("confidence", 0.0))
        if not item.is_screenshot:
            valid_issue, canonical_reason = validate_visual_family_issue(
                bool(result.get("is_family_issue", False)),
                str(result.get("family_issue_reason", "")),
                confidence=conf,
                min_confidence=rules.family_issue_min_confidence,
            )
            if valid_issue:
                verify_res = vlm_backend.verify_family_issue(img_path, canonical_reason, item.subject_tag)  # type: ignore[union-attr]
                ok_v2, verified_reason = validate_verified_family_issue(
                    bool(verify_res.get("confirmed", False)),
                    str(verify_res.get("reason", canonical_reason)),
                    str(verify_res.get("evidence", "")),
                    issue_confidence=float(verify_res.get("issue_confidence", 0.0)),
                    subject_tag=item.subject_tag,
                    min_confidence=max(0.90, rules.family_issue_min_confidence),
                )
                if ok_v2:
                    item.is_family_issue = True
                    item.is_kept_media = True
                    tag = f"vlm:{verified_reason}"
                    if tag not in item.family_issue_reason:
                        item.family_issue_reason = (
                            f"{item.family_issue_reason};{tag}" if item.family_issue_reason else tag
                        )

        item.vlm_confidence = conf
        item.vlm_status = "done"

    last_by_group: dict[str, MediaItem] = {}
    last_result_by_anchor: dict[str, dict[str, Any]] = {}
    pending_batch: list[tuple[int, MediaItem, Path, bool, dict[str, Any] | None]] = []
    last_flushed_idx = 0

    def _flush_pending_vlm_batch(force_release: bool = False) -> None:
        nonlocal last_flushed_idx
        if not pending_batch:
            return
        specs = [(img_p, is_sh, p_ctx) for (_i, _it, img_p, is_sh, p_ctx) in pending_batch]
        results = vlm_backend.analyze_media_batch(specs)  # type: ignore[union-attr]
        for (idx_done, it_done, img_p, _is_sh, _p_ctx), res in zip(pending_batch, results):
            _apply_vlm_result(it_done, img_p, res)
            grp_key = it_done.event_group_id or ("__HOME__" if it_done.is_home else "")
            if grp_key and (it_done.subject_tag or it_done.place_hint) and not it_done.is_screenshot:
                last_by_group[grp_key] = it_done
                if not it_done.is_family_issue and it_done.media_type == "photo":
                    last_result_by_anchor[grp_key] = res
            if (idx_done - last_flushed_idx) >= flush_every or idx_done == total:
                last_flushed_idx = idx_done
                if on_progress:
                    on_progress(idx_done, total, it_done.relative_path)
        pending_batch.clear()
        if force_release:
            release_memory()

    for idx, item in enumerate(ordered_targets, start=1):
        grp_key = item.event_group_id or ("__HOME__" if item.is_home else "")
        if item.vlm_status == "done":
            if grp_key and (item.subject_tag or item.place_hint):
                last_by_group[grp_key] = item
            continue
        img_path, is_sheet = _pick_image_for_vlm(item, photos_root, working_dir)
        if img_path is None:
            item.vlm_status = "skipped"
            continue

        # Fast-path scene anchor sharing for rapid consecutive near-identical camera shots (<=25s & dHash<=10) on GPU
        if (
            is_gpu_qwen
            and not pending_batch
            and grp_key
            and grp_key in last_by_group
            and grp_key in last_result_by_anchor
            and item.media_type == "photo"
            and not item.is_screenshot
            and not item.is_family_issue
        ):
            anchor_it = last_by_group[grp_key]
            cur_dt = _parse_iso_dt(item.taken_at)
            anc_dt = _parse_iso_dt(anchor_it.taken_at)
            d_dist = _dhash_distance(item.dhash, anchor_it.dhash)
            if (
                cur_dt is not None
                and anc_dt is not None
                and 0 <= (cur_dt - anc_dt).total_seconds() <= 25.0
                and d_dist is not None
                and d_dist <= 10
            ):
                _apply_vlm_result(item, img_path, dict(last_result_by_anchor[grp_key]))
                if (idx - last_flushed_idx) >= flush_every or idx == total:
                    last_flushed_idx = idx
                    if on_progress:
                        on_progress(idx, total, item.relative_path)
                continue

        prev_ctx: dict[str, Any] = {}
        if grp_key and grp_key in last_by_group:
            prev_item = last_by_group[grp_key]
            cur_dt = _parse_iso_dt(item.taken_at)
            prev_dt = _parse_iso_dt(prev_item.taken_at)
            if cur_dt is not None and prev_dt is not None:
                delta_sec = (cur_dt - prev_dt).total_seconds()
                if 0 <= delta_sec <= 180.0 and (prev_item.subject_tag or prev_item.place_hint):
                    prev_ctx = {
                        "delta_sec": int(delta_sec),
                        "place_hint": prev_item.place_hint,
                        "subject_tag": prev_item.subject_tag,
                        "media_type": prev_item.media_type,
                    }
        if item.audio_transcript and not item.is_family_issue:
            prev_ctx["audio_hint"] = item.audio_transcript[:60]

        pending_batch.append((idx, item, img_path, is_sheet, prev_ctx or None))
        if len(pending_batch) >= vlm_batch_size:
            _flush_pending_vlm_batch(force_release=(idx - last_flushed_idx) >= flush_every)

    _flush_pending_vlm_batch(force_release=True)
    if total > 0 and last_flushed_idx < total and on_progress:
        on_progress(total, total, ordered_targets[-1].relative_path)

    # 1.5 Bidirectional temporal consistency, happy-outing laugh guard & no-GPS private home bath isolation
    apply_temporal_consistency(items, child_term=rules.child_term)
    suppress_outing_laugh_cry_false_positives(items, child_term=rules.child_term)
    isolate_private_home_no_gps_activities(items, rules=rules)

    # 2. Fast VLM Sign Fusion & 3-image group landmark consensus
    _GENERIC_SUBZONE_HINTS = {
        "兒童遊戲區", "室內兒童遊戲區", "遊戲區", "博物館", "美術館", "辦公室", "會議室",
        "居家", "住家", "馬路邊", "路邊", "街道", "公園", "餐廳", "商場", "百貨",
        "戶外", "室內", "展覽館", "展廳", "水果攤", "小吃店", "咖啡廳", "書店",
    }
    _CONFIRMED_MAJOR_LANDMARKS = (
        "博物院", "博物館", "美術館", "動物園", "海生館", "科教館", "科博館", "國家公園",
        "百貨", "高島屋", "裕隆城", "巨城", "101", "東京威力",
    )
    _MINOR_OR_AMBIGUOUS_GEO = ("故事館", "後樂園", "節孝坊", "銅牛", "拖吊場", "停車場", "郵局")

    event_groups: dict[str, list[MediaItem]] = defaultdict(list)
    for item in targets:
        if (
            item.is_kept_media
            and item.event_group_id
            and not item.is_home
            and not item.is_custom_place
            and not item.vehicle_name
            and not item.is_screenshot
        ):
            event_groups[item.event_group_id].append(item)

    for _gid, members in sorted(event_groups.items()):
        current_geo = next((m.geo_place_name for m in members if m.geo_place_name), "")
        is_confirmed_major = (
            any(tok in current_geo for tok in _CONFIRMED_MAJOR_LANDMARKS)
            or (current_geo.endswith("公園") and len(current_geo) >= 4)
        ) and not any(bad in current_geo for bad in _MINOR_OR_AMBIGUOUS_GEO)

        if is_confirmed_major:
            continue

        # 2a. Check if VLM directly read a clear company/institution sign in place_hint (e.g. '東京威力科創股份')
        sign_candidates: list[str] = []
        for m in members:
            raw_h = (m.place_hint or "").strip()
            if not raw_h or raw_h in _GENERIC_SUBZONE_HINTS:
                continue
            norm_h = normalize_landmark_title(raw_h)
            if (
                len(norm_h) >= 4
                and norm_h not in _GENERIC_SUBZONE_HINTS
                and not is_road_or_address_only(norm_h)
                and not is_utility_or_generic_building(norm_h)
            ):
                sign_candidates.append(norm_h)

        if sign_candidates:
            best_sign = sign_candidates[0]
            # Preserve city prefix if geocoder knew Hsinchu/Taipei etc.
            if best_sign == "東京威力" and (
                any((m.lat or 0) < 24.85 and (m.lat or 0) > 24.70 for m in members)
                or "新竹" in current_geo
                or "科園" in current_geo
            ):
                best_sign = "新竹東京威力"
            for m in members:
                if not m.is_home and not m.is_custom_place:
                    m.geo_place_name = best_sign
                    m.place_name = best_sign
            continue

        if len(members) < 2 or not current_geo:
            continue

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
        inferred = normalize_landmark_title(
            clean_vlm_text(vlm_backend.identify_group_landmark(rep_paths, current_geo), max_len=18)
        )
        if inferred and not is_road_or_address_only(inferred) and not is_utility_or_generic_building(inferred):
            for m in members:
                if not m.is_home and not m.is_custom_place:
                    m.geo_place_name = inferred
                    m.place_name = inferred
        release_memory()

    # 3. Tier-3 Two-Wheeler Group Voting, Cross-Cluster Paint Unification & Riding-Session Propagation
    clusters: dict[str, list[MediaItem]] = defaultdict(list)
    for item in items:
        if item.vehicle_tier3_candidate and item.vehicle_cluster_id and item.vehicle_tier == 0:
            clusters[item.vehicle_cluster_id].append(item)

    known_garage = [v.name for v in rules.bike_garage]
    resolved_cluster_names: dict[str, str] = {}
    cluster_colors: dict[str, str] = {}

    for cid, members in sorted(clusters.items()):
        # Prefer hero bike framing (>=18% area, no family faces) so background scooters don't confuse VLM
        hero_members = [m for m in members if m.yolo_vehicle_area_ratio >= 0.18 and not _item_has_family_faces(m)]
        pool = hero_members if hero_members else members
        ranked = sorted(
            pool,
            key=lambda m: (-(m.yolo_vehicle_area_ratio * 100.0 + m.cull_score), m.relative_path),
        )
        # Determine dominant paint color of this cluster from its top hero crop(s)
        c_votes = [infer_item_bike_paint_color(m, working_dir) for m in ranked[:3]]
        c_votes = [c for c in c_votes if c != "other"]
        cluster_colors[cid] = c_votes[0] if c_votes else "other"

        rep_paths: list[Path] = []
        for m in ranked[:3]:
            stem = hashlib.sha1(m.relative_path.encode("utf-8")).hexdigest()[:14]
            vcrop = working_dir / DIR_THUMBS_VEHICLES / f"{stem}.jpg"
            if is_gpu_qwen and vcrop.exists() and m.yolo_vehicle_area_ratio >= 0.18:
                rep_paths.append(vcrop)
            else:
                p, _ = _pick_image_for_vlm(m, photos_root, working_dir)
                if p is not None:
                    rep_paths.append(p)
        if not rep_paths:
            continue
        identified = clean_vlm_text(vlm_backend.identify_vehicle_cluster(rep_paths, known_garage), max_len=40)
        if identified and identified.lower() not in _EXCLUDE_VEHICLE_LABELS and "汽車" not in identified:
            resolved_cluster_names[cid] = identified
            for m in members:
                m.vehicle_name = identified
                m.vehicle_tier = 3
        release_memory()

    # 3b. Cross-Cluster Same-Paint / Night-Ride Unification & Hero-Bike Fallback
    # If a daytime cluster resolved to e.g. 'TVS RR310' (red) and a dark night-ride cluster within <=21 days
    # shares the same chromatic paint ('red') or remained generic/unnamed, unify them to the same garage model!
    specific_by_color: dict[str, str] = {}
    for cid, bname in resolved_cluster_names.items():
        col = cluster_colors.get(cid, "other")
        if col != "other" and not bname.startswith("自家"):
            specific_by_color.setdefault(col, bname)

    for cid, members in sorted(clusters.items()):
        col = cluster_colors.get(cid, "other")
        cur_name = resolved_cluster_names.get(cid, "")
        if (not cur_name or cur_name.startswith("自家")) and col in specific_by_color:
            unified = specific_by_color[col]
            resolved_cluster_names[cid] = unified
            for m in members:
                m.vehicle_name = unified
                m.vehicle_tier = 3
        elif not cur_name:
            # Genuine hero-framed solo motorcycle series (>=22% frame area, zero family faces): never discard!
            max_area = max((m.yolo_vehicle_area_ratio for m in members), default=0.0)
            has_faces = any(_item_has_family_faces(m) for m in members)
            if max_area >= 0.22 and not has_faces and len(members) >= 2:
                has_sport_cue = any("跑車" in (m.subject_tag or "") for m in members)
                if col == "red":
                    fb_name = "自家紅跑車" if has_sport_cue else "自家紅檔車"
                elif col == "white":
                    fb_name = "自家白街車"
                else:
                    fb_name = "自家愛車"
                resolved_cluster_names[cid] = fb_name
                for m in members:
                    m.vehicle_name = fb_name
                    m.vehicle_tier = 3

    # 3c. Rescue '紅色跑車' sportbike misnomers & propagate across continuous solo riding sessions (<=45 min)
    propagate_two_wheeler_riding_sessions(items, working_dir, rules=rules)

    # Sync inferred bike model names back into vehicle_discovery.json for the Local UI roster
    vdisc_path = working_dir / FILE_VEHICLE_DISCOVERY
    if resolved_cluster_names and vdisc_path.exists():
        try:
            vdisc_list = read_json(vdisc_path)
            if isinstance(vdisc_list, list):
                for entry in vdisc_list:
                    if isinstance(entry, dict) and entry.get("cluster_id") in resolved_cluster_names:
                        if not entry.get("inferred_name") or str(entry.get("inferred_name")).startswith("自家"):
                            entry["inferred_name"] = resolved_cluster_names[entry["cluster_id"]]
                write_json_atomic(vdisc_path, vdisc_list)
        except Exception:
            pass

    return items, True
