"""全局配置与路径自动探测模块。

自动在本地查找可用的 MaaFramework runtime（DLL 目录）与 PaddleOCR 模型目录，
支持开箱即用，也支持通过 config.json 或命令行参数自定义路径。
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

STUDIO_ROOT = Path(__file__).resolve().parents[1]
WORKSPACE_ROOT = STUDIO_ROOT.parent
DEFAULT_CONFIG_PATH = STUDIO_ROOT / "config.json"
SESSIONS_DIR = STUDIO_ROOT / "sessions"
EXPORTS_DIR = STUDIO_ROOT / "exports"
LOGS_DIR = STUDIO_ROOT / "logs"


@dataclass
class StudioConfig:
    maafw_dir: str = ""
    ocr_model_dir: str = ""
    default_maapcr_dir: str = ""
    default_m9a_dir: str = ""
    adb_path: str = ""
    target_long_side: int = 1280
    ring_buffer_size: int = 24
    capture_fps: int = 8
    anti_lag_profile: str = "standard"  # fast | standard | weak_net
    pipeline_format: str = "v1"  # v1 (MaaPCR) | v2 (M9A)
    # 可选多模态大模型增强配置（不填则 100% 本地离线运行）
    vlm_api_base: str = ""
    vlm_api_key: str = ""
    vlm_model: str = ""
    host: str = "127.0.0.1"
    port: int = 18765

    def to_public_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if d.get("vlm_api_key"):
            key = str(d["vlm_api_key"])
            d["vlm_api_key_masked"] = key[:4] + "***" + key[-4:] if len(key) > 8 else "***"
        else:
            d["vlm_api_key_masked"] = ""
        d["has_vlm_key"] = bool(d.get("vlm_api_key"))
        d.pop("vlm_api_key", None)
        return d


def _find_first_existing(candidates: list[Path], marker_file: str) -> str:
    for path in candidates:
        if path and path.is_dir() and (path / marker_file).exists():
            return str(path.resolve())
    return ""


def auto_detect_maafw_dir() -> str:
    env_dir = os.environ.get("MAAFW_DIR", "").strip()
    candidates: list[Path] = []
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.extend(
        [
            STUDIO_ROOT / "runtime" / "maafw",
            WORKSPACE_ROOT / "MaaPCR" / "install" / "maafw",
            WORKSPACE_ROOT / "MaaPCR" / "install-mxu" / "maafw",
            WORKSPACE_ROOT / "MaaPCR" / "deps" / "bin",
            WORKSPACE_ROOT / "bin",
            WORKSPACE_ROOT / "Rino_PCRautomation" / "runtimes" / "win-x64" / "native",
        ]
    )
    return _find_first_existing(candidates, "MaaFramework.dll")


def auto_detect_ocr_dir() -> str:
    env_dir = os.environ.get("MAA_OCR_DIR", "").strip()
    candidates: list[Path] = []
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.extend(
        [
            STUDIO_ROOT / "runtime" / "model" / "ocr",
            WORKSPACE_ROOT / "MaaPCR" / "assets" / "resource" / "model" / "ocr",
            WORKSPACE_ROOT / "MaaPCR" / "install" / "resource" / "model" / "ocr",
            WORKSPACE_ROOT / "M9A" / "resource" / "base" / "model" / "ocr",
            WORKSPACE_ROOT / "M9A" / "MaaCommonAssets" / "OCR" / "ppocr_v5" / "zh_cn",
            WORKSPACE_ROOT / "Rino_PCRautomation" / "Resource" / "base" / "model" / "ocr",
        ]
    )
    return _find_first_existing(candidates, "det.onnx")


def auto_detect_adb_path() -> str:
    in_path = shutil.which("adb")
    if in_path:
        return in_path
    candidates = [
        Path(r"D:\App\Games\MuMuPlayer\nx_device\12.0\shell\adb.exe"),
        Path(r"D:\App\Games\MuMuPlayer\nx_device\15.0\shell\adb.exe"),
        Path(r"D:\App\Games\MuMuPlayer\nx_main\adb.exe"),
        Path(r"C:\Program Files\Netease\MuMuPlayer-12.0\shell\adb.exe"),
        Path(r"C:\Program Files\Netease\MuMu Player 12\shell\adb.exe"),
        Path(r"D:\leidian\LDPlayer9\adb.exe"),
        Path(r"C:\leidian\LDPlayer9\adb.exe"),
    ]
    for c in candidates:
        if c.exists():
            return str(c.resolve())
    return ""


def auto_detect_project_dir(name: str, marker: str) -> str:
    p = WORKSPACE_ROOT / name
    if p.is_dir() and (p / marker).exists():
        return str(p.resolve())
    return ""


def load_config(config_path: Path | None = None) -> StudioConfig:
    path = config_path or DEFAULT_CONFIG_PATH
    raw: dict[str, Any] = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            raw = {}

    cfg = StudioConfig()
    for k, v in raw.items():
        if hasattr(cfg, k) and v is not None:
            setattr(cfg, k, v)

    if not cfg.maafw_dir or not (Path(cfg.maafw_dir) / "MaaFramework.dll").exists():
        cfg.maafw_dir = auto_detect_maafw_dir()
    if not cfg.ocr_model_dir or not (Path(cfg.ocr_model_dir) / "det.onnx").exists():
        cfg.ocr_model_dir = auto_detect_ocr_dir()
    if not cfg.adb_path:
        cfg.adb_path = auto_detect_adb_path()
    if not cfg.default_maapcr_dir:
        cfg.default_maapcr_dir = auto_detect_project_dir("MaaPCR", "assets/interface.json")
    if not cfg.default_m9a_dir:
        cfg.default_m9a_dir = auto_detect_project_dir("M9A", "interface.json")

    for d in (SESSIONS_DIR, EXPORTS_DIR, LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)

    return cfg


def save_config(cfg: StudioConfig, config_path: Path | None = None) -> None:
    path = config_path or DEFAULT_CONFIG_PATH
    path.write_text(json.dumps(asdict(cfg), ensure_ascii=False, indent=2), encoding="utf-8")


ANTI_LAG_PROFILES: dict[str, dict[str, Any]] = {
    "fast": {
        "label": "极速模式（本地单机 / 响应快）",
        "retry_wait_ms": 3500,
        "max_retry": 2,
        "rate_limit": 350,
        "post_delay_min": 400,
        "post_delay_max": 1200,
        "use_wait_freezes": False,
        "freeze_time_ms": 350,
    },
    "standard": {
        "label": "标准抗卡顿（推荐 · 常规网游/手游）",
        "retry_wait_ms": 6500,
        "max_retry": 3,
        "rate_limit": 500,
        "post_delay_min": 650,
        "post_delay_max": 1800,
        "use_wait_freezes": True,
        "freeze_time_ms": 500,
    },
    "weak_net": {
        "label": "弱网强容错（加载慢 / 频繁丢包复点）",
        "retry_wait_ms": 12000,
        "max_retry": 5,
        "rate_limit": 600,
        "post_delay_min": 1000,
        "post_delay_max": 2600,
        "use_wait_freezes": True,
        "freeze_time_ms": 800,
    },
}
