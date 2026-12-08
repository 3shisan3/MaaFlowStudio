"""通用 MaaFramework 多项目智能导入与导出引擎。

全面解决“录制完如何无损导入 MaaPCR / M9A / 其他任意 MaaFramework 项目 / 新建游戏项目”：
1. 自动探测目标项目结构（MaaPCR / M9A-base / 标准 MaaFW 扁平 / 全新项目）；
2. 自动扫描目标项目已有全部 Pipeline 节点名，编译时主动避让重名（杜绝 DUP NODE 冲突）；
3. 支持多任务拆分导入（单文件多任务包 OR 一任务一文件），自动安全写入 interface.json（先创 .bak 备份）；
4. 导入后内置严格完整性自检，若目标为 MaaPCR 还支持直接调用其 tools/verify_pipeline.py 做官方复核；
5. 自动生成带 `--list` / `--task` 的独立新项目脚手架，换新游戏 5 分钟落地。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .analyzer import AnalyzedStep, TaskSegment, sanitize_identifier
from .compiler import CompileOptions, compile_multi_task_bundle
from .config import EXPORTS_DIR, StudioConfig


def _scan_existing_nodes(dirs: list[Path]) -> set[str]:
    nodes: set[str] = set()
    for d in dirs:
        if not d.exists():
            continue
        for p in d.rglob("*.json"):
            try:
                data = json.loads(p.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            for k, v in data.items():
                if isinstance(v, dict) and ("recognition" in v or "action" in v):
                    nodes.add(k)
    return nodes


def inspect_target_project(target_dir: str) -> dict[str, Any]:
    """探测目标目录是否为 MaaPCR、M9A 或其他 MaaFramework 项目，并返回防冲突元数据。"""
    if not target_dir or not Path(target_dir).exists():
        return {
            "exists": False,
            "kind": "new_or_export_pack",
            "label": "未指定已有项目（将导出到独立目录）",
            "existing_nodes_count": 0,
            "existing_nodes": set(),
            "has_verify_script": False,
        }

    root = Path(target_dir).resolve()
    if (root / "assets" / "interface.json").exists() and (root / "assets" / "tasks").exists():
        nodes = _scan_existing_nodes([root / "assets" / "tasks", root / "assets" / "resource" / "pipeline"])
        return {
            "exists": True,
            "kind": "maapcr",
            "label": "已识别 MaaPCR 结构 (assets/tasks + assets/interface.json)",
            "root": str(root),
            "existing_nodes_count": len(nodes),
            "existing_nodes": nodes,
            "has_verify_script": (root / "tools" / "verify_pipeline.py").exists(),
            "recommended_format": "v1",
            "next_step_hint": "导入后运行 python tools/verify_pipeline.py 自检，再运行 python tools/build_and_install.py 同步到 install/ 即可在客户端勾选！",
        }
    if (root / "resource" / "base").exists():
        nodes = _scan_existing_nodes([root / "resource" / "base" / "pipeline"])
        return {
            "exists": True,
            "kind": "m9a_standard",
            "label": "已识别 M9A / 标准 MaaFW 项目 (resource/base/pipeline)",
            "root": str(root),
            "existing_nodes_count": len(nodes),
            "existing_nodes": nodes,
            "has_verify_script": False,
            "recommended_format": "v2",
            "next_step_hint": "已导入到 resource/base/pipeline 与 image，并可同步注册至 interface.json。",
        }
    if (root / "resource" / "pipeline").exists() or (root / "interface.json").exists():
        nodes = _scan_existing_nodes([root / "resource" / "pipeline"])
        return {
            "exists": True,
            "kind": "maafw_flat",
            "label": "已识别通用 MaaFramework 项目 (resource/pipeline + interface.json)",
            "root": str(root),
            "existing_nodes_count": len(nodes),
            "existing_nodes": nodes,
            "has_verify_script": False,
            "recommended_format": "v2",
            "next_step_hint": "已直接写入 resource/pipeline、image 与 interface.json，可直接启动运行。",
        }
    return {
        "exists": True,
        "kind": "empty_dir",
        "label": "普通目录（可用于新建全新游戏项目或导出独立资产包）",
        "root": str(root),
        "existing_nodes_count": 0,
        "existing_nodes": set(),
        "has_verify_script": False,
        "recommended_format": "v2",
    }


def validate_compiled_bundle(
    pipeline: dict[str, Any],
    image_root: Path,
    tasks_meta: list[dict[str, Any]],
) -> list[str]:
    """内置 MaaFramework v5 合规体检（与 MaaPCR verify_pipeline.py 同标准）。"""
    errs: list[str] = []
    nodes = set(pipeline.keys())
    for t in tasks_meta:
        if t.get("entry") not in nodes:
            errs.append(f"任务入口节点缺失: {t.get('name')} -> {t.get('entry')}")
    for name, node in pipeline.items():
        reco = node.get("recognition")
        tpl = reco.get("param", {}).get("template") if isinstance(reco, dict) else node.get("template")
        tlist = [tpl] if isinstance(tpl, str) else (tpl if isinstance(tpl, list) else [])
        for ref in tlist:
            if not (image_root / ref).exists():
                errs.append(f"缺失模板图片: {ref} (节点 {name})")
        act = node.get("action")
        act_params = act.get("param", {}) if isinstance(act, dict) else node
        for ck in ("target", "begin", "end"):
            cv = act_params.get(ck)
            if isinstance(cv, list) and len(cv) == 4 and all(isinstance(x, (int, float)) for x in cv):
                if cv[2] == 0 and cv[3] == 0 and (cv[0] > 0 or cv[1] > 0):
                    errs.append(f"非法零尺寸坐标 {ck}={cv} (节点 {name})")
        for key in ("next", "on_error"):
            for ref in node.get(key) or []:
                target = str(ref)
                while target.startswith("[") and "]" in target:
                    target = target.split("]", 1)[1]
                if target not in nodes:
                    errs.append(f"悬空引用 {name}.{key} -> {ref}")
    return errs


def _copy_used_templates(session_dir: Path, used_templates: list[str], target_img_dir: Path) -> list[str]:
    target_img_dir.mkdir(parents=True, exist_ok=True)
    src_dir = session_dir / "templates"
    copied: list[str] = []
    for fname in used_templates:
        src = src_dir / fname
        if src.exists():
            dst = target_img_dir / fname
            shutil.copy2(src, dst)
            copied.append(str(dst))
    return copied


def _register_tasks_in_interface(
    iface_path: Path,
    new_tasks: list[dict[str, Any]],
) -> tuple[bool, str, int]:
    """向标准 MaaFramework interface.json 的 task 数组安全追加任务（去重并创建 .bak 备份）。"""
    if not iface_path.exists():
        return False, "", 0
    raw_text = iface_path.read_text(encoding="utf-8-sig")
    iface = json.loads(raw_text)
    existing = iface.setdefault("task", [])
    existing_names = {str(t.get("name", "")) for t in existing if isinstance(t, dict)}

    to_add: list[dict[str, Any]] = []
    for t in new_tasks:
        tname = str(t["name"])
        if tname in existing_names:
            continue
        item: dict[str, Any] = {
            "name": tname,
            "label": t.get("label", tname),
            "entry": t["entry"],
        }
        to_add.append(item)
        existing_names.add(tname)

    if not to_add:
        return True, "", 0

    bak = iface_path.parent / f"{iface_path.name}.bak_{time.strftime('%Y%m%d_%H%M%S')}"
    bak.write_text(raw_text, encoding="utf-8")
    existing.extend(to_add)
    iface_path.write_text(json.dumps(iface, ensure_ascii=False, indent=4), encoding="utf-8")
    return True, str(bak), len(to_add)


def export_for_maapcr(
    session_dir: Path,
    steps: list[AnalyzedStep],
    options: CompileOptions,
    tasks: list[TaskSegment] | None = None,
    target_maapcr_dir: str = "",
    register_interface: bool = False,
    split_files: bool = False,
    run_official_verify: bool = False,
) -> dict[str, Any]:
    """导出并无损导入 MaaPCR 任务文件 + 素材目录（支持多任务拆分 + 防节点重名冲突）。"""
    proj = inspect_target_project(target_maapcr_dir)
    existing_nodes = proj.get("existing_nodes", set()) if proj.get("kind") == "maapcr" else set()

    opt = CompileOptions(
        task_name=options.task_name,
        task_label=options.task_label,
        task_group=options.task_group or "daily",
        image_subdir=options.image_subdir or sanitize_identifier(options.task_name, "recorded").lower(),
        pipeline_format="v1",
        anti_lag_profile=options.anti_lag_profile,
        auto_retry=options.auto_retry,
        verify_last_step_gone=options.verify_last_step_gone,
        use_wait_freezes=options.use_wait_freezes,
        include_combo_task=options.include_combo_task,
    )
    compiled = compile_multi_task_bundle(tasks or [], steps, opt, existing_node_names=existing_nodes)
    task_ident = sanitize_identifier(opt.task_name, "RecordedTask")
    subdir = compiled["image_subdir"]

    direct_write = proj.get("kind") == "maapcr"
    if direct_write:
        out_root = Path(target_maapcr_dir).resolve()
        assets_dir = out_root / "assets"
    else:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        out_root = (EXPORTS_DIR / f"maapcr_{task_ident}_{stamp}").resolve()
        assets_dir = out_root / "assets"

    tasks_dir = assets_dir / "tasks"
    img_root = assets_dir / "resource" / "image"
    img_dir = img_root / subdir
    tasks_dir.mkdir(parents=True, exist_ok=True)
    copied_imgs = _copy_used_templates(session_dir, compiled["used_templates"], img_dir)

    written_files: list[str] = []
    import_entries: list[str] = []
    compiled_tasks = compiled["tasks"]

    if split_files and len([t for t in compiled_tasks if not t.get("is_combo")]) >= 2:
        # 模式 B：一任务一文件（共享全局弹窗容错单独放一个公共文件，避免 DUP NODE）
        guard_nodes = compiled.get("guard_nodes") or {}
        if guard_nodes:
            g_file = tasks_dir / f"{task_ident}_Guards.json"
            g_file.write_text(json.dumps(guard_nodes, ensure_ascii=False, indent=4), encoding="utf-8")
            written_files.append(str(g_file))

        per_task_pipes = compiled.get("per_task_pipelines") or {}
        for t in compiled_tasks:
            if t.get("is_combo"):
                continue
            tid = t["task_id"]
            t_doc: dict[str, Any] = {
                "task": [
                    {
                        "name": t["name"],
                        "label": t["label"],
                        "entry": t["entry"],
                        "group": t["group"],
                    }
                ]
            }
            t_doc.update(per_task_pipes.get(tid, {}))
            tf = tasks_dir / f"{t['name']}.json"
            tf.write_text(json.dumps(t_doc, ensure_ascii=False, indent=4), encoding="utf-8")
            written_files.append(str(tf))
            import_entries.append(f"tasks/{t['name']}.json")
        primary_task_file = written_files[-1] if written_files else ""
    else:
        # 模式 A（推荐）：单文件多任务包（与 MaaPCR/assets/tasks/DailyReward.json 一致，含全部子任务 + 一条龙入口）
        task_doc: dict[str, Any] = {
            "task": [
                {
                    "name": t["name"],
                    "label": t["label"],
                    "entry": t["entry"],
                    "group": t["group"],
                }
                for t in compiled_tasks
            ]
        }
        task_doc.update(compiled["pipeline"])
        tf = tasks_dir / f"{task_ident}.json"
        tf.write_text(json.dumps(task_doc, ensure_ascii=False, indent=4), encoding="utf-8")
        written_files.append(str(tf))
        import_entries.append(f"tasks/{task_ident}.json")
        primary_task_file = str(tf)

    # 内置合规体检
    validation_errors = validate_compiled_bundle(compiled["pipeline"], img_root, compiled_tasks)

    registered = False
    backup_file = ""
    if direct_write and register_interface and import_entries:
        iface_path = assets_dir / "interface.json"
        raw_text = iface_path.read_text(encoding="utf-8-sig")
        iface = json.loads(raw_text)
        imports = iface.setdefault("import", [])
        added = [imp for imp in import_entries if imp not in imports]
        if added:
            bak = assets_dir / f"interface.json.bak_{time.strftime('%Y%m%d_%H%M%S')}"
            bak.write_text(raw_text, encoding="utf-8")
            backup_file = str(bak)
            imports.extend(added)
            iface_path.write_text(json.dumps(iface, ensure_ascii=False, indent=4), encoding="utf-8")
        registered = True

    official_verify_out = ""
    if direct_write and run_official_verify and proj.get("has_verify_script"):
        try:
            proc = subprocess.run(
                [sys.executable, str(out_root / "tools" / "verify_pipeline.py")],
                cwd=str(out_root),
                capture_output=True,
                text=True,
                timeout=30,
            )
            official_verify_out = (proc.stdout + proc.stderr).strip()
        except Exception as exc:
            official_verify_out = f"运行 verify_pipeline.py 失败: {exc}"

    return {
        "mode": "maapcr",
        "direct_write": direct_write,
        "output_root": str(out_root),
        "task_file": primary_task_file,
        "written_files": written_files,
        "image_dir": str(img_dir),
        "copied_images": copied_imgs,
        "entry": compiled["entry"],
        "tasks": compiled_tasks,
        "import_entry": import_entries[0] if import_entries else "",
        "import_entries": import_entries,
        "interface_registered": registered,
        "interface_backup": backup_file,
        "validation_errors": validation_errors,
        "official_verify": official_verify_out,
        "conflict_avoided_from": len(existing_nodes),
        "next_step": proj.get("next_step_hint", "将 assets/ 复制到 MaaPCR 根目录即可使用。"),
        "stats": compiled["stats"],
    }


def export_for_m9a(
    session_dir: Path,
    steps: list[AnalyzedStep],
    options: CompileOptions,
    tasks: list[TaskSegment] | None = None,
    target_m9a_dir: str = "",
    register_interface: bool = False,
) -> dict[str, Any]:
    """导入/导出到 M9A 或任意已有 MaaFramework v5 项目（自动适配 resource/base 与 resource/ 两种布局 + 防重名）。"""
    proj = inspect_target_project(target_m9a_dir)
    kind = proj.get("kind")
    existing_nodes = proj.get("existing_nodes", set()) if kind in ("m9a_standard", "maafw_flat") else set()

    opt = CompileOptions(
        task_name=options.task_name,
        task_label=options.task_label,
        task_group=options.task_group or "daily",
        image_subdir=options.image_subdir or sanitize_identifier(options.task_name, "recorded"),
        pipeline_format="v2",
        anti_lag_profile=options.anti_lag_profile,
        auto_retry=options.auto_retry,
        verify_last_step_gone=options.verify_last_step_gone,
        use_wait_freezes=options.use_wait_freezes,
        include_combo_task=options.include_combo_task,
    )
    compiled = compile_multi_task_bundle(tasks or [], steps, opt, existing_node_names=existing_nodes)
    task_ident = sanitize_identifier(opt.task_name, "RecordedTask")
    subdir = compiled["image_subdir"]

    direct_write = kind in ("m9a_standard", "maafw_flat")
    if kind == "m9a_standard":
        out_root = Path(target_m9a_dir).resolve()
        base_dir = out_root / "resource" / "base"
    elif kind == "maafw_flat":
        out_root = Path(target_m9a_dir).resolve()
        base_dir = out_root / "resource"
    else:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        out_root = (EXPORTS_DIR / f"maafw_{task_ident}_{stamp}").resolve()
        base_dir = out_root / "resource" / "base"

    pipe_dir = base_dir / "pipeline"
    img_root = base_dir / "image"
    img_dir = img_root / subdir
    pipe_dir.mkdir(parents=True, exist_ok=True)

    pipe_file = pipe_dir / f"{task_ident.lower()}.json"
    pipe_file.write_text(json.dumps(compiled["pipeline"], ensure_ascii=False, indent=4), encoding="utf-8")
    copied_imgs = _copy_used_templates(session_dir, compiled["used_templates"], img_dir)
    validation_errors = validate_compiled_bundle(compiled["pipeline"], img_root, compiled["tasks"])

    interface_snippets = [
        {"name": t["name"], "label": t["label"], "entry": t["entry"]}
        for t in compiled["tasks"]
    ]

    registered = False
    backup_file = ""
    added_cnt = 0
    if direct_write and register_interface:
        registered, backup_file, added_cnt = _register_tasks_in_interface(
            out_root / "interface.json", compiled["tasks"]
        )
    elif not direct_write:
        (out_root / f"interface_tasks_{task_ident}.json").write_text(
            json.dumps({"task": interface_snippets}, ensure_ascii=False, indent=4),
            encoding="utf-8",
        )

    return {
        "mode": "m9a",
        "detected_kind": kind,
        "direct_write": direct_write,
        "output_root": str(out_root),
        "pipeline_file": str(pipe_file),
        "image_dir": str(img_dir),
        "copied_images": copied_imgs,
        "entry": compiled["entry"],
        "tasks": compiled["tasks"],
        "interface_snippet": interface_snippets[0] if interface_snippets else {},
        "interface_snippets": interface_snippets,
        "interface_registered": registered,
        "interface_added_count": added_cnt,
        "interface_backup": backup_file,
        "validation_errors": validation_errors,
        "conflict_avoided_from": len(existing_nodes),
        "stats": compiled["stats"],
    }


_STANDALONE_RUNNER_PY = '''#!/usr/bin/env python3
"""独立 MaaFramework 任务一键启动脚本（由 MaaFlowStudio 自动生成，零额外依赖）。"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MAA_STATUS_SUCCEEDED = 3000


def find_maafw_dir(explicit: str) -> Path:
    candidates = [
        Path(explicit) if explicit else None,
        ROOT / "maafw",
        ROOT.parent / "MaaPCR" / "install" / "maafw",
        ROOT.parent.parent / "MaaPCR" / "install" / "maafw",
    ]
    for c in candidates:
        if c and (c / "MaaFramework.dll").exists():
            return c.resolve()
    raise FileNotFoundError("未找到 MaaFramework.dll，请通过 --maafw 指定路径或将其放入本目录 maafw/ 文件夹")


def load_tasks() -> list[dict]:
    iface = json.loads((ROOT / "interface.json").read_text(encoding="utf-8-sig"))
    return list(iface.get("task", []))


def main() -> int:
    parser = argparse.ArgumentParser(description="{project_name} 自动任务运行器")
    parser.add_argument("--list", action="store_true", help="列出全部可执行任务")
    parser.add_argument("--task", default="{default_entry}", help="任务名或入口节点名")
    parser.add_argument("--maafw", default="{default_maafw}", help="MaaFramework DLL 目录")
    parser.add_argument("--address", default="", help="ADB 设备地址（留空则自动发现）")
    args = parser.parse_args()

    tasks = load_tasks()
    if args.list:
        print("可用任务列表：")
        for t in tasks:
            print(f"  - {{t['name']}}  ({{t.get('label', '')}})  -> entry={{t['entry']}}")
        return 0

    # 允许传 interface.json 里的任务名，也允许直接传 entry 节点名
    entry = args.task
    for t in tasks:
        if t.get("name") == args.task:
            entry = t["entry"]
            break

    maafw_dir = find_maafw_dir(args.maafw)
    if os.name == "nt":
        os.add_dll_directory(str(maafw_dir))
        os.environ["PATH"] = str(maafw_dir) + os.pathsep + os.environ.get("PATH", "")

    fw = ctypes.CDLL(str(maafw_dir / "MaaFramework.dll"))
    tk = ctypes.CDLL(str(maafw_dir / "MaaToolkit.dll"))

    vp, cp, u8, i32, i64, u64 = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint8, ctypes.c_int32, ctypes.c_int64, ctypes.c_uint64
    tk.MaaToolkitAdbDeviceListCreate.restype = vp
    tk.MaaToolkitAdbDeviceListDestroy.argtypes = [vp]
    tk.MaaToolkitAdbDeviceFind.argtypes = [vp]
    tk.MaaToolkitAdbDeviceListSize.argtypes = [vp]
    tk.MaaToolkitAdbDeviceListSize.restype = u64
    tk.MaaToolkitAdbDeviceListAt.argtypes = [vp, u64]
    tk.MaaToolkitAdbDeviceListAt.restype = vp
    for fn in ("MaaToolkitAdbDeviceGetName", "MaaToolkitAdbDeviceGetAdbPath", "MaaToolkitAdbDeviceGetAddress", "MaaToolkitAdbDeviceGetConfig"):
        f = getattr(tk, fn)
        f.argtypes = [vp]
        f.restype = cp

    fw.MaaResourceCreate.restype = vp
    fw.MaaResourcePostBundle.argtypes = [vp, cp]
    fw.MaaResourcePostBundle.restype = i64
    fw.MaaResourceWait.argtypes = [vp, i64]
    fw.MaaResourceWait.restype = i32
    fw.MaaAdbControllerCreate.argtypes = [cp, cp, u64, u64, cp, cp]
    fw.MaaAdbControllerCreate.restype = vp
    fw.MaaControllerSetOption.argtypes = [vp, i32, vp, u64]
    fw.MaaControllerPostConnection.argtypes = [vp]
    fw.MaaControllerPostConnection.restype = i64
    fw.MaaControllerWait.argtypes = [vp, i64]
    fw.MaaControllerWait.restype = i32
    fw.MaaTaskerCreate.restype = vp
    fw.MaaTaskerBindResource.argtypes = [vp, vp]
    fw.MaaTaskerBindController.argtypes = [vp, vp]
    fw.MaaTaskerPostTask.argtypes = [vp, cp, cp]
    fw.MaaTaskerPostTask.restype = i64
    fw.MaaTaskerWait.argtypes = [vp, i64]
    fw.MaaTaskerWait.restype = i32

    lst = tk.MaaToolkitAdbDeviceListCreate()
    tk.MaaToolkitAdbDeviceFind(lst)
    n = tk.MaaToolkitAdbDeviceListSize(lst)
    if n == 0:
        print("未自动发现任何 ADB 模拟器，请先启动模拟器。")
        return 1
    dev = tk.MaaToolkitAdbDeviceListAt(lst, 0)
    adb_path = tk.MaaToolkitAdbDeviceGetAdbPath(dev)
    address = args.address.encode("utf-8") if args.address else tk.MaaToolkitAdbDeviceGetAddress(dev)
    cfg = tk.MaaToolkitAdbDeviceGetConfig(dev)
    print(f"已发现设备: {{tk.MaaToolkitAdbDeviceGetName(dev).decode('utf-8', 'replace')}} ({{address.decode()}})")
    tk.MaaToolkitAdbDeviceListDestroy(lst)

    res = fw.MaaResourceCreate()
    rid = fw.MaaResourcePostBundle(res, str(ROOT / "resource").encode("utf-8"))
    if fw.MaaResourceWait(res, rid) != MAA_STATUS_SUCCEEDED:
        print("加载 resource 失败！")
        return 1

    use_extras = b"extras" in cfg
    sc = (1 << 6) if use_extras else ((~0 & 0xFFFFFFFFFFFFFFFF) & ~((1 << 3) | (1 << 4) | (1 << 5)))
    inp = (~0 & 0xFFFFFFFFFFFFFFFF) if use_extras else ((~0 & 0xFFFFFFFFFFFFFFFF) & ~(1 << 3))
    ctrl = fw.MaaAdbControllerCreate(adb_path, address, sc, inp, cfg, str(maafw_dir / "MaaAgentBinary").encode("utf-8"))
    ls = i32(1280)
    fw.MaaControllerSetOption(ctrl, 1, ctypes.byref(ls), ctypes.sizeof(ls))
    if fw.MaaControllerWait(ctrl, fw.MaaControllerPostConnection(ctrl)) != MAA_STATUS_SUCCEEDED:
        print("连接模拟器失败！")
        return 1

    tasker = fw.MaaTaskerCreate()
    fw.MaaTaskerBindResource(tasker, res)
    fw.MaaTaskerBindController(tasker, ctrl)
    print(f"开始执行任务入口: {{entry}} ...")
    st = fw.MaaTaskerWait(tasker, fw.MaaTaskerPostTask(tasker, entry.encode("utf-8"), b"{{}}"))
    print("执行完成！" if st == MAA_STATUS_SUCCEEDED else f"执行失败 (status={{st}})")
    return 0 if st == MAA_STATUS_SUCCEEDED else 1


if __name__ == "__main__":
    sys.exit(main())
'''


def export_new_game_project(
    session_dir: Path,
    steps: list[AnalyzedStep],
    options: CompileOptions,
    config: StudioConfig,
    tasks: list[TaskSegment] | None = None,
    project_name: str = "MaaNewGame",
    target_parent_dir: str = "",
    window_title_regex: str = ".*",
    copy_ocr_models: bool = True,
) -> dict[str, Any]:
    """一键立项新建全新游戏的独立 MaaFramework 项目脚手架（完整包含拆分出的多任务项）。"""
    proj_ident = sanitize_identifier(project_name, "MaaNewGame")
    task_ident = sanitize_identifier(options.task_name, "AutoDaily")
    opt = CompileOptions(
        task_name=task_ident,
        task_label=options.task_label or task_ident,
        task_group=options.task_group or "daily",
        image_subdir=options.image_subdir or task_ident.lower(),
        pipeline_format=options.pipeline_format or "v2",
        anti_lag_profile=options.anti_lag_profile,
        auto_retry=options.auto_retry,
        verify_last_step_gone=options.verify_last_step_gone,
        use_wait_freezes=options.use_wait_freezes,
        include_combo_task=options.include_combo_task,
    )
    compiled = compile_multi_task_bundle(tasks or [], steps, opt)
    subdir = compiled["image_subdir"]

    parent = Path(target_parent_dir).resolve() if target_parent_dir else EXPORTS_DIR
    proj_root = (parent / proj_ident).resolve()
    res_dir = proj_root / "resource"
    pipe_dir = res_dir / "pipeline"
    img_root = res_dir / "image"
    img_dir = img_root / subdir
    ocr_dir = res_dir / "model" / "ocr"

    pipe_dir.mkdir(parents=True, exist_ok=True)
    img_dir.mkdir(parents=True, exist_ok=True)

    pipe_file = pipe_dir / f"{task_ident}.json"
    pipe_file.write_text(json.dumps(compiled["pipeline"], ensure_ascii=False, indent=4), encoding="utf-8")

    (res_dir / "default_pipeline.json").write_text(
        json.dumps({"Default": {"rate_limit": 500, "timeout": 20000}}, ensure_ascii=False, indent=4),
        encoding="utf-8",
    )

    copied_imgs = _copy_used_templates(session_dir, compiled["used_templates"], img_dir)
    validation_errors = validate_compiled_bundle(compiled["pipeline"], img_root, compiled["tasks"])

    ocr_copied = False
    if copy_ocr_models and config.ocr_model_dir and (Path(config.ocr_model_dir) / "det.onnx").exists():
        ocr_dir.mkdir(parents=True, exist_ok=True)
        for fname in ("det.onnx", "rec.onnx", "keys.txt"):
            src = Path(config.ocr_model_dir) / fname
            if src.exists():
                shutil.copy2(src, ocr_dir / fname)
        ocr_copied = True

    iface_tasks = [
        {"name": t["name"], "label": t["label"], "entry": t["entry"]}
        for t in compiled["tasks"]
    ]
    interface_doc = {
        "interface_version": 2,
        "name": proj_ident,
        "description": f"由 MaaFlowStudio 自动生成的 {proj_ident} 游戏自动化项目",
        "version": "v0.1.0",
        "controller": [
            {"name": "ADB", "label": "安卓模拟器 / 手机", "type": "Adb"},
            {
                "name": "Win32",
                "label": "PC 游戏窗口",
                "type": "Win32",
                "win32": {
                    "class_regex": ".*",
                    "window_regex": window_title_regex or ".*",
                    "screencap": "FramePool",
                    "mouse": "SendMessageWithWindowPos",
                    "keyboard": "PostMessage",
                },
            },
        ],
        "resource": [
            {"name": "Default", "label": "默认资源包", "path": ["./resource"], "controller": ["ADB", "Win32"]}
        ],
        "task": iface_tasks,
    }
    (proj_root / "interface.json").write_text(
        json.dumps(interface_doc, ensure_ascii=False, indent=4), encoding="utf-8"
    )

    runner_code = _STANDALONE_RUNNER_PY.format(
        project_name=proj_ident,
        default_entry=compiled["entry"],
        default_maafw=(config.maafw_dir or "").replace("\\", "\\\\"),
    )
    (proj_root / "run_task.py").write_text(runner_code, encoding="utf-8")
    (proj_root / "start_task.bat").write_text(
        "@echo off\r\nchcp 65001 >nul\r\npython \"%~dp0run_task.py\" %*\r\npause\r\n",
        encoding="utf-8",
    )
    task_md = "\n".join(f"- `{t['name']}`：{t['label']}（入口 `{t['entry']}`）" for t in compiled["tasks"])
    (proj_root / "README.md").write_text(
        f"# {proj_ident}\n\n"
        f"本项目由 **MaaFlowStudio** 示教录制并一键生成，原生兼容 MaaFramework v5（MXU / MFA / MaaPiCli）。\n\n"
        f"## 包含任务项\n\n{task_md}\n\n"
        f"## 快速运行\n\n"
        f"1. 启动游戏模拟器；\n"
        f"2. 双击 `start_task.bat` 直接运行默认入口（`{compiled['entry']}`）；\n"
        f"3. 单独运行某个子任务：`python run_task.py --list` 查看名称，再运行 `python run_task.py --task <任务名>`；\n"
        f"4. 也可将本目录直接拖入 MXU / MFA 客户端勾选各项任务运行。\n",
        encoding="utf-8",
    )

    return {
        "mode": "new_project",
        "project_name": proj_ident,
        "output_root": str(proj_root),
        "pipeline_file": str(pipe_file),
        "image_dir": str(img_dir),
        "copied_images": copied_imgs,
        "ocr_copied": ocr_copied,
        "entry": compiled["entry"],
        "tasks": compiled["tasks"],
        "validation_errors": validation_errors,
        "stats": compiled["stats"],
    }
