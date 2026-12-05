"""
modules/wa_converter.py — WhatsApp (.wastickers) 貼圖轉檔同打包模組。

嚴格遵守 WhatsApp 官方 / Sticker Maker 規格與 Render 512MB 記憶體限制：
  • 所有貼圖：512×512 正方形透明底 .webp（保持比例置中）
  • 靜態貼圖：≤ 100 KB（超標時逐級降低 WebP 畫質：85 → 75 → 65 → 50 → ...）
  • 動態貼圖：Animated WebP（512×512、透明底、-vcodec libwebp -loop 0 -an、≤ 500 KB）
    超標時逐級降低 -q:v 與 fps：(75, 24) → (55, 15) → (40, 12) → (25, 10)
  • 嚴禁靜態與動態混裝於同一套件，自動分拆為 (Static) 與 (Animated)
  • 智能分包：每包 3–30 張，絕不出現尾包少於 3 張（例如 31 → 28+3，32 → 29+3）
  • .wastickers 係扁平 ZIP（無子資料夾）：title.txt、author.txt、tray.png（96×96 ≤50KB）、01.webp..30.webp
"""

from __future__ import annotations

import gc
import io
import json
import logging
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Callable, Sequence, TypeVar
from PIL import Image

logger = logging.getLogger("sticker_bot.wa_converter")

T = TypeVar("T")

# ---------------------------------------------------------------------------
# WhatsApp 規格常數
# ---------------------------------------------------------------------------
WA_STICKER_SIZE = 512
WA_TRAY_SIZE = 96
WA_STATIC_MAX_BYTES = 100 * 1024      # 100 KB
WA_ANIMATED_MAX_BYTES = 500 * 1024    # 500 KB
WA_TRAY_MAX_BYTES = 50 * 1024         # 50 KB
WA_MIN_PACK_SIZE = 3
WA_MAX_PACK_SIZE = 30
WA_MAX_ANIMATED_DURATION = 6.0        # Threads 長片自動截取，避免無法壓細至 500KB

STATIC_QUALITY_LADDER: tuple[int, ...] = (85, 75, 65, 50, 40, 30, 20)
# (q:v, fps)
ANIMATED_LADDER: tuple[tuple[int, int], ...] = (
    (75, 24),
    (55, 15),
    (40, 12),
    (25, 10),
    (15, 8),
)


class WhatsAppConversionError(Exception):
    """WhatsApp 貼圖轉檔或打包失敗。"""


@dataclass
class WaStickerFile:
    """已轉好嘅單張 WhatsApp 貼圖。"""

    path: Path
    is_animated: bool
    size_bytes: int


@dataclass
class WaPackArtifact:
    """打包完成嘅單個 .wastickers 檔案資料。"""

    path: Path
    title: str
    author: str
    is_animated: bool
    sticker_count: int
    part_index: int = 1
    total_parts: int = 1
    padded_from: int | None = None   # 若原包得 1-2 張而自動補齊至 3 張，記錄原數量
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 智能分包演算法（3 至 30 張規則）
# ---------------------------------------------------------------------------
def plan_pack_chunks(total: int) -> list[int]:
    """
    計算符合 WhatsApp「每包最少 3 張、最多 30 張」規則嘅分包數量表。

    例子：
      2  → [2]          （少於 3 張，由呼叫端提示或補齊）
      3  → [3]
      30 → [30]
      31 → [28, 3]
      32 → [29, 3]
      61 → [30, 28, 3]
    """
    if total <= 0:
        return []
    if total <= WA_MAX_PACK_SIZE:
        return [total]

    full_chunks, remainder = divmod(total, WA_MAX_PACK_SIZE)
    chunks = [WA_MAX_PACK_SIZE] * full_chunks
    if remainder == 0:
        return chunks
    if remainder >= WA_MIN_PACK_SIZE:
        chunks.append(remainder)
        return chunks

    # remainder 為 1 或 2：由倒數第二包借出 (3 - remainder) 張，令尾包剛好 3 張
    borrow = WA_MIN_PACK_SIZE - remainder
    chunks[-1] -= borrow
    chunks.append(WA_MIN_PACK_SIZE)
    return chunks


def split_into_wa_packs(items: Sequence[T]) -> list[list[T]]:
    """按 plan_pack_chunks() 將項目清單安全分拆，絕不產生少於 3 張嘅尾包。"""
    sizes = plan_pack_chunks(len(items))
    result: list[list[T]] = []
    offset = 0
    for size in sizes:
        result.append(list(items[offset : offset + size]))
        offset += size
    return result


def pad_to_minimum(items: Sequence[T], minimum: int = WA_MIN_PACK_SIZE) -> list[T]:
    """當整套貼圖少於 3 張時，循環複製至最少 3 張（符合 WhatsApp 匯入規定）。"""
    out = list(items)
    if not out or len(out) >= minimum:
        return out
    idx = 0
    while len(out) < minimum:
        out.append(items[idx % len(items)])
        idx += 1
    return out


# ---------------------------------------------------------------------------
# 靜態貼圖：512×512 透明底 .webp ≤ 100 KB
# ---------------------------------------------------------------------------
def convert_static_to_wa_webp(src: Path, dst: Path) -> WaStickerFile:
    """
    將靜態圖片（WebP/PNG/JPEG 等）轉成 WhatsApp 512×512 透明底 .webp（≤ 100 KB）。
    逐級降低畫質直到符合大小上限，處理完即刻釋放 PIL 物件同記憶體。
    """
    img: Image.Image | None = None
    canvas: Image.Image | None = None
    try:
        with Image.open(src) as im:
            im.seek(0)
            img = im.convert("RGBA")

        img.thumbnail((WA_STICKER_SIZE, WA_STICKER_SIZE), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (WA_STICKER_SIZE, WA_STICKER_SIZE), (0, 0, 0, 0))
        offset = (
            (WA_STICKER_SIZE - img.width) // 2,
            (WA_STICKER_SIZE - img.height) // 2,
        )
        canvas.paste(img, offset, img)
        img.close()
        img = None

        last_size = 0
        for quality in STATIC_QUALITY_LADDER:
            canvas.save(dst, "WEBP", quality=quality, method=6, exact=False)
            last_size = dst.stat().st_size
            if last_size <= WA_STATIC_MAX_BYTES:
                logger.debug("WA 靜態貼圖 %s q=%d → %.1fKB", dst.name, quality, last_size / 1024)
                return WaStickerFile(path=dst, is_animated=False, size_bytes=last_size)

        raise WhatsAppConversionError(
            f"靜態貼圖壓縮至最低畫質仍超過 100KB（{last_size / 1024:.1f}KB）"
        )
    except OSError as e:
        raise WhatsAppConversionError(f"靜態圖片讀取失敗：{e}") from e
    finally:
        if img is not None:
            img.close()
        if canvas is not None:
            canvas.close()
        del img, canvas
        gc.collect()


# ---------------------------------------------------------------------------
# 動態貼圖：.webm / 影片 → 512×512 Animated WebP ≤ 500 KB
# ---------------------------------------------------------------------------
def _run_cmd(cmd: list[str]) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise WhatsAppConversionError(f"{cmd[0]} 失敗：{proc.stderr.strip()[-500:]}")
    return proc


def _probe_video_codec_and_fps(path: Path) -> tuple[str, float, float]:
    """用 ffprobe 讀取影片 codec、fps 同長度。"""
    proc = _run_cmd([
        "ffprobe", "-v", "error",
        "-show_entries", "stream=codec_type,codec_name,r_frame_rate:format=duration",
        "-of", "json", str(path),
    ])
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        raise WhatsAppConversionError("搵唔到影片串流")

    codec = video.get("codec_name", "")
    try:
        fps = float(Fraction(video.get("r_frame_rate", "0/1")))
    except (ValueError, ZeroDivisionError):
        fps = 24.0
    try:
        duration = float(data.get("format", {}).get("duration", 0) or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return codec, fps or 24.0, duration


def convert_video_to_wa_webp(
    src: Path,
    dst: Path,
    max_duration: float = WA_MAX_ANIMATED_DURATION,
) -> WaStickerFile:
    """
    將 .webm / .mp4 等影片轉成 WhatsApp 512×512 透明底 Animated WebP（≤ 500 KB）。
    超標時自動降級 -q:v 與 fps（75/24 → 55/15 → 40/12 → 25/10 → 15/8）。
    """
    codec, src_fps, duration = _probe_video_codec_and_fps(src)
    input_decoder: list[str] = []
    if codec == "vp9":
        input_decoder = ["-c:v", "libvpx-vp9"]
    elif codec == "vp8":
        input_decoder = ["-c:v", "libvpx"]

    clip_duration = min(duration, max_duration) if duration > 0 else max_duration
    last_size = 0

    try:
        for attempt, (quality, fps_cap) in enumerate(ANIMATED_LADDER, start=1):
            target_fps = min(src_fps, float(fps_cap))
            vf = (
                f"fps={target_fps:.3f},"
                "format=rgba,"
                f"scale={WA_STICKER_SIZE}:{WA_STICKER_SIZE}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"pad={WA_STICKER_SIZE}:{WA_STICKER_SIZE}:(ow-iw)/2:(oh-ih)/2:color=0x00000000"
            )
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                *input_decoder, "-i", str(src),
                "-t", f"{clip_duration:.3f}",
                "-vf", vf,
                "-vcodec", "libwebp",
                "-lossless", "0",
                "-compression_level", "4",
                "-q:v", str(quality),
                "-loop", "0",
                "-an",
                str(dst),
            ]
            _run_cmd(cmd)
            last_size = dst.stat().st_size
            logger.info(
                "WA 動態貼圖第 %d 次：q=%d fps=%.1f → %.1fKB",
                attempt, quality, target_fps, last_size / 1024,
            )
            if last_size <= WA_ANIMATED_MAX_BYTES:
                return WaStickerFile(path=dst, is_animated=True, size_bytes=last_size)

        # 若係長片仍超 500KB，最後一次截短至 3 秒再試
        if clip_duration > 3.0:
            vf = (
                "fps=10,"
                "format=rgba,"
                f"scale={WA_STICKER_SIZE}:{WA_STICKER_SIZE}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"pad={WA_STICKER_SIZE}:{WA_STICKER_SIZE}:(ow-iw)/2:(oh-ih)/2:color=0x00000000"
            )
            _run_cmd([
                "ffmpeg", "-y", "-v", "error",
                *input_decoder, "-i", str(src),
                "-t", "3.0",
                "-vf", vf,
                "-vcodec", "libwebp",
                "-lossless", "0",
                "-compression_level", "4",
                "-q:v", "20",
                "-loop", "0",
                "-an",
                str(dst),
            ])
            last_size = dst.stat().st_size
            if last_size <= WA_ANIMATED_MAX_BYTES:
                return WaStickerFile(path=dst, is_animated=True, size_bytes=last_size)

        raise WhatsAppConversionError(
            f"動態貼圖壓縮後仍超過 500KB（{last_size / 1024:.1f}KB）"
        )
    finally:
        gc.collect()


# ---------------------------------------------------------------------------
# 向量動畫：.tgs (Lottie) → 512×512 Animated WebP ≤ 500 KB
# ---------------------------------------------------------------------------
def convert_tgs_to_wa_webp(src: Path, dst: Path) -> WaStickerFile:
    """
    將 Telegram .tgs（Lottie 向量動畫）渲染成 WhatsApp 512×512 Animated WebP（≤ 500 KB）。
    懶載入 rlottie_python，逐幀串流寫入 FFmpeg rawvideo pipe，避免所有影格同時駐留記憶體。
    """
    try:
        from rlottie_python import LottieAnimation  # 懶載入以節省待機 RAM
    except ImportError as e:
        raise WhatsAppConversionError(
            "伺服器未安裝 rlottie-python，暫時未能轉換 .tgs 向量動畫做 WhatsApp 貼圖"
        ) from e

    anim = None
    last_size = 0
    try:
        anim = LottieAnimation.from_tgs(str(src))
        total_frames = int(anim.lottie_animation_get_totalframe() or 0)
        src_fps = float(anim.lottie_animation_get_framerate() or 60.0)
        duration = float(anim.lottie_animation_get_duration() or 0.0)
        if total_frames <= 0:
            raise WhatsAppConversionError("TGS 動畫無有效影格")
        if duration <= 0:
            duration = total_frames / max(src_fps, 1.0)
        clip_duration = min(duration, 3.0)

        for attempt, (quality, fps_cap) in enumerate(ANIMATED_LADDER, start=1):
            target_fps = min(src_fps, float(fps_cap))
            out_frames = max(1, int(round(clip_duration * target_fps)))
            # 用 FFmpeg 經 stdin 接收 raw RGBA 影格，每次記憶體只保留 1 幀（512×512×4 = 1MB）
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                "-f", "rawvideo",
                "-pix_fmt", "rgba",
                "-s", f"{WA_STICKER_SIZE}x{WA_STICKER_SIZE}",
                "-r", f"{target_fps:.3f}",
                "-i", "pipe:0",
                "-vcodec", "libwebp",
                "-lossless", "0",
                "-compression_level", "4",
                "-q:v", str(quality),
                "-loop", "0",
                "-an",
                str(dst),
            ]
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            stderr_bytes = b""
            try:
                assert proc.stdin is not None
                for i in range(out_frames):
                    pos = i / max(out_frames - 1, 1) if out_frames > 1 else 0.0
                    # 按時間比例取樣至 clip_duration / duration
                    t_ratio = min(1.0, pos * (clip_duration / max(duration, 0.001)))
                    frame_idx = min(total_frames - 1, int(round(t_ratio * (total_frames - 1))))
                    frame_im = anim.render_pillow_frame(
                        frame_num=frame_idx,
                        width=WA_STICKER_SIZE,
                        height=WA_STICKER_SIZE,
                    )
                    if frame_im.mode != "RGBA":
                        converted = frame_im.convert("RGBA")
                        frame_im.close()
                        frame_im = converted
                    if frame_im.size != (WA_STICKER_SIZE, WA_STICKER_SIZE):
                        frame_im.thumbnail((WA_STICKER_SIZE, WA_STICKER_SIZE), Image.Resampling.LANCZOS)
                        canvas = Image.new("RGBA", (WA_STICKER_SIZE, WA_STICKER_SIZE), (0, 0, 0, 0))
                        canvas.paste(
                            frame_im,
                            ((WA_STICKER_SIZE - frame_im.width) // 2, (WA_STICKER_SIZE - frame_im.height) // 2),
                            frame_im,
                        )
                        frame_im.close()
                        frame_im = canvas
                    raw = frame_im.tobytes()
                    frame_im.close()
                    del frame_im
                    proc.stdin.write(raw)
                    del raw
                proc.stdin.flush()
                proc.stdin.close()
                proc.stdin = None
                _, stderr_bytes = proc.communicate(timeout=60)
            except Exception:
                proc.kill()
                proc.wait()
                raise

            if proc.returncode != 0:
                err_msg = stderr_bytes.decode("utf-8", errors="replace").strip()[-500:]
                raise WhatsAppConversionError(f"FFmpeg 編碼 TGS 失敗：{err_msg}")

            last_size = dst.stat().st_size
            logger.info(
                "WA TGS 第 %d 次：q=%d fps=%.1f → %.1fKB",
                attempt, quality, target_fps, last_size / 1024,
            )
            gc.collect()
            if last_size <= WA_ANIMATED_MAX_BYTES:
                return WaStickerFile(path=dst, is_animated=True, size_bytes=last_size)

        raise WhatsAppConversionError(
            f"TGS 動畫壓縮後仍超過 500KB（{last_size / 1024:.1f}KB）"
        )
    except WhatsAppConversionError:
        raise
    except Exception as e:
        raise WhatsAppConversionError(f"TGS 渲染失敗：{e}") from e
    finally:
        if anim is not None:
            try:
                anim.lottie_animation_destroy()
            except Exception:
                pass
            del anim
        gc.collect()


# ---------------------------------------------------------------------------
# 縮圖 tray.png（96×96 PNG 透明底 ≤ 50 KB）
# ---------------------------------------------------------------------------
def build_tray_icon(src: Path, dst: Path) -> Path:
    """
    由來源圖片或動畫 WebP 第一幀生成 WhatsApp tray.png：
    96×96 PNG、保持比例置中透明底、≤ 50 KB。
    """
    img: Image.Image | None = None
    canvas: Image.Image | None = None
    quantized: Image.Image | None = None
    try:
        with Image.open(src) as im:
            im.seek(0)
            img = im.convert("RGBA")

        img.thumbnail((WA_TRAY_SIZE, WA_TRAY_SIZE), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (WA_TRAY_SIZE, WA_TRAY_SIZE), (0, 0, 0, 0))
        offset = (
            (WA_TRAY_SIZE - img.width) // 2,
            (WA_TRAY_SIZE - img.height) // 2,
        )
        canvas.paste(img, offset, img)
        img.close()
        img = None

        canvas.save(dst, "PNG", optimize=True)
        if dst.stat().st_size <= WA_TRAY_MAX_BYTES:
            return dst

        # 若極複雜圖片超過 50KB，用保留透明嘅 FASTOCTREE 量化壓細
        for colors in (256, 128, 64, 32):
            quantized = canvas.quantize(colors=colors, method=Image.Quantize.FASTOCTREE)
            quantized.save(dst, "PNG", optimize=True)
            quantized.close()
            quantized = None
            if dst.stat().st_size <= WA_TRAY_MAX_BYTES:
                return dst

        raise WhatsAppConversionError(
            f"tray.png 超過 50KB（{dst.stat().st_size / 1024:.1f}KB）"
        )
    except OSError as e:
        raise WhatsAppConversionError(f"建立 tray.png 失敗：{e}") from e
    finally:
        if img is not None:
            img.close()
        if canvas is not None:
            canvas.close()
        if quantized is not None:
            quantized.close()
        del img, canvas, quantized
        gc.collect()


# ---------------------------------------------------------------------------
# .wastickers 扁平 ZIP 打包
# ---------------------------------------------------------------------------
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]+')
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 位元組上限安全截斷文字，避免切爛多字元 Unicode 或 Emoji。"""
    if max_bytes <= 0:
        return ""
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    out: list[str] = []
    used = 0
    for ch in text:
        ch_bytes = len(ch.encode("utf-8"))
        if used + ch_bytes > max_bytes:
            break
        out.append(ch)
        used += ch_bytes
    return "".join(out).rstrip(" ._")


def sanitize_filename(
    name: str, fallback: str = "stickers", max_bytes: int = 180
) -> str:
    """
    清理檔案系統唔安全嘅字元（保留中英文、Emoji、空格、括號與連字號），
    並控制 UTF-8 位元組長度以防止超出作業系統檔名上限。
    """
    cleaned = (name or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = _UNSAFE_FILENAME_RE.sub("_", cleaned)
    cleaned = re.sub(r"\.{2,}", "_", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = re.sub(r"(?:_ )+|(?: _)+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip(" ._")
    if not cleaned:
        cleaned = fallback
    cleaned = _truncate_utf8(cleaned, max_bytes) or fallback
    if cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"{cleaned}_pack"
    return cleaned


_sanitize_filename = sanitize_filename


def package_wastickers_zip(
    sticker_paths: Sequence[Path],
    output_zip: Path,
    title: str,
    author: str,
    tray_source: Path | None = None,
) -> Path:
    """
    將已轉好嘅 .webp（3–30 張）打包成扁平 ZIP 格式嘅 .wastickers 檔案：
      • title.txt
      • author.txt
      • tray.png (96×96 ≤ 50KB)
      • 01.webp .. 30.webp（全部位於根目錄，無子資料夾）
    """
    if not sticker_paths:
        raise WhatsAppConversionError("冇任何貼圖可以打包")
    if len(sticker_paths) > WA_MAX_PACK_SIZE:
        raise WhatsAppConversionError(
            f"單個 .wastickers 套件最多 {WA_MAX_PACK_SIZE} 張，收到 {len(sticker_paths)} 張"
        )

    tray_src = tray_source if (tray_source and tray_source.exists()) else sticker_paths[0]
    with tempfile.TemporaryDirectory(prefix="wa_tray_") as tray_dir:
        tray_path = Path(tray_dir) / "tray.png"
        try:
            build_tray_icon(tray_src, tray_path)
        except WhatsAppConversionError:
            if tray_src != sticker_paths[0]:
                logger.warning("原套件縮圖未能直接轉做 tray.png，改用第一張貼圖第一幀")
                build_tray_icon(sticker_paths[0], tray_path)
            else:
                raise

        with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("title.txt", (title or "Sticker Pack").strip().encode("utf-8"))
            zf.writestr("author.txt", (author or "StickerBot").strip().encode("utf-8"))
            zf.write(tray_path, arcname="tray.png")
            for idx, sp in enumerate(sticker_paths, start=1):
                zf.write(sp, arcname=f"{idx:02d}.webp")

    gc.collect()
    return output_zip


def build_wastickers_packs(
    stickers: Sequence[WaStickerFile],
    output_dir: Path,
    base_title: str,
    author: str,
    tray_source: Path | None = None,
    pad_short_packs: bool = True,
) -> list[WaPackArtifact]:
    """
    將已轉好嘅 WhatsApp 貼圖清單自動：
      1. 分離靜態同動態貼圖（混合套件自動加上 (Static) / (Animated) 標記）
      2. 智能分包（3–30 張，尾包絕不少於 3 張）
      3. 若某分類只得 1–2 張且 pad_short_packs=True，自動補齊至 3 張並記錄於 padded_from
      4. 打包成 .wastickers 扁平 ZIP
    """
    clean_base = (base_title or "").strip() or "Sticker Pack"
    static_items = [s for s in stickers if not s.is_animated]
    animated_items = [s for s in stickers if s.is_animated]
    has_both = bool(static_items and animated_items)

    groups: list[tuple[str, bool, list[WaStickerFile]]] = []
    if static_items:
        label = f"{clean_base} (Static)" if has_both else clean_base
        groups.append((label, False, static_items))
    if animated_items:
        label = f"{clean_base} (Animated)" if has_both else clean_base
        groups.append((label, True, animated_items))

    artifacts: list[WaPackArtifact] = []
    for group_title, is_animated, group_items in groups:
        padded_from: int | None = None
        working_items = list(group_items)
        if len(working_items) < WA_MIN_PACK_SIZE:
            if pad_short_packs:
                padded_from = len(working_items)
                working_items = pad_to_minimum(working_items, WA_MIN_PACK_SIZE)
            else:
                continue

        chunks = split_into_wa_packs(working_items)
        total_parts = len(chunks)
        for part_idx, chunk in enumerate(chunks, start=1):
            part_suffix = f" (Part {part_idx})" if total_parts > 1 else ""
            pack_title = f"{group_title}{part_suffix}"
            suffix_bytes = len(part_suffix.encode("utf-8"))
            safe_base = sanitize_filename(
                group_title, max_bytes=max(24, 180 - suffix_bytes)
            )
            zip_path = output_dir / f"{safe_base}{part_suffix}.wastickers"
            # 確保檔名唔會撞
            if zip_path.exists():
                zip_path = output_dir / f"{safe_base}_{part_idx}{part_suffix}.wastickers"

            # 第一包優先用原 pack thumbnail，其餘分包用該分包第一張
            chunk_tray = tray_source if (part_idx == 1 and tray_source) else chunk[0].path
            package_wastickers_zip(
                sticker_paths=[item.path for item in chunk],
                output_zip=zip_path,
                title=pack_title,
                author=author,
                tray_source=chunk_tray,
            )
            notes: list[str] = []
            if padded_from is not None:
                notes.append(
                    f"WhatsApp 規定每套最少 3 張貼圖，原本得 {padded_from} 張，已自動補齊至 3 張"
                )
            artifacts.append(
                WaPackArtifact(
                    path=zip_path,
                    title=pack_title,
                    author=author,
                    is_animated=is_animated,
                    sticker_count=len(chunk),
                    part_index=part_idx,
                    total_parts=total_parts,
                    padded_from=padded_from,
                    notes=notes,
                )
            )
    gc.collect()
    return artifacts


def convert_any_to_wa_webp(
    src: Path,
    fmt: str,
    dst: Path,
    max_duration: float = WA_MAX_ANIMATED_DURATION,
) -> WaStickerFile:
    """按格式分派轉成 WhatsApp 512×512 .webp（fmt: 'static' / 'video' / 'animated'）。"""
    if fmt == "static":
        return convert_static_to_wa_webp(src, dst)
    if fmt == "video":
        return convert_video_to_wa_webp(src, dst, max_duration=max_duration)
    if fmt == "animated":
        return convert_tgs_to_wa_webp(src, dst)
    raise WhatsAppConversionError(f"唔支援嘅貼圖格式：{fmt}")
