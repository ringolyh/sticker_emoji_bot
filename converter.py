"""
converter.py — 第 2 階段：下載並轉換 Sticker 做 Telegram Custom Emoji 格式。

支援三種格式（規格參考 https://core.telegram.org/stickers）：
  🎬 影片 (.webm)  → FFmpeg：100x100、VP9、透明背景置中補齊、無音軌、≤3 秒、≤30 FPS、< 64KB
  ✨ 向量 (.tgs)   → 保留向量 Lottie 格式：檢查 / 修正長度 ≤3 秒，gzip 後 ≤64KB
  🖼 靜態 (.webp)  → Pillow：縮放至 100x100，保持比例 + 透明背景置中

所有暫存檔放喺專案目錄下嘅 temp/<job_id>/，用完請呼叫 cleanup_job() 清理。
"""

from __future__ import annotations

import asyncio
import gc
import gzip
import json
import logging
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from PIL import Image

logger = logging.getLogger("sticker_bot.converter")

# ---------------------------------------------------------------------------
# 規格常數
# ---------------------------------------------------------------------------
EMOJI_SIZE = 100                 # Custom Emoji 必須係 100x100
STICKER_SIZE = 512               # 一般 TG Sticker 必須有一邊為 512px（用 512x512 透明置中）
MAX_FILE_BYTES = 64 * 1024       # Custom Emoji 64KB 上限
STICKER_STATIC_MAX_BYTES = 512 * 1024   # 一般 TG 靜態貼圖 512KB 上限
STICKER_VIDEO_MAX_BYTES = 256 * 1024    # 一般 TG 影片貼圖 256KB 上限
MAX_DURATION = 3.0               # 秒
MAX_VIDEO_FPS = 30
TGS_CANVAS = 512                 # TGS（Lottie）官方 canvas 尺寸，向量會由 Telegram 自動縮放

TEMP_ROOT = Path(__file__).resolve().parent / "temp"

# WebM 超出 64KB 時逐級降低畫質 / bitrate 重試：(crf, 目標 bitrate, fps 上限)
VIDEO_ATTEMPTS: list[tuple[int, str, int]] = [
    (30, "160k", 30),
    (36, "120k", 30),
    (42, "90k", 30),
    (48, "60k", 30),
    (52, "45k", 24),
    (56, "30k", 20),
    (63, "20k", 15),
]

# 一般 TG 影片貼圖（512×512 ≤ 256KB）重試設定：(crf, 目標 bitrate, fps 上限)
STICKER_VIDEO_ATTEMPTS: list[tuple[int, str, int]] = [
    (30, "550k", 30),
    (36, "400k", 30),
    (42, "300k", 24),
    (48, "220k", 20),
    (54, "150k", 15),
    (60, "100k", 12),
]

FORMAT_EXT = {"video": ".webm", "animated": ".tgs", "static": ".webp"}


class ConversionError(Exception):
    """轉檔失敗（例如 FFmpeg 出錯、檔案損壞、壓唔細過 64KB）。"""


@dataclass
class ConversionResult:
    """單張貼圖轉檔結果。"""

    fmt: str                         # video / animated / static
    path: Path
    size_bytes: int
    width: int
    height: int
    duration: float | None = None    # 秒（靜態圖為 None）
    notes: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)

    @property
    def size_kb(self) -> float:
        return self.size_bytes / 1024

    @property
    def ok(self) -> bool:
        return not self.issues


# ---------------------------------------------------------------------------
# 暫存資料夾管理
# ---------------------------------------------------------------------------
def create_job_dir() -> Path:
    """喺 temp/ 底下開一個獨立工作資料夾，避免多個用戶同時轉檔時撞名。"""
    job_dir = TEMP_ROOT / uuid.uuid4().hex[:12]
    job_dir.mkdir(parents=True, exist_ok=True)
    return job_dir


def cleanup_job(job_dir: Path) -> None:
    """刪除單一工作資料夾（只容許刪 temp/ 入面嘅嘢，防止誤刪）。"""
    job_dir = Path(job_dir).resolve()
    if TEMP_ROOT.resolve() not in job_dir.parents:
        logger.warning("拒絕刪除 temp/ 以外嘅路徑：%s", job_dir)
        return
    shutil.rmtree(job_dir, ignore_errors=True)
    logger.info("已清理暫存：%s", job_dir.name)


def cleanup_all_temp() -> None:
    """清空整個 temp/（例如 Bot 啟動時清走上次殘留嘅檔案）。"""
    if TEMP_ROOT.exists():
        for child in TEMP_ROOT.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)


def check_ffmpeg() -> bool:
    """確認系統有 ffmpeg 同 ffprobe。"""
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


# ---------------------------------------------------------------------------
# 下載
# ---------------------------------------------------------------------------
async def download_sticker(bot, sticker, job_dir: Path, index: int) -> tuple[Path, str]:
    """
    由 Telegram 下載貼圖原檔。

    參數 bot / sticker 分別係 telegram.Bot 同 telegram.Sticker。
    回傳 (原檔路徑, 格式)。
    """
    if sticker.is_video:
        fmt = "video"
    elif sticker.is_animated:
        fmt = "animated"
    else:
        fmt = "static"

    src = job_dir / f"{index:03d}_src{FORMAT_EXT[fmt]}"
    tg_file = await bot.get_file(sticker.file_id)
    await tg_file.download_to_drive(custom_path=src)
    return src, fmt


async def download_and_convert(bot, sticker, job_dir: Path, index: int) -> ConversionResult:
    """下載 + 轉換一張貼圖（轉檔喺背景 thread 執行，唔會卡住 Bot）。"""
    src, fmt = await download_sticker(bot, sticker, job_dir, index)
    return await asyncio.to_thread(convert_file, src, fmt, job_dir, index)


# ---------------------------------------------------------------------------
# 轉換入口
# ---------------------------------------------------------------------------
def convert_file(src: Path, fmt: str, job_dir: Path, index: int = 0) -> ConversionResult:
    """按格式分派去對應嘅轉換函數，並喺最後驗證規格。"""
    if fmt == "video":
        result = convert_webm(src, job_dir / f"{index:03d}_emoji.webm")
    elif fmt == "animated":
        result = convert_tgs(src, job_dir / f"{index:03d}_emoji.tgs")
    elif fmt == "static":
        result = convert_webp(src, job_dir / f"{index:03d}_emoji.webp")
    else:
        raise ConversionError(f"唔支援嘅格式：{fmt}")
    result.issues = validate(result)
    return result


def validate(result: ConversionResult) -> list[str]:
    """檢查轉檔結果係咪符合 Custom Emoji 規格，回傳問題清單（空 = 合格）。"""
    issues: list[str] = []
    expected = TGS_CANVAS if result.fmt == "animated" else EMOJI_SIZE
    if (result.width, result.height) != (expected, expected):
        issues.append(f"尺寸應為 {expected}x{expected}，實際 {result.width}x{result.height}")
    if result.fmt in ("video", "animated") and result.size_bytes > MAX_FILE_BYTES:
        issues.append(f"檔案 {result.size_kb:.1f}KB 超過 64KB")
    if result.duration is not None and result.duration > MAX_DURATION + 0.05:
        issues.append(f"長度 {result.duration:.2f}s 超過 3 秒")
    return issues


# ---------------------------------------------------------------------------
# 🎬 影片 .webm（FFmpeg）
# ---------------------------------------------------------------------------
def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise ConversionError(f"{cmd[0]} 失敗：{proc.stderr.strip()[-500:]}")
    return proc


def probe_video(path: Path) -> dict:
    """用 ffprobe 讀取影片資料：codec、尺寸、FPS、長度、有冇音軌。"""
    proc = _run([
        "ffprobe", "-v", "error",
        "-show_entries", "stream=codec_type,codec_name,width,height,r_frame_rate:format=duration",
        "-of", "json", str(path),
    ])
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        raise ConversionError("搵唔到影片串流")

    try:
        fps = float(Fraction(video.get("r_frame_rate", "0/1")))
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    try:
        duration = float(data.get("format", {}).get("duration", 0))
    except (TypeError, ValueError):
        duration = 0.0

    return {
        "codec": video.get("codec_name", ""),
        "width": int(video.get("width", 0)),
        "height": int(video.get("height", 0)),
        "fps": fps,
        "duration": duration,
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
    }


def convert_webm(src: Path, dst: Path) -> ConversionResult:
    """
    WebM → 100x100 VP9 Custom Emoji。
    - 保持比例縮放，透明背景置中補齊
    - 移除音軌、最長 3 秒、FPS ≤ 30
    - 超過 64KB 就逐級降 bitrate / 畫質 / FPS 重試
    """
    info = probe_video(src)

    # FFmpeg 內建 vp8/vp9 decoder 會丟失 alpha 通道，要指定 libvpx 先保留到透明
    input_decoder: list[str] = []
    if info["codec"] == "vp9":
        input_decoder = ["-c:v", "libvpx-vp9"]
    elif info["codec"] == "vp8":
        input_decoder = ["-c:v", "libvpx"]

    src_fps = info["fps"] or MAX_VIDEO_FPS
    last_size = 0

    for attempt, (crf, bitrate, fps_cap) in enumerate(VIDEO_ATTEMPTS, start=1):
        target_fps = min(src_fps, fps_cap)
        vf = (
            f"fps={target_fps:.3f},"
            "format=yuva420p,"
            f"scale={EMOJI_SIZE}:{EMOJI_SIZE}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={EMOJI_SIZE}:{EMOJI_SIZE}:(ow-iw)/2:(oh-ih)/2:color=black@0"
        )
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            *input_decoder, "-i", str(src),
            "-t", f"{MAX_DURATION}",
            "-an",                                   # 移除音軌
            "-vf", vf,
            "-c:v", "libvpx-vp9",
            "-pix_fmt", "yuva420p",                  # 保留透明
            "-crf", str(crf), "-b:v", bitrate,       # constrained quality
            "-maxrate", bitrate, "-bufsize", bitrate,
            "-auto-alt-ref", "0",                    # alpha 編碼需要關閉 alt-ref
            "-deadline", "good", "-cpu-used", "2", "-row-mt", "1",
            "-metadata", "title=", "-map_metadata", "-1",
            str(dst),
        ]
        _run(cmd)
        last_size = dst.stat().st_size
        logger.info(
            "webm 第 %d 次：crf=%d bitrate=%s fps=%.0f → %.1fKB",
            attempt, crf, bitrate, target_fps, last_size / 1024,
        )
        if last_size <= MAX_FILE_BYTES:
            out = probe_video(dst)
            notes = [f"VP9 crf={crf} / {bitrate} / {target_fps:.0f}fps"]
            if attempt > 1:
                notes.append(f"為壓細檔案重試咗 {attempt - 1} 次")
            if info["duration"] > MAX_DURATION:
                notes.append(f"原片 {info['duration']:.1f}s 已截至 3 秒")
            if info["has_audio"]:
                notes.append("已移除音軌")
            return ConversionResult(
                fmt="video", path=dst, size_bytes=last_size,
                width=out["width"], height=out["height"],
                duration=out["duration"], notes=notes,
                issues=["仍然有音軌"] if out["has_audio"] else [],
            )

    raise ConversionError(
        f"試咗 {len(VIDEO_ATTEMPTS)} 種設定仍然壓唔細過 64KB（最後 {last_size / 1024:.1f}KB）"
    )


# ---------------------------------------------------------------------------
# ✨ 向量 .tgs（Lottie，保留向量）
# ---------------------------------------------------------------------------
def convert_tgs(src: Path, dst: Path) -> ConversionResult:
    """
    TGS 本身係 gzip 壓縮嘅 Lottie JSON，向量可無損縮放，所以唔轉做點陣圖。
    只做：讀取 / 驗證、長度超過 3 秒就截短、用最高壓縮率重新 gzip。
    """
    try:
        raw = gzip.decompress(src.read_bytes())
        anim = json.loads(raw)
    except (OSError, json.JSONDecodeError) as e:
        raise ConversionError(f"TGS 檔案損壞：{e}") from e

    notes: list[str] = ["保留向量格式 (Lottie)"]
    fr = float(anim.get("fr", 60) or 60)
    ip = float(anim.get("ip", 0))
    op = float(anim.get("op", ip))
    duration = (op - ip) / fr

    if duration > MAX_DURATION:
        anim["op"] = ip + MAX_DURATION * fr
        duration = MAX_DURATION
        notes.append("動畫超過 3 秒，已截短")

    # 緊湊 JSON + 最高 gzip 壓縮
    payload = json.dumps(anim, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    data = gzip.compress(payload, compresslevel=9, mtime=0)
    if len(data) > src.stat().st_size and "已截短" not in " ".join(notes):
        data = src.read_bytes()  # 原檔已經較細，直接沿用
    dst.write_bytes(data)

    return ConversionResult(
        fmt="animated", path=dst, size_bytes=len(data),
        width=int(anim.get("w", 0)), height=int(anim.get("h", 0)),
        duration=duration, notes=notes,
    )


# ---------------------------------------------------------------------------
# 🖼 靜態 .webp（Pillow）
# ---------------------------------------------------------------------------
def convert_webp(src: Path, dst: Path) -> ConversionResult:
    """縮放至 100x100：保持比例，透明背景置中補齊。"""
    img: Image.Image | None = None
    canvas: Image.Image | None = None
    try:
        try:
            with Image.open(src) as im:
                im.seek(0)
                img = im.convert("RGBA")
        except OSError as e:
            raise ConversionError(f"圖片讀取失敗：{e}") from e

        img.thumbnail((EMOJI_SIZE, EMOJI_SIZE), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (EMOJI_SIZE, EMOJI_SIZE), (0, 0, 0, 0))
        offset = ((EMOJI_SIZE - img.width) // 2, (EMOJI_SIZE - img.height) // 2)
        canvas.paste(img, offset, img)
        img.close()
        img = None

        canvas.save(dst, "WEBP", lossless=True, method=6)
        notes = ["WEBP 無損 + 透明背景"]
        # 靜態 emoji 冇硬性 64KB 限制，但盡量保持細檔；過大就改用有損壓縮
        if dst.stat().st_size > MAX_FILE_BYTES:
            canvas.save(dst, "WEBP", quality=90, method=6)
            notes = ["WEBP 有損 q90 + 透明背景"]

        width, height = canvas.size
        return ConversionResult(
            fmt="static", path=dst, size_bytes=dst.stat().st_size,
            width=width, height=height, notes=notes,
        )
    finally:
        if img is not None:
            img.close()
        if canvas is not None:
            canvas.close()
        del img, canvas
        gc.collect()


# ---------------------------------------------------------------------------
# 🎨 一般 TG Sticker（512×512 靜態 .webp / 512px 影片 .webm ≤ 256KB）
# ---------------------------------------------------------------------------
def convert_image_to_tg_sticker(src: Path, dst: Path) -> ConversionResult:
    """
    將圖片轉成一般 Telegram Sticker：512×512 透明置中 .webp，≤ 512KB。
    """
    img: Image.Image | None = None
    canvas: Image.Image | None = None
    try:
        try:
            with Image.open(src) as im:
                im.seek(0)
                img = im.convert("RGBA")
        except OSError as e:
            raise ConversionError(f"圖片讀取失敗：{e}") from e

        img.thumbnail((STICKER_SIZE, STICKER_SIZE), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (STICKER_SIZE, STICKER_SIZE), (0, 0, 0, 0))
        offset = ((STICKER_SIZE - img.width) // 2, (STICKER_SIZE - img.height) // 2)
        canvas.paste(img, offset, img)
        img.close()
        img = None

        canvas.save(dst, "WEBP", lossless=True, method=6)
        notes = ["TG Sticker 512×512 WEBP 無損"]
        if dst.stat().st_size > STICKER_STATIC_MAX_BYTES:
            for q in (90, 80, 70, 60, 50):
                canvas.save(dst, "WEBP", quality=q, method=6)
                if dst.stat().st_size <= STICKER_STATIC_MAX_BYTES:
                    notes = [f"TG Sticker 512×512 WEBP q{q}"]
                    break

        size_bytes = dst.stat().st_size
        issues = (
            [f"靜態貼圖 {size_bytes / 1024:.1f}KB 超過 512KB"]
            if size_bytes > STICKER_STATIC_MAX_BYTES
            else []
        )
        return ConversionResult(
            fmt="static",
            path=dst,
            size_bytes=size_bytes,
            width=STICKER_SIZE,
            height=STICKER_SIZE,
            notes=notes,
            issues=issues,
        )
    finally:
        if img is not None:
            img.close()
        if canvas is not None:
            canvas.close()
        del img, canvas
        gc.collect()


def convert_video_to_tg_sticker(src: Path, dst: Path) -> ConversionResult:
    """
    將影片轉成一般 Telegram 影片貼圖：
    512×512（一邊 512px、透明置中）、VP9 .webm、無音軌、≤3 秒、≤30fps、≤256KB。
    """
    info = probe_video(src)
    input_decoder: list[str] = []
    if info["codec"] == "vp9":
        input_decoder = ["-c:v", "libvpx-vp9"]
    elif info["codec"] == "vp8":
        input_decoder = ["-c:v", "libvpx"]

    src_fps = info["fps"] or MAX_VIDEO_FPS
    last_size = 0

    try:
        for attempt, (crf, bitrate, fps_cap) in enumerate(STICKER_VIDEO_ATTEMPTS, start=1):
            target_fps = min(src_fps, fps_cap)
            vf = (
                f"fps={target_fps:.3f},"
                "format=yuva420p,"
                f"scale={STICKER_SIZE}:{STICKER_SIZE}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"pad={STICKER_SIZE}:{STICKER_SIZE}:(ow-iw)/2:(oh-ih)/2:color=black@0"
            )
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                *input_decoder, "-i", str(src),
                "-t", f"{MAX_DURATION}",
                "-an",
                "-vf", vf,
                "-c:v", "libvpx-vp9",
                "-pix_fmt", "yuva420p",
                "-crf", str(crf), "-b:v", bitrate,
                "-maxrate", bitrate, "-bufsize", bitrate,
                "-auto-alt-ref", "0",
                "-deadline", "good", "-cpu-used", "2", "-row-mt", "1",
                "-metadata", "title=", "-map_metadata", "-1",
                str(dst),
            ]
            _run(cmd)
            last_size = dst.stat().st_size
            logger.info(
                "TG 影片貼圖第 %d 次：crf=%d bitrate=%s fps=%.0f → %.1fKB",
                attempt, crf, bitrate, target_fps, last_size / 1024,
            )
            if last_size <= STICKER_VIDEO_MAX_BYTES:
                out = probe_video(dst)
                notes = [f"TG Sticker VP9 crf={crf} / {bitrate} / {target_fps:.0f}fps"]
                return ConversionResult(
                    fmt="video",
                    path=dst,
                    size_bytes=last_size,
                    width=out["width"],
                    height=out["height"],
                    duration=out["duration"],
                    notes=notes,
                    issues=["仍然有音軌"] if out["has_audio"] else [],
                )

        raise ConversionError(
            f"試咗 {len(STICKER_VIDEO_ATTEMPTS)} 種設定仍然壓唔細過 256KB（最後 {last_size / 1024:.1f}KB）"
        )
    finally:
        gc.collect()

