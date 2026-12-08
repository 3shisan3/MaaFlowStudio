"""零依赖本地 Web 工作台后端（Python 标准库 ThreadingHTTPServer + SSE 实时推送）。"""

from __future__ import annotations

import json
import mimetypes
import queue
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import __version__
from .analyzer import AnalyzedStep, AutoFlowAnalyzer, TaskSegment, sanitize_identifier
from .compiler import CompileOptions, compile_pipeline
from .config import (
    ANTI_LAG_PROFILES,
    STUDIO_ROOT,
    StudioConfig,
    load_config,
    save_config,
)
from .demo_game import DemoGameController
from .doctor import run_doctor
from .exporter import export_for_m9a, export_for_maapcr, export_new_game_project, inspect_target_project
from .image_ops import image_to_jpeg, png_to_image
from .maa_bridge import MaaNativeController, MaaRuntime, WIN32_PRESETS
from .recorder import SupervisedRecorder
from .session_store import SessionStore
from .verifier import DryRunVerifier

WEB_DIR = STUDIO_ROOT / "web"


class StudioApp:
    """汇总全部运行状态的后端应用核心。"""

    def __init__(self, config: StudioConfig):
        self.config = config
        self.runtime = MaaRuntime(config.maafw_dir, config.ocr_model_dir)
        self.store = SessionStore()
        self.analyzer = AutoFlowAnalyzer(self.runtime, config)

        self._sse_lock = threading.Lock()
        self._sse_clients: list[queue.Queue[tuple[str, dict[str, Any]]]] = []

        self.recorder = SupervisedRecorder(
            ring_size=config.ring_buffer_size,
            capture_fps=config.capture_fps,
            on_event=self.broadcast,
        )
        self.verifier = DryRunVerifier(self.runtime, on_event=self.broadcast)
        self.demo_controller = DemoGameController()

        # 初始化或恢复最近一次会话
        sessions = self.store.list_sessions()
        if sessions:
            self.current_session_id = sessions[0]["session_id"]
        else:
            meta = self.store.create_session("DailyAutoTask", "日常自动任务")
            self.current_session_id = meta["session_id"]

    def broadcast(self, event_type: str, data: dict[str, Any]) -> None:
        with self._sse_lock:
            dead: list[queue.Queue] = []
            for q in self._sse_clients:
                try:
                    q.put_nowait((event_type, data))
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._sse_clients.remove(q)

    def add_sse_client(self) -> queue.Queue[tuple[str, dict[str, Any]]]:
        q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=200)
        with self._sse_lock:
            self._sse_clients.append(q)
        return q

    def remove_sse_client(self, q: queue.Queue) -> None:
        with self._sse_lock:
            if q in self._sse_clients:
                self._sse_clients.remove(q)

    def get_status(self) -> dict[str, Any]:
        ctrl = self.recorder.controller
        meta = self.store.get_meta(self.current_session_id) or {}
        tasks = self.store.load_tasks(self.current_session_id)
        steps = self.store.load_steps(self.current_session_id)
        return {
            "version": __version__,
            "runtime": {
                "available": self.runtime.available,
                "version": self.runtime.version,
                "ocr_available": self.runtime.ocr_available,
                "maafw_dir": self.config.maafw_dir,
                "ocr_model_dir": self.config.ocr_model_dir,
                "error": self.runtime.init_error,
            },
            "controller": ctrl.get_info() if ctrl is not None else {"connected": False, "type": "none"},
            "recording": self.recorder.recording,
            "raw_recorded_count": len(self.recorder.raw_events),
            "current_task_number": self.recorder.current_task_group_idx + 1,
            "external_monitor": {
                "enabled": self.recorder.external_monitor_enabled,
                "hwnd": self.recorder.external_hwnd,
            },
            "verifying": self.verifier.running,
            "last_verify": self.verifier.last_result,
            "session": meta,
            "tasks": [t.to_dict() for t in tasks],
            "steps": [s.to_dict() for s in steps],
            "sessions": self.store.list_sessions(),
            "anti_lag_profiles": ANTI_LAG_PROFILES,
            "win32_presets": {k: v["label"] for k, v in WIN32_PRESETS.items()},
            "config": self.config.to_public_dict(),
        }

    def connect_device(self, payload: dict[str, Any]) -> dict[str, Any]:
        mode = str(payload.get("type", "demo"))
        if self.verifier.running:
            self.verifier.stop_run()
        if self.recorder.recording:
            self.recorder.stop_recording()

        if mode == "demo":
            self.demo_controller.connect()
            self.demo_controller.reset_state(
                simulate_lag=bool(payload.get("simulate_lag", False)),
                inject_popup=bool(payload.get("inject_popup", False)),
            )
            self.recorder.attach_controller(self.demo_controller)
            info = self.demo_controller.get_info()
        elif mode == "adb":
            ctrl = MaaNativeController(
                runtime=self.runtime,
                mode="adb",
                target_long_side=self.config.target_long_side,
                adb_path=str(payload.get("adb_path") or self.config.adb_path),
                address=str(payload.get("address") or "127.0.0.1:16384"),
                config_json=str(payload.get("config") or "{}"),
            )
            info = ctrl.connect()
            self.recorder.attach_controller(ctrl)
        elif mode == "win32":
            hwnd = int(payload.get("hwnd") or 0)
            if not hwnd:
                raise ValueError("请先选择一个有效的 PC 游戏窗口")
            ctrl = MaaNativeController(
                runtime=self.runtime,
                mode="win32",
                target_long_side=self.config.target_long_side,
                hwnd=hwnd,
                window_title=str(payload.get("title") or ""),
                win32_preset=str(payload.get("win32_preset") or "background"),
            )
            info = ctrl.connect()
            self.recorder.attach_controller(ctrl)
        else:
            raise ValueError(f"未知连接模式: {mode}")

        self.broadcast("controller_changed", info)
        return info

    def disconnect_device(self) -> None:
        if self.verifier.running:
            self.verifier.stop_run()
        if self.recorder.recording:
            self.recorder.stop_recording()
        self.recorder.detach_controller()
        self.broadcast("controller_changed", {"connected": False, "type": "none"})

    def start_recording(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.recorder.controller or not self.recorder.controller.is_connected():
            raise RuntimeError("请先连接模拟器、PC 游戏窗口或演示靶场")

        create_new = bool(payload.get("create_new", True))
        task_name = str(payload.get("task_name") or "").strip()
        task_label = str(payload.get("task_label") or "").strip()
        if create_new:
            meta = self.store.create_session(
                task_name=task_name or "AutoTask",
                task_label=task_label or "新录制任务",
            )
            self.current_session_id = meta["session_id"]
        else:
            if task_name or task_label:
                patch = {}
                if task_name:
                    patch["task_name"] = task_name
                if task_label:
                    patch["task_label"] = task_label
                self.store.update_meta(self.current_session_id, patch)

        ext_hwnd = int(payload.get("external_hwnd") or 0)
        if bool(payload.get("use_external_monitor")) and not ext_hwnd and self.recorder.controller:
            ext_hwnd = self.recorder.controller.get_hwnd()

        sdir = self.store.session_dir(self.current_session_id)
        self.recorder.start_recording(sdir, external_hwnd=ext_hwnd)
        return {"session_id": self.current_session_id, "recording": True, "external_hwnd": ext_hwnd}

    def stop_recording_and_analyze(self) -> dict[str, Any]:
        raw_events = self.recorder.stop_recording()
        sdir = self.store.session_dir(self.current_session_id)
        meta = self.store.get_meta(self.current_session_id) or {}
        result = self.analyzer.analyze_session(
            sdir,
            raw_events,
            base_task_name=str(meta.get("task_name") or "DailyTask"),
            base_task_label=str(meta.get("task_label") or "日常任务"),
        )
        tasks = [TaskSegment.from_dict(x) for x in result.get("tasks", [])]
        steps = [AnalyzedStep.from_dict(x) for x in result["steps"]]
        self.store.save_tasks(self.current_session_id, tasks)
        self.store.save_steps(self.current_session_id, steps, summary=result["summary"])
        self.broadcast("analysis_done", {"session_id": self.current_session_id, **result})
        return {"session_id": self.current_session_id, **result}

    def reanalyze_current(self) -> dict[str, Any]:
        raw_events = self.store.load_raw_events(self.current_session_id)
        sdir = self.store.session_dir(self.current_session_id)
        meta = self.store.get_meta(self.current_session_id) or {}
        result = self.analyzer.analyze_session(
            sdir,
            raw_events,
            base_task_name=str(meta.get("task_name") or "DailyTask"),
            base_task_label=str(meta.get("task_label") or "日常任务"),
        )
        tasks = [TaskSegment.from_dict(x) for x in result.get("tasks", [])]
        steps = [AnalyzedStep.from_dict(x) for x in result["steps"]]
        self.store.save_tasks(self.current_session_id, tasks)
        self.store.save_steps(self.current_session_id, steps, summary=result["summary"])
        return {"session_id": self.current_session_id, **result}

    def split_task_at_step(self, step_id: str, new_label: str = "") -> dict[str, Any]:
        """从指定步骤起将其及同组后续步骤拆分为一个新子任务。"""
        tasks = self.store.load_tasks(self.current_session_id)
        steps = self.store.load_steps(self.current_session_id)
        meta = self.store.get_meta(self.current_session_id) or {}
        base_ident = sanitize_identifier(str(meta.get("task_name") or "DailyTask"), "DailyTask")

        target_step = next((s for s in steps if s.step_id == step_id and not s.is_global_guard), None)
        if target_step is None:
            raise ValueError("找不到指定的主步骤")

        old_tid = target_step.task_id
        same_group = [s for s in steps if not s.is_global_guard and s.task_id == old_tid]
        pos = next((i for i, s in enumerate(same_group) if s.step_id == step_id), 0)
        if pos == 0:
            raise ValueError("该步骤已是当前子任务的第 1 步，无需再从此步拆分")

        # 创建新子任务并插到原任务正后方
        existing_ids = {t.task_id for t in tasks}
        n = len(tasks) + 1
        while f"task_{n:02d}" in existing_ids:
            n += 1
        new_tid = f"task_{n:02d}"
        first_ocr = next((s.expected_text for s in same_group[pos:] if s.recognition_type == "OCR" and s.expected_text), "")
        lbl = new_label.strip() or (f"子任务_{first_ocr}" if first_ocr else f"子任务_{n}")
        new_name = f"{base_ident}_{sanitize_identifier(first_ocr or f'Part{n:02d}', f'Part{n:02d}')}"
        if any(t.name == new_name for t in tasks):
            new_name = f"{new_name}_{n}"

        old_idx = next((i for i, t in enumerate(tasks) if t.task_id == old_tid), len(tasks) - 1)
        new_seg = TaskSegment(
            task_id=new_tid,
            order=old_idx + 2,
            name=new_name,
            label=lbl,
            group=tasks[old_idx].group if tasks else "daily",
            enabled=True,
        )
        tasks.insert(old_idx + 1, new_seg)
        for i, t in enumerate(tasks, start=1):
            t.order = i

        for s in same_group[pos:]:
            s.task_id = new_tid

        self.store.save_tasks(self.current_session_id, tasks)
        self.store.save_steps(self.current_session_id, steps)
        return {"tasks": [t.to_dict() for t in tasks], "steps": [s.to_dict() for s in steps]}

    def merge_task_with_prev(self, task_id: str) -> dict[str, Any]:
        """将指定子任务合并回上一个子任务。"""
        tasks = self.store.load_tasks(self.current_session_id)
        steps = self.store.load_steps(self.current_session_id)
        idx = next((i for i, t in enumerate(tasks) if t.task_id == task_id), -1)
        if idx <= 0:
            raise ValueError("第 1 个任务无法向上合并")
        prev_tid = tasks[idx - 1].task_id
        for s in steps:
            if s.task_id == task_id:
                s.task_id = prev_tid
        tasks.pop(idx)
        for i, t in enumerate(tasks, start=1):
            t.order = i
        self.store.save_tasks(self.current_session_id, tasks)
        self.store.save_steps(self.current_session_id, steps)
        return {"tasks": [t.to_dict() for t in tasks], "steps": [s.to_dict() for s in steps]}

    def autosplit_current_tasks(self) -> dict[str, Any]:
        """对当前会话步骤重新执行智能任务拆分（主页回环 / 录制分段标记）。"""
        sdir = self.store.session_dir(self.current_session_id)
        steps = self.store.load_steps(self.current_session_id)
        raw_events = self.store.load_raw_events(self.current_session_id)
        meta = self.store.get_meta(self.current_session_id) or {}
        tasks, steps, info = self.analyzer.auto_split_tasks(
            session_dir=sdir,
            steps=steps,
            raw_events=raw_events,
            base_task_name=str(meta.get("task_name") or "DailyTask"),
            base_task_label=str(meta.get("task_label") or "日常任务"),
        )
        self.store.save_tasks(self.current_session_id, tasks)
        self.store.save_steps(self.current_session_id, steps)
        return {"tasks": [t.to_dict() for t in tasks], "steps": [s.to_dict() for s in steps], "split_info": info}

    def takeover_patch_click(self, x: int, y: int) -> dict[str, Any]:
        """卡住接管模式：用户点一下左侧实况画面处理异常弹窗，自动补录为全局 [JumpBack] 容错步骤！"""
        ctrl = self.recorder.controller
        if ctrl is None or not ctrl.is_connected():
            raise RuntimeError("设备未连接")
        pre_snap = self.recorder.capture_once() or self.recorder.get_latest_frame()
        if pre_snap is None:
            raise RuntimeError("无法获取当前画面")
        ctrl.click(int(x), int(y))
        time.sleep(0.35)
        post_snap = self.recorder.capture_once()

        steps = self.store.load_steps(self.current_session_id)
        sdir = self.store.session_dir(self.current_session_id)
        new_order = len(steps) + 1
        guard_step = self.analyzer.analyze_single_takeover_click(
            session_dir=sdir,
            pre_png=pre_snap.png,
            post_png=post_snap.png if post_snap else None,
            x=int(x),
            y=int(y),
            order=new_order,
            existing_steps=steps,
        )
        steps.append(guard_step)
        self.store.save_steps(self.current_session_id, steps)
        self.broadcast("takeover_patched", guard_step.to_dict())
        return {"guard_step": guard_step.to_dict(), "steps": [s.to_dict() for s in steps]}

    def build_compile_options(self, override: dict[str, Any] | None = None) -> CompileOptions:
        meta = self.store.get_meta(self.current_session_id) or {}
        ov = override or {}
        return CompileOptions(
            task_name=str(ov.get("task_name") or meta.get("task_name") or "AutoTask"),
            task_label=str(ov.get("task_label") or meta.get("task_label") or "录制任务"),
            task_group=str(ov.get("task_group") or meta.get("task_group") or "daily"),
            image_subdir=str(ov.get("image_subdir") or ""),
            pipeline_format=str(ov.get("pipeline_format") or meta.get("pipeline_format") or self.config.pipeline_format),
            anti_lag_profile=str(ov.get("anti_lag_profile") or meta.get("anti_lag_profile") or self.config.anti_lag_profile),
            auto_retry=bool(ov.get("auto_retry", meta.get("auto_retry", True))),
            verify_last_step_gone=bool(ov.get("verify_last_step_gone", True)),
            include_combo_task=bool(ov.get("include_combo_task", True)),
        )


def create_server(app: StudioApp, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # 保持控制台清爽，仅在必要时打印错误
            pass

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            body = self.rfile.read(length)
            return json.loads(body.decode("utf-8"))

        def _send_json(self, obj: Any, status: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(self, data: bytes, content_type: str, cache: str = "no-store") -> None:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(data)

        def _serve_file(self, path: Path) -> None:
            if not path.exists() or not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            ctype, _ = mimetypes.guess_type(str(path))
            self._send_bytes(path.read_bytes(), ctype or "application/octet-stream")

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            try:
                if path == "/" or path == "/index.html":
                    self._serve_file(WEB_DIR / "index.html")
                elif path in ("/app.css", "/app.js"):
                    self._serve_file(WEB_DIR / path.lstrip("/"))
                elif path == "/api/status":
                    self._send_json(app.get_status())
                elif path == "/api/doctor":
                    self._send_json(run_doctor(app.config, app.runtime))
                elif path == "/api/trace":
                    sdir = app.store.session_dir(app.current_session_id)
                    tp = sdir / "last_trace.json"
                    if tp.exists():
                        self._send_json(json.loads(tp.read_text(encoding="utf-8")))
                    else:
                        self._send_json({"empty": True, "events": []})
                elif path == "/api/devices/adb":
                    self._send_json({"devices": app.runtime.discover_adb_devices()})
                elif path == "/api/devices/win32":
                    kw = (qs.get("q") or [""])[0]
                    self._send_json({"windows": app.runtime.discover_desktop_windows(kw)})
                elif path == "/api/frame":
                    snap = app.recorder.get_latest_frame()
                    if snap is None:
                        self.send_error(HTTPStatus.NO_CONTENT)
                        return
                    fmt = (qs.get("fmt") or ["jpeg"])[0]
                    if fmt == "png":
                        self._send_bytes(snap.png, "image/png")
                    else:
                        jpg = image_to_jpeg(png_to_image(snap.png), quality=78)
                        self._send_bytes(jpg, "image/jpeg")
                elif path == "/api/events":
                    self._handle_sse()
                elif path == "/api/pipeline/preview":
                    tasks = app.store.load_tasks(app.current_session_id)
                    steps = app.store.load_steps(app.current_session_id)
                    opt = app.build_compile_options(
                        {
                            "pipeline_format": (qs.get("format") or [None])[0],
                            "anti_lag_profile": (qs.get("profile") or [None])[0],
                        }
                    )
                    only_tid = (qs.get("task_id") or [None])[0]
                    self._send_json(compile_pipeline(steps, opt, tasks=tasks, only_task_id=only_tid))
                elif path.startswith("/api/session/file/"):
                    rel = path[len("/api/session/file/") :]
                    sid = (qs.get("sid") or [app.current_session_id])[0]
                    sdir = app.store.session_dir(sid).resolve()
                    target = (sdir / rel).resolve()
                    if not str(target).startswith(str(sdir)):
                        self.send_error(HTTPStatus.FORBIDDEN)
                        return
                    self._serve_file(target)
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json()

                if path == "/api/connect":
                    info = app.connect_device(body)
                    self._send_json({"ok": True, "controller": info})

                elif path == "/api/disconnect":
                    app.disconnect_device()
                    self._send_json({"ok": True})

                elif path == "/api/demo/control":
                    info = app.demo_controller.set_simulation(
                        simulate_lag=body.get("simulate_lag"),
                        popup_active=body.get("popup_active"),
                    )
                    if body.get("reset"):
                        info = app.demo_controller.reset_state(
                            simulate_lag=body.get("simulate_lag"),
                            inject_popup=bool(body.get("popup_active", False)),
                        )
                    app.recorder.capture_once()
                    self._send_json({"ok": True, "controller": info})

                elif path == "/api/action":
                    res = app.recorder.perform_and_record(
                        action_type=str(body.get("action_type", "Click")),
                        x=int(body.get("x", 0)),
                        y=int(body.get("y", 0)),
                        x2=int(body.get("x2", 0)),
                        y2=int(body.get("y2", 0)),
                        duration_ms=int(body.get("duration_ms", 0)),
                        keycode=int(body.get("keycode", 0)),
                        scroll_dx=int(body.get("scroll_dx", 0)),
                        scroll_dy=int(body.get("scroll_dy", 0)),
                    )
                    self._send_json(res)

                elif path == "/api/record/start":
                    res = app.start_recording(body)
                    self._send_json({"ok": True, **res})

                elif path == "/api/record/next_task":
                    res = app.recorder.mark_next_task(str(body.get("label") or ""))
                    self._send_json({"ok": True, **res})

                elif path == "/api/record/stop":
                    res = app.stop_recording_and_analyze()
                    self._send_json({"ok": True, **res})

                elif path == "/api/tasks/save":
                    t_arr = body.get("tasks") or []
                    tasks = [TaskSegment.from_dict(x) for x in t_arr if isinstance(x, dict)]
                    for i, t in enumerate(tasks, start=1):
                        t.order = i
                    app.store.save_tasks(app.current_session_id, tasks)
                    if "steps" in body:
                        s_arr = body.get("steps") or []
                        steps = [AnalyzedStep.from_dict(x) for x in s_arr if isinstance(x, dict)]
                        for i, s in enumerate(steps, start=1):
                            s.order = i
                        app.store.save_steps(app.current_session_id, steps)
                    self._send_json({"ok": True, "tasks": [t.to_dict() for t in tasks]})

                elif path == "/api/tasks/split_at":
                    res = app.split_task_at_step(str(body.get("step_id", "")), str(body.get("label", "")))
                    self._send_json({"ok": True, **res})

                elif path == "/api/tasks/merge_prev":
                    res = app.merge_task_with_prev(str(body.get("task_id", "")))
                    self._send_json({"ok": True, **res})

                elif path == "/api/tasks/autosplit":
                    res = app.autosplit_current_tasks()
                    self._send_json({"ok": True, **res})

                elif path == "/api/project/inspect":
                    info = inspect_target_project(str(body.get("target_dir") or ""))
                    pub = {k: v for k, v in info.items() if k != "existing_nodes"}
                    self._send_json({"ok": True, "project": pub})

                elif path == "/api/analyze/rerun":
                    res = app.reanalyze_current()
                    self._send_json({"ok": True, **res})

                elif path == "/api/analyze/vlm":
                    steps = app.store.load_steps(app.current_session_id)
                    sdir = app.store.session_dir(app.current_session_id)
                    steps, msg = app.analyzer.enhance_steps_with_vlm(sdir, steps)
                    app.store.save_steps(app.current_session_id, steps)
                    self._send_json({"ok": True, "message": msg, "steps": [s.to_dict() for s in steps]})

                elif path == "/api/session/select":
                    sid = str(body.get("session_id", ""))
                    if not app.store.get_meta(sid):
                        self._send_json({"error": "会话不存在"}, status=404)
                        return
                    app.current_session_id = sid
                    self._send_json({"ok": True, "status": app.get_status()})

                elif path == "/api/session/meta":
                    allowed = {
                        "task_name",
                        "task_label",
                        "task_group",
                        "anti_lag_profile",
                        "pipeline_format",
                        "auto_retry",
                    }
                    patch = {k: v for k, v in body.items() if k in allowed}
                    meta = app.store.update_meta(app.current_session_id, patch)
                    self._send_json({"ok": True, "session": meta})

                elif path == "/api/steps/save":
                    arr = body.get("steps") or []
                    steps = [AnalyzedStep.from_dict(x) for x in arr if isinstance(x, dict)]
                    for i, s in enumerate(steps, start=1):
                        s.order = i
                    app.store.save_steps(app.current_session_id, steps)
                    self._send_json({"ok": True, "steps": [s.to_dict() for s in steps]})

                elif path == "/api/steps/recrop":
                    step_id = str(body.get("step_id", ""))
                    box = body.get("box") or []
                    roi = body.get("roi")
                    steps = app.store.load_steps(app.current_session_id)
                    sdir = app.store.session_dir(app.current_session_id)
                    updated = None
                    for s in steps:
                        if s.step_id == step_id:
                            updated = app.analyzer.recrop_step_manual(sdir, s, box, roi)
                            break
                    if updated is None:
                        self._send_json({"error": f"找不到步骤: {step_id}"}, status=404)
                        return
                    app.store.save_steps(app.current_session_id, steps)
                    self._send_json({"ok": True, "step": updated.to_dict(), "steps": [s.to_dict() for s in steps]})

                elif path == "/api/steps/probe":
                    step_id = str(body.get("step_id", ""))
                    use_live = bool(body.get("use_live", True))
                    steps = app.store.load_steps(app.current_session_id)
                    sdir = app.store.session_dir(app.current_session_id)
                    target = next((s for s in steps if s.step_id == step_id), None)
                    if target is None:
                        self._send_json({"error": f"找不到步骤: {step_id}"}, status=404)
                        return
                    if use_live and app.recorder.controller and app.recorder.controller.is_connected():
                        snap = app.recorder.capture_once() or app.recorder.get_latest_frame()
                        if snap is None:
                            raise RuntimeError("无法获取实况画面")
                        screen_png = snap.png
                    else:
                        pp = sdir / target.pre_frame_file
                        if not pp.exists():
                            raise RuntimeError("未连接设备且找不到原截图")
                        screen_png = pp.read_bytes()
                    probe = app.analyzer.probe_step_on_image(sdir, target, screen_png)
                    self._send_json({"ok": True, "probe": probe})

                elif path == "/api/steps/green_mask":
                    step_id = str(body.get("step_id", ""))
                    enable = bool(body.get("enable", True))
                    tolerance = int(body.get("tolerance", 38))
                    steps = app.store.load_steps(app.current_session_id)
                    sdir = app.store.session_dir(app.current_session_id)
                    target = next((s for s in steps if s.step_id == step_id), None)
                    if target is None:
                        self._send_json({"error": f"找不到步骤: {step_id}"}, status=404)
                        return
                    res = app.analyzer.toggle_green_mask_for_step(sdir, target, enable=enable, tolerance=tolerance)
                    app.store.save_steps(app.current_session_id, steps)
                    self._send_json({"ok": True, **res, "steps": [s.to_dict() for s in steps]})

                elif path == "/api/steps/sample_color":
                    step_id = str(body.get("step_id", ""))
                    use_live = bool(body.get("use_live", False))
                    steps = app.store.load_steps(app.current_session_id)
                    sdir = app.store.session_dir(app.current_session_id)
                    target = next((s for s in steps if s.step_id == step_id), None)
                    if target is None:
                        self._send_json({"error": f"找不到步骤: {step_id}"}, status=404)
                        return
                    screen_png = None
                    if use_live and app.recorder.controller and app.recorder.controller.is_connected():
                        snap = app.recorder.capture_once() or app.recorder.get_latest_frame()
                        if snap:
                            screen_png = snap.png
                    res = app.analyzer.sample_color_for_step(sdir, target, screen_png=screen_png)
                    app.store.save_steps(app.current_session_id, steps)
                    self._send_json({"ok": True, **res, "steps": [s.to_dict() for s in steps]})

                elif path == "/api/steps/add_variant":
                    step_id = str(body.get("step_id", ""))
                    if not app.recorder.controller or not app.recorder.controller.is_connected():
                        raise RuntimeError("请先连接设备/游戏，并停留在要追加变体的游戏画面上")
                    snap = app.recorder.capture_once() or app.recorder.get_latest_frame()
                    if snap is None:
                        raise RuntimeError("无法获取当前实况画面")
                    steps = app.store.load_steps(app.current_session_id)
                    sdir = app.store.session_dir(app.current_session_id)
                    target = next((s for s in steps if s.step_id == step_id), None)
                    if target is None:
                        self._send_json({"error": f"找不到步骤: {step_id}"}, status=404)
                        return
                    res = app.analyzer.add_variant_from_live_screen(sdir, target, snap.png)
                    app.store.save_steps(app.current_session_id, steps)
                    self._send_json({"ok": True, **res, "steps": [s.to_dict() for s in steps]})

                elif path == "/api/verify/start":
                    if not app.recorder.controller or not app.recorder.controller.is_connected():
                        raise RuntimeError("请先连接设备/游戏窗口")
                    tasks = app.store.load_tasks(app.current_session_id)
                    steps = app.store.load_steps(app.current_session_id)
                    opt = app.build_compile_options(body)
                    sdir = app.store.session_dir(app.current_session_id)
                    res = app.verifier.start_run(
                        controller=app.recorder.controller,
                        session_dir=sdir,
                        steps=steps,
                        compile_options=opt,
                        tasks=tasks,
                        only_task_id=body.get("only_task_id") or None,
                        start_step_id=body.get("start_step_id") or None,
                        pause_capture_cb=app.recorder.pause_capture,
                        timeout_sec=float(body.get("timeout_sec", 180)),
                    )
                    self._send_json({"ok": True, **res})

                elif path == "/api/verify/stop":
                    app.verifier.stop_run()
                    self._send_json({"ok": True})

                elif path == "/api/takeover/click":
                    res = app.takeover_patch_click(int(body.get("x", 0)), int(body.get("y", 0)))
                    self._send_json({"ok": True, **res})

                elif path == "/api/export":
                    mode = str(body.get("mode", "maapcr"))
                    tasks = app.store.load_tasks(app.current_session_id)
                    steps = app.store.load_steps(app.current_session_id)
                    sdir = app.store.session_dir(app.current_session_id)
                    opt = app.build_compile_options(body)

                    if mode == "maapcr":
                        res = export_for_maapcr(
                            session_dir=sdir,
                            steps=steps,
                            options=opt,
                            tasks=tasks,
                            target_maapcr_dir=str(body.get("target_dir") or app.config.default_maapcr_dir),
                            register_interface=bool(body.get("register_interface", False)),
                            split_files=bool(body.get("split_files", False)),
                            run_official_verify=bool(body.get("run_official_verify", False)),
                        )
                    elif mode == "m9a":
                        res = export_for_m9a(
                            session_dir=sdir,
                            steps=steps,
                            options=opt,
                            tasks=tasks,
                            target_m9a_dir=str(body.get("target_dir") or ""),
                            register_interface=bool(body.get("register_interface", False)),
                        )
                    elif mode == "new_project":
                        res = export_new_game_project(
                            session_dir=sdir,
                            steps=steps,
                            options=opt,
                            config=app.config,
                            tasks=tasks,
                            project_name=str(body.get("project_name") or "MaaNewGame"),
                            target_parent_dir=str(body.get("target_dir") or ""),
                            window_title_regex=str(body.get("window_title_regex") or ".*"),
                            copy_ocr_models=bool(body.get("copy_ocr_models", True)),
                        )
                    else:
                        raise ValueError(f"不支持的导出模式: {mode}")
                    self._send_json({"ok": True, "result": res})

                elif path == "/api/config":
                    changed_runtime = False
                    for k in (
                        "maafw_dir",
                        "ocr_model_dir",
                        "default_maapcr_dir",
                        "default_m9a_dir",
                        "adb_path",
                        "anti_lag_profile",
                        "pipeline_format",
                        "vlm_api_base",
                        "vlm_api_key",
                        "vlm_model",
                    ):
                        if k in body and body[k] is not None:
                            if k == "vlm_api_key" and str(body[k]).strip() == "":
                                continue
                            old = getattr(app.config, k)
                            setattr(app.config, k, body[k])
                            if k in ("maafw_dir", "ocr_model_dir") and old != body[k]:
                                changed_runtime = True
                    save_config(app.config)
                    if changed_runtime:
                        app.runtime.close()
                        app.runtime = MaaRuntime(app.config.maafw_dir, app.config.ocr_model_dir)
                        app.analyzer.runtime = app.runtime
                        app.verifier.runtime = app.runtime
                    self._send_json({"ok": True, "status": app.get_status()})

                else:
                    self.send_error(HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)

        def _handle_sse(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            q = app.add_sse_client()
            try:
                hello = f"event: hello\ndata: {json.dumps({'ok': True})}\n\n".encode("utf-8")
                self.wfile.write(hello)
                self.wfile.flush()
                while True:
                    try:
                        ev_type, data = q.get(timeout=15.0)
                        chunk = f"event: {ev_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except Exception:
                pass
            finally:
                app.remove_sse_client(q)

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server
