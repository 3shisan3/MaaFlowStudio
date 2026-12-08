"""纯 Pillow 高速图像处理工具（零 OpenCV/NumPy 依赖）。

负责：
1. 帧差检测（画面是否静止、判断点击是否生效、合并卡顿连点）；
2. 自适应按钮边界探测（边缘能量投影 + 点击前后差分引导）；
3. 区域纹理质量评估（自动识别空白区避免误抠纯色块）；
4. 64-bit dHash 感知哈希（跨步骤自动去重复用相同图标素材）。
"""

from __future__ import annotations

import io
from typing import Iterable

from PIL import Image, ImageChops, ImageFilter, ImageStat


def png_to_image(png_bytes: bytes) -> Image.Image:
    return Image.open(io.BytesIO(png_bytes)).convert("RGB")


def image_to_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def image_to_jpeg(img: Image.Image, quality: int = 78) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def clamp_box(x1: int, y1: int, x2: int, y2: int, w: int, h: int) -> tuple[int, int, int, int]:
    cx1 = max(0, min(w - 2, int(x1)))
    cy1 = max(0, min(h - 2, int(y1)))
    cx2 = max(cx1 + 2, min(w, int(x2)))
    cy2 = max(cy1 + 2, min(h, int(y2)))
    return cx1, cy1, cx2, cy2


def expand_roi(box_xywh: list[int] | tuple[int, int, int, int], img_w: int, img_h: int, pad_x: int = 80, pad_y: int = 60) -> list[int]:
    x, y, bw, bh = [int(v) for v in box_xywh]
    x1, y1, x2, y2 = clamp_box(x - pad_x, y - pad_y, x + bw + pad_x, y + bh + pad_y, img_w, img_h)
    return [x1, y1, x2 - x1, y2 - y1]


def frame_diff_ratio(
    png_a: bytes | Image.Image,
    png_b: bytes | Image.Image,
    box_xyxy: tuple[int, int, int, int] | None = None,
) -> float:
    """计算两帧画面的归一化平均绝对差异 [0.0, 1.0]。"""
    img_a = png_a if isinstance(png_a, Image.Image) else png_to_image(png_a)
    img_b = png_b if isinstance(png_b, Image.Image) else png_to_image(png_b)
    if box_xyxy is not None:
        w, h = img_a.size
        cbox = clamp_box(*box_xyxy, w, h)
        img_a = img_a.crop(cbox)
        img_b = img_b.crop(cbox)
    ga = img_a.convert("L").resize((160, 90), Image.Resampling.BILINEAR)
    gb = img_b.convert("L").resize((160, 90), Image.Resampling.BILINEAR)
    diff = ImageChops.difference(ga, gb)
    mean_val = ImageStat.Stat(diff).mean[0]
    return float(mean_val / 255.0)


def changed_pixel_ratio(
    png_a: bytes | Image.Image,
    png_b: bytes | Image.Image,
    pixel_thresh: int = 16,
) -> float:
    """计算两帧之间发生显著亮度变化的像素占比 [0.0, 1.0]，在深色游戏界面下比均值差更灵敏。"""
    img_a = png_a if isinstance(png_a, Image.Image) else png_to_image(png_a)
    img_b = png_b if isinstance(png_b, Image.Image) else png_to_image(png_b)
    ga = img_a.convert("L").resize((160, 90), Image.Resampling.BILINEAR)
    gb = img_b.convert("L").resize((160, 90), Image.Resampling.BILINEAR)
    diff = ImageChops.difference(ga, gb)
    mask = diff.point(lambda v: 255 if v > pixel_thresh else 0)
    return float(ImageStat.Stat(mask).mean[0] / 255.0)


def local_texture_score(img: Image.Image, box_xyxy: tuple[int, int, int, int]) -> float:
    """评估裁剪框内的视觉特征丰富度（结合色彩方差与边缘强度），低分说明是纯色空白区。"""
    w, h = img.size
    crop = img.crop(clamp_box(*box_xyxy, w, h))
    gray = crop.convert("L")
    std_val = ImageStat.Stat(gray).stddev[0]
    edges = gray.filter(ImageFilter.FIND_EDGES)
    edge_mean = ImageStat.Stat(edges).mean[0]
    return float(std_val * 0.65 + edge_mean * 0.85)


def compute_dhash(img: Image.Image, hash_size: int = 8) -> str:
    """64-bit dHash，用于自动去重与复用完全相同或近似的图标模板。"""
    small = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.BILINEAR)
    pixels = list(small.getdata())
    bits = 0
    idx = 0
    for row in range(hash_size):
        row_start = row * (hash_size + 1)
        for col in range(hash_size):
            if pixels[row_start + col] > pixels[row_start + col + 1]:
                bits |= 1 << idx
            idx += 1
    return f"{bits:016x}"


def dhash_distance(hex_a: str, hex_b: str) -> int:
    try:
        return (int(hex_a, 16) ^ int(hex_b, 16)).bit_count()
    except Exception:
        return 64


def box_iou(a_xywh: list[int], b_xywh: list[int]) -> float:
    ax1, ay1, aw, ah = a_xywh
    bx1, by1, bw, bh = b_xywh
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx2, by2 = bx1 + bw, by1 + bh
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    union = aw * ah + bw * bh - inter
    return float(inter / union) if union > 0 else 0.0


def _edge_projection_box(img: Image.Image, cx: int, cy: int) -> tuple[int, int, int, int] | None:
    """利用局部梯度边缘投影，自动寻找围绕点击点 (cx, cy) 的按钮自然边框。"""
    w, h = img.size
    win_half_w, win_half_h = 135, 95
    wx1, wy1, wx2, wy2 = clamp_box(cx - win_half_w, cy - win_half_h, cx + win_half_w, cy + win_half_h, w, h)
    patch = img.crop((wx1, wy1, wx2, wy2)).convert("L").filter(ImageFilter.FIND_EDGES)
    pw, ph = patch.size
    if pw < 32 or ph < 32:
        return None

    lx = max(8, min(pw - 9, cx - wx1))
    ly = max(8, min(ph - 9, cy - wy1))
    pix = patch.load()

    # 仅在点击点邻域条带内统计垂直/水平边缘强度，避开远处无关 UI
    band_y1, band_y2 = max(0, ly - 32), min(ph, ly + 32)
    band_x1, band_x2 = max(0, lx - 44), min(pw, lx + 44)

    col_energy = [
        sum(pix[x, y] for y in range(band_y1, band_y2)) / max(1, band_y2 - band_y1)
        for x in range(pw)
    ]
    row_energy = [
        sum(pix[x, y] for x in range(band_x1, band_x2)) / max(1, band_x2 - band_x1)
        for y in range(ph)
    ]

    def _find_edge_outward(profile: list[float], center: int, direction: int, min_d: int, max_d: int) -> int:
        best_pos = center + direction * min(46, max_d)
        best_score = -1.0
        n = len(profile)
        avg = sum(profile) / max(1, n)
        thresh = max(24.0, avg * 1.45)
        for d in range(min_d, max_d + 1):
            p = center + direction * d
            if p < 1 or p >= n - 1:
                break
            val = profile[p]
            if val >= thresh and val > best_score:
                best_score = val
                best_pos = p
                # 找到明显强边框后再略微向前看几个像素取峰顶
                if val > thresh * 1.6 and d >= min_d + 8:
                    break
        return max(0, min(n - 1, best_pos))

    left = _find_edge_outward(col_energy, lx, -1, 18, min(115, lx))
    right = _find_edge_outward(col_energy, lx, +1, 18, min(115, pw - 1 - lx))
    top = _find_edge_outward(row_energy, ly, -1, 16, min(80, ly))
    bottom = _find_edge_outward(row_energy, ly, +1, 16, min(80, ph - 1 - ly))

    bx1, by1, bx2, by2 = clamp_box(wx1 + left - 4, wy1 + top - 4, wx1 + right + 5, wy1 + bottom + 5, w, h)
    bw, bh = bx2 - bx1, by2 - by1
    if 36 <= bw <= 240 and 30 <= bh <= 170:
        return (bx1, by1, bx2, by2)
    return None


def _diff_guided_box(pre_img: Image.Image, post_img: Image.Image | None, cx: int, cy: int) -> tuple[int, int, int, int] | None:
    """利用点击前后局部变化区域反推按钮边界（仅当点击点周围局部有清晰变化时生效）。"""
    if post_img is None:
        return None
    w, h = pre_img.size
    wx1, wy1, wx2, wy2 = clamp_box(cx - 120, cy - 90, cx + 120, cy + 90, w, h)
    p1 = pre_img.crop((wx1, wy1, wx2, wy2)).convert("L")
    p2 = post_img.crop((wx1, wy1, wx2, wy2)).convert("L")
    diff = ImageChops.difference(p1, p2)
    mask = diff.point(lambda v: 255 if v > 28 else 0)
    bbox = mask.getbbox()
    if not bbox:
        return None
    bx1, by1, bx2, by2 = wx1 + bbox[0], wy1 + bbox[1], wx1 + bbox[2], wy1 + bbox[3]
    bw, bh = bx2 - bx1, by2 - by1
    # 如果整个局部窗口全变了（页面跳转），则退回给边缘检测与其他候选框
    if bw > 220 and bh > 165:
        return None
    if bw < 32 or bh < 28:
        return None
    if not (bx1 - 15 <= cx <= bx2 + 15 and by1 - 15 <= cy <= by2 + 15):
        return None
    return clamp_box(bx1 - 4, by1 - 4, bx2 + 4, by2 + 4, w, h)


def generate_crop_candidates(
    pre_img: Image.Image,
    post_img: Image.Image | None,
    cx: int,
    cy: int,
) -> list[tuple[str, tuple[int, int, int, int]]]:
    """生成按优先级排序的智能抠图候选框列表，交由 MaaFramework 原生 TemplateMatch 闭环优选。"""
    w, h = pre_img.size
    candidates: list[tuple[str, tuple[int, int, int, int]]] = []

    edge_box = _edge_projection_box(pre_img, cx, cy)
    if edge_box is not None:
        candidates.append(("edge_auto", edge_box))

    diff_box = _diff_guided_box(pre_img, post_img, cx, cy)
    if diff_box is not None:
        candidates.append(("diff_guided", diff_box))

    # 多尺度自适应图标/按钮框兜底
    presets = [
        ("icon_compact", 84, 76),
        ("btn_medium", 128, 76),
        ("icon_square", 124, 114),
        ("btn_wide", 176, 72),
    ]
    for tag, bw, bh in presets:
        box = clamp_box(cx - bw // 2, cy - bh // 2, cx + bw // 2, cy + bh // 2, w, h)
        candidates.append((tag, box))

    # 去重近似框
    unique: list[tuple[str, tuple[int, int, int, int]]] = []
    for tag, box in candidates:
        xywh = [box[0], box[1], box[2] - box[0], box[3] - box[1]]
        if any(box_iou(xywh, [u[0], u[1], u[2] - u[0], u[3] - u[1]]) > 0.88 for _, u in unique):
            continue
        unique.append((tag, box))
    return unique


def apply_auto_green_mask(img: Image.Image, tolerance: int = 38) -> tuple[Image.Image, float]:
    """借鉴 Auto-Green-Background：从四角边缘泛洪识别并涂绿（RGB 0,255,0）外围背景像素。

    用于 MaaFramework TemplateMatch(green_mask=true)，完美保护圆形/异形图标不受动态主城背景干扰。
    返回 (涂绿后的新图, 被涂绿的像素占比)。
    """
    rgb = img.convert("RGB").copy()
    w, h = rgb.size
    if w < 12 or h < 12:
        return rgb, 0.0
    pix = rgb.load()

    # 从 4 个角点及四边外圈采样背景锚点颜色
    seeds: list[tuple[int, int]] = [
        (0, 0),
        (w - 1, 0),
        (0, h - 1),
        (w - 1, h - 1),
        (w // 2, 0),
        (w // 2, h - 1),
        (0, h // 2),
        (w - 1, h // 2),
    ]
    # 保护最中心核心区域（半径 22%），防止纯色按钮主体被误穿透
    core_x1, core_x2 = int(w * 0.28), int(w * 0.72)
    core_y1, core_y2 = int(h * 0.28), int(h * 0.72)

    visited = bytearray(w * h)
    masked = bytearray(w * h)
    tol_sq = tolerance * tolerance * 3

    def _color_close(c1: tuple[int, int, int], c2: tuple[int, int, int]) -> bool:
        dr = c1[0] - c2[0]
        dg = c1[1] - c2[1]
        db = c1[2] - c2[2]
        return (dr * dr + dg * dg + db * db) <= tol_sq

    # 先从 4 个角进行连通域泛洪（只吃与角背景色相近且不在中心保护区的像素）
    for sx, sy in seeds[:4]:
        ref_col = pix[sx, sy]
        stack = [(sx, sy)]
        while stack:
            x, y = stack.pop()
            idx = y * w + x
            if visited[idx]:
                continue
            if core_x1 <= x <= core_x2 and core_y1 <= y <= core_y2:
                continue
            cur = pix[x, y]
            if not _color_close(cur, ref_col):
                continue
            visited[idx] = 1
            masked[idx] = 1
            if x > 0 and not visited[idx - 1]:
                stack.append((x - 1, y))
            if x + 1 < w and not visited[idx + 1]:
                stack.append((x + 1, y))
            if y > 0 and not visited[idx - w]:
                stack.append((x, y - 1))
            if y + 1 < h and not visited[idx + w]:
                stack.append((x, y + 1))

    masked_cnt = sum(masked)
    total = w * h
    ratio = masked_cnt / float(total)

    # 如果四周色差小导致角泛洪没吃掉多少背景，则默认把四角极边缘圆角外侧（切角 12%）涂绿保护圆角按钮
    if ratio < 0.03:
        rx, ry = max(4, int(w * 0.14)), max(4, int(h * 0.14))
        for y in range(h):
            for x in range(w):
                dx = rx - x if x < rx else (x - (w - 1 - rx) if x >= w - rx else 0)
                dy = ry - y if y < ry else (y - (h - 1 - ry) if y >= h - ry else 0)
                if dx > 0 and dy > 0 and (dx * dx) / float(rx * rx) + (dy * dy) / float(ry * ry) > 1.0:
                    masked[y * w + x] = 1
        masked_cnt = sum(masked)
        ratio = masked_cnt / float(total)

    # 安全阀：如果涂绿超过 68%，说明前景与角同色，放弃涂绿回退原图
    if ratio > 0.68:
        return rgb, 0.0

    for y in range(h):
        row_off = y * w
        for x in range(w):
            if masked[row_off + x]:
                pix[x, y] = (0, 255, 0)
    return rgb, round(ratio, 3)


def sample_dominant_color_range(
    img: Image.Image,
    box_xywh: list[int],
    margin: int = 26,
) -> tuple[list[int], list[int], int]:
    """借鉴 MFAToolsPlus：从按钮核心区域自动采样稳健 RGB 颜色上下界与像素数（供 ColorMatch 使用）。"""
    w, h = img.size
    x, y, bw, bh = [int(v) for v in box_xywh]
    # 取内部 60% 核心区避开边框反色
    ix1, iy1, ix2, iy2 = clamp_box(
        x + int(bw * 0.2),
        y + int(bh * 0.2),
        x + int(bw * 0.8),
        y + int(bh * 0.8),
        w,
        h,
    )
    patch = img.crop((ix1, iy1, ix2, iy2)).convert("RGB")
    stat = ImageStat.Stat(patch)
    r_m, g_m, b_m = [int(round(v)) for v in stat.mean[:3]]
    r_s, g_s, b_s = [int(round(v)) for v in stat.stddev[:3]]

    pad_r = max(margin, min(55, int(r_s * 1.4)))
    pad_g = max(margin, min(55, int(g_s * 1.4)))
    pad_b = max(margin, min(55, int(b_s * 1.4)))

    lower = [max(0, r_m - pad_r), max(0, g_m - pad_g), max(0, b_m - pad_b)]
    upper = [min(255, r_m + pad_r), min(255, g_m + pad_g), min(255, b_m + pad_b)]

    # 统计实际落入区间的像素数并取 45% 作为稳健阈值
    pix = list(patch.getdata())
    hits = sum(
        1
        for r, g, b in pix
        if lower[0] <= r <= upper[0] and lower[1] <= g <= upper[1] and lower[2] <= b <= upper[2]
    )
    count = max(25, int(hits * 0.45))
    return lower, upper, count
