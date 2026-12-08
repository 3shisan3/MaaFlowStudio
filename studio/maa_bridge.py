"""零依赖 MaaFramework v5 C API 封装与多平台控制器管理。

提供：
1. ADB 模拟器自动发现与控制（支持 MuMu EmulatorExtras 高速截屏与透传操作）；
2. Windows PC 窗口自动发现与控制（支持后台 FramePool/PrintWindow 与前台 DXGI/Seize）；
3. 离线原生识别引擎（直接调用 MaaFramework 内置 PaddleOCR + OpenCV TemplateMatch，所录即所识）；
4. 原生 MaaTasker 实时试跑与事件流订阅。
"""

from __future__ import annotations

import ctypes
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .config import LOGS_DIR, StudioConfig

MAA_STATUS_SUCCEEDED = 3000
MAA_STATUS_FAILED = 4000
MAA_STATUS_CANCELLED = 6000

MAA_GLOBAL_LOG_DIR = 1
MAA_GLOBAL_SAVE_DRAW = 2
MAA_GLOBAL_STDOUT_LEVEL = 4
MAA_GLOBAL_DEBUG_MODE = 6
MAA_GLOBAL_SAVE_ON_ERROR = 7

MAA_CTRL_SCREENSHOT_TARGET_LONG_SIDE = 1
MAA_CTRL_SCREENSHOT_TARGET_SHORT_SIDE = 2

# ADB Screencap & Input masks
MAA_ADB_SCREENCAP_EMULATOR_EXTRAS = 1 << 6
MAA_ADB_SCREENCAP_DEFAULT = (~0 & 0xFFFFFFFFFFFFFFFF) & ~((1 << 3) | (1 << 4) | (1 << 5))
MAA_ADB_INPUT_ALL = ~0 & 0xFFFFFFFFFFFFFFFF
MAA_ADB_INPUT_DEFAULT = (~0 & 0xFFFFFFFFFFFFFFFF) & ~(1 << 3)

# Win32 Screencap & Input presets
WIN32_PRESETS: dict[str, dict[str, Any]] = {
    "background": {
        "label": "后台兼容（推荐 · FramePool|PrintWindow + SendMessageWithWindowPos）",
        "screencap": (1 << 1) | (1 << 4),  # FramePool | PrintWindow
        "mouse": 1 << 7,  # SendMessageWithWindowPos
        "keyboard": 1 << 2,  # PostMessage
    },
    "background_post": {
        "label": "后台轻消息（FramePool|PrintWindow + PostMessage）",
        "screencap": (1 << 1) | (1 << 4),
        "mouse": 1 << 2,
        "keyboard": 1 << 2,
    },
    "foreground": {
        "label": "前台强兼容（DXGI|ScreenDC + Seize 键鼠接管）",
        "screencap": (1 << 3) | (1 << 5),  # DXGI_DesktopDup_Window | ScreenDC
        "mouse": 1,  # Seize
        "keyboard": 1,  # Seize
    },
    "anchored_touch": {
        "label": "后台触控注入（FramePool|PrintWindow + AnchoredTouch）",
        "screencap": (1 << 1) | (1 << 4),
        "mouse": 1 << 10,  # AnchoredTouch
        "keyboard": 1 << 2,
    },
}


class MaaRect(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int32),
        ("y", ctypes.c_int32),
        ("width", ctypes.c_int32),
        ("height", ctypes.c_int32),
    ]


class _WinRect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


EVENT_CALLBACK = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p)


class MaaRuntime:
    """加载 MaaFramework.dll 与 MaaToolkit.dll，提供底层 C API 签名绑定。"""

    def __init__(self, maafw_dir: str, ocr_model_dir: str = ""):
        self.maafw_dir = Path(maafw_dir).resolve() if maafw_dir else None
        self.ocr_model_dir = Path(ocr_model_dir).resolve() if ocr_model_dir else None
        self.fw: ctypes.CDLL | None = None
        self.tk: ctypes.CDLL | None = None
        self.version: str = "unavailable"
        self.available: bool = False
        self.init_error: str = ""
        self._dll_dir_handle: Any = None
        self._reco_lock = threading.Lock()
        self._reco_res = None
        self._reco_tasker = None
        self._ocr_loaded = False

        if self.maafw_dir and (self.maafw_dir / "MaaFramework.dll").exists():
            try:
                self._load_dlls()
                self.available = True
            except Exception as exc:
                self.init_error = str(exc)
        else:
            self.init_error = f"未找到 MaaFramework.dll (目录: {maafw_dir or '未配置'})"

    def _load_dlls(self) -> None:
        assert self.maafw_dir is not None
        if os.name == "nt":
            self._dll_dir_handle = os.add_dll_directory(str(self.maafw_dir))
            os.environ["PATH"] = str(self.maafw_dir) + os.pathsep + os.environ.get("PATH", "")

        self.fw = ctypes.CDLL(str(self.maafw_dir / "MaaFramework.dll"))
        tk_dll = self.maafw_dir / "MaaToolkit.dll"
        if tk_dll.exists():
            self.tk = ctypes.CDLL(str(tk_dll))

        self._bind_signatures()

        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        log_b = str(LOGS_DIR).encode("utf-8")
        self.fw.MaaGlobalSetOption(MAA_GLOBAL_LOG_DIR, ctypes.c_char_p(log_b), len(log_b))
        lvl = ctypes.c_int32(1)  # Fatal only to stdout
        self.fw.MaaGlobalSetOption(MAA_GLOBAL_STDOUT_LEVEL, ctypes.byref(lvl), ctypes.sizeof(lvl))
        soe = ctypes.c_bool(True)
        self.fw.MaaGlobalSetOption(MAA_GLOBAL_SAVE_ON_ERROR, ctypes.byref(soe), ctypes.sizeof(soe))

        self.version = self.fw.MaaVersion().decode("utf-8", errors="replace")
        self._init_offline_recognizer()

    def _bind_signatures(self) -> None:
        fw = self.fw
        assert fw is not None
        vp = ctypes.c_void_p
        cp = ctypes.c_char_p
        u8 = ctypes.c_uint8
        i32 = ctypes.c_int32
        i64 = ctypes.c_int64
        u64 = ctypes.c_uint64

        fw.MaaVersion.restype = cp
        fw.MaaGlobalSetOption.argtypes = [i32, vp, u64]
        fw.MaaGlobalSetOption.restype = u8

        # String buffers
        fw.MaaStringBufferCreate.restype = vp
        fw.MaaStringBufferDestroy.argtypes = [vp]
        fw.MaaStringBufferGet.argtypes = [vp]
        fw.MaaStringBufferGet.restype = cp
        fw.MaaStringBufferSet.argtypes = [vp, cp]
        fw.MaaStringBufferSet.restype = u8

        fw.MaaStringListBufferCreate.restype = vp
        fw.MaaStringListBufferDestroy.argtypes = [vp]
        fw.MaaStringListBufferSize.argtypes = [vp]
        fw.MaaStringListBufferSize.restype = u64
        fw.MaaStringListBufferAt.argtypes = [vp, u64]
        fw.MaaStringListBufferAt.restype = vp

        # Image buffer
        fw.MaaImageBufferCreate.restype = vp
        fw.MaaImageBufferDestroy.argtypes = [vp]
        fw.MaaImageBufferGetEncoded.argtypes = [vp]
        fw.MaaImageBufferGetEncoded.restype = ctypes.POINTER(ctypes.c_uint8)
        fw.MaaImageBufferGetEncodedSize.argtypes = [vp]
        fw.MaaImageBufferGetEncodedSize.restype = u64
        fw.MaaImageBufferSetEncoded.argtypes = [vp, cp, u64]
        fw.MaaImageBufferSetEncoded.restype = u8
        fw.MaaImageBufferWidth.argtypes = [vp]
        fw.MaaImageBufferWidth.restype = i32
        fw.MaaImageBufferHeight.argtypes = [vp]
        fw.MaaImageBufferHeight.restype = i32

        # Resource
        fw.MaaResourceCreate.restype = vp
        fw.MaaResourceDestroy.argtypes = [vp]
        fw.MaaResourceClear.argtypes = [vp]
        fw.MaaResourceClear.restype = u8
        fw.MaaResourcePostBundle.argtypes = [vp, cp]
        fw.MaaResourcePostBundle.restype = i64
        fw.MaaResourcePostOcrModel.argtypes = [vp, cp]
        fw.MaaResourcePostOcrModel.restype = i64
        fw.MaaResourcePostPipeline.argtypes = [vp, cp]
        fw.MaaResourcePostPipeline.restype = i64
        fw.MaaResourcePostImage.argtypes = [vp, cp]
        fw.MaaResourcePostImage.restype = i64
        fw.MaaResourceOverridePipeline.argtypes = [vp, cp]
        fw.MaaResourceOverridePipeline.restype = u8
        fw.MaaResourceOverrideImage.argtypes = [vp, cp, vp]
        fw.MaaResourceOverrideImage.restype = u8
        fw.MaaResourceWait.argtypes = [vp, i64]
        fw.MaaResourceWait.restype = i32
        fw.MaaResourceLoaded.argtypes = [vp]
        fw.MaaResourceLoaded.restype = u8

        # Controllers
        fw.MaaAdbControllerCreate.argtypes = [cp, cp, u64, u64, cp, cp]
        fw.MaaAdbControllerCreate.restype = vp
        fw.MaaWin32ControllerCreate.argtypes = [vp, u64, u64, u64]
        fw.MaaWin32ControllerCreate.restype = vp
        fw.MaaControllerDestroy.argtypes = [vp]
        fw.MaaControllerSetOption.argtypes = [vp, i32, vp, u64]
        fw.MaaControllerSetOption.restype = u8
        fw.MaaControllerPostConnection.argtypes = [vp]
        fw.MaaControllerPostConnection.restype = i64
        fw.MaaControllerPostScreencap.argtypes = [vp]
        fw.MaaControllerPostScreencap.restype = i64
        fw.MaaControllerPostClick.argtypes = [vp, i32, i32]
        fw.MaaControllerPostClick.restype = i64
        fw.MaaControllerPostSwipe.argtypes = [vp, i32, i32, i32, i32, i32]
        fw.MaaControllerPostSwipe.restype = i64
        fw.MaaControllerPostTouchDown.argtypes = [vp, i32, i32, i32, i32]
        fw.MaaControllerPostTouchDown.restype = i64
        fw.MaaControllerPostTouchUp.argtypes = [vp, i32]
        fw.MaaControllerPostTouchUp.restype = i64
        fw.MaaControllerPostClickKey.argtypes = [vp, i32]
        fw.MaaControllerPostClickKey.restype = i64
        fw.MaaControllerPostScroll.argtypes = [vp, i32, i32]
        fw.MaaControllerPostScroll.restype = i64
        fw.MaaControllerPostInactive.argtypes = [vp]
        fw.MaaControllerPostInactive.restype = i64
        fw.MaaControllerWait.argtypes = [vp, i64]
        fw.MaaControllerWait.restype = i32
        fw.MaaControllerConnected.argtypes = [vp]
        fw.MaaControllerConnected.restype = u8
        fw.MaaControllerCachedImage.argtypes = [vp, vp]
        fw.MaaControllerCachedImage.restype = u8
        fw.MaaControllerGetResolution.argtypes = [vp, ctypes.POINTER(i32), ctypes.POINTER(i32)]
        fw.MaaControllerGetResolution.restype = u8

        # Tasker
        fw.MaaTaskerCreate.restype = vp
        fw.MaaTaskerDestroy.argtypes = [vp]
        fw.MaaTaskerBindResource.argtypes = [vp, vp]
        fw.MaaTaskerBindResource.restype = u8
        fw.MaaTaskerBindController.argtypes = [vp, vp]
        fw.MaaTaskerBindController.restype = u8
        fw.MaaTaskerInited.argtypes = [vp]
        fw.MaaTaskerInited.restype = u8
        fw.MaaTaskerAddContextSink.argtypes = [vp, EVENT_CALLBACK, vp]
        fw.MaaTaskerAddContextSink.restype = i64
        fw.MaaTaskerClearContextSinks.argtypes = [vp]
        fw.MaaTaskerPostTask.argtypes = [vp, cp, cp]
        fw.MaaTaskerPostTask.restype = i64
        fw.MaaTaskerPostRecognition.argtypes = [vp, cp, cp, vp]
        fw.MaaTaskerPostRecognition.restype = i64
        fw.MaaTaskerPostStop.argtypes = [vp]
        fw.MaaTaskerPostStop.restype = i64
        fw.MaaTaskerWait.argtypes = [vp, i64]
        fw.MaaTaskerWait.restype = i32
        fw.MaaTaskerStatus.argtypes = [vp, i64]
        fw.MaaTaskerStatus.restype = i32
        fw.MaaTaskerGetTaskDetail.argtypes = [
            vp, i64, vp, ctypes.POINTER(i64), ctypes.POINTER(u64), ctypes.POINTER(i32)
        ]
        fw.MaaTaskerGetTaskDetail.restype = u8
        fw.MaaTaskerGetNodeDetail.argtypes = [
            vp, i64, vp, ctypes.POINTER(i64), ctypes.POINTER(i64), ctypes.POINTER(u8)
        ]
        fw.MaaTaskerGetNodeDetail.restype = u8
        fw.MaaTaskerGetRecognitionDetail.argtypes = [
            vp, i64, vp, vp, ctypes.POINTER(u8), ctypes.POINTER(MaaRect), vp, vp, vp
        ]
        fw.MaaTaskerGetRecognitionDetail.restype = u8

        # Toolkit
        if self.tk is not None:
            tk = self.tk
            tk.MaaToolkitAdbDeviceListCreate.restype = vp
            tk.MaaToolkitAdbDeviceListDestroy.argtypes = [vp]
            tk.MaaToolkitAdbDeviceFind.argtypes = [vp]
            tk.MaaToolkitAdbDeviceFind.restype = u8
            tk.MaaToolkitAdbDeviceListSize.argtypes = [vp]
            tk.MaaToolkitAdbDeviceListSize.restype = u64
            tk.MaaToolkitAdbDeviceListAt.argtypes = [vp, u64]
            tk.MaaToolkitAdbDeviceListAt.restype = vp
            for fn in (
                "MaaToolkitAdbDeviceGetName",
                "MaaToolkitAdbDeviceGetAdbPath",
                "MaaToolkitAdbDeviceGetAddress",
                "MaaToolkitAdbDeviceGetConfig",
            ):
                f = getattr(tk, fn)
                f.argtypes = [vp]
                f.restype = cp

            tk.MaaToolkitDesktopWindowListCreate.restype = vp
            tk.MaaToolkitDesktopWindowListDestroy.argtypes = [vp]
            tk.MaaToolkitDesktopWindowFindAll.argtypes = [vp]
            tk.MaaToolkitDesktopWindowFindAll.restype = u8
            tk.MaaToolkitDesktopWindowListSize.argtypes = [vp]
            tk.MaaToolkitDesktopWindowListSize.restype = u64
            tk.MaaToolkitDesktopWindowListAt.argtypes = [vp, u64]
            tk.MaaToolkitDesktopWindowListAt.restype = vp
            tk.MaaToolkitDesktopWindowGetHandle.argtypes = [vp]
            tk.MaaToolkitDesktopWindowGetHandle.restype = vp
            tk.MaaToolkitDesktopWindowGetClassName.argtypes = [vp]
            tk.MaaToolkitDesktopWindowGetClassName.restype = cp
            tk.MaaToolkitDesktopWindowGetWindowName.argtypes = [vp]
            tk.MaaToolkitDesktopWindowGetWindowName.restype = cp

    def _init_offline_recognizer(self) -> None:
        fw = self.fw
        assert fw is not None
        self._reco_res = fw.MaaResourceCreate()
        if self.ocr_model_dir and (self.ocr_model_dir / "det.onnx").exists():
            rid = fw.MaaResourcePostOcrModel(self._reco_res, str(self.ocr_model_dir).encode("utf-8"))
            st = fw.MaaResourceWait(self._reco_res, rid)
            self._ocr_loaded = st == MAA_STATUS_SUCCEEDED
        self._reco_tasker = fw.MaaTaskerCreate()
        fw.MaaTaskerBindResource(self._reco_tasker, self._reco_res)

    @property
    def ocr_available(self) -> bool:
        return self.available and self._ocr_loaded

    def discover_adb_devices(self) -> list[dict[str, Any]]:
        if not self.available or self.tk is None:
            return []
        tk = self.tk
        lst = tk.MaaToolkitAdbDeviceListCreate()
        out: list[dict[str, Any]] = []
        try:
            tk.MaaToolkitAdbDeviceFind(lst)
            n = tk.MaaToolkitAdbDeviceListSize(lst)
            for i in range(n):
                dev = tk.MaaToolkitAdbDeviceListAt(lst, i)
                name = tk.MaaToolkitAdbDeviceGetName(dev).decode("utf-8", errors="replace")
                adb = tk.MaaToolkitAdbDeviceGetAdbPath(dev).decode("utf-8", errors="replace")
                addr = tk.MaaToolkitAdbDeviceGetAddress(dev).decode("utf-8", errors="replace")
                cfg = tk.MaaToolkitAdbDeviceGetConfig(dev).decode("utf-8", errors="replace")
                out.append(
                    {
                        "id": f"adb:{addr}",
                        "type": "adb",
                        "name": name,
                        "adb_path": adb,
                        "address": addr,
                        "config": cfg,
                        "has_extras": "extras" in cfg,
                    }
                )
        finally:
            tk.MaaToolkitAdbDeviceListDestroy(lst)
        return out

    def discover_desktop_windows(self, keyword: str = "") -> list[dict[str, Any]]:
        if not self.available or self.tk is None:
            return []
        tk = self.tk
        user32 = ctypes.windll.user32 if os.name == "nt" else None
        lst = tk.MaaToolkitDesktopWindowListCreate()
        out: list[dict[str, Any]] = []
        kw = keyword.strip().lower()
        try:
            tk.MaaToolkitDesktopWindowFindAll(lst)
            n = tk.MaaToolkitDesktopWindowListSize(lst)
            for i in range(n):
                win = tk.MaaToolkitDesktopWindowListAt(lst, i)
                hwnd_ptr = tk.MaaToolkitDesktopWindowGetHandle(win)
                hwnd = int(hwnd_ptr) if hwnd_ptr else 0
                title = tk.MaaToolkitDesktopWindowGetWindowName(win).decode("utf-8", errors="replace").strip()
                cls = tk.MaaToolkitDesktopWindowGetClassName(win).decode("utf-8", errors="replace").strip()
                if not hwnd or not title:
                    continue
                width = height = 0
                if user32 is not None:
                    if not user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
                        continue
                    rect = _WinRect()
                    if user32.GetClientRect(ctypes.c_void_p(hwnd), ctypes.byref(rect)):
                        width = max(0, rect.right - rect.left)
                        height = max(0, rect.bottom - rect.top)
                    if width < 200 or height < 150:
                        continue
                if kw and kw not in title.lower() and kw not in cls.lower():
                    continue
                out.append(
                    {
                        "id": f"win32:{hwnd}",
                        "type": "win32",
                        "hwnd": hwnd,
                        "hwnd_hex": hex(hwnd),
                        "title": title,
                        "class_name": cls,
                        "width": width,
                        "height": height,
                    }
                )
        finally:
            tk.MaaToolkitDesktopWindowListDestroy(lst)
        return out

    def _parse_first_reco_detail(self, tasker: Any, task_id: int) -> dict[str, Any]:
        fw = self.fw
        assert fw is not None
        entry_b = fw.MaaStringBufferCreate()
        node_ids = (ctypes.c_int64 * 16)()
        cnt = ctypes.c_uint64(16)
        status = ctypes.c_int32(0)
        fw.MaaTaskerGetTaskDetail(tasker, task_id, entry_b, node_ids, ctypes.byref(cnt), ctypes.byref(status))
        fw.MaaStringBufferDestroy(entry_b)
        if cnt.value == 0:
            return {"hit": False, "status": int(status.value), "box": [0, 0, 0, 0], "detail": {}}

        nname = fw.MaaStringBufferCreate()
        reco_id = ctypes.c_int64(0)
        act_id = ctypes.c_int64(0)
        completed = ctypes.c_uint8(0)
        fw.MaaTaskerGetNodeDetail(
            tasker, node_ids[0], nname, ctypes.byref(reco_id), ctypes.byref(act_id), ctypes.byref(completed)
        )
        fw.MaaStringBufferDestroy(nname)

        rn = fw.MaaStringBufferCreate()
        alg = fw.MaaStringBufferCreate()
        det = fw.MaaStringBufferCreate()
        hit = ctypes.c_uint8(0)
        box = MaaRect()
        fw.MaaTaskerGetRecognitionDetail(
            tasker, reco_id.value, rn, alg, ctypes.byref(hit), ctypes.byref(box), det, None, None
        )
        det_str = fw.MaaStringBufferGet(det).decode("utf-8", errors="replace") or "{}"
        alg_str = fw.MaaStringBufferGet(alg).decode("utf-8", errors="replace")
        fw.MaaStringBufferDestroy(rn)
        fw.MaaStringBufferDestroy(alg)
        fw.MaaStringBufferDestroy(det)
        try:
            det_json = json.loads(det_str)
        except Exception:
            det_json = {}
        return {
            "hit": bool(hit.value),
            "algorithm": alg_str,
            "box": [int(box.x), int(box.y), int(box.width), int(box.height)],
            "detail": det_json,
        }

    def recognize_ocr(
        self,
        screen_png: bytes,
        roi: list[int] | None = None,
        expected: str | None = None,
        threshold: float = 0.3,
    ) -> dict[str, Any]:
        """在给定截图上运行 MaaFramework 原生 PaddleOCR。"""
        if not self.ocr_available:
            return {"hit": False, "error": "OCR 模型未就绪", "box": [0, 0, 0, 0], "detail": {}}
        fw = self.fw
        assert fw is not None
        param: dict[str, Any] = {"threshold": threshold}
        if roi:
            param["roi"] = [int(v) for v in roi]
        if expected:
            param["expected"] = expected

        with self._reco_lock:
            ib = fw.MaaImageBufferCreate()
            try:
                if not fw.MaaImageBufferSetEncoded(ib, screen_png, len(screen_png)):
                    return {"hit": False, "error": "图像编码设置失败", "box": [0, 0, 0, 0], "detail": {}}
                tid = fw.MaaTaskerPostRecognition(
                    self._reco_tasker,
                    b"OCR",
                    json.dumps(param, ensure_ascii=False).encode("utf-8"),
                    ib,
                )
                fw.MaaTaskerWait(self._reco_tasker, tid)
                return self._parse_first_reco_detail(self._reco_tasker, tid)
            finally:
                fw.MaaImageBufferDestroy(ib)

    def recognize_template(
        self,
        screen_png: bytes,
        template_png: bytes,
        template_key: str = "__probe_tpl.png",
        roi: list[int] | None = None,
        threshold: float = 0.5,
        green_mask: bool = False,
    ) -> dict[str, Any]:
        """在给定截图上用 MaaFramework 原生 TemplateMatch 反向自检模板图（支持 green_mask）。"""
        if not self.available:
            return {"hit": False, "error": "MaaFramework 未就绪", "box": [0, 0, 0, 0], "detail": {}}
        fw = self.fw
        assert fw is not None
        param: dict[str, Any] = {
            "template": template_key,
            "threshold": threshold,
            "order_by": "Score",
        }
        if green_mask:
            param["green_mask"] = True
        if roi:
            param["roi"] = [int(v) for v in roi]

        with self._reco_lock:
            sb = fw.MaaImageBufferCreate()
            tb = fw.MaaImageBufferCreate()
            try:
                if not fw.MaaImageBufferSetEncoded(sb, screen_png, len(screen_png)):
                    return {"hit": False, "error": "截图解码失败", "box": [0, 0, 0, 0], "detail": {}}
                if not fw.MaaImageBufferSetEncoded(tb, template_png, len(template_png)):
                    return {"hit": False, "error": "模板解码失败", "box": [0, 0, 0, 0], "detail": {}}
                fw.MaaResourceOverrideImage(self._reco_res, template_key.encode("utf-8"), tb)
                tid = fw.MaaTaskerPostRecognition(
                    self._reco_tasker,
                    b"TemplateMatch",
                    json.dumps(param, ensure_ascii=False).encode("utf-8"),
                    sb,
                )
                fw.MaaTaskerWait(self._reco_tasker, tid)
                return self._parse_first_reco_detail(self._reco_tasker, tid)
            finally:
                fw.MaaImageBufferDestroy(sb)
                fw.MaaImageBufferDestroy(tb)

    def recognize_feature(
        self,
        screen_png: bytes,
        template_png: bytes,
        template_key: str = "__probe_feat.png",
        roi: list[int] | None = None,
        count: int = 4,
        green_mask: bool = False,
    ) -> dict[str, Any]:
        """在给定截图上运行 MaaFramework 原生 FeatureMatch（抗缩放/流光特效）。"""
        if not self.available:
            return {"hit": False, "error": "MaaFramework 未就绪", "box": [0, 0, 0, 0], "detail": {}}
        fw = self.fw
        assert fw is not None
        param: dict[str, Any] = {
            "template": template_key,
            "count": max(2, int(count)),
            "order_by": "Score",
        }
        if green_mask:
            param["green_mask"] = True
        if roi:
            param["roi"] = [int(v) for v in roi]

        with self._reco_lock:
            sb = fw.MaaImageBufferCreate()
            tb = fw.MaaImageBufferCreate()
            try:
                if not fw.MaaImageBufferSetEncoded(sb, screen_png, len(screen_png)):
                    return {"hit": False, "error": "截图解码失败", "box": [0, 0, 0, 0], "detail": {}}
                if not fw.MaaImageBufferSetEncoded(tb, template_png, len(template_png)):
                    return {"hit": False, "error": "模板解码失败", "box": [0, 0, 0, 0], "detail": {}}
                fw.MaaResourceOverrideImage(self._reco_res, template_key.encode("utf-8"), tb)
                tid = fw.MaaTaskerPostRecognition(
                    self._reco_tasker,
                    b"FeatureMatch",
                    json.dumps(param, ensure_ascii=False).encode("utf-8"),
                    sb,
                )
                fw.MaaTaskerWait(self._reco_tasker, tid)
                return self._parse_first_reco_detail(self._reco_tasker, tid)
            finally:
                fw.MaaImageBufferDestroy(sb)
                fw.MaaImageBufferDestroy(tb)

    def recognize_color(
        self,
        screen_png: bytes,
        lower: list[int],
        upper: list[int],
        roi: list[int] | None = None,
        count: int = 120,
        method: int = 4,
    ) -> dict[str, Any]:
        """在给定截图上运行 MaaFramework 原生 ColorMatch（默认 method=4 即 RGB）。"""
        if not self.available:
            return {"hit": False, "error": "MaaFramework 未就绪", "box": [0, 0, 0, 0], "detail": {}}
        fw = self.fw
        assert fw is not None
        param: dict[str, Any] = {
            "method": int(method),
            "lower": [[int(v) for v in lower]],
            "upper": [[int(v) for v in upper]],
            "count": max(10, int(count)),
        }
        if roi:
            param["roi"] = [int(v) for v in roi]

        with self._reco_lock:
            sb = fw.MaaImageBufferCreate()
            try:
                if not fw.MaaImageBufferSetEncoded(sb, screen_png, len(screen_png)):
                    return {"hit": False, "error": "截图解码失败", "box": [0, 0, 0, 0], "detail": {}}
                tid = fw.MaaTaskerPostRecognition(
                    self._reco_tasker,
                    b"ColorMatch",
                    json.dumps(param, ensure_ascii=False).encode("utf-8"),
                    sb,
                )
                fw.MaaTaskerWait(self._reco_tasker, tid)
                return self._parse_first_reco_detail(self._reco_tasker, tid)
            finally:
                fw.MaaImageBufferDestroy(sb)

    def close(self) -> None:
        if not self.available or self.fw is None:
            return
        with self._reco_lock:
            if self._reco_tasker:
                self.fw.MaaTaskerDestroy(self._reco_tasker)
                self._reco_tasker = None
            if self._reco_res:
                self.fw.MaaResourceDestroy(self._reco_res)
                self._reco_res = None


class BaseController:
    """统一游戏控制器接口（ADB / Win32 / 离线演示靶场共用）。"""

    controller_type: str = "base"

    def connect(self) -> dict[str, Any]:
        raise NotImplementedError

    def disconnect(self) -> None:
        raise NotImplementedError

    def is_connected(self) -> bool:
        return False

    def screencap(self) -> tuple[bytes, int, int]:
        raise NotImplementedError

    def click(self, x: int, y: int) -> bool:
        raise NotImplementedError

    def long_press(self, x: int, y: int, duration_ms: int = 800) -> bool:
        return self.click(x, y)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 350) -> bool:
        raise NotImplementedError

    def click_key(self, keycode: int) -> bool:
        return False

    def scroll(self, dx: int, dy: int) -> bool:
        return False

    def get_info(self) -> dict[str, Any]:
        return {"type": self.controller_type, "connected": self.is_connected()}

    def get_native_handle(self) -> Any:
        return None

    def get_hwnd(self) -> int:
        return 0


class MaaNativeController(BaseController):
    """封装 MaaFramework ADB / Win32 原生控制器（线程安全）。"""

    def __init__(
        self,
        runtime: MaaRuntime,
        mode: str,
        target_long_side: int = 1280,
        adb_path: str = "",
        address: str = "",
        config_json: str = "{}",
        hwnd: int = 0,
        window_title: str = "",
        win32_preset: str = "background",
    ):
        self.runtime = runtime
        self.controller_type = mode  # "adb" | "win32"
        self.target_long_side = target_long_side
        self.adb_path = adb_path
        self.address = address
        self.config_json = config_json or "{}"
        self.hwnd = hwnd
        self.window_title = window_title
        self.win32_preset = win32_preset if win32_preset in WIN32_PRESETS else "background"
        self.ctrl = None
        self.raw_width = 0
        self.raw_height = 0
        self.scaled_width = 0
        self.scaled_height = 0
        self._lock = threading.RLock()

    def connect(self) -> dict[str, Any]:
        if not self.runtime.available or self.runtime.fw is None:
            raise RuntimeError(self.runtime.init_error or "MaaFramework 不可用")
        fw = self.runtime.fw
        with self._lock:
            self.disconnect()
            if self.controller_type == "adb":
                agent_bin = str((self.runtime.maafw_dir / "MaaAgentBinary").resolve()).encode("utf-8")
                use_extras = "extras" in self.config_json
                sc_method = MAA_ADB_SCREENCAP_EMULATOR_EXTRAS if use_extras else MAA_ADB_SCREENCAP_DEFAULT
                in_method = MAA_ADB_INPUT_ALL if use_extras else MAA_ADB_INPUT_DEFAULT
                self.ctrl = fw.MaaAdbControllerCreate(
                    self.adb_path.encode("utf-8"),
                    self.address.encode("utf-8"),
                    sc_method,
                    in_method,
                    self.config_json.encode("utf-8"),
                    agent_bin,
                )
            elif self.controller_type == "win32":
                preset = WIN32_PRESETS[self.win32_preset]
                self.ctrl = fw.MaaWin32ControllerCreate(
                    ctypes.c_void_p(self.hwnd),
                    preset["screencap"],
                    preset["mouse"],
                    preset["keyboard"],
                )
            else:
                raise ValueError(f"不支持的控制器类型: {self.controller_type}")

            if not self.ctrl:
                raise RuntimeError("创建 MaaController 句柄失败")

            long_side = ctypes.c_int32(int(self.target_long_side))
            fw.MaaControllerSetOption(
                self.ctrl,
                MAA_CTRL_SCREENSHOT_TARGET_LONG_SIDE,
                ctypes.byref(long_side),
                ctypes.sizeof(long_side),
            )

            cid = fw.MaaControllerPostConnection(self.ctrl)
            st = fw.MaaControllerWait(self.ctrl, cid)
            if st != MAA_STATUS_SUCCEEDED or not fw.MaaControllerConnected(self.ctrl):
                self.disconnect()
                raise RuntimeError(f"连接设备/窗口失败 (status={st})")

            # 首次截屏以初始化分辨率
            _, sw, sh = self.screencap()
            rw, rh = ctypes.c_int32(0), ctypes.c_int32(0)
            fw.MaaControllerGetResolution(self.ctrl, ctypes.byref(rw), ctypes.byref(rh))
            self.raw_width, self.raw_height = int(rw.value), int(rh.value)
            self.scaled_width, self.scaled_height = sw, sh
            return self.get_info()

    def disconnect(self) -> None:
        fw = self.runtime.fw
        with self._lock:
            if self.ctrl and fw is not None:
                try:
                    if self.controller_type == "win32":
                        iid = fw.MaaControllerPostInactive(self.ctrl)
                        fw.MaaControllerWait(self.ctrl, iid)
                except Exception:
                    pass
                fw.MaaControllerDestroy(self.ctrl)
                self.ctrl = None

    def is_connected(self) -> bool:
        if not self.ctrl or not self.runtime.fw:
            return False
        return bool(self.runtime.fw.MaaControllerConnected(self.ctrl))

    def get_native_handle(self) -> Any:
        return self.ctrl

    def get_hwnd(self) -> int:
        return self.hwnd if self.controller_type == "win32" else 0

    def screencap(self) -> tuple[bytes, int, int]:
        fw = self.runtime.fw
        assert fw is not None
        with self._lock:
            if not self.ctrl:
                raise RuntimeError("控制器未连接")
            sid = fw.MaaControllerPostScreencap(self.ctrl)
            st = fw.MaaControllerWait(self.ctrl, sid)
            if st != MAA_STATUS_SUCCEEDED:
                raise RuntimeError(f"截屏失败 (status={st})")
            buf = fw.MaaImageBufferCreate()
            try:
                fw.MaaControllerCachedImage(self.ctrl, buf)
                w = int(fw.MaaImageBufferWidth(buf))
                h = int(fw.MaaImageBufferHeight(buf))
                ptr = fw.MaaImageBufferGetEncoded(buf)
                sz = int(fw.MaaImageBufferGetEncodedSize(buf))
                png = ctypes.string_at(ptr, sz)
                self.scaled_width, self.scaled_height = w, h
                return png, w, h
            finally:
                fw.MaaImageBufferDestroy(buf)

    def click(self, x: int, y: int) -> bool:
        fw = self.runtime.fw
        assert fw is not None
        with self._lock:
            if not self.ctrl:
                return False
            cid = fw.MaaControllerPostClick(self.ctrl, int(x), int(y))
            return fw.MaaControllerWait(self.ctrl, cid) == MAA_STATUS_SUCCEEDED

    def long_press(self, x: int, y: int, duration_ms: int = 800) -> bool:
        fw = self.runtime.fw
        assert fw is not None
        with self._lock:
            if not self.ctrl:
                return False
            d = fw.MaaControllerPostTouchDown(self.ctrl, 0, int(x), int(y), 1)
            if fw.MaaControllerWait(self.ctrl, d) != MAA_STATUS_SUCCEEDED:
                return False
            time.sleep(max(0.15, duration_ms / 1000.0))
            u = fw.MaaControllerPostTouchUp(self.ctrl, 0)
            return fw.MaaControllerWait(self.ctrl, u) == MAA_STATUS_SUCCEEDED

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 350) -> bool:
        fw = self.runtime.fw
        assert fw is not None
        with self._lock:
            if not self.ctrl:
                return False
            cid = fw.MaaControllerPostSwipe(
                self.ctrl, int(x1), int(y1), int(x2), int(y2), max(120, int(duration_ms))
            )
            return fw.MaaControllerWait(self.ctrl, cid) == MAA_STATUS_SUCCEEDED

    def click_key(self, keycode: int) -> bool:
        fw = self.runtime.fw
        assert fw is not None
        with self._lock:
            if not self.ctrl:
                return False
            cid = fw.MaaControllerPostClickKey(self.ctrl, int(keycode))
            return fw.MaaControllerWait(self.ctrl, cid) == MAA_STATUS_SUCCEEDED

    def scroll(self, dx: int, dy: int) -> bool:
        fw = self.runtime.fw
        assert fw is not None
        with self._lock:
            if not self.ctrl:
                return False
            cid = fw.MaaControllerPostScroll(self.ctrl, int(dx), int(dy))
            return fw.MaaControllerWait(self.ctrl, cid) == MAA_STATUS_SUCCEEDED

    def get_info(self) -> dict[str, Any]:
        return {
            "type": self.controller_type,
            "connected": self.is_connected(),
            "address": self.address,
            "hwnd": self.hwnd,
            "window_title": self.window_title,
            "win32_preset": self.win32_preset,
            "raw_width": self.raw_width,
            "raw_height": self.raw_height,
            "width": self.scaled_width or 1280,
            "height": self.scaled_height or 720,
        }


def run_native_tasker(
    runtime: MaaRuntime,
    controller: MaaNativeController,
    bundle_dir: Path,
    entry_node: str,
    on_event: Callable[[str, dict[str, Any]], None],
    stop_flag: threading.Event,
    timeout_sec: float = 180.0,
) -> tuple[int, str]:
    """在真实 ADB/Win32 控制器上调用 MaaTasker 执行编译好的 Pipeline。"""
    if not runtime.available or runtime.fw is None:
        return MAA_STATUS_FAILED, "MaaFramework 不可用"
    fw = runtime.fw
    ctrl_handle = controller.get_native_handle()
    if not ctrl_handle:
        return MAA_STATUS_FAILED, "控制器未连接"

    res = fw.MaaResourceCreate()
    tasker = fw.MaaTaskerCreate()
    sink_cb = None
    try:
        if runtime.ocr_model_dir and (runtime.ocr_model_dir / "det.onnx").exists():
            oid = fw.MaaResourcePostOcrModel(res, str(runtime.ocr_model_dir).encode("utf-8"))
            fw.MaaResourceWait(res, oid)

        bid = fw.MaaResourcePostBundle(res, str(bundle_dir.resolve()).encode("utf-8"))
        st = fw.MaaResourceWait(res, bid)
        if st != MAA_STATUS_SUCCEEDED:
            return st, f"加载运行时资源包失败 (status={st})"

        fw.MaaTaskerBindResource(tasker, res)
        fw.MaaTaskerBindController(tasker, ctrl_handle)
        if not fw.MaaTaskerInited(tasker):
            return MAA_STATUS_FAILED, "MaaTasker 初始化失败"

        def _sink(_handle, msg_b, detail_b, _arg):
            msg = msg_b.decode("utf-8", errors="replace") if msg_b else ""
            raw = detail_b.decode("utf-8", errors="replace") if detail_b else "{}"
            try:
                detail = json.loads(raw) if raw else {}
            except Exception:
                detail = {"raw": raw}
            on_event(msg, detail)

        sink_cb = EVENT_CALLBACK(_sink)
        fw.MaaTaskerAddContextSink(tasker, sink_cb, None)

        tid = fw.MaaTaskerPostTask(tasker, entry_node.encode("utf-8"), b"{}")
        start_t = time.monotonic()

        def _monitor_stop():
            while True:
                cur = fw.MaaTaskerStatus(tasker, tid)
                if cur in (MAA_STATUS_SUCCEEDED, MAA_STATUS_FAILED, MAA_STATUS_CANCELLED):
                    break
                if stop_flag.is_set() or (time.monotonic() - start_t) > timeout_sec:
                    fw.MaaTaskerPostStop(tasker)
                    break
                time.sleep(0.15)

        mon = threading.Thread(target=_monitor_stop, daemon=True)
        mon.start()
        final_status = int(fw.MaaTaskerWait(tasker, tid))
        mon.join(timeout=1.0)
        return final_status, ""
    finally:
        fw.MaaTaskerClearContextSinks(tasker)
        fw.MaaTaskerDestroy(tasker)
        fw.MaaResourceDestroy(res)
