"""
modules/sheet_splitter.py — 智慧合集貼圖自動偵測與切割模組（Render 512MB RAM 安全）。

純粹使用 numpy + Pillow（不安裝 OpenCV），支援：
  1. 背景自動偵測：支援透明底、純白 (#FFFFFF)、純黑 (#000000) 或任何純色實底
  2. 投影法（Row/Column Whitespace Projection）自動切格：
     • 計算前景遮罩（RGB 歐氏距離 > 25）的水平與垂直投影
     • 內建浮動元素合併邏輯（如角色頭頂嘅「OK」「???」「ZZZ」、音符或飄浮點點），
       不會被誤切走成獨立雜訊
  3. 逐格邊緣 BFS 泛洪去背（保護眼睛、衫、膠囊等封閉白色內部區域）+ 自動裁切縮放
"""

from __future__ import annotations

import gc
import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

from modules import bg_remover

logger = logging.getLogger("sticker_bot.sheet_splitter")

MAX_ANALYSIS_DIM = 2400
DEFAULT_FG_THRESHOLD = 25
DEFAULT_MIN_CELL_SIZE = 24
DEFAULT_CELL_TOLERANCE = 28.0
DEFAULT_CELL_PADDING = 0.05


@dataclass
class CellBox:
    """單張切割格位喺原圖上嘅座標範圍。"""

    x0: int
    y0: int
    x1: int
    y1: int
    row: int = 0
    col: int = 0

    @property
    def width(self) -> int:
        return max(0, self.x1 - self.x0)

    @property
    def height(self) -> int:
        return max(0, self.y1 - self.y0)


@dataclass
class SheetDetectionResult:
    """合集圖偵測結果。"""

    width: int
    height: int
    bg_color: tuple[int, int, int] | None
    transparent_bg: bool
    boxes: list[CellBox]
    rows: int
    cols: int
    is_grid: bool


# ---------------------------------------------------------------------------
# 背景色偵測
# ---------------------------------------------------------------------------
def _sample_border_strip(arr: np.ndarray, strip: int = 2) -> np.ndarray:
    """抽出圖片四條邊 2px 範圍像素（形狀為 N×C）。"""
    h, w = arr.shape[:2]
    s_y = min(strip, max(1, h // 2))
    s_x = min(strip, max(1, w // 2))
    parts = [
        arr[:s_y, :, :].reshape(-1, arr.shape[2]),
        arr[h - s_y :, :, :].reshape(-1, arr.shape[2]),
        arr[:, :s_x, :].reshape(-1, arr.shape[2]),
        arr[:, w - s_x :, :].reshape(-1, arr.shape[2]),
    ]
    return np.concatenate(parts, axis=0)


def detect_background_color(img: Image.Image) -> tuple[tuple[int, int, int] | None, bool, float]:
    """
    偵測圖片係咪透明底或純色底，回傳：
      (bg_rgb_or_None, transparent_bg, border_uniformity)
    """
    if bg_remover.has_meaningful_alpha(img):
        rgba = img if img.mode == "RGBA" else img.convert("RGBA")
        try:
            alpha = np.asarray(rgba.getchannel("A"))
            border_a = _sample_border_strip(alpha[:, :, None], strip=2).reshape(-1)
            transparent_ratio = float(np.mean(border_a < 16))
            del alpha, border_a
            if transparent_ratio >= 0.60:
                return None, True, 1.0
        finally:
            if rgba is not img:
                rgba.close()

    rgb_img = img if img.mode == "RGB" else img.convert("RGB")
    try:
        arr = np.asarray(rgb_img, dtype=np.uint8)
        border = _sample_border_strip(arr, strip=2).astype(np.int32)
        med = np.median(border, axis=0)
        bg_rgb = (int(round(med[0])), int(round(med[1])), int(round(med[2])))
        diff = border - np.array(bg_rgb, dtype=np.int32)
        dist_sq = np.sum(diff * diff, axis=1)
        uniformity = float(np.mean(dist_sq <= 30 * 30))
        del arr, border, diff, dist_sq
        return bg_rgb, False, uniformity
    finally:
        if rgb_img is not img:
            rgb_img.close()


# ---------------------------------------------------------------------------
# 一維投影區間提取與浮動元素合併
# ---------------------------------------------------------------------------
def _find_active_runs(active_mask: np.ndarray) -> list[tuple[int, int]]:
    """將一維布林陣列連續 True 區間轉成 [(start, end), ...]。"""
    if active_mask.size == 0:
        return []
    padded = np.concatenate(([False], active_mask, [False]))
    changes = np.flatnonzero(padded[1:] != padded[:-1])
    runs: list[tuple[int, int]] = []
    for i in range(0, len(changes), 2):
        runs.append((int(changes[i]), int(changes[i + 1])))
    return runs


def _merge_floating_bands(
    bands: list[tuple[int, int]],
    typical_size: float,
    min_size: int,
    extra_small_flags: list[bool] | None = None,
) -> list[tuple[int, int]]:
    """
    將頭頂/側邊嘅細小浮動符號（如「OK」「???」「ZZZ」、音符或裝飾點點）
    併入距離最近嘅相鄰主體區間，避免被拆開或當雜訊丟棄。
    """
    if len(bands) <= 1 or typical_size <= 0:
        return bands

    working = list(bands)
    flags = list(extra_small_flags) if extra_small_flags is not None else [False] * len(working)
    max_gap = max(18, int(round(0.45 * typical_size)))
    max_merged = max(min_size * 2, int(round(1.65 * typical_size)))
    small_thresh = 0.45 * typical_size

    changed = True
    while changed and len(working) > 1:
        changed = False
        for i, (a0, a1) in enumerate(working):
            size = a1 - a0
            if size >= small_thresh and not flags[i]:
                continue

            candidates: list[tuple[int, int]] = []  # (gap, neighbor_idx)
            if i > 0:
                gap_prev = a0 - working[i - 1][1]
                candidates.append((gap_prev, i - 1))
            if i + 1 < len(working):
                gap_next = working[i + 1][0] - a1
                candidates.append((gap_next, i + 1))

            candidates.sort(key=lambda item: item[0])
            for gap, nb_idx in candidates:
                if gap > max_gap:
                    continue
                b0, b1 = working[nb_idx]
                m0, m1 = min(a0, b0), max(a1, b1)
                if (m1 - m0) <= max_merged:
                    if nb_idx < i:
                        working[nb_idx] = (m0, m1)
                        flags[nb_idx] = False
                        working.pop(i)
                        flags.pop(i)
                    else:
                        working[nb_idx] = (m0, m1)
                        flags[nb_idx] = False
                        working.pop(i)
                        flags.pop(i)
                    changed = True
                    break
            if changed:
                break

    return working


# ---------------------------------------------------------------------------
# 格線投影自動偵測
# ---------------------------------------------------------------------------
def detect_sprite_sheet(
    image_path: Path,
    fg_threshold: int = DEFAULT_FG_THRESHOLD,
    min_cell_size: int = DEFAULT_MIN_CELL_SIZE,
) -> SheetDetectionResult:
    """
    使用水平與垂直空白投影演算法，自動偵測合集貼圖（例如 5×8 = 40 格）。
    """
    work_img: Image.Image | None = None
    fg: np.ndarray | None = None
    try:
        with Image.open(image_path) as raw_im:
            raw_im.seek(0)
            orig_w, orig_h = raw_im.size
            bg_color, transparent_bg, uniformity = detect_background_color(raw_im)

            scale = 1.0
            if max(orig_w, orig_h) > MAX_ANALYSIS_DIM:
                scale = MAX_ANALYSIS_DIM / float(max(orig_w, orig_h))
                new_w = max(1, int(round(orig_w * scale)))
                new_h = max(1, int(round(orig_h * scale)))
                base = raw_im.convert("RGBA" if transparent_bg else "RGB")
                work_img = base.resize((new_w, new_h), Image.Resampling.BILINEAR)
                base.close()
                del base
            else:
                work_img = raw_im.convert("RGBA" if transparent_bg else "RGB")

        work_w, work_h = work_img.size
        eff_min = max(10, int(round(min_cell_size * scale)))

        if transparent_bg:
            alpha_arr = np.asarray(work_img.getchannel("A"), dtype=np.uint8)
            fg = alpha_arr > 16
            del alpha_arr
        else:
            assert bg_color is not None
            arr = np.asarray(work_img, dtype=np.int32)
            diff = arr - np.array(bg_color, dtype=np.int32)
            dist_sq = np.sum(diff * diff, axis=2)
            fg = dist_sq > (fg_threshold * fg_threshold)
            del arr, diff, dist_sq

        work_img.close()
        work_img = None

        # 1) 水平投影找出列區間 (rows)
        row_proj = np.sum(fg, axis=1)
        min_row_px = 1 if work_h < 120 else 2
        raw_row_bands = _find_active_runs(row_proj >= min_row_px)
        del row_proj

        if not raw_row_bands:
            return SheetDetectionResult(
                width=orig_w,
                height=orig_h,
                bg_color=bg_color,
                transparent_bg=transparent_bg,
                boxes=[],
                rows=0,
                cols=0,
                is_grid=False,
            )

        substantial_h = [b1 - b0 for b0, b1 in raw_row_bands if (b1 - b0) >= eff_min]
        typical_h = (
            float(np.median(substantial_h))
            if substantial_h
            else float(max(b1 - b0 for b0, b1 in raw_row_bands))
        )
        merged_rows = _merge_floating_bands(raw_row_bands, typical_h, eff_min)
        row_bands = [(y0, y1) for y0, y1 in merged_rows if (y1 - y0) >= eff_min]

        # 2) 先跨所有列收集一次原始欄寬，計出整體 typical_w
        raw_cols_per_row: list[list[tuple[int, int]]] = []
        substantial_w: list[int] = []
        for y0, y1 in row_bands:
            strip = fg[y0:y1, :]
            col_proj = np.sum(strip, axis=0)
            min_col_px = 1 if (y1 - y0) < 40 else 2
            cbands = _find_active_runs(col_proj >= min_col_px)
            raw_cols_per_row.append(cbands)
            for x0, x1 in cbands:
                if (x1 - x0) >= eff_min:
                    substantial_w.append(x1 - x0)
            del col_proj

        typical_w = float(np.median(substantial_w)) if substantial_w else float(eff_min)

        # 3) 逐列合併側邊浮動符號並精修每格邊界
        boxes: list[CellBox] = []
        active_rows = 0
        max_cols = 0
        inv_scale = 1.0 / scale if scale < 1.0 else 1.0

        for r_idx, ((y0, y1), cbands) in enumerate(zip(row_bands, raw_cols_per_row)):
            if not cbands:
                continue
            row_h = y1 - y0
            small_flags: list[bool] = []
            for x0, x1 in cbands:
                sub_row_proj = np.sum(fg[y0:y1, x0:x1], axis=1)
                ys = np.flatnonzero(sub_row_proj > 0)
                vspan = int(ys[-1] - ys[0] + 1) if ys.size > 0 else 0
                small_flags.append(vspan < 0.45 * row_h)
                del sub_row_proj, ys

            merged_cols = _merge_floating_bands(
                cbands, typical_w, eff_min, extra_small_flags=small_flags
            )
            valid_cols = [(x0, x1) for x0, x1 in merged_cols if (x1 - x0) >= eff_min]
            if not valid_cols:
                continue

            row_boxes: list[CellBox] = []
            for x0, x1 in valid_cols:
                # 緊密收窄每格上下空白
                cell_row_proj = np.sum(fg[y0:y1, x0:x1], axis=1)
                ys = np.flatnonzero(cell_row_proj > 0)
                del cell_row_proj
                if ys.size == 0:
                    continue
                cy0 = y0 + int(ys[0])
                cy1 = y0 + int(ys[-1]) + 1
                if (cy1 - cy0) < eff_min:
                    continue

                ox0 = max(0, min(orig_w, int(round(x0 * inv_scale))))
                oy0 = max(0, min(orig_h, int(round(cy0 * inv_scale))))
                ox1 = max(0, min(orig_w, int(round(x1 * inv_scale))))
                oy1 = max(0, min(orig_h, int(round(cy1 * inv_scale))))
                if (ox1 - ox0) < min_cell_size or (oy1 - oy0) < min_cell_size:
                    continue
                row_boxes.append(
                    CellBox(
                        x0=ox0,
                        y0=oy0,
                        x1=ox1,
                        y1=oy1,
                        row=active_rows,
                        col=len(row_boxes),
                    )
                )

            if row_boxes:
                active_rows += 1
                max_cols = max(max_cols, len(row_boxes))
                boxes.extend(row_boxes)

        is_grid = (
            len(boxes) >= 4
            and (active_rows >= 2 or max_cols >= 2)
            and (transparent_bg or uniformity >= 0.55)
        )
        logger.info(
            "合集偵測完成：%dx%d → %d 格（%d 列 × 最多 %d 欄），is_grid=%s，uniformity=%.2f",
            orig_w,
            orig_h,
            len(boxes),
            active_rows,
            max_cols,
            is_grid,
            uniformity,
        )
        return SheetDetectionResult(
            width=orig_w,
            height=orig_h,
            bg_color=bg_color,
            transparent_bg=transparent_bg,
            boxes=boxes,
            rows=active_rows,
            cols=max_cols,
            is_grid=is_grid,
        )
    finally:
        if work_img is not None:
            work_img.close()
        del work_img, fg
        gc.collect()


# ---------------------------------------------------------------------------
# 單格切割、邊緣 BFS 去背與標準化輸出
# ---------------------------------------------------------------------------
def slice_cell_to_png(
    src_img: Image.Image,
    box: CellBox,
    bg_color: tuple[int, int, int] | None,
    transparent_bg: bool,
    dst: Path,
    canvas_size: int = 512,
    padding_ratio: float = DEFAULT_CELL_PADDING,
    tolerance: float = DEFAULT_CELL_TOLERANCE,
) -> Path:
    """
    從已開啟嘅原圖裁出單格 → 補 2px 背景外框後做邊緣 BFS 泛洪去背 →
    自動裁切多餘透明邊界並以 Lanczos 置中縮放至 canvas_size×canvas_size。
    """
    cropped: Image.Image | None = None
    padded: Image.Image | None = None
    cleaned: Image.Image | None = None
    fitted: Image.Image | None = None
    try:
        cropped = src_img.crop((box.x0, box.y0, box.x1, box.y1)).convert("RGBA")
        if not transparent_bg and bg_color is not None:
            # 加 2px 純色外框，確保貼近格邊嘅角色外圍凹位都能由 BFS 順利連通移除
            pad = 2
            padded = Image.new(
                "RGBA",
                (cropped.width + pad * 2, cropped.height + pad * 2),
                (bg_color[0], bg_color[1], bg_color[2], 255),
            )
            padded.paste(cropped, (pad, pad), cropped)
            cropped.close()
            cropped = None
            cleaned = bg_remover.remove_bg_floodfill(
                padded,
                tolerance=tolerance,
                bg_color=bg_color,
            )
            padded.close()
            padded = None
        else:
            cleaned = cropped
            cropped = None

        fitted = bg_remover.autocrop_and_fit(
            cleaned,
            canvas_size=canvas_size,
            padding_ratio=padding_ratio,
            do_autocrop=True,
        )
        fitted.save(dst, "PNG", optimize=True)
        return dst
    finally:
        if cropped is not None:
            cropped.close()
        if padded is not None:
            padded.close()
        if cleaned is not None:
            cleaned.close()
        if fitted is not None:
            fitted.close()
        del cropped, padded, cleaned, fitted
        gc.collect()


def slice_sheet_to_dir(
    image_path: Path,
    output_dir: Path,
    detection: SheetDetectionResult | None = None,
    canvas_size: int = 512,
    padding_ratio: float = DEFAULT_CELL_PADDING,
    tolerance: float = DEFAULT_CELL_TOLERANCE,
) -> list[Path]:
    """逐格串流切出合集內所有貼圖至 output_dir，每切一格即釋放記憶體。"""
    det = detection or detect_sprite_sheet(image_path)
    output_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []
    if not det.boxes:
        return outputs

    with Image.open(image_path) as src_im:
        src_im.seek(0)
        for idx, box in enumerate(det.boxes, start=1):
            dst = output_dir / f"cell_{idx:03d}.png"
            slice_cell_to_png(
                src_im,
                box,
                bg_color=det.bg_color,
                transparent_bg=det.transparent_bg,
                dst=dst,
                canvas_size=canvas_size,
                padding_ratio=padding_ratio,
                tolerance=tolerance,
            )
            outputs.append(dst)

    gc.collect()
    return outputs
