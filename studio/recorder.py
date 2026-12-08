"""双模式监管录制引擎：环形截屏缓冲 + 透传录制 + Windows 真实窗口外挂监听。

核心设计：
- 后台持续以指定 FPS 抓帧写入 RingBuffer，保证每次点击都能回溯拿到“点击按下前 80~150ms”的干净画面（Pre-Frame）；
- 操作发出后自动在后台检测画面稳定时机，记录“操作后稳定帧”（Post-Frame）与真实跳转耗时（transition_ms）；
- 同时支持「工作台画面透传点击/滑动」和「直接操作真实 PC/模拟器窗口（外挂鼠标监听）」。
"""

from __future__ import annotations

import collections
import ctypes
import json
import os
import threading
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable

from .image_ops import frame_diff_ratio
from .maa_bridge import BaseController


class _WinPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _WinRect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


@dataclass
class FrameSnapshot:
    ts: float
    png: bytes
    width: int
    height: int


@dataclass
class RawActionEvent:
    index: int
    action_type: str  # Click | LongPress | Swipe | ClickKey | Scroll
    x: int
    y: int
    x2: int = 0
    y2: int = 0
    duration_ms: int = 0
    keycode: int = 0
    scroll_dx: int = 0
    scroll_dy: int = 0
    timestamp: float = 0.0
    screen_w: int = 1280
    screen_h: int = 720
    pre_frame_file: str = ""
    post_frame_file: str = ""
    transition_ms: int = 0
    screen_changed: bool = True
    diff_ratio: float = 0.0
    source: str = "canvas"  # canvas | external_hook | takeover
    task_group_idx: int = 0
    task_group_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SupervisedRecorder:
    """管理实时画面流、环形缓冲与录制事件落盘。"""

    def __init__(
        self,
        ring_size: int = 24,
        capture_fps: int = 8,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ):
        self.ring_size = max(8, ring_size)
        self.capture_fps = max(2, min(20, capture_fps))
        self.on_event = on_event or (lambda _t, _d: None)

        self.controller: BaseController | None = None
        self.ring: collections.deque[FrameSnapshot] = collections.deque(maxlen=self.ring_size)
        self._ring_lock = threading.Lock()
        self._capture_stop = threading.Event()
        self._capture_thread: threading.Thread | None = None
        self._capture_paused = threading.Event()  # 试跑期间暂停后台抓帧避免争抢控制器

        # 录制会话状态
        self.recording = False
        self.session_dir: Path | None = None
        self.raw_events: list[RawActionEvent] = []
        self.current_task_group_idx = 0
        self.current_task_group_hint = ""
        self._rec_lock = threading.RLock()
        self._post_wait_token = 0

        # 外挂窗口监听（Windows 专用）
        self.external_monitor_enabled = False
        self.external_hwnd = 0
        self._hook_stop = threading.Event()
        self._hook_thread: threading.Thread | None = None

    def attach_controller(self, controller: BaseController) -> None:
        self.detach_controller()
        self.controller = controller
        self._capture_stop.clear()
        self._capture_paused.clear()
        self._capture_thread = threading.Thread(target=self._capture_loop, name="StudioCaptureLoop", daemon=True)
        self._capture_thread.start()
        # 立即抓取首帧，让 UI 秒开画面
        self.capture_once()

    def detach_controller(self) -> None:
        self.stop_external_monitor()
        self._capture_stop.set()
        if self._capture_thread and self._capture_thread.is_alive():
            self._capture_thread.join(timeout=1.5)
        self._capture_thread = None
        with self._ring_lock:
            self.ring.clear()
        if self.controller is not None:
            try:
                self.controller.disconnect()
            except Exception:
                pass
            self.controller = None

    def pause_capture(self, paused: bool) -> None:
        if paused:
            self._capture_paused.set()
        else:
            self._capture_paused.clear()

    def capture_once(self) -> FrameSnapshot | None:
        ctrl = self.controller
        if ctrl is None or not ctrl.is_connected():
            return None
        try:
            png, w, h = ctrl.screencap()
            snap = FrameSnapshot(ts=time.monotonic(), png=png, width=w, height=h)
            with self._ring_lock:
                self.ring.append(snap)
            return snap
        except Exception:
            return None

    def _capture_loop(self) -> None:
        interval = 1.0 / float(self.capture_fps)
        while not self._capture_stop.is_set():
            t0 = time.monotonic()
            if not self._capture_paused.is_set():
                self.capture_once()
            dt = time.monotonic() - t0
            sleep_s = max(0.03, interval - dt)
            self._capture_stop.wait(sleep_s)

    def get_latest_frame(self) -> FrameSnapshot | None:
        with self._ring_lock:
            if self.ring:
                return self.ring[-1]
        return self.capture_once()

    def get_pre_click_frame(self, lookback_sec: float = 0.14) -> FrameSnapshot | None:
        """从环形缓冲中回溯点击按下前 ~140ms 的干净画面，避开按钮按下变色/跳转瞬间。"""
        now = time.monotonic()
        target_ts = now - lookback_sec
        with self._ring_lock:
            if not self.ring:
                return None
            # 找最接近 target_ts 且早于等于 now 的帧
            candidates = [f for f in self.ring if f.ts <= target_ts]
            if candidates:
                return candidates[-1]
            return self.ring[0]

    def start_recording(self, session_dir: Path, external_hwnd: int = 0) -> None:
        with self._rec_lock:
            self.session_dir = session_dir
            (session_dir / "raw").mkdir(parents=True, exist_ok=True)
            self.raw_events = []
            self.recording = True
            self.current_task_group_idx = 0
            self.current_task_group_hint = ""
            self._post_wait_token += 1
        self.capture_once()
        if external_hwnd:
            self.start_external_monitor(external_hwnd)
        self.on_event("record_state", {"recording": True, "count": 0, "external_hwnd": external_hwnd, "task_group_idx": 0})

    def mark_next_task(self, label: str = "") -> dict[str, Any]:
        """录制过程中一键切分到下一个子任务（无需停止录制）。"""
        with self._rec_lock:
            if not self.recording:
                raise RuntimeError("当前未在录制状态")
            has_events_in_cur = any(e.task_group_idx == self.current_task_group_idx for e in self.raw_events)
            if has_events_in_cur:
                self.current_task_group_idx += 1
            self.current_task_group_hint = label.strip()
            info = {
                "task_group_idx": self.current_task_group_idx,
                "task_group_hint": self.current_task_group_hint,
                "task_number": self.current_task_group_idx + 1,
            }
        self.on_event("record_task_marked", info)
        return info

    def stop_recording(self) -> list[RawActionEvent]:
        self.stop_external_monitor()
        # 给最后一步的 post_frame 捕获留一点收尾时间
        time.sleep(0.35)
        with self._rec_lock:
            self.recording = False
            self._persist_raw_events()
            events = list(self.raw_events)
        self.on_event("record_state", {"recording": False, "count": len(events)})
        return events

    def _persist_raw_events(self) -> None:
        if not self.session_dir:
            return
        raw_path = self.session_dir / "raw" / "raw_events.json"
        raw_path.write_text(
            json.dumps([e.to_dict() for e in self.raw_events], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def perform_and_record(
        self,
        action_type: str,
        x: int = 0,
        y: int = 0,
        x2: int = 0,
        y2: int = 0,
        duration_ms: int = 0,
        keycode: int = 0,
        scroll_dx: int = 0,
        scroll_dy: int = 0,
        forward_to_device: bool = True,
        source: str = "canvas",
        pre_snapshot_override: FrameSnapshot | None = None,
    ) -> dict[str, Any]:
        """执行透传操作；如果处于录制模式，同步捕获 Pre-Frame 与异步 Post-Frame 稳定帧。"""
        ctrl = self.controller
        if ctrl is None or not ctrl.is_connected():
            raise RuntimeError("尚未连接任何设备或游戏窗口")

        # 关键：动作发出前先锁死 Pre-Click 干净帧！
        pre_snap = pre_snapshot_override or self.capture_once() or self.get_latest_frame()

        ok = True
        if forward_to_device:
            if action_type == "Click":
                ok = ctrl.click(x, y)
            elif action_type == "LongPress":
                ok = ctrl.long_press(x, y, duration_ms or 800)
            elif action_type == "Swipe":
                ok = ctrl.swipe(x, y, x2, y2, duration_ms or 350)
            elif action_type == "ClickKey":
                ok = ctrl.click_key(keycode)
            elif action_type == "Scroll":
                ok = ctrl.scroll(scroll_dx, scroll_dy)

        # 动作后立刻刷新一帧，让前端画面零延迟响应
        immediate_post = self.capture_once()

        recorded_dict: dict[str, Any] | None = None
        if self.recording and self.session_dir is not None and pre_snap is not None:
            with self._rec_lock:
                idx = len(self.raw_events) + 1
                raw_dir = self.session_dir / "raw"
                pre_rel = f"raw/step_{idx:03d}_pre.png"
                post_rel = f"raw/step_{idx:03d}_post.png"
                (self.session_dir / pre_rel).write_bytes(pre_snap.png)
                if immediate_post is not None:
                    (self.session_dir / post_rel).write_bytes(immediate_post.png)
                    diff = frame_diff_ratio(pre_snap.png, immediate_post.png)
                else:
                    (self.session_dir / post_rel).write_bytes(pre_snap.png)
                    diff = 0.0

                ev = RawActionEvent(
                    index=idx,
                    action_type=action_type,
                    x=int(x),
                    y=int(y),
                    x2=int(x2),
                    y2=int(y2),
                    duration_ms=int(duration_ms),
                    keycode=int(keycode),
                    scroll_dx=int(scroll_dx),
                    scroll_dy=int(scroll_dy),
                    timestamp=time.time(),
                    screen_w=pre_snap.width,
                    screen_h=pre_snap.height,
                    pre_frame_file=pre_rel,
                    post_frame_file=post_rel,
                    transition_ms=250,
                    screen_changed=diff > 0.012,
                    diff_ratio=round(diff, 4),
                    source=source,
                    task_group_idx=self.current_task_group_idx,
                    task_group_hint=self.current_task_group_hint,
                )
                self.raw_events.append(ev)
                self._post_wait_token += 1
                token = self._post_wait_token
                self._persist_raw_events()
                recorded_dict = ev.to_dict()

            self.on_event("raw_event_recorded", recorded_dict)

            # 后台观察后续 2.0 秒画面过渡，自动更新最稳定的 Post-Frame 与真实跳转耗时
            threading.Thread(
                target=self._settle_post_frame,
                args=(ev, pre_snap.png, token),
                daemon=True,
            ).start()

        return {"ok": ok, "recorded": recorded_dict}

    def _settle_post_frame(self, ev: RawActionEvent, pre_png: bytes, token: int) -> None:
        t0 = time.monotonic()
        last_png = pre_png
        stable_hits = 0
        best_png = None
        best_elapsed_ms = 250

        for _ in range(10):
            time.sleep(0.2)
            with self._rec_lock:
                if not self.recording or self._post_wait_token != token:
                    return
            snap = self.get_latest_frame()
            if snap is None:
                continue
            step_diff = frame_diff_ratio(last_png, snap.png)
            total_diff = frame_diff_ratio(pre_png, snap.png)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            best_png = snap.png
            last_png = snap.png
            if total_diff > 0.012:
                best_elapsed_ms = elapsed_ms
            if step_diff < 0.006:
                stable_hits += 1
                if stable_hits >= 2 and elapsed_ms >= 400:
                    break
            else:
                stable_hits = 0

        if best_png is not None and self.session_dir is not None:
            with self._rec_lock:
                if self._post_wait_token != token:
                    return
                (self.session_dir / ev.post_frame_file).write_bytes(best_png)
                diff = frame_diff_ratio(pre_png, best_png)
                ev.diff_ratio = round(diff, 4)
                ev.screen_changed = diff > 0.012
                ev.transition_ms = max(250, min(3000, best_elapsed_ms))
                self._persist_raw_events()

    # ------------------------------------------------------------------
    # Windows 外挂窗口监听模式（直接点游戏/模拟器真实窗口即可自动录制）
    # ------------------------------------------------------------------
    def start_external_monitor(self, hwnd: int) -> bool:
        if os.name != "nt" or not hwnd:
            return False
        self.stop_external_monitor()
        self.external_hwnd = int(hwnd)
        self.external_monitor_enabled = True
        self._hook_stop.clear()
        self._hook_thread = threading.Thread(
            target=self._external_monitor_loop,
            args=(int(hwnd),),
            name="StudioExternalWindowMonitor",
            daemon=True,
        )
        self._hook_thread.start()
        return True

    def stop_external_monitor(self) -> None:
        self.external_monitor_enabled = False
        self.external_hwnd = 0
        self._hook_stop.set()
        if self._hook_thread and self._hook_thread.is_alive():
            self._hook_thread.join(timeout=1.0)
        self._hook_thread = None

    def _external_monitor_loop(self, target_hwnd: int) -> None:
        user32 = ctypes.windll.user32
        VK_LBUTTON = 0x01
        GA_ROOT = 2

        was_down = False
        down_time = 0.0
        down_xy = (0, 0)
        down_pre_snap: FrameSnapshot | None = None

        def _is_target_foreground() -> bool:
            fg = user32.GetForegroundWindow()
            if not fg:
                return False
            if int(fg) == target_hwnd:
                return True
            root_fg = user32.GetAncestor(ctypes.c_void_p(fg), GA_ROOT)
            root_tgt = user32.GetAncestor(ctypes.c_void_p(target_hwnd), GA_ROOT)
            return bool(root_fg and root_tgt and int(root_fg) == int(root_tgt))

        def _cursor_to_scaled_xy() -> tuple[int, int] | None:
            pt = _WinPoint()
            if not user32.GetCursorPos(ctypes.byref(pt)):
                return None
            if not user32.ScreenToClient(ctypes.c_void_p(target_hwnd), ctypes.byref(pt)):
                return None
            rect = _WinRect()
            if not user32.GetClientRect(ctypes.c_void_p(target_hwnd), ctypes.byref(rect)):
                return None
            cw = rect.right - rect.left
            ch = rect.bottom - rect.top
            if cw <= 0 or ch <= 0 or not (0 <= pt.x < cw and 0 <= pt.y < ch):
                return None
            snap = self.get_latest_frame()
            sw = snap.width if snap else 1280
            sh = snap.height if snap else 720
            sx = int(round(pt.x * sw / cw))
            sy = int(round(pt.y * sh / ch))
            return max(0, min(sw - 1, sx)), max(0, min(sh - 1, sy))

        while not self._hook_stop.is_set():
            is_down = bool(user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)
            if is_down and not was_down:
                if self.recording and _is_target_foreground():
                    xy = _cursor_to_scaled_xy()
                    if xy is not None:
                        down_xy = xy
                        down_time = time.monotonic()
                        # 从环形缓冲回溯按下前 ~120ms 的干净画面
                        down_pre_snap = self.get_pre_click_frame(0.12)
                        was_down = True
            elif not is_down and was_down:
                was_down = False
                if self.recording:
                    up_xy = _cursor_to_scaled_xy() or down_xy
                    dur_ms = int((time.monotonic() - down_time) * 1000)
                    dist = ((up_xy[0] - down_xy[0]) ** 2 + (up_xy[1] - down_xy[1]) ** 2) ** 0.5
                    if dist >= 32:
                        self.perform_and_record(
                            "Swipe",
                            x=down_xy[0],
                            y=down_xy[1],
                            x2=up_xy[0],
                            y2=up_xy[1],
                            duration_ms=max(200, min(1500, dur_ms)),
                            forward_to_device=False,
                            source="external_hook",
                            pre_snapshot_override=down_pre_snap,
                        )
                    elif dur_ms >= 650:
                        self.perform_and_record(
                            "LongPress",
                            x=down_xy[0],
                            y=down_xy[1],
                            duration_ms=min(3000, dur_ms),
                            forward_to_device=False,
                            source="external_hook",
                            pre_snapshot_override=down_pre_snap,
                        )
                    else:
                        self.perform_and_record(
                            "Click",
                            x=down_xy[0],
                            y=down_xy[1],
                            forward_to_device=False,
                            source="external_hook",
                            pre_snapshot_override=down_pre_snap,
                        )
                down_pre_snap = None
            self._hook_stop.wait(0.015)
