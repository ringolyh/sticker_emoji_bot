"""
All-in-One Sticker Bot（Render 512MB RAM 安全架構）
支援：
  1. Telegram Sticker 套件 → Telegram Custom Emoji 套件（原有功能）
  2. Telegram Sticker 套件 → WhatsApp (.wastickers) 套件
  3. Threads 公開帖文連結（含樓主自回串）→ TG Sticker / TG Custom Emoji / WhatsApp (.wastickers)

記憶體紀律：
  • 重型功能模組（modules/wa_converter.py、modules/threads_scraper.py、modules/bg_remover.py）
    只在對應 handler 觸發時才懶載入（Lazy Import），避免佔用待機 RAM。
  • 全域 asyncio.Semaphore(1) 確保同一時間最多只執行 1 個媒體轉檔任務，其餘自動排隊。
  • 所有轉檔均喺 tempfile.TemporaryDirectory() 內逐張串流處理，用完即刪並呼叫 gc.collect()。
  • 保留輕量 HTTP 健康檢查伺服器（Render Web Service + UptimeRobot）。
"""

from __future__ import annotations

import asyncio
import gc
import html
import logging
import os
import re
import secrets
import sys
import tempfile
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Sticker,
    StickerSet,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import converter
import emoji_uploader

# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
# httpx 每次 polling 都會 log，調低避免洗版
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("sticker_bot")

# 全域並發鎖：嚴格限制同一時間最多 1 個媒體轉檔任務，保護 Render 512MB RAM
CONVERSION_SEMAPHORE = asyncio.Semaphore(1)

# 支援：
#   https://t.me/addstickers/NAME
#   https://telegram.me/addstickers/NAME
#   https://t.me/addemoji/NAME
#   tg://addstickers?set=NAME
STICKER_LINK_RE = re.compile(
    r"(?:https?://)?(?:t|telegram)\.me/(?:addstickers|addemoji)/([A-Za-z0-9_]+)"
    r"|tg://add(?:stickers|emoji)\?set=([A-Za-z0-9_]+)",
    re.IGNORECASE,
)

# 輕量 Threads URL 偵測正則（不觸發 curl_cffi / parsel 載入）
THREADS_URL_DETECT_RE = re.compile(
    r"https?://(?:www\.|m\.)?threads\.(?:net|com)/"
    r"(?:@[A-Za-z0-9._]+/post/[A-Za-z0-9_-]+(?:/embed)?"
    r"|t/[A-Za-z0-9_-]+"
    r"|share/[A-Za-z0-9_-]+)"
    r"(?:[/?#][^\s]*)?",
    re.IGNORECASE,
)

FORMAT_LABELS = {
    "video": "🎬 影片 (.webm)",
    "animated": "✨ 向量動畫 (.tgs)",
    "static": "🖼 靜態 (.webp)",
}

STICKER_TYPE_LABELS = {
    "regular": "一般貼圖",
    "mask": "面具貼圖",
    "custom_emoji": "Custom Emoji",
}

BG_MODE_LABELS = {
    "local": "⚡ 純色極速去背 (預設)",
    "api": "🪄 AI 精準去背 (API)",
    "none": "🖼️ 原圖不去背",
}

OUT_TARGET_LABELS = {
    "tg_sticker": "🎨 TG Sticker Pack",
    "tg_emoji": "✨ TG Custom Emoji",
    "wa": "💚 WhatsApp (.wastickers)",
    "all": "📦 TG + WhatsApp 全部",
}


# ---------------------------------------------------------------------------
# 輕量記憶體 Session 管理（15 分鐘 TTL 自動清理）
# ---------------------------------------------------------------------------
SESSION_TTL_SECONDS = 15 * 60
MAX_SESSIONS = 200


@dataclass
class UserSession:
    session_id: str
    user_id: int
    kind: str                       # "tg_pack" | "threads"
    created_at: float = field(default_factory=time.monotonic)
    data: dict[str, Any] = field(default_factory=dict)


class SessionStore:
    """儲存互動按鈕狀態，帶 15 分鐘過期自動清理，避免記憶體堆積。"""

    def __init__(self, ttl_seconds: float = SESSION_TTL_SECONDS, max_items: int = MAX_SESSIONS):
        self._ttl = ttl_seconds
        self._max_items = max_items
        self._store: dict[str, UserSession] = {}

    def cleanup_expired(self) -> None:
        now = time.monotonic()
        expired = [
            sid for sid, sess in self._store.items()
            if now - sess.created_at > self._ttl
        ]
        for sid in expired:
            self._store.pop(sid, None)
        # 若仍超出上限，刪走最舊嘅 session
        if len(self._store) > self._max_items:
            oldest = sorted(self._store.items(), key=lambda kv: kv[1].created_at)
            for sid, _ in oldest[: len(self._store) - self._max_items]:
                self._store.pop(sid, None)

    def create(self, user_id: int, kind: str, data: dict[str, Any]) -> UserSession:
        self.cleanup_expired()
        sid = secrets.token_hex(4)
        sess = UserSession(session_id=sid, user_id=user_id, kind=kind, data=data)
        self._store[sid] = sess
        return sess

    def get(self, session_id: str, user_id: int) -> UserSession | None:
        self.cleanup_expired()
        sess = self._store.get(session_id)
        if not sess or sess.user_id != user_id:
            return None
        return sess

    def delete(self, session_id: str) -> None:
        self._store.pop(session_id, None)


SESSIONS = SessionStore()


# ---------------------------------------------------------------------------
# 工具函數
# ---------------------------------------------------------------------------
def sticker_format(sticker: Sticker) -> str:
    """判斷單張貼圖嘅格式：video / animated / static。"""
    if sticker.is_video:
        return "video"
    if sticker.is_animated:
        return "animated"
    return "static"


def extract_set_name(text: str) -> str | None:
    """由訊息文字抽出貼圖套件名稱。"""
    match = STICKER_LINK_RE.search(text or "")
    if not match:
        return None
    return match.group(1) or match.group(2)


def extract_threads_url_light(text: str) -> str | None:
    """輕量正則抽出 Threads 帖文連結（不載入重型套件）。"""
    match = THREADS_URL_DETECT_RE.search(text or "")
    if not match:
        return None
    return match.group(0).rstrip(".,)!?\"'」）】》")


def build_set_summary(sticker_set: StickerSet) -> str:
    """將 StickerSet 整理成回覆文字（HTML 格式）。"""
    counts = Counter(sticker_format(s) for s in sticker_set.stickers)
    total = len(sticker_set.stickers)

    format_lines = [
        f"  • {FORMAT_LABELS[fmt]}：{counts[fmt]} 張"
        for fmt in ("video", "animated", "static")
        if counts[fmt]
    ]
    set_type = STICKER_TYPE_LABELS.get(
        sticker_set.sticker_type, sticker_set.sticker_type
    )
    link = f"https://t.me/addstickers/{sticker_set.name}"

    return (
        "📦 <b>貼圖套件資料</b>\n\n"
        f"<b>名稱：</b>{html.escape(sticker_set.title)}\n"
        f"<b>ID：</b><code>{html.escape(sticker_set.name)}</code>\n"
        f"<b>套件類型：</b>{set_type}\n"
        f"<b>貼圖總數：</b>{total} 張\n"
        f"<b>包含格式：</b>\n" + "\n".join(format_lines) + "\n\n"
        f'🔗 <a href="{link}">開啟套件</a>'
    )


def build_tg_target_keyboard(session_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✨ 轉做 TG Custom Emoji", callback_data=f"tg:{session_id}:emoji")],
        [InlineKeyboardButton("💚 轉做 WhatsApp (.wastickers)", callback_data=f"tg:{session_id}:wa")],
    ])


def build_threads_bg_keyboard(session_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⚡ 純色極速去背 (預設)", callback_data=f"th:{session_id}:bg:local")],
        [InlineKeyboardButton("🪄 AI 精準去背 (API)", callback_data=f"th:{session_id}:bg:api")],
        [InlineKeyboardButton("🖼️ 原圖不去背", callback_data=f"th:{session_id}:bg:none")],
    ])


def build_threads_output_keyboard(session_id: str, has_images: bool = True) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("🎨 整成 TG Sticker Pack", callback_data=f"th:{session_id}:out:tg_sticker")],
        [InlineKeyboardButton("✨ 整成 TG Custom Emoji", callback_data=f"th:{session_id}:out:tg_emoji")],
        [InlineKeyboardButton("💚 整成 WhatsApp (.wastickers)", callback_data=f"th:{session_id}:out:wa")],
        [InlineKeyboardButton("📦 TG + WhatsApp 全部要", callback_data=f"th:{session_id}:out:all")],
    ]
    if has_images:
        rows.append([InlineKeyboardButton("⬅️ 返回重選去背模式", callback_data=f"th:{session_id}:back")])
    return InlineKeyboardMarkup(rows)


def build_threads_summary_html(data: dict[str, Any]) -> str:
    op = html.escape(data.get("op_username") or "threads")
    total = data.get("total_count", 0)
    img_cnt = data.get("image_count", 0)
    vid_cnt = data.get("video_count", 0)
    main_cnt = data.get("main_post_count", 0)
    reply_cnt = data.get("self_reply_count", 0)

    parts = []
    if img_cnt:
        parts.append(f"🖼 圖片 {img_cnt} 張")
    if vid_cnt:
        parts.append(f"🎬 影片 {vid_cnt} 段")
    media_desc = "｜".join(parts) if parts else f"{total} 個媒體"

    chain_line = (
        f"主帖 {main_cnt} 個 ＋ 樓主自回串 {reply_cnt} 個"
        if reply_cnt > 0
        else f"主帖 {main_cnt} 個"
    )
    return (
        "🧵 <b>Threads 公開帖文媒體</b>\n\n"
        f"<b>作者：</b><code>@{op}</code>\n"
        f"<b>搵到媒體：</b>共 {total} 個（{media_desc}）\n"
        f"<b>來源分佈：</b>{chain_line}"
    )


class ProgressMessage:
    """喺同一條訊息即時更新進度；限制編輯頻率，避免觸發 Telegram rate limit。"""

    MIN_INTERVAL = 2.5  # 秒

    def __init__(self, message: Message, header: str):
        self.message = message
        self.header = header
        self._last_edit = 0.0
        self._last_text = ""

    async def update(self, body: str, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_edit < self.MIN_INTERVAL:
            return
        text = f"{self.header}\n\n{body}" if self.header else body
        if text == self._last_text:
            return
        try:
            await self.message.edit_text(
                text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
            )
        except RetryAfter as e:
            logger.info("進度訊息觸發頻率限制，略過今次更新（%s）", e)
            if force:
                await asyncio.sleep(emoji_uploader._retry_seconds(e) + 1)
                await self.update(body, force=True)
            return
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                logger.warning("更新進度訊息失敗：%s", e)
        self._last_edit = time.monotonic()
        self._last_text = text


def progress_bar(done: int, total: int, width: int = 12) -> str:
    filled = round(width * done / total) if total else width
    return "▓" * filled + "░" * (width - filled)


# ---------------------------------------------------------------------------
# 流程 A：Telegram Sticker 套件 → 目標選擇選單
# ---------------------------------------------------------------------------
async def prompt_tg_pack_target(
    update: Update, context: ContextTypes.DEFAULT_TYPE, set_name: str
) -> None:
    """讀取 TG 套件資料，顯示 InlineKeyboard 讓用戶揀 TG Custom Emoji 或 WhatsApp。"""
    message = update.effective_message
    user = update.effective_user
    status = await message.reply_text("🔍 讀取緊貼圖套件資料，請稍候…")

    try:
        sticker_set = await context.bot.get_sticker_set(set_name)
    except BadRequest as e:
        logger.warning("get_sticker_set(%s) 失敗：%s", set_name, e)
        await status.edit_text(
            f"❌ 搵唔到貼圖套件「{set_name}」，請確認連結或名稱係咪正確。"
        )
        return
    except TelegramError as e:
        logger.exception("Telegram API 錯誤")
        await status.edit_text(f"⚠️ Telegram API 發生錯誤：{e}")
        return

    sess = SESSIONS.create(
        user_id=user.id if user else 0,
        kind="tg_pack",
        data={
            "set_name": sticker_set.name,
            "title": sticker_set.title,
        },
    )
    summary = build_set_summary(sticker_set)
    await status.edit_text(
        f"{summary}\n\n👇 <b>請選擇想轉換嘅目標格式：</b>",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=build_tg_target_keyboard(sess.session_id),
    )


# ---------------------------------------------------------------------------
# 流程 B：Telegram Sticker 套件 → TG Custom Emoji（保留原有功能 + 全域併發鎖）
# ---------------------------------------------------------------------------
async def convert_and_upload(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status: Message,
    stickers: list[Sticker],
    source_name: str,
    source_title: str,
    header: str = "",
) -> None:
    """完整流程：逐張下載 → 轉檔 → 上傳 Custom Emoji；完成後回覆 addemoji 連結並清理暫存。"""
    user = update.effective_user
    if context.user_data.get("busy"):
        await status.edit_text("⏳ 你上一個套件仲處理緊，請等佢完成先再試。")
        return
    context.user_data["busy"] = True

    total = min(len(stickers), emoji_uploader.MAX_EMOJI_PER_SET)
    stickers = stickers[:total]
    progress = ProgressMessage(status, header)
    failures: list[str] = []

    try:
        if CONVERSION_SEMAPHORE.locked():
            await progress.update(
                "⏳ 系統而家處理緊另一個轉檔任務，你嘅請求已加入排隊，請稍候…",
                force=True,
            )

        async with CONVERSION_SEMAPHORE:
            with tempfile.TemporaryDirectory(prefix="tg_emoji_") as tmp_dir:
                job_dir = Path(tmp_dir)
                bot_username = (await context.bot.get_me()).username
                uploader = emoji_uploader.EmojiUploader(
                    context.bot,
                    user_id=user.id,
                    set_name=emoji_uploader.generate_set_name(source_name, bot_username),
                    title=emoji_uploader.build_title(source_title),
                    sticker_type="custom_emoji",
                )
                await progress.update(f"⚙️ 準備開始處理 {total} 張…", force=True)

                for no, sticker in enumerate(stickers, start=1):
                    if no == 1 or no % 3 == 0 or no == total:
                        await progress.update(
                            f"⏳ 處理中 {no}/{total}…\n"
                            f"{progress_bar(no - 1, total)}\n"
                            f"✅ 成功 {uploader.count}｜❌ 失敗 {len(failures)}"
                        )
                    src_path: Path | None = None
                    result = None
                    try:
                        src_path, fmt = await converter.download_sticker(
                            context.bot, sticker, job_dir, no
                        )
                        result = await asyncio.to_thread(
                            converter.convert_file, src_path, fmt, job_dir, no
                        )
                        src_path.unlink(missing_ok=True)
                        if not result.ok:
                            raise converter.ConversionError("；".join(result.issues))
                    except (converter.ConversionError, TelegramError, OSError) as e:
                        logger.warning("第 %d 張轉檔失敗：%s", no, e)
                        failures.append(f"第 {no} 張轉檔失敗：{e}")
                        if src_path is not None:
                            src_path.unlink(missing_ok=True)
                        gc.collect()
                        continue

                    try:
                        await uploader.add(result, sticker.emoji)
                    except (TelegramError, emoji_uploader.UploadError) as e:
                        logger.warning("第 %d 張上傳失敗：%s", no, e)
                        failures.append(f"第 {no} 張上傳失敗：{e}")
                    finally:
                        if result is not None:
                            result.path.unlink(missing_ok=True)
                        del result
                        gc.collect()

                if uploader.created:
                    text = (
                        "🎉 <b>Custom Emoji 套件建立完成！</b>\n\n"
                        f"<b>標題：</b>{html.escape(uploader.title)}\n"
                        f"✅ 成功：{uploader.count} 張｜❌ 失敗：{len(failures)} 張\n\n"
                        f'👉 <a href="{uploader.link}">{uploader.link}</a>'
                    )
                else:
                    text = "❌ <b>建立套件失敗</b>，冇任何貼圖成功上傳。"
                if failures:
                    shown = "\n".join(f"• {html.escape(f)}" for f in failures[:10])
                    more = f"\n…仲有 {len(failures) - 10} 個" if len(failures) > 10 else ""
                    text += f"\n\n<b>失敗詳情：</b>\n{shown}{more}"

                progress.header = ""
                await progress.update(text, force=True)
    except Exception:
        logger.exception("轉換 / 上傳流程出錯")
        progress.header = ""
        await progress.update("⚠️ 處理途中發生未預期錯誤，請稍後再試。", force=True)
    finally:
        context.user_data["busy"] = False
        gc.collect()


# ---------------------------------------------------------------------------
# 流程 C：Telegram Sticker 套件 → WhatsApp (.wastickers)
# ---------------------------------------------------------------------------
async def convert_tg_pack_to_whatsapp(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status: Message,
    sticker_set: StickerSet,
) -> None:
    """將 TG 貼圖套件逐張轉成 WhatsApp .wastickers 並直接傳送俾用戶。"""
    if context.user_data.get("busy"):
        await status.edit_text("⏳ 你上一個套件仲處理緊，請等佢完成先再試。")
        return
    context.user_data["busy"] = True

    # 懶載入 WhatsApp 轉檔模組
    from modules import wa_converter

    header = build_set_summary(sticker_set)
    progress = ProgressMessage(status, header)
    stickers = list(sticker_set.stickers)
    total = len(stickers)
    failures: list[str] = []

    try:
        if CONVERSION_SEMAPHORE.locked():
            await progress.update(
                "⏳ 系統而家處理緊另一個轉檔任務，你嘅請求已加入排隊，請稍候…",
                force=True,
            )

        async with CONVERSION_SEMAPHORE:
            with tempfile.TemporaryDirectory(prefix="tg_wa_") as tmp_dir:
                job_dir = Path(tmp_dir)
                out_dir = job_dir / "packs"
                out_dir.mkdir(exist_ok=True)
                wa_files: list[wa_converter.WaStickerFile] = []

                await progress.update(
                    f"💚 準備轉換 {total} 張做 WhatsApp (.wastickers)…",
                    force=True,
                )

                # 嘗試下載原套件縮圖作 tray.png（失敗會自動用第一張貼圖）
                tray_src: Path | None = None
                if getattr(sticker_set, "thumbnail", None):
                    try:
                        thumb_file = await context.bot.get_file(sticker_set.thumbnail.file_id)
                        tray_candidate = job_dir / "pack_thumb.webp"
                        await thumb_file.download_to_drive(custom_path=tray_candidate)
                        tray_src = tray_candidate
                    except Exception as e:
                        logger.debug("略過套件縮圖下載：%s", e)

                for no, sticker in enumerate(stickers, start=1):
                    if no == 1 or no % 3 == 0 or no == total:
                        await progress.update(
                            f"💚 轉換 WhatsApp 貼圖中 {no}/{total}…\n"
                            f"{progress_bar(no - 1, total)}\n"
                            f"✅ 成功 {len(wa_files)}｜❌ 失敗 {len(failures)}"
                        )

                    src_path: Path | None = None
                    try:
                        src_path, fmt = await converter.download_sticker(
                            context.bot, sticker, job_dir, no
                        )
                        dst_webp = job_dir / f"wa_{no:03d}.webp"
                        wa_item = await asyncio.to_thread(
                            wa_converter.convert_any_to_wa_webp, src_path, fmt, dst_webp
                        )
                        wa_files.append(wa_item)
                    except (
                        wa_converter.WhatsAppConversionError,
                        TelegramError,
                        OSError,
                    ) as e:
                        logger.warning("WA 第 %d 張轉檔失敗：%s", no, e)
                        failures.append(f"第 {no} 張：{e}")
                    finally:
                        if src_path is not None:
                            src_path.unlink(missing_ok=True)
                        gc.collect()

                if not wa_files:
                    text = "❌ <b>轉換失敗</b>，冇任何貼圖成功轉做 WhatsApp 格式。"
                    if failures:
                        shown = "\n".join(f"• {html.escape(f)}" for f in failures[:10])
                        text += f"\n\n<b>失敗詳情：</b>\n{shown}"
                    progress.header = ""
                    await progress.update(text, force=True)
                    return

                await progress.update("📦 打包緊 .wastickers 檔案，請稍候…", force=True)
                bot_username = (await context.bot.get_me()).username or "StickerBot"
                author_name = sticker_set.name or bot_username
                packs = await asyncio.to_thread(
                    wa_converter.build_wastickers_packs,
                    wa_files,
                    out_dir,
                    sticker_set.title,
                    author_name,
                    tray_src,
                    True,
                )

                chat_id = update.effective_chat.id
                notes_collected: list[str] = []
                for pack in packs:
                    kind_tag = "動態" if pack.is_animated else "靜態"
                    caption_lines = [
                        f"💚 {pack.title}（{kind_tag}・{pack.sticker_count} 張）",
                        "💡 用「Sticker Maker」或支援 .wastickers 嘅 App 開啟即可匯入 WhatsApp！",
                    ]
                    if pack.notes:
                        notes_collected.extend(pack.notes)
                        caption_lines.append("ℹ️ " + "；".join(pack.notes))
                    with pack.path.open("rb") as fh:
                        await context.bot.send_document(
                            chat_id=chat_id,
                            document=fh,
                            filename=pack.path.name,
                            caption="\n".join(caption_lines),
                            read_timeout=60,
                            write_timeout=60,
                        )
                    pack.path.unlink(missing_ok=True)
                    gc.collect()

                summary_lines = [
                    "🎉 <b>WhatsApp (.wastickers) 轉換完成！</b>",
                    "",
                    f"📦 <b>已發送套件：</b>{len(packs)} 個",
                    f"✅ <b>成功轉換：</b>{len(wa_files)} 張｜❌ <b>失敗：</b>{len(failures)} 張",
                ]
                if any(p.is_animated for p in packs) and any(not p.is_animated for p in packs):
                    summary_lines.append("ℹ️ 由於 WhatsApp 唔允許靜態同動態混裝，已自動拆分為 (Static) 同 (Animated)。")
                if notes_collected:
                    summary_lines.append("⚠️ " + "；".join(dict.fromkeys(notes_collected)))
                if failures:
                    shown = "\n".join(f"• {html.escape(f)}" for f in failures[:8])
                    more = f"\n…仲有 {len(failures) - 8} 個" if len(failures) > 8 else ""
                    summary_lines.append(f"\n<b>失敗詳情：</b>\n{shown}{more}")

                progress.header = ""
                await progress.update("\n".join(summary_lines), force=True)
    except Exception:
        logger.exception("WhatsApp 轉換流程出錯")
        progress.header = ""
        await progress.update("⚠️ 轉換 WhatsApp 套件時發生未預期錯誤，請稍後再試。", force=True)
    finally:
        context.user_data["busy"] = False
        gc.collect()


# ---------------------------------------------------------------------------
# 流程 D：Threads 公開帖文 → 媒體擷取 + 互動式設定 + 轉換輸出
# ---------------------------------------------------------------------------
async def handle_threads_url(
    update: Update, context: ContextTypes.DEFAULT_TYPE, url: str
) -> None:
    """擷取 Threads 公開帖文媒體並顯示 Step 1（去背模式）或 Step 2（輸出目標）。"""
    message = update.effective_message
    user = update.effective_user
    status = await message.reply_text("🔍 讀取緊 Threads 公開帖文媒體，請稍候…")

    # 懶載入 Threads 爬蟲模組
    from modules import threads_scraper

    try:
        result = await asyncio.to_thread(threads_scraper.scrape_threads_post, url)
    except (
        threads_scraper.ThreadsAccessError,
        threads_scraper.ThreadsNotFoundError,
        threads_scraper.ThreadsScraperError,
    ) as e:
        await status.edit_text(str(e))
        return
    except Exception:
        logger.exception("擷取 Threads 帖文發生未預期錯誤")
        await status.edit_text("⚠️ 讀取 Threads 帖文時發生未預期錯誤，請稍後再試。")
        return

    if not result.items:
        await status.edit_text(
            "ℹ️ 呢條 Threads 帖文入面冇搵到圖片或影片（可能係純文字帖文，或未能載入公開媒體）。"
        )
        return

    session_data = {
        "url": result.url,
        "shortcode": result.shortcode,
        "op_username": result.op_username,
        "total_count": len(result.items),
        "image_count": result.image_count,
        "video_count": result.video_count,
        "main_post_count": result.main_post_count,
        "self_reply_count": result.self_reply_count,
        "bg_mode": "local" if result.image_count > 0 else "none",
        # 只存輕量 dict，唔保留任何 HTML / 原始 JSON
        "items": [
            {
                "media_type": item.media_type,
                "url": item.url,
                "from_self_reply": item.from_self_reply,
            }
            for item in result.items
        ],
    }
    sess = SESSIONS.create(
        user_id=user.id if user else 0,
        kind="threads",
        data=session_data,
    )
    summary = build_threads_summary_html(session_data)

    if result.image_count > 0:
        await status.edit_text(
            f"{summary}\n\n"
            "<b>步驟 1 / 2：請選擇圖片去背模式</b>\n"
            "（透明 PNG 會自動跳過去背；影片會直接轉檔）",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=build_threads_bg_keyboard(sess.session_id),
        )
    else:
        await status.edit_text(
            f"{summary}\n\n"
            "<b>步驟 2 / 2：帖文只有影片／動態貼圖，請選擇輸出目標</b>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=build_threads_output_keyboard(sess.session_id, has_images=False),
        )


def _is_single_frame_gif(path: Path) -> bool:
    """檢查 .gif 係咪只有 1 格（靜態 GIF 改行靜態圖片流程）。"""
    from PIL import Image

    with Image.open(path) as im:
        return getattr(im, "n_frames", 1) <= 1


async def run_threads_conversion(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status: Message,
    sess: UserSession,
    target: str,
) -> None:
    """
    串流執行 Threads 媒體下載 → 去背 → 轉檔 → 輸出（TG Sticker / TG Emoji / WhatsApp / All）。
    """
    user = update.effective_user
    if context.user_data.get("busy"):
        await status.edit_text("⏳ 你上一個任務仲處理緊，請等佢完成先再試。")
        return
    context.user_data["busy"] = True

    # 懶載入所需功能模組
    from modules import bg_remover, threads_scraper

    need_wa = target in ("wa", "all")
    need_tg_sticker = target in ("tg_sticker", "all")
    need_tg_emoji = target == "tg_emoji"
    wa_converter = None
    if need_wa:
        from modules import wa_converter as _wa_converter

        wa_converter = _wa_converter

    data = sess.data
    items: list[dict[str, Any]] = data.get("items", [])
    total = len(items)
    op_username = data.get("op_username") or "threads"
    shortcode = data.get("shortcode") or "post"
    bg_mode = data.get("bg_mode", "local")

    header = (
        f"{build_threads_summary_html(data)}\n"
        f"<b>去背模式：</b>{BG_MODE_LABELS.get(bg_mode, bg_mode)}\n"
        f"<b>輸出目標：</b>{OUT_TARGET_LABELS.get(target, target)}"
    )
    progress = ProgressMessage(status, header)
    failures: list[str] = []
    fallback_notices: list[str] = []
    active_bg_mode = bg_mode

    try:
        if CONVERSION_SEMAPHORE.locked():
            await progress.update(
                "⏳ 系統而家處理緊另一個轉檔任務，你嘅請求已加入排隊，請稍候…",
                force=True,
            )

        async with CONVERSION_SEMAPHORE:
            with tempfile.TemporaryDirectory(prefix="threads_job_") as tmp_dir:
                job_dir = Path(tmp_dir)
                out_dir = job_dir / "packs"
                out_dir.mkdir(exist_ok=True)

                bot_username = (await context.bot.get_me()).username or "StickerBot"
                base_title = f"@{op_username} Threads"
                base_name = f"th_{op_username}_{shortcode}"

                tg_uploader: emoji_uploader.EmojiUploader | None = None
                if need_tg_sticker:
                    tg_uploader = emoji_uploader.EmojiUploader(
                        context.bot,
                        user_id=user.id,
                        set_name=emoji_uploader.generate_set_name(base_name, bot_username),
                        title=emoji_uploader.build_title(base_title, tag=" Stickers"),
                        sticker_type="regular",
                    )
                elif need_tg_emoji:
                    tg_uploader = emoji_uploader.EmojiUploader(
                        context.bot,
                        user_id=user.id,
                        set_name=emoji_uploader.generate_set_name(base_name, bot_username),
                        title=emoji_uploader.build_title(base_title, tag=" Emoji"),
                        sticker_type="custom_emoji",
                    )

                wa_files = []
                processed_ok = 0

                await progress.update(f"⚙️ 開始處理 {total} 個 Threads 媒體…", force=True)

                for idx, item in enumerate(items, start=1):
                    if idx == 1 or idx % 3 == 0 or idx == total:
                        await progress.update(
                            f"⏳ 處理中 {idx}/{total}…\n"
                            f"{progress_bar(idx - 1, total)}\n"
                            f"✅ 成功 {processed_ok}｜❌ 失敗 {len(failures)}"
                        )

                    media_type = item["media_type"]
                    url_path = (urlparse(item["url"]).path or "").lower()
                    if url_path.endswith(".gif"):
                        ext = ".gif"
                    elif media_type == "video":
                        ext = ".mp4"
                    else:
                        ext = ".img"
                    raw_path = job_dir / f"raw_{idx:03d}{ext}"
                    clean_png = job_dir / f"clean_{idx:03d}.png"
                    tg_out_path: Path | None = None

                    try:
                        # 1) 串流下載單個媒體
                        await asyncio.to_thread(
                            threads_scraper.download_media_to_path, item["url"], raw_path
                        )

                        effective_type = media_type
                        if media_type == "video" and raw_path.suffix == ".gif":
                            if await asyncio.to_thread(_is_single_frame_gif, raw_path):
                                effective_type = "image"

                        item_succeeded = False
                        if effective_type == "image":
                            canvas_size = 100 if (need_tg_emoji and not need_wa and not need_tg_sticker) else 512
                            bg_res = await asyncio.to_thread(
                                bg_remover.process_image_for_sticker,
                                raw_path,
                                clean_png,
                                canvas_size,
                                active_bg_mode,
                            )
                            if bg_res.fallback_notice:
                                fallback_notices.append(bg_res.fallback_notice)
                                # 配額不足時之後直接用 local，唔再重複撞 API
                                active_bg_mode = "local"

                            if tg_uploader is not None:
                                tg_out_path = job_dir / f"tg_{idx:03d}.webp"
                                if need_tg_emoji:
                                    conv = await asyncio.to_thread(
                                        converter.convert_webp, clean_png, tg_out_path
                                    )
                                else:
                                    conv = await asyncio.to_thread(
                                        converter.convert_image_to_tg_sticker, clean_png, tg_out_path
                                    )
                                if not conv.ok:
                                    raise converter.ConversionError("；".join(conv.issues))
                                await tg_uploader.add(conv, None)
                                tg_out_path.unlink(missing_ok=True)
                                item_succeeded = True

                            if need_wa and wa_converter is not None:
                                wa_dst = job_dir / f"wa_{idx:03d}.webp"
                                wa_item = await asyncio.to_thread(
                                    wa_converter.convert_static_to_wa_webp, clean_png, wa_dst
                                )
                                wa_files.append(wa_item)
                                item_succeeded = True
                        else:
                            # 影片 / 動態 GIF 處理
                            if tg_uploader is not None:
                                tg_out_path = job_dir / f"tg_{idx:03d}.webm"
                                if need_tg_emoji:
                                    conv = await asyncio.to_thread(
                                        converter.convert_webm, raw_path, tg_out_path
                                    )
                                else:
                                    conv = await asyncio.to_thread(
                                        converter.convert_video_to_tg_sticker, raw_path, tg_out_path
                                    )
                                if not conv.ok:
                                    raise converter.ConversionError("；".join(conv.issues))
                                await tg_uploader.add(conv, None)
                                tg_out_path.unlink(missing_ok=True)
                                item_succeeded = True

                            if need_wa and wa_converter is not None:
                                wa_dst = job_dir / f"wa_{idx:03d}.webp"
                                wa_item = await asyncio.to_thread(
                                    wa_converter.convert_video_to_wa_webp, raw_path, wa_dst
                                )
                                wa_files.append(wa_item)
                                item_succeeded = True

                        if item_succeeded:
                            processed_ok += 1
                    except Exception as e:
                        logger.warning("Threads 第 %d 個媒體處理失敗：%s", idx, e)
                        failures.append(f"第 {idx} 個（{media_type}）：{e}")
                    finally:
                        raw_path.unlink(missing_ok=True)
                        clean_png.unlink(missing_ok=True)
                        if tg_out_path is not None:
                            tg_out_path.unlink(missing_ok=True)
                        gc.collect()

                # 若有 WhatsApp 輸出，打包並傳送 .wastickers
                wa_packs = []
                wa_notes: list[str] = []
                if need_wa and wa_converter is not None and wa_files:
                    await progress.update("📦 打包緊 WhatsApp (.wastickers) 檔案…", force=True)
                    wa_packs = await asyncio.to_thread(
                        wa_converter.build_wastickers_packs,
                        wa_files,
                        out_dir,
                        base_title,
                        f"@{op_username}",
                        None,
                        True,
                    )
                    chat_id = update.effective_chat.id
                    for pack in wa_packs:
                        kind_tag = "動態" if pack.is_animated else "靜態"
                        cap = [
                            f"💚 {pack.title}（{kind_tag}・{pack.sticker_count} 張）",
                            "💡 用「Sticker Maker」或支援 .wastickers 嘅 App 開啟即可匯入 WhatsApp！",
                        ]
                        if pack.notes:
                            wa_notes.extend(pack.notes)
                            cap.append("ℹ️ " + "；".join(pack.notes))
                        with pack.path.open("rb") as fh:
                            await context.bot.send_document(
                                chat_id=chat_id,
                                document=fh,
                                filename=pack.path.name,
                                caption="\n".join(cap),
                                read_timeout=60,
                                write_timeout=60,
                            )
                        pack.path.unlink(missing_ok=True)
                        gc.collect()

                # 最終總結報告
                lines = ["🎉 <b>Threads 貼圖轉換完成！</b>", ""]
                if tg_uploader is not None:
                    if tg_uploader.created:
                        label = "Custom Emoji" if need_tg_emoji else "TG Sticker Pack"
                        lines.append(
                            f'✨ <b>{label}：</b><a href="{tg_uploader.link}">{tg_uploader.link}</a>（{tg_uploader.count} 張）'
                        )
                    else:
                        lines.append("❌ Telegram 套件建立失敗（無成功項目）。")

                if need_wa:
                    if wa_packs:
                        lines.append(
                            f"💚 <b>WhatsApp (.wastickers)：</b>已發送 {len(wa_packs)} 個套件（共 {len(wa_files)} 張原圖/片）"
                        )
                    else:
                        lines.append("❌ WhatsApp 套件生成失敗（無成功項目）。")

                if fallback_notices:
                    lines.append("")
                    lines.extend(html.escape(n) for n in dict.fromkeys(fallback_notices))
                if wa_notes:
                    lines.append("ℹ️ " + html.escape("；".join(dict.fromkeys(wa_notes))))
                if failures:
                    shown = "\n".join(f"• {html.escape(f)}" for f in failures[:8])
                    more = f"\n…仲有 {len(failures) - 8} 個" if len(failures) > 8 else ""
                    lines.append(f"\n<b>失敗詳情：</b>\n{shown}{more}")

                progress.header = ""
                await progress.update("\n".join(lines), force=True)
    except Exception:
        logger.exception("Threads 轉換流程出錯")
        progress.header = ""
        await progress.update("⚠️ 處理 Threads 貼圖途中發生未預期錯誤，請稍後再試。", force=True)
    finally:
        SESSIONS.delete(sess.session_id)
        context.user_data["busy"] = False
        gc.collect()


# ---------------------------------------------------------------------------
# CallbackQuery Handler（處理 InlineKeyboard 點擊）
# ---------------------------------------------------------------------------
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    user_id = query.from_user.id if query.from_user else 0
    parts = query.data.split(":")
    if len(parts) < 3:
        await query.answer("無效嘅操作。", show_alert=True)
        return

    prefix, sid = parts[0], parts[1]
    sess = SESSIONS.get(sid, user_id)
    if not sess:
        await query.answer("⏱ 呢個選項已經過期（超過 15 分鐘），請重新傳送連結或貼圖。", show_alert=True)
        return

    # --- Feature 1: TG Sticker Pack 目標選擇 ---
    if prefix == "tg" and sess.kind == "tg_pack":
        action = parts[2]
        if context.user_data.get("busy"):
            await query.answer("⏳ 你仲有任務處理緊，請稍候。", show_alert=True)
            return
        await query.answer()
        SESSIONS.delete(sid)

        set_name = sess.data["set_name"]
        try:
            sticker_set = await context.bot.get_sticker_set(set_name)
        except TelegramError as e:
            await query.message.edit_text(f"⚠️ 讀取貼圖套件失敗：{e}")
            return

        if action == "emoji":
            await convert_and_upload(
                update,
                context,
                query.message,
                stickers=list(sticker_set.stickers),
                source_name=sticker_set.name,
                source_title=sticker_set.title,
                header=build_set_summary(sticker_set),
            )
        elif action == "wa":
            await convert_tg_pack_to_whatsapp(update, context, query.message, sticker_set)
        return

    # --- Feature 2: Threads 步驟式互動 ---
    if prefix == "th" and sess.kind == "threads":
        step = parts[2]
        summary = build_threads_summary_html(sess.data)
        has_images = sess.data.get("image_count", 0) > 0

        if step == "bg" and len(parts) >= 4:
            mode = parts[3]
            if mode == "api":
                from modules import bg_remover  # 懶載入檢查 API key

                if not bg_remover.has_remove_bg_api_key():
                    await query.answer("未設定 REMOVE_BG_API_KEY", show_alert=False)
                    await query.message.edit_text(
                        f"{summary}\n\n"
                        "⚠️ <b>伺服器未設定 <code>REMOVE_BG_API_KEY</code>，未能使用 AI 精準去背。</b>\n"
                        "建議改用「⚡ 純色極速去背 (預設)」或「🖼️ 原圖不去背」：",
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                        reply_markup=build_threads_bg_keyboard(sid),
                    )
                    return

            await query.answer()
            sess.data["bg_mode"] = mode
            await query.message.edit_text(
                f"{summary}\n"
                f"<b>已選去背模式：</b>{BG_MODE_LABELS.get(mode, mode)}\n\n"
                "<b>步驟 2 / 2：請選擇輸出目標</b>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=build_threads_output_keyboard(sid, has_images=has_images),
            )
            return

        if step == "back":
            await query.answer()
            await query.message.edit_text(
                f"{summary}\n\n<b>步驟 1 / 2：請選擇圖片去背模式</b>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=build_threads_bg_keyboard(sid),
            )
            return

        if step == "out" and len(parts) >= 4:
            target = parts[3]
            if context.user_data.get("busy"):
                await query.answer("⏳ 你仲有任務處理緊，請稍候。", show_alert=True)
                return
            await query.answer()
            await run_threads_conversion(update, context, query.message, sess, target)
            return

    await query.answer("無效嘅操作。", show_alert=True)


# ---------------------------------------------------------------------------
# 指令同訊息 Handlers
# ---------------------------------------------------------------------------
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "👋 你好！我係 All-in-One 貼圖轉換 Bot！\n\n"
        "你可以試下：\n"
        "1️⃣ 轉發任何一張 TG Sticker，或貼上 https://t.me/addstickers/xxx\n"
        "   → 自由揀轉做 ✨ TG Custom Emoji 或 💚 WhatsApp (.wastickers)\n\n"
        "2️⃣ 貼上任何公開 Threads 帖文連結（threads.net / threads.com）\n"
        "   → 自動抓取主帖＋樓主自回串圖片/影片，支援去背，一鍵整成\n"
        "      🎨 TG Sticker、✨ TG Custom Emoji 或 💚 WhatsApp 貼圖包！\n\n"
        "輸入 /help 睇詳細說明。"
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "📖 使用說明\n\n"
        "【功能 1：Telegram 貼圖套件轉換】\n"
        "• 轉發一張 Sticker 或貼上 t.me/addstickers/xxx 連結\n"
        "• 揀「✨ TG Custom Emoji」→ 自動建立 addemoji 套件\n"
        "• 揀「💚 WhatsApp (.wastickers)」→ 自動分離靜態/動態、按 3–30 張智能分包，傳送 .wastickers 檔案\n\n"
        "【功能 2：Threads 公開帖文變貼圖】\n"
        "• 貼上 threads.net / threads.com 公開帖文連結（支援樓主自回串）\n"
        "• 步驟 1：揀去背模式（⚡ 純色極速去背 / 🪄 AI 去背 API / 🖼️ 原圖）\n"
        "• 步驟 2：揀輸出目標（🎨 TG Sticker / ✨ Custom Emoji / 💚 WhatsApp / 📦 全部要）\n\n"
        "支援格式：🎬 影片 .webm/.mp4｜✨ 向量 .tgs｜🖼 靜態圖片"
    )


async def on_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    sticker = update.effective_message.sticker
    if not sticker.set_name:
        # 獨立貼圖（唔屬於任何套件）
        status = await update.effective_message.reply_text(
            "ℹ️ 呢張 Sticker 唔屬於任何貼圖套件，會單獨轉做 1 張 Custom Emoji。"
        )
        await convert_and_upload(
            update,
            context,
            status,
            stickers=[sticker],
            source_name="sticker",
            source_title="Custom",
        )
        return
    await prompt_tg_pack_target(update, context, sticker.set_name)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.effective_message.text or ""

    set_name = extract_set_name(text)
    if set_name:
        await prompt_tg_pack_target(update, context, set_name)
        return

    threads_url = extract_threads_url_light(text)
    if threads_url:
        await handle_threads_url(update, context, threads_url)
        return

    await update.effective_message.reply_text(
        "🤔 我睇唔明呢個訊息。\n"
        "請轉發一張 Sticker、貼上 https://t.me/addstickers/xxx 連結，\n"
        "或者貼上一條公開嘅 Threads 帖文連結（threads.net / threads.com）。"
    )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("處理更新時發生錯誤", exc_info=context.error)


# ---------------------------------------------------------------------------
# Render Web Service 健康檢查伺服器（保持原封不動）
# ---------------------------------------------------------------------------
class _HealthHandler(BaseHTTPRequestHandler):
    """回應 Render Web Service 健康檢查請求。"""

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", "2")
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        return  # 避免健康檢查請求洗版


def start_health_server() -> ThreadingHTTPServer:
    """喺背景執行緒啟動輕量 HTTP 伺服器，監聽 PORT（預設 10000）。"""
    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("🌐 HTTP 健康檢查伺服器已監聽 0.0.0.0:%d", port)
    return server


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def main() -> None:
    if not BOT_TOKEN:
        sys.exit("❌ 未設定 BOT_TOKEN！請複製 .env.example 做 .env 並填入 Token。")
    if not converter.check_ffmpeg():
        sys.exit("❌ 搵唔到 ffmpeg / ffprobe！請先安裝：sudo apt-get install -y ffmpeg")

    # 清走上次殘留嘅暫存檔
    converter.cleanup_all_temp()

    # Render Web Service 需要監聽 PORT
    start_health_server()

    # concurrent_updates：一個用戶轉緊大套件時，其他用戶仍可收到排隊回應，但重型任務由 CONVERSION_SEMAPHORE 串行控制
    app = Application.builder().token(BOT_TOKEN).concurrent_updates(True).build()

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.Sticker.ALL, on_sticker))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)

    logger.info("🤖 Bot 啟動中… 按 Ctrl+C 停止")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
