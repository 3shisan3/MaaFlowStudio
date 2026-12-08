"""全自动素材提取与流程清洗引擎（所录即所识，极少人工介入）。

核心流水线：
1. 网络卡顿/手动复点自动折叠清洗（通过帧差区分“卡顿重按”与“有效翻页连点”）；
2. 原生 MaaFramework PaddleOCR 优先识别 + 动态数字/倒计时过滤 + 唯一性 ROI 锁定；
3. 自适应按钮边界分割抠图 + 原生 MaaFramework TemplateMatch 反向自检闭环 + dHash 素材去重；
4. 空白区安全降级 DirectHit（规范 [x, y, 1, 1]）；
5. 可选多模态大模型（VLM）语义命名优化（不配 Key 也能 100% 本地全自动运行）。
"""

from __future__ import annotations

import base64
import json
import math
import re
import shutil
import time
import urllib.request
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

from PIL import Image

from .config import StudioConfig
from .image_ops import (
    apply_auto_green_mask,
    box_iou,
    changed_pixel_ratio,
    clamp_box,
    compute_dhash,
    dhash_distance,
    expand_roi,
    frame_diff_ratio,
    generate_crop_candidates,
    image_to_jpeg,
    image_to_png,
    local_texture_score,
    png_to_image,
    sample_dominant_color_range,
)
from .maa_bridge import MaaRuntime
from .recorder import RawActionEvent

# 过滤不适合做稳定 OCR 锚点的动态文本（纯数字、时间、比例、血量/体力、等级等）
_DYNAMIC_TEXT_PATTERNS = [
    re.compile(r"^[\d\s:,./%+\-xX×]+$"),  # 纯数字/时间戳/百分比/比例
    re.compile(r"^\d+/\d+$"),  # 148/160
    re.compile(r"^(Lv|LV|lv)\.?\s*\d+$"),  # Lv.80
    re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$"),  # 倒计时 01:25
    re.compile(r"^(体力|宝石|金币|玛那|HP|MP|AP|EXP)\s*[\d,./]+$", re.IGNORECASE),
]


def is_stable_ui_text(text: str) -> bool:
    t = text.strip()
    if not t or len(t) > 14:
        return False
    # 去掉标点后至少有 1 个中文字或 2 个英文字母
    cn_chars = re.findall(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", t)
    en_chars = re.findall(r"[A-Za-z]", t)
    if len(cn_chars) == 0 and len(en_chars) < 2:
        return False
    for pat in _DYNAMIC_TEXT_PATTERNS:
        if pat.match(t):
            return False
    # 如果数字占比超过 45%（例如 "第3章12/20"），通常不稳定
    digits = re.findall(r"\d", t)
    if len(digits) / max(1, len(t)) > 0.45:
        return False
    return True


def sanitize_identifier(text: str, fallback: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "_", text.strip()).strip("_")
    return cleaned[:24] if cleaned else fallback


@dataclass
class TaskSegment:
    """一次长录制拆分出的独立子任务分组（例如：领礼物、行程表、地下城、探索）。"""

    task_id: str
    order: int
    name: str  # 英文/拼音任务标识，如 DailyGift
    label: str  # 中文显示名称，如 领取礼物
    group: str = "daily"  # daily | combat | shop | tools
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskSegment":
        valid_keys = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid_keys}
        return cls(**filtered)


@dataclass
class AnalyzedStep:
    step_id: str
    order: int
    name: str
    desc: str
    task_id: str = "task_01"
    enabled: bool = True
    is_global_guard: bool = False  # 标记为全局弹窗/重连容错节点（以 [JumpBack] 挂载）
    action_type: str = "Click"  # Click | LongPress | Swipe | ClickKey | Scroll
    recognition_type: str = "TemplateMatch"  # OCR | TemplateMatch | FeatureMatch | ColorMatch | DirectHit
    expected_text: str = ""
    extra_expected_texts: list[str] = field(default_factory=list)
    template_file: str = ""  # 相对 session/templates/ 的文件名，如 btn_001.png
    extra_templates: list[str] = field(default_factory=list)
    green_mask: bool = False
    color_lower: list[int] = field(default_factory=list)
    color_upper: list[int] = field(default_factory=list)
    color_count: int = 120
    feature_count: int = 4
    template_box: list[int] = field(default_factory=list)  # [x, y, w, h]
    roi: list[int] = field(default_factory=list)  # [x, y, w, h]
    threshold: float = 0.8
    click_x: int = 0
    click_y: int = 0
    end_x: int = 0
    end_y: int = 0
    duration_ms: int = 0
    keycode: int = 0
    scroll_dx: int = 0
    scroll_dy: int = 0
    post_delay_ms: int = 1000
    retry_wait_ms: int = 0  # 0 表示跟随全局抗卡顿档位
    max_retry: int = 0  # 0 表示跟随全局抗卡顿档位
    repeat: int = 1
    pre_frame_file: str = ""
    post_frame_file: str = ""
    screen_w: int = 1280
    screen_h: int = 720
    confidence: float = 0.0
    uniqueness_gap: float = 0.0
    merged_lag_clicks: int = 0
    lag_sensitive: bool = False
    warnings: list[str] = field(default_factory=list)
    raw_indices: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AnalyzedStep":
        valid_keys = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid_keys}
        return cls(**filtered)


class AutoFlowAnalyzer:
    """将原始录制序列全自动转化为高可靠性的识别步骤 + 素材图库。"""

    def __init__(self, runtime: MaaRuntime, config: StudioConfig):
        self.runtime = runtime
        self.config = config

    def analyze_session(
        self,
        session_dir: Path,
        raw_events: list[RawActionEvent],
        base_task_name: str = "DailyTask",
        base_task_label: str = "日常任务",
    ) -> dict[str, Any]:
        templates_dir = session_dir / "templates"
        templates_dir.mkdir(parents=True, exist_ok=True)

        # 1. 清洗卡顿导致的无效手动连点
        cleaned_groups, dedup_count = self._deduplicate_lag_clicks(session_dir, raw_events)

        # 2. 逐个分析生成识别条件 + 自动抠图 + 自检去重
        steps: list[AnalyzedStep] = []
        template_hashes: list[tuple[str, str]] = []  # (dhash, filename)

        for idx, group in enumerate(cleaned_groups, start=1):
            step = self._analyze_single_group(
                session_dir=session_dir,
                templates_dir=templates_dir,
                order=idx,
                group=group,
                template_hashes=template_hashes,
            )
            steps.append(step)

        # 3. 自动检测并拆分多任务（优先录制期分段标记 -> 其次主页回环画面检测）
        tasks, steps, split_info = self.auto_split_tasks(
            session_dir=session_dir,
            steps=steps,
            raw_events=raw_events,
            base_task_name=base_task_name,
            base_task_label=base_task_label,
        )

        summary = {
            "raw_count": len(raw_events),
            "step_count": len(steps),
            "task_count": len(tasks),
            "split_mode": split_info.get("mode", "single"),
            "merged_lag_clicks": dedup_count,
            "ocr_steps": sum(1 for s in steps if s.recognition_type == "OCR"),
            "template_steps": sum(1 for s in steps if s.recognition_type == "TemplateMatch"),
            "direct_steps": sum(1 for s in steps if s.recognition_type == "DirectHit"),
            "unique_templates": len({s.template_file for s in steps if s.template_file}),
        }
        return {
            "tasks": [t.to_dict() for t in tasks],
            "steps": [s.to_dict() for s in steps],
            "summary": summary,
        }

    def auto_split_tasks(
        self,
        session_dir: Path,
        steps: list[AnalyzedStep],
        raw_events: list[RawActionEvent] | None = None,
        base_task_name: str = "DailyTask",
        base_task_label: str = "日常任务",
        home_diff_threshold: float = 0.12,
        leave_diff_threshold: float = 0.22,
    ) -> tuple[list[TaskSegment], list[AnalyzedStep], dict[str, Any]]:
        """将一次长录制中的多个日常操作自动拆分为独立的 TaskSegment 任务项。"""
        main_steps = [s for s in steps if not s.is_global_guard]
        base_ident = sanitize_identifier(base_task_name, "DailyTask")
        if not main_steps:
            t0 = TaskSegment(task_id="task_01", order=1, name=base_ident, label=base_task_label or "日常任务")
            return [t0], steps, {"mode": "empty", "splits": 1}

        # 建立 raw_index -> RawActionEvent 映射，检测录制中是否主动打过「切分下一任务」标记
        raw_by_idx = {e.index: e for e in (raw_events or [])}
        marker_groups: list[tuple[int, str]] = []
        distinct_markers: set[int] = set()
        for st in main_steps:
            ev = raw_by_idx.get(st.raw_indices[0]) if st.raw_indices else None
            gidx = ev.task_group_idx if ev else 0
            ghint = ev.task_group_hint if ev else ""
            marker_groups.append((gidx, ghint))
            distinct_markers.add(gidx)

        buckets: list[tuple[str, list[AnalyzedStep]]] = []
        split_mode = "single"

        if len(distinct_markers) > 1:
            # 方式 A：录制过程中点过「切分下一任务」标记
            split_mode = "manual_markers"
            cur_gidx = None
            for st, (gidx, ghint) in zip(main_steps, marker_groups):
                if gidx != cur_gidx:
                    cur_gidx = gidx
                    buckets.append((ghint, [st]))
                else:
                    buckets[-1][1].append(st)
        else:
            # 方式 B：主页回环自动检测（当某步画面回到第 1 步大厅画面，且上一步处于子页面时自动切分）
            anchor_path = session_dir / main_steps[0].pre_frame_file if main_steps[0].pre_frame_file else None
            anchor_png = anchor_path.read_bytes() if (anchor_path and anchor_path.exists()) else None

            buckets = [("", [main_steps[0]])]
            if anchor_png is not None and len(main_steps) >= 3:
                left_home = False
                for st in main_steps[1:]:
                    p = session_dir / st.pre_frame_file if st.pre_frame_file else None
                    if p and p.exists():
                        diff = changed_pixel_ratio(anchor_png, p.read_bytes())
                        if diff >= leave_diff_threshold:
                            left_home = True
                            buckets[-1][1].append(st)
                        elif diff <= home_diff_threshold and left_home and len(buckets[-1][1]) >= 2:
                            # 刚从子页面返回主页，开启新任务分组！
                            left_home = False
                            split_mode = "home_loop_auto"
                            buckets.append(("", [st]))
                        else:
                            buckets[-1][1].append(st)
                    else:
                        buckets[-1][1].append(st)
            else:
                buckets[0][1].extend(main_steps[1:])

        tasks: list[TaskSegment] = []
        used_names: set[str] = set()
        for idx, (hint, seg_steps) in enumerate(buckets, start=1):
            tid = f"task_{idx:02d}"
            # 自动推导该子任务的语义名称
            first_ocr = next((s.expected_text for s in seg_steps if s.recognition_type == "OCR" and s.expected_text), "")
            if len(buckets) == 1:
                tname = base_ident
                tlabel = hint or base_task_label or (f"{first_ocr}任务" if first_ocr else "录制任务")
            else:
                tlabel = hint or (f"任务{idx}_{first_ocr}" if first_ocr else f"{base_task_label}_{idx}")
                cand = f"{base_ident}_{idx:02d}"
                if hint:
                    cand = f"{base_ident}_{sanitize_identifier(hint, f'Part{idx:02d}')}"
                elif first_ocr:
                    cand = f"{base_ident}_{sanitize_identifier(first_ocr, f'Part{idx:02d}')}"
                tname = cand
                if tname in used_names:
                    tname = f"{tname}_{idx}"
            used_names.add(tname)
            tasks.append(TaskSegment(task_id=tid, order=idx, name=tname, label=tlabel, group="daily", enabled=True))
            for s in seg_steps:
                s.task_id = tid

        return tasks, steps, {"mode": split_mode, "splits": len(tasks)}

    def analyze_single_takeover_click(
        self,
        session_dir: Path,
        pre_png: bytes,
        post_png: bytes | None,
        x: int,
        y: int,
        order: int,
        existing_steps: list[AnalyzedStep],
    ) -> AnalyzedStep:
        """试跑卡住接管模式：用户点一下弹窗，立刻生成一条全局容错 [JumpBack] 步骤。"""
        raw_dir = session_dir / "raw"
        templates_dir = session_dir / "templates"
        raw_dir.mkdir(parents=True, exist_ok=True)
        templates_dir.mkdir(parents=True, exist_ok=True)

        pre_img = png_to_image(pre_png)
        w, h = pre_img.size
        tag = f"guard_{order:03d}"
        pre_rel = f"raw/{tag}_pre.png"
        post_rel = f"raw/{tag}_post.png"
        (session_dir / pre_rel).write_bytes(pre_png)
        (session_dir / post_rel).write_bytes(post_png or pre_png)

        ev = RawActionEvent(
            index=900 + order,
            action_type="Click",
            x=int(x),
            y=int(y),
            screen_w=w,
            screen_h=h,
            pre_frame_file=pre_rel,
            post_frame_file=post_rel,
            transition_ms=500,
            screen_changed=True,
            source="takeover",
        )
        template_hashes: list[tuple[str, str]] = []
        for st in existing_steps:
            if st.template_file and (templates_dir / st.template_file).exists():
                try:
                    template_hashes.append((compute_dhash(Image.open(templates_dir / st.template_file)), st.template_file))
                except Exception:
                    pass

        step = self._analyze_single_group(
            session_dir=session_dir,
            templates_dir=templates_dir,
            order=order,
            group=[ev],
            template_hashes=template_hashes,
        )
        step.step_id = f"guard_{order:02d}"
        step.is_global_guard = True
        if not step.name.startswith("弹窗容错_"):
            step.name = f"弹窗容错_{step.name}"
        step.desc = "试跑接管自动补录的异常弹窗/断线重连处理节点（以 [JumpBack] 全局挂载）"
        return step

    def recrop_step_manual(
        self,
        session_dir: Path,
        step: AnalyzedStep,
        crop_box_xywh: list[int],
        roi_xywh: list[int] | None = None,
    ) -> AnalyzedStep:
        """用户如果在画布上手动拉框微调某步素材，重新裁剪并用原生 TemplateMatch 验证打分。"""
        pre_path = session_dir / step.pre_frame_file
        if not pre_path.exists():
            raise FileNotFoundError("原始截图不存在")
        pre_png = pre_path.read_bytes()
        pre_img = png_to_image(pre_png)
        w, h = pre_img.size

        x, y, bw, bh = [int(v) for v in crop_box_xywh]
        x1, y1, x2, y2 = clamp_box(x, y, x + bw, y + bh, w, h)
        crop_img = pre_img.crop((x1, y1, x2, y2))
        crop_png = image_to_png(crop_img)

        templates_dir = session_dir / "templates"
        templates_dir.mkdir(parents=True, exist_ok=True)
        fname = step.template_file or f"{step.step_id}_custom.png"
        (templates_dir / fname).write_bytes(crop_png)

        roi = roi_xywh if roi_xywh and len(roi_xywh) == 4 else expand_roi([x1, y1, x2 - x1, y2 - y1], w, h, 90, 70)
        res = self.runtime.recognize_template(pre_png, crop_png, template_key=f"__recrop_{fname}", roi=roi, threshold=0.5)
        score, gap, _ = self._evaluate_template_result(res, (x1 + x2) // 2, (y1 + y2) // 2)

        step.recognition_type = "TemplateMatch"
        step.template_file = fname
        step.template_box = [x1, y1, x2 - x1, y2 - y1]
        step.roi = [int(v) for v in roi]
        step.confidence = round(score, 3)
        step.uniqueness_gap = round(gap, 3)
        step.threshold = 0.8 if gap >= 0.15 else 0.85
        step.green_mask = False
        step.warnings = []
        if score < 0.8:
            step.warnings.append(f"自检匹配分偏低 ({score:.2f})，建议扩大框选特征")
        return step

    def probe_step_on_image(
        self,
        session_dir: Path,
        step: AnalyzedStep,
        screen_png: bytes,
    ) -> dict[str, Any]:
        """借鉴 MPE/MaaDebugger：单步「仅识别不点击」实时测图，返回命中分数、耗时与候选框。"""
        t0 = time.monotonic()
        reco = step.recognition_type or "DirectHit"
        roi = step.roi if (step.roi and len(step.roi) == 4) else None
        templates_dir = session_dir / "templates"

        res: dict[str, Any] = {"hit": False, "algorithm": reco, "box": [0, 0, 0, 0], "detail": {}}
        if reco == "DirectHit":
            res = {"hit": True, "algorithm": "DirectHit", "box": [step.click_x, step.click_y, 1, 1], "detail": {"best": {"score": 1.0}}}
        elif reco == "OCR":
            candidates = [step.expected_text, *(step.extra_expected_texts or [])]
            candidates = [c for c in candidates if c]
            best_res = None
            for exp in (candidates or [None]):
                r = self.runtime.recognize_ocr(screen_png, roi=roi, expected=exp, threshold=max(0.25, float(step.threshold or 0.3)))
                if r.get("hit"):
                    best_res = r
                    break
                if best_res is None:
                    best_res = r
            res = best_res or res
        elif reco == "TemplateMatch":
            tpls = [step.template_file, *(step.extra_templates or [])]
            tpls = [t for t in tpls if t and (templates_dir / t).exists()]
            best_res = None
            best_sc = -1.0
            for idx, tf in enumerate(tpls):
                r = self.runtime.recognize_template(
                    screen_png,
                    (templates_dir / tf).read_bytes(),
                    template_key=f"__liveprobe_{step.step_id}_{idx}.png",
                    roi=roi,
                    threshold=float(step.threshold or 0.7),
                    green_mask=bool(step.green_mask),
                )
                sc = float(((r.get("detail") or {}).get("best") or {}).get("score", 0.0))
                if r.get("hit") and sc > best_sc:
                    best_sc = sc
                    best_res = r
                elif best_res is None:
                    best_res = r
            res = best_res or res
        elif reco == "FeatureMatch":
            tpls = [step.template_file, *(step.extra_templates or [])]
            tpls = [t for t in tpls if t and (templates_dir / t).exists()]
            for idx, tf in enumerate(tpls):
                r = self.runtime.recognize_feature(
                    screen_png,
                    (templates_dir / tf).read_bytes(),
                    template_key=f"__livefeat_{step.step_id}_{idx}.png",
                    roi=roi,
                    count=int(step.feature_count or 4),
                    green_mask=bool(step.green_mask),
                )
                res = r
                if r.get("hit"):
                    break
        elif reco == "ColorMatch":
            if len(step.color_lower) == 3 and len(step.color_upper) == 3:
                res = self.runtime.recognize_color(
                    screen_png,
                    lower=step.color_lower,
                    upper=step.color_upper,
                    roi=roi,
                    count=int(step.color_count or 120),
                )

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        det = res.get("detail") or {}
        best = det.get("best") or {}
        score = float(best.get("score", best.get("count", 1.0 if res.get("hit") else 0.0)))
        all_items = det.get("all") or []
        return {
            "step_id": step.step_id,
            "step_name": step.name,
            "hit": bool(res.get("hit")),
            "algorithm": reco,
            "score": round(score, 3),
            "box": res.get("box") or [0, 0, 0, 0],
            "roi": roi or [],
            "elapsed_ms": elapsed_ms,
            "candidates_count": len(all_items),
            "all_boxes": [
                {"box": x.get("box"), "score": x.get("score", x.get("count", 0)), "text": x.get("text", "")}
                for x in all_items[:8]
                if isinstance(x, dict)
            ],
            "error": res.get("error", ""),
        }

    def toggle_green_mask_for_step(
        self,
        session_dir: Path,
        step: AnalyzedStep,
        enable: bool = True,
        tolerance: int = 38,
    ) -> dict[str, Any]:
        """借鉴 Auto-Green-Background：一键给纯图标模板涂纯绿去背（支持无损还原原图）。"""
        if not step.template_file:
            raise ValueError("该步骤没有图标模板图，请先截图/框选素材")
        tpl_dir = session_dir / "templates"
        orig_dir = tpl_dir / "_orig"
        orig_dir.mkdir(parents=True, exist_ok=True)
        tpl_path = tpl_dir / step.template_file
        orig_path = orig_dir / step.template_file
        if not tpl_path.exists():
            raise FileNotFoundError(f"找不到模板文件: {step.template_file}")

        if not orig_path.exists():
            shutil.copy2(tpl_path, orig_path)

        masked_ratio = 0.0
        if enable:
            orig_img = Image.open(orig_path).convert("RGB")
            masked_img, masked_ratio = apply_auto_green_mask(orig_img, tolerance=tolerance)
            if masked_ratio <= 0.0:
                raise RuntimeError("该图标前景与四周边缘颜色过于接近，自动绿幕已安全中止以保护原图")
            tpl_path.write_bytes(image_to_png(masked_img))
            step.green_mask = True
            if step.recognition_type not in ("TemplateMatch", "FeatureMatch"):
                step.recognition_type = "TemplateMatch"
        else:
            shutil.copy2(orig_path, tpl_path)
            step.green_mask = False

        # 用原始 pre_frame 反向验分
        probe = {}
        pre_path = session_dir / step.pre_frame_file if step.pre_frame_file else None
        if pre_path and pre_path.exists():
            probe = self.probe_step_on_image(session_dir, step, pre_path.read_bytes())
            if probe.get("hit"):
                step.confidence = round(float(probe.get("score", step.confidence)), 3)

        return {
            "step": step.to_dict(),
            "green_mask": step.green_mask,
            "masked_ratio": masked_ratio,
            "probe": probe,
        }

    def sample_color_for_step(
        self,
        session_dir: Path,
        step: AnalyzedStep,
        screen_png: bytes | None = None,
    ) -> dict[str, Any]:
        """借鉴 MFAToolsPlus：自动采样点击位置主色区间并切换为原生 ColorMatch。"""
        if screen_png is None:
            pre_path = session_dir / step.pre_frame_file if step.pre_frame_file else None
            if not pre_path or not pre_path.exists():
                raise FileNotFoundError("缺少截图，无法取色")
            screen_png = pre_path.read_bytes()

        img = png_to_image(screen_png)
        w, h = img.size
        box = step.template_box if (step.template_box and len(step.template_box) == 4) else [
            max(0, step.click_x - 24),
            max(0, step.click_y - 20),
            48,
            40,
        ]
        lower, upper, count = sample_dominant_color_range(img, box)
        roi = expand_roi(box, w, h, pad_x=24, pad_y=20)

        step.recognition_type = "ColorMatch"
        step.color_lower = lower
        step.color_upper = upper
        step.color_count = count
        step.roi = roi
        probe = self.probe_step_on_image(session_dir, step, screen_png)
        if probe.get("hit"):
            step.confidence = 0.95
            step.desc = f"颜色匹配 RGB {lower}~{upper} (最小像素 {count}，命中 {int(probe.get('score', count))})"
        return {"step": step.to_dict(), "probe": probe}

    def add_variant_from_live_screen(
        self,
        session_dir: Path,
        step: AnalyzedStep,
        live_png: bytes,
    ) -> dict[str, Any]:
        """借鉴 MaaOWM / 跨服换肤需求：一键从当前实况画面追加多服文字或新样式模板变体。"""
        live_img = png_to_image(live_png)
        w, h = live_img.size
        roi = step.roi if (step.roi and len(step.roi) == 4) else None

        if step.recognition_type == "OCR":
            res = self.runtime.recognize_ocr(live_png, roi=roi, threshold=0.35)
            items = (res.get("detail") or {}).get("all") or []
            added_text = ""
            for it in items:
                txt = str(it.get("text", "")).strip()
                if is_stable_ui_text(txt) and txt != step.expected_text and txt not in step.extra_expected_texts:
                    added_text = txt
                    break
            if not added_text:
                raise RuntimeError("当前画面该区域未识别到新的差异文字（可能与原文字完全相同或无稳定文字）")
            step.extra_expected_texts.append(added_text)
            return {"step": step.to_dict(), "added_type": "ocr", "added_value": added_text}

        # 图标类步骤：按原框位置从当前实况画面裁出新变体图
        tpl_dir = session_dir / "templates"
        tpl_dir.mkdir(parents=True, exist_ok=True)
        box = step.template_box if (step.template_box and len(step.template_box) == 4) else [
            max(0, step.click_x - 45),
            max(0, step.click_y - 35),
            90,
            70,
        ]
        x1, y1, x2, y2 = clamp_box(box[0], box[1], box[0] + box[2], box[1] + box[3], w, h)
        crop_img = live_img.crop((x1, y1, x2, y2))
        if step.green_mask:
            crop_img, _ = apply_auto_green_mask(crop_img)

        stem = Path(step.template_file).stem if step.template_file else step.step_id
        v_idx = len(step.extra_templates) + 2
        v_name = f"{stem}_v{v_idx}.png"
        while (tpl_dir / v_name).exists():
            v_idx += 1
            v_name = f"{stem}_v{v_idx}.png"
        (tpl_dir / v_name).write_bytes(image_to_png(crop_img))
        if not step.template_file:
            step.template_file = v_name
            step.recognition_type = "TemplateMatch"
        else:
            step.extra_templates.append(v_name)

        probe = self.probe_step_on_image(session_dir, step, live_png)
        return {"step": step.to_dict(), "added_type": "template", "added_value": v_name, "probe": probe}

    def _deduplicate_lag_clicks(
        self, session_dir: Path, raw_events: list[RawActionEvent]
    ) -> tuple[list[list[RawActionEvent]], int]:
        """折叠录制时因网络卡顿产生的无效连续复点。"""
        if not raw_events:
            return [], 0

        groups: list[list[RawActionEvent]] = [[raw_events[0]]]
        merged_total = 0

        for ev in raw_events[1:]:
            prev_group = groups[-1]
            prev_ev = prev_group[-1]
            if (
                ev.action_type == "Click"
                and prev_ev.action_type == "Click"
                and ev.task_group_idx == prev_ev.task_group_idx
            ):
                dist = math.hypot(ev.x - prev_ev.x, ev.y - prev_ev.y)
                dt = ev.timestamp - prev_ev.timestamp
                same_screen = False
                if dist <= 32 and 0 <= dt <= 6.0:
                    p1 = session_dir / prev_ev.pre_frame_file
                    p2 = session_dir / ev.pre_frame_file
                    if p1.exists() and p2.exists():
                        diff = frame_diff_ratio(p1.read_bytes(), p2.read_bytes())
                        same_screen = diff < 0.015
                if same_screen:
                    prev_group.append(ev)
                    merged_total += 1
                    continue
            groups.append([ev])

        return groups, merged_total

    def _analyze_single_group(
        self,
        session_dir: Path,
        templates_dir: Path,
        order: int,
        group: list[RawActionEvent],
        template_hashes: list[tuple[str, str]],
    ) -> AnalyzedStep:
        first_ev = group[0]
        last_ev = group[-1]
        merged_cnt = len(group) - 1
        step_id = f"step_{order:02d}"

        pre_path = session_dir / first_ev.pre_frame_file
        post_path = session_dir / last_ev.post_frame_file
        pre_png = pre_path.read_bytes() if pre_path.exists() else b""
        post_png = post_path.read_bytes() if post_path.exists() else None

        pre_img = png_to_image(pre_png) if pre_png else Image.new("RGB", (1280, 720))
        post_img = png_to_image(post_png) if post_png else None
        w, h = pre_img.size

        # 依据录制时实测界面过渡耗时自动设定合理的 post_delay
        measured_delay = max(600, min(2000, int(last_ev.transition_ms + 300)))
        lag_sensitive = merged_cnt > 0 or last_ev.transition_ms >= 1500

        base = AnalyzedStep(
            step_id=step_id,
            order=order,
            name=f"步骤{order:02d}",
            desc="",
            action_type=first_ev.action_type,
            click_x=first_ev.x,
            click_y=first_ev.y,
            end_x=first_ev.x2,
            end_y=first_ev.y2,
            duration_ms=first_ev.duration_ms,
            keycode=first_ev.keycode,
            scroll_dx=first_ev.scroll_dx,
            scroll_dy=first_ev.scroll_dy,
            post_delay_ms=measured_delay,
            pre_frame_file=first_ev.pre_frame_file,
            post_frame_file=last_ev.post_frame_file,
            screen_w=w,
            screen_h=h,
            merged_lag_clicks=merged_cnt,
            lag_sensitive=lag_sensitive,
            raw_indices=[e.index for e in group],
        )

        # 非点击类动作（滑动 / 按键 / 滚轮）
        if first_ev.action_type in ("Swipe", "ClickKey", "Scroll"):
            base.recognition_type = "DirectHit"
            if first_ev.action_type == "Swipe":
                base.name = f"滑动_{first_ev.x}_{first_ev.y}_到_{first_ev.x2}_{first_ev.y2}"
                base.desc = f"从 ({first_ev.x},{first_ev.y}) 滑动至 ({first_ev.x2},{first_ev.y2})"
            elif first_ev.action_type == "ClickKey":
                base.name = f"按键_{first_ev.keycode}"
                base.desc = f"发送按键 keycode={first_ev.keycode}"
            else:
                base.name = f"滚轮_{first_ev.scroll_dy}"
                base.desc = f"滚轮滚动 dx={first_ev.scroll_dx}, dy={first_ev.scroll_dy}"
            return base

        # --------------------------------------------------------------
        # 策略 1：优先使用 MaaFramework 原生 PaddleOCR 检测点击点文字
        # --------------------------------------------------------------
        ocr_hit = self._try_ocr_strategy(pre_png, w, h, first_ev.x, first_ev.y)
        if ocr_hit is not None:
            text, roi, text_box, score, unique_full = ocr_hit
            base.recognition_type = "OCR"
            base.expected_text = text
            base.template_box = text_box
            base.roi = roi
            base.threshold = 0.5
            base.confidence = round(score, 3)
            base.uniqueness_gap = 1.0 if unique_full else 0.5
            base.name = f"点击_{sanitize_identifier(text, f'文字{order:02d}')}"
            base.desc = (
                f"原生 OCR 识别「{text}」(置信度 {score:.2f})"
                + (f"，已自动合并 {merged_cnt} 次卡顿复点" if merged_cnt else "")
            )
            return base

        # --------------------------------------------------------------
        # 策略 2：纯图标/无文字按钮 -> 自适应边界抠图 + TemplateMatch 闭环自检
        # --------------------------------------------------------------
        tpl_hit = self._try_template_strategy(
            pre_png=pre_png,
            pre_img=pre_img,
            post_img=post_img,
            cx=first_ev.x,
            cy=first_ev.y,
            templates_dir=templates_dir,
            step_id=step_id,
            template_hashes=template_hashes,
        )
        if tpl_hit is not None:
            fname, box_xywh, roi, score, gap, threshold, reused = tpl_hit
            base.recognition_type = "TemplateMatch"
            base.template_file = fname
            base.template_box = box_xywh
            base.roi = roi
            base.threshold = threshold
            base.confidence = round(score, 3)
            base.uniqueness_gap = round(gap, 3)
            base.name = f"点击图标_{order:02d}_{first_ev.x}_{first_ev.y}"
            base.desc = (
                f"自动抠图模板匹配 (自检分 {score:.2f}, 区分度 {gap:.2f}"
                + (", 已复用去重素材)" if reused else ")")
                + (f"，已合并 {merged_cnt} 次卡顿复点" if merged_cnt else "")
            )
            if gap < 0.12:
                base.warnings.append("画面存在相似图标，已自动收紧识别区域 ROI 与提高阈值")
            return base

        # --------------------------------------------------------------
        # 策略 3：空白区/纯色动画点击 -> 安全降级 DirectHit ([x, y, 1, 1])
        # --------------------------------------------------------------
        base.recognition_type = "DirectHit"
        base.name = f"坐标点击_{order:02d}_{first_ev.x}_{first_ev.y}"
        base.desc = f"空白/动态过渡区直接点击 ({first_ev.x}, {first_ev.y})"
        base.warnings.append("点击处无明显文字或图标特征，已自动设为坐标点击；可在画布框选特征图标切换为模板匹配")
        return base

    def _try_ocr_strategy(
        self, pre_png: bytes, w: int, h: int, cx: int, cy: int
    ) -> tuple[str, list[int], list[int], float, bool] | None:
        if not self.runtime.ocr_available or not pre_png:
            return None

        # 先在点击点周围局部窗口跑 OCR（速度快且不受远端杂字干扰）
        local_roi = expand_roi([cx - 160, cy - 80, 320, 160], w, h, 0, 0)
        res = self.runtime.recognize_ocr(pre_png, roi=local_roi, threshold=0.35)
        items = (res.get("detail") or {}).get("all") or []
        if not items:
            return None

        # 寻找包含或紧邻点击点 (cx, cy) 的稳定文本
        best_item = None
        best_dist = 9999.0
        for item in items:
            txt = str(item.get("text", "")).strip()
            score = float(item.get("score", 0.0))
            box = item.get("box") or [0, 0, 0, 0]
            if score < 0.65 or not is_stable_ui_text(txt):
                continue
            bx, by, bw, bh = [int(v) for v in box]
            # 允许按钮文字周围有适度留白内边距（水平 48px、垂直 28px）
            pad_x = max(36, int(bw * 0.4))
            pad_y = max(24, int(bh * 0.65))
            if (bx - pad_x) <= cx <= (bx + bw + pad_x) and (by - pad_y) <= cy <= (by + bh + pad_y):
                dist = math.hypot(cx - (bx + bw / 2.0), cy - (by + bh / 2.0))
                if dist < best_dist:
                    best_dist = dist
                    best_item = (txt, [bx, by, bw, bh], score)

        if best_item is None:
            return None

        text, text_box, score = best_item

        # 全图复验该文字是否唯一，决定 ROI 宽松还是收紧
        full_res = self.runtime.recognize_ocr(pre_png, roi=None, expected=text, threshold=0.35)
        filtered = (full_res.get("detail") or {}).get("filtered") or []
        unique_full = len(filtered) <= 1

        if unique_full:
            roi = expand_roi(text_box, w, h, pad_x=110, pad_y=75)
        else:
            # 同屏多个同名按钮（如一排“领取”），精确锁死在当前点击按钮周围
            roi = expand_roi(text_box, w, h, pad_x=34, pad_y=26)

        return text, roi, text_box, score, unique_full

    def _evaluate_template_result(
        self, res: dict[str, Any], target_x: int, target_y: int
    ) -> tuple[float, float, bool]:
        if not res.get("hit"):
            return 0.0, 0.0, False
        det = res.get("detail") or {}
        best = det.get("best") or {}
        best_box = best.get("box") or res.get("box") or [0, 0, 0, 0]
        best_score = float(best.get("score", 0.0))

        bx, by, bw, bh = [int(v) for v in best_box]
        center_ok = (bx - 16) <= target_x <= (bx + bw + 16) and (by - 16) <= target_y <= (by + bh + 16)
        if not center_ok:
            return best_score, 0.0, False

        # 计算与非重叠次高干扰项的区分度
        second_score = 0.0
        for item in det.get("all") or []:
            ibox = item.get("box") or [0, 0, 0, 0]
            iscore = float(item.get("score", 0.0))
            if box_iou(best_box, ibox) < 0.25:
                second_score = max(second_score, iscore)

        gap = max(0.0, best_score - second_score)
        return best_score, gap, True

    def _try_template_strategy(
        self,
        pre_png: bytes,
        pre_img: Image.Image,
        post_img: Image.Image | None,
        cx: int,
        cy: int,
        templates_dir: Path,
        step_id: str,
        template_hashes: list[tuple[str, str]],
    ) -> tuple[str, list[int], list[int], float, float, float, bool] | None:
        w, h = pre_img.size
        candidates = generate_crop_candidates(pre_img, post_img, cx, cy)
        best_choice = None
        best_rank = -1.0

        for idx, (tag, box_xyxy) in enumerate(candidates):
            tex = local_texture_score(pre_img, box_xyxy)
            if tex < 10.5:
                continue

            x1, y1, x2, y2 = box_xyxy
            box_xywh = [x1, y1, x2 - x1, y2 - y1]
            crop_img = pre_img.crop(box_xyxy)
            crop_png = image_to_png(crop_img)

            # 先在全图或较大 ROI 上做原生 TemplateMatch 自检
            wide_roi = expand_roi(box_xywh, w, h, pad_x=180, pad_y=130)
            if self.runtime.available:
                res = self.runtime.recognize_template(
                    pre_png,
                    crop_png,
                    template_key=f"__cand_{step_id}_{idx}.png",
                    roi=wide_roi,
                    threshold=0.55,
                )
                score, gap, center_ok = self._evaluate_template_result(res, cx, cy)
                if not center_ok or score < 0.85:
                    continue
            else:
                score, gap = 0.95, 0.35

            # 优先边缘贴合且区分度高、尺寸适中的模板
            edge_bonus = 0.12 if tag in ("edge_auto", "diff_guided") else 0.0
            area = box_xywh[2] * box_xywh[3]
            size_bonus = 0.05 if 2200 <= area <= 26000 else 0.0
            rank = score * 0.5 + min(gap, 0.45) * 1.1 + edge_bonus + size_bonus

            if rank > best_rank:
                best_rank = rank
                best_choice = (crop_img, crop_png, box_xywh, score, gap)

        if best_choice is None:
            return None

        crop_img, crop_png, box_xywh, score, gap = best_choice
        # 如果大范围存在相似干扰项（gap 偏小），自动把 ROI 收紧到按钮周围
        if gap >= 0.18:
            final_roi = expand_roi(box_xywh, w, h, pad_x=130, pad_y=95)
            rec_threshold = 0.78
        else:
            final_roi = expand_roi(box_xywh, w, h, pad_x=45, pad_y=36)
            rec_threshold = 0.85

        # 素材去重：如果当前工程中已存在视觉几乎一致的图标模板，直接复用
        dh = compute_dhash(crop_img)
        reused = False
        chosen_name = f"{step_id}_btn.png"
        for existing_hash, existing_name in template_hashes:
            if dhash_distance(dh, existing_hash) <= 3:
                existing_path = templates_dir / existing_name
                if existing_path.exists():
                    ew, eh = Image.open(existing_path).size
                    if abs(ew - box_xywh[2]) <= 12 and abs(eh - box_xywh[3]) <= 12:
                        chosen_name = existing_name
                        reused = True
                        break

        if not reused:
            (templates_dir / chosen_name).write_bytes(crop_png)
            template_hashes.append((dh, chosen_name))

        return chosen_name, box_xywh, final_roi, score, gap, rec_threshold, reused

    # ------------------------------------------------------------------
    # 可选：多模态大模型 (VLM) 语义命名与流程体检（用户不配置则完全跳过）
    # ------------------------------------------------------------------
    def enhance_steps_with_vlm(self, session_dir: Path, steps: list[AnalyzedStep]) -> tuple[list[AnalyzedStep], str]:
        if not (self.config.vlm_api_base and self.config.vlm_api_key and self.config.vlm_model):
            return steps, "未配置 VLM API，已跳过（本地规则已完成自动命名）"

        prompt_file = Path(__file__).resolve().parents[1] / "prompts" / "vlm_flow_refine.md"
        if prompt_file.exists():
            system_prompt = prompt_file.read_text(encoding="utf-8")
        else:
            system_prompt = (
                "你是 MaaFramework 游戏自动化流程整理专家。下面是一组录制好的游戏操作步骤信息与对应截图。"
                "请为每个步骤给出简洁明确的中文节点名、一句话说明，并将明显的偶发弹窗标为 is_global_guard=true。"
                "严格返回 JSON 数组：[{\"step_id\":\"step_01\",\"name\":\"...\",\"desc\":\"...\",\"is_global_guard\":false}]。"
            )
        content: list[dict[str, Any]] = [{"type": "text", "text": system_prompt}]
        for st in steps[:12]:
            content.append(
                {
                    "type": "text",
                    "text": (
                        f"step_id={st.step_id}, 当前识别={st.recognition_type}, "
                        f"文字={st.expected_text}, 坐标=({st.click_x},{st.click_y}), 原名={st.name}"
                    ),
                }
            )
            pre_path = session_dir / st.pre_frame_file
            if pre_path.exists():
                img = Image.open(pre_path).resize((480, 270), Image.Resampling.BILINEAR)
                b64 = base64.b64encode(image_to_jpeg(img, quality=72)).decode("ascii")
                content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

        url = self.config.vlm_api_base.rstrip("/") + "/chat/completions"
        payload = json.dumps(
            {
                "model": self.config.vlm_model,
                "messages": [{"role": "user", "content": content}],
                "temperature": 0.2,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.config.vlm_api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["choices"][0]["message"]["content"]
        match = re.search(r"\[.*\]", text, re.S)
        if not match:
            return steps, "VLM 返回格式无法解析，已保留本地结果"
        arr = json.loads(match.group(0))
        by_id = {str(x.get("step_id")): x for x in arr if isinstance(x, dict)}
        updated = 0
        for st in steps:
            patch = by_id.get(st.step_id)
            if patch:
                if patch.get("name"):
                    st.name = sanitize_identifier(str(patch["name"]), st.name)
                if patch.get("desc"):
                    st.desc = str(patch["desc"])[:80]
                if "is_global_guard" in patch:
                    st.is_global_guard = bool(patch["is_global_guard"])
                updated += 1
        return steps, f"VLM 已优化 {updated} 个节点的语义命名与注释"
