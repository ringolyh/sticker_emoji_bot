"""
Sticker → Custom Emoji Bot
第 1 階段：接收 Sticker / 貼圖連結，讀取並回報貼圖套件資料。
第 2 階段：下載並轉換貼圖做 Custom Emoji 規格（converter.py）。
第 3 階段：轉換整套貼圖並上架做 Custom Emoji 套件（emoji_uploader.py）。

main.py 只負責：載入設定、接收 Telegram 訊息同指令、串連流程、回覆用戶。
"""

import asyncio
import html
import logging
import os
import re
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from dotenv import load_dotenv
from telegram import Message, Sticker, StickerSet, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    Application,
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


async def reply_with_set_info(update: Update, context: ContextTypes.DEFAULT_TYPE, set_name: str) -> None:
    """呼叫 Telegram API 讀取套件，並回覆用戶。"""
    message = update.effective_message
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

    logger.info(
        "User %s 開始轉換套件 %s（%d 張）",
        update.effective_user.id if update.effective_user else "?",
        sticker_set.name,
        len(sticker_set.stickers),
    )
    await convert_and_upload(
        update,
        context,
        status,
        stickers=list(sticker_set.stickers),
        source_name=sticker_set.name,
        source_title=sticker_set.title,
        header=build_set_summary(sticker_set),
    )


class ProgressMessage:
    """喺同一條訊息即時更新進度；限制編輯頻率，避免觸發 Telegram rate limit。"""

    MIN_INTERVAL = 2.0  # 秒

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


async def convert_and_upload(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status: Message,
    stickers: list[Sticker],
    source_name: str,
    source_title: str,
    header: str = "",
) -> None:
    """完整流程：逐張下載 → 轉檔 → 上傳；完成後回覆 addemoji 連結，並清理暫存。"""
    user = update.effective_user
    if context.user_data.get("busy"):
        await status.edit_text("⏳ 你上一個套件仲處理緊，請等佢完成先再傳新嘅。")
        return
    context.user_data["busy"] = True

    total = min(len(stickers), emoji_uploader.MAX_EMOJI_PER_SET)
    stickers = stickers[:total]
    progress = ProgressMessage(status, header)
    job_dir = converter.create_job_dir()
    failures: list[str] = []

    try:
        bot_username = (await context.bot.get_me()).username
        uploader = emoji_uploader.EmojiUploader(
            context.bot,
            user_id=user.id,
            set_name=emoji_uploader.generate_set_name(source_name, bot_username),
            title=emoji_uploader.build_title(source_title),
        )
        await progress.update(f"⚙️ 準備開始處理 {total} 張…", force=True)

        for no, sticker in enumerate(stickers, start=1):
            await progress.update(
                f"⏳ 處理中 {no}/{total}…\n"
                f"{progress_bar(no - 1, total)}\n"
                f"✅ 成功 {uploader.count}｜❌ 失敗 {len(failures)}"
            )
            # 1) 下載 + 轉檔
            try:
                result = await converter.download_and_convert(
                    context.bot, sticker, job_dir, no
                )
                if not result.ok:
                    raise converter.ConversionError("；".join(result.issues))
            except (converter.ConversionError, TelegramError, OSError) as e:
                logger.warning("第 %d 張轉檔失敗：%s", no, e)
                failures.append(f"第 {no} 張轉檔失敗：{e}")
                continue

            # 2) 上傳（第一張會建立套件）
            try:
                await uploader.add(result, sticker.emoji)
            except (TelegramError, emoji_uploader.UploadError) as e:
                logger.warning("第 %d 張上傳失敗：%s", no, e)
                failures.append(f"第 {no} 張上傳失敗：{e}")
            finally:
                result.path.unlink(missing_ok=True)  # 上傳完即刻刪，慳空間

        # 3) 最終報告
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
        converter.cleanup_job(job_dir)
        context.user_data["busy"] = False


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "👋 你好！我可以幫你將 Sticker 轉做 Custom Emoji。\n\n"
        "而家請你：\n"
        "1️⃣ 直接轉發任何一張 Sticker 畀我，或者\n"
        "2️⃣ 貼上貼圖連結，例如 https://t.me/addstickers/xxx\n\n"
        "我會自動轉換成套貼圖，並幫你建立一個新嘅\n"
        "Custom Emoji 套件，完成後傳連結畀你。\n"
        "輸入 /help 睇更多說明。"
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "📖 使用說明\n\n"
        "• 轉發 / 傳送一張 Sticker → 轉換佢所屬嘅成套貼圖\n"
        "• 貼上 https://t.me/addstickers/xxx → 轉換該套件\n"
        "• 完成後會收到 https://t.me/addemoji/... 連結\n"
        "• 失敗嘅個別貼圖會自動跳過，最後報告數量\n\n"
        "支援格式：\n"
        "🎬 影片 .webm｜✨ 向量 .tgs｜🖼 靜態 .webp"
    )


async def on_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    sticker = update.effective_message.sticker
    if not sticker.set_name:
        # 獨立貼圖（唔屬於任何套件）
        status = await update.effective_message.reply_text(
            "ℹ️ 呢張 Sticker 唔屬於任何貼圖套件，會單獨轉做 1 張 Emoji。"
        )
        await convert_and_upload(
            update, context, status,
            stickers=[sticker], source_name="sticker", source_title="Custom",
        )
        return
    await reply_with_set_info(update, context, sticker.set_name)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    set_name = extract_set_name(update.effective_message.text)
    if not set_name:
        await update.effective_message.reply_text(
            "🤔 我睇唔明呢個訊息。\n"
            "請轉發一張 Sticker，或者貼上 https://t.me/addstickers/xxx 連結。"
        )
        return
    await reply_with_set_info(update, context, set_name)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("處理更新時發生錯誤", exc_info=context.error)


# ---------------------------------------------------------------------------
# Render Web Service 健康檢查伺服器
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

    # concurrent_updates：一個用戶轉緊大套件時，其他用戶都唔會被卡住
    app = Application.builder().token(BOT_TOKEN).concurrent_updates(True).build()

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(MessageHandler(filters.Sticker.ALL, on_sticker))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)

    logger.info("🤖 Bot 啟動中… 按 Ctrl+C 停止")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
