"""
modules/animator.py — 靜態貼圖自動轉動態（「郁吓郁吓」效果）模組。

支援三種無縫循環（14 幀 @ 14fps = 1.0 秒）動畫效果：
  • wiggle（搖擺郁動）：±7° 正弦波左右搖擺 + 輕微上下浮動
  • bounce（Q彈跳動）：底部彈跳 + 落地壓扁／起跳拉長（squash & stretch）
  • pulse （心跳放大）：雙重心跳彈跳縮放

記憶體紀律：
  • 每次透過 stdin pipe 串流寫入 1 幀 RGBA 影格入 FFmpeg，唔會把多幀同時放喺記憶體
  • 自動逐級壓縮以確保完全符合：
      - TG Custom Emoji：100×100 VP9 yuva420p，≤ 64 KB
      - TG Sticker：512×512 VP9 yuva420p，≤ 256 KB
      - WhatsApp：512×512 libwebp -loop 0 -an，≤ 500 KB
"""

from __future__ import annotations

import gc
import logging
import math
import subprocess
from pathlib import Path
from typing import Callable

from PIL import Image

import converter
from modules import wa_converter

logger = logging.getLogger("sticker_bot.animator")

ANIM_FRAMES = 14
ANIM_FPS = 14
ANIM_MARGIN_RATIO = 0.10        # 四邊保留 10% 安全邊距，防止搖擺／跳動／放大時裁邊
ANIM_MODES: tuple[str, ...] = ("static", "wiggle", "bounce", "pulse")

EMOJI_VP9_ATTEMPTS: tuple[tuple[int, str], ...] = (
    (28, "250k"),
    (34, "160k"),
    (40, "100k"),
    (48, "60k"),
    (55, "35k"),
    (62, "20k"),
)

STICKER_VP9_ATTEMPTS: tuple[tuple[int, str], ...] = (
    (30, "550k"),
    (36, "380k"),
    (42, "260k"),
    (48, "180k"),
    (55, "120k"),
    (62, "80k"),
)

WA_WEBP_QUALITY_LADDER: tuple[int, ...] = (75, 55, 40, 25, 15)


class AnimatorError(Exception):
    """貼圖動畫生成或編碼失敗。"""


# ---------------------------------------------------------------------------
# 影格渲染工具
# ---------------------------------------------------------------------------
def _prepare_base_rgba(src: Path, canvas_size: int) -> Image.Image:
    """開啟圖片、裁走空透明邊界，並以 Lanczos 等比縮放至 canvas_size 的 80% 內。"""
    rgba: Image.Image | None = None
    cropped: Image.Image | None = None
    try:
        with Image.open(src) as im:
            im.seek(0)
            rgba = im.convert("RGBA")

        alpha = rgba.getchannel("A")
        mask = alpha.point(lambda p: 255 if p > 8 else 0)
        bbox = mask.getbbox()
        alpha.close()
        mask.close()

        target = rgba
        if bbox:
            cropped = rgba.crop(bbox)
            target = cropped

        inner_max = max(1, int(round(canvas_size * (1.0 - 2.0 * ANIM_MARGIN_RATIO))))
        scale = min(inner_max / max(1, target.width), inner_max / max(1, target.height))
        new_w = max(1, min(inner_max, int(round(target.width * scale))))
        new_h = max(1, min(inner_max, int(round(target.height * scale))))
        return target.resize((new_w, new_h), Image.Resampling.LANCZOS)
    except OSError as e:
        raise AnimatorError(f"讀取來源圖片失敗：{e}") from e
    finally:
        if cropped is not None:
            cropped.close()
        if rgba is not None:
            rgba.close()
        del cropped, rgba


def _pdist(p: float, center: float) -> float:
    """圓周距離 [0, 0.5]，確保循環動畫頭尾無縫銜接。"""
    d = abs(p - center)
    return min(d, 1.0 - d)


def render_animation_frame(
    subject: Image.Image,
    canvas_size: int,
    mode: str,
    frame_idx: int,
    total_frames: int = ANIM_FRAMES,
) -> Image.Image:
    """根據指定模式（wiggle / bounce / pulse）渲染單張 RGBA 透明背景影格。"""
    if mode not in ("wiggle", "bounce", "pulse"):
        raise AnimatorError(f"唔支援嘅動畫模式：{mode}")

    phase = (frame_idx % max(1, total_frames)) / float(max(1, total_frames))
    canvas = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    transformed: Image.Image | None = None

    try:
        if mode == "wiggle":
            angle = 7.0 * math.sin(2.0 * math.pi * phase)
            dy = int(round(-canvas_size * 0.015 * abs(math.sin(2.0 * math.pi * phase))))
            transformed = subject.rotate(
                angle,
                resample=Image.Resampling.BICUBIC,
                expand=True,
            )
            ox = (canvas_size - transformed.width) // 2
            oy = (canvas_size - transformed.height) // 2 + dy
            canvas.paste(transformed, (ox, oy), transformed)
            return canvas

        if mode == "bounce":
            b = abs(math.sin(math.pi * phase))
            sx = 1.0 + 0.08 * (1.0 - b) - 0.04 * b
            sy = 1.0 - 0.08 * (1.0 - b) + 0.05 * b
            nw = max(1, int(round(subject.width * sx)))
            nh = max(1, int(round(subject.height * sy)))
            transformed = subject.resize((nw, nh), Image.Resampling.LANCZOS)

            base_bottom = canvas_size - max(1, int(round(canvas_size * ANIM_MARGIN_RATIO)))
            jump_px = int(round(canvas_size * 0.09 * b))
            oy = max(0, min(canvas_size - nh, base_bottom - nh - jump_px))
            ox = (canvas_size - nw) // 2
            canvas.paste(transformed, (ox, oy), transformed)
            return canvas

        # mode == "pulse"
        beat = (
            math.exp(-(_pdist(phase, 0.22) / 0.10) ** 2)
            + 0.65 * math.exp(-(_pdist(phase, 0.45) / 0.10) ** 2)
        )
        scale = 0.95 + 0.12 * beat
        nw = max(1, min(canvas_size, int(round(subject.width * scale))))
        nh = max(1, min(canvas_size, int(round(subject.height * scale))))
        transformed = subject.resize((nw, nh), Image.Resampling.LANCZOS)
        ox = (canvas_size - nw) // 2
        oy = (canvas_size - nh) // 2
        canvas.paste(transformed, (ox, oy), transformed)
        return canvas
    finally:
        if transformed is not None:
            transformed.close()
        del transformed


# ---------------------------------------------------------------------------
# FFmpeg RawRGBA Pipe 串流編碼
# ---------------------------------------------------------------------------
def _stream_frames_to_ffmpeg(
    subject: Image.Image,
    canvas_size: int,
    mode: str,
    ffmpeg_output_args: list[str],
    dst: Path,
) -> None:
    """逐幀生成並透過 stdin pipe 傳給 FFmpeg，單次最多只佔 1 幀 RGBA 記憶體。"""
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "rawvideo",
        "-pix_fmt", "rgba",
        "-s", f"{canvas_size}x{canvas_size}",
        "-r", str(ANIM_FPS),
        "-i", "pipe:0",
        *ffmpeg_output_args,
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
        for idx in range(ANIM_FRAMES):
            frame_im = render_animation_frame(subject, canvas_size, mode, idx, ANIM_FRAMES)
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
        raise AnimatorError(f"FFmpeg 編碼失敗：{err_msg}")


def _encode_vp9_loop(
    src: Path,
    dst: Path,
    mode: str,
    canvas_size: int,
    attempts: tuple[tuple[int, str], ...],
    max_bytes: int,
    label: str,
) -> converter.ConversionResult:
    subject: Image.Image | None = None
    last_size = 0
    try:
        subject = _prepare_base_rgba(src, canvas_size)
        for attempt_no, (crf, bitrate) in enumerate(attempts, start=1):
            out_args = [
                "-t", f"{converter.SAFE_MAX_DURATION:.1f}",
                "-an",
                "-c:v", "libvpx-vp9",
                "-pix_fmt", "yuva420p",
                "-crf", str(crf),
                "-b:v", bitrate,
                "-maxrate", bitrate,
                "-bufsize", bitrate,
                "-auto-alt-ref", "0",
                "-deadline", "good",
                "-cpu-used", "2",
                "-row-mt", "1",
                "-metadata", "title=",
                "-map_metadata", "-1",
            ]
            _stream_frames_to_ffmpeg(subject, canvas_size, mode, out_args, dst)
            last_size = dst.stat().st_size
            logger.info(
                "%s (%s) 第 %d 次：crf=%d bitrate=%s → %.1fKB",
                label, mode, attempt_no, crf, bitrate, last_size / 1024,
            )
            if last_size <= max_bytes:
                info = converter.probe_video(dst)
                notes = [f"自動動畫 {mode} / VP9 crf={crf} {bitrate} {ANIM_FPS}fps"]
                issues: list[str] = []
                if info["has_audio"]:
                    issues.append("仍然有音軌")
                if info["duration"] > converter.VALIDATED_MAX_DURATION:
                    issues.append(
                        f"長度 {info['duration']:.3f}s 超過安全上限 {converter.VALIDATED_MAX_DURATION:.2f}s"
                    )
                res = converter.ConversionResult(
                    fmt="video",
                    path=dst,
                    size_bytes=last_size,
                    width=info["width"],
                    height=info["height"],
                    duration=info["duration"],
                    notes=notes,
                    issues=issues,
                )
                return res

        raise AnimatorError(
            f"{label} 壓縮後仍超過 {max_bytes // 1024}KB（最後 {last_size / 1024:.1f}KB）"
        )
    finally:
        if subject is not None:
            subject.close()
        del subject
        gc.collect()


def animate_to_tg_emoji(src: Path, dst: Path, mode: str) -> converter.ConversionResult:
    """將靜態圖轉成 100×100 TG Custom Emoji 循環動畫 .webm（≤ 64KB）。"""
    res = _encode_vp9_loop(
        src=src,
        dst=dst,
        mode=mode,
        canvas_size=converter.EMOJI_SIZE,
        attempts=EMOJI_VP9_ATTEMPTS,
        max_bytes=converter.MAX_FILE_BYTES,
        label="動態 Custom Emoji",
    )
    res.issues.extend(converter.validate(res))
    if res.issues:
        raise AnimatorError("；".join(res.issues))
    return res


def animate_to_tg_sticker(src: Path, dst: Path, mode: str) -> converter.ConversionResult:
    """將靜態圖轉成 512×512 TG Sticker 循環動畫 .webm（≤ 256KB）。"""
    return _encode_vp9_loop(
        src=src,
        dst=dst,
        mode=mode,
        canvas_size=converter.STICKER_SIZE,
        attempts=STICKER_VP9_ATTEMPTS,
        max_bytes=converter.STICKER_VIDEO_MAX_BYTES,
        label="動態 TG Sticker",
    )


def animate_to_wa_webp(src: Path, dst: Path, mode: str) -> wa_converter.WaStickerFile:
    """將靜態圖轉成 512×512 WhatsApp 動態 .webp（-loop 0 -an，≤ 500KB）。"""
    subject: Image.Image | None = None
    last_size = 0
    try:
        subject = _prepare_base_rgba(src, wa_converter.WA_STICKER_SIZE)
        for attempt_no, quality in enumerate(WA_WEBP_QUALITY_LADDER, start=1):
            out_args = [
                "-an",
                "-vcodec", "libwebp",
                "-lossless", "0",
                "-compression_level", "4",
                "-q:v", str(quality),
                "-loop", "0",
            ]
            _stream_frames_to_ffmpeg(
                subject, wa_converter.WA_STICKER_SIZE, mode, out_args, dst
            )
            last_size = dst.stat().st_size
            logger.info(
                "動態 WA WebP (%s) 第 %d 次：q=%d → %.1fKB",
                mode, attempt_no, quality, last_size / 1024,
            )
            if last_size <= wa_converter.WA_ANIMATED_MAX_BYTES:
                return wa_converter.WaStickerFile(
                    path=dst, is_animated=True, size_bytes=last_size
                )

        raise AnimatorError(
            f"動態 WA WebP 壓縮後仍超過 500KB（最後 {last_size / 1024:.1f}KB）"
        )
    finally:
        if subject is not None:
            subject.close()
        del subject
        gc.collect()
