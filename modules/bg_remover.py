"""
modules/bg_remover.py — 低記憶體去背與自動裁切縮放模組（專為 Render 512MB RAM 設計）。

不依賴 rembg / onnxruntime / torch / numpy：
  1. 智能透明偵測：若原圖本身已有透明通道，直接跳過去背，只做自動裁切置中。
  2. 模式 A（local）：純 Pillow + BFS 邊緣泛洪去背（只從四邊開始消除背景，
     保護角色內部嘅白色/黑色區域不被誤刪）+ 1px 邊緣羽化去白邊（defringe）。
  3. 模式 B（api）：呼叫 remove.bg API（讀取環境變數 REMOVE_BG_API_KEY），
     若未設定或配額不足（HTTP 402/429），優雅降級回 local 模式並回報通知。
  4. 模式 C（none）：原圖不去背，直接保持比例置中縮放。
"""

from __future__ import annotations

import gc
import logging
import math
import os
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

logger = logging.getLogger("sticker_bot.bg_remover")

REMOVE_BG_ENDPOINT = "https://api.remove.bg/v1.0/removebg"
DEFAULT_TOLERANCE = 32.0          # 歐氏 RGB 色彩距離門檻（應對 JPEG 壓縮雜訊）
FEATHER_BAND = 28.0               # 邊緣 1px 羽化過渡帶寬
MAX_WORK_DIM = 1024               # 去背前先縮至最多 1024px，確保 RAM < 8MB 且 BFS 極速
DEFAULT_PADDING_RATIO = 0.04      # 自動裁切後四邊留約 4% 邊距


class RemoveBgFallbackError(Exception):
    """remove.bg API 無法使用（未設 Key / 配額用盡 / 限流等），應降級處理。"""


@dataclass
class BgRemovalResult:
    """去背與縮放處理結果。"""

    path: Path
    skipped_already_transparent: bool = False
    used_mode: str = "local"
    fallback_notice: str | None = None


def has_remove_bg_api_key() -> bool:
    """檢查環境變數 REMOVE_BG_API_KEY 係咪已設定。"""
    return bool(os.getenv("REMOVE_BG_API_KEY", "").strip())


# ---------------------------------------------------------------------------
# 1. 智能透明通道偵測
# ---------------------------------------------------------------------------
def has_meaningful_alpha(img: Image.Image) -> bool:
    """
    偵測圖片係咪本身已經有意義嘅透明區域。
    若存在透明通道且至少 0.5% 像素（或邊緣已有透明像素）alpha < 250，回傳 True。
    """
    has_alpha = (
        img.mode in ("RGBA", "LA", "PA")
        or (img.mode == "P" and "transparency" in img.info)
    )
    if not has_alpha:
        return False

    rgba = img if img.mode == "RGBA" else img.convert("RGBA")
    try:
        alpha = rgba.getchannel("A")
        hist = alpha.histogram()
        total = rgba.width * rgba.height
        if total <= 0:
            return False
        transparent_pixels = sum(hist[:250])
        if transparent_pixels >= max(10, int(total * 0.005)):
            return True

        # 再檢查四角係咪已透明
        w, h = rgba.size
        corners = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
        if sum(1 for cx, cy in corners if alpha.getpixel((cx, cy)) < 250) >= 2:
            return True
        return False
    finally:
        if rgba is not img:
            rgba.close()


# ---------------------------------------------------------------------------
# 2. 模式 A：本地純色邊緣 BFS 泛洪去背 + 1px 羽化去白邊
# ---------------------------------------------------------------------------
def _color_dist_sq(r1: int, g1: int, b1: int, r2: int, g2: int, b2: int) -> int:
    dr = r1 - r2
    dg = g1 - g2
    db = b1 - b2
    return dr * dr + dg * dg + db * db


def _detect_corner_bg_color(
    raw: bytes, width: int, height: int, tolerance: float
) -> tuple[int, int, int]:
    """
    取樣四個角落（各 3×3 區塊中位數）與四邊樣本，找出最一致嘅背景主色。
    """
    patch = min(3, width, height)
    corner_origins = [
        (0, 0),
        (width - patch, 0),
        (0, height - patch),
        (width - patch, height - patch),
    ]
    corner_colors: list[tuple[int, int, int]] = []
    for ox, oy in corner_origins:
        rs, gs, bs = [], [], []
        for dy in range(patch):
            row_off = (oy + dy) * width
            for dx in range(patch):
                idx = (row_off + ox + dx) * 4
                rs.append(raw[idx])
                gs.append(raw[idx + 1])
                bs.append(raw[idx + 2])
        rs.sort()
        gs.sort()
        bs.sort()
        mid = len(rs) // 2
        corner_colors.append((rs[mid], gs[mid], bs[mid]))

    # 搵出最多角落相容嘅顏色群組
    cluster_tol_sq = int((tolerance * 1.3) ** 2)
    best_cluster: list[tuple[int, int, int]] = []
    for base in corner_colors:
        cluster = [
            c for c in corner_colors
            if _color_dist_sq(base[0], base[1], base[2], c[0], c[1], c[2]) <= cluster_tol_sq
        ]
        if len(cluster) > len(best_cluster):
            best_cluster = cluster

    if len(best_cluster) >= 2:
        n = len(best_cluster)
        return (
            round(sum(c[0] for c in best_cluster) / n),
            round(sum(c[1] for c in best_cluster) / n),
            round(sum(c[2] for c in best_cluster) / n),
        )

    # 若四角唔一致，補抽四邊像素取中位色
    border_r, border_g, border_b = [], [], []
    step_x = max(1, width // 16)
    step_y = max(1, height // 16)
    for x in range(0, width, step_x):
        for y in (0, height - 1):
            idx = (y * width + x) * 4
            border_r.append(raw[idx])
            border_g.append(raw[idx + 1])
            border_b.append(raw[idx + 2])
    for y in range(0, height, step_y):
        for x in (0, width - 1):
            idx = (y * width + x) * 4
            border_r.append(raw[idx])
            border_g.append(raw[idx + 1])
            border_b.append(raw[idx + 2])
    border_r.sort()
    border_g.sort()
    border_b.sort()
    mid = len(border_r) // 2
    return (border_r[mid], border_g[mid], border_b[mid])


def remove_bg_floodfill(
    img: Image.Image,
    tolerance: float = DEFAULT_TOLERANCE,
    feather_band: float = FEATHER_BAND,
    bg_color: tuple[int, int, int] | None = None,
) -> Image.Image:
    """
    本地邊緣 BFS 泛洪去背（零 AI 模型負擔）：
      • 先縮細超大圖至 ≤ 1024px 以節省 RAM 與加速 BFS
      • 從四條邊開始泛洪，只清除與邊緣連通且色差 ≤ tolerance 嘅背景像素
      • 角色內部嘅白色 / 黑色區域因唔同四邊連通，會完整保留
      • 對緊鄰背景嘅前景 1px 邊緣進行柔和羽化與去白邊（defringe）
    """
    work = img.convert("RGBA")
    if max(work.width, work.height) > MAX_WORK_DIM:
        work.thumbnail((MAX_WORK_DIM, MAX_WORK_DIM), Image.Resampling.LANCZOS)

    w, h = work.size
    total = w * h
    if total == 0:
        return work

    raw = work.tobytes()
    out = bytearray(raw)
    if bg_color is not None:
        br, bg, bb = int(bg_color[0]), int(bg_color[1]), int(bg_color[2])
    else:
        br, bg, bb = _detect_corner_bg_color(raw, w, h, tolerance)

    tol_sq = int(tolerance * tolerance)
    bg_mask = bytearray(total)  # 1 = 確認為外部背景
    visited = bytearray(total)
    queue: deque[int] = deque()

    def _try_seed(pos: int) -> None:
        if visited[pos]:
            return
        idx = pos * 4
        if _color_dist_sq(raw[idx], raw[idx + 1], raw[idx + 2], br, bg, bb) <= tol_sq:
            visited[pos] = 1
            bg_mask[pos] = 1
            queue.append(pos)

    # 將四條邊符合背景色容差嘅像素全部加入 BFS 起點
    for x in range(w):
        _try_seed(x)
        if h > 1:
            _try_seed((h - 1) * w + x)
    for y in range(1, h - 1):
        _try_seed(y * w)
        if w > 1:
            _try_seed(y * w + (w - 1))

    removed_count = 0
    while queue:
        pos = queue.popleft()
        removed_count += 1
        x = pos % w
        y = pos // w

        # 4-鄰域擴展
        if x > 0:
            npos = pos - 1
            if not visited[npos]:
                visited[npos] = 1
                idx = npos * 4
                if _color_dist_sq(raw[idx], raw[idx + 1], raw[idx + 2], br, bg, bb) <= tol_sq:
                    bg_mask[npos] = 1
                    queue.append(npos)
        if x + 1 < w:
            npos = pos + 1
            if not visited[npos]:
                visited[npos] = 1
                idx = npos * 4
                if _color_dist_sq(raw[idx], raw[idx + 1], raw[idx + 2], br, bg, bb) <= tol_sq:
                    bg_mask[npos] = 1
                    queue.append(npos)
        if y > 0:
            npos = pos - w
            if not visited[npos]:
                visited[npos] = 1
                idx = npos * 4
                if _color_dist_sq(raw[idx], raw[idx + 1], raw[idx + 2], br, bg, bb) <= tol_sq:
                    bg_mask[npos] = 1
                    queue.append(npos)
        if y + 1 < h:
            npos = pos + w
            if not visited[npos]:
                visited[npos] = 1
                idx = npos * 4
                if _color_dist_sq(raw[idx], raw[idx + 1], raw[idx + 2], br, bg, bb) <= tol_sq:
                    bg_mask[npos] = 1
                    queue.append(npos)

    # 安全保護：若幾乎成張圖都被當成背景（>98%），放棄去背避免變全透明
    if removed_count == 0 or removed_count >= int(total * 0.98):
        del raw, out, bg_mask, visited, queue
        return work

    # 清除背景像素 alpha，並記錄緊鄰背景嘅 1px 前景邊緣做羽化去白邊
    for pos in range(total):
        if bg_mask[pos]:
            out[pos * 4 + 3] = 0

    if feather_band > 0:
        feather_max = tolerance + feather_band
        feather_max_sq = feather_max * feather_max
        for y in range(h):
            row = y * w
            for x in range(w):
                pos = row + x
                if bg_mask[pos]:
                    continue
                # 檢查係咪 4-鄰域緊鄰已移除背景
                touches_bg = (
                    (x > 0 and bg_mask[pos - 1])
                    or (x + 1 < w and bg_mask[pos + 1])
                    or (y > 0 and bg_mask[pos - w])
                    or (y + 1 < h and bg_mask[pos + w])
                )
                if not touches_bg:
                    continue
                idx = pos * 4
                r, g, b, a = out[idx], out[idx + 1], out[idx + 2], out[idx + 3]
                d_sq = _color_dist_sq(r, g, b, br, bg, bb)
                if d_sq <= feather_max_sq:
                    dist = math.sqrt(d_sq)
                    t = max(0.0, min(1.0, (dist - tolerance) / feather_band))
                    new_a = int(round(a * t))
                    out[idx + 3] = new_a
                    # 輕微去色邊（消除白色/黑色 JPEG 殘留光暈）
                    if t > 0.15:
                        inv = 1.0 - t
                        denom = max(t, 0.35)
                        out[idx] = max(0, min(255, int(round((r - inv * br) / denom))))
                        out[idx + 1] = max(0, min(255, int(round((g - inv * bg) / denom))))
                        out[idx + 2] = max(0, min(255, int(round((b - inv * bb) / denom))))

    result = Image.frombytes("RGBA", (w, h), bytes(out))
    work.close()
    del work, raw, out, bg_mask, visited, queue
    return result


# ---------------------------------------------------------------------------
# 3. 模式 B：remove.bg 外部 AI API
# ---------------------------------------------------------------------------
def remove_bg_api(src: Path, timeout: float = 30.0) -> Image.Image:
    """
    呼叫 remove.bg API 去背（size=auto）。
    未設 REMOVE_BG_API_KEY、HTTP 402/429/403 或網絡異常時拋出 RemoveBgFallbackError。
    """
    api_key = os.getenv("REMOVE_BG_API_KEY", "").strip()
    if not api_key:
        raise RemoveBgFallbackError("伺服器未設定 REMOVE_BG_API_KEY")

    import io
    import httpx  # 懶載入

    try:
        with src.open("rb") as fh:
            resp = httpx.post(
                REMOVE_BG_ENDPOINT,
                headers={"X-Api-Key": api_key},
                data={"size": "auto"},
                files={"image_file": (src.name, fh, "application/octet-stream")},
                timeout=timeout,
            )
    except httpx.HTTPError as e:
        raise RemoveBgFallbackError(f"remove.bg 連線失敗：{e}") from e

    if resp.status_code == 200:
        buf = io.BytesIO(resp.content)
        try:
            with Image.open(buf) as im:
                result = im.convert("RGBA")
            return result
        finally:
            buf.close()
            del buf
    if resp.status_code == 402:
        raise RemoveBgFallbackError("remove.bg API 配額已用完（HTTP 402）")
    if resp.status_code == 429:
        raise RemoveBgFallbackError("remove.bg API 觸發速率限制（HTTP 429）")
    if resp.status_code == 403:
        raise RemoveBgFallbackError("remove.bg API Key 無效（HTTP 403）")

    raise RemoveBgFallbackError(f"remove.bg API 回傳 HTTP {resp.status_code}")


# ---------------------------------------------------------------------------
# 4. 自動裁切透明邊界 + 等比置中縮放（預留 ~4% 邊距）
# ---------------------------------------------------------------------------
def autocrop_and_fit(
    img: Image.Image,
    canvas_size: int,
    padding_ratio: float = DEFAULT_PADDING_RATIO,
    do_autocrop: bool = True,
) -> Image.Image:
    """
    自動裁切透明空邊（alpha > 8），再以 Lanczos 等比縮放並置中貼到
    canvas_size × canvas_size 透明畫布，四周預留約 4% 邊距。
    """
    rgba = img if img.mode == "RGBA" else img.convert("RGBA")
    cropped: Image.Image | None = None
    resized: Image.Image | None = None
    try:
        target = rgba
        if do_autocrop:
            # 忽略極低 alpha 雜點（<= 8）再取 bbox，避免白邊微粒撐大範圍
            alpha = rgba.getchannel("A")
            mask = alpha.point(lambda p: 255 if p > 8 else 0)
            bbox = mask.getbbox()
            alpha.close()
            mask.close()
            if bbox:
                cropped = rgba.crop(bbox)
                target = cropped

        margin = max(1, int(round(canvas_size * padding_ratio))) if padding_ratio > 0 else 0
        inner_max = max(1, canvas_size - 2 * margin)

        scale = min(inner_max / max(1, target.width), inner_max / max(1, target.height))
        new_w = max(1, min(inner_max, int(round(target.width * scale))))
        new_h = max(1, min(inner_max, int(round(target.height * scale))))

        resized = target.resize((new_w, new_h), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
        offset = ((canvas_size - new_w) // 2, (canvas_size - new_h) // 2)
        canvas.paste(resized, offset, resized)
        return canvas
    finally:
        if cropped is not None:
            cropped.close()
        if resized is not None:
            resized.close()
        if rgba is not img:
            rgba.close()


# ---------------------------------------------------------------------------
# 統一處理入口
# ---------------------------------------------------------------------------
def process_image_for_sticker(
    src: Path,
    dst: Path,
    canvas_size: int = 512,
    mode: str = "local",
    tolerance: float = DEFAULT_TOLERANCE,
    padding_ratio: float = DEFAULT_PADDING_RATIO,
) -> BgRemovalResult:
    """
    統一處理單張圖片（去背 → 自動裁切 → 置中縮放 → 儲存透明 PNG）：
      • mode="local"：智能透明偵測 + 本地邊緣 BFS 泛洪去背
      • mode="api"：智能透明偵測 + remove.bg API（遇 402/429/缺 Key 自動降級為 local）
      • mode="none"：原圖不去背，直接置中縮放（不留額外白邊裁切）
    """
    im_orig: Image.Image | None = None
    processed: Image.Image | None = None
    fitted: Image.Image | None = None
    fallback_notice: str | None = None
    used_mode = mode
    skipped_transparent = False

    try:
        with Image.open(src) as opened:
            opened.seek(0)
            already_transparent = has_meaningful_alpha(opened)
            im_orig = opened.convert("RGBA")

        if mode == "none":
            processed = im_orig
            im_orig = None
            fitted = autocrop_and_fit(
                processed,
                canvas_size=canvas_size,
                padding_ratio=0.0,
                do_autocrop=False,
            )
        elif already_transparent:
            skipped_transparent = True
            processed = im_orig
            im_orig = None
            fitted = autocrop_and_fit(
                processed,
                canvas_size=canvas_size,
                padding_ratio=padding_ratio,
                do_autocrop=True,
            )
        elif mode == "api":
            try:
                processed = remove_bg_api(src)
                im_orig.close()
                im_orig = None
            except RemoveBgFallbackError as e:
                logger.warning("remove.bg 降級至本地去背：%s", e)
                fallback_notice = f"⚠️ {e}，已自動切換為「⚡ 純色極速去背」。"
                used_mode = "local"
                processed = remove_bg_floodfill(im_orig, tolerance=tolerance)
                im_orig.close()
                im_orig = None
            fitted = autocrop_and_fit(
                processed,
                canvas_size=canvas_size,
                padding_ratio=padding_ratio,
                do_autocrop=True,
            )
        else:
            used_mode = "local"
            processed = remove_bg_floodfill(im_orig, tolerance=tolerance)
            im_orig.close()
            im_orig = None
            fitted = autocrop_and_fit(
                processed,
                canvas_size=canvas_size,
                padding_ratio=padding_ratio,
                do_autocrop=True,
            )

        fitted.save(dst, "PNG", optimize=True)
        return BgRemovalResult(
            path=dst,
            skipped_already_transparent=skipped_transparent,
            used_mode=used_mode,
            fallback_notice=fallback_notice,
        )
    finally:
        if im_orig is not None:
            im_orig.close()
        if processed is not None:
            processed.close()
        if fitted is not None:
            fitted.close()
        del im_orig, processed, fitted
        gc.collect()
