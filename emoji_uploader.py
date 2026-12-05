"""
emoji_uploader.py — 第 3 階段：將轉好嘅檔案上架做 Telegram Custom Emoji 套件。

流程：
  1. generate_set_name() 產生唔會撞名嘅套件短名稱（..._<隨機碼>_by_<bot_username>）
  2. EmojiUploader.add() 第一次會用 create_new_sticker_set 建立套件，
     之後每張用 add_sticker_to_set 加入
  3. 每次 API 呼叫之間有延遲，遇到 RetryAfter（429）會等足 Telegram 要求嘅秒數再試
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import string
from dataclasses import dataclass
from datetime import timedelta

from telegram import Bot, InputSticker
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut

from converter import ConversionResult

logger = logging.getLogger("sticker_bot.uploader")

# ---------------------------------------------------------------------------
# 常數
# ---------------------------------------------------------------------------
MAX_NAME_LEN = 64
MAX_TITLE_LEN = 64
MAX_EMOJI_PER_SET = 200          # Custom Emoji 套件上限
MAX_STICKERS_PER_SET = 120       # 一般 Sticker 套件上限
DEFAULT_EMOJI = "⭐"
API_DELAY = 0.6                  # 每次上傳之間嘅基本延遲（秒）
MAX_RETRIES = 5
UPLOAD_TIMEOUTS = {"read_timeout": 60, "write_timeout": 60, "connect_timeout": 20}


class UploadError(Exception):
    """上傳 / 建立套件失敗。"""


class TitleValidationError(ValueError):
    """自訂貼圖包名稱無效。"""


@dataclass(frozen=True)
class TitleValidationResult:
    """自訂貼圖包名稱驗證結果。"""

    title: str
    truncated: bool = False


_CTRL_WS_RE = re.compile(r"[\r\n\t]+")
_CTRL_OTHER_RE = re.compile(r"[\x00-\x1f\x7f]+")


def validate_pack_title(
    raw: str | None,
    *,
    max_len: int = MAX_TITLE_LEN,
    truncate: bool = True,
) -> TitleValidationResult:
    """
    清理並驗證貼圖包標題（保留原本 Unicode / 中文 / Emoji / 符號，只清控制字元與首尾空白）：
      - 空白或只得控制字元時拋出 TitleValidationError
      - 超過 max_len (預設 64 字)：truncate=True 自動截斷至 max_len 並標記 truncated=True；
        truncate=False 則直接拋出 TitleValidationError
    """
    text = _CTRL_WS_RE.sub(" ", raw or "")
    text = _CTRL_OTHER_RE.sub("", text).strip()
    if not text:
        raise TitleValidationError("貼圖包名稱唔可以係空白，請重新輸入。")

    truncated = False
    if len(text) > max_len:
        if not truncate:
            raise TitleValidationError(
                f"貼圖包名稱超過 {max_len} 字上限（目前 {len(text)} 字），請縮短後再輸入。"
            )
        text = text[:max_len].rstrip().rstrip("\u200d").rstrip()
        if not text:
            raise TitleValidationError("貼圖包名稱無效，請重新輸入。")
        truncated = True

    return TitleValidationResult(title=text, truncated=truncated)


def is_owned_by_bot(set_name: str | None, bot_username: str | None) -> bool:
    """檢查貼圖套件短名稱係咪由目前呢個 Bot 建立（必須以 _by_<bot_username> 結尾）。"""
    name = (set_name or "").strip().lower()
    bot_u = (bot_username or "").strip().lstrip("@").lower()
    if not name or not bot_u:
        return False
    suffix = f"_by_{bot_u}"
    return name.endswith(suffix) and len(name) > len(suffix)


# ---------------------------------------------------------------------------
# 名稱 / 標題
# ---------------------------------------------------------------------------
def _random_code(length: int = 6) -> str:
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def generate_set_name(source_name: str, bot_username: str) -> str:
    """
    產生套件短名稱，符合 Telegram 規則：
    只可用英文字母 / 數字 / 底線、必須以字母開頭、唔可以連續底線、
    以 _by_<bot_username> 結尾、總長 ≤ 64。
    """
    suffix = f"_{_random_code()}_by_{bot_username}"
    base = re.sub(r"[^A-Za-z0-9_]", "", source_name or "")
    base = re.sub(r"_+", "_", base).strip("_")
    if not base or not base[0].isalpha():
        base = f"e{base}"
    base = base[: max(1, MAX_NAME_LEN - len(suffix))].rstrip("_")
    return f"{base}{suffix}"


def build_title(source_title: str, tag: str = " Emoji") -> str:
    """套件標題沿用原名，加上標示（預設「 Emoji」，總長 ≤ 64）。"""
    title = (source_title or "Custom").strip()
    if len(title) + len(tag) > MAX_TITLE_LEN:
        title = title[: MAX_TITLE_LEN - len(tag) - 1].rstrip() + "…"
    return f"{title}{tag}"


def emoji_link(set_name: str) -> str:
    return f"https://t.me/addemoji/{set_name}"


def sticker_link(set_name: str) -> str:
    return f"https://t.me/addstickers/{set_name}"


# ---------------------------------------------------------------------------
# Rate limit 處理
# ---------------------------------------------------------------------------
def _retry_seconds(err: RetryAfter) -> float:
    value = err.retry_after
    if isinstance(value, timedelta):
        return value.total_seconds()
    return float(value)


async def call_with_retry(func, *args, **kwargs):
    """
    執行 Bot API 呼叫：
    - RetryAfter（429 Too Many Requests）→ 等 Telegram 指定秒數再試
    - TimedOut / NetworkError → 指數退避再試
    其他錯誤（例如 BadRequest）直接拋出。
    """
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return await func(*args, **kwargs)
        except RetryAfter as e:
            wait = _retry_seconds(e) + 1
            logger.warning("觸發頻率限制，等 %.0f 秒（第 %d 次）", wait, attempt)
            await asyncio.sleep(wait)
        except (TimedOut, NetworkError) as e:
            if isinstance(e, BadRequest) or attempt == MAX_RETRIES:
                raise
            wait = 2 ** attempt
            logger.warning("網絡錯誤 %s，%d 秒後重試（第 %d 次）", e, wait, attempt)
            await asyncio.sleep(wait)
    raise UploadError("多次重試後仍然失敗（頻率限制）")


# ---------------------------------------------------------------------------
# 上傳器
# ---------------------------------------------------------------------------
class EmojiUploader:
    """負責一個 Telegram 套件（Custom Emoji 或一般 Sticker）：第一張建立套件，之後逐張加入。"""

    def __init__(
        self,
        bot: Bot,
        user_id: int,
        set_name: str,
        title: str,
        sticker_type: str = "custom_emoji",
    ):
        self.bot = bot
        self.user_id = user_id
        self.set_name = set_name
        self.title = title
        self.sticker_type = sticker_type
        self.max_items = (
            MAX_EMOJI_PER_SET if sticker_type == "custom_emoji" else MAX_STICKERS_PER_SET
        )
        self.created = False
        self.count = 0

    @property
    def link(self) -> str:
        if self.sticker_type == "custom_emoji":
            return emoji_link(self.set_name)
        return sticker_link(self.set_name)

    @staticmethod
    def _input_sticker(result: ConversionResult, emoji: str | None) -> InputSticker:
        return InputSticker(
            sticker=result.path.read_bytes(),
            emoji_list=[emoji or DEFAULT_EMOJI],
            format=result.fmt,           # static / animated / video
        )

    async def add(self, result: ConversionResult, emoji: str | None) -> None:
        """上傳一張；第一張會建立套件。失敗會拋出 BadRequest / UploadError。"""
        if self.count >= self.max_items:
            raise UploadError(f"已達套件上限 {self.max_items} 張")

        sticker = self._input_sticker(result, emoji)
        if not self.created:
            try:
                await call_with_retry(
                    self.bot.create_new_sticker_set,
                    user_id=self.user_id,
                    name=self.set_name,
                    title=self.title,
                    stickers=[sticker],
                    sticker_type=self.sticker_type,
                    **UPLOAD_TIMEOUTS,
                )
            except BadRequest as e:
                # 網絡逾時重試時，第一次其實可能已經建立成功
                if "occupied" not in str(e).lower():
                    raise
                existing = await call_with_retry(self.bot.get_sticker_set, self.set_name)
                if not existing.stickers:
                    raise
            self.created = True
            logger.info("已建立套件 %s（類型：%s）", self.set_name, self.sticker_type)
        else:
            await call_with_retry(
                self.bot.add_sticker_to_set,
                user_id=self.user_id,
                name=self.set_name,
                sticker=sticker,
                **UPLOAD_TIMEOUTS,
            )
        self.count += 1
        await asyncio.sleep(API_DELAY)
