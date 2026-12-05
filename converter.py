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
import bisect
import gc
import gzip
import json
import logging
import math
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
MAX_DURATION = 3.0               # 秒（Telegram 規範上限）
SAFE_MAX_DURATION = 2.9          # FFmpeg 硬性輸出上限（預留 0.1s 避開進位誤差變成 3.01–3.04s）
SPEEDUP_TARGET_DURATION = 2.85   # 2.9s–6.0s 來源自動輕微加速後嘅目標秒數
SPEEDUP_MAX_SOURCE_DURATION = 6.0  # 超過 6.0s 直接截短
VALIDATED_MAX_DURATION = 2.95    # 嚴格驗證輸出 .webm 不可超過此秒數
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
    if result.duration is not None:
        if result.fmt == "video" and result.duration > VALIDATED_MAX_DURATION:
            issues.append(
                f"長度 {result.duration:.3f}s 超過安全上限 {VALIDATED_MAX_DURATION:.2f}s"
            )
        elif result.fmt == "animated" and result.duration > MAX_DURATION + 0.001:
            issues.append(f"長度 {result.duration:.2f}s 超過 3 秒")
    return issues


# ---------------------------------------------------------------------------
# 🎬 影片 .webm（FFmpeg）與時長安全控制
# ---------------------------------------------------------------------------
def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise ConversionError(f"{cmd[0]} 失敗：{proc.stderr.strip()[-500:]}")
    return proc


def _parse_duration_tag(raw: str | None) -> float:
    """解析 ffprobe DURATION tag（支援 'HH:MM:SS.ffffff' 或秒數浮點字串）。"""
    if not raw:
        return 0.0
    text = str(raw).strip()
    if not text or text.upper() == "N/A":
        return 0.0
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    parts = text.split(":")
    if len(parts) == 3:
        try:
            hh = float(parts[0])
            mm = float(parts[1])
            ss = float(parts[2])
            return max(0.0, hh * 3600.0 + mm * 60.0 + ss)
        except ValueError:
            return 0.0
    return 0.0


def _read_webp_frame_durations_ms(path: Path) -> list[int]:
    """從 RIFF WebP ANMF chunks 直接讀取每幀毫秒數（零像素解碼開銷，避免 Pillow 未 load() 時讀唔到 duration）。"""
    try:
        with path.open("rb") as fh:
            header = fh.read(12)
            if len(header) < 12 or header[:4] != b"RIFF" or header[8:12] != b"WEBP":
                return []
            durations: list[int] = []
            while True:
                ch = fh.read(8)
                if len(ch) < 8:
                    break
                cid = ch[:4]
                sz = int.from_bytes(ch[4:8], "little")
                if cid == b"ANMF" and sz >= 16:
                    anmf_hdr = fh.read(16)
                    if len(anmf_hdr) < 16:
                        break
                    dur_ms = int.from_bytes(anmf_hdr[12:15], "little")
                    durations.append(max(20, dur_ms))
                    skip = sz - 16 + (sz & 1)
                else:
                    skip = sz + (sz & 1)
                if skip > 0:
                    fh.seek(skip, 1)
            return durations
    except OSError:
        return []


def measure_pillow_animation_duration(path: Path) -> float:
    """用 RIFF ANMF / Pillow 累計 GIF、APNG 與動態 WebP 所有影格 delay，回傳實際總秒數。"""
    webp_durs = _read_webp_frame_durations_ms(path)
    if webp_durs:
        return sum(webp_durs) / 1000.0

    total_ms = 0.0
    try:
        with Image.open(path) as im:
            n_frames = max(1, int(getattr(im, "n_frames", 1)))
            fmt_upper = (im.format or "").upper()
            default_ms = 100.0 if fmt_upper == "GIF" else 80.0
            for idx in range(n_frames):
                im.seek(idx)
                if fmt_upper == "WEBP" and "duration" not in im.info:
                    im.load()
                dur = float(im.info.get("duration", 0) or default_ms)
                total_ms += max(20.0, dur)
    except OSError:
        return 0.0
    return total_ms / 1000.0


def _is_animated_webp(path: Path) -> bool:
    """檢查檔案係咪多幀動態 WebP（FFmpeg 6.1 唔支援解碼動態 WebP）。"""
    try:
        with Image.open(path) as im:
            return (im.format or "").upper() == "WEBP" and getattr(im, "n_frames", 1) > 1
    except OSError:
        return False


def plan_tg_duration(src_duration: float) -> tuple[str, float, float]:
    """
    計算 Telegram `.webm` 時長策略：
      • ≤ 2.9s：原速保留（"keep", src_duration, 1.0）
      • 2.9s < dur ≤ 6.0s：輕微加速壓縮至 2.85s（"speedup", 2.85, src_duration / 2.85）
      • > 6.0s：直接截短並加上 -t 2.9（"trim", 2.9, 1.0）
    """
    dur = max(0.0, float(src_duration or 0.0))
    if dur <= SAFE_MAX_DURATION:
        return "keep", dur, 1.0
    if dur <= SPEEDUP_MAX_SOURCE_DURATION:
        return "speedup", SPEEDUP_TARGET_DURATION, dur / SPEEDUP_TARGET_DURATION
    return "trim", SAFE_MAX_DURATION, 1.0


def _probe_packet_duration(path: Path) -> float:
    """備援：如果 container header 冇 duration，從影片封包 PTS 計算總時長。"""
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "packet=pts_time,duration_time",
            "-of", "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 or not proc.stdout:
        return 0.0
    max_end = 0.0
    for line in proc.stdout.splitlines():
        cols = [c.strip() for c in line.split(",")]
        if not cols:
            continue
        try:
            pts = float(cols[0]) if cols[0] and cols[0] != "N/A" else 0.0
        except ValueError:
            pts = 0.0
        try:
            pkt_dur = float(cols[1]) if len(cols) > 1 and cols[1] and cols[1] != "N/A" else 0.0
        except ValueError:
            pkt_dur = 0.0
        if pts + pkt_dur > max_end:
            max_end = pts + pkt_dur
    return max_end


def probe_video(path: Path) -> dict:
    """用 ffprobe（及 Pillow / packet 備援）讀取影片資料：codec、尺寸、FPS、長度、有冇音軌。"""
    proc = _run([
        "ffprobe", "-v", "error",
        "-show_entries",
        "stream=codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,duration"
        ":stream_tags=DURATION:format=duration:format_tags=DURATION",
        "-of", "json", str(path),
    ])
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        raise ConversionError("搵唔到影片串流")

    fps = 0.0
    for fps_key in ("r_frame_rate", "avg_frame_rate"):
        raw_fps = video.get(fps_key)
        if not raw_fps:
            continue
        try:
            parsed_fps = float(Fraction(raw_fps))
            if parsed_fps > 0:
                fps = parsed_fps
                break
        except (ValueError, ZeroDivisionError):
            continue

    fmt_obj = data.get("format") or {}
    duration = _parse_duration_tag(fmt_obj.get("duration"))
    if duration <= 0:
        duration = _parse_duration_tag(video.get("duration"))
    if duration <= 0:
        duration = _parse_duration_tag((video.get("tags") or {}).get("DURATION"))
    if duration <= 0:
        duration = _parse_duration_tag((fmt_obj.get("tags") or {}).get("DURATION"))

    codec_name = video.get("codec_name", "")
    if duration <= 0 and (
        path.suffix.lower() in (".gif", ".webp", ".png", ".apng")
        or codec_name in ("gif", "apng")
    ):
        duration = measure_pillow_animation_duration(path)
    if duration <= 0:
        duration = _probe_packet_duration(path)

    return {
        "codec": codec_name,
        "width": int(video.get("width", 0)),
        "height": int(video.get("height", 0)),
        "fps": fps,
        "duration": duration,
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
    }


def convert_animated_webp_to_webm(
    src: Path, dst: Path, canvas_size: int = STICKER_SIZE
) -> Path:
    """
    用 Pillow 逐幀解碼動態 WebP 並經 pipe 轉成透明 VP9 .webm：
      • 總長 ≤ 2.9s：原速保留
      • 2.9s–6.0s：均勻加速壓縮至 2.85s（保留完整尾段動作）
      • > 6.0s：直接截短並加硬性上限 -t 2.9
    """
    anmf_durs = _read_webp_frame_durations_ms(src)
    with Image.open(src) as im:
        n_frames = max(1, int(getattr(im, "n_frames", 1)))
        cum_ms: list[int] = []
        running_ms = 0
        if len(anmf_durs) == n_frames:
            for d in anmf_durs:
                running_ms += max(20, d)
                cum_ms.append(running_ms)
        else:
            for idx in range(n_frames):
                im.seek(idx)
                if "duration" not in im.info:
                    im.load()
                dur = int(im.info.get("duration", 80) or 80)
                running_ms += max(20, dur)
                cum_ms.append(running_ms)

        total_ms = cum_ms[-1]
        total_sec = max(0.2, total_ms / 1000.0)
        dur_mode, target_sec, speed_factor = plan_tg_duration(total_sec)

        if dur_mode == "keep":
            src_span_ms = float(total_ms)
            out_sec = total_sec
        elif dur_mode == "speedup":
            src_span_ms = float(total_ms)
            out_sec = target_sec
        else:
            src_span_ms = SAFE_MAX_DURATION * 1000.0
            out_sec = SAFE_MAX_DURATION

        # 使用整數 fps ∈ [10, 30] 配合 floor 幀數同 -t 2.9，確保封裝時長 ≤ 2.95s
        out_fps = max(
            10,
            min(MAX_VIDEO_FPS, int(round((n_frames / total_sec) * speed_factor))),
        )
        out_frames = max(1, int(math.floor(out_sec * out_fps + 1e-6)))

        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-f", "rawvideo",
            "-pix_fmt", "rgba",
            "-s", f"{canvas_size}x{canvas_size}",
            "-r", str(out_fps),
            "-i", "pipe:0",
            "-t", f"{SAFE_MAX_DURATION:.1f}",
            "-an",
            "-c:v", "libvpx-vp9",
            "-pix_fmt", "yuva420p",
            "-crf", "24", "-b:v", "600k",
            "-auto-alt-ref", "0",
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
                if out_frames <= 1:
                    t_ms = 0.0
                elif dur_mode != "trim":
                    t_ms = (i / (out_frames - 1)) * max(0.0, src_span_ms - 1.0)
                else:
                    t_ms = (i / out_frames) * src_span_ms
                f_idx = min(n_frames - 1, bisect.bisect_right(cum_ms, t_ms))
                im.seek(f_idx)
                frame = im.convert("RGBA")
                frame.thumbnail((canvas_size, canvas_size), Image.Resampling.LANCZOS)
                canvas = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
                canvas.paste(
                    frame,
                    ((canvas_size - frame.width) // 2, (canvas_size - frame.height) // 2),
                    frame,
                )
                frame.close()
                raw = canvas.tobytes()
                canvas.close()
                del frame, canvas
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
            raise ConversionError(
                f"動態 WebP 解碼失敗：{stderr_bytes.decode('utf-8', errors='replace')[-400:]}"
            )
    gc.collect()
    return dst


def _encode_tg_video(
    src: Path,
    dst: Path,
    canvas_size: int,
    attempts: list[tuple[int, str, int]],
    max_bytes: int,
    label: str,
) -> ConversionResult:
    """
    統一處理 Telegram 動態貼圖 / Custom Emoji (.webm) 轉檔：
      • 支援動態 WebP / GIF / MP4 / WebM
      • 2.9s–6.0s 來源自動輕微加速壓縮至 2.85s（完整保留動作）
      • > 6.0s 來源直接截短
      • 所有 FFmpeg 輸出硬性加上 -t 2.9 並驗證實測時長 ≤ 2.95s
    """
    tmp_webp_webm: Path | None = None
    work_src = src
    orig_webp_dur: float | None = None

    try:
        if _is_animated_webp(src):
            orig_webp_dur = measure_pillow_animation_duration(src)
            tmp_webp_webm = dst.with_name(f".{dst.stem}_webp_norm.webm")
            convert_animated_webp_to_webm(src, tmp_webp_webm, canvas_size=canvas_size)
            work_src = tmp_webp_webm

        info = probe_video(work_src)
        input_decoder: list[str] = []
        if info["codec"] == "vp9":
            input_decoder = ["-c:v", "libvpx-vp9"]
        elif info["codec"] == "vp8":
            input_decoder = ["-c:v", "libvpx"]

        src_fps = info["fps"] or MAX_VIDEO_FPS
        src_dur = info["duration"]
        dur_mode, target_dur, speed_factor = plan_tg_duration(src_dur)
        if dur_mode == "speedup" and src_dur > 0:
            pts_filter = f"setpts=(PTS-STARTPTS)*{(target_dur / src_dur):.6f}"
        else:
            pts_filter = "setpts=PTS-STARTPTS"

        effective_fps = (src_fps * speed_factor) if dur_mode == "speedup" else src_fps
        last_size = 0

        for attempt, (crf, bitrate, fps_cap) in enumerate(attempts, start=1):
            # 整數 target_fps ∈ [10, fps_cap] 配合 -t 2.9 可保證進位後仍 ≤ 2.95s
            target_fps = max(10, min(fps_cap, int(round(effective_fps))))
            vf = (
                f"{pts_filter},"
                f"fps={target_fps},"
                "format=yuva420p,"
                f"scale={canvas_size}:{canvas_size}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"pad={canvas_size}:{canvas_size}:(ow-iw)/2:(oh-ih)/2:color=black@0"
            )
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                *input_decoder, "-i", str(work_src),
                "-t", f"{SAFE_MAX_DURATION:.1f}",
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
                "%s 第 %d 次：crf=%d bitrate=%s fps=%d dur_mode=%s → %.1fKB",
                label, attempt, crf, bitrate, target_fps, dur_mode, last_size / 1024,
            )
            if last_size <= max_bytes:
                out = probe_video(dst)
                notes = [f"VP9 crf={crf} / {bitrate} / {target_fps}fps"]
                if attempt > 1:
                    notes.append(f"為壓細檔案重試咗 {attempt - 1} 次")
                if orig_webp_dur is not None:
                    w_mode, w_target, _ = plan_tg_duration(orig_webp_dur)
                    if w_mode == "speedup":
                        notes.append(
                            f"原動態 WebP {orig_webp_dur:.2f}s 已加速壓縮至 {w_target:.2f}s"
                        )
                    elif w_mode == "trim":
                        notes.append(
                            f"原動態 WebP {orig_webp_dur:.2f}s 已截短至 {SAFE_MAX_DURATION:.1f}s"
                        )
                elif dur_mode == "speedup":
                    notes.append(
                        f"原片 {src_dur:.2f}s 已加速壓縮至 {SPEEDUP_TARGET_DURATION:.2f}s"
                    )
                elif dur_mode == "trim":
                    notes.append(f"原片 {src_dur:.2f}s 已截短至 {SAFE_MAX_DURATION:.1f}s")
                if info["has_audio"]:
                    notes.append("已移除音軌")

                issues: list[str] = []
                if out["has_audio"]:
                    issues.append("仍然有音軌")
                if out["duration"] > VALIDATED_MAX_DURATION:
                    issues.append(
                        f"長度 {out['duration']:.3f}s 超過安全上限 {VALIDATED_MAX_DURATION:.2f}s"
                    )

                return ConversionResult(
                    fmt="video", path=dst, size_bytes=last_size,
                    width=out["width"], height=out["height"],
                    duration=out["duration"], notes=notes,
                    issues=issues,
                )

        raise ConversionError(
            f"{label} 試咗 {len(attempts)} 種設定仍然壓唔細過 {max_bytes // 1024}KB（最後 {last_size / 1024:.1f}KB）"
        )
    finally:
        if tmp_webp_webm is not None:
            tmp_webp_webm.unlink(missing_ok=True)
        gc.collect()


def convert_webm(src: Path, dst: Path) -> ConversionResult:
    """
    影片／GIF／動態 WebP → 100x100 VP9 Custom Emoji。
    - 保持比例縮放，透明背景置中補齊
    - 移除音軌、2.9s–6.0s 加速至 2.85s、>6.0s 截短並加硬性上限 -t 2.9
    - 超過 64KB 就逐級降 bitrate / 畫質 / FPS 重試
    """
    return _encode_tg_video(
        src=src,
        dst=dst,
        canvas_size=EMOJI_SIZE,
        attempts=VIDEO_ATTEMPTS,
        max_bytes=MAX_FILE_BYTES,
        label="webm",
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
    將影片／GIF／動態 WebP 轉成一般 Telegram 影片貼圖：
    512×512（一邊 512px、透明置中）、VP9 .webm、無音軌、2.9s–6.0s 加速壓縮、>6.0s 截短並硬上限 -t 2.9、≤30fps、≤256KB。
    """
    return _encode_tg_video(
        src=src,
        dst=dst,
        canvas_size=STICKER_SIZE,
        attempts=STICKER_VIDEO_ATTEMPTS,
        max_bytes=STICKER_VIDEO_MAX_BYTES,
        label="TG 影片貼圖",
    )

