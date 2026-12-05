"""
modules/selector.py — 編號預覽圖（Contact Sheet）生成與靈活範圍選擇模組。

專為 Render 512MB RAM 環境設計：
  • 每次只載入並處理 1 張縮圖，貼上單頁畫布後立即 close() 並呼叫 gc.collect()
  • 每頁最多 50 張（5 欄 × 10 列），100×100 深灰棋盤格（#222222 / #2E2E2E）配左上角高對比編號膠囊
  • 支援圖片（靜態/動態 WebP、GIF、PNG、JPG）、影片（.webm/.mp4 第 1 幀）及向量動畫（.tgs 第 1 幀）
  • 靈活解析用戶輸入（如 "1-29"、"1-15, 18，20-29"、"1-3 5"、"all"、"cancel"）
"""

from __future__ import annotations

import asyncio
import ctypes
import gc
import io
import logging
import math
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence

from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger("sticker_bot.selector")

CELL_SIZE = 100
GRID_COLS = 5
GRID_ROWS_PER_PAGE = 10
ITEMS_PER_PAGE = GRID_COLS * GRID_ROWS_PER_PAGE  # 50
CELL_GAP = 4
HEADER_HEIGHT = 28
THUMB_MAX_SIZE = 90

MAX_DOWNLOAD_CONCURRENCY = 3
GC_EVERY_N_ITEMS = 10
DEFAULT_ITEM_TIMEOUT_SEC = 15.0
FFMPEG_FRAME_TIMEOUT_SEC = 12.0

CANVAS_BG = (24, 24, 26, 255)
CHECKER_DARK = (34, 34, 34, 255)    # #222222
CHECKER_LIGHT = (46, 46, 46, 255)   # #2E2E2E
BADGE_FILL = (235, 72, 36, 238)     # 高對比橙紅膠囊
BADGE_TEXT = (255, 255, 255, 255)
PLACEHOLDER_BG = (76, 76, 84, 255)
PLACEHOLDER_BORDER = (132, 132, 144, 255)
PLACEHOLDER_TEXT = (220, 220, 230, 255)

_CANCEL_WORDS = frozenset({"cancel", "取消", "/cancel", "exit", "quit", "stop"})
_ALL_WORDS = frozenset({"all", "全部", "全選", "全要", "*"})

_FULLWIDTH_TRANS = str.maketrans(
    "０１２３４５６７８９－–—~～到至，、;；",
    "0123456789-------,,,,",
)


class SelectionParseError(Exception):
    """用戶輸入嘅編號格式錯誤或超出範圍。"""


@dataclass
class SelectionResult:
    """解析用戶範圍輸入嘅結果。"""

    action: str          # "select" | "cancel"
    indices: list[int]   # 1-based 編號清單（已去重並保留次序）


@dataclass
class ContactSheetPage:
    """單頁編號預覽圖資料。"""

    path: Path
    page_num: int
    total_pages: int
    start_index: int
    end_index: int
    item_count: int


# ---------------------------------------------------------------------------
# 範圍輸入解析
# ---------------------------------------------------------------------------
def parse_selection(text: str, total: int) -> SelectionResult:
    """
    解析用戶回覆嘅編號／範圍文字：
      • "cancel" / "取消" → SelectionResult("cancel", [])
      • "all" / "全部" / "全選" → SelectionResult("select", [1..total])
      • "1-15, 18，20-29" / "1-3 5 7-9" → 去重、保留次序並驗證範圍 1..total
    """
    if total <= 0:
        raise SelectionParseError("目前冇任何可供選擇嘅項目。")

    raw = (text or "").strip()
    if not raw:
        raise SelectionParseError("請輸入想保留嘅編號（例如 `1-10, 12`），或輸入 `all` / `cancel`。")

    lowered = raw.lower()
    if lowered in _CANCEL_WORDS:
        return SelectionResult(action="cancel", indices=[])
    if lowered in _ALL_WORDS:
        return SelectionResult(action="select", indices=list(range(1, total + 1)))

    normalized = raw.translate(_FULLWIDTH_TRANS)
    # 處理「1 到 5」或「1 - 5」兩側空白
    normalized = re.sub(r"\s*-\s*", "-", normalized)
    tokens = [tok for tok in re.split(r"[\s,]+", normalized.strip()) if tok]
    if not tokens:
        raise SelectionParseError("睇唔明你輸入嘅編號，請用例如 `1-15, 18, 20-29`。")

    selected: list[int] = []
    seen: set[int] = set()

    for tok in tokens:
        if "-" in tok:
            parts = tok.split("-")
            if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
                raise SelectionParseError(
                    f"範圍格式「{tok}」唔正確，請寫成例如 `1-15`。"
                )
            start, end = int(parts[0]), int(parts[1])
            if start < 1 or end > total:
                raise SelectionParseError(
                    f"編號「{tok}」超出範圍（目前只有 1 至 {total}）。"
                )
            if start > end:
                raise SelectionParseError(
                    f"範圍「{tok}」起始編號大於結束編號，請改為 `{end}-{start}`。"
                )
            for num in range(start, end + 1):
                if num not in seen:
                    seen.add(num)
                    selected.append(num)
        else:
            if not tok.isdigit():
                raise SelectionParseError(
                    f"「{tok}」唔係有效編號，請輸入數字或範圍（如 `1-29`），或 `all` / `cancel`。"
                )
            num = int(tok)
            if num < 1 or num > total:
                raise SelectionParseError(
                    f"編號 `{num}` 超出範圍（目前只有 1 至 {total}）。"
                )
            if num not in seen:
                seen.add(num)
                selected.append(num)

    if not selected:
        raise SelectionParseError("最少要揀選 1 個項目，或者回覆 `cancel` 取消。")

    return SelectionResult(action="select", indices=selected)


def parse_range_input(text: str, total: int) -> list[int]:
    """便捷函數：直接回傳 1-based 編號清單（cancel 或無效格式會拋出 SelectionParseError）。"""
    res = parse_selection(text, total)
    if res.action == "cancel":
        raise SelectionParseError("用戶已取消選擇。")
    return res.indices


def format_index_summary(indices: Sequence[int]) -> str:
    """將 [1, 2, 3, 5, 7, 8, 9] 整理成可讀短字串 "1-3, 5, 7-9"。"""
    if not indices:
        return ""
    ranges: list[str] = []
    start = prev = indices[0]
    for cur in indices[1:]:
        if cur == prev + 1:
            prev = cur
        else:
            ranges.append(f"{start}-{prev}" if start != prev else f"{start}")
            start = prev = cur
    ranges.append(f"{start}-{prev}" if start != prev else f"{start}")
    return ", ".join(ranges)


# ---------------------------------------------------------------------------
# 記憶體回收 & 錯誤分類輔助函數
# ---------------------------------------------------------------------------
_LIBC_CACHE: ctypes.CDLL | None | bool = None


def _trim_malloc() -> None:
    """嘗試呼叫 glibc malloc_trim(0) 將釋放後嘅 C heap 歸還系統（減低 512MB RAM 容器 OOM 風險）。"""
    global _LIBC_CACHE
    if _LIBC_CACHE is False:
        return
    try:
        if _LIBC_CACHE is None:
            libc = ctypes.CDLL("libc.so.6")
            if not hasattr(libc, "malloc_trim"):
                _LIBC_CACHE = False
                return
            _LIBC_CACHE = libc
        _LIBC_CACHE.malloc_trim(0)
    except Exception:
        _LIBC_CACHE = False


def format_error_brief(exc: BaseException | None) -> str:
    """將異常轉成簡短易明錯誤類型，供 Telegram 提示顯示（完整 traceback 另寫入 logs）。"""
    if exc is None:
        return "未知錯誤"
    cls_name = type(exc).__name__
    msg = str(exc).strip()
    lower = msg.lower()

    if (
        isinstance(exc, (asyncio.TimeoutError, TimeoutError))
        or "timed out" in lower
        or "timeout" in cls_name.lower()
    ):
        return "連線逾時 (Timeout)"
    if "retryafter" in cls_name.lower():
        return "Telegram 限流 (RetryAfter)"
    if isinstance(exc, MemoryError):
        return "記憶體不足 (MemoryError)"

    resp = getattr(exc, "response", None)
    status_code = getattr(resp, "status_code", None)
    if status_code:
        return f"下載失敗 (HTTP {status_code})"

    if cls_name in ("ConnectError", "NetworkError", "ReadError"):
        return f"網絡連線失敗 ({cls_name})"
    if "http" in cls_name.lower() or cls_name in ("ThreadsScraperError", "LineScraperError"):
        return f"下載失敗 ({cls_name})"
    if isinstance(exc, OSError):
        return f"檔案／圖片讀取失敗 ({cls_name})"

    if msg:
        short = msg.replace("\n", " ")[:80]
        return f"{cls_name}: {short}"
    return cls_name


# ---------------------------------------------------------------------------
# 縮圖擷取（圖片／動圖／影片／TGS 只取第 1 幀）
# ---------------------------------------------------------------------------
def _load_badge_font(size: int = 15) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for candidate in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ):
        if Path(candidate).exists():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _make_placeholder_tile(size: int = THUMB_MAX_SIZE) -> Image.Image:
    """建立灰色圓角 `?` 佔位符縮圖，用於單張下載失敗或 Timeout 時替補。"""
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(im)
    draw.rounded_rectangle(
        (2, 2, size - 3, size - 3),
        radius=10,
        fill=PLACEHOLDER_BG,
        outline=PLACEHOLDER_BORDER,
        width=2,
    )
    q_font = _load_badge_font(max(24, int(size * 0.42)))
    tb = draw.textbbox((0, 0), "?", font=q_font)
    tw = max(1, tb[2] - tb[0])
    th = max(1, tb[3] - tb[1])
    qx = (size - tw) / 2 - tb[0]
    qy = (size - th) / 2 - tb[1]
    draw.text((qx, qy), "?", font=q_font, fill=PLACEHOLDER_TEXT)
    return im


def _extract_video_first_frame(src: Path, max_size: int) -> Image.Image:
    """用單執行緒 FFmpeg 只擷取影片第 1 幀 PNG（優先 libvpx-vp9 保留透明通道，設逾時保護）。"""
    suffix = src.suffix.lower()
    decoders: list[list[str]] = [["-c:v", "libvpx-vp9"], []] if suffix == ".webm" else [[]]
    vf = f"scale={max_size}:{max_size}:force_original_aspect_ratio=decrease:flags=lanczos"

    for dec in decoders:
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-threads", "1",
            *dec, "-i", str(src),
            "-vframes", "1",
            "-vf", vf,
            "-f", "image2pipe",
            "-vcodec", "png",
            "pipe:1",
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=FFMPEG_FRAME_TIMEOUT_SEC)
        if proc.returncode == 0 and proc.stdout:
            buf = io.BytesIO(proc.stdout)
            try:
                with Image.open(buf) as frame:
                    return frame.convert("RGBA")
            finally:
                buf.close()
                del buf

    raise OSError(f"FFmpeg 未能讀取第 1 幀：{src.name}")


def _extract_first_frame_or_none(src: Path, max_size: int = THUMB_MAX_SIZE) -> Image.Image | None:
    """
    安全抽取單個檔案第 1 幀並縮放至 <= max_size；失敗或 Timeout 回傳 None（由呼出方貼上佔位格）。
    """
    suffix = src.suffix.lower()
    try:
        if suffix == ".tgs":
            from rlottie_python import LottieAnimation  # 懶載入

            anim = LottieAnimation.from_tgs(str(src))
            try:
                frame = anim.render_pillow_frame(frame_num=0, width=max_size, height=max_size)
                if frame.mode != "RGBA":
                    rgba = frame.convert("RGBA")
                    frame.close()
                    return rgba
                return frame
            finally:
                try:
                    anim.lottie_animation_destroy()
                except Exception:
                    pass
                del anim

        if suffix in (".webm", ".mp4", ".mov", ".m4v"):
            return _extract_video_first_frame(src, max_size)

        try:
            with Image.open(src) as im:
                if (im.format or "").upper() == "JPEG":
                    im.draft("RGB", (max_size * 2, max_size * 2))
                im.seek(0)
                rgba = im.convert("RGBA")
            rgba.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
            return rgba
        except OSError:
            return _extract_video_first_frame(src, max_size)
    except Exception as e:
        logger.debug("抽取縮圖失敗 (%s)，改用 ? 佔位格：%s", src.name, e)
        return None


def extract_first_frame_thumbnail(src: Path, max_size: int = THUMB_MAX_SIZE) -> Image.Image:
    """從單個檔案抽取第 1 幀縮圖；若失敗則回傳灰色 ? 佔位符圖片。"""
    thumb = _extract_first_frame_or_none(src, max_size=max_size)
    if thumb is not None:
        return thumb
    return _make_placeholder_tile(max_size)


# ---------------------------------------------------------------------------
# 預覽圖格線渲染器（每頁最多 50 個，低 RAM 串流寫入）
# ---------------------------------------------------------------------------
def _build_checker_tile(size: int = CELL_SIZE, square: int = 10) -> Image.Image:
    """建立 100×100 深灰棋盤格背景，確保純白與純黑貼圖都能清晰顯示。"""
    tile = Image.new("RGBA", (size, size), CHECKER_DARK)
    draw = ImageDraw.Draw(tile)
    for y in range(0, size, square):
        for x in range(0, size, square):
            if ((x // square) + (y // square)) % 2 == 1:
                draw.rectangle(
                    (x, y, min(size - 1, x + square - 1), min(size - 1, y + square - 1)),
                    fill=CHECKER_LIGHT,
                )
    return tile


class ContactSheetBuilder:
    """
    串流式編號預覽圖生成器（每次記憶體只保留 1 張當前頁面畫布同 1 張縮圖）。
    每貼完 1 張即關閉縮圖 Image，每滿 gc_interval 張呼叫 gc.collect() + malloc_trim()，
    每滿 50 項或呼叫 finish() 時即刻輸出 PNG 並釋放該頁記憶體。
    """

    def __init__(
        self,
        output_dir: Path,
        total_items: int,
        start_index: int = 1,
        gc_interval: int = GC_EVERY_N_ITEMS,
    ):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.total_items = max(0, total_items)
        self.start_index = start_index
        self.total_pages = max(1, math.ceil(self.total_items / ITEMS_PER_PAGE))
        self._gc_interval = max(0, int(gc_interval))

        self._checker = _build_checker_tile(CELL_SIZE)
        self._placeholder = _make_placeholder_tile(THUMB_MAX_SIZE)
        self._badge_font = _load_badge_font(15)
        self._header_font = _load_badge_font(14)

        self._pages: list[ContactSheetPage] = []
        self._current_page_num = 1
        self._page_canvas: Image.Image | None = None
        self._page_draw: ImageDraw.ImageDraw | None = None
        self._page_start_idx = start_index
        self._page_end_idx = start_index - 1
        self._slot_in_page = 0
        self.failed_count = 0
        self._processed_count = 0

    def _start_new_page(self, first_item_number: int) -> None:
        remaining = max(1, (self.start_index + self.total_items) - first_item_number)
        items_on_page = min(ITEMS_PER_PAGE, remaining)
        rows = max(1, math.ceil(items_on_page / GRID_COLS))
        width = GRID_COLS * CELL_SIZE + (GRID_COLS + 1) * CELL_GAP
        height = HEADER_HEIGHT + rows * CELL_SIZE + (rows + 1) * CELL_GAP

        self._page_canvas = Image.new("RGBA", (width, height), CANVAS_BG)
        self._page_draw = ImageDraw.Draw(self._page_canvas)
        self._page_start_idx = first_item_number
        self._page_end_idx = first_item_number - 1
        self._slot_in_page = 0

        end_expected = first_item_number + items_on_page - 1
        title = (
            f"Page {self._current_page_num}/{self.total_pages}  |  "
            f"#{first_item_number}-{end_expected}  (Total: {self.total_items})"
        )
        self._page_draw.text((8, 6), title, font=self._header_font, fill=(230, 230, 235, 255))

    def _flush_current_page(self) -> ContactSheetPage | None:
        if self._page_canvas is None or self._slot_in_page == 0:
            return None

        out_path = self.output_dir / f"contact_sheet_p{self._current_page_num:02d}.png"
        rgb_canvas = self._page_canvas.convert("RGB")
        try:
            rgb_canvas.save(out_path, "PNG", optimize=True)
        finally:
            rgb_canvas.close()
            del rgb_canvas

        page = ContactSheetPage(
            path=out_path,
            page_num=self._current_page_num,
            total_pages=self.total_pages,
            start_index=self._page_start_idx,
            end_index=self._page_end_idx,
            item_count=self._slot_in_page,
        )
        self._pages.append(page)

        self._page_canvas.close()
        self._page_canvas = None
        self._page_draw = None
        self._current_page_num += 1
        self._slot_in_page = 0
        gc.collect()
        _trim_malloc()
        return page

    def add_thumbnail(self, item_number: int, thumb: Image.Image | None) -> ContactSheetPage | None:
        """
        將單張縮圖（若為 None 則改貼灰色 `?` 佔位符）貼入目前預覽頁並即時 close()。
        每處理 gc_interval 張自動呼叫 gc.collect() + malloc_trim()；滿 50 格即回傳該頁。
        """
        try:
            if self._page_canvas is None:
                self._start_new_page(item_number)

            assert self._page_canvas is not None and self._page_draw is not None
            col = self._slot_in_page % GRID_COLS
            row = self._slot_in_page // GRID_COLS
            cx = CELL_GAP + col * (CELL_SIZE + CELL_GAP)
            cy = HEADER_HEIGHT + CELL_GAP + row * (CELL_SIZE + CELL_GAP)

            if self._checker is not None:
                self._page_canvas.paste(self._checker, (cx, cy))

            if thumb is None:
                self.failed_count += 1
                tile = self._placeholder
                if tile is not None:
                    ox = cx + (CELL_SIZE - tile.width) // 2
                    oy = cy + (CELL_SIZE - tile.height) // 2
                    self._page_canvas.paste(tile, (ox, oy), tile)
            else:
                if thumb.mode != "RGBA":
                    converted = thumb.convert("RGBA")
                    thumb.close()
                    thumb = converted
                if thumb.width > THUMB_MAX_SIZE or thumb.height > THUMB_MAX_SIZE:
                    thumb.thumbnail((THUMB_MAX_SIZE, THUMB_MAX_SIZE), Image.Resampling.LANCZOS)
                ox = cx + (CELL_SIZE - thumb.width) // 2
                oy = cy + (CELL_SIZE - thumb.height) // 2
                self._page_canvas.paste(thumb, (ox, oy), thumb)

            # 左上角高對比編號膠囊
            label = str(item_number)
            tb = self._page_draw.textbbox((0, 0), label, font=self._badge_font)
            tw = max(1, tb[2] - tb[0])
            th = max(1, tb[3] - tb[1])
            pad_x, pad_y = 5, 3
            bx0, by0 = cx + 3, cy + 3
            bx1 = bx0 + tw + pad_x * 2
            by1 = by0 + th + pad_y * 2
            self._page_draw.rounded_rectangle(
                (bx0, by0, bx1, by1),
                radius=5,
                fill=BADGE_FILL,
                outline=(255, 255, 255, 210),
                width=1,
            )
            self._page_draw.text(
                (bx0 + pad_x - tb[0], by0 + pad_y - tb[1]),
                label,
                font=self._badge_font,
                fill=BADGE_TEXT,
            )

            self._page_end_idx = item_number
            self._slot_in_page += 1
            self._processed_count += 1

            flushed = self._flush_current_page() if self._slot_in_page >= ITEMS_PER_PAGE else None
            if flushed is None and self._gc_interval > 0 and self._processed_count % self._gc_interval == 0:
                gc.collect()
                _trim_malloc()
            return flushed
        finally:
            if thumb is not None:
                thumb.close()
            del thumb

    def add_placeholder(self, item_number: int) -> ContactSheetPage | None:
        """明確加入一格灰色 `?` 佔位符。"""
        return self.add_thumbnail(item_number, None)

    def add_from_file(
        self, item_number: int, path: Path, unlink_after: bool = False
    ) -> ContactSheetPage | None:
        """由檔案擷取第 1 幀縮圖加入預覽頁；若失敗自動改用 ? 佔位格，可選擇處理後立即刪檔。"""
        try:
            thumb = _extract_first_frame_or_none(path, max_size=THUMB_MAX_SIZE)
            return self.add_thumbnail(item_number, thumb)
        finally:
            if unlink_after:
                path.unlink(missing_ok=True)

    def finish(self) -> list[ContactSheetPage]:
        """完成最後一頁（如有剩餘）並釋放所有內部繪圖暫存。"""
        try:
            self._flush_current_page()
            return list(self._pages)
        finally:
            if self._checker is not None:
                self._checker.close()
                self._checker = None
            if self._placeholder is not None:
                self._placeholder.close()
                self._placeholder = None
            if self._page_canvas is not None:
                self._page_canvas.close()
                self._page_canvas = None
            self._page_draw = None
            gc.collect()
            _trim_malloc()


def generate_contact_sheets(
    sources: Sequence[Path | Callable[[], Image.Image | Path | None]],
    output_dir: Path,
    start_index: int = 1,
) -> list[ContactSheetPage]:
    """
    從檔案路徑清單或縮圖回呼清單，串流生成多頁編號預覽圖（單張出錯自動補 `?` 佔位符，不中斷整體）。
    """
    builder = ContactSheetBuilder(
        output_dir=output_dir,
        total_items=len(sources),
        start_index=start_index,
    )
    try:
        for offset, src in enumerate(sources):
            item_no = start_index + offset
            try:
                if isinstance(src, Path):
                    builder.add_from_file(item_no, src)
                elif callable(src):
                    produced = src()
                    if isinstance(produced, Path):
                        builder.add_from_file(item_no, produced)
                    else:
                        builder.add_thumbnail(item_no, produced)
                else:
                    builder.add_placeholder(item_no)
            except Exception as exc:
                logger.warning("生成預覽第 %d 項失敗，改用 ? 佔位符：%s", item_no, exc)
                builder.add_placeholder(item_no)
        return builder.finish()
    except Exception:
        builder.finish()
        raise


@dataclass
class ContactSheetRunStats:
    """串流預覽圖批次生成結果統計。"""

    total_items: int
    pages_emitted: int
    failed_items: int


async def stream_contact_sheets_async(
    items: Sequence[Any],
    work_dir: Path,
    fetcher: Callable[[int, Any, Path], Awaitable[Path | None]],
    on_page_ready: Callable[[ContactSheetPage], Awaitable[None]],
    on_progress: Callable[[int, int, int], Awaitable[None]] | None = None,
    *,
    max_concurrency: int = MAX_DOWNLOAD_CONCURRENCY,
    item_timeout: float = DEFAULT_ITEM_TIMEOUT_SEC,
    gc_interval: int = GC_EVERY_N_ITEMS,
    start_index: int = 1,
) -> ContactSheetRunStats:
    """
    以有界並發（最多 3 個同時下載）分批擷取縮圖並依原順序串流繪製及傳送預覽頁：
      • 任一項目下載失敗／Timeout／毀損都不會中斷任務，自動填上灰色 `?` 佔位符
      • 最多只有 max_concurrency 個暫存檔同時存在磁碟，繪完即刪檔並 close() Image
      • 每處理 gc_interval 張自動呼叫 gc.collect() + malloc_trim()
    """
    total = len(items)
    concurrency = max(1, min(MAX_DOWNLOAD_CONCURRENCY, int(max_concurrency)))
    sem = asyncio.Semaphore(concurrency)
    builder = ContactSheetBuilder(
        work_dir, total_items=total, start_index=start_index, gc_interval=gc_interval
    )
    pages_emitted = 0

    async def _fetch_one(item_no: int, item: Any) -> tuple[int, Path | None, Exception | None]:
        async with sem:
            try:
                path = await asyncio.wait_for(
                    fetcher(item_no, item, work_dir),
                    timeout=item_timeout,
                )
                return item_no, path, None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return item_no, None, exc

    try:
        for batch_start in range(0, total, concurrency):
            batch = items[batch_start : batch_start + concurrency]
            tasks = [
                _fetch_one(start_index + batch_start + offset, item)
                for offset, item in enumerate(batch)
            ]
            results = await asyncio.gather(*tasks)

            for item_no, path, err in results:
                page: ContactSheetPage | None = None
                if err is not None or path is None or not path.exists():
                    reason = format_error_brief(err) if err is not None else "下載結果為空"
                    logger.warning("預覽縮圖第 %d 項跳過（%s），改用 ? 佔位符", item_no, reason)
                    if path is not None:
                        path.unlink(missing_ok=True)
                    page = await asyncio.to_thread(builder.add_placeholder, item_no)
                else:
                    try:
                        page = await asyncio.to_thread(
                            builder.add_from_file, item_no, path, True
                        )
                    except Exception as exc:
                        logger.warning("預覽縮圖第 %d 項貼圖失敗：%s", item_no, exc)
                        path.unlink(missing_ok=True)
                        page = await asyncio.to_thread(builder.add_placeholder, item_no)

                if page is not None:
                    pages_emitted += 1
                    await on_page_ready(page)

            if on_progress is not None:
                done = min(total, batch_start + len(batch))
                if done == len(batch) or done % 6 == 0 or done == total:
                    try:
                        await on_progress(done, total, builder.failed_count)
                    except Exception:
                        pass

        remaining_pages = builder.finish()
        for page in remaining_pages:
            if page.path.exists():
                pages_emitted += 1
                await on_page_ready(page)

        return ContactSheetRunStats(
            total_items=total,
            pages_emitted=pages_emitted,
            failed_items=builder.failed_count,
        )
    except Exception:
        builder.finish()
        raise
