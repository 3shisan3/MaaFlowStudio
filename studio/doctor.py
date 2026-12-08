"""一键环境与工程健康体检模块（借鉴 create-maa-project --doctor）。"""

from __future__ import annotations

import platform
import shutil
import sys
from pathlib import Path
from typing import Any

from .config import StudioConfig
from .exporter import inspect_target_project
from .maa_bridge import MaaRuntime


def run_doctor(config: StudioConfig, runtime: MaaRuntime) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def _add(name: str, ok: bool, detail: str, fix: str = "") -> None:
        checks.append({"name": name, "ok": ok, "detail": detail, "fix": fix})

    # 1. Python
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    _add("Python 运行时", sys.version_info >= (3, 10), f"Python {py_ver} ({platform.system()} {platform.machine()})")

    # 2. Pillow
    try:
        import PIL

        _add("Pillow 图像处理库", True, f"Pillow {PIL.__version__}")
    except Exception as exc:
        _add("Pillow 图像处理库", False, str(exc), "执行 pip install pillow")

    # 3. MaaFramework DLL
    _add(
        "MaaFramework v5 内核",
        runtime.available,
        f"{runtime.version} ({config.maafw_dir})" if runtime.available else (runtime.init_error or "未找到 MaaFramework.dll"),
        "" if runtime.available else "请将 MaaFramework release DLL 放入 runtime/maafw/ 或在设置中指定路径",
    )

    # 4. PaddleOCR 模型
    ocr_ok = runtime.ocr_available
    _add(
        "原生 PaddleOCR 模型",
        ocr_ok,
        f"已加载 ({config.ocr_model_dir})" if ocr_ok else "未找到 det.onnx / rec.onnx / keys.txt",
        "" if ocr_ok else "请将 PaddleOCR 模型放入 runtime/model/ocr/ 或在设置中指定路径",
    )

    # 5. ADB
    adb_ok = bool(config.adb_path and Path(config.adb_path).exists()) or bool(shutil.which("adb"))
    _add(
        "ADB 模拟器连接工具",
        adb_ok,
        config.adb_path or shutil.which("adb") or "未检测到（仅连接模拟器时需要，PC 窗口/演示靶场不受影响）",
        "" if adb_ok else "安装 MuMu/雷电模拟器或将 adb.exe 加入 PATH",
    )

    # 6. 本机 MaaPCR 联动检测
    if config.default_maapcr_dir:
        pcr_info = inspect_target_project(config.default_maapcr_dir)
        _add(
            "关联 MaaPCR 项目",
            pcr_info.get("kind") == "maapcr",
            f"{pcr_info.get('label')} · 现有 {pcr_info.get('existing_nodes_count', 0)} 个节点",
        )
    else:
        _add("关联 MaaPCR 项目", True, "未自动关联（可在导出页手动指定任意 MaaPCR / M9A / 新项目目录）")

    # 7. 可选联网 VLM 配置状态
    has_vlm = bool(config.vlm_api_base and config.vlm_api_key and config.vlm_model)
    _add(
        "可选联网 AI 润色",
        True,
        f"已配置 ({config.vlm_model})" if has_vlm else "未配置（不影响 100% 本地离线使用）",
    )

    passed = sum(1 for c in checks if c["ok"])
    return {
        "healthy": all(c["ok"] for c in checks[:4]),
        "passed": passed,
        "total": len(checks),
        "checks": checks,
    }
