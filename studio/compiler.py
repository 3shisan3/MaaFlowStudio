"""抗卡顿 + 自动复点 + 多任务拆分 MaaFramework v5 Pipeline 编译器。

核心能力：
1. 支持单任务与多任务分组（TaskSegment）同时编译：
   - 每个拆出的子任务拥有独立入口与完整抗卡顿状态机，可在客户端单独勾选执行；
   - 当包含 2 个及以上子任务时，自动使用纯 MaaFramework v5 原生 [JumpBack] + max_hit=1 门控生成「一条龙顺序执行全部」合集任务（零自定义 Agent 依赖，通用所有 MaaFramework 项目！）；
   - 全局异常/弹窗容错节点以 [JumpBack] 共享挂载到所有子任务；
2. 冲突避让：传入目标已有项目节点集合 `existing_node_names` 时自动规避重名冲突；
3. 同时支持 Pipeline v1（MaaPCR 风格）与 Pipeline v2（M9A / 标准 v5 风格）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .analyzer import AnalyzedStep, TaskSegment, sanitize_identifier
from .config import ANTI_LAG_PROFILES


@dataclass
class CompileOptions:
    task_name: str = "RecordedTask"
    task_label: str = "录制任务"
    task_group: str = "daily"
    image_subdir: str = "recorded_task"
    pipeline_format: str = "v1"  # v1 (MaaPCR) | v2 (M9A)
    anti_lag_profile: str = "standard"  # fast | standard | weak_net
    auto_retry: bool = True
    verify_last_step_gone: bool = True
    use_wait_freezes: bool | None = None
    include_combo_task: bool = True


# 借鉴 prettier-plugin-maafw-sort：按 MaaFramework 节点执行生命周期排序 JSON 字段
_NODE_FIELD_ORDER = [
    "desc",
    "enabled",
    "max_hit",
    "recognition",
    "roi",
    "roi_offset",
    "template",
    "green_mask",
    "expected",
    "method",
    "lower",
    "upper",
    "count",
    "threshold",
    "order_by",
    "inverse",
    "pre_wait_freezes",
    "pre_delay",
    "action",
    "target",
    "target_offset",
    "begin",
    "end",
    "duration",
    "key",
    "dx",
    "dy",
    "repeat",
    "repeat_wait_freezes",
    "repeat_delay",
    "post_wait_freezes",
    "post_delay",
    "rate_limit",
    "timeout",
    "next",
    "on_error",
    "anchor",
    "focus",
    "attach",
]
_ORDER_RANK = {k: i for i, k in enumerate(_NODE_FIELD_ORDER)}


def sort_node_fields(node: dict[str, Any]) -> dict[str, Any]:
    return dict(sorted(node.items(), key=lambda kv: (_ORDER_RANK.get(kv[0], 999), kv[0])))


def _make_node_base(
    step: AnalyzedStep,
    image_subdir: str,
    pipeline_format: str,
    inverse: bool = False,
    override_action_none: bool = False,
) -> dict[str, Any]:
    reco_type = step.recognition_type or "DirectHit"
    reco_param: dict[str, Any] = {}

    if reco_type == "OCR":
        exps = [step.expected_text, *(step.extra_expected_texts or [])]
        exps = [e for e in exps if e]
        if len(exps) == 1:
            reco_param["expected"] = exps[0]
        elif len(exps) > 1:
            reco_param["expected"] = exps
        if step.roi and len(step.roi) == 4:
            reco_param["roi"] = [int(v) for v in step.roi]
        if step.threshold and step.threshold != 0.3:
            reco_param["threshold"] = round(float(step.threshold), 2)
    elif reco_type in ("TemplateMatch", "FeatureMatch"):
        tpls = [step.template_file, *(step.extra_templates or [])]
        tpls = [t for t in tpls if t]
        rel_tpls = [(f"{image_subdir}/{t}" if image_subdir else t).replace("\\", "/") for t in tpls]
        if len(rel_tpls) == 1:
            reco_param["template"] = rel_tpls[0]
        elif len(rel_tpls) > 1:
            reco_param["template"] = rel_tpls
        if step.green_mask:
            reco_param["green_mask"] = True
        if step.roi and len(step.roi) == 4:
            reco_param["roi"] = [int(v) for v in step.roi]
        if reco_type == "TemplateMatch":
            reco_param["threshold"] = round(float(step.threshold or 0.8), 2)
        else:
            reco_param["count"] = max(2, int(step.feature_count or 4))
    elif reco_type == "ColorMatch":
        reco_param["method"] = 4  # RGB
        if len(step.color_lower) == 3 and len(step.color_upper) == 3:
            reco_param["lower"] = [[int(v) for v in step.color_lower]]
            reco_param["upper"] = [[int(v) for v in step.color_upper]]
        reco_param["count"] = max(10, int(step.color_count or 120))
        if step.roi and len(step.roi) == 4:
            reco_param["roi"] = [int(v) for v in step.roi]
    else:
        reco_type = "DirectHit"

    act_type = "DoNothing" if override_action_none else (step.action_type or "Click")
    act_param: dict[str, Any] = {}

    if act_type == "Click":
        if reco_type == "DirectHit":
            act_param["target"] = [int(step.click_x), int(step.click_y), 1, 1]
    elif act_type == "LongPress":
        act_param["duration"] = max(500, int(step.duration_ms or 800))
        if reco_type == "DirectHit":
            act_param["target"] = [int(step.click_x), int(step.click_y), 1, 1]
    elif act_type == "Swipe":
        act_param["begin"] = [int(step.click_x), int(step.click_y), 1, 1]
        act_param["end"] = [int(step.end_x), int(step.end_y), 1, 1]
        act_param["duration"] = max(150, int(step.duration_ms or 350))
    elif act_type == "ClickKey":
        act_param["key"] = [int(step.keycode)]
    elif act_type == "Scroll":
        act_param["dx"] = int(step.scroll_dx)
        act_param["dy"] = int(step.scroll_dy)
        act_param["target"] = [int(step.click_x), int(step.click_y), 1, 1]

    node: dict[str, Any] = {}
    if pipeline_format == "v2":
        node["recognition"] = {"type": reco_type, "param": reco_param} if reco_param else {"type": reco_type}
        node["action"] = {"type": act_type, "param": act_param} if act_param else {"type": act_type}
    else:
        node["recognition"] = reco_type
        node.update(reco_param)
        node["action"] = act_type
        node.update(act_param)

    if inverse:
        node["inverse"] = True
    return node


def _direct_noop(pipeline_format: str) -> dict[str, Any]:
    if pipeline_format == "v2":
        return {"recognition": {"type": "DirectHit"}, "action": {"type": "DoNothing"}}
    return {"recognition": "DirectHit", "action": "DoNothing"}


def _alloc_unique(candidate: str, used: set[str]) -> str:
    if candidate not in used:
        used.add(candidate)
        return candidate
    idx = 2
    while f"{candidate}_{idx}" in used:
        idx += 1
    final = f"{candidate}_{idx}"
    used.add(final)
    return final


def compile_multi_task_bundle(
    tasks: list[TaskSegment],
    steps: list[AnalyzedStep],
    options: CompileOptions,
    existing_node_names: set[str] | None = None,
    only_task_id: str | None = None,
    start_step_id: str | None = None,
) -> dict[str, Any]:
    """将多任务分组 + 步骤列表编译为完整的 MaaFramework v5 Pipeline 资产包。"""
    profile = ANTI_LAG_PROFILES.get(options.anti_lag_profile, ANTI_LAG_PROFILES["standard"])
    use_freezes = profile["use_wait_freezes"] if options.use_wait_freezes is None else options.use_wait_freezes
    bundle_prefix = sanitize_identifier(options.task_name, "RecordedTask")
    subdir = re.sub(r"[^A-Za-z0-9_\-]+", "_", options.image_subdir.strip() or bundle_prefix.lower()).strip("_") or "recorded"

    used_names: set[str] = set(existing_node_names or ())
    enabled_steps = [s for s in steps if s.enabled]
    guard_steps = [s for s in enabled_steps if s.is_global_guard]

    # 若外部未传 tasks，构造默认单任务
    active_tasks = [t for t in tasks if t.enabled] if tasks else [
        TaskSegment(
            task_id="task_01",
            order=1,
            name=bundle_prefix,
            label=options.task_label or bundle_prefix,
            group=options.task_group or "daily",
            enabled=True,
        )
    ]
    if only_task_id:
        active_tasks = [t for t in active_tasks if t.task_id == only_task_id]

    # 支持「从此步续跑」：如果指定 start_step_id，自动裁剪该步之前的主步骤（保留所有全局容错）
    if start_step_id:
        target_step = next((s for s in enabled_steps if s.step_id == start_step_id and not s.is_global_guard), None)
        if target_step is not None:
            active_tasks = [t for t in active_tasks if t.task_id == target_step.task_id]
            task_main = [s for s in enabled_steps if not s.is_global_guard and s.task_id == target_step.task_id]
            start_pos = next((i for i, s in enumerate(task_main) if s.step_id == start_step_id), 0)
            keep_ids = {s.step_id for s in task_main[start_pos:]}
            enabled_steps = [s for s in enabled_steps if s.is_global_guard or s.step_id in keep_ids]

    pipeline: dict[str, Any] = {}
    step_to_node: dict[str, str] = {}
    node_to_step: dict[str, str] = {}

    # 1. 编译共享全局容错弹窗节点（[JumpBack]）
    guard_node_names: list[str] = []
    for g_idx, gstep in enumerate(guard_steps, start=1):
        gname = _alloc_unique(
            f"{bundle_prefix}_Guard{g_idx:02d}_{sanitize_identifier(gstep.name, f'Popup{g_idx}')}",
            used_names,
        )
        gnode = _make_node_base(gstep, subdir, options.pipeline_format)
        if gstep.desc:
            gnode["desc"] = gstep.desc
        gnode["post_delay"] = max(600, min(2000, int(gstep.post_delay_ms or 1000)))
        gnode["next"] = []
        pipeline[gname] = gnode
        guard_node_names.append(gname)
        step_to_node[gstep.step_id] = gname
        node_to_step[gname] = gstep.step_id

    jumpback_guards = [f"[JumpBack]{gn}" for gn in guard_node_names]

    # 按 task_id 归集主步骤（兜底把未知 task_id 的步骤归到第一个任务）
    valid_tids = {t.task_id for t in active_tasks}
    steps_by_task: dict[str, list[AnalyzedStep]] = {t.task_id: [] for t in active_tasks}
    for st in enabled_steps:
        if st.is_global_guard:
            continue
        if st.task_id in valid_tids:
            steps_by_task[st.task_id].append(st)
        elif not only_task_id and active_tasks:
            steps_by_task[active_tasks[0].task_id].append(st)

    compiled_tasks: list[dict[str, Any]] = []
    retry_nodes_cnt = 0
    total_main_steps = 0
    per_task_pipelines: dict[str, dict[str, Any]] = {}

    # 2. 逐个子任务编译独立入口与抗卡顿状态机
    for t_idx, seg in enumerate(active_tasks, start=1):
        seg_steps = steps_by_task.get(seg.task_id) or []
        if not seg_steps:
            continue
        total_main_steps += len(seg_steps)
        t_ident = sanitize_identifier(seg.name, f"{bundle_prefix}_{t_idx:02d}")
        entry_name = _alloc_unique(f"{t_ident}_Entry", used_names)
        seg_nodes: dict[str, Any] = {}

        # 为本子任务的主步骤分配全局唯一节点名
        main_node_names: list[str] = []
        for idx, st in enumerate(seg_steps, start=1):
            cand = _alloc_unique(
                f"{t_ident}_S{idx:02d}_{sanitize_identifier(st.name, f'Step{idx}')}",
                used_names,
            )
            main_node_names.append(cand)
            step_to_node[st.step_id] = cand
            node_to_step[cand] = st.step_id

        entry_timeout = max(15000, int(profile["retry_wait_ms"] * 2.5))
        entry_node = _direct_noop(options.pipeline_format)
        entry_node["desc"] = f"{seg.label or t_ident} 入口（抗卡顿档位: {options.anti_lag_profile}）"
        entry_node["rate_limit"] = int(profile["rate_limit"])
        entry_node["timeout"] = entry_timeout
        entry_node["next"] = [main_node_names[0], *jumpback_guards]
        pipeline[entry_name] = entry_node
        seg_nodes[entry_name] = entry_node

        for i, st in enumerate(seg_steps):
            cur_name = main_node_names[i]
            is_last = i == len(seg_steps) - 1
            next_main = main_node_names[i + 1] if not is_last else None

            p_delay = max(
                int(profile["post_delay_min"]),
                min(int(profile["post_delay_max"]), int(st.post_delay_ms or 900)),
            )
            base_wait = int(st.retry_wait_ms) if st.retry_wait_ms > 0 else int(profile["retry_wait_ms"])
            if st.lag_sensitive and st.retry_wait_ms == 0:
                base_wait = int(base_wait * 1.35)
            max_retry = int(st.max_retry) if st.max_retry > 0 else int(profile["max_retry"])
            if st.lag_sensitive and st.max_retry == 0:
                max_retry = min(6, max_retry + 1)

            node = _make_node_base(st, subdir, options.pipeline_format)
            if st.desc:
                node["desc"] = st.desc
            if st.repeat > 1:
                node["repeat"] = int(st.repeat)
                node["repeat_delay"] = 350
            node["post_delay"] = p_delay
            node["rate_limit"] = int(profile["rate_limit"])

            if use_freezes and st.action_type in ("Click", "LongPress", "Swipe"):
                node["post_wait_freezes"] = {
                    "time": int(profile["freeze_time_ms"]),
                    "threshold": 0.95,
                }

            if not is_last and next_main is not None:
                node["timeout"] = base_wait
                node["next"] = [next_main, *jumpback_guards]

                if options.auto_retry and max_retry > 0:
                    retry_name = _alloc_unique(f"{cur_name}_Retry", used_names)
                    retry_node = _make_node_base(st, subdir, options.pipeline_format)
                    retry_node["desc"] = f"卡顿自动复点：{st.name}（最多重试 {max_retry} 次）"
                    retry_node["max_hit"] = max_retry
                    retry_node["post_delay"] = int(p_delay * 1.25)
                    retry_node["rate_limit"] = int(profile["rate_limit"])
                    retry_node["timeout"] = base_wait
                    if use_freezes and st.action_type in ("Click", "LongPress", "Swipe"):
                        retry_node["post_wait_freezes"] = {
                            "time": int(profile["freeze_time_ms"]),
                            "threshold": 0.95,
                        }
                    retry_node["next"] = [next_main, *jumpback_guards]
                    retry_node["on_error"] = [retry_name]

                    node["on_error"] = [retry_name]
                    pipeline[cur_name] = node
                    pipeline[retry_name] = retry_node
                    seg_nodes[cur_name] = node
                    seg_nodes[retry_name] = retry_node
                    node_to_step[retry_name] = st.step_id
                    retry_nodes_cnt += 1
                else:
                    pipeline[cur_name] = node
                    seg_nodes[cur_name] = node
            else:
                can_confirm_gone = (
                    options.auto_retry
                    and options.verify_last_step_gone
                    and max_retry > 0
                    and st.recognition_type in ("OCR", "TemplateMatch", "FeatureMatch", "ColorMatch")
                )
                if can_confirm_gone:
                    confirm_name = _alloc_unique(f"{cur_name}_ConfirmGone", used_names)
                    retry_name = _alloc_unique(f"{cur_name}_Retry", used_names)

                    confirm_node = _make_node_base(
                        st, subdir, options.pipeline_format, inverse=True, override_action_none=True
                    )
                    confirm_node["desc"] = f"确认末步「{st.name}」已生效消失"
                    confirm_node["next"] = []

                    retry_node = _make_node_base(st, subdir, options.pipeline_format)
                    retry_node["desc"] = f"末步卡顿自动复点：{st.name}（最多重试 {max_retry} 次）"
                    retry_node["max_hit"] = max_retry
                    retry_node["post_delay"] = int(p_delay * 1.25)
                    retry_node["rate_limit"] = int(profile["rate_limit"])
                    retry_node["timeout"] = base_wait
                    retry_node["next"] = [confirm_name, *jumpback_guards]
                    retry_node["on_error"] = [retry_name]

                    node["timeout"] = base_wait
                    node["next"] = [confirm_name, *jumpback_guards]
                    node["on_error"] = [retry_name]

                    pipeline[cur_name] = node
                    pipeline[confirm_name] = confirm_node
                    pipeline[retry_name] = retry_node
                    seg_nodes[cur_name] = node
                    seg_nodes[confirm_name] = confirm_node
                    seg_nodes[retry_name] = retry_node
                    node_to_step[confirm_name] = st.step_id
                    node_to_step[retry_name] = st.step_id
                    retry_nodes_cnt += 1
                else:
                    node["next"] = []
                    pipeline[cur_name] = node
                    seg_nodes[cur_name] = node

        per_task_pipelines[seg.task_id] = seg_nodes
        compiled_tasks.append(
            {
                "task_id": seg.task_id,
                "name": t_ident,
                "label": seg.label or t_ident,
                "entry": entry_name,
                "group": [seg.group or options.task_group or "daily"],
                "step_count": len(seg_steps),
                "is_combo": False,
            }
        )

    # 3. 兜底空任务
    if not compiled_tasks:
        empty_entry = _alloc_unique(f"{bundle_prefix}_Entry", used_names)
        en = _direct_noop(options.pipeline_format)
        en["desc"] = f"{options.task_label}（当前无可执行的启用的主步骤）"
        en["next"] = []
        pipeline[empty_entry] = en
        return {
            "entry": empty_entry,
            "tasks": [],
            "pipeline": pipeline,
            "per_task_pipelines": {},
            "guard_nodes": {gn: pipeline[gn] for gn in guard_node_names},
            "step_to_node": step_to_node,
            "node_to_step": node_to_step,
            "image_subdir": subdir,
            "used_templates": [],
            "stats": {
                "nodes": len(pipeline),
                "task_count": 0,
                "main_steps": 0,
                "guards": len(guard_steps),
                "retry_nodes": 0,
            },
        }

    # 4. 多任务自动生成纯 MaaFW v5 一条龙合集入口（利用 [JumpBack] + max_hit=1 顺序串跑所有子任务）
    default_entry = compiled_tasks[0]["entry"]
    if len(compiled_tasks) >= 2 and options.include_combo_task and not only_task_id:
        combo_entry = _alloc_unique(f"{bundle_prefix}_All_Entry", used_names)
        combo_done = _alloc_unique(f"{bundle_prefix}_All_Done", used_names)
        gate_refs: list[str] = []

        for ct in compiled_tasks:
            gate_name = _alloc_unique(f"{bundle_prefix}_Run_{ct['name']}", used_names)
            gate_node = _direct_noop(options.pipeline_format)
            gate_node["desc"] = f"一条龙顺序调度子任务：{ct['label']}"
            gate_node["max_hit"] = 1
            gate_node["next"] = [ct["entry"]]
            pipeline[gate_name] = gate_node
            gate_refs.append(f"[JumpBack]{gate_name}")

        done_node = _direct_noop(options.pipeline_format)
        done_node["desc"] = "全部子任务一条龙执行完毕"
        done_node["next"] = []
        pipeline[combo_done] = done_node

        combo_node = _direct_noop(options.pipeline_format)
        combo_node["desc"] = f"{options.task_label} · 一条龙顺序执行全部 {len(compiled_tasks)} 个子任务"
        combo_node["next"] = [*gate_refs, combo_done]
        pipeline[combo_entry] = combo_node

        compiled_tasks.insert(
            0,
            {
                "task_id": "__combo_all__",
                "name": f"{bundle_prefix}_All",
                "label": f"{options.task_label}（一条龙全执行 · {len(compiled_tasks)}项）",
                "entry": combo_entry,
                "group": [options.task_group or "daily"],
                "step_count": total_main_steps,
                "is_combo": True,
            },
        )
        default_entry = combo_entry

    used_tpl_set: set[str] = set()
    for s in enabled_steps:
        if s.recognition_type in ("TemplateMatch", "FeatureMatch"):
            if s.template_file:
                used_tpl_set.add(s.template_file)
            for et in s.extra_templates or []:
                if et:
                    used_tpl_set.add(et)
    used_templates = sorted(used_tpl_set)

    # 按 MaaFramework 节点生命周期统一排序字段（借鉴 prettier-plugin-maafw-sort）
    pipeline = {k: sort_node_fields(v) for k, v in pipeline.items()}
    per_task_pipelines = {
        tid: {k: sort_node_fields(v) for k, v in pmap.items()}
        for tid, pmap in per_task_pipelines.items()
    }
    guard_nodes_sorted = {gn: pipeline[gn] for gn in guard_node_names}

    return {
        "entry": default_entry,
        "tasks": compiled_tasks,
        "pipeline": pipeline,
        "per_task_pipelines": per_task_pipelines,
        "guard_nodes": guard_nodes_sorted,
        "step_to_node": step_to_node,
        "node_to_step": node_to_step,
        "image_subdir": subdir,
        "used_templates": used_templates,
        "stats": {
            "nodes": len(pipeline),
            "task_count": sum(1 for t in compiled_tasks if not t.get("is_combo")),
            "exported_entries": len(compiled_tasks),
            "main_steps": total_main_steps,
            "guards": len(guard_steps),
            "retry_nodes": retry_nodes_cnt,
        },
    }


def compile_pipeline(
    steps: list[AnalyzedStep],
    options: CompileOptions,
    tasks: list[TaskSegment] | None = None,
    existing_node_names: set[str] | None = None,
    only_task_id: str | None = None,
    start_step_id: str | None = None,
) -> dict[str, Any]:
    """向后兼容封装：统一委托至 compile_multi_task_bundle。"""
    return compile_multi_task_bundle(
        tasks=tasks or [],
        steps=steps,
        options=options,
        existing_node_names=existing_node_names,
        only_task_id=only_task_id,
        start_step_id=start_step_id,
    )
