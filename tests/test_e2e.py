#!/usr/bin/env python3
"""MaaFlowStudio 端到端全真自动化验证脚本（含多任务自动拆分、一条龙串联试跑、防冲突无损导入）。

验证项：
1. 自动探测 MaaFramework v5 与 PaddleOCR 模型；
2. 录制含「纯图标 + 卡顿手动连点 + 连续做两套日常（回主页循环）」的长录制；
3. 自动清洗卡顿连点 + 原生 OCR/TemplateMatch + 主页回环自动拆分为 2 个独立任务；
4. 验证手动拆/合任务、单子任务试跑、纯 MaaFW v5 一条龙串联试跑 + 全程弱网吞包自动复点；
5. 验证偶发弹窗超时接管补录全局共享 [JumpBack] 后，弹窗+弱网复跑通关；
6. 验证 MaaPCR（含重名冲突主动避让、单文件多任务包、一任务一文件）、M9A (v2 自动注册 interface.json)、新游戏独立项目（含 --list 实测）全部 0 报错通过。
"""

from __future__ import annotations

import argparse
import json
import py_compile
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from studio.config import load_config
from studio.doctor import run_doctor
from studio.exporter import (
    export_for_m9a,
    export_for_maapcr,
    export_new_game_project,
    inspect_target_project,
)
from studio.server import StudioApp, create_server


def validate_maapcr_project_tree(maapcr_root: Path) -> None:
    """全量复刻 MaaPCR/tools/verify_pipeline.py，对整个项目所有任务文件查重、查图、查悬空引用。"""
    assets = maapcr_root / "assets"
    files = list((assets / "tasks").rglob("*.json"))
    img_root = assets / "resource" / "image"
    nodes: dict[str, Path] = {}
    all_tasks: list[dict] = []

    for p in files:
        doc = json.loads(p.read_text(encoding="utf-8-sig"))
        all_tasks.extend(doc.get("task", []))
        for name, node in doc.items():
            if isinstance(node, dict) and ("recognition" in node or "action" in node):
                assert name not in nodes, f"DUP NODE {name}: {nodes[name]} vs {p}"
                nodes[name] = p
                t = node.get("template")
                tl = [t] if isinstance(t, str) else (t if isinstance(t, list) else [])
                for ref in tl:
                    assert (img_root / ref).exists(), f"MISSING IMG {ref}"
                for ck in ("target", "begin", "end"):
                    cv = node.get(ck)
                    if isinstance(cv, list) and len(cv) == 4:
                        assert not (cv[2] == 0 and cv[3] == 0 and (cv[0] > 0 or cv[1] > 0)), f"ZERO-SIZE {ck}: {cv}"

    for p in files:
        doc = json.loads(p.read_text(encoding="utf-8-sig"))
        for name, node in doc.items():
            if isinstance(node, dict) and ("recognition" in node or "action" in node):
                for key in ("next", "on_error"):
                    for ref in node.get(key) or []:
                        target = str(ref)
                        while target.startswith("[") and "]" in target:
                            target = target.split("]", 1)[1]
                        assert target in nodes, f"DANGLING {p.name}:{name}.{key} -> {ref}"

    iface = json.loads((assets / "interface.json").read_text(encoding="utf-8-sig"))
    for imp in iface.get("import", []):
        assert (assets / imp).exists(), f"MISSING IMPORT {imp}"
    for t in all_tasks:
        assert t["entry"] in nodes, f"MISSING ENTRY {t}"


def wait_verify_done(app: StudioApp, max_wait: float = 60.0) -> dict:
    t0 = time.monotonic()
    while time.monotonic() - t0 < max_wait:
        if not app.verifier.running and app.verifier.last_result.get("status") != "running":
            return app.verifier.last_result
        time.sleep(0.2)
    raise TimeoutError("等待试跑结束超时")


def run_core_e2e(app: StudioApp, tmp_dir: Path) -> None:
    app.connect_device({"type": "demo", "simulate_lag": False})
    snap = app.recorder.get_latest_frame()
    assert snap is not None and len(snap.png) > 2000

    # 1. 一次连续录制：不点任何手动分段按钮，连续做完两轮日常（第1轮走纯图标宝箱，回主页后第2轮走OCR日常任务！）
    app.start_recording({"create_new": True, "task_name": "DailyBundle", "task_label": "每日日常"})

    # 第 1 套日常：纯图标宝箱 -> 卡顿连点「领取全部」 -> 「确认」 -> 「返回主页」
    app.recorder.perform_and_record("Click", x=1050, y=585)  # 纯图标宝箱
    time.sleep(0.4)
    app.demo_controller.set_simulation(simulate_lag=True)
    app.recorder.perform_and_record("Click", x=1045, y=635)  # 被吞包
    time.sleep(0.3)
    app.recorder.perform_and_record("Click", x=1048, y=632)  # 复点生效
    time.sleep(0.4)
    app.demo_controller.set_simulation(simulate_lag=False)
    app.recorder.perform_and_record("Click", x=640, y=520)  # 确认
    time.sleep(0.4)
    app.recorder.perform_and_record("Click", x=640, y=510)  # 返回主页！
    time.sleep(0.4)

    # 第 2 套日常（已回到主页，不点分段按钮，测主页回环自动拆分！）：「日常任务」 -> 「领取全部」 -> 「确认」
    app.recorder.perform_and_record("Click", x=820, y=585)  # OCR 文字按钮「日常任务」
    time.sleep(0.4)
    app.recorder.perform_and_record("Click", x=1045, y=635)  # 领取全部
    time.sleep(0.4)
    app.recorder.perform_and_record("Click", x=640, y=520)  # 确认
    time.sleep(0.4)

    analyzed = app.stop_recording_and_analyze()
    tasks = analyzed["tasks"]
    steps = analyzed["steps"]
    summary = analyzed["summary"]
    print(f"[2/6] 自动分析 + 主页回环多任务拆分结果: {json.dumps(summary, ensure_ascii=False)}")

    assert summary["raw_count"] == 8, f"应录到 8 次原始点击，实际 {summary['raw_count']}"
    assert summary["merged_lag_clicks"] == 1, f"应折叠 1 次卡顿连点，实际 {summary['merged_lag_clicks']}"
    assert len(steps) == 7, f"清洗后应为 7 步，实际 {len(steps)}"
    assert summary["split_mode"] == "home_loop_auto", f"应自动触发主页回环拆分: {summary}"
    assert len(tasks) == 2, f"应自动拆分为 2 个独立任务，实际 {len(tasks)}: {tasks}"
    assert steps[0]["recognition_type"] == "TemplateMatch" and steps[0]["confidence"] >= 0.85
    assert steps[1]["recognition_type"] == "OCR" and "领取全部" in steps[1]["expected_text"]
    assert steps[4]["task_id"] == tasks[1]["task_id"] and "日常任务" in steps[4]["expected_text"]
    print(
        f"[3/6] 自动拆分断言通过: 任务1={tasks[0]['name']}({sum(1 for s in steps if s['task_id']==tasks[0]['task_id'])}步), "
        f"任务2={tasks[1]['name']}({sum(1 for s in steps if s['task_id']==tasks[1]['task_id'])}步)"
    )

    # 验证手动拆分与合并
    sp = app.split_task_at_step(steps[2]["step_id"], "手动拆出段")
    assert len(sp["tasks"]) == 3
    mg = app.merge_task_with_prev(sp["tasks"][1]["task_id"])
    assert len(mg["tasks"]) == 2

    # 3.5 实测借鉴生态工具的新能力：Doctor体检 / 绿幕去背 / 单步仅识别测图 / FeatureMatch / ColorMatch / 追加变体 / 断点续跑
    doc_rep = run_doctor(app.config, app.runtime)
    assert doc_rep["healthy"] is True, f"Doctor 体检未通过: {doc_rep}"

    sdir = app.store.session_dir(app.current_session_id)
    loaded_tasks = app.store.load_tasks(app.current_session_id)
    loaded_steps = app.store.load_steps(app.current_session_id)

    # 3.5a 自动绿幕去背 (Auto-Green-Background) + 无损还原 + 再开启
    gm_on = app.analyzer.toggle_green_mask_for_step(sdir, loaded_steps[0], enable=True)
    assert gm_on["green_mask"] is True and gm_on["masked_ratio"] > 0.0
    assert gm_on["probe"]["hit"] is True and gm_on["probe"]["score"] >= 0.85, f"绿幕复验失败: {gm_on}"
    gm_off = app.analyzer.toggle_green_mask_for_step(sdir, loaded_steps[0], enable=False)
    assert gm_off["green_mask"] is False
    gm_on2 = app.analyzer.toggle_green_mask_for_step(sdir, loaded_steps[0], enable=True)
    assert gm_on2["green_mask"] is True

    # 3.5b 单步「仅识别」实时测图（含 FeatureMatch 与 ColorMatch 实测）
    app.demo_controller.reset_state(simulate_lag=False, inject_popup=False)
    home_png, _, _ = app.demo_controller.screencap()
    probe_tm = app.analyzer.probe_step_on_image(sdir, loaded_steps[0], home_png)
    assert probe_tm["hit"] is True and probe_tm["score"] >= 0.85

    # 测试 FeatureMatch 测纯图标
    loaded_steps[0].recognition_type = "FeatureMatch"
    probe_fm = app.analyzer.probe_step_on_image(sdir, loaded_steps[0], home_png)
    assert probe_fm["hit"] is True, f"FeatureMatch 测图失败: {probe_fm}"
    loaded_steps[0].recognition_type = "TemplateMatch"

    # 测试 ColorMatch 自动吸色（在临时拷贝步骤上测，不破坏原主步）
    from studio.analyzer import AnalyzedStep
    color_step = AnalyzedStep.from_dict(loaded_steps[0].to_dict())
    cm_res = app.analyzer.sample_color_for_step(sdir, color_step, screen_png=home_png)
    assert cm_res["probe"]["hit"] is True and color_step.recognition_type == "ColorMatch", f"ColorMatch 失败: {cm_res}"

    # 3.5c 追加当前画面变体素材
    var_res = app.analyzer.add_variant_from_live_screen(sdir, loaded_steps[0], home_png)
    assert var_res["added_type"] == "template" and len(loaded_steps[0].extra_templates) == 1
    app.store.save_steps(app.current_session_id, loaded_steps)
    print(
        f"[3.5/6] 生态增强全部实测通过: Doctor={doc_rep['passed']}/{doc_rep['total']}, "
        f"GreenMask={gm_on2['probe']['score']}, FeatureMatch=OK, ColorMatch=OK, Variant={var_res['added_value']}"
    )

    # 4. 实测：断点续跑（从第2步直接跑）+ 单子任务试跑 + 全程弱网吞包「一条龙顺序串联」试跑
    opt = app.build_compile_options({"anti_lag_profile": "standard", "include_combo_task": True})

    # 4.0 断点续跑测试：先手动点进 quests 页面，再从第 2 步「领取全部」续跑到「返回主页」
    app.demo_controller.reset_state(simulate_lag=False, inject_popup=False)
    app.demo_controller.click(1050, 585)  # 进入 quests
    assert app.demo_controller.scene == "quests"
    app.verifier.start_run(
        app.demo_controller, sdir, loaded_steps, opt, tasks=loaded_tasks, start_step_id=loaded_steps[1].step_id
    )
    r_resume = wait_verify_done(app)
    assert r_resume["status"] == "succeeded" and app.demo_controller.scene == "home", f"断点续跑失败: {r_resume}"

    # 4a. 单跑任务 1（结束时应点完「返回主页」回到 home）
    app.demo_controller.reset_state(simulate_lag=False, inject_popup=False)
    app.verifier.start_run(
        app.demo_controller, sdir, loaded_steps, opt, tasks=loaded_tasks, only_task_id=loaded_tasks[0].task_id
    )
    r_one = wait_verify_done(app)
    assert r_one["status"] == "succeeded" and app.demo_controller.scene == "home", f"单跑任务1失败: {r_one}"

    # 4b. 全程弱网吞包 + 一条龙顺序执行全部 2 个任务（最后停在 done）
    app.demo_controller.reset_state(simulate_lag=True, inject_popup=False)
    app.verifier.start_run(app.demo_controller, sdir, loaded_steps, opt, tasks=loaded_tasks)
    r_combo = wait_verify_done(app)
    print(f"[4/6] 全程弱网吞包 + 多任务一条龙串联试跑结果: {json.dumps(r_combo, ensure_ascii=False)}")
    assert r_combo["status"] == "succeeded", f"一条龙试跑失败: {r_combo}"
    assert r_combo["retry_count"] >= 3, f"应触发多次弱网自动复点，实际 {r_combo['retry_count']}"
    assert app.demo_controller.scene == "done"

    # 5. 注入偶发弹窗 -> 超时接管补录全局共享 [JumpBack] -> 带弹窗一条龙复跑通关
    app.demo_controller.reset_state(simulate_lag=False, inject_popup=True)
    opt_fast = app.build_compile_options({"anti_lag_profile": "fast", "include_combo_task": True})
    app.verifier.start_run(app.demo_controller, sdir, loaded_steps, opt_fast, tasks=loaded_tasks)
    r_stuck = wait_verify_done(app)
    assert r_stuck["status"] == "failed" and r_stuck["takeover_available"] is True
    assert (sdir / "last_trace.json").exists() and (sdir / "last_failure_screen.png").exists(), "未生成结构化 Trace 与失败现场证据截图"

    patch = app.takeover_patch_click(640, 510)
    assert patch["guard_step"]["is_global_guard"] is True
    assert "关闭弹窗" in patch["guard_step"]["expected_text"]

    app.demo_controller.reset_state(simulate_lag=True, inject_popup=True)
    loaded_steps2 = app.store.load_steps(app.current_session_id)
    app.verifier.start_run(app.demo_controller, sdir, loaded_steps2, opt, tasks=loaded_tasks)
    r_patched = wait_verify_done(app)
    print(f"[5/6] 弹窗接管补录 + 弱网一条龙复跑结果: {json.dumps(r_patched, ensure_ascii=False)}")
    assert r_patched["status"] == "succeeded" and app.demo_controller.scene == "done"

    # 6. 验证无损导入 MaaPCR（故意预置同名冲突节点检验防冲突避让！）+ M9A 自动注册 + 新项目多任务脚手架
    fake_maapcr = tmp_dir / "fake_maapcr"
    (fake_maapcr / "assets" / "tasks").mkdir(parents=True)
    (fake_maapcr / "assets" / "interface.json").write_text(
        json.dumps({"interface_version": 2, "name": "MaaPCR", "task": [], "import": []}),
        encoding="utf-8",
    )
    # 故意埋一个会重名的已有节点，验证自动避让！
    (fake_maapcr / "assets" / "tasks" / "Existing.json").write_text(
        json.dumps({"DailyBundle_All_Entry": {"recognition": "DirectHit", "action": "DoNothing"}}),
        encoding="utf-8",
    )
    insp = inspect_target_project(str(fake_maapcr))
    assert insp["kind"] == "maapcr" and insp["existing_nodes_count"] == 1

    # 6a. MaaPCR 单文件多任务包无损合入
    exp_pcr = export_for_maapcr(
        session_dir=sdir,
        steps=loaded_steps2,
        options=opt,
        tasks=loaded_tasks,
        target_maapcr_dir=str(fake_maapcr),
        register_interface=True,
        split_files=False,
    )
    assert exp_pcr["validation_errors"] == []
    assert exp_pcr["conflict_avoided_from"] == 1
    assert exp_pcr["entry"] != "DailyBundle_All_Entry", "未自动避让已有冲突节点名！"
    assert len(exp_pcr["tasks"]) == 3  # 1条龙合集 + 2个独立子任务
    assert len(exp_pcr["copied_images"]) >= 2, "变体模板图片应一并导出！"
    # 验证生命周期字段排序与 green_mask + 多变体数组字段落地
    pcr_doc = json.loads(Path(exp_pcr["task_file"]).read_text(encoding="utf-8"))
    s1_node = next(v for k, v in pcr_doc.items() if isinstance(v, dict) and v.get("green_mask") is True)
    assert isinstance(s1_node.get("template"), list) and len(s1_node["template"]) == 2
    keys_order = list(s1_node.keys())
    assert keys_order.index("recognition") < keys_order.index("action") < keys_order.index("timeout") < keys_order.index("next")
    validate_maapcr_project_tree(fake_maapcr)

    # 6b. MaaPCR 一任务一文件模式（到另一个干净临时 MaaPCR）
    fake_maapcr2 = tmp_dir / "fake_maapcr_split"
    (fake_maapcr2 / "assets" / "tasks").mkdir(parents=True)
    (fake_maapcr2 / "assets" / "interface.json").write_text(
        json.dumps({"interface_version": 2, "name": "MaaPCR", "task": [], "import": []}),
        encoding="utf-8",
    )
    exp_pcr_split = export_for_maapcr(
        session_dir=sdir,
        steps=loaded_steps2,
        options=opt,
        tasks=loaded_tasks,
        target_maapcr_dir=str(fake_maapcr2),
        register_interface=True,
        split_files=True,
    )
    assert len(exp_pcr_split["written_files"]) == 3  # 1个共享Guards + 2个子任务文件
    validate_maapcr_project_tree(fake_maapcr2)

    # 6c. M9A / 标准 MaaFW v5 无损导入 + 自动注册 interface.json
    fake_m9a = tmp_dir / "fake_m9a"
    (fake_m9a / "resource" / "base" / "pipeline").mkdir(parents=True)
    (fake_m9a / "interface.json").write_text(
        json.dumps({"interface_version": 2, "name": "M9A", "task": []}),
        encoding="utf-8",
    )
    exp_m9a = export_for_m9a(
        session_dir=sdir,
        steps=loaded_steps2,
        options=opt,
        tasks=loaded_tasks,
        target_m9a_dir=str(fake_m9a),
        register_interface=True,
    )
    assert exp_m9a["validation_errors"] == []
    assert exp_m9a["interface_registered"] is True and exp_m9a["interface_added_count"] == 3

    # 6d. 新建全新游戏独立项目（验证包含全部 3 个任务项，且 run_task.py --list 实测可执行）
    exp_new = export_new_game_project(
        session_dir=sdir,
        steps=loaded_steps2,
        options=opt,
        config=app.config,
        tasks=loaded_tasks,
        project_name="MaaBrandNewGame",
        target_parent_dir=str(tmp_dir),
        copy_ocr_models=True,
    )
    new_root = Path(exp_new["output_root"])
    assert exp_new["validation_errors"] == []
    assert (new_root / "resource" / "model" / "ocr" / "det.onnx").exists()
    py_compile.compile(str(new_root / "run_task.py"), doraise=True)
    proc = subprocess.run(
        [sys.executable, str(new_root / "run_task.py"), "--list"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0 and "DailyBundle_All" in proc.stdout, f"run_task --list 失败: {proc.stdout}{proc.stderr}"

    print(
        f"[6/6] 全方位导入导出校验全部通过！（MaaPCR防重名合入 / MaaPCR分文件 / M9A自动注册 / 新游戏多任务脚手架 --list）"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--http", action="store_true", help="同时测试本地 HTTP 接口")
    args = parser.parse_args()

    tmp_dir = Path(tempfile.mkdtemp(prefix="maaflow_e2e_"))
    cfg = load_config()
    app = StudioApp(cfg)
    assert app.runtime.available, f"MaaFramework 未就绪: {app.runtime.init_error}"
    assert app.runtime.ocr_available, "PaddleOCR 模型未就绪"
    print(f"[1/6] 内核就绪: MaaFramework {app.runtime.version}, OCR=OK")

    server = None
    try:
        if args.http:
            server = create_server(app, "127.0.0.1", 18991)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            with urllib.request.urlopen("http://127.0.0.1:18991/api/status", timeout=5) as r:
                assert r.status == 200
            print("[HTTP] 本地 REST 接口握手通过")

        run_core_e2e(app, tmp_dir)
        print("ALL E2E TESTS PASSED!")
        return 0
    finally:
        try:
            sid = app.current_session_id
            sdir = app.store.session_dir(sid)
            app.disconnect_device()
            app.runtime.close()
            if server is not None:
                server.shutdown()
                server.server_close()
            if sdir.exists():
                shutil.rmtree(sdir, ignore_errors=True)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
