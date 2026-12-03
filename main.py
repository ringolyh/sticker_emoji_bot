"""
Sticker → Custom Emoji Bot
第 1 階段：接收 Sticker / 貼圖連結，讀取並回報貼圖套件資料。
第 2 階段（測試）：下載並試轉套件頭 3 張貼圖，回報檔案大小 / 尺寸，然後清理暫存。

main.py 只負責：載入設定、接收 Telegram 訊息同指令、回覆用戶。
（下載 / 轉檔邏輯喺 converter.py；第 3 階段建立 Emoji 套件會放喺獨立模組。）
"""

import html
import logging
import os
import re
import sys
from collections import Counter

from dotenv import load_dotenv
from telegram import Sticker, StickerSet, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import converter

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

# 第 2 階段測試：每次試轉幾多張
TEST_CONVERT_COUNT = 3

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

    # 存低畀之後第 2 / 3 階段使用
    context.user_data["last_set_name"] = sticker_set.name

    logger.info(
        "User %s 查詢套件 %s（%d 張）",
        update.effective_user.id if update.effective_user else "?",
        sticker_set.name,
        len(sticker_set.stickers),
    )
    await status.edit_text(
        build_set_summary(sticker_set),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )

    # 第 2 階段測試：試轉頭幾張
    await run_test_conversion(update, context, sticker_set.stickers[:TEST_CONVERT_COUNT])


def format_result_line(no: int, result: "converter.ConversionResult") -> str:
    """將單張轉檔結果整理成一行回覆（HTML）。"""
    icon = "✅" if result.ok else "❌"
    line = (
        f"{icon} <b>第 {no} 張</b> {FORMAT_LABELS[result.fmt]}\n"
        f"    大小：<b>{result.size_kb:.1f} KB</b>｜尺寸：<b>{result.width}x{result.height}</b> px"
    )
    if result.duration is not None:
        line += f"｜長度：{result.duration:.2f}s"
    if result.notes:
        line += "\n    " + html.escape("；".join(result.notes))
    if result.issues:
        line += "\n    ⚠️ " + html.escape("；".join(result.issues))
    return line


async def run_test_conversion(
    update: Update, context: ContextTypes.DEFAULT_TYPE, stickers: list[Sticker]
) -> None:
    """下載並試轉指定貼圖（通常係套件頭 3 張），回報結果，最後清理暫存檔。"""
    if not stickers:
        return

    progress = await update.effective_message.reply_text(
        f"⚙️ 開始試轉 {len(stickers)} 張貼圖…"
    )
    job_dir = converter.create_job_dir()
    lines: list[str] = []
    all_ok = True

    try:
        for no, sticker in enumerate(stickers, start=1):
            await progress.edit_text(f"⚙️ 轉換緊第 {no}/{len(stickers)} 張…")
            try:
                result = await converter.download_and_convert(
                    context.bot, sticker, job_dir, no
                )
            except (converter.ConversionError, TelegramError, OSError) as e:
                logger.warning("第 %d 張轉檔失敗：%s", no, e)
                all_ok = False
                lines.append(
                    f"❌ <b>第 {no} 張</b> {FORMAT_LABELS[sticker_format(sticker)]}\n"
                    f"    轉檔失敗：{html.escape(str(e))}"
                )
                continue
            all_ok &= result.ok
            lines.append(format_result_line(no, result))
    finally:
        converter.cleanup_job(job_dir)

    footer = (
        "🎉 全部符合 Custom Emoji 規格！暫存檔已自動刪除。"
        if all_ok
        else "⚠️ 有貼圖未符合規格，請睇上面詳情。暫存檔已刪除。"
    )
    await progress.edit_text(
        "🧪 <b>轉檔測試結果</b>\n\n" + "\n\n".join(lines) + "\n\n" + footer,
        parse_mode=ParseMode.HTML,
    )


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "👋 你好！我可以幫你將 Sticker 轉做 Custom Emoji。\n\n"
        "而家請你：\n"
        "1️⃣ 直接轉發任何一張 Sticker 畀我，或者\n"
        "2️⃣ 貼上貼圖連結，例如 https://t.me/addstickers/xxx\n\n"
        "我會話你知套件名稱、貼圖數量同格式，\n"
        "並試轉頭 3 張做 Custom Emoji 格式（測試中）。\n"
        "輸入 /help 睇更多說明。"
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "📖 使用說明\n\n"
        "• 轉發 / 傳送一張 Sticker → 讀取佢所屬嘅套件\n"
        "• 貼上 https://t.me/addstickers/xxx → 讀取該套件\n"
        "• 讀取後會自動試轉頭 3 張，回報大小同尺寸\n\n"
        "支援格式：\n"
        "🎬 影片 .webm｜✨ 向量 .tgs｜🖼 靜態 .webp"
    )


async def on_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    sticker = update.effective_message.sticker
    if not sticker.set_name:
        # 獨立貼圖（唔屬於任何套件）
        await update.effective_message.reply_text(
            "ℹ️ 呢張 Sticker 唔屬於任何貼圖套件。\n"
            f"格式：{FORMAT_LABELS[sticker_format(sticker)]}"
        )
        await run_test_conversion(update, context, [sticker])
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
# 入口
# ---------------------------------------------------------------------------
def main() -> None:
    if not BOT_TOKEN:
        sys.exit("❌ 未設定 BOT_TOKEN！請複製 .env.example 做 .env 並填入 Token。")
    if not converter.check_ffmpeg():
        sys.exit("❌ 搵唔到 ffmpeg / ffprobe！請先安裝：sudo apt-get install -y ffmpeg")

    # 清走上次殘留嘅暫存檔
    converter.cleanup_all_temp()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(MessageHandler(filters.Sticker.ALL, on_sticker))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)

    logger.info("🤖 Bot 啟動中… 按 Ctrl+C 停止")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
