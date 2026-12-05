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
import subprocess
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
    MessageEntity,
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

# 輕量 LINE Sticker / Emoji URL 偵測正則（不觸發 httpx / line_scraper 載入）
LINE_URL_DETECT_RE = re.compile(
    r"https?://(?:(?:www\.)?line\.me/S/(?:sticker/\d+[^\s]*|emoji/?\?[^\s]*)|"
    r"store\.line\.me/(?:stickershop|emojishop)/product/[A-Za-z0-9]+[^\s]*)",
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

ANIM_MODE_LABELS = {
    "static": "🖼️ 靜態原圖 (Static)",
    "wiggle": "💃 搖擺郁動 (Wiggle)",
    "bounce": "🦘 Q彈跳動 (Bounce)",
    "pulse": "💓 心跳放大 (Pulse)",
}

SPLIT_MODE_LABELS = {
    "yes": "✂️ 自動切割多張",
    "no": "🖼️ 當單張圖處理",
}

TG_TARGET_LABELS = {
    "emoji": "✨ TG Custom Emoji",
    "wa": "💚 WhatsApp (.wastickers)",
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
    kind: str                       # "tg_pack" | "threads" | "upload" | "line" | "rename"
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

    def get_pending_selection(self, user_id: int) -> UserSession | None:
        self.cleanup_expired()
        candidates = [
            sess for sess in self._store.values()
            if sess.user_id == user_id and sess.data.get("awaiting_selection")
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda s: s.created_at, reverse=True)
        return candidates[0]

    def get_pending_title(self, user_id: int) -> UserSession | None:
        self.cleanup_expired()
        candidates = [
            sess for sess in self._store.values()
            if sess.user_id == user_id and sess.data.get("awaiting_title")
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda s: s.created_at, reverse=True)
        return candidates[0]

    def get_pending_rename(self, user_id: int) -> UserSession | None:
        self.cleanup_expired()
        candidates = [
            sess for sess in self._store.values()
            if sess.user_id == user_id
            and sess.kind == "rename"
            and sess.data.get("rename_step") in ("awaiting_pack", "awaiting_title")
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda s: s.created_at, reverse=True)
        return candidates[0]

    def clear_pending_selections(self, user_id: int) -> None:
        self.cleanup_expired()
        for sess in self._store.values():
            if sess.user_id == user_id and sess.data.get("awaiting_selection"):
                sess.data["awaiting_selection"] = False

    def clear_pending_inputs(self, user_id: int) -> None:
        """清除所有等待回覆狀態（編號篩選 / 自訂名稱 / /rename 流程）。"""
        self.cleanup_expired()
        rename_ids: list[str] = []
        for sid, sess in self._store.items():
            if sess.user_id != user_id:
                continue
            if sess.data.get("awaiting_selection"):
                sess.data["awaiting_selection"] = False
            if sess.data.get("awaiting_title"):
                sess.data["awaiting_title"] = False
            if sess.kind == "rename":
                rename_ids.append(sid)
        for sid in rename_ids:
            self._store.pop(sid, None)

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


def extract_line_url_light(text: str) -> str | None:
    """輕量正則抽出 LINE 貼圖／表情貼連結（不載入 line_scraper）。"""
    match = LINE_URL_DETECT_RE.search(text or "")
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


SELECT_PROMPT_TEXT = (
    "請直接回覆想保留嘅編號，例如：<code>1-29</code> 或 <code>1-15, 18, 20-29</code>"
    "（回覆 <code>all</code> 全選，或 <code>cancel</code> 取消）"
)


def build_select_choice_keyboard(
    prefix: str, session_id: str, total: int, back_cb: str | None = None
) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(f"✅ 全部要 (共 {total} 個)", callback_data=f"{prefix}:{session_id}:sel:all")],
        [InlineKeyboardButton("🔢 出編號預覽圖自選", callback_data=f"{prefix}:{session_id}:sel:pick")],
    ]
    if back_cb:
        rows.append([InlineKeyboardButton("⬅️ 返回上一步", callback_data=back_cb)])
    return InlineKeyboardMarkup(rows)


def build_tg_target_keyboard(
    session_id: str, back_cb: str | None = None
) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("✨ 轉做 TG Custom Emoji", callback_data=f"tg:{session_id}:emoji")],
        [InlineKeyboardButton("💚 轉做 WhatsApp (.wastickers)", callback_data=f"tg:{session_id}:wa")],
    ]
    if back_cb:
        rows.append([InlineKeyboardButton("⬅️ 返回重選貼圖", callback_data=back_cb)])
    return InlineKeyboardMarkup(rows)


def build_split_keyboard(
    prefix: str, session_id: str, is_threads: bool = False, back_cb: str | None = None
) -> InlineKeyboardMarkup:
    yes_label = "✂️ 自動切割成多張" if is_threads else "✂️ 自動切割合集圖 (變多張)"
    no_label = "🖼️ 保留單張" if is_threads else "🖼️ 當單張圖處理"
    rows = [
        [InlineKeyboardButton(yes_label, callback_data=f"{prefix}:{session_id}:split:yes")],
        [InlineKeyboardButton(no_label, callback_data=f"{prefix}:{session_id}:split:no")],
    ]
    if back_cb:
        rows.append([InlineKeyboardButton("⬅️ 返回上一步", callback_data=back_cb)])
    return InlineKeyboardMarkup(rows)


def build_bg_keyboard(
    prefix: str, session_id: str, back_cb: str | None = None
) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("⚡ 純色極速去背 (預設)", callback_data=f"{prefix}:{session_id}:bg:local")],
        [InlineKeyboardButton("🪄 AI 精準去背 (API)", callback_data=f"{prefix}:{session_id}:bg:api")],
        [InlineKeyboardButton("🖼️ 原圖不去背", callback_data=f"{prefix}:{session_id}:bg:none")],
    ]
    if back_cb:
        rows.append([InlineKeyboardButton("⬅️ 返回上一步", callback_data=back_cb)])
    return InlineKeyboardMarkup(rows)


def build_anim_keyboard(
    prefix: str, session_id: str, back_cb: str | None = None
) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("🖼️ 靜態原圖 (Static)", callback_data=f"{prefix}:{session_id}:anim:static")],
        [InlineKeyboardButton("💃 搖擺郁動 (Wiggle)", callback_data=f"{prefix}:{session_id}:anim:wiggle")],
        [InlineKeyboardButton("🦘 Q彈跳動 (Bounce)", callback_data=f"{prefix}:{session_id}:anim:bounce")],
        [InlineKeyboardButton("💓 心跳放大 (Pulse)", callback_data=f"{prefix}:{session_id}:anim:pulse")],
    ]
    if back_cb:
        rows.append([InlineKeyboardButton("⬅️ 返回上一步", callback_data=back_cb)])
    return InlineKeyboardMarkup(rows)


def build_output_keyboard(
    prefix: str, session_id: str, back_cb: str | None = None
) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("🎨 整成 TG Sticker Pack", callback_data=f"{prefix}:{session_id}:out:tg_sticker")],
        [InlineKeyboardButton("✨ 整成 TG Custom Emoji", callback_data=f"{prefix}:{session_id}:out:tg_emoji")],
        [InlineKeyboardButton("💚 整成 WhatsApp (.wastickers)", callback_data=f"{prefix}:{session_id}:out:wa")],
        [InlineKeyboardButton("📦 TG + WhatsApp 全部要", callback_data=f"{prefix}:{session_id}:out:all")],
    ]
    if back_cb:
        rows.append([InlineKeyboardButton("⬅️ 返回上一步", callback_data=back_cb)])
    return InlineKeyboardMarkup(rows)


CUSTOM_TITLE_PROMPT_TEXT = (
    "請直接輸入新嘅貼圖包名稱（中英文、Emoji 皆可，最多 64 字；輸入 <code>cancel</code> 取消）："
)


def build_title_choice_keyboard(
    prefix: str, session_id: str, back_cb: str | None = None
) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("✅ 用預設名直接整", callback_data=f"{prefix}:{session_id}:title:default")],
        [InlineKeyboardButton("✏️ 自訂名稱", callback_data=f"{prefix}:{session_id}:title:custom")],
    ]
    if back_cb:
        rows.append([InlineKeyboardButton("⬅️ 返回上一步", callback_data=back_cb)])
    return InlineKeyboardMarkup(rows)


def _default_pack_title_for_session(sess: UserSession, target: str) -> str:
    data = sess.data
    if sess.kind == "tg_pack":
        if data.get("standalone_sticker"):
            return emoji_uploader.build_title(data.get("title") or "Custom")
        title = data.get("title") or "Sticker Pack"
        if target == "emoji":
            return emoji_uploader.build_title(title)
        return title.strip() or "Sticker Pack"
    if sess.kind == "threads":
        op_username = data.get("op_username") or "threads"
        base = f"@{op_username} Threads"
    elif sess.kind == "upload":
        base = data.get("title") or "Custom"
    elif sess.kind == "line":
        kind = data.get("kind", "sticker")
        base = data.get("title") or ("LINE Emoji" if kind == "emoji" else "LINE Stickers")
    else:
        base = data.get("title") or "Custom"

    if target == "tg_sticker":
        return emoji_uploader.build_title(base, tag=" Stickers")
    if target == "tg_emoji":
        return emoji_uploader.build_title(base, tag=" Emoji")
    return (base or "Sticker Pack").strip()


def _session_summary_before_title(sess: UserSession, target: str) -> str:
    data = sess.data
    if sess.kind == "tg_pack":
        if data.get("standalone_sticker"):
            return (
                "🎨 <b>獨立貼圖轉換（Custom Emoji）</b>\n"
                f"<b>目標格式：</b>{TG_TARGET_LABELS.get(target, target)}"
            )
        title = html.escape(data.get("title") or "Sticker Pack")
        set_name = html.escape(data.get("set_name") or "")
        total = int(data.get("total") or 0)
        sel = data.get("selected_indices")
        count_line = f"{len(sel)} / {total} 張（已自選）" if sel else f"{total} 張"
        return (
            "📦 <b>貼圖套件資料</b>\n\n"
            f"<b>原套件：</b>{title}（<code>{set_name}</code>）\n"
            f"<b>轉換張數：</b>{count_line}\n"
            f"<b>輸出目標：</b>{TG_TARGET_LABELS.get(target, target)}"
        )
    if sess.kind == "threads":
        lines = [build_threads_summary_html(data)]
        if data.get("image_count", 0) > 0:
            if data.get("split_sheets"):
                lines.append("<b>合集切割：</b>✂️ 自動切割成多張")
            else:
                bg_mode = data.get("bg_mode", "local")
                lines.append(f"<b>去背模式：</b>{BG_MODE_LABELS.get(bg_mode, bg_mode)}")
            anim_mode = data.get("anim_mode", "static")
            lines.append(f"<b>動態效果：</b>{ANIM_MODE_LABELS.get(anim_mode, anim_mode)}")
        lines.append(f"<b>輸出目標：</b>{OUT_TARGET_LABELS.get(target, target)}")
        return "\n".join(lines)
    if sess.kind == "upload":
        split_mode = data.get("split_mode", "no")
        bg_mode = data.get("bg_mode", "local")
        anim_mode = data.get("anim_mode", "static")
        lines = [
            build_upload_summary_html(data),
            f"<b>切割設定：</b>{SPLIT_MODE_LABELS.get(split_mode, split_mode)}",
        ]
        if split_mode != "yes":
            lines.append(f"<b>去背模式：</b>{BG_MODE_LABELS.get(bg_mode, bg_mode)}")
        lines.append(f"<b>動態效果：</b>{ANIM_MODE_LABELS.get(anim_mode, anim_mode)}")
        lines.append(f"<b>輸出目標：</b>{OUT_TARGET_LABELS.get(target, target)}")
        return "\n".join(lines)
    if sess.kind == "line":
        lines = [build_line_summary_html(data)]
        if not data.get("has_animation", False):
            anim_mode = data.get("anim_mode", "static")
            lines.append(f"<b>動態效果：</b>{ANIM_MODE_LABELS.get(anim_mode, anim_mode)}")
        lines.append(f"<b>輸出目標：</b>{OUT_TARGET_LABELS.get(target, target)}")
        return "\n".join(lines)
    return f"<b>輸出目標：</b>{OUT_TARGET_LABELS.get(target, target)}"


def _build_title_confirm_message(
    sess: UserSession, prefix: str, target: str, back_cb: str | None
) -> tuple[str, InlineKeyboardMarkup]:
    info_block = _session_summary_before_title(sess, target)
    default_title = _default_pack_title_for_session(sess, target)
    text = (
        f"{info_block}\n\n"
        f"🏷️ <b>預設貼圖包名稱：</b><code>{html.escape(default_title)}</code>\n\n"
        "👇 <b>要直接用預設名稱定自訂新名？</b>"
    )
    return text, build_title_choice_keyboard(prefix, sess.session_id, back_cb=back_cb)


def _build_custom_title_prompt_message(
    sess: UserSession, prefix: str, target: str, back_cb: str | None
) -> tuple[str, InlineKeyboardMarkup]:
    info_block = _session_summary_before_title(sess, target)
    default_title = _default_pack_title_for_session(sess, target)
    rows = [
        [InlineKeyboardButton("✅ 用預設名直接整", callback_data=f"{prefix}:{sess.session_id}:title:default")]
    ]
    if back_cb:
        rows.append([InlineKeyboardButton("⬅️ 返回上一步", callback_data=back_cb)])
    text = (
        f"{info_block}\n\n"
        f"🏷️ <b>預設名稱：</b><code>{html.escape(default_title)}</code>\n\n"
        f"✏️ {CUSTOM_TITLE_PROMPT_TEXT}"
    )
    return text, InlineKeyboardMarkup(rows)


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
    grid_line = ""
    if data.get("has_grid"):
        grid_line = f"\n<b>格線偵測：</b>✂️ 疑似合集圖（約 {data.get('grid_hint_count', 0)} 格）"
    return (
        "🧵 <b>Threads 公開帖文媒體</b>\n\n"
        f"<b>作者：</b><code>@{op}</code>\n"
        f"<b>搵到媒體：</b>共 {total} 個（{media_desc}）\n"
        f"<b>來源分佈：</b>{chain_line}{grid_line}"
    )


def build_upload_summary_html(data: dict[str, Any]) -> str:
    w = data.get("width", 0)
    h = data.get("height", 0)
    lines = [
        "🖼 <b>收到靜態圖片</b>",
        "",
        f"<b>尺寸：</b>{w} × {h} px",
    ]
    if data.get("is_grid"):
        lines.append(
            f"<b>合集偵測：</b>🔍 偵測到約 <b>{data.get('detected_count', 0)}</b> 格"
            f"（{data.get('rows', 0)} 列 × {data.get('cols', 0)} 欄）"
        )
    else:
        lines.append("<b>合集偵測：</b>單張圖片（如有多格亦可嘗試自動切割）")
    return "\n".join(lines)


def build_line_summary_html(data: dict[str, Any]) -> str:
    kind_label = "LINE 表情貼 (Emoji)" if data.get("kind") == "emoji" else "LINE 貼圖"
    title = html.escape(data.get("title") or "LINE Pack")
    total = data.get("total_count", 0)
    res_type = data.get("resource_type") or ("ANIMATION" if data.get("has_animation") else "STATIC")
    anim_text = (
        f"✨ 動態貼圖（{html.escape(res_type)}）"
        if data.get("has_animation")
        else "🖼️ 靜態透明 PNG"
    )
    link = html.escape(data.get("url") or "")
    link_line = f'\n🔗 <a href="{link}">開啟 LINE 商店頁</a>' if link else ""
    return (
        f"🟢 <b>{kind_label}</b>\n\n"
        f"<b>名稱：</b>{title}\n"
        f"<b>總數：</b>{total} 個\n"
        f"<b>類型：</b>{anim_text}（已自動跳過去背）"
        f"{link_line}"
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
    """讀取 TG 套件資料；若多於 1 張先詢問全部或編號自選，否則直接選目標格式。"""
    message = update.effective_message
    user = update.effective_user
    user_id = user.id if user else 0
    SESSIONS.clear_pending_inputs(user_id)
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

    total = len(sticker_set.stickers)
    sess = SESSIONS.create(
        user_id=user_id,
        kind="tg_pack",
        data={
            "set_name": sticker_set.name,
            "title": sticker_set.title,
            "total": total,
            "selected_indices": None,
            "awaiting_selection": False,
            "awaiting_title": False,
            "custom_title": None,
        },
    )
    summary = build_set_summary(sticker_set)
    if total > 1:
        await status.edit_text(
            f"{summary}\n\n👇 <b>呢套貼圖有 {total} 張，你想全部轉定自選編號？</b>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=build_select_choice_keyboard("tg", sess.session_id, total),
        )
    else:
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
    custom_title: str | None = None,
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
                pack_title = (
                    custom_title
                    if custom_title
                    else emoji_uploader.build_title(source_title)
                )
                uploader = emoji_uploader.EmojiUploader(
                    context.bot,
                    user_id=user.id,
                    set_name=emoji_uploader.generate_set_name(source_name, bot_username),
                    title=pack_title,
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
    stickers_override: list[Sticker] | None = None,
    custom_title: str | None = None,
) -> None:
    """將 TG 貼圖套件逐張轉成 WhatsApp .wastickers 並直接傳送俾用戶。"""
    if context.user_data.get("busy"):
        await status.edit_text("⏳ 你上一個套件仲處理緊，請等佢完成先再試。")
        return
    context.user_data["busy"] = True

    # 懶載入 WhatsApp 轉檔模組
    from modules import wa_converter

    stickers = list(stickers_override) if stickers_override is not None else list(sticker_set.stickers)
    total = len(stickers)
    pack_base_title = (custom_title or "").strip() or sticker_set.title
    header = build_set_summary(sticker_set)
    if custom_title:
        header += f"\n<b>自訂套件名稱：</b>{html.escape(pack_base_title)}"
    if stickers_override is not None and total != len(sticker_set.stickers):
        header += f"\n\n✂️ <b>已自選保留：</b>{total} / {len(sticker_set.stickers)} 張"
    progress = ProgressMessage(status, header)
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
                    pack_base_title,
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
                    f"<b>標題：</b>{html.escape(pack_base_title)}",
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
    """擷取 Threads 公開帖文媒體、檢查合集圖，並引導用戶完成設定流程（支援多項目編號自選）。"""
    message = update.effective_message
    user = update.effective_user
    user_id = user.id if user else 0
    SESSIONS.clear_pending_inputs(user_id)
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

    # 若帖文包含圖片，串流檢查前 3 張高解像度圖片係咪多格合集圖（隨查隨刪）
    has_grid = False
    grid_hint_count = 0
    if result.image_count > 0:
        from modules import sheet_splitter

        image_urls = [it.url for it in result.items if it.media_type == "image"][:3]
        try:
            with tempfile.TemporaryDirectory(prefix="th_probe_") as probe_dir:
                probe_root = Path(probe_dir)
                for p_idx, img_url in enumerate(image_urls, start=1):
                    probe_path = probe_root / f"probe_{p_idx}.img"
                    try:
                        await asyncio.to_thread(
                            threads_scraper.download_media_to_path, img_url, probe_path
                        )
                        det = await asyncio.to_thread(
                            sheet_splitter.detect_sprite_sheet, probe_path
                        )
                        if max(det.width, det.height) >= 400 and det.is_grid:
                            has_grid = True
                            grid_hint_count = max(grid_hint_count, len(det.boxes))
                            break
                    except Exception as e:
                        logger.debug("略過 Threads 合集預檢第 %d 張：%s", p_idx, e)
                    finally:
                        probe_path.unlink(missing_ok=True)
                        gc.collect()
        except Exception as e:
            logger.debug("Threads 合集預檢出錯：%s", e)

    total_items = len(result.items)
    session_data = {
        "url": result.url,
        "shortcode": result.shortcode,
        "op_username": result.op_username,
        "total_count": total_items,
        "image_count": result.image_count,
        "video_count": result.video_count,
        "main_post_count": result.main_post_count,
        "self_reply_count": result.self_reply_count,
        "has_grid": has_grid,
        "grid_hint_count": grid_hint_count,
        "split_sheets": False,
        "bg_mode": "local" if result.image_count > 0 else "none",
        "anim_mode": "static",
        "selection_scope": "items",
        "awaiting_selection": False,
        "sheet_boxes": None,
        "sheet_bg_color": None,
        "sheet_transparent_bg": False,
        # 只存輕量 dict，唔保留任何 HTML / 原始 JSON
        "items": [
            {
                "media_type": item.media_type,
                "url": item.url,
                "preview_url": item.preview_url,
                "from_self_reply": item.from_self_reply,
            }
            for item in result.items
        ],
    }
    sess = SESSIONS.create(
        user_id=user_id,
        kind="threads",
        data=session_data,
    )
    summary = build_threads_summary_html(session_data)

    if total_items > 1:
        await status.edit_text(
            f"{summary}\n\n👇 <b>呢條帖文共有 {total_items} 個媒體，你想全部轉定自選編號？</b>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=build_select_choice_keyboard("th", sess.session_id, total_items),
        )
    elif result.image_count > 0 and has_grid:
        await status.edit_text(
            f"{summary}\n\n"
            f"🔍 <b>偵測到高解像度合集圖（約 {grid_hint_count} 格）！</b>\n"
            "<b>步驟 1：係咪要自動切割合集圖？</b>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=build_split_keyboard("th", sess.session_id, is_threads=True),
        )
    elif result.image_count > 0:
        await status.edit_text(
            f"{summary}\n\n"
            "<b>步驟 1 / 3：請選擇圖片去背模式</b>\n"
            "（透明 PNG 會自動跳過去背；影片會直接轉檔）",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=build_bg_keyboard("th", sess.session_id),
        )
    else:
        await status.edit_text(
            f"{summary}\n\n"
            "<b>帖文只有影片／動態貼圖，請選擇輸出目標：</b>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=build_output_keyboard("th", sess.session_id, back_cb=None),
        )


def _is_single_frame_gif(path: Path) -> bool:
    """檢查 .gif 係咪只有 1 格（靜態 GIF 改行靜態圖片流程）。"""
    from PIL import Image

    with Image.open(path) as im:
        return getattr(im, "n_frames", 1) <= 1


def _is_animated_pillow(path: Path) -> bool:
    """檢查圖片檔（GIF / WebP）係咪多幀動態圖片。"""
    from PIL import Image

    try:
        with Image.open(path) as im:
            return getattr(im, "n_frames", 1) > 1
    except OSError:
        return False


def _animated_webp_to_webm(
    src: Path,
    dst: Path,
    canvas_size: int = 512,
    max_duration: float = converter.SAFE_MAX_DURATION,
) -> Path:
    """用 Pillow 逐幀解碼動態 WebP 並經 pipe 轉成透明 VP9 .webm（統一由 converter 執行時長安全控制）。"""
    del max_duration
    return converter.convert_animated_webp_to_webm(src, dst, canvas_size=canvas_size)


# ---------------------------------------------------------------------------
# 編號預覽圖（Contact Sheet）串流生成同傳送
# ---------------------------------------------------------------------------
async def _safe_edit_status(status: Message, text: str, **kwargs) -> None:
    """安全更新進度／錯誤訊息，若原訊息未能編輯則自動改用 reply_text 補發。"""
    try:
        await status.edit_text(text, **kwargs)
    except BadRequest as e:
        if "not modified" in str(e).lower():
            return
        try:
            await status.reply_text(text, **kwargs)
        except Exception:
            pass
    except Exception:
        try:
            await status.reply_text(text, **kwargs)
        except Exception:
            pass


async def _send_contact_sheet_page(bot, chat_id: int, page) -> None:
    caption = (
        f"🔢 編號預覽圖 第 {page.page_num}/{page.total_pages} 頁"
        f"（編號 {page.start_index}-{page.end_index}）"
    )

    async def _do_send():
        with page.path.open("rb") as fh:
            return await bot.send_photo(
                chat_id=chat_id,
                photo=fh,
                caption=caption,
                read_timeout=60,
                write_timeout=60,
            )

    try:
        await emoji_uploader.call_with_retry(_do_send)
    finally:
        page.path.unlink(missing_ok=True)
        gc.collect()


async def send_tg_pack_contact_sheets(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status: Message,
    sess: UserSession,
) -> None:
    """有限並發下載 TG Sticker 縮圖並串流生成多頁編號預覽圖，單張失敗改用 ? 佔位格。"""
    from modules import selector  # 懶載入

    if context.user_data.get("busy"):
        await status.edit_text("⏳ 你上一個任務仲處理緊，請等佢完成先再試。")
        return
    context.user_data["busy"] = True

    try:
        sticker_set = await context.bot.get_sticker_set(sess.data["set_name"])
    except TelegramError as e:
        context.user_data["busy"] = False
        await _safe_edit_status(
            status,
            f"⚠️ 讀取貼圖套件失敗（{html.escape(selector.format_error_brief(e))}）",
            parse_mode=ParseMode.HTML,
        )
        return

    stickers = list(sticker_set.stickers)
    total = len(stickers)
    sess.data["total"] = total
    progress = ProgressMessage(status, build_set_summary(sticker_set))
    chat_id = update.effective_chat.id

    try:
        if CONVERSION_SEMAPHORE.locked():
            await progress.update("⏳ 系統處理緊另一個任務，預覽圖請求已加入排隊…", force=True)

        async with CONVERSION_SEMAPHORE:
            with tempfile.TemporaryDirectory(prefix="cs_tg_") as tmp_dir:
                work_dir = Path(tmp_dir)
                await progress.update(f"🖼️ 製作緊編號預覽圖（共 {total} 張）…", force=True)

                async def _fetch_tg_thumb(idx: int, sticker: Sticker, root_dir: Path) -> Path:
                    thumb_obj = getattr(sticker, "thumbnail", None) or sticker
                    if thumb_obj is sticker:
                        ext = (
                            ".tgs"
                            if sticker.is_animated
                            else (".webm" if sticker.is_video else ".webp")
                        )
                    else:
                        ext = ".webp"
                    thumb_path = root_dir / f"t_{idx:03d}{ext}"
                    try:
                        tg_file = await context.bot.get_file(thumb_obj.file_id)
                        await tg_file.download_to_drive(custom_path=thumb_path)
                        return thumb_path
                    except BaseException:
                        thumb_path.unlink(missing_ok=True)
                        raise

                async def _on_page(page) -> None:
                    await _send_contact_sheet_page(context.bot, chat_id, page)

                async def _on_progress(done: int, tot: int, failed: int) -> None:
                    fail_note = f"（{failed} 個改用佔位格）" if failed > 0 else ""
                    await progress.update(
                        f"🖼️ 準備縮圖 {done}/{tot}{fail_note}…\n{progress_bar(done, tot)}"
                    )

                stats = await selector.stream_contact_sheets_async(
                    stickers,
                    work_dir,
                    _fetch_tg_thumb,
                    _on_page,
                    _on_progress,
                    max_concurrency=3,
                    item_timeout=15.0,
                    gc_interval=10,
                )

        SESSIONS.clear_pending_inputs(sess.user_id)
        sess.data["awaiting_selection"] = True
        warn_line = (
            f"\n⚠️ 其中 {stats.failed_items} 張縮圖讀取逾時／失敗，已改用灰色「?」佔位格（仍然可正常自選編號）。"
            if stats.failed_items > 0
            else ""
        )
        await _safe_edit_status(
            status,
            f"{build_set_summary(sticker_set)}\n\n"
            f"🖼️ <b>已發送編號預覽圖（共 {total} 張）！</b>{warn_line}\n"
            f"{SELECT_PROMPT_TEXT}",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception as e:
        logger.exception("生成 TG 貼圖預覽圖失敗")
        await _safe_edit_status(
            status,
            f"⚠️ 生成編號預覽圖失敗（原因：{html.escape(selector.format_error_brief(e))}），請稍後再試。",
            parse_mode=ParseMode.HTML,
        )
    finally:
        context.user_data["busy"] = False
        gc.collect()
        selector._trim_malloc()


async def send_threads_contact_sheets(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status: Message,
    sess: UserSession,
) -> None:
    """生成 Threads 多媒體（或單張合集切格）嘅編號預覽圖：限最多 3 個並發下載 + 單張 ? 容錯 + 512MB 安全清理。"""
    import httpx
    from modules import selector, threads_scraper  # 懶載入

    if context.user_data.get("busy"):
        await status.edit_text("⏳ 你上一個任務仲處理緊，請等佢完成先再試。")
        return
    context.user_data["busy"] = True

    data = sess.data
    scope = data.get("selection_scope", "items")
    summary = build_threads_summary_html(data)
    progress = ProgressMessage(status, summary)
    chat_id = update.effective_chat.id
    failed_items = 0

    try:
        if CONVERSION_SEMAPHORE.locked():
            await progress.update("⏳ 系統處理緊另一個任務，預覽圖請求已加入排隊…", force=True)

        async with CONVERSION_SEMAPHORE:
            with tempfile.TemporaryDirectory(prefix="cs_th_") as tmp_dir:
                work_dir = Path(tmp_dir)
                if scope == "sheet":
                    from PIL import Image
                    from modules import sheet_splitter

                    item = data["items"][0]
                    src_img_path = work_dir / "sheet_src.img"
                    await progress.update("🖼️ 下載並分析合集圖格數中…", force=True)
                    await asyncio.to_thread(
                        threads_scraper.download_media_to_path, item["url"], src_img_path
                    )
                    det = await asyncio.to_thread(sheet_splitter.detect_sprite_sheet, src_img_path)
                    if not det.boxes:
                        await _safe_edit_status(
                            status, "⚠️ 未能切割此圖片，請改用單張模式或直接全部轉換。"
                        )
                        return
                    data["sheet_boxes"] = [[b.x0, b.y0, b.x1, b.y1] for b in det.boxes]
                    data["sheet_bg_color"] = list(det.bg_color) if det.bg_color else None
                    data["sheet_transparent_bg"] = det.transparent_bg

                    total = len(det.boxes)
                    builder = selector.ContactSheetBuilder(work_dir, total_items=total, gc_interval=10)
                    await progress.update(f"🖼️ 製作緊切割編號預覽圖（共 {total} 格）…", force=True)
                    try:
                        with Image.open(src_img_path) as sheet_im:
                            sheet_im.seek(0)
                            for idx, box in enumerate(det.boxes, start=1):
                                if idx == 1 or idx % 8 == 0 or idx == total:
                                    await progress.update(
                                        f"🖼️ 製作縮圖 {idx}/{total}…\n{progress_bar(idx - 1, total)}"
                                    )
                                cell_png = work_dir / f"c_{idx:03d}.png"
                                page = None
                                try:
                                    await asyncio.to_thread(
                                        sheet_splitter.slice_cell_to_png,
                                        sheet_im,
                                        box,
                                        det.bg_color,
                                        det.transparent_bg,
                                        cell_png,
                                        92,
                                    )
                                    page = await asyncio.to_thread(
                                        builder.add_from_file, idx, cell_png, True
                                    )
                                except Exception as e:
                                    logger.warning("合集預覽第 %d 格失敗，改用 ? 佔位格：%s", idx, e)
                                    cell_png.unlink(missing_ok=True)
                                    page = await asyncio.to_thread(builder.add_placeholder, idx)
                                if page is not None:
                                    await _send_contact_sheet_page(context.bot, chat_id, page)
                        for page in builder.finish():
                            if page.path.exists():
                                await _send_contact_sheet_page(context.bot, chat_id, page)
                        failed_items = builder.failed_count
                    except Exception:
                        builder.finish()
                        raise
                    finally:
                        src_img_path.unlink(missing_ok=True)
                else:
                    items = data.get("items", [])
                    total = len(items)
                    await progress.update(f"🖼️ 製作緊編號預覽圖（共 {total} 個媒體）…", force=True)

                    headers = {
                        **threads_scraper.MEDIA_DOWNLOAD_HEADERS,
                        "User-Agent": (
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                        ),
                    }
                    thumb_max_bytes = 15 * 1024 * 1024
                    limits = httpx.Limits(max_connections=3, max_keepalive_connections=3)
                    timeout = httpx.Timeout(12.0, connect=6.0)

                    async with httpx.AsyncClient(
                        limits=limits,
                        timeout=timeout,
                        follow_redirects=True,
                        headers=headers,
                    ) as client:

                        async def _fetch_threads_thumb(
                            idx: int, item: dict[str, Any], root_dir: Path
                        ) -> Path:
                            thumb_url = item.get("preview_url") or item["url"]
                            url_path = (urlparse(thumb_url).path or "").lower()
                            if url_path.endswith(".gif"):
                                ext = ".gif"
                            elif url_path.endswith(".webp"):
                                ext = ".webp"
                            elif item["media_type"] == "video" and not item.get("preview_url"):
                                ext = ".mp4"
                            else:
                                ext = ".img"
                            raw_path = root_dir / f"m_{idx:03d}{ext}"
                            try:
                                need_fallback = False
                                async with client.stream("GET", thumb_url) as resp:
                                    if resp.status_code in (401, 403, 429):
                                        need_fallback = True
                                    elif resp.status_code >= 400:
                                        resp.raise_for_status()
                                    else:
                                        ctype = (resp.headers.get("content-type") or "").lower()
                                        if ctype.startswith("text/html"):
                                            need_fallback = True
                                        else:
                                            written = 0
                                            with raw_path.open("wb") as fh:
                                                async for chunk in resp.aiter_bytes(65536):
                                                    if not chunk:
                                                        continue
                                                    written += len(chunk)
                                                    if written > thumb_max_bytes:
                                                        raise OSError("預覽縮圖超過 15MB 上限")
                                                    fh.write(chunk)
                                            if written > 0:
                                                return raw_path
                                            need_fallback = True

                                if need_fallback:
                                    raw_path.unlink(missing_ok=True)
                                    await asyncio.to_thread(
                                        threads_scraper.download_media_to_path,
                                        thumb_url,
                                        raw_path,
                                        12.0,
                                    )
                                    return raw_path
                                raise OSError("下載預覽縮圖失敗")
                            except BaseException:
                                raw_path.unlink(missing_ok=True)
                                raise

                        async def _on_page(page) -> None:
                            await _send_contact_sheet_page(context.bot, chat_id, page)

                        async def _on_progress(done: int, tot: int, failed: int) -> None:
                            fail_note = f"（{failed} 個改用佔位格）" if failed > 0 else ""
                            await progress.update(
                                f"🖼️ 下載縮圖 {done}/{tot}{fail_note}…\n{progress_bar(done, tot)}"
                            )

                        stats = await selector.stream_contact_sheets_async(
                            items,
                            work_dir,
                            _fetch_threads_thumb,
                            _on_page,
                            _on_progress,
                            max_concurrency=3,
                            item_timeout=15.0,
                            gc_interval=10,
                        )
                        failed_items = stats.failed_items

        SESSIONS.clear_pending_inputs(sess.user_id)
        sess.data["awaiting_selection"] = True
        total_shown = len(data.get("sheet_boxes") or []) if scope == "sheet" else len(data.get("items", []))
        warn_line = (
            f"\n⚠️ 其中 {failed_items} 個項目下載逾時／失敗，已改用灰色「?」佔位格（仍然可正常自選編號）。"
            if failed_items > 0
            else ""
        )
        await _safe_edit_status(
            status,
            f"{summary}\n\n"
            f"🖼️ <b>已發送編號預覽圖（共 {total_shown} 個）！</b>{warn_line}\n"
            f"{SELECT_PROMPT_TEXT}",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception as e:
        logger.exception("生成 Threads 預覽圖失敗")
        await _safe_edit_status(
            status,
            f"⚠️ 生成編號預覽圖失敗（原因：{html.escape(selector.format_error_brief(e))}），請稍後再試。",
            parse_mode=ParseMode.HTML,
        )
    finally:
        context.user_data["busy"] = False
        gc.collect()
        selector._trim_malloc()


async def send_upload_sheet_contact_sheets(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status: Message,
    sess: UserSession,
) -> None:
    """為已上傳合集圖生成編號預覽圖並等待用戶回覆編號。"""
    from PIL import Image
    from modules import selector, sheet_splitter  # 懶載入

    if context.user_data.get("busy"):
        await status.edit_text("⏳ 你上一個任務仲處理緊，請等佢完成先再試。")
        return
    context.user_data["busy"] = True

    data = sess.data
    boxes_raw = data.get("boxes") or []
    total = len(boxes_raw)
    summary = build_upload_summary_html(data)
    progress = ProgressMessage(status, summary)
    chat_id = update.effective_chat.id

    try:
        if CONVERSION_SEMAPHORE.locked():
            await progress.update("⏳ 系統處理緊另一個任務，預覽圖請求已加入排隊…", force=True)

        async with CONVERSION_SEMAPHORE:
            with tempfile.TemporaryDirectory(prefix="cs_up_") as tmp_dir:
                work_dir = Path(tmp_dir)
                src_path = work_dir / "source_image"
                await progress.update("⬇️ 載入圖片製作預覽圖…", force=True)
                tg_file = await context.bot.get_file(data["file_id"])
                await tg_file.download_to_drive(custom_path=src_path)

                bg_list = data.get("bg_color")
                bg_color = (bg_list[0], bg_list[1], bg_list[2]) if bg_list else None
                transparent_bg = bool(data.get("transparent_bg", False))

                builder = selector.ContactSheetBuilder(work_dir, total_items=total, gc_interval=10)
                await progress.update(f"🖼️ 製作緊編號預覽圖（共 {total} 格）…", force=True)
                try:
                    with Image.open(src_path) as sheet_im:
                        sheet_im.seek(0)
                        for idx, coords in enumerate(boxes_raw, start=1):
                            if idx == 1 or idx % 8 == 0 or idx == total:
                                await progress.update(
                                    f"🖼️ 製作縮圖 {idx}/{total}…\n{progress_bar(idx - 1, total)}"
                                )
                            box = sheet_splitter.CellBox(
                                x0=coords[0], y0=coords[1], x1=coords[2], y1=coords[3]
                            )
                            cell_png = work_dir / f"c_{idx:03d}.png"
                            page = None
                            try:
                                await asyncio.to_thread(
                                    sheet_splitter.slice_cell_to_png,
                                    sheet_im,
                                    box,
                                    bg_color,
                                    transparent_bg,
                                    cell_png,
                                    92,
                                )
                                page = await asyncio.to_thread(
                                    builder.add_from_file, idx, cell_png, True
                                )
                            except Exception as e:
                                logger.warning("合集預覽第 %d 格失敗，改用 ? 佔位格：%s", idx, e)
                                cell_png.unlink(missing_ok=True)
                                page = await asyncio.to_thread(builder.add_placeholder, idx)
                            if page is not None:
                                await _send_contact_sheet_page(context.bot, chat_id, page)

                    for page in builder.finish():
                        if page.path.exists():
                            await _send_contact_sheet_page(context.bot, chat_id, page)
                except Exception:
                    builder.finish()
                    raise
                finally:
                    src_path.unlink(missing_ok=True)

        SESSIONS.clear_pending_inputs(sess.user_id)
        sess.data["awaiting_selection"] = True
        warn_line = (
            f"\n⚠️ 其中 {builder.failed_count} 格製作失敗，已改用灰色「?」佔位格（仍然可正常自選編號）。"
            if builder.failed_count > 0
            else ""
        )
        await _safe_edit_status(
            status,
            f"{summary}\n\n"
            f"🖼️ <b>已發送編號預覽圖（共 {total} 格）！</b>{warn_line}\n"
            f"{SELECT_PROMPT_TEXT}",
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        logger.exception("生成合集預覽圖失敗")
        await _safe_edit_status(
            status,
            f"⚠️ 生成編號預覽圖失敗（原因：{html.escape(selector.format_error_brief(e))}），請稍後再試。",
            parse_mode=ParseMode.HTML,
        )
    finally:
        context.user_data["busy"] = False
        gc.collect()
        selector._trim_malloc()


async def _emit_clean_png_to_targets(
    clean_png: Path,
    tag: str,
    anim_mode: str,
    need_tg_emoji: bool,
    tg_uploader: emoji_uploader.EmojiUploader | None,
    need_wa: bool,
    wa_converter,
    wa_files: list,
    job_dir: Path,
) -> bool:
    """將已去背／裁切嘅透明 PNG（靜態或自動動畫）轉檔並上傳／加入 WhatsApp 清單。"""
    succeeded = False
    tg_out_path: Path | None = None
    try:
        if anim_mode == "static":
            if tg_uploader is not None:
                tg_out_path = job_dir / f"tg_{tag}.webp"
                if need_tg_emoji:
                    conv = await asyncio.to_thread(converter.convert_webp, clean_png, tg_out_path)
                else:
                    conv = await asyncio.to_thread(
                        converter.convert_image_to_tg_sticker, clean_png, tg_out_path
                    )
                if not conv.ok:
                    raise converter.ConversionError("；".join(conv.issues))
                await tg_uploader.add(conv, None)
                tg_out_path.unlink(missing_ok=True)
                succeeded = True

            if need_wa and wa_converter is not None:
                wa_dst = job_dir / f"wa_{tag}.webp"
                wa_item = await asyncio.to_thread(
                    wa_converter.convert_static_to_wa_webp, clean_png, wa_dst
                )
                wa_files.append(wa_item)
                succeeded = True
        else:
            from modules import animator  # 懶載入

            if tg_uploader is not None:
                tg_out_path = job_dir / f"tg_{tag}.webm"
                if need_tg_emoji:
                    conv = await asyncio.to_thread(
                        animator.animate_to_tg_emoji, clean_png, tg_out_path, anim_mode
                    )
                else:
                    conv = await asyncio.to_thread(
                        animator.animate_to_tg_sticker, clean_png, tg_out_path, anim_mode
                    )
                if not conv.ok:
                    raise converter.ConversionError("；".join(conv.issues))
                await tg_uploader.add(conv, None)
                tg_out_path.unlink(missing_ok=True)
                succeeded = True

            if need_wa and wa_converter is not None:
                wa_dst = job_dir / f"wa_{tag}.webp"
                wa_item = await asyncio.to_thread(
                    animator.animate_to_wa_webp, clean_png, wa_dst, anim_mode
                )
                wa_files.append(wa_item)
                succeeded = True

        return succeeded
    finally:
        if tg_out_path is not None:
            tg_out_path.unlink(missing_ok=True)


async def run_threads_conversion(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status: Message,
    sess: UserSession,
    target: str,
) -> None:
    """
    串流執行 Threads 媒體下載 →（可選合集切割）／去背 →（靜態／動態動畫）→ 轉檔輸出。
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
    anim_mode = data.get("anim_mode", "static")
    split_sheets = bool(data.get("split_sheets", False))

    sheet_splitter = None
    if split_sheets:
        from modules import sheet_splitter as _sheet_splitter

        sheet_splitter = _sheet_splitter

    custom_title = (data.get("custom_title") or "").strip() or None

    extra_lines = []
    if data.get("image_count", 0) > 0:
        if split_sheets:
            extra_lines.append("<b>合集切割：</b>✂️ 自動切割成多張")
        else:
            extra_lines.append(f"<b>去背模式：</b>{BG_MODE_LABELS.get(bg_mode, bg_mode)}")
        extra_lines.append(f"<b>動態效果：</b>{ANIM_MODE_LABELS.get(anim_mode, anim_mode)}")
    extra_lines.append(f"<b>輸出目標：</b>{OUT_TARGET_LABELS.get(target, target)}")
    if custom_title:
        extra_lines.append(f"<b>套件名稱：</b>{html.escape(custom_title)}")

    header = f"{build_threads_summary_html(data)}\n" + "\n".join(extra_lines)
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
                wa_base_title = custom_title or base_title

                tg_uploader: emoji_uploader.EmojiUploader | None = None
                if need_tg_sticker:
                    tg_uploader = emoji_uploader.EmojiUploader(
                        context.bot,
                        user_id=user.id,
                        set_name=emoji_uploader.generate_set_name(base_name, bot_username),
                        title=custom_title or emoji_uploader.build_title(base_title, tag=" Stickers"),
                        sticker_type="regular",
                    )
                elif need_tg_emoji:
                    tg_uploader = emoji_uploader.EmojiUploader(
                        context.bot,
                        user_id=user.id,
                        set_name=emoji_uploader.generate_set_name(base_name, bot_username),
                        title=custom_title or emoji_uploader.build_title(base_title, tag=" Emoji"),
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
                    elif url_path.endswith(".webp"):
                        ext = ".webp"
                    elif media_type == "video":
                        ext = ".mp4"
                    else:
                        ext = ".img"
                    raw_path = job_dir / f"raw_{idx:03d}{ext}"
                    norm_webm: Path | None = None
                    clean_png = job_dir / f"clean_{idx:03d}.png"
                    tg_out_path: Path | None = None

                    try:
                        # 1) 串流下載單個媒體
                        await asyncio.to_thread(
                            threads_scraper.download_media_to_path, item["url"], raw_path
                        )

                        effective_type = media_type
                        video_src_path = raw_path
                        if media_type == "video" and raw_path.suffix == ".gif":
                            if await asyncio.to_thread(_is_single_frame_gif, raw_path):
                                effective_type = "image"
                        elif (
                            media_type == "image" and raw_path.suffix in (".webp", ".gif", ".img")
                        ) or (media_type == "video" and raw_path.suffix == ".webp"):
                            if await asyncio.to_thread(_is_animated_pillow, raw_path):
                                effective_type = "video"
                                if raw_path.suffix != ".gif":
                                    norm_webm = job_dir / f"norm_{idx:03d}.webm"
                                    await asyncio.to_thread(
                                        _animated_webp_to_webm, raw_path, norm_webm
                                    )
                                    video_src_path = norm_webm
                            elif media_type == "video":
                                effective_type = "image"

                        if effective_type == "image":
                            canvas_size = (
                                100
                                if (need_tg_emoji and not need_wa and not need_tg_sticker and anim_mode == "static")
                                else 512
                            )
                            stored_boxes = data.get("sheet_boxes") if (split_sheets and total == 1) else None
                            det = None
                            if stored_boxes and sheet_splitter is not None:
                                bg_list = data.get("sheet_bg_color")
                                boxes_list = [
                                    sheet_splitter.CellBox(x0=b[0], y0=b[1], x1=b[2], y1=b[3])
                                    for b in stored_boxes
                                ]
                                det_bg = (bg_list[0], bg_list[1], bg_list[2]) if bg_list else None
                                det_trans = bool(data.get("sheet_transparent_bg", False))
                            elif split_sheets and sheet_splitter is not None:
                                det = await asyncio.to_thread(
                                    sheet_splitter.detect_sprite_sheet, raw_path
                                )
                                boxes_list = det.boxes if (det.is_grid or len(det.boxes) >= 4) else []
                                det_bg = det.bg_color
                                det_trans = det.transparent_bg
                            else:
                                boxes_list = []
                                det_bg = None
                                det_trans = False

                            if boxes_list and sheet_splitter is not None:
                                from PIL import Image

                                cell_total = len(boxes_list)
                                with Image.open(raw_path) as sheet_im:
                                    sheet_im.seek(0)
                                    for c_idx, box in enumerate(boxes_list, start=1):
                                        if c_idx == 1 or c_idx % 4 == 0 or c_idx == cell_total:
                                            await progress.update(
                                                f"✂️ 切割並轉換第 {idx}/{total} 張合集（{c_idx}/{cell_total}）…\n"
                                                f"{progress_bar(c_idx - 1, cell_total)}\n"
                                                f"✅ 成功 {processed_ok}｜❌ 失敗 {len(failures)}"
                                            )
                                        cell_png = job_dir / f"cell_{idx:03d}_{c_idx:03d}.png"
                                        try:
                                            await asyncio.to_thread(
                                                sheet_splitter.slice_cell_to_png,
                                                sheet_im,
                                                box,
                                                det_bg,
                                                det_trans,
                                                cell_png,
                                                canvas_size,
                                            )
                                            if await _emit_clean_png_to_targets(
                                                cell_png,
                                                f"{idx:03d}_{c_idx:03d}",
                                                anim_mode,
                                                need_tg_emoji,
                                                tg_uploader,
                                                need_wa,
                                                wa_converter,
                                                wa_files,
                                                job_dir,
                                            ):
                                                processed_ok += 1
                                        except Exception as ce:
                                            logger.warning("Threads 第 %d 張第 %d 格失敗：%s", idx, c_idx, ce)
                                            failures.append(f"第 {idx} 張第 {c_idx} 格：{ce}")
                                        finally:
                                            cell_png.unlink(missing_ok=True)
                                            gc.collect()
                            else:
                                bg_res = await asyncio.to_thread(
                                    bg_remover.process_image_for_sticker,
                                    raw_path,
                                    clean_png,
                                    canvas_size,
                                    active_bg_mode,
                                )
                                if bg_res.fallback_notice:
                                    fallback_notices.append(bg_res.fallback_notice)
                                    active_bg_mode = "local"

                                if await _emit_clean_png_to_targets(
                                    clean_png,
                                    f"{idx:03d}",
                                    anim_mode,
                                    need_tg_emoji,
                                    tg_uploader,
                                    need_wa,
                                    wa_converter,
                                    wa_files,
                                    job_dir,
                                ):
                                    processed_ok += 1
                        else:
                            # 影片 / 動態 GIF / 動態 WebP 處理
                            item_succeeded = False
                            if tg_uploader is not None:
                                tg_out_path = job_dir / f"tg_{idx:03d}.webm"
                                if need_tg_emoji:
                                    conv = await asyncio.to_thread(
                                        converter.convert_webm, video_src_path, tg_out_path
                                    )
                                else:
                                    conv = await asyncio.to_thread(
                                        converter.convert_video_to_tg_sticker, video_src_path, tg_out_path
                                    )
                                if not conv.ok:
                                    raise converter.ConversionError("；".join(conv.issues))
                                await tg_uploader.add(conv, None)
                                tg_out_path.unlink(missing_ok=True)
                                item_succeeded = True

                            if need_wa and wa_converter is not None:
                                wa_dst = job_dir / f"wa_{idx:03d}.webp"
                                wa_item = await asyncio.to_thread(
                                    wa_converter.convert_video_to_wa_webp, video_src_path, wa_dst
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
                        if norm_webm is not None:
                            norm_webm.unlink(missing_ok=True)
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
                        wa_base_title,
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
                if custom_title:
                    lines.append(f"<b>標題：</b>{html.escape(custom_title)}")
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
                            f"💚 <b>WhatsApp (.wastickers)：</b>已發送 {len(wa_packs)} 個套件（共 {len(wa_files)} 張貼圖）"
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
# 流程 E：直接傳送圖片／合集圖 → 自動切格／去背／自動動畫 → TG / WhatsApp
# ---------------------------------------------------------------------------
async def run_upload_conversion(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status: Message,
    sess: UserSession,
    target: str,
) -> None:
    """串流處理直接上傳嘅單張圖片或合集貼圖（支援切割 + 靜態／自動動畫）。"""
    user = update.effective_user
    if context.user_data.get("busy"):
        await status.edit_text("⏳ 你上一個任務仲處理緊，請等佢完成先再試。")
        return
    context.user_data["busy"] = True

    from modules import bg_remover  # 懶載入

    need_wa = target in ("wa", "all")
    need_tg_sticker = target in ("tg_sticker", "all")
    need_tg_emoji = target == "tg_emoji"
    wa_converter = None
    if need_wa:
        from modules import wa_converter as _wa_converter

        wa_converter = _wa_converter

    data = sess.data
    file_id = data["file_id"]
    split_mode = data.get("split_mode", "no")
    bg_mode = data.get("bg_mode", "local")
    anim_mode = data.get("anim_mode", "static")
    raw_title = data.get("title") or "Custom"
    custom_title = (data.get("custom_title") or "").strip() or None
    wa_base_title = custom_title or raw_title

    sheet_splitter = None
    if split_mode == "yes":
        from modules import sheet_splitter as _sheet_splitter

        sheet_splitter = _sheet_splitter
    data.pop("orig_boxes", None)

    summary_lines = [
        build_upload_summary_html(data),
        f"<b>切割設定：</b>{SPLIT_MODE_LABELS.get(split_mode, split_mode)}",
    ]
    if split_mode != "yes":
        summary_lines.append(f"<b>去背模式：</b>{BG_MODE_LABELS.get(bg_mode, bg_mode)}")
    summary_lines.append(f"<b>動態效果：</b>{ANIM_MODE_LABELS.get(anim_mode, anim_mode)}")
    summary_lines.append(f"<b>輸出目標：</b>{OUT_TARGET_LABELS.get(target, target)}")
    if custom_title:
        summary_lines.append(f"<b>套件名稱：</b>{html.escape(custom_title)}")

    progress = ProgressMessage(status, "\n".join(summary_lines))
    failures: list[str] = []
    notices: list[str] = []

    try:
        if CONVERSION_SEMAPHORE.locked():
            await progress.update(
                "⏳ 系統而家處理緊另一個轉檔任務，你嘅請求已加入排隊，請稍候…",
                force=True,
            )

        async with CONVERSION_SEMAPHORE:
            with tempfile.TemporaryDirectory(prefix="img_job_") as tmp_dir:
                job_dir = Path(tmp_dir)
                out_dir = job_dir / "packs"
                out_dir.mkdir(exist_ok=True)
                src_path = job_dir / "source_image"

                await progress.update("⬇️ 下載緊原圖並準備處理…", force=True)
                tg_file = await context.bot.get_file(file_id)
                await tg_file.download_to_drive(custom_path=src_path)

                bot_username = (await context.bot.get_me()).username or "StickerBot"
                base_name = f"img_{user.id if user else 0}"

                tg_uploader: emoji_uploader.EmojiUploader | None = None
                if need_tg_sticker:
                    tg_uploader = emoji_uploader.EmojiUploader(
                        context.bot,
                        user_id=user.id,
                        set_name=emoji_uploader.generate_set_name(base_name, bot_username),
                        title=custom_title or emoji_uploader.build_title(raw_title, tag=" Stickers"),
                        sticker_type="regular",
                    )
                elif need_tg_emoji:
                    tg_uploader = emoji_uploader.EmojiUploader(
                        context.bot,
                        user_id=user.id,
                        set_name=emoji_uploader.generate_set_name(base_name, bot_username),
                        title=custom_title or emoji_uploader.build_title(raw_title, tag=" Emoji"),
                        sticker_type="custom_emoji",
                    )

                wa_files = []
                processed_ok = 0
                canvas_size = (
                    100
                    if (need_tg_emoji and not need_wa and not need_tg_sticker and anim_mode == "static")
                    else 512
                )

                split_boxes = []
                split_bg_color = None
                split_transparent_bg = False
                if split_mode == "yes" and sheet_splitter is not None:
                    stored_boxes = data.get("boxes")
                    if stored_boxes:
                        split_boxes = [
                            sheet_splitter.CellBox(int(b[0]), int(b[1]), int(b[2]), int(b[3]))
                            for b in stored_boxes
                        ]
                        raw_bg = data.get("bg_color")
                        split_bg_color = tuple(int(c) for c in raw_bg) if raw_bg else None
                        split_transparent_bg = bool(data.get("transparent_bg", False))
                    else:
                        det = await asyncio.to_thread(sheet_splitter.detect_sprite_sheet, src_path)
                        split_boxes = det.boxes
                        split_bg_color = det.bg_color
                        split_transparent_bg = det.transparent_bg
                    if not split_boxes:
                        notices.append("⚠️ 未能從圖中切出多格區域，已自動改用單張圖片處理。")

                if split_boxes:
                    from PIL import Image

                    cell_total = len(split_boxes)
                    await progress.update(
                        f"✂️ 準備處理 {cell_total} 格，開始逐張去背與轉檔…", force=True
                    )
                    with Image.open(src_path) as sheet_im:
                        sheet_im.seek(0)
                        for idx, box in enumerate(split_boxes, start=1):
                            if idx == 1 or idx % 4 == 0 or idx == cell_total:
                                await progress.update(
                                    f"⏳ 處理中 {idx}/{cell_total}…\n"
                                    f"{progress_bar(idx - 1, cell_total)}\n"
                                    f"✅ 成功 {processed_ok}｜❌ 失敗 {len(failures)}"
                                )
                            cell_png = job_dir / f"cell_{idx:03d}.png"
                            try:
                                await asyncio.to_thread(
                                    sheet_splitter.slice_cell_to_png,
                                    sheet_im,
                                    box,
                                    split_bg_color,
                                    split_transparent_bg,
                                    cell_png,
                                    canvas_size,
                                )
                                if await _emit_clean_png_to_targets(
                                    cell_png,
                                    f"{idx:03d}",
                                    anim_mode,
                                    need_tg_emoji,
                                    tg_uploader,
                                    need_wa,
                                    wa_converter,
                                    wa_files,
                                    job_dir,
                                ):
                                    processed_ok += 1
                            except Exception as e:
                                logger.warning("合集第 %d 格失敗：%s", idx, e)
                                failures.append(f"第 {idx} 格：{e}")
                            finally:
                                cell_png.unlink(missing_ok=True)
                                gc.collect()
                else:
                    clean_png = job_dir / "clean_001.png"
                    await progress.update("⚙️ 處理圖片並轉檔中…", force=True)
                    try:
                        bg_res = await asyncio.to_thread(
                            bg_remover.process_image_for_sticker,
                            src_path,
                            clean_png,
                            canvas_size,
                            bg_mode,
                        )
                        if bg_res.fallback_notice:
                            notices.append(bg_res.fallback_notice)
                        if await _emit_clean_png_to_targets(
                            clean_png,
                            "001",
                            anim_mode,
                            need_tg_emoji,
                            tg_uploader,
                            need_wa,
                            wa_converter,
                            wa_files,
                            job_dir,
                        ):
                            processed_ok += 1
                    except Exception as e:
                        logger.warning("單張圖片處理失敗：%s", e)
                        failures.append(f"圖片處理：{e}")
                    finally:
                        clean_png.unlink(missing_ok=True)
                        gc.collect()

                src_path.unlink(missing_ok=True)
                gc.collect()

                wa_packs = []
                wa_notes: list[str] = []
                if need_wa and wa_converter is not None and wa_files:
                    await progress.update("📦 打包緊 WhatsApp (.wastickers) 檔案…", force=True)
                    wa_packs = await asyncio.to_thread(
                        wa_converter.build_wastickers_packs,
                        wa_files,
                        out_dir,
                        wa_base_title,
                        bot_username,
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

                lines = ["🎉 <b>圖片貼圖轉換完成！</b>", ""]
                if custom_title:
                    lines.append(f"<b>標題：</b>{html.escape(custom_title)}")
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
                            f"💚 <b>WhatsApp (.wastickers)：</b>已發送 {len(wa_packs)} 個套件（共 {len(wa_files)} 張貼圖）"
                        )
                    else:
                        lines.append("❌ WhatsApp 套件生成失敗（無成功項目）。")

                if notices:
                    lines.append("")
                    lines.extend(html.escape(n) for n in dict.fromkeys(notices))
                if wa_notes:
                    lines.append("ℹ️ " + html.escape("；".join(dict.fromkeys(wa_notes))))
                if failures:
                    shown = "\n".join(f"• {html.escape(f)}" for f in failures[:8])
                    more = f"\n…仲有 {len(failures) - 8} 個" if len(failures) > 8 else ""
                    lines.append(f"\n<b>失敗詳情：</b>\n{shown}{more}")

                progress.header = ""
                await progress.update("\n".join(lines), force=True)
    except Exception:
        logger.exception("圖片轉換流程出錯")
        progress.header = ""
        await progress.update("⚠️ 處理圖片時發生未預期錯誤，請稍後再試。", force=True)
    finally:
        SESSIONS.delete(sess.session_id)
        context.user_data["busy"] = False
        gc.collect()


# ---------------------------------------------------------------------------
# 流程 F：LINE 貼圖／表情貼網址 → 編號預覽選取 / 自動動畫 → TG / WhatsApp
# ---------------------------------------------------------------------------
def _fit_transparent_png(src: Path, dst: Path, canvas_size: int) -> Path:
    """LINE 透明資源直接跳過去背，只做自動裁切透明邊界並等比置中縮放。"""
    from PIL import Image
    from modules import bg_remover  # 懶載入

    fitted: Image.Image | None = None
    try:
        with Image.open(src) as opened:
            opened.seek(0)
            fitted = bg_remover.autocrop_and_fit(
                opened,
                canvas_size=canvas_size,
                padding_ratio=bg_remover.DEFAULT_PADDING_RATIO,
                do_autocrop=True,
            )
        fitted.save(dst, "PNG", optimize=True)
        return dst
    finally:
        if fitted is not None:
            fitted.close()
        del fitted
        gc.collect()


async def handle_line_url(
    update: Update, context: ContextTypes.DEFAULT_TYPE, url: str
) -> None:
    """擷取 LINE Sticker / LINE Emoji 套件中繼資料，並接駁編號預覽與轉換流程。"""
    message = update.effective_message
    user = update.effective_user
    user_id = user.id if user else 0
    SESSIONS.clear_pending_inputs(user_id)
    status = await message.reply_text("🔍 讀取緊 LINE 貼圖／表情貼資料，請稍候…")

    from modules import line_scraper  # 懶載入

    try:
        result = await asyncio.to_thread(line_scraper.scrape_line_pack, url)
    except (line_scraper.LineNotFoundError, line_scraper.LineScraperError) as e:
        await status.edit_text(f"⚠️ {e}")
        return
    except Exception:
        logger.exception("擷取 LINE 貼圖資料失敗")
        await status.edit_text("⚠️ 讀取 LINE 貼圖／表情貼時發生未預期錯誤，請稍後再試。")
        return

    if not result.items:
        await status.edit_text("ℹ️ 呢個 LINE 套件入面搵唔到任何貼圖項目。")
        return

    session_data = {
        "kind": result.kind,
        "product_id": result.product_id,
        "title": result.title,
        "url": result.url,
        "has_animation": result.has_animation,
        "resource_type": result.resource_type,
        "total_count": result.total_count,
        "anim_mode": "static",
        "awaiting_selection": False,
        "items": [
            {
                "item_id": item.item_id,
                "urls": list(item.urls),
                "preview_url": item.preview_url,
                "is_animated": item.is_animated,
            }
            for item in result.items
        ],
    }
    sess = SESSIONS.create(
        user_id=user_id,
        kind="line",
        data=session_data,
    )
    summary = build_line_summary_html(session_data)

    if result.total_count > 1:
        await status.edit_text(
            f"{summary}\n\n"
            f"👇 <b>共有 {result.total_count} 個項目，你想全部轉定自選編號？</b>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=build_select_choice_keyboard(
                "ln", sess.session_id, result.total_count
            ),
        )
    else:
        msg_text, markup = _line_next_prompt_after_items(sess)
        await status.edit_text(
            msg_text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=markup,
        )


async def send_line_contact_sheets(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status: Message,
    sess: UserSession,
) -> None:
    """有限並發下載 LINE 預覽縮圖並生成編號預覽圖，單張失敗改用 ? 佔位格，嚴控 512MB RAM。"""
    import httpx
    from modules import line_scraper, selector  # 懶載入

    if context.user_data.get("busy"):
        await status.edit_text("⏳ 你上一個任務仲處理緊，請等佢完成先再試。")
        return
    context.user_data["busy"] = True

    data = sess.data
    items = data.get("items", [])
    total = len(items)
    summary = build_line_summary_html(data)
    progress = ProgressMessage(status, summary)
    chat_id = update.effective_chat.id

    try:
        if CONVERSION_SEMAPHORE.locked():
            await progress.update("⏳ 系統處理緊另一個任務，預覽圖請求已加入排隊…", force=True)

        async with CONVERSION_SEMAPHORE:
            with tempfile.TemporaryDirectory(prefix="cs_ln_") as tmp_dir:
                work_dir = Path(tmp_dir)
                await progress.update(f"🖼️ 製作緊編號預覽圖（共 {total} 個）…", force=True)

                limits = httpx.Limits(max_connections=3, max_keepalive_connections=3)
                timeout = httpx.Timeout(12.0, connect=6.0)
                async with httpx.AsyncClient(
                    limits=limits,
                    timeout=timeout,
                    follow_redirects=True,
                    headers=line_scraper._DEFAULT_HEADERS,
                ) as client:

                    async def _fetch_line_thumb(
                        idx: int, item: dict[str, Any], root_dir: Path
                    ) -> Path:
                        cand_urls = [
                            u
                            for u in dict.fromkeys(
                                [item.get("preview_url") or "", *(item.get("urls") or [])]
                            )
                            if u
                        ]
                        thumb_path = root_dir / f"ln_{idx:03d}.png"
                        last_err = "無可用連結"
                        try:
                            for cand in cand_urls:
                                try:
                                    async with client.stream("GET", cand) as resp:
                                        if resp.status_code != 200:
                                            last_err = f"HTTP {resp.status_code}"
                                            continue
                                        written = 0
                                        with thumb_path.open("wb") as fh:
                                            async for chunk in resp.aiter_bytes(65536):
                                                if chunk:
                                                    fh.write(chunk)
                                                    written += len(chunk)
                                        if written > 0:
                                            return thumb_path
                                        last_err = "回傳空白檔案"
                                except (httpx.HTTPError, OSError) as exc:
                                    last_err = selector.format_error_brief(exc)
                                thumb_path.unlink(missing_ok=True)
                            raise line_scraper.LineScraperError(f"下載 LINE 縮圖失敗：{last_err}")
                        except BaseException:
                            thumb_path.unlink(missing_ok=True)
                            raise

                    async def _on_page(page) -> None:
                        await _send_contact_sheet_page(context.bot, chat_id, page)

                    async def _on_progress(done: int, tot: int, failed: int) -> None:
                        fail_note = f"（{failed} 個改用佔位格）" if failed > 0 else ""
                        await progress.update(
                            f"🖼️ 下載縮圖 {done}/{tot}{fail_note}…\n{progress_bar(done, tot)}"
                        )

                    stats = await selector.stream_contact_sheets_async(
                        items,
                        work_dir,
                        _fetch_line_thumb,
                        _on_page,
                        _on_progress,
                        max_concurrency=3,
                        item_timeout=15.0,
                        gc_interval=10,
                    )

        SESSIONS.clear_pending_inputs(sess.user_id)
        sess.data["awaiting_selection"] = True
        warn_line = (
            f"\n⚠️ 其中 {stats.failed_items} 個項目下載逾時／失敗，已改用灰色「?」佔位格（仍然可正常自選編號）。"
            if stats.failed_items > 0
            else ""
        )
        await _safe_edit_status(
            status,
            f"{summary}\n\n"
            f"🖼️ <b>已發送編號預覽圖（共 {total} 個）！</b>{warn_line}\n"
            f"{SELECT_PROMPT_TEXT}",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception as e:
        logger.exception("生成 LINE 預覽圖失敗")
        await _safe_edit_status(
            status,
            f"⚠️ 生成編號預覽圖失敗（原因：{html.escape(selector.format_error_brief(e))}），請稍後再試。",
            parse_mode=ParseMode.HTML,
        )
    finally:
        context.user_data["busy"] = False
        gc.collect()
        selector._trim_malloc()


async def run_line_conversion(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status: Message,
    sess: UserSession,
    target: str,
) -> None:
    """串流下載 LINE 貼圖／表情貼並逐張轉檔（動態 APNG → VP9/WebP；靜態 PNG 跳過去背直接縮放或加動畫）。"""
    user = update.effective_user
    if context.user_data.get("busy"):
        await status.edit_text("⏳ 你上一個任務仲處理緊，請等佢完成先再試。")
        return
    context.user_data["busy"] = True

    from modules import line_scraper  # 懶載入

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
    kind = data.get("kind", "sticker")
    product_id = data.get("product_id") or "pack"
    raw_title = data.get("title") or ("LINE Emoji" if kind == "emoji" else "LINE Stickers")
    custom_title = (data.get("custom_title") or "").strip() or None
    wa_base_title = custom_title or raw_title
    has_animation = bool(data.get("has_animation", False))
    anim_mode = data.get("anim_mode", "static")

    extra_lines = []
    if not has_animation:
        extra_lines.append(f"<b>動態效果：</b>{ANIM_MODE_LABELS.get(anim_mode, anim_mode)}")
    extra_lines.append(f"<b>輸出目標：</b>{OUT_TARGET_LABELS.get(target, target)}")
    if custom_title:
        extra_lines.append(f"<b>套件名稱：</b>{html.escape(custom_title)}")

    header = f"{build_line_summary_html(data)}\n" + "\n".join(extra_lines)
    progress = ProgressMessage(status, header)
    failures: list[str] = []
    notices: list[str] = []

    try:
        if CONVERSION_SEMAPHORE.locked():
            await progress.update(
                "⏳ 系統而家處理緊另一個轉檔任務，你嘅請求已加入排隊，請稍候…",
                force=True,
            )

        async with CONVERSION_SEMAPHORE:
            with tempfile.TemporaryDirectory(prefix="line_job_") as tmp_dir:
                job_dir = Path(tmp_dir)
                out_dir = job_dir / "packs"
                out_dir.mkdir(exist_ok=True)

                bot_username = (await context.bot.get_me()).username or "StickerBot"
                base_name = f"line_{'em' if kind == 'emoji' else 'st'}_{product_id}"

                tg_uploader: emoji_uploader.EmojiUploader | None = None
                if need_tg_sticker:
                    tg_uploader = emoji_uploader.EmojiUploader(
                        context.bot,
                        user_id=user.id,
                        set_name=emoji_uploader.generate_set_name(base_name, bot_username),
                        title=custom_title or emoji_uploader.build_title(raw_title, tag=" Stickers"),
                        sticker_type="regular",
                    )
                elif need_tg_emoji:
                    tg_uploader = emoji_uploader.EmojiUploader(
                        context.bot,
                        user_id=user.id,
                        set_name=emoji_uploader.generate_set_name(base_name, bot_username),
                        title=custom_title or emoji_uploader.build_title(raw_title, tag=" Emoji"),
                        sticker_type="custom_emoji",
                    )

                wa_files = []
                processed_ok = 0
                tg_limit_noted = False
                canvas_size = (
                    100
                    if (need_tg_emoji and not need_wa and not need_tg_sticker and anim_mode == "static")
                    else 512
                )

                await progress.update(f"⚙️ 開始處理 {total} 個 LINE 項目…", force=True)

                for idx, item in enumerate(items, start=1):
                    if (
                        not need_wa
                        and tg_uploader is not None
                        and tg_uploader.count >= tg_uploader.max_items
                    ):
                        if not tg_limit_noted:
                            notices.append(
                                f"ℹ️ Telegram 單套上限為 {tg_uploader.max_items} 張，其餘項目已略過。"
                            )
                            tg_limit_noted = True
                        break

                    if idx == 1 or idx % 4 == 0 or idx == total:
                        await progress.update(
                            f"⏳ 處理中 {idx}/{total}…\n"
                            f"{progress_bar(idx - 1, total)}\n"
                            f"✅ 成功 {processed_ok}｜❌ 失敗 {len(failures)}"
                        )

                    raw_path = job_dir / f"raw_{idx:03d}.png"
                    clean_png = job_dir / f"clean_{idx:03d}.png"
                    tg_out_path: Path | None = None

                    try:
                        await asyncio.to_thread(
                            line_scraper.download_line_asset, item["urls"], raw_path
                        )
                        is_anim = await asyncio.to_thread(_is_animated_pillow, raw_path)

                        cur_tg_uploader = tg_uploader
                        if tg_uploader is not None and tg_uploader.count >= tg_uploader.max_items:
                            if not tg_limit_noted:
                                notices.append(
                                    f"ℹ️ Telegram 單套上限為 {tg_uploader.max_items} 張，其餘項目僅加入 WhatsApp。"
                                )
                                tg_limit_noted = True
                            cur_tg_uploader = None

                        if is_anim:
                            item_ok = False
                            if cur_tg_uploader is not None:
                                tg_out_path = job_dir / f"tg_{idx:03d}.webm"
                                if need_tg_emoji:
                                    conv = await asyncio.to_thread(
                                        converter.convert_webm, raw_path, tg_out_path
                                    )
                                else:
                                    conv = await asyncio.to_thread(
                                        converter.convert_video_to_tg_sticker,
                                        raw_path,
                                        tg_out_path,
                                    )
                                if not conv.ok:
                                    raise converter.ConversionError("；".join(conv.issues))
                                await cur_tg_uploader.add(conv, None)
                                tg_out_path.unlink(missing_ok=True)
                                item_ok = True

                            if need_wa and wa_converter is not None:
                                wa_dst = job_dir / f"wa_{idx:03d}.webp"
                                wa_item = await asyncio.to_thread(
                                    wa_converter.convert_video_to_wa_webp, raw_path, wa_dst
                                )
                                wa_files.append(wa_item)
                                item_ok = True

                            if item_ok:
                                processed_ok += 1
                        else:
                            await asyncio.to_thread(
                                _fit_transparent_png, raw_path, clean_png, canvas_size
                            )
                            if await _emit_clean_png_to_targets(
                                clean_png,
                                f"{idx:03d}",
                                anim_mode,
                                need_tg_emoji,
                                cur_tg_uploader,
                                need_wa,
                                wa_converter,
                                wa_files,
                                job_dir,
                            ):
                                processed_ok += 1
                    except Exception as e:
                        logger.warning("LINE 第 %d 個項目處理失敗：%s", idx, e)
                        failures.append(f"第 {idx} 個：{e}")
                    finally:
                        raw_path.unlink(missing_ok=True)
                        clean_png.unlink(missing_ok=True)
                        if tg_out_path is not None:
                            tg_out_path.unlink(missing_ok=True)
                        gc.collect()

                wa_packs = []
                wa_notes: list[str] = []
                if need_wa and wa_converter is not None and wa_files:
                    await progress.update("📦 打包緊 WhatsApp (.wastickers) 檔案…", force=True)
                    wa_packs = await asyncio.to_thread(
                        wa_converter.build_wastickers_packs,
                        wa_files,
                        out_dir,
                        wa_base_title,
                        "LINE",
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

                lines = ["🎉 <b>LINE 貼圖轉換完成！</b>", ""]
                if custom_title:
                    lines.append(f"<b>標題：</b>{html.escape(custom_title)}")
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
                            f"💚 <b>WhatsApp (.wastickers)：</b>已發送 {len(wa_packs)} 個套件（共 {len(wa_files)} 張貼圖）"
                        )
                    else:
                        lines.append("❌ WhatsApp 套件生成失敗（無成功項目）。")

                if notices:
                    lines.append("")
                    lines.extend(html.escape(n) for n in dict.fromkeys(notices))
                if wa_notes:
                    lines.append("ℹ️ " + html.escape("；".join(dict.fromkeys(wa_notes))))
                if failures:
                    shown = "\n".join(f"• {html.escape(f)}" for f in failures[:8])
                    more = f"\n…仲有 {len(failures) - 8} 個" if len(failures) > 8 else ""
                    lines.append(f"\n<b>失敗詳情：</b>\n{shown}{more}")

                progress.header = ""
                await progress.update("\n".join(lines), force=True)
    except Exception:
        logger.exception("LINE 轉換流程出錯")
        progress.header = ""
        await progress.update("⚠️ 處理 LINE 貼圖途中發生未預期錯誤，請稍後再試。", force=True)
    finally:
        SESSIONS.delete(sess.session_id)
        context.user_data["busy"] = False
        gc.collect()


# ---------------------------------------------------------------------------
# CallbackQuery Handler（處理 InlineKeyboard 點擊）
# ---------------------------------------------------------------------------
def _line_next_prompt_after_items(
    sess: UserSession, prefix_note: str = ""
) -> tuple[str, InlineKeyboardMarkup]:
    """根據已選取嘅 LINE 貼圖係靜態定動態，決定顯示動畫選項或直接揀輸出目標。"""
    data = sess.data
    sid = sess.session_id
    summary = build_line_summary_html(data)
    items_count = len(data.get("items", []))
    back_sel = f"ln:{sid}:back_sel" if items_count > 1 else None

    if data.get("has_animation"):
        return (
            f"{summary}{prefix_note}\n\n"
            "<b>偵測到動態 LINE 貼圖（APNG），請選擇輸出目標：</b>",
            build_output_keyboard("ln", sid, back_cb=back_sel),
        )
    return (
        f"{summary}{prefix_note}\n\n"
        "<b>靜態 LINE 貼圖已準備好（無需去背），請選擇動態效果：</b>",
        build_anim_keyboard("ln", sid, back_cb=back_sel),
    )


def _threads_next_prompt_after_items(
    sess: UserSession, prefix_note: str = ""
) -> tuple[str, InlineKeyboardMarkup]:
    """根據已篩選／確認嘅 Threads 媒體內容，決定下一個設定畫面（切格／去背／輸出目標）。"""
    data = sess.data
    sid = sess.session_id
    summary = build_threads_summary_html(data)
    total_items = len(data.get("items", []))
    has_images = data.get("image_count", 0) > 0
    has_grid = bool(data.get("has_grid", False))
    grid_hint_count = data.get("grid_hint_count", 0)
    back_sel = f"th:{sid}:back_sel" if total_items > 1 else None

    if has_images and has_grid:
        return (
            f"{summary}{prefix_note}\n\n"
            f"🔍 <b>偵測到高解像度合集圖（約 {grid_hint_count} 格）！</b>\n"
            "<b>步驟 1：係咪要自動切割合集圖？</b>",
            build_split_keyboard("th", sid, is_threads=True, back_cb=back_sel),
        )
    if has_images:
        return (
            f"{summary}{prefix_note}\n\n"
            "<b>步驟 1 / 3：請選擇圖片去背模式</b>\n"
            "（透明 PNG 會自動跳過去背；影片會直接轉檔）",
            build_bg_keyboard("th", sid, back_cb=back_sel),
        )
    return (
        f"{summary}{prefix_note}\n\n"
        "<b>帖文只有影片／動態貼圖，請選擇輸出目標：</b>",
        build_output_keyboard("th", sid, back_cb=back_sel),
    )


async def _execute_tg_pack_conversion(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status: Message,
    sess: UserSession,
) -> None:
    """執行 TG Pack / 獨立 Sticker 轉換流程（支援預設或自訂套件名稱）。"""
    if sess.data.get("started"):
        return
    if context.user_data.get("busy"):
        await _safe_edit_status(status, "⏳ 你上一個任務仲處理緊，請等佢完成先再試。")
        return

    sess.data["started"] = True
    sess.data["awaiting_title"] = False
    sess.data["awaiting_selection"] = False
    SESSIONS.delete(sess.session_id)

    custom_title = (sess.data.get("custom_title") or "").strip() or None
    standalone = sess.data.get("standalone_sticker")
    if standalone is not None:
        await convert_and_upload(
            update,
            context,
            status,
            stickers=[standalone],
            source_name=sess.data.get("source_name") or "sticker",
            source_title=sess.data.get("title") or "Custom",
            header=f"<b>套件名稱：</b>{html.escape(custom_title)}" if custom_title else "",
            custom_title=custom_title,
        )
        return

    target = sess.data.get("target") or "emoji"
    set_name = sess.data["set_name"]
    try:
        sticker_set = await context.bot.get_sticker_set(set_name)
    except TelegramError as e:
        await _safe_edit_status(status, f"⚠️ 讀取貼圖套件失敗：{e}")
        return

    all_stickers = list(sticker_set.stickers)
    selected_indices = sess.data.get("selected_indices")
    if selected_indices:
        chosen = [
            all_stickers[i - 1]
            for i in selected_indices
            if 1 <= i <= len(all_stickers)
        ]
    else:
        chosen = all_stickers
    if not chosen:
        await _safe_edit_status(status, "⚠️ 冇可轉換嘅貼圖，請重新傳送套件。")
        return

    if target == "emoji":
        header = build_set_summary(sticker_set)
        if custom_title:
            header += f"\n<b>自訂套件名稱：</b>{html.escape(custom_title)}"
        if selected_indices and len(chosen) != len(all_stickers):
            header += f"\n\n✂️ <b>已自選保留：</b>{len(chosen)} / {len(all_stickers)} 張"
        await convert_and_upload(
            update,
            context,
            status,
            stickers=chosen,
            source_name=sticker_set.name,
            source_title=sticker_set.title,
            header=header,
            custom_title=custom_title,
        )
    else:
        await convert_tg_pack_to_whatsapp(
            update,
            context,
            status,
            sticker_set,
            stickers_override=chosen if selected_indices else None,
            custom_title=custom_title,
        )


async def _start_session_conversion(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status: Message,
    sess: UserSession,
) -> None:
    """按 session 類型分派轉換任務，防止重複啟動。"""
    if sess.data.get("started"):
        return
    if context.user_data.get("busy"):
        await _safe_edit_status(status, "⏳ 你上一個任務仲處理緊，請等佢完成先再試。")
        return

    if sess.kind == "tg_pack":
        await _execute_tg_pack_conversion(update, context, status, sess)
        return

    target = sess.data.get("target") or "tg_emoji"
    sess.data["started"] = True
    sess.data["awaiting_title"] = False
    sess.data["awaiting_selection"] = False
    if sess.kind == "threads":
        await run_threads_conversion(update, context, status, sess, target)
    elif sess.kind == "upload":
        await run_upload_conversion(update, context, status, sess, target)
    elif sess.kind == "line":
        await run_line_conversion(update, context, status, sess, target)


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

    # --- Feature 1: TG Sticker Pack 目標選擇（支援編號預覽圖篩選 + 自訂名稱） ---
    if prefix == "tg" and sess.kind == "tg_pack":
        action = parts[2]
        if action == "sel" and len(parts) >= 4:
            choice = parts[3]
            if choice == "pick":
                if context.user_data.get("busy"):
                    await query.answer("⏳ 你仲有任務處理緊，請稍候。", show_alert=True)
                    return
                await query.answer()
                await send_tg_pack_contact_sheets(update, context, query.message, sess)
                return
            if choice == "all":
                await query.answer()
                sess.data["selected_indices"] = None
                sess.data["awaiting_selection"] = False
                sess.data["awaiting_title"] = False
                set_name = sess.data["set_name"]
                try:
                    sticker_set = await context.bot.get_sticker_set(set_name)
                except TelegramError as e:
                    await query.message.edit_text(f"⚠️ 讀取貼圖套件失敗：{e}")
                    return
                total = len(sticker_set.stickers)
                sess.data["total"] = total
                await query.message.edit_text(
                    f"{build_set_summary(sticker_set)}\n\n"
                    f"✅ <b>已選擇全部 {total} 張貼圖，請選擇想轉換嘅目標格式：</b>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=build_tg_target_keyboard(
                        sid, back_cb=f"tg:{sid}:back_sel" if total > 1 else None
                    ),
                )
                return

        if action == "back_sel":
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            set_name = sess.data["set_name"]
            try:
                sticker_set = await context.bot.get_sticker_set(set_name)
            except TelegramError as e:
                await query.message.edit_text(f"⚠️ 讀取貼圖套件失敗：{e}")
                return
            total = len(sticker_set.stickers)
            sess.data["total"] = total
            await query.message.edit_text(
                f"{build_set_summary(sticker_set)}\n\n"
                f"👇 <b>呢套貼圖有 {total} 張，你想全部轉定自選編號？</b>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=build_select_choice_keyboard("tg", sid, total),
            )
            return

        if action in ("emoji", "wa"):
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            sess.data["custom_title"] = None
            sess.data["target"] = action
            msg_text, markup = _build_title_confirm_message(
                sess, "tg", action, back_cb=f"tg:{sid}:back_out"
            )
            await query.message.edit_text(
                msg_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=markup,
            )
            return

        if action == "back_out":
            await query.answer()
            sess.data["awaiting_title"] = False
            set_name = sess.data.get("set_name") or ""
            try:
                sticker_set = await context.bot.get_sticker_set(set_name)
                summary_html = build_set_summary(sticker_set)
                total = len(sticker_set.stickers)
                sess.data["total"] = total
            except TelegramError:
                summary_html = f"📦 <b>原套件：</b>{html.escape(sess.data.get('title') or set_name)}"
                total = int(sess.data.get("total") or 0)
            sel = sess.data.get("selected_indices")
            if sel:
                note = f"✅ <b>已自選保留 {len(sel)} / {total} 張，請選擇目標格式：</b>"
            else:
                note = "👇 <b>請選擇想轉換嘅目標格式：</b>"
            await query.message.edit_text(
                f"{summary_html}\n\n{note}",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=build_tg_target_keyboard(
                    sid, back_cb=f"tg:{sid}:back_sel" if total > 1 else None
                ),
            )
            return

        if action == "title" and len(parts) >= 4:
            mode = parts[3]
            if sess.data.get("started"):
                await query.answer("⏳ 已經開始處理緊。", show_alert=False)
                return
            if context.user_data.get("busy"):
                await query.answer("⏳ 你仲有任務處理緊，請稍候。", show_alert=True)
                return
            if mode == "default":
                await query.answer()
                sess.data["awaiting_title"] = False
                sess.data["custom_title"] = None
                await _start_session_conversion(update, context, query.message, sess)
                return
            if mode == "custom":
                await query.answer()
                SESSIONS.clear_pending_inputs(user_id)
                sess.data["awaiting_title"] = True
                target = sess.data.get("target") or "emoji"
                back_cb = None if sess.data.get("standalone_sticker") else f"tg:{sid}:back_out"
                msg_text, markup = _build_custom_title_prompt_message(
                    sess, "tg", target, back_cb=back_cb
                )
                await query.message.edit_text(
                    msg_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=markup,
                )
                return

    # --- Feature 2: Threads 步驟式互動 ---
    if prefix == "th" and sess.kind == "threads":
        step = parts[2]
        summary = build_threads_summary_html(sess.data)
        has_images = sess.data.get("image_count", 0) > 0
        has_grid = bool(sess.data.get("has_grid", False))
        items_count = len(sess.data.get("items", []))
        back_items_sel = f"th:{sid}:back_sel" if items_count > 1 else None

        if step == "sel" and len(parts) >= 4:
            choice = parts[3]
            scope = sess.data.get("selection_scope", "items")
            if choice == "pick":
                if context.user_data.get("busy"):
                    await query.answer("⏳ 你仲有任務處理緊，請稍候。", show_alert=True)
                    return
                await query.answer()
                await send_threads_contact_sheets(update, context, query.message, sess)
                return
            if choice == "all":
                await query.answer()
                sess.data["awaiting_selection"] = False
                sess.data["awaiting_title"] = False
                if scope == "sheet":
                    sess.data["sheet_boxes"] = None
                    grid_cnt = sess.data.get("grid_hint_count", 0)
                    await query.message.edit_text(
                        f"{summary}\n"
                        f"<b>已選格數：</b>全部（約 {grid_cnt} 格）\n\n"
                        "<b>請選擇動態效果：</b>",
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                        reply_markup=build_anim_keyboard(
                            "th", sid, back_cb=f"th:{sid}:back_sel"
                        ),
                    )
                else:
                    msg_text, markup = _threads_next_prompt_after_items(
                        sess, f"\n\n✅ <b>已選擇全部 {items_count} 個媒體！</b>"
                    )
                    await query.message.edit_text(
                        msg_text,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                        reply_markup=markup,
                    )
                return

        if step == "back_sel":
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            scope = sess.data.get("selection_scope", "items")
            if scope == "sheet":
                sess.data["sheet_boxes"] = None
                grid_cnt = sess.data.get("grid_hint_count", 2)
                await query.message.edit_text(
                    f"{summary}\n"
                    "<b>合集切割：</b>✂️ 自動切割成多張\n\n"
                    f"👇 <b>預估可切成約 {grid_cnt} 格，你想全部轉定出編號預覽圖自選？</b>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=build_select_choice_keyboard(
                        "th", sid, grid_cnt, back_cb=f"th:{sid}:back_split"
                    ),
                )
            else:
                await query.message.edit_text(
                    f"{summary}\n\n"
                    f"👇 <b>呢條帖文共有 {items_count} 個媒體，你想全部轉定自選編號？</b>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=build_select_choice_keyboard("th", sid, items_count),
                )
            return

        if step == "split" and len(parts) >= 4:
            choice = parts[3]
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            if choice == "yes":
                sess.data["split_sheets"] = True
                sess.data["bg_mode"] = "local"
                sess.data["sheet_boxes"] = None
                grid_cnt = sess.data.get("grid_hint_count", 0)
                if items_count == 1 and grid_cnt > 1:
                    sess.data["selection_scope"] = "sheet"
                    await query.message.edit_text(
                        f"{summary}\n"
                        "<b>合集切割：</b>✂️ 自動切割成多張\n\n"
                        f"👇 <b>預估可切成約 {grid_cnt} 格，你想全部轉定出編號預覽圖自選？</b>",
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                        reply_markup=build_select_choice_keyboard(
                            "th", sid, grid_cnt, back_cb=f"th:{sid}:back_split"
                        ),
                    )
                else:
                    sess.data["selection_scope"] = "items"
                    await query.message.edit_text(
                        f"{summary}\n"
                        "<b>合集切割：</b>✂️ 自動切割成多張\n\n"
                        "<b>請選擇動態效果：</b>",
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                        reply_markup=build_anim_keyboard("th", sid, back_cb=f"th:{sid}:back_split"),
                    )
            else:
                sess.data["split_sheets"] = False
                sess.data["selection_scope"] = "items"
                sess.data["sheet_boxes"] = None
                await query.message.edit_text(
                    f"{summary}\n"
                    "<b>合集切割：</b>🖼️ 保留單張\n\n"
                    "<b>請選擇圖片去背模式：</b>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=build_bg_keyboard("th", sid, back_cb=f"th:{sid}:back_split"),
                )
            return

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
                        reply_markup=build_bg_keyboard(
                            "th", sid, back_cb=f"th:{sid}:back_split" if has_grid else back_items_sel
                        ),
                    )
                    return

            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            sess.data["bg_mode"] = mode
            await query.message.edit_text(
                f"{summary}\n"
                f"<b>已選去背模式：</b>{BG_MODE_LABELS.get(mode, mode)}\n\n"
                "<b>步驟 2 / 3：請選擇動態效果</b>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=build_anim_keyboard("th", sid, back_cb=f"th:{sid}:back_bg"),
            )
            return

        if step == "anim" and len(parts) >= 4:
            anim_mode = parts[3]
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            sess.data["anim_mode"] = anim_mode
            mode_info = (
                "<b>合集切割：</b>✂️ 自動切割成多張"
                if sess.data.get("split_sheets")
                else f"<b>已選去背模式：</b>{BG_MODE_LABELS.get(sess.data.get('bg_mode', 'local'))}"
            )
            await query.message.edit_text(
                f"{summary}\n"
                f"{mode_info}\n"
                f"<b>已選動態效果：</b>{ANIM_MODE_LABELS.get(anim_mode, anim_mode)}\n\n"
                "<b>步驟 3 / 3：請選擇輸出目標</b>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=build_output_keyboard("th", sid, back_cb=f"th:{sid}:back_anim"),
            )
            return

        if step == "back_split":
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            sess.data["selection_scope"] = "items"
            sess.data["sheet_boxes"] = None
            await query.message.edit_text(
                f"{summary}\n\n"
                f"🔍 <b>偵測到高解像度合集圖（約 {sess.data.get('grid_hint_count', 0)} 格）！</b>\n"
                "<b>步驟 1：係咪要自動切割合集圖？</b>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=build_split_keyboard("th", sid, is_threads=True, back_cb=back_items_sel),
            )
            return

        if step in ("back", "back_bg"):
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            await query.message.edit_text(
                f"{summary}\n\n<b>請選擇圖片去背模式：</b>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=build_bg_keyboard(
                    "th", sid, back_cb=f"th:{sid}:back_split" if has_grid else back_items_sel
                ),
            )
            return

        if step == "back_anim":
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            if sess.data.get("split_sheets"):
                if sess.data.get("selection_scope") == "sheet":
                    back_cb = f"th:{sid}:back_sel"
                else:
                    back_cb = f"th:{sid}:back_split"
            else:
                back_cb = f"th:{sid}:back_bg"
            await query.message.edit_text(
                f"{summary}\n\n<b>請選擇動態效果：</b>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=build_anim_keyboard("th", sid, back_cb=back_cb if has_images else None),
            )
            return

        if step == "back_out":
            await query.answer()
            sess.data["awaiting_title"] = False
            if has_images:
                mode_info = (
                    "<b>合集切割：</b>✂️ 自動切割成多張"
                    if sess.data.get("split_sheets")
                    else f"<b>已選去背模式：</b>{BG_MODE_LABELS.get(sess.data.get('bg_mode', 'local'))}"
                )
                anim_mode = sess.data.get("anim_mode", "static")
                await query.message.edit_text(
                    f"{summary}\n"
                    f"{mode_info}\n"
                    f"<b>已選動態效果：</b>{ANIM_MODE_LABELS.get(anim_mode, anim_mode)}\n\n"
                    "<b>步驟 3 / 3：請選擇輸出目標</b>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=build_output_keyboard("th", sid, back_cb=f"th:{sid}:back_anim"),
                )
            else:
                await query.message.edit_text(
                    f"{summary}\n\n<b>帖文只有影片／動態貼圖，請選擇輸出目標：</b>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=build_output_keyboard("th", sid, back_cb=back_items_sel),
                )
            return

        if step == "out" and len(parts) >= 4:
            target = parts[3]
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            sess.data["custom_title"] = None
            sess.data["target"] = target
            msg_text, markup = _build_title_confirm_message(
                sess, "th", target, back_cb=f"th:{sid}:back_out"
            )
            await query.message.edit_text(
                msg_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=markup,
            )
            return

        if step == "title" and len(parts) >= 4:
            mode = parts[3]
            if sess.data.get("started"):
                await query.answer("⏳ 已經開始處理緊。", show_alert=False)
                return
            if context.user_data.get("busy"):
                await query.answer("⏳ 你仲有任務處理緊，請稍候。", show_alert=True)
                return
            if mode == "default":
                await query.answer()
                sess.data["awaiting_title"] = False
                sess.data["custom_title"] = None
                await _start_session_conversion(update, context, query.message, sess)
                return
            if mode == "custom":
                await query.answer()
                SESSIONS.clear_pending_inputs(user_id)
                sess.data["awaiting_title"] = True
                target = sess.data.get("target") or "tg_emoji"
                msg_text, markup = _build_custom_title_prompt_message(
                    sess, "th", target, back_cb=f"th:{sid}:back_out"
                )
                await query.message.edit_text(
                    msg_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=markup,
                )
                return

    # --- Feature A/B: 直接傳圖／合集圖互動 ---
    if prefix == "up" and sess.kind == "upload":
        step = parts[2]
        summary = build_upload_summary_html(sess.data)

        if step == "sel" and len(parts) >= 4:
            choice = parts[3]
            if choice == "pick":
                if context.user_data.get("busy"):
                    await query.answer("⏳ 你仲有任務處理緊，請稍候。", show_alert=True)
                    return
                await query.answer()
                await send_upload_sheet_contact_sheets(update, context, query.message, sess)
                return
            if choice == "all":
                await query.answer()
                sess.data["awaiting_selection"] = False
                sess.data["awaiting_title"] = False
                orig_boxes = sess.data.get("orig_boxes")
                if orig_boxes is not None:
                    sess.data["boxes"] = list(orig_boxes)
                box_count = len(sess.data.get("boxes") or [])
                await query.message.edit_text(
                    f"{summary}\n"
                    f"<b>已選格數：</b>全部 {box_count} 格\n\n"
                    "<b>步驟 2 / 3：請選擇動態效果</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=build_anim_keyboard(
                        "up", sid, back_cb=f"up:{sid}:back_sel"
                    ),
                )
                return

        if step == "back_sel":
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            orig_boxes = sess.data.get("orig_boxes")
            if orig_boxes is not None:
                sess.data["boxes"] = list(orig_boxes)
            box_count = len(sess.data.get("boxes") or [])
            await query.message.edit_text(
                f"{summary}\n"
                "<b>已選模式：</b>✂️ 自動切割合集圖 (變多張)\n\n"
                f"👇 <b>共偵測到 {box_count} 格，你想全部轉定出編號預覽圖自選？</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=build_select_choice_keyboard(
                    "up", sid, box_count, back_cb=f"up:{sid}:back_split"
                ),
            )
            return

        if step == "split" and len(parts) >= 4:
            choice = parts[3]
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            sess.data["split_mode"] = choice
            if choice == "yes":
                sess.data["bg_mode"] = "local"
                orig_boxes = sess.data.get("orig_boxes")
                if orig_boxes is not None:
                    sess.data["boxes"] = list(orig_boxes)
                box_count = len(sess.data.get("boxes") or [])
                if box_count > 1:
                    await query.message.edit_text(
                        f"{summary}\n"
                        "<b>已選模式：</b>✂️ 自動切割合集圖 (變多張)\n\n"
                        f"👇 <b>共偵測到 {box_count} 格，你想全部轉定出編號預覽圖自選？</b>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=build_select_choice_keyboard(
                            "up", sid, box_count, back_cb=f"up:{sid}:back_split"
                        ),
                    )
                else:
                    await query.message.edit_text(
                        f"{summary}\n"
                        "<b>已選模式：</b>✂️ 自動切割合集圖 (變多張)\n\n"
                        "<b>步驟 2 / 3：請選擇動態效果</b>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=build_anim_keyboard(
                            "up", sid, back_cb=f"up:{sid}:back_split"
                        ),
                    )
            else:
                await query.message.edit_text(
                    f"{summary}\n"
                    "<b>已選模式：</b>🖼️ 當單張圖處理\n\n"
                    "<b>步驟 2 / 4：請選擇去背模式</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=build_bg_keyboard("up", sid, back_cb=f"up:{sid}:back_split"),
                )
            return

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
                        reply_markup=build_bg_keyboard("up", sid, back_cb=f"up:{sid}:back_split"),
                    )
                    return

            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            sess.data["bg_mode"] = mode
            await query.message.edit_text(
                f"{summary}\n"
                f"<b>已選去背模式：</b>{BG_MODE_LABELS.get(mode, mode)}\n\n"
                "<b>步驟 3 / 4：請選擇動態效果</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=build_anim_keyboard("up", sid, back_cb=f"up:{sid}:back_bg"),
            )
            return

        if step == "anim" and len(parts) >= 4:
            anim_mode = parts[3]
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            sess.data["anim_mode"] = anim_mode
            split_mode = sess.data.get("split_mode", "no")
            mode_line = (
                "<b>切割設定：</b>✂️ 自動切割合集圖"
                if split_mode == "yes"
                else f"<b>已選去背模式：</b>{BG_MODE_LABELS.get(sess.data.get('bg_mode', 'local'))}"
            )
            await query.message.edit_text(
                f"{summary}\n"
                f"{mode_line}\n"
                f"<b>已選動態效果：</b>{ANIM_MODE_LABELS.get(anim_mode, anim_mode)}\n\n"
                "<b>最後一步：請選擇輸出目標</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=build_output_keyboard("up", sid, back_cb=f"up:{sid}:back_anim"),
            )
            return

        if step == "back_split":
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            await query.message.edit_text(
                f"{summary}\n\n<b>步驟 1：請選擇處理方式</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=build_split_keyboard("up", sid, is_threads=False),
            )
            return

        if step == "back_bg":
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            await query.message.edit_text(
                f"{summary}\n\n<b>請選擇去背模式：</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=build_bg_keyboard("up", sid, back_cb=f"up:{sid}:back_split"),
            )
            return

        if step == "back_anim":
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            if sess.data.get("split_mode") == "yes":
                orig_or_cur = sess.data.get("orig_boxes") or sess.data.get("boxes") or []
                back_cb = (
                    f"up:{sid}:back_sel"
                    if len(orig_or_cur) > 1
                    else f"up:{sid}:back_split"
                )
            else:
                back_cb = f"up:{sid}:back_bg"
            await query.message.edit_text(
                f"{summary}\n\n<b>請選擇動態效果：</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=build_anim_keyboard("up", sid, back_cb=back_cb),
            )
            return

        if step == "back_out":
            await query.answer()
            sess.data["awaiting_title"] = False
            split_mode = sess.data.get("split_mode", "no")
            anim_mode = sess.data.get("anim_mode", "static")
            mode_line = (
                "<b>切割設定：</b>✂️ 自動切割合集圖"
                if split_mode == "yes"
                else f"<b>已選去背模式：</b>{BG_MODE_LABELS.get(sess.data.get('bg_mode', 'local'))}"
            )
            await query.message.edit_text(
                f"{summary}\n"
                f"{mode_line}\n"
                f"<b>已選動態效果：</b>{ANIM_MODE_LABELS.get(anim_mode, anim_mode)}\n\n"
                "<b>最後一步：請選擇輸出目標</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=build_output_keyboard("up", sid, back_cb=f"up:{sid}:back_anim"),
            )
            return

        if step == "out" and len(parts) >= 4:
            target = parts[3]
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            sess.data["custom_title"] = None
            sess.data["target"] = target
            msg_text, markup = _build_title_confirm_message(
                sess, "up", target, back_cb=f"up:{sid}:back_out"
            )
            await query.message.edit_text(
                msg_text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
            return

        if step == "title" and len(parts) >= 4:
            mode = parts[3]
            if sess.data.get("started"):
                await query.answer("⏳ 已經開始處理緊。", show_alert=False)
                return
            if context.user_data.get("busy"):
                await query.answer("⏳ 你仲有任務處理緊，請稍候。", show_alert=True)
                return
            if mode == "default":
                await query.answer()
                sess.data["awaiting_title"] = False
                sess.data["custom_title"] = None
                await _start_session_conversion(update, context, query.message, sess)
                return
            if mode == "custom":
                await query.answer()
                SESSIONS.clear_pending_inputs(user_id)
                sess.data["awaiting_title"] = True
                target = sess.data.get("target") or "tg_emoji"
                msg_text, markup = _build_custom_title_prompt_message(
                    sess, "up", target, back_cb=f"up:{sid}:back_out"
                )
                await query.message.edit_text(
                    msg_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
                return

    # --- Feature F: LINE 貼圖／表情貼互動 ---
    if prefix == "ln" and sess.kind == "line":
        step = parts[2]
        summary = build_line_summary_html(sess.data)
        items_count = len(sess.data.get("items", []))
        back_sel = f"ln:{sid}:back_sel" if items_count > 1 else None
        has_anim = bool(sess.data.get("has_animation", False))

        if step == "sel" and len(parts) >= 4:
            choice = parts[3]
            if choice == "pick":
                if context.user_data.get("busy"):
                    await query.answer("⏳ 你仲有任務處理緊，請稍候。", show_alert=True)
                    return
                await query.answer()
                await send_line_contact_sheets(update, context, query.message, sess)
                return
            if choice == "all":
                await query.answer()
                sess.data["awaiting_selection"] = False
                sess.data["awaiting_title"] = False
                msg_text, markup = _line_next_prompt_after_items(
                    sess, f"\n\n✅ <b>已選擇全部 {items_count} 個項目！</b>"
                )
                await query.message.edit_text(
                    msg_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=markup,
                )
                return

        if step == "back_sel":
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            await query.message.edit_text(
                f"{summary}\n\n"
                f"👇 <b>共有 {items_count} 個項目，你想全部轉定自選編號？</b>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=build_select_choice_keyboard("ln", sid, items_count),
            )
            return

        if step == "anim" and len(parts) >= 4:
            anim_mode = parts[3]
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            sess.data["anim_mode"] = anim_mode
            await query.message.edit_text(
                f"{summary}\n"
                f"<b>已選動態效果：</b>{ANIM_MODE_LABELS.get(anim_mode, anim_mode)}\n\n"
                "<b>最後一步：請選擇輸出目標</b>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=build_output_keyboard(
                    "ln", sid, back_cb=f"ln:{sid}:back_anim"
                ),
            )
            return

        if step == "back_anim":
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            if has_anim:
                await query.message.edit_text(
                    f"{summary}\n\n<b>請選擇輸出目標：</b>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=build_output_keyboard("ln", sid, back_cb=back_sel),
                )
            else:
                await query.message.edit_text(
                    f"{summary}\n\n<b>請選擇動態效果：</b>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=build_anim_keyboard("ln", sid, back_cb=back_sel),
                )
            return

        if step == "back_out":
            await query.answer()
            sess.data["awaiting_title"] = False
            if has_anim:
                await query.message.edit_text(
                    f"{summary}\n\n<b>偵測到動態 LINE 貼圖（APNG），請選擇輸出目標：</b>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=build_output_keyboard("ln", sid, back_cb=back_sel),
                )
            else:
                anim_mode = sess.data.get("anim_mode", "static")
                await query.message.edit_text(
                    f"{summary}\n"
                    f"<b>已選動態效果：</b>{ANIM_MODE_LABELS.get(anim_mode, anim_mode)}\n\n"
                    "<b>最後一步：請選擇輸出目標</b>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=build_output_keyboard("ln", sid, back_cb=f"ln:{sid}:back_anim"),
                )
            return

        if step == "out" and len(parts) >= 4:
            target = parts[3]
            await query.answer()
            sess.data["awaiting_selection"] = False
            sess.data["awaiting_title"] = False
            sess.data["custom_title"] = None
            sess.data["target"] = target
            msg_text, markup = _build_title_confirm_message(
                sess, "ln", target, back_cb=f"ln:{sid}:back_out"
            )
            await query.message.edit_text(
                msg_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=markup,
            )
            return

        if step == "title" and len(parts) >= 4:
            mode = parts[3]
            if sess.data.get("started"):
                await query.answer("⏳ 已經開始處理緊。", show_alert=False)
                return
            if context.user_data.get("busy"):
                await query.answer("⏳ 你仲有任務處理緊，請稍候。", show_alert=True)
                return
            if mode == "default":
                await query.answer()
                sess.data["awaiting_title"] = False
                sess.data["custom_title"] = None
                await _start_session_conversion(update, context, query.message, sess)
                return
            if mode == "custom":
                await query.answer()
                SESSIONS.clear_pending_inputs(user_id)
                sess.data["awaiting_title"] = True
                target = sess.data.get("target") or "tg_emoji"
                msg_text, markup = _build_custom_title_prompt_message(
                    sess, "ln", target, back_cb=f"ln:{sid}:back_out"
                )
                await query.message.edit_text(
                    msg_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=markup,
                )
                return

    await query.answer("無效嘅操作。", show_alert=True)


# ---------------------------------------------------------------------------
# 指令同訊息 Handlers
# ---------------------------------------------------------------------------
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "👋 你好！我係 All-in-One 貼圖轉換 Bot！\n\n"
        "你可以試下：\n"
        "1️⃣ 轉發 TG Sticker，或貼上 https://t.me/addstickers/xxx\n"
        "   → 自由揀轉做 ✨ TG Custom Emoji 或 💚 WhatsApp (.wastickers)\n\n"
        "2️⃣ 直接傳送圖片／多格貼圖合集圖（Photo 或未壓縮檔案）\n"
        "   → 自動偵測 5×8 等多格合集並逐格去背切割，仲可加「郁吓郁吓」動態效果！\n\n"
        "3️⃣ 貼上任何公開 Threads 帖文連結（threads.net / threads.com）\n"
        "   → 自動抓取主帖＋樓主自回串媒體，一鍵整成 TG Sticker / Custom Emoji / WhatsApp！\n\n"
        "4️⃣ 貼上 LINE 貼圖／表情貼連結（line.me/S/sticker/... 或 store.line.me/...）\n"
        "   → 自動抓取透明原圖或動態 APNG，支援靜態加動畫、TG 與 WhatsApp！\n\n"
        "🔢 超過 1 張時可揀「出編號預覽圖自選」，直接回覆編號（如 1-29）精准篩選！\n"
        "✏️ 建立前可自訂貼圖包名稱；亦可用 /rename 幫呢個 Bot 整嘅 TG 套件改名。\n\n"
        "輸入 /help 睇詳細說明。"
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "📖 使用說明\n\n"
        "【功能 1：Telegram 貼圖套件轉換】\n"
        "• 轉發一張 Sticker 或貼上 t.me/addstickers/xxx 連結\n"
        "• 揀「✨ TG Custom Emoji」→ 自動建立 addemoji 套件\n"
        "• 揀「💚 WhatsApp (.wastickers)」→ 自動分離靜態/動態、按 3–30 張智能分包\n\n"
        "【功能 2：直接上傳圖片／合集貼圖（新增切割 + 自動動畫）】\n"
        "• 傳送任何圖片或未壓縮圖片檔（例如 5×8 = 40 格合集圖）\n"
        "• 可選「✂️ 自動切割合集圖」或「🖼️ 當單張圖處理」\n"
        "• 支援加入動態效果：靜態 / 💃搖擺 / 🦘彈跳 / 💓心跳\n\n"
        "【功能 3：Threads 公開帖文變貼圖】\n"
        "• 貼上 threads.net / threads.com 公開帖文連結（支援樓主自回串與合集圖偵測）\n"
        "• 支援去背（⚡純色極速 / 🪄AI API / 🖼️原圖）同自動動態效果\n\n"
        "【功能 4：LINE 貼圖／表情貼直轉】\n"
        "• 貼上 line.me/S/sticker/...、line.me/S/emoji/?id=... 或 store.line.me 連結\n"
        "• 透明 PNG 自動跳過去背，動態 APNG 直轉 VP9/WebP，靜態亦可加動態效果！\n\n"
        "【功能 5：編號預覽圖精准自選】\n"
        "• 任何多於 1 張嘅來源（TG 套件 / Threads / LINE / 切割合集）都支援「🔢 出編號預覽圖自選」\n"
        "• 回覆如 1-29 或 1-15, 18, 20-29（回覆 all 全選 / cancel 取消）\n\n"
        "【功能 6：自訂貼圖包名稱 & /rename 改名】\n"
        "• 每個流程開始轉換前都可以揀「✅ 用預設名直接整」或「✏️ 自訂名稱」（最多 64 字）\n"
        "• 輸入 /rename 可為本 Bot 已建立嘅 TG Sticker / Custom Emoji 套件重新命名\n"
        "• 任何輸入步驟想中斷可輸入 cancel 或 /cancel\n\n"
        "支援格式：🎬 影片 .webm/.mp4｜✨ 向量 .tgs｜🖼 靜態／動態 PNG"
    )


async def _extract_set_name_from_message_or_entities(
    bot, message: Message | None, text: str
) -> str | None:
    """從文字連結或 Custom Emoji entity 抽出 Telegram 套件名稱。"""
    set_name = extract_set_name(text)
    if set_name:
        return set_name
    if message is None:
        return None

    entities = list(getattr(message, "entities", None) or ()) + list(
        getattr(message, "caption_entities", None) or ()
    )
    custom_emoji_ids: list[str] = []
    for ent in entities:
        if (
            getattr(ent, "type", None) == MessageEntity.CUSTOM_EMOJI
            and getattr(ent, "custom_emoji_id", None)
        ):
            custom_emoji_ids.append(ent.custom_emoji_id)
            break

    if not custom_emoji_ids:
        return None

    try:
        stickers = await bot.get_custom_emoji_stickers(custom_emoji_ids)
    except TelegramError as e:
        logger.debug("讀取 Custom Emoji 所屬套件失敗：%s", e)
        return None

    if stickers and getattr(stickers[0], "set_name", None):
        return stickers[0].set_name
    return None


async def _verify_and_prompt_rename_title(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    sess: UserSession,
    set_name: str,
) -> None:
    """檢查套件係咪由本 Bot 建立；若是，顯示現有名稱並要求輸入新名稱。"""
    message = update.effective_message
    try:
        bot_username = (await context.bot.get_me()).username or ""
    except TelegramError as e:
        logger.warning("get_me 失敗：%s", e)
        await message.reply_text("⚠️ 未能取得 Bot 資料，請稍後再試。")
        return

    if not emoji_uploader.is_owned_by_bot(set_name, bot_username):
        bot_tag = f"@{bot_username}" if bot_username else "本 Bot"
        await message.reply_text(
            "⚠️ <b>無法更改呢個套件嘅名稱</b>\n\n"
            f"Telegram API 規定只可以修改由 <b>{html.escape(bot_tag)}</b> 自己建立嘅貼圖／Emoji 套件"
            f"（套件 ID 必須以 <code>_by_{html.escape(bot_username)}</code> 結尾）。\n\n"
            f"檢測到套件 ID：<code>{html.escape(set_name)}</code>\n\n"
            "請轉發另一個由本 Bot 建立嘅貼圖／Custom Emoji，或者貼上本 Bot 建立嘅套件連結（輸入 <code>cancel</code> 取消）：",
            parse_mode=ParseMode.HTML,
        )
        return

    try:
        sticker_set = await context.bot.get_sticker_set(set_name)
    except BadRequest as e:
        logger.warning("get_sticker_set(%s) 失敗：%s", set_name, e)
        await message.reply_text(
            f"❌ 搵唔到貼圖套件「<code>{html.escape(set_name)}</code>」，請確認連結係咪正確（輸入 <code>cancel</code> 取消）。",
            parse_mode=ParseMode.HTML,
        )
        return
    except TelegramError as e:
        logger.exception("讀取改名目標套件時發生錯誤")
        await message.reply_text(f"⚠️ 讀取貼圖套件失敗：{html.escape(str(e))}", parse_mode=ParseMode.HTML)
        return

    sess.data["set_name"] = sticker_set.name
    sess.data["old_title"] = sticker_set.title
    sess.data["sticker_type"] = sticker_set.sticker_type
    sess.data["rename_step"] = "awaiting_title"

    await message.reply_text(
        f"✅ <b>已確認本 Bot 套件：</b>\n"
        f"• <b>現時名稱：</b>{html.escape(sticker_set.title)}\n"
        f"• <b>套件 ID：</b><code>{html.escape(sticker_set.name)}</code>\n\n"
        f"✏️ {CUSTOM_TITLE_PROMPT_TEXT}",
        parse_mode=ParseMode.HTML,
    )


async def rename_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/rename 指令：為本 Bot 建立嘅 TG Sticker / Custom Emoji 套件重新命名。"""
    message = update.effective_message
    user = update.effective_user
    user_id = user.id if user else 0
    SESSIONS.clear_pending_inputs(user_id)

    sess = SESSIONS.create(
        user_id=user_id,
        kind="rename",
        data={
            "rename_step": "awaiting_pack",
            "set_name": None,
            "old_title": None,
            "sticker_type": None,
        },
    )

    if context.args:
        arg_text = " ".join(context.args)
        set_name = extract_set_name(arg_text)
        if set_name:
            await _verify_and_prompt_rename_title(update, context, sess, set_name)
            return

    await message.reply_text(
        "✏️ <b>更改貼圖包名稱（/rename）</b>\n\n"
        "請直接<b>轉發一張屬於該套件嘅貼圖或 Custom Emoji</b>，或者<b>貼上套件連結</b>：\n"
        "• <code>https://t.me/addstickers/...</code>\n"
        "• <code>https://t.me/addemoji/...</code>\n\n"
        "ℹ️ Telegram 只允許修改由<b>本 Bot 建立</b>嘅套件名稱（輸入 <code>cancel</code> 取消）。",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/cancel 指令：取消目前等待回覆嘅篩選／改名／自訂名稱步驟。"""
    user = update.effective_user
    SESSIONS.clear_pending_inputs(user.id if user else 0)
    await update.effective_message.reply_text("❌ 已取消目前進行中嘅輸入步驟。")


async def _handle_rename_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    sess: UserSession,
    text: str,
) -> None:
    message = update.effective_message
    if text.strip().lower() == "cancel":
        SESSIONS.delete(sess.session_id)
        await message.reply_text("❌ 已取消更改套件名稱。")
        return

    step = sess.data.get("rename_step")
    if step == "awaiting_pack":
        set_name = await _extract_set_name_from_message_or_entities(
            context.bot, message, text
        )
        if not set_name:
            await message.reply_text(
                "🤔 請轉發一張該套件嘅 Sticker / Custom Emoji，或貼上 "
                "<code>t.me/addstickers/...</code> / <code>t.me/addemoji/...</code> 連結"
                "（輸入 <code>cancel</code> 取消）。",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return
        await _verify_and_prompt_rename_title(update, context, sess, set_name)
        return

    if step == "awaiting_title":
        try:
            val = emoji_uploader.validate_pack_title(text, truncate=True)
        except emoji_uploader.TitleValidationError as e:
            await message.reply_text(
                f"⚠️ {html.escape(str(e))}\n\n{CUSTOM_TITLE_PROMPT_TEXT}",
                parse_mode=ParseMode.HTML,
            )
            return

        set_name = sess.data.get("set_name") or ""
        old_title = sess.data.get("old_title") or ""
        sticker_type = sess.data.get("sticker_type") or "regular"
        try:
            await emoji_uploader.call_with_retry(
                context.bot.set_sticker_set_title,
                name=set_name,
                title=val.title,
            )
        except BadRequest as e:
            logger.warning("set_sticker_set_title(%s) 失敗：%s", set_name, e)
            await message.reply_text(
                f"❌ 更改套件名稱失敗：{html.escape(str(e))}\n\n請確認名稱符合規定或輸入 <code>cancel</code> 取消。",
                parse_mode=ParseMode.HTML,
            )
            return
        except TelegramError as e:
            logger.exception("set_sticker_set_title(%s) Telegram API 錯誤", set_name)
            await message.reply_text(
                f"⚠️ Telegram API 發生錯誤：{html.escape(str(e))}",
                parse_mode=ParseMode.HTML,
            )
            return

        SESSIONS.delete(sess.session_id)
        link = (
            emoji_uploader.emoji_link(set_name)
            if sticker_type == "custom_emoji"
            else emoji_uploader.sticker_link(set_name)
        )
        trunc_note = "\n⚠️ <i>輸入超過 64 字，已自動截短至 64 字。</i>" if val.truncated else ""
        await message.reply_text(
            "🎉 <b>貼圖包名稱已更新！</b>\n\n"
            f"• <b>舊名稱：</b>{html.escape(old_title)}\n"
            f"• <b>新名稱：</b>{html.escape(val.title)}{trunc_note}\n\n"
            f'🔗 <a href="{link}">{link}</a>',
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


async def _handle_custom_title_reply(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    sess: UserSession,
    text: str,
) -> None:
    message = update.effective_message
    if text.strip().lower() == "cancel":
        sess.data["awaiting_title"] = False
        SESSIONS.delete(sess.session_id)
        await message.reply_text("❌ 已取消今次轉換。需要時可以重新傳送貼圖、圖片或連結。")
        return

    try:
        val = emoji_uploader.validate_pack_title(text, truncate=True)
    except emoji_uploader.TitleValidationError as e:
        await message.reply_text(
            f"⚠️ {html.escape(str(e))}\n\n{CUSTOM_TITLE_PROMPT_TEXT}",
            parse_mode=ParseMode.HTML,
        )
        return

    if context.user_data.get("busy"):
        await message.reply_text("⏳ 你上一個任務仲處理緊，請等佢完成先再試。")
        return

    sess.data["custom_title"] = val.title
    sess.data["awaiting_title"] = False
    trunc_note = "（已自動截短至 64 字）" if val.truncated else ""
    status = await message.reply_text(
        f"✅ 已設定貼圖包名稱：<b>{html.escape(val.title)}</b>{trunc_note}\n⏳ 準備開始轉換…",
        parse_mode=ParseMode.HTML,
    )
    await _start_session_conversion(update, context, status, sess)


async def on_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    sticker = message.sticker
    user = update.effective_user
    user_id = user.id if user else 0

    pending_rename = SESSIONS.get_pending_rename(user_id)
    if pending_rename and pending_rename.data.get("rename_step") == "awaiting_pack":
        if not sticker.set_name:
            await message.reply_text(
                "⚠️ 呢張 Sticker 唔屬於任何貼圖套件。\n"
                "請轉發屬於該套件嘅貼圖／Custom Emoji，或者直接貼上連結（輸入 <code>cancel</code> 取消）：",
                parse_mode=ParseMode.HTML,
            )
            return
        await _verify_and_prompt_rename_title(
            update, context, pending_rename, sticker.set_name
        )
        return

    if not sticker.set_name:
        # 獨立貼圖（唔屬於任何套件）
        SESSIONS.clear_pending_inputs(user_id)
        sess = SESSIONS.create(
            user_id=user_id,
            kind="tg_pack",
            data={
                "standalone_sticker": sticker,
                "source_name": "sticker",
                "title": "Custom",
                "total": 1,
                "target": "emoji",
                "awaiting_selection": False,
                "awaiting_title": False,
                "custom_title": None,
            },
        )
        msg_text, markup = _build_title_confirm_message(
            sess, "tg", "emoji", back_cb=None
        )
        await message.reply_text(
            "ℹ️ 呢張 Sticker 唔屬於任何貼圖套件，會單獨轉做 1 張 Custom Emoji。\n\n"
            f"{msg_text}",
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
        return
    await prompt_tg_pack_target(update, context, sticker.set_name)


async def on_image_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """處理用戶直接傳送嘅圖片（Photo 或未壓縮 Image Document），自動預檢合集格數。"""
    message = update.effective_message
    user = update.effective_user

    file_id: str | None = None
    title = "Custom"
    if message.photo:
        photo = message.photo[-1]
        file_id = photo.file_id
    elif message.document:
        doc = message.document
        if doc.file_size and doc.file_size > 25 * 1024 * 1024:
            await message.reply_text("⚠️ 圖片檔案超過 25MB，請壓縮少少再傳送。")
            return
        file_id = doc.file_id
        if doc.file_name:
            title = Path(doc.file_name).stem or "Custom"

    if not file_id:
        return

    status = await message.reply_text("🔍 檢查緊圖片尺寸同合集格數，請稍候…")
    from modules import sheet_splitter  # 懶載入

    try:
        with tempfile.TemporaryDirectory(prefix="img_probe_") as probe_dir:
            probe_path = Path(probe_dir) / "upload_probe"
            tg_file = await context.bot.get_file(file_id)
            await tg_file.download_to_drive(custom_path=probe_path)
            det = await asyncio.to_thread(sheet_splitter.detect_sprite_sheet, probe_path)
            probe_path.unlink(missing_ok=True)
    except Exception as e:
        logger.warning("讀取上傳圖片失敗：%s", e)
        await status.edit_text("⚠️ 無法讀取呢張圖片，請確認格式係 PNG / JPG / WebP。")
        return
    finally:
        gc.collect()

    user_id = user.id if user else 0
    SESSIONS.clear_pending_inputs(user_id)
    boxes_raw = [[b.x0, b.y0, b.x1, b.y1] for b in det.boxes]
    sess_data = {
        "file_id": file_id,
        "title": title,
        "width": det.width,
        "height": det.height,
        "is_grid": det.is_grid,
        "detected_count": len(det.boxes),
        "rows": det.rows,
        "cols": det.cols,
        "boxes": list(boxes_raw),
        "orig_boxes": boxes_raw,
        "bg_color": list(det.bg_color) if det.bg_color else None,
        "transparent_bg": det.transparent_bg,
        "split_mode": "yes" if det.is_grid else "no",
        "bg_mode": "local",
        "anim_mode": "static",
        "awaiting_selection": False,
    }
    sess = SESSIONS.create(
        user_id=user_id,
        kind="upload",
        data=sess_data,
    )
    summary = build_upload_summary_html(sess_data)
    await status.edit_text(
        f"{summary}\n\n<b>步驟 1：請選擇處理方式</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=build_split_keyboard("up", sess.session_id, is_threads=False),
    )


async def _handle_selection_reply(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    sess: UserSession,
    text: str,
) -> None:
    """解析用戶回覆嘅編號範圍，立即篩選並進入下一步選單。"""
    from modules import selector  # 懶載入

    message = update.effective_message
    if sess.kind == "tg_pack":
        total = int(sess.data.get("total", 0))
    elif sess.kind == "threads":
        if sess.data.get("selection_scope") == "sheet":
            total = len(sess.data.get("sheet_boxes") or [])
        else:
            total = len(sess.data.get("items") or [])
    elif sess.kind == "upload":
        total = len(sess.data.get("boxes") or [])
    elif sess.kind == "line":
        total = len(sess.data.get("items") or [])
    else:
        total = 0

    if total <= 0:
        sess.data["awaiting_selection"] = False
        SESSIONS.delete(sess.session_id)
        await message.reply_text("⚠️ 搵唔到可供篩選嘅項目，請重新傳送連結或圖片。")
        return

    try:
        sel_res = selector.parse_selection(text, total)
    except selector.SelectionParseError as e:
        await message.reply_text(
            f"⚠️ {html.escape(str(e))}\n\n{SELECT_PROMPT_TEXT}",
            parse_mode=ParseMode.HTML,
        )
        return

    if sel_res.action == "cancel":
        sess.data["awaiting_selection"] = False
        SESSIONS.delete(sess.session_id)
        await message.reply_text("❌ 已取消今次篩選。需要時可以重新傳送貼圖、圖片或連結。")
        return

    indices = sel_res.indices
    chosen_count = len(indices)
    idx_summary = selector.format_index_summary(indices)
    sess.data["awaiting_selection"] = False

    if sess.kind == "tg_pack":
        sess.data["selected_indices"] = None if chosen_count == total else indices
        gc.collect()
        await message.reply_text(
            f"✅ <b>已選擇編號：</b><code>{html.escape(idx_summary)}</code>"
            f"（共 {chosen_count}/{total} 張）\n\n"
            "👇 <b>請選擇想轉換嘅目標格式：</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=build_tg_target_keyboard(
                sess.session_id, back_cb=f"tg:{sess.session_id}:back_sel"
            ),
        )
        return

    if sess.kind == "threads":
        if sess.data.get("selection_scope") == "sheet":
            old_boxes = sess.data.get("sheet_boxes") or []
            sess.data["sheet_boxes"] = [old_boxes[i - 1] for i in indices]
            del old_boxes
            gc.collect()
            summary = build_threads_summary_html(sess.data)
            await message.reply_text(
                f"{summary}\n"
                f"<b>已選格數：</b><code>{html.escape(idx_summary)}</code>"
                f"（共 {chosen_count}/{total} 格）\n\n"
                "<b>請選擇動態效果：</b>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=build_anim_keyboard(
                    "th", sess.session_id, back_cb=f"th:{sess.session_id}:back_sel"
                ),
            )
            return

        old_items = sess.data.get("items") or []
        new_items = [old_items[i - 1] for i in indices]
        sess.data["items"] = new_items
        del old_items
        sess.data["total_count"] = len(new_items)
        sess.data["image_count"] = sum(1 for it in new_items if it["media_type"] == "image")
        sess.data["video_count"] = sum(1 for it in new_items if it["media_type"] == "video")
        sess.data["self_reply_count"] = sum(1 for it in new_items if it.get("from_self_reply"))
        sess.data["main_post_count"] = len(new_items) - sess.data["self_reply_count"]
        gc.collect()
        msg_text, markup = _threads_next_prompt_after_items(
            sess,
            f"\n<b>已選編號：</b><code>{html.escape(idx_summary)}</code>（共 {chosen_count}/{total} 個）",
        )
        await message.reply_text(
            msg_text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=markup,
        )
        return

    if sess.kind == "upload":
        old_boxes = sess.data.get("boxes") or []
        sess.data["boxes"] = [old_boxes[i - 1] for i in indices]
        del old_boxes
        gc.collect()
        summary = build_upload_summary_html(sess.data)
        await message.reply_text(
            f"{summary}\n"
            f"<b>已選格數：</b><code>{html.escape(idx_summary)}</code>"
            f"（共 {chosen_count}/{total} 格）\n\n"
            "<b>步驟 2 / 3：請選擇動態效果</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=build_anim_keyboard(
                "up", sess.session_id, back_cb=f"up:{sess.session_id}:back_sel"
            ),
        )
        return

    if sess.kind == "line":
        old_items = sess.data.get("items") or []
        new_items = [old_items[i - 1] for i in indices]
        sess.data["items"] = new_items
        del old_items
        sess.data["total_count"] = len(new_items)
        sess.data["has_animation"] = any(it.get("is_animated") for it in new_items)
        gc.collect()
        msg_text, markup = _line_next_prompt_after_items(
            sess,
            f"\n<b>已選編號：</b><code>{html.escape(idx_summary)}</code>（共 {chosen_count}/{total} 個）",
        )
        await message.reply_text(
            msg_text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=markup,
        )
        return


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.effective_message.text or ""
    user = update.effective_user
    user_id = user.id if user else 0

    pending_rename = SESSIONS.get_pending_rename(user_id)
    if pending_rename:
        await _handle_rename_text(update, context, pending_rename, text)
        return

    pending_title = SESSIONS.get_pending_title(user_id)
    if pending_title:
        await _handle_custom_title_reply(update, context, pending_title, text)
        return

    set_name = extract_set_name(text)
    if set_name:
        await prompt_tg_pack_target(update, context, set_name)
        return

    threads_url = extract_threads_url_light(text)
    if threads_url:
        await handle_threads_url(update, context, threads_url)
        return

    line_url = extract_line_url_light(text)
    if line_url:
        await handle_line_url(update, context, line_url)
        return

    pending = SESSIONS.get_pending_selection(user_id)
    if pending:
        await _handle_selection_reply(update, context, pending, text)
        return

    await update.effective_message.reply_text(
        "🤔 我睇唔明呢個訊息。\n"
        "你可以：\n"
        "• 轉發一張 Sticker 或貼上 https://t.me/addstickers/xxx\n"
        "• 直接傳送圖片／合集貼圖給我自動切割及製作動態貼圖\n"
        "• 貼上公開嘅 Threads 帖文連結（threads.net / threads.com）\n"
        "• 貼上 LINE 貼圖／表情貼連結（line.me / store.line.me）\n"
        "• 輸入 /rename 為呢個 Bot 建立嘅 TG 套件改名"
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
    app.add_handler(CommandHandler("rename", rename_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.Sticker.ALL, on_sticker))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_image_upload))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)

    logger.info("🤖 Bot 啟動中… 按 Ctrl+C 停止")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
