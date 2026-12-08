"""内置离线游戏演示靶场（1280x720，含真实 UI 文字按钮、纯图标按钮、模拟网络卡顿丢包与偶发弹窗）。

让用户无需打开真实游戏即可在 30 秒内完整体验：
  录制手操 -> 自动区分 OCR/图标抠图 -> 卡顿手动连点去重 -> 模拟网络丢包自动复点 -> 偶发弹窗接管补录 -> 一键导出！
"""

from __future__ import annotations

import io
import os
import threading
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .maa_bridge import BaseController


def _load_cn_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
    ]
    for p in candidates:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


class DemoGameController(BaseController):
    """内置 4 场景仿真手游控制器，支持开启「模拟网络卡顿」和「注入偶发弹窗」。"""

    controller_type = "demo"

    def __init__(self):
        self.width = 1280
        self.height = 720
        self.connected = False
        self.scene = "home"  # home -> quests -> reward_dialog -> done
        self.popup_active = False
        self.simulate_lag = False  # 开启后，第一次点击某按钮会吞掉点击（模拟网络卡顿需要复点）
        self.lag_swallowed_scenes: set[str] = set()
        self.click_log: list[dict[str, Any]] = []
        self._lock = threading.RLock()
        self._tick = 0

        # 按钮热区定义 (x1, y1, x2, y2)
        self.hotspots: dict[str, dict[str, tuple[int, int, int, int]]] = {
            "home": {
                # 纯图标宝箱按钮（无文字 -> 自动触发智能抠图 TemplateMatch！）
                "quest_icon": (970, 520, 1130, 650),
                # 文字按钮（日常任务 -> 自动触发 OCR！）
                "quest_text": (720, 540, 920, 630),
            },
            "quests": {
                "claim_all": (920, 595, 1170, 675),
                "back_home": (40, 30, 170, 95),
            },
            "reward_dialog": {
                "confirm": (515, 485, 765, 560),
            },
            "done": {
                "restart": (500, 470, 780, 550),
            },
        }
        self.popup_close_box = (525, 475, 755, 545)

    def connect(self) -> dict[str, Any]:
        with self._lock:
            self.connected = True
            self.scene = "home"
            self.popup_active = False
            self.lag_swallowed_scenes.clear()
            return self.get_info()

    def disconnect(self) -> None:
        with self._lock:
            self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    def reset_state(self, simulate_lag: bool | None = None, inject_popup: bool = False) -> dict[str, Any]:
        with self._lock:
            self.scene = "home"
            self.popup_active = inject_popup
            self.lag_swallowed_scenes.clear()
            if simulate_lag is not None:
                self.simulate_lag = bool(simulate_lag)
            return self.get_info()

    def set_simulation(self, simulate_lag: bool | None = None, popup_active: bool | None = None) -> dict[str, Any]:
        with self._lock:
            if simulate_lag is not None:
                self.simulate_lag = bool(simulate_lag)
                self.lag_swallowed_scenes.clear()
            if popup_active is not None:
                self.popup_active = bool(popup_active)
            return self.get_info()

    def get_info(self) -> dict[str, Any]:
        return {
            "type": "demo",
            "connected": self.connected,
            "name": "内置演示游戏靶场 (1280x720)",
            "scene": self.scene,
            "popup_active": self.popup_active,
            "simulate_lag": self.simulate_lag,
            "width": self.width,
            "height": self.height,
        }

    def _hit(self, x: int, y: int, box: tuple[int, int, int, int]) -> bool:
        return box[0] <= x <= box[2] and box[1] <= y <= box[3]

    def click(self, x: int, y: int) -> bool:
        with self._lock:
            if not self.connected:
                return False
            self.click_log.append({"t": time.time(), "x": x, "y": y, "scene": self.scene, "popup": self.popup_active})

            if self.popup_active:
                if self._hit(x, y, self.popup_close_box):
                    self.popup_active = False
                return True

            # 模拟网络卡顿：每个场景第一次点击按钮时吞掉一次点击，测试自动复点！
            if self.simulate_lag and self.scene in ("home", "quests", "reward_dialog"):
                if self.scene not in self.lag_swallowed_scenes:
                    hs = self.hotspots.get(self.scene, {})
                    if any(self._hit(x, y, b) for b in hs.values()):
                        self.lag_swallowed_scenes.add(self.scene)
                        return True

            if self.scene == "home":
                if self._hit(x, y, self.hotspots["home"]["quest_icon"]) or self._hit(
                    x, y, self.hotspots["home"]["quest_text"]
                ):
                    self.scene = "quests"
            elif self.scene == "quests":
                if self._hit(x, y, self.hotspots["quests"]["claim_all"]):
                    self.scene = "reward_dialog"
                elif self._hit(x, y, self.hotspots["quests"]["back_home"]):
                    self.scene = "home"
            elif self.scene == "reward_dialog":
                if self._hit(x, y, self.hotspots["reward_dialog"]["confirm"]):
                    self.scene = "done"
            elif self.scene == "done":
                if self._hit(x, y, self.hotspots["done"]["restart"]):
                    self.scene = "home"
                    self.lag_swallowed_scenes.clear()
            return True

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 350) -> bool:
        return self.connected

    def screencap(self) -> tuple[bytes, int, int]:
        with self._lock:
            self._tick += 1
            img = self._render_scene()
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue(), self.width, self.height

    def _render_scene(self) -> Image.Image:
        img = Image.new("RGB", (self.width, self.height), (20, 26, 44))
        dr = ImageDraw.Draw(img)

        f_title = _load_cn_font(34)
        f_btn = _load_cn_font(28)
        f_sub = _load_cn_font(20)
        f_small = _load_cn_font(16)

        # 顶部状态栏（含动态数字，用于测试 OCR 过滤器跳过体力数字）
        dr.rectangle([0, 0, 1280, 68], fill=(15, 20, 34))
        dr.line([0, 68, 1280, 68], fill=(55, 74, 118), width=2)
        dr.text((32, 16), "演示手游 · 异界冒险", fill=(232, 240, 255), font=f_title)
        dr.rounded_rectangle([850, 16, 1045, 52], radius=16, fill=(32, 46, 74), outline=(88, 120, 180))
        dr.text((875, 22), "体力 148/160", fill=(150, 228, 255), font=f_sub)
        dr.rounded_rectangle([1065, 16, 1245, 52], radius=16, fill=(32, 46, 74), outline=(224, 178, 70))
        dr.text((1092, 22), "宝石 24500", fill=(255, 220, 120), font=f_sub)

        if self.scene == "home":
            # 背景装饰卡片
            dr.rounded_rectangle([60, 110, 630, 650], radius=24, fill=(30, 42, 70), outline=(74, 98, 150), width=2)
            dr.ellipse([185, 185, 495, 495], fill=(56, 86, 145), outline=(120, 170, 245), width=4)
            dr.text((225, 320), "主城看板界面", fill=(235, 244, 255), font=f_title)
            dr.text((155, 540), "提示：可点文字按钮「日常任务」或右侧纯图标宝箱", fill=(165, 188, 225), font=f_sub)

            # 右上功能区
            dr.rounded_rectangle([700, 120, 1210, 460], radius=22, fill=(28, 39, 64), outline=(65, 88, 136), width=2)
            dr.text((740, 155), "今日推荐活动", fill=(245, 214, 122), font=f_title)
            dr.rounded_rectangle([740, 225, 1170, 320], radius=14, fill=(44, 62, 102))
            dr.text((770, 255), "双倍掉落庆典进行中（模拟背景）", fill=(220, 232, 255), font=f_sub)
            dr.rounded_rectangle([740, 345, 1170, 430], radius=14, fill=(44, 62, 102))
            dr.text((770, 372), "点击下方按钮进入任务领取流程", fill=(180, 204, 242), font=f_sub)

            # 文字按钮：日常任务（OCR 自动识别）
            bx1, by1, bx2, by2 = self.hotspots["home"]["quest_text"]
            dr.rounded_rectangle([bx1, by1, bx2, by2], radius=16, fill=(52, 132, 235), outline=(170, 215, 255), width=3)
            dr.text((bx1 + 42, by1 + 26), "日常任务", fill=(255, 255, 255), font=f_btn)

            # 纯图标宝箱按钮（无文字 -> 自动智能抠图 TemplateMatch）
            ix1, iy1, ix2, iy2 = self.hotspots["home"]["quest_icon"]
            dr.rounded_rectangle([ix1, iy1, ix2, iy2], radius=20, fill=(224, 146, 36), outline=(255, 235, 165), width=4)
            # 画一个高辨识度的宝箱图案
            dr.rounded_rectangle([ix1 + 32, iy1 + 36, ix2 - 32, iy2 - 26], radius=10, fill=(138, 66, 22), outline=(255, 214, 102), width=4)
            dr.rectangle([ix1 + 32, iy1 + 60, ix2 - 32, iy1 + 74], fill=(255, 206, 78))
            dr.ellipse([ix1 + 68, iy1 + 54, ix1 + 92, iy1 + 80], fill=(255, 245, 190), outline=(145, 86, 18), width=3)
            # 红点角标
            dr.ellipse([ix2 - 26, iy1 - 8, ix2 + 8, iy1 + 26], fill=(235, 58, 64), outline=(255, 255, 255), width=3)

        elif self.scene == "quests":
            # 返回按钮
            rx1, ry1, rx2, ry2 = self.hotspots["quests"]["back_home"]
            dr.rounded_rectangle([rx1, ry1 + 55, rx2, ry2 + 55], radius=12, fill=(58, 74, 110), outline=(130, 156, 205), width=2)
            dr.text((rx1 + 34, ry1 + 70), "返回", fill=(240, 245, 255), font=f_btn)

            dr.text((220, 96), "每日任务清单", fill=(240, 245, 255), font=f_title)
            items = [
                ("登录游戏", "已完成", "体力 x50"),
                ("完成 3 次主线关卡", "已完成", "宝石 x100"),
                ("公会点赞 1 次", "已完成", "玛那 x50000"),
            ]
            for idx, (t, st, rw) in enumerate(items):
                y0 = 175 + idx * 125
                dr.rounded_rectangle([120, y0, 1160, y0 + 102], radius=16, fill=(32, 46, 76), outline=(82, 112, 168), width=2)
                dr.text((160, y0 + 30), t, fill=(240, 245, 255), font=f_btn)
                dr.text((580, y0 + 34), rw, fill=(255, 218, 118), font=f_sub)
                dr.rounded_rectangle([940, y0 + 24, 1120, y0 + 78], radius=12, fill=(46, 148, 98))
                dr.text((985, y0 + 36), st, fill=(255, 255, 255), font=f_sub)

            # 领取全部按钮
            cx1, cy1, cx2, cy2 = self.hotspots["quests"]["claim_all"]
            dr.rounded_rectangle([cx1, cy1, cx2, cy2], radius=18, fill=(242, 164, 38), outline=(255, 240, 185), width=3)
            dr.text((cx1 + 66, cy1 + 22), "领取全部", fill=(32, 22, 10), font=f_btn)

        elif self.scene == "reward_dialog":
            # 底层暗化 + 中央奖励弹窗
            dr.rectangle([0, 68, 1280, 720], fill=(14, 19, 32))
            dr.rounded_rectangle([320, 155, 960, 595], radius=24, fill=(32, 45, 78), outline=(250, 200, 88), width=4)
            dr.text((525, 195), "获得任务奖励", fill=(255, 226, 128), font=f_title)
            for i, label in enumerate(["体力 x50", "宝石 x100", "玛那 50k"]):
                x0 = 390 + i * 180
                dr.rounded_rectangle([x0, 285, x0 + 140, 420], radius=16, fill=(48, 66, 110), outline=(140, 175, 235), width=2)
                dr.text((x0 + 24, 340), label, fill=(245, 248, 255), font=f_sub)

            fx1, fy1, fx2, fy2 = self.hotspots["reward_dialog"]["confirm"]
            dr.rounded_rectangle([fx1, fy1, fx2, fy2], radius=16, fill=(48, 166, 240), outline=(185, 232, 255), width=3)
            dr.text((fx1 + 94, fy1 + 20), "确认", fill=(255, 255, 255), font=f_btn)

        elif self.scene == "done":
            dr.rounded_rectangle([260, 170, 1020, 585], radius=24, fill=(26, 48, 56), outline=(80, 218, 158), width=4)
            dr.text((435, 235), "今日日常奖励已全部领完", fill=(138, 248, 196), font=f_title)
            dr.text((455, 315), "所有录制步骤均已到达终点状态", fill=(205, 235, 222), font=f_sub)
            bx1, by1, bx2, by2 = self.hotspots["done"]["restart"]
            dr.rounded_rectangle([bx1, by1, bx2, by2], radius=16, fill=(70, 118, 212), outline=(170, 204, 255), width=3)
            dr.text((bx1 + 68, by1 + 22), "返回主页", fill=(255, 255, 255), font=f_btn)

        # 偶发弹窗覆盖层（测试接管补录 [JumpBack] 分支）
        if self.popup_active:
            dr.rounded_rectangle([350, 180, 930, 575], radius=22, fill=(58, 28, 42), outline=(255, 110, 130), width=4)
            dr.text((485, 225), "限时礼包惊喜弹窗", fill=(255, 205, 210), font=f_title)
            dr.text((435, 320), "（模拟偶发异常弹窗，用于测试接管补录）", fill=(240, 190, 200), font=f_sub)
            px1, py1, px2, py2 = self.popup_close_box
            dr.rounded_rectangle([px1, py1, px2, py2], radius=14, fill=(224, 72, 92), outline=(255, 200, 210), width=3)
            dr.text((px1 + 54, py1 + 18), "关闭弹窗", fill=(255, 255, 255), font=f_btn)

        # 底部状态水印
        if self.simulate_lag:
            dr.rounded_rectangle([20, 676, 420, 708], radius=8, fill=(140, 74, 20))
            dr.text((34, 682), "已开启模拟弱网：首次点击将吞包以测试自动复点", fill=(255, 238, 195), font=f_small)

        return img
