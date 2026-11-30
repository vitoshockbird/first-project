"""S5: Dynamic Multimodal VLM enrichment (Scene tag + Family Issue check + Tier-3 Vehicle Group Voting).

- Single-pass structured JSON output per kept item saves ~60%+ Colab GPU compute.
- Multi-image group voting on top 2-3 highest quality shots per Tier-3 vehicle cluster
  improves accuracy and excludes '非自家車' / '車展'.
- When running on CPU-only Colab without an injected test backend, marks items
  `pending_gpu` instead of writing shoddy placeholder results, so the next GPU
  session cleanly resumes and finishes them.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import defaultdict
import json
from pathlib import Path
import re
from typing import Any, Callable

from colab.runtime_env import release_memory
from shared.rules_config import OrganizerRules
from shared.schemas import MediaItem, RuntimeInfo

ProgressCallback = Callable[[int, int, str], None]

_EXCLUDE_VEHICLE_LABELS = {"非自家車", "車展", "無", "none", "unknown", "other"}
# In-process cache so multi-batch Colab runs reuse the loaded VLM weights without reloading
_VLM_BACKEND_CACHE: dict[tuple[str, str], VLMBackend] = {}


class VLMBackend(ABC):
    """Abstract interface for Colab multimodal VLM backends."""

    @abstractmethod
    def analyze_media(self, image_path: Path, is_video_sheet: bool) -> dict[str, Any]:
        """Return {'scene_tag': str, 'indoor_like': bool, 'is_family_issue': bool, 'family_issue_reason': str, 'confidence': float}."""

    @abstractmethod
    def identify_vehicle_cluster(
        self,
        image_paths: list[Path],
        known_garage: list[str],
    ) -> str:
        """Return short vehicle model name, or '非自家車' / '車展' to exclude."""


class QwenVLBackend(VLMBackend):
    """Auto-selected Qwen2.5-VL (7B BF16 on L4/A100, 7B 4-bit or 3B on T4), cached in Drive models/."""

    def __init__(self, model_id: str, quant: str, models_dir: Path) -> None:
        del models_dir  # Never place HF symlink/mmap safetensors cache directly on Drive FUSE
        import os
        import tempfile
        import torch  # type: ignore
        from transformers import AutoProcessor, Qwen2_5_VLForConditionalGeneration  # type: ignore

        # Use Colab fast local SSD (/content/hf_cache) to avoid Drive FUSE symlink/safetensors corruption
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

    def _generate(self, image_paths: list[Path], prompt: str, max_new_tokens: int = 160) -> str:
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
        prompt = (
            f"{kind}。請以繁體中文擷取方便日後回憶與搜尋的具體資訊，並嚴格只輸出 JSON："
            '{"place_hint": "畫面中可見的招牌/店家/具體場所名稱(如木育森林、誠品餐廳、公園)，無則空字串", '
            '"subject_tag": "2到8字具體畫面記憶點(如大熊合照、嚕嚕米推車、室內溜滑梯、吃兒童餐、停車場重機)，不要只寫購物中心或照片", '
            '"event_theme": "2到4字大活動主題(如親子出遊、餐廳聚餐、騎車跑山、居家日常)", '
            '"keywords": ["3到5個方便搜尋的繁體中文關鍵字"], '
            '"indoor_like": true或false, '
            '"is_family_issue": true或false（僅在出現明顯摔碎物品、小孩大哭或明顯受傷衝突時為true）, '
            '"family_issue_reason": "若is_family_issue為true寫簡短原因否則空字串", '
            '"confidence": 0.0到1.0}'
        )
        raw = self._generate([image_path], prompt, max_new_tokens=220)
        parsed = self._extract_json(raw)
        place_hint = str(parsed.get("place_hint", "")).strip()[:16]
        subject_tag = str(parsed.get("subject_tag", parsed.get("scene_tag", ""))).strip()[:20]
        event_theme = str(parsed.get("event_theme", "")).strip()[:12]
        kws_raw = parsed.get("keywords", [])
        keywords = [str(k).strip()[:16] for k in kws_raw if str(k).strip()][:8] if isinstance(kws_raw, list) else []
        scene_tag = subject_tag or place_hint or str(parsed.get("scene_tag", "")).strip()[:20]
        return {
            "scene_tag": scene_tag,
            "place_hint": place_hint,
            "subject_tag": subject_tag,
            "event_theme": event_theme,
            "keywords": keywords,
            "indoor_like": bool(parsed.get("indoor_like", False)),
            "is_family_issue": bool(parsed.get("is_family_issue", False)),
            "family_issue_reason": str(parsed.get("family_issue_reason", "")).strip()[:30],
            "confidence": float(parsed.get("confidence", 0.7)),
        }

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
        return str(parsed.get("vehicle_name", "非自家車")).strip()[:40]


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
    chunk_size: int = 8,
    on_progress: ProgressCallback | None = None,
) -> tuple[list[MediaItem], bool]:
    """Run VLM scene + family_issues check on kept media, and multi-image Tier-3 vehicle voting.

    Returns (items, all_completed).
    """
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
            )
            _VLM_BACKEND_CACHE[cache_key] = vlm_backend

    # 1. Single-pass scene_tag + indoor_like refinement + visual family_issues verification
    for idx, item in enumerate(targets, start=1):
        if item.vlm_status == "done":
            continue
        img_path, is_sheet = _pick_image_for_vlm(item, photos_root, working_dir)
        if img_path is None:
            item.vlm_status = "skipped"
            continue

        result = vlm_backend.analyze_media(img_path, is_video_sheet=is_sheet)
        if result.get("place_hint"):
            item.place_hint = str(result["place_hint"])
        if result.get("subject_tag"):
            item.subject_tag = str(result["subject_tag"])
        if result.get("event_theme"):
            item.event_theme = str(result["event_theme"])
        if result.get("keywords"):
            item.keywords_json = json.dumps(list(result["keywords"]), ensure_ascii=False)
        if result.get("scene_tag") or item.subject_tag:
            item.scene_tag = str(result.get("scene_tag") or item.subject_tag)
        if item.lat is None and result.get("indoor_like") is not None:
            item.indoor_like = bool(result["indoor_like"])
            if rules.enable_other_home_inference and item.indoor_like and not item.place_name:
                item.is_other_home = True
                item.place_name = "其他住家"
        if result.get("is_family_issue"):
            item.is_family_issue = True
            reason = str(result.get("family_issue_reason") or "visual_detected")
            if reason not in item.family_issue_reason:
                item.family_issue_reason = (
                    f"{item.family_issue_reason};vlm:{reason}" if item.family_issue_reason else f"vlm:{reason}"
                )
        item.vlm_confidence = float(result.get("confidence", 0.0))
        item.vlm_status = "done"

        if idx % chunk_size == 0 or idx == total:
            release_memory()
            if on_progress:
                on_progress(idx, total, item.relative_path)

    # 2. Tier-3 Vehicle Group Voting (top 2-3 highest quality & largest vehicle box shots per cluster)
    clusters: dict[str, list[MediaItem]] = defaultdict(list)
    for item in items:
        if item.vehicle_tier3_candidate and item.vehicle_cluster_id and item.vehicle_tier == 0:
            clusters[item.vehicle_cluster_id].append(item)

    known_garage = [v.name for v in rules.bike_garage]
    for cid, members in sorted(clusters.items()):
        ranked = sorted(
            members,
            key=lambda m: (-(m.yolo_vehicle_area_ratio * 100.0 + m.cull_score), m.relative_path),
        )
        rep_paths: list[Path] = []
        for m in ranked[:3]:
            p, _ = _pick_image_for_vlm(m, photos_root, working_dir)
            if p is not None:
                rep_paths.append(p)
        if not rep_paths:
            continue
        identified = vlm_backend.identify_vehicle_cluster(rep_paths, known_garage).strip()
        if identified and identified.lower() not in _EXCLUDE_VEHICLE_LABELS:
            for m in members:
                m.vehicle_name = identified
                m.vehicle_tier = 3
        release_memory()

    return items, True
