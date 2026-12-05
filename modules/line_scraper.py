"""
modules/line_scraper.py — LINE 貼圖 (Stickers) & LINE 表情貼 (Emoji) CDN 解析與串流下載模組。

專為 Render 512MB RAM 環境設計（無 Playwright／Chromium）：
  • 支援分享短網址（line.me/S/sticker/<id>、line.me/S/emoji/?id=<hex_id>）
    與官方商店連結（store.line.me/stickershop/product/<id>、store.line.me/emojishop/product/<hex_id>）
  • 直接讀取 LINE CDN 官方 JSON（productInfo.meta / sticon meta.json）
  • 只保留高畫質透明 PNG / APNG CDN URL，逐張串流下載轉換，唔將整個套件載入記憶體
"""

from __future__ import annotations

import gc
import html
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import parse_qs, urlparse

import httpx

logger = logging.getLogger("sticker_bot.line_scraper")

STICKER_META_URL = (
    "https://stickershop.line-scdn.net/stickershop/v1/product/{product_id}/android/productInfo.meta"
)
EMOJI_META_URLS = (
    "https://stickershop.line-scdn.net/sticonshop/v1/{hex_id}/sticon/android/meta.json",
    "https://stickershop.line-scdn.net/sticonshop/v1/{hex_id}/sticon/iPhone/meta.json",
)
EMOJI_STORE_URL = "https://store.line.me/emojishop/product/{hex_id}/zh-Hant"

LINE_URL_RE = re.compile(
    r"https?://(?:(?:www\.)?line\.me/S/(?:sticker/\d+[^\s]*|emoji/?\?[^\s]*)|"
    r"store\.line\.me/(?:stickershop|emojishop)/product/[A-Za-z0-9]+[^\s]*)",
    re.IGNORECASE,
)

_TITLE_LOCALE_ORDER = (
    "zh_Hant",
    "zh_TW",
    "zh-Hant",
    "zh-TW",
    "zh_Hans",
    "zh_CN",
    "zh-Hans",
    "zh-CN",
    "en",
    "ja",
)

_POPUP_RESOURCE_TYPES = frozenset({"POPUP", "POPUP_SOUND"})
_ANIMATED_RESOURCE_TYPES = frozenset(
    {"ANIMATION", "ANIMATION_SOUND", "POPUP", "POPUP_SOUND", "EFFECT"}
)

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/html,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh-Hant;q=0.9,en;q=0.8",
}


class LineScraperError(Exception):
    """抓取 LINE 貼圖／表情貼失敗。"""


class LineNotFoundError(LineScraperError):
    """搵唔到對應嘅 LINE 貼圖／表情貼套件（可能已下架或 ID 無效）。"""


@dataclass
class LineAssetItem:
    """單張 LINE 貼圖／表情貼資源資訊（只保存 URL，唔存圖像 bytes）。"""

    item_id: str
    urls: list[str]
    preview_url: str
    is_animated: bool = False


@dataclass
class LinePackResult:
    """LINE 貼圖／表情貼套件解析結果。"""

    kind: str  # "sticker" | "emoji"
    product_id: str
    title: str
    url: str
    has_animation: bool
    resource_type: str
    items: list[LineAssetItem] = field(default_factory=list)

    @property
    def total_count(self) -> int:
        return len(self.items)


# ---------------------------------------------------------------------------
# 網址偵測與解析
# ---------------------------------------------------------------------------
def extract_line_url(text: str) -> str | None:
    """從用戶訊息文字中抽出第一個 LINE 貼圖／表情貼連結。"""
    match = LINE_URL_RE.search(text or "")
    if not match:
        return None
    return match.group(0).rstrip(".,)!?\"'」）】》")


def parse_line_url(url: str) -> tuple[str, str] | None:
    """
    解析各種 LINE Sticker / LINE Emoji 連結，自動忽略 `?lang=...` 等參數，
    回傳 `("sticker", numeric_id)` 或 `("emoji", hex_id)`。
    """
    cleaned = (url or "").strip().rstrip(".,)!?\"'」）】》")
    if not cleaned:
        return None
    if not cleaned.lower().startswith(("http://", "https://")):
        cleaned = "https://" + cleaned

    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path.strip("/")

    if host == "line.me":
        m_st = re.match(r"^S/sticker/(\d+)(?:/|$)", path, re.IGNORECASE)
        if m_st:
            return "sticker", m_st.group(1)

        if re.match(r"^S/emoji/?$", path, re.IGNORECASE):
            qs = parse_qs(parsed.query)
            raw_ids = qs.get("id") or []
            for raw_id in raw_ids:
                cand = raw_id.strip()
                if re.fullmatch(r"[0-9A-Za-z]{8,64}", cand):
                    return "emoji", cand
        return None

    if host == "store.line.me":
        m_shop_st = re.match(r"^stickershop/product/(\d+)(?:/|$)", path, re.IGNORECASE)
        if m_shop_st:
            return "sticker", m_shop_st.group(1)

        m_shop_em = re.match(
            r"^emojishop/product/([0-9A-Za-z]{8,64})(?:/|$)", path, re.IGNORECASE
        )
        if m_shop_em:
            return "emoji", m_shop_em.group(1)
        return None

    return None


# ---------------------------------------------------------------------------
# Metadata 與 HTML 解析（純函數，便於單元測試）
# ---------------------------------------------------------------------------
def _pick_localized_title(title_map: Any, fallback: str) -> str:
    if isinstance(title_map, str):
        stripped = title_map.strip()
        return stripped or fallback
    if not isinstance(title_map, dict):
        return fallback

    for key in _TITLE_LOCALE_ORDER:
        val = title_map.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()

    for val in title_map.values():
        if isinstance(val, str) and val.strip():
            return val.strip()
    return fallback


def build_sticker_items_from_meta(
    product_id: str,
    meta: dict[str, Any],
    canonical_url: str | None = None,
) -> LinePackResult:
    """從官方 `productInfo.meta` JSON 建立貼圖清單（跳過去背，保留最高畫質 CDN URL）。"""
    title = _pick_localized_title(meta.get("title"), f"LINE Sticker {product_id}")
    resource_type = str(meta.get("stickerResourceType") or "STATIC").strip().upper()
    has_anim_flag = bool(meta.get("hasAnimation"))
    is_popup = resource_type in _POPUP_RESOURCE_TYPES
    is_animated = is_popup or has_anim_flag or resource_type in _ANIMATED_RESOURCE_TYPES

    raw_stickers = meta.get("stickers") or []
    items: list[LineAssetItem] = []
    for entry in raw_stickers:
        if not isinstance(entry, dict):
            continue
        sid_raw = entry.get("id")
        if sid_raw is None:
            continue
        sid = str(sid_raw).strip()
        if not sid:
            continue

        base = f"https://stickershop.line-scdn.net/stickershop/v1/sticker/{sid}"
        preview_url = f"{base}/iPhone/sticker@2x.png"
        if is_popup:
            urls = [
                f"{base}/iPhone/sticker_popup.png",
                f"{base}/android/sticker_popup.png",
                f"{base}/iPhone/sticker_animation@2x.png",
                f"{base}/iPhone/sticker@2x.png",
            ]
        elif is_animated:
            urls = [
                f"{base}/iPhone/sticker_animation@2x.png",
                f"{base}/android/sticker_animation.png",
                f"{base}/iPhone/sticker@2x.png",
            ]
        else:
            urls = [
                f"{base}/iPhone/sticker@2x.png",
                f"{base}/android/sticker.png",
            ]

        items.append(
            LineAssetItem(
                item_id=sid,
                urls=urls,
                preview_url=preview_url,
                is_animated=is_animated,
            )
        )

    return LinePackResult(
        kind="sticker",
        product_id=product_id,
        title=title,
        url=canonical_url or f"https://store.line.me/stickershop/product/{product_id}/zh-Hant",
        has_animation=is_animated,
        resource_type=resource_type,
        items=items,
    )


def _clean_emoji_store_title(raw_title: str | None) -> str | None:
    if not raw_title:
        return None
    text = html.unescape(raw_title).strip()
    for suffix in (
        " – LINE表情貼 | LINE STORE",
        " - LINE表情貼 | LINE STORE",
        " – LINE Emoji | LINE STORE",
        " - LINE Emoji | LINE STORE",
        " | LINE STORE",
    ):
        if text.endswith(suffix):
            text = text[: -len(suffix)].strip()
    return text or None


def parse_emoji_store_html(hex_id: str, html_text: str) -> tuple[str | None, list[str], bool]:
    """從 `store.line.me/emojishop/product/{hex_id}` HTML 提取標題、sticon ID 同係咪動態。"""
    title: str | None = None
    m_og = re.search(
        r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        html_text,
        re.IGNORECASE,
    )
    if m_og:
        title = _clean_emoji_store_title(m_og.group(1))
    if not title:
        m_tag = re.search(r"<title>(.*?)</title>", html_text, re.IGNORECASE | re.DOTALL)
        if m_tag:
            title = _clean_emoji_store_title(m_tag.group(1))

    pattern = re.compile(
        rf"sticonshop/v1/sticon/{re.escape(hex_id)}/(?:iPhone|android)/"
        r"([A-Za-z0-9_-]+?)(_animation|_key)?\.png",
        re.IGNORECASE,
    )
    sticon_ids: list[str] = []
    seen: set[str] = set()
    has_anim = False
    for m in pattern.finditer(html_text):
        sid = m.group(1)
        suf = (m.group(2) or "").lower()
        if sid.lower() in ("main", "tab_on", "tab_off"):
            continue
        if suf == "_animation":
            has_anim = True
        if sid not in seen:
            seen.add(sid)
            sticon_ids.append(sid)

    return title, sticon_ids, has_anim


def build_emoji_items(
    hex_id: str,
    sticon_ids: Sequence[str],
    title: str | None = None,
    is_animated: bool = False,
    canonical_url: str | None = None,
) -> LinePackResult:
    """根據 sticon ID 清單組合 LINE 表情貼 (Emoji) CDN URL。"""
    items: list[LineAssetItem] = []
    seen: set[str] = set()
    for raw_sid in sticon_ids:
        sid = str(raw_sid).strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        base = f"https://stickershop.line-scdn.net/sticonshop/v1/sticon/{hex_id}"
        preview_url = f"{base}/iPhone/{sid}.png"
        if is_animated:
            urls = [
                f"{base}/iPhone/{sid}_animation.png",
                f"{base}/android/{sid}_animation.png",
                f"{base}/iPhone/{sid}.png",
                f"{base}/android/{sid}.png",
            ]
        else:
            urls = [
                f"{base}/iPhone/{sid}.png",
                f"{base}/android/{sid}.png",
            ]
        items.append(
            LineAssetItem(
                item_id=sid,
                urls=urls,
                preview_url=preview_url,
                is_animated=is_animated,
            )
        )

    return LinePackResult(
        kind="emoji",
        product_id=hex_id,
        title=(title or "").strip() or f"LINE Emoji {hex_id[:8]}",
        url=canonical_url or f"https://store.line.me/emojishop/product/{hex_id}/zh-Hant",
        has_animation=is_animated,
        resource_type="ANIMATION" if is_animated else "STATIC",
        items=items,
    )


# ---------------------------------------------------------------------------
# 線上擷取 & 串流下載
# ---------------------------------------------------------------------------
def scrape_line_pack(url: str, timeout: float = 15.0) -> LinePackResult:
    """
    從 LINE Sticker 或 LINE Emoji 連結擷取完整套件中繼資料（同步函數，建議以 asyncio.to_thread 呼叫）。
    """
    parsed = parse_line_url(url)
    if not parsed:
        raise LineScraperError("無效嘅 LINE 貼圖／表情貼連結。")
    kind, product_id = parsed

    with httpx.Client(
        timeout=timeout, follow_redirects=True, headers=_DEFAULT_HEADERS
    ) as client:
        if kind == "sticker":
            meta_url = STICKER_META_URL.format(product_id=product_id)
            try:
                resp = client.get(meta_url)
            except httpx.HTTPError as e:
                raise LineScraperError(f"連線 LINE 伺服器失敗：{e}") from e

            if resp.status_code == 404:
                raise LineNotFoundError(
                    f"搵唔到 LINE 貼圖套件（ID: {product_id}），可能已下架或連結有誤。"
                )
            if resp.status_code != 200:
                raise LineScraperError(
                    f"讀取 LINE 貼圖資料失敗（HTTP {resp.status_code}）。"
                )
            try:
                meta = resp.json()
            except ValueError as e:
                raise LineScraperError("LINE 回傳嘅中繼資料格式異常。") from e

            result = build_sticker_items_from_meta(
                product_id,
                meta,
                canonical_url=f"https://store.line.me/stickershop/product/{product_id}/zh-Hant",
            )
            if not result.items:
                raise LineNotFoundError(f"LINE 貼圖套件 {product_id} 入面冇任何貼圖。")
            return result

        # kind == "emoji"
        meta: dict[str, Any] | None = None
        last_status = 0
        for meta_tpl in EMOJI_META_URLS:
            try:
                resp = client.get(meta_tpl.format(hex_id=product_id))
                last_status = resp.status_code
                if resp.status_code == 200:
                    meta = resp.json()
                    break
            except (httpx.HTTPError, ValueError):
                continue

        sticon_ids: list[str] = []
        meta_anim = False
        title: str | None = None
        if isinstance(meta, dict):
            raw_orders = meta.get("orders")
            if isinstance(raw_orders, list) and raw_orders:
                sticon_ids = [str(o).strip() for o in raw_orders if str(o).strip()]
            elif isinstance(meta.get("altTexts"), dict):
                sticon_ids = sorted(str(k).strip() for k in meta["altTexts"].keys())

            title = _pick_localized_title(meta.get("title"), "") or None
            meta_res = str(meta.get("sticonResourceType") or "").upper()
            meta_anim = bool(meta.get("hasAnimation")) or meta_res in _ANIMATED_RESOURCE_TYPES

        # 補抓商店頁以拎返繁中標題，或喺 meta.json 缺漏時補回 sticon IDs
        html_anim = False
        try:
            store_resp = client.get(EMOJI_STORE_URL.format(hex_id=product_id))
            if store_resp.status_code == 200:
                html_title, html_ids, html_anim = parse_emoji_store_html(
                    product_id, store_resp.text
                )
                if html_title and not title:
                    title = html_title
                if not sticon_ids and html_ids:
                    sticon_ids = html_ids
        except httpx.HTTPError as e:
            logger.debug("讀取 LINE 表情貼商店頁面略過 (%s)：%s", product_id, e)

        if not sticon_ids:
            if last_status == 404:
                raise LineNotFoundError(
                    f"搵唔到 LINE 表情貼（ID: {product_id}），可能已下架或連結有誤。"
                )
            raise LineNotFoundError(f"未能讀取 LINE 表情貼 {product_id} 嘅內容。")

        is_animated = meta_anim or html_anim
        if not is_animated and sticon_ids:
            # 對第 1 個表情做一次輕量 HEAD 探測，確認有冇 _animation.png
            probe_url = (
                f"https://stickershop.line-scdn.net/sticonshop/v1/sticon/"
                f"{product_id}/iPhone/{sticon_ids[0]}_animation.png"
            )
            try:
                head_resp = client.head(probe_url)
                if head_resp.status_code == 200:
                    is_animated = True
            except httpx.HTTPError:
                pass

        return build_emoji_items(
            hex_id=product_id,
            sticon_ids=sticon_ids,
            title=title,
            is_animated=is_animated,
            canonical_url=EMOJI_STORE_URL.format(hex_id=product_id),
        )


def download_line_asset(
    urls: Sequence[str],
    dst: Path,
    timeout: float = 20.0,
) -> Path:
    """
    依優先順序嘗試多個 CDN 候選連結並串流寫入 `dst`；
    如果高解析度或動態版 404，自動降級試下一條（全程不先驗證 Content-Length，因為 LINE popup HEAD 會回 0）。
    """
    last_err: str = "無可用連結"
    dst.parent.mkdir(parents=True, exist_ok=True)

    with httpx.Client(
        timeout=timeout, follow_redirects=True, headers=_DEFAULT_HEADERS
    ) as client:
        for candidate in urls:
            if not candidate:
                continue
            try:
                with client.stream("GET", candidate) as resp:
                    if resp.status_code != 200:
                        last_err = f"HTTP {resp.status_code}"
                        continue
                    written = 0
                    with dst.open("wb") as fh:
                        for chunk in resp.iter_bytes(chunk_size=65536):
                            if chunk:
                                fh.write(chunk)
                                written += len(chunk)
                    if written > 0:
                        return dst
                    last_err = "回傳空白檔案"
            except (httpx.HTTPError, OSError) as e:
                last_err = str(e)
            dst.unlink(missing_ok=True)

    gc.collect()
    raise LineScraperError(f"下載 LINE 貼圖資源失敗：{last_err}")
