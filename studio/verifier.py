"""一键试跑验证器与「卡住自动接管补录」引擎。

支持：
1. 真实 ADB / Win32 控制器 -> 直接调用 MaaFramework 原生 MaaTaskerPostTask 全真执行；
2. 内置演示靶场控制器 -> 使用相同的编译产物 + MaaFramework 原生 OCR/TemplateMatch 执行完整状态机（含 timeout -> on_error 复点、max_hit、inverse 消失确认、[JumpBack] 弹窗回跳）；
3. 当任一节点超时未命中进入失败时，自动截取现场画面并触发 `takeover_required` 事件，引导用户点一下画面即可补录为 `[JumpBack]` 容错节点。
"""

from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .analyzer import AnalyzedStep, TaskSegment
from .compiler import CompileOptions, compile_pipeline
from .demo_game import DemoGameController
from .image_ops import frame_diff_ratio
from .maa_bridge import (
    BaseController,
    MAA_STATUS_CANCELLED,
    MAA_STATUS_FAILED,
    MAA_STATUS_SUCCEEDED,
    MaaNativeController,
    MaaRuntime,
    run_native_tasker,
)


def materialize_runtime_bundle(
    session_dir: Path,
    compiled: dict[str, Any],
) -> Path:
    """将编译后的 Pipeline 与素材图落地到 session/runtime_bundle 供原生 MaaTasker 加载。"""
    bundle = session_dir / "runtime_bundle"
    if bundle.exists():
        shutil.rmtree(bundle, ignore_errors=True)
    pipe_dir = bundle / "pipeline"
    img_subdir = compiled["image_subdir"]
    img_dir = bundle / "image" / img_subdir
    pipe_dir.mkdir(parents=True, exist_ok=True)
    img_dir.mkdir(parents=True, exist_ok=True)

    (pipe_dir / "recorded_flow.json").write_text(
        json.dumps(compiled["pipeline"], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    tpl_src_dir = session_dir / "templates"
    for fname in compiled.get("used_templates", []):
        src = tpl_src_dir / fname
        if src.exists():
            shutil.copy2(src, img_dir / fname)

    return bundle


def _parse_ref(ref: str) -> tuple[bool, str]:
    jump_back = False
    name = str(ref)
    while name.startswith("[") and "]" in name:
        tag, name = name[1:].split("]", 1)
        if tag.strip().lower() == "jumpback":
            jump_back = True
    return jump_back, name


def _extract_reco(node: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    reco = node.get("recognition", "DirectHit")
    if isinstance(reco, dict):
        return str(reco.get("type", "DirectHit")), dict(reco.get("param") or {})
    param: dict[str, Any] = {}
    for k in ("roi", "expected", "template", "green_mask", "threshold", "order_by", "method", "lower", "upper", "count"):
        if k in node:
            param[k] = node[k]
    return str(reco), param


def _extract_action(node: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    act = node.get("action", "DoNothing")
    if isinstance(act, dict):
        return str(act.get("type", "DoNothing")), dict(act.get("param") or {})
    param: dict[str, Any] = {}
    for k in ("target", "begin", "end", "duration", "key", "dx", "dy"):
        if k in node:
            param[k] = node[k]
    return str(act), param


class DryRunVerifier:
    """管理当前会话的一键试跑生命周期与实时日志/状态广播。"""

    def __init__(
        self,
        runtime: MaaRuntime,
        on_event: Callable[[str, dict[str, Any]], None],
    ):
        self.runtime = runtime
        self.on_event = on_event
        self.running = False
        self._stop_flag = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_result: dict[str, Any] = {}

    def start_run(
        self,
        controller: BaseController,
        session_dir: Path,
        steps: list[AnalyzedStep],
        compile_options: CompileOptions,
        tasks: list[TaskSegment] | None = None,
        only_task_id: str | None = None,
        start_step_id: str | None = None,
        pause_capture_cb: Callable[[bool], None] | None = None,
        timeout_sec: float = 180.0,
    ) -> dict[str, Any]:
        if self.running:
            raise RuntimeError("已有试跑任务正在运行，请先停止")
        compiled = compile_pipeline(
            steps, compile_options, tasks=tasks, only_task_id=only_task_id, start_step_id=start_step_id
        )
        bundle = materialize_runtime_bundle(session_dir, compiled)

        self._stop_flag.clear()
        self.running = True
        self.last_result = {"status": "running", "entry": compiled["entry"], "events": []}

        def _worker():
            if pause_capture_cb:
                pause_capture_cb(True)
            t0 = time.monotonic()
            retry_count = 0
            guard_hits = 0
            failed_node = ""
            node_to_step = compiled["node_to_step"]
            trace_events: list[dict[str, Any]] = []
            self.on_event("verify_start", {"entry": compiled["entry"], "stats": compiled["stats"], "start_step_id": start_step_id})

            def _emit_node_event(msg: str, detail: dict[str, Any]):
                nonlocal retry_count, guard_hits, failed_node
                nname = str(detail.get("name", ""))
                step_id = node_to_step.get(nname, "")
                is_retry = nname.endswith("_Retry")
                is_jb = bool(detail.get("jump_back"))
                if msg == "Node.Recognition.Succeeded" and is_retry:
                    retry_count += 1
                if msg == "Node.Recognition.Succeeded" and is_jb and "_Guard" in nname:
                    guard_hits += 1
                if msg in ("Node.PipelineNode.Failed", "Node.Action.Failed"):
                    failed_node = nname
                payload = {
                    "msg": msg,
                    "node": nname,
                    "step_id": step_id,
                    "detail": detail,
                    "retry_count": retry_count,
                    "is_retry": is_retry,
                    "is_jumpback": is_jb,
                    "ts": round(time.monotonic() - t0, 2),
                }
                if len(trace_events) < 300:
                    trace_events.append(payload)
                self.on_event("verify_event", payload)

            try:
                if isinstance(controller, MaaNativeController):
                    status, err = run_native_tasker(
                        runtime=self.runtime,
                        controller=controller,
                        bundle_dir=bundle,
                        entry_node=compiled["entry"],
                        on_event=_emit_node_event,
                        stop_flag=self._stop_flag,
                        timeout_sec=timeout_sec,
                    )
                else:
                    status, err, failed_node_sim, retry_sim = self._run_simulated_tasker(
                        controller=controller,
                        bundle_dir=bundle,
                        compiled=compiled,
                        on_event=_emit_node_event,
                        timeout_sec=timeout_sec,
                    )
                    if failed_node_sim:
                        failed_node = failed_node_sim
                    retry_count = max(retry_count, retry_sim)

                elapsed = round(time.monotonic() - t0, 2)
                succeeded = status == MAA_STATUS_SUCCEEDED
                cancelled = self._stop_flag.is_set() or status == MAA_STATUS_CANCELLED

                # 失败时留存现场截图作为排障证据（借鉴 MaaTrace / MaaEvidenceKit）
                failure_screen = ""
                if (not succeeded) and (not cancelled):
                    try:
                        fpng, _, _ = controller.screencap()
                        failure_screen = "last_failure_screen.png"
                        (session_dir / failure_screen).write_bytes(fpng)
                    except Exception:
                        failure_screen = ""

                trace_doc = {
                    "recorded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "entry": compiled["entry"],
                    "only_task_id": only_task_id or "",
                    "start_step_id": start_step_id or "",
                    "status": "cancelled" if cancelled else ("succeeded" if succeeded else "failed"),
                    "code": status,
                    "elapsed_sec": elapsed,
                    "retry_count": retry_count,
                    "guard_hits": guard_hits,
                    "failed_node": failed_node,
                    "failed_step_id": node_to_step.get(failed_node, ""),
                    "failure_screen": failure_screen,
                    "error": err,
                    "events": trace_events,
                }
                try:
                    (session_dir / "last_trace.json").write_text(
                        json.dumps(trace_doc, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                except Exception:
                    pass

                result = {
                    "status": trace_doc["status"],
                    "code": status,
                    "elapsed_sec": elapsed,
                    "retry_count": retry_count,
                    "guard_hits": guard_hits,
                    "failed_node": failed_node,
                    "failed_step_id": trace_doc["failed_step_id"],
                    "failure_screen": failure_screen,
                    "error": err,
                    "events_count": len(trace_events),
                    "takeover_available": (not succeeded) and (not cancelled),
                }
                self.last_result = result
                self.on_event("verify_done", result)
                if result["takeover_available"]:
                    self.on_event(
                        "takeover_required",
                        {
                            "failed_node": failed_node,
                            "failed_step_id": result["failed_step_id"],
                            "message": "流程等待超时或遇到未知弹窗：请直接点击左侧游戏画面处理，系统将自动补录为全局容错分支！",
                        },
                    )
            finally:
                self.running = False
                if pause_capture_cb:
                    pause_capture_cb(False)

        self._thread = threading.Thread(target=_worker, name="StudioVerifyRunner", daemon=True)
        self._thread.start()
        return {"started": True, "entry": compiled["entry"], "stats": compiled["stats"]}

    def stop_run(self) -> None:
        self._stop_flag.set()

    def _run_simulated_tasker(
        self,
        controller: BaseController,
        bundle_dir: Path,
        compiled: dict[str, Any],
        on_event: Callable[[str, dict[str, Any]], None],
        timeout_sec: float,
    ) -> tuple[int, str, str, int]:
        """在演示靶场上用真实的 MaaFramework OCR / TemplateMatch 精确执行 MaaFW v5 状态机。"""
        pipeline: dict[str, dict[str, Any]] = compiled["pipeline"]
        entry = compiled["entry"]
        img_root = bundle_dir / "image"
        hit_counts: dict[str, int] = {}
        jump_stack: list[str] = []
        cur_name = entry
        start_t = time.monotonic()
        retry_count = 0

        def _check_node_reco(node_name: str, screen_png: bytes) -> tuple[bool, list[int], float]:
            node = pipeline[node_name]
            max_hit = int(node.get("max_hit", 10**9))
            if hit_counts.get(node_name, 0) >= max_hit:
                return False, [0, 0, 0, 0], 0.0

            reco_type, param = _extract_reco(node)
            inverse = bool(node.get("inverse", False))
            hit = False
            box = [0, 0, 0, 0]
            score = 1.0

            if reco_type == "DirectHit":
                hit = True
            elif reco_type == "OCR":
                exps = param.get("expected")
                exp_list = exps if isinstance(exps, list) else [exps]
                for exp in exp_list:
                    res = self.runtime.recognize_ocr(
                        screen_png,
                        roi=param.get("roi"),
                        expected=exp,
                        threshold=float(param.get("threshold", 0.3)),
                    )
                    if res.get("hit"):
                        hit = True
                        box = res.get("box") or [0, 0, 0, 0]
                        best = (res.get("detail") or {}).get("best") or {}
                        score = float(best.get("score", 0.0))
                        break
            elif reco_type in ("TemplateMatch", "FeatureMatch"):
                tpl_ref = param.get("template", "")
                tpl_list = tpl_ref if isinstance(tpl_ref, list) else ([tpl_ref] if tpl_ref else [])
                gmask = bool(param.get("green_mask", False))
                for t_i, tref in enumerate(tpl_list):
                    tpl_path = img_root / str(tref)
                    if not tpl_path.exists():
                        continue
                    if reco_type == "TemplateMatch":
                        res = self.runtime.recognize_template(
                            screen_png,
                            tpl_path.read_bytes(),
                            template_key=f"__sim_{node_name}_{t_i}.png",
                            roi=param.get("roi"),
                            threshold=float(param.get("threshold", 0.7)),
                            green_mask=gmask,
                        )
                    else:
                        res = self.runtime.recognize_feature(
                            screen_png,
                            tpl_path.read_bytes(),
                            template_key=f"__simf_{node_name}_{t_i}.png",
                            roi=param.get("roi"),
                            count=int(param.get("count", 4)),
                            green_mask=gmask,
                        )
                    if res.get("hit"):
                        hit = True
                        box = res.get("box") or [0, 0, 0, 0]
                        best = (res.get("detail") or {}).get("best") or {}
                        score = float(best.get("score", best.get("count", 1.0)))
                        break
            elif reco_type == "ColorMatch":
                lows = param.get("lower") or []
                ups = param.get("upper") or []
                if lows and ups:
                    l0 = lows[0] if isinstance(lows[0], list) else lows
                    u0 = ups[0] if isinstance(ups[0], list) else ups
                    res = self.runtime.recognize_color(
                        screen_png,
                        lower=l0,
                        upper=u0,
                        roi=param.get("roi"),
                        count=int(param.get("count", 120)),
                        method=int(param.get("method", 4)),
                    )
                    hit = bool(res.get("hit"))
                    box = res.get("box") or [0, 0, 0, 0]
                    best = (res.get("detail") or {}).get("best") or {}
                    score = float(best.get("count", 1.0 if hit else 0.0))

            if inverse:
                hit = not hit
            return hit, box, score

        def _exec_action(node_name: str, matched_box: list[int]) -> bool:
            node = pipeline[node_name]
            act_type, param = _extract_action(node)
            if act_type == "DoNothing":
                return True
            repeat = max(1, int(node.get("repeat", 1)))
            for r in range(repeat):
                if act_type == "Click":
                    tgt = param.get("target", True)
                    if isinstance(tgt, list) and len(tgt) >= 2:
                        tx = int(tgt[0] + (tgt[2] // 2 if len(tgt) >= 4 else 0))
                        ty = int(tgt[1] + (tgt[3] // 2 if len(tgt) >= 4 else 0))
                    else:
                        tx = int(matched_box[0] + matched_box[2] // 2)
                        ty = int(matched_box[1] + matched_box[3] // 2)
                    controller.click(tx, ty)
                elif act_type == "LongPress":
                    tgt = param.get("target", True)
                    if isinstance(tgt, list) and len(tgt) >= 2:
                        tx, ty = int(tgt[0]), int(tgt[1])
                    else:
                        tx = int(matched_box[0] + matched_box[2] // 2)
                        ty = int(matched_box[1] + matched_box[3] // 2)
                    controller.long_press(tx, ty, int(param.get("duration", 800)))
                elif act_type == "Swipe":
                    b = param.get("begin", [0, 0, 1, 1])
                    e = param.get("end", [0, 0, 1, 1])
                    controller.swipe(int(b[0]), int(b[1]), int(e[0]), int(e[1]), int(param.get("duration", 350)))
                elif act_type == "ClickKey":
                    keys = param.get("key") or []
                    if keys:
                        controller.click_key(int(keys[0]))
                if r + 1 < repeat:
                    time.sleep(max(0.05, int(node.get("repeat_delay", 200)) / 1000.0))
            return True

        # 入口执行（DirectHit + DoNothing）
        matched_box = [0, 0, 0, 0]
        skip_action_once = False
        while True:
            if self._stop_flag.is_set():
                return MAA_STATUS_CANCELLED, "用户已停止", cur_name, retry_count
            if time.monotonic() - start_t > timeout_sec:
                return MAA_STATUS_FAILED, "达到总超时时间", cur_name, retry_count

            node = pipeline.get(cur_name)
            if node is None:
                return MAA_STATUS_FAILED, f"找不到节点: {cur_name}", cur_name, retry_count

            if not skip_action_once:
                on_event("Node.Action.Starting", {"name": cur_name})
                _exec_action(cur_name, matched_box)
                on_event("Node.Action.Succeeded", {"name": cur_name})

                # post_wait_freezes（在演示模式适当缩短以加快体验，但保持行为一致）
                wf = node.get("post_wait_freezes")
                if wf:
                    f_ms = int(wf.get("time", 300)) if isinstance(wf, dict) else int(wf)
                    wait_s = min(0.35, f_ms / 1000.0)
                    prev_png, _, _ = controller.screencap()
                    time.sleep(wait_s)
                    cur_png, _, _ = controller.screencap()
                    if frame_diff_ratio(prev_png, cur_png) > 0.05:
                        time.sleep(wait_s)

                # post_delay（在演示靶场适当封顶在 0.45s 以便流畅可视化，真实设备走原生 MaaTasker）
                p_delay_ms = int(node.get("post_delay", 200))
                sleep_s = min(0.45, p_delay_ms / 1000.0) if isinstance(controller, DemoGameController) else (p_delay_ms / 1000.0)
                if sleep_s > 0:
                    time.sleep(sleep_s)
            skip_action_once = False

            next_list = node.get("next") or []
            if not next_list:
                if jump_stack:
                    cur_name = jump_stack.pop()
                    matched_box = [0, 0, 0, 0]
                    skip_action_once = True
                    continue
                on_event("Node.PipelineNode.Succeeded", {"name": cur_name})
                return MAA_STATUS_SUCCEEDED, "", "", retry_count

            # 轮询 next 列表直到命中或超时
            on_event("Node.NextList.Starting", {"name": cur_name, "list": [{"name": str(x)} for x in next_list]})
            node_timeout_ms = int(node.get("timeout", 20000))
            if isinstance(controller, DemoGameController):
                # 演示靶场里将等待超时压缩到 1.8~3.0s 方便秒级观察自动复点效果
                node_timeout_s = min(2.4, max(1.2, node_timeout_ms / 3000.0))
                rate_s = 0.25
            else:
                node_timeout_s = node_timeout_ms / 1000.0
                rate_s = max(0.15, int(node.get("rate_limit", 500)) / 1000.0)

            poll_t0 = time.monotonic()
            hit_next = None
            hit_is_jumpback = False
            hit_box = [0, 0, 0, 0]

            while True:
                if self._stop_flag.is_set():
                    return MAA_STATUS_CANCELLED, "用户已停止", cur_name, retry_count
                screen_png, _, _ = controller.screencap()
                for ref in next_list:
                    jb, target_name = _parse_ref(str(ref))
                    if target_name not in pipeline:
                        continue
                    ok, box, score = _check_node_reco(target_name, screen_png)
                    if ok:
                        hit_counts[target_name] = hit_counts.get(target_name, 0) + 1
                        if target_name.endswith("_Retry"):
                            retry_count += 1
                        on_event(
                            "Node.Recognition.Succeeded",
                            {"name": target_name, "box": box, "score": round(score, 3), "jump_back": jb},
                        )
                        hit_next = target_name
                        hit_is_jumpback = jb
                        hit_box = box
                        break
                if hit_next is not None:
                    break
                if (time.monotonic() - poll_t0) >= node_timeout_s:
                    break
                time.sleep(rate_s)

            if hit_next is not None:
                if hit_is_jumpback:
                    jump_stack.append(cur_name)
                cur_name = hit_next
                matched_box = hit_box
                continue

            # 超时未命中 -> 检查 on_error（实现网络卡顿自动复点！）
            on_errors = node.get("on_error") or []
            err_hit = None
            err_box = [0, 0, 0, 0]
            if on_errors:
                screen_png, _, _ = controller.screencap()
                for ref in on_errors:
                    _, err_target = _parse_ref(str(ref))
                    if err_target not in pipeline:
                        continue
                    ok, box, score = _check_node_reco(err_target, screen_png)
                    if ok:
                        hit_counts[err_target] = hit_counts.get(err_target, 0) + 1
                        if err_target.endswith("_Retry"):
                            retry_count += 1
                        on_event(
                            "Node.Recognition.Succeeded",
                            {
                                "name": err_target,
                                "box": box,
                                "score": round(score, 3),
                                "via_on_error": True,
                            },
                        )
                        err_hit = err_target
                        err_box = box
                        break

            if err_hit is not None:
                cur_name = err_hit
                matched_box = err_box
                continue

            on_event("Node.PipelineNode.Failed", {"name": cur_name, "reason": "识别超时且无可用容错分支"})
            return MAA_STATUS_FAILED, f"节点 {cur_name} 等待下一界面超时", cur_name, retry_count
