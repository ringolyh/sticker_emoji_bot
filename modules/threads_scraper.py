"""
modules/threads_scraper.py — Threads 公開帖文媒體擷取模組（免登入，三層備援架構）。

特點：
  • 網址標準化：支援 threads.com / threads.net / /share/... / /t/...，自動追蹤跳轉並清除所有 query parameters
  • IPv4 + 瞬斷重試：使用 curl_cffi (impersonate="chrome", CurlOpt.IPRESOLVE=1) 模擬瀏覽器 TLS 指紋，
    避開容器環境 IPv6 DNS 超時問題
  • 第一層（/embed 公開嵌入頁）：最抗封鎖，從目標貼文容器提取 cdninstagram / fbcdn / giphy 媒體，
    過濾頭像 (profile_pic / s150x150) 與小圖示
  • 第二層（標準頁內嵌 JSON）：遞迴解析 <script type="application/json">，支援 carousel_media、
    image_versions2、video_versions、giphy_media_info 及 text_fragments inline_sticker，
    並精準鎖定目標 post_code（兼容回覆貼文）及樓主自回串
  • 第三層（詳細 Debug Log）：當兩層都抓唔到媒體時，清楚記錄每層 HTTP status、最終 URL、HTML 長度同 login wall 狀態
"""

from __future__ import annotations

import gc
import html as html_lib
import json
import logging
import re
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlsplit, urlunsplit

logger = logging.getLogger("sticker_bot.threads_scraper")

# 支援：
#   https://www.threads.net/@username/post/CODE?xmt=...
#   https://www.threads.com/@username/post/CODE/embed
#   https://threads.net/t/CODE
#   https://www.threads.com/share/CODE
THREADS_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?threads\.(?:net|com)/"
    r"(?:@(?P<username>[A-Za-z0-9._]+)/post/(?P<code>[A-Za-z0-9_-]+)(?:/embed)?"
    r"|t/(?P<short_code>[A-Za-z0-9_-]+)"
    r"|share/(?P<share_code>[A-Za-z0-9_-]+))"
    r"(?:[/?#][^\s]*)?",
    re.IGNORECASE,
)

JSON_SCRIPT_RE = re.compile(
    r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)

CANONICAL_LINK_RE = re.compile(
    r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']([^"\']+)["\']',
    re.IGNORECASE,
)

OG_URL_META_RE = re.compile(
    r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)

GIPHY_ID_RE = re.compile(r"/media/(?:v1\.[^/]+/)?([A-Za-z0-9_-]+)/[^/?#]+", re.IGNORECASE)

MAX_DOWNLOAD_BYTES = 30 * 1024 * 1024  # 單檔上限 30MB，保護 512MB RAM

BROWSER_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-HK,zh-TW;q=0.9,en-US;q=0.8,en;q=0.7",
    "Cache-Control": "no-cache",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}

MEDIA_DOWNLOAD_HEADERS = {
    "Accept": "image/avif,image/webp,image/apng,image/*,video/*,*/*;q=0.8",
    "Referer": "https://www.threads.com/",
}


class ThreadsScraperError(Exception):
    """Threads 擷取錯誤基底類別。"""


class ThreadsNotFoundError(ThreadsScraperError):
    """帖文唔存在或已被刪除（404）。"""


class ThreadsAccessError(ThreadsScraperError):
    """遇到登入牆或私人帳號，免登入無法存取。"""


@dataclass
class ThreadsMediaItem:
    """單個從 Threads 抽出嘅媒體項目。"""

    media_type: str               # "image" | "video"
    url: str
    width: int = 0
    height: int = 0
    media_id: str = ""
    from_self_reply: bool = False
    preview_url: str | None = None


@dataclass
class ThreadsScrapeResult:
    """整條 Threads 帖文（連同樓主自回串）嘅擷取結果。"""

    url: str
    shortcode: str
    op_username: str
    caption: str = ""
    items: list[ThreadsMediaItem] = field(default_factory=list)
    main_post_count: int = 0
    self_reply_count: int = 0

    @property
    def image_count(self) -> int:
        return sum(1 for item in self.items if item.media_type == "image")

    @property
    def video_count(self) -> int:
        return sum(1 for item in self.items if item.media_type == "video")


# ---------------------------------------------------------------------------
# URL 標準化與解析工具
# ---------------------------------------------------------------------------
def extract_threads_url(text: str) -> str | None:
    """由訊息文字中抽出第一條 Threads 帖文連結。"""
    match = THREADS_URL_RE.search(text or "")
    if not match:
        return None
    return match.group(0).rstrip(".,)!?\"'」）】》")


def parse_threads_url(url: str) -> tuple[str | None, str] | None:
    """解析 Threads 連結，回傳 (username_or_None, post_or_short_code)。"""
    match = THREADS_URL_RE.search(url or "")
    if not match:
        return None
    username = match.group("username")
    code = match.group("code") or match.group("short_code") or match.group("share_code")
    if not code:
        return None
    return (username, code)


def is_share_or_short_url(url: str) -> bool:
    """判斷連結係咪 /share/... 或 /t/... 短網址（需要追蹤跳轉以取得 @username/post/code）。"""
    path = urlsplit(url or "").path.lower()
    return path.startswith("/share/") or path.startswith("/t/")


def strip_query_params(url: str) -> str:
    """清除 URL 後面所有 query parameters 與 fragment，並移除結尾 /embed 或 /。"""
    parts = urlsplit((url or "").strip())
    clean_path = parts.path.rstrip("/")
    if clean_path.lower().endswith("/embed"):
        clean_path = clean_path[:-6].rstrip("/")
    return urlunsplit((parts.scheme or "https", parts.netloc, clean_path, "", ""))


def _canonical_url_key(url: str) -> str:
    """移除容易過期嘅 query signature，產生穩定去重 key。"""
    parsed = urlparse(url)
    return f"{parsed.netloc}{parsed.path}"


def _extract_giphy_id(url: str) -> str:
    """從 Giphy CDN URL 抽出穩定 sticker ID，避免因 v1 token 唔同而重覆。"""
    parsed = urlparse(url)
    if "giphy.com" not in (parsed.netloc or "").lower():
        return ""
    match = GIPHY_ID_RE.search(parsed.path or "")
    return match.group(1) if match else ""


# ---------------------------------------------------------------------------
# IPv4 HTTP Session & 瞬斷重試（curl_cffi 懶載入）
# ---------------------------------------------------------------------------
def _resolve_ipv4_entries(hosts: list[str] | None) -> list[str]:
    """用系統 socket.getaddrinfo 預先解析 IPv4，避開 libcurl c-ares DNS 超時。"""
    if not hosts:
        return []
    entries: list[str] = []
    seen: set[str] = set()
    for host in hosts:
        clean_host = (host or "").strip().lower()
        if not clean_host or clean_host in seen:
            continue
        seen.add(clean_host)
        try:
            infos = socket.getaddrinfo(clean_host, 443, socket.AF_INET, socket.SOCK_STREAM)
            if infos:
                ip = infos[0][4][0]
                entries.append(f"{clean_host}:443:{ip}")
        except OSError:
            continue
    return entries


def _create_session(resolve_hosts: list[str] | None = None):
    """建立使用 Chrome TLS 指紋並強制 IPv4 解析嘅 curl_cffi Session。"""
    from curl_cffi import CurlOpt, requests as cffi_requests  # 懶載入

    curl_opts: dict[Any, Any] = {CurlOpt.IPRESOLVE: 1}
    resolved = _resolve_ipv4_entries(resolve_hosts)
    if resolved:
        curl_opts[CurlOpt.RESOLVE] = resolved

    return cffi_requests.Session(
        impersonate="chrome",
        curl_options=curl_opts,
    )


def _get_with_retry(
    session,
    url: str,
    headers: dict[str, str],
    timeout: float,
    allow_redirects: bool = True,
    attempts: int = 3,
    stream: bool = False,
):
    """對 DNS / 網絡瞬斷重試最多 attempts 次（短暫退避 0.5s）。"""
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return session.get(
                url,
                headers=headers,
                timeout=timeout,
                allow_redirects=allow_redirects,
                stream=stream,
            )
        except Exception as e:
            last_exc = e
            if attempt < attempts:
                logger.debug("Threads 請求瞬斷重試 %d/%d (%s): %s", attempt, attempts, url, e)
                time.sleep(0.5 * attempt)
    assert last_exc is not None
    raise last_exc


def resolve_threads_url(url: str, session, timeout: float = 20.0) -> tuple[str, str | None, str]:
    """
    標準化 Threads 網址：
      • 若為 /share/... 或 /t/...，先追蹤跳轉（及讀取 canonical / og:url）取得完整路徑
      • 清除所有 query parameters（?hpir=...&http_ref=...）
      • 回傳 (clean_standard_url, username_or_None, post_code)
    """
    parsed = parse_threads_url(url)
    if not parsed:
        raise ThreadsScraperError("連結格式唔正確，請貼上完整嘅 Threads 帖文連結。")

    hint_username, target_code = parsed
    if is_share_or_short_url(url) or not hint_username:
        try:
            resp = _get_with_retry(
                session,
                url,
                headers=BROWSER_HEADERS,
                timeout=timeout,
                allow_redirects=True,
            )
            final_url = str(getattr(resp, "url", url) or url)
            resolved = parse_threads_url(final_url)
            if resolved and resolved[0]:
                hint_username, target_code = resolved
            else:
                html_snippet = (resp.text or "")[:30000]
                for pattern in (CANONICAL_LINK_RE, OG_URL_META_RE):
                    m = pattern.search(html_snippet)
                    if m:
                        cand_url = html_lib.unescape(m.group(1))
                        cand_parsed = parse_threads_url(cand_url)
                        if cand_parsed and cand_parsed[0]:
                            hint_username, target_code = cand_parsed
                            final_url = cand_url
                            break
            clean = strip_query_params(final_url)
            if hint_username and target_code:
                clean = f"https://www.threads.com/@{hint_username}/post/{target_code}"
            return clean, hint_username, target_code
        except Exception as e:
            logger.warning("追蹤短網址 %s 失敗，將使用原網址清理後重試：%s", url, e)

    clean = strip_query_params(url)
    if hint_username and target_code:
        clean = f"https://www.threads.com/@{hint_username}/post/{target_code}"
    return clean, hint_username, target_code


# ---------------------------------------------------------------------------
# 第一層：/embed 公開嵌入頁解析器
# ---------------------------------------------------------------------------
def _is_allowed_media_host(url: str) -> bool:
    host = (urlparse(url).netloc or "").lower().split(":")[0]
    if not host:
        return False
    return (
        host == "cdninstagram.com"
        or host.endswith(".cdninstagram.com")
        or host == "fbcdn.net"
        or host.endswith(".fbcdn.net")
        or host == "giphy.com"
        or host.endswith(".giphy.com")
        or host == "tenor.com"
        or host.endswith(".tenor.com")
    )


def _is_avatar_or_icon_url(url: str) -> bool:
    lower = (url or "").lower()
    avatar_markers = (
        "profile_pic",
        "s150x150",
        "s100x100",
        "s64x64",
        "s32x32",
        "/rsrc.php",
        "static.cdninstagram.com",
        "static.xx.fbcdn.net",
        "/t51.2885-19/",
        "/t51.82787-19/",
        "/t51.89012-19/",
    )
    return any(marker in lower for marker in avatar_markers)


def _pick_highest_srcset(srcset: str) -> str | None:
    """從 HTML srcset 抽出寬度最大嘅候選圖片 URL。"""
    if not srcset:
        return None
    best_url = ""
    best_score = -1.0
    for part in srcset.split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        candidate_url = html_lib.unescape(tokens[0])
        if not candidate_url.startswith("http"):
            continue
        score = 0.0
        if len(tokens) > 1:
            desc = tokens[1].lower()
            if desc.endswith("w") and desc[:-1].isdigit():
                score = float(desc[:-1])
            elif desc.endswith("x"):
                try:
                    score = float(desc[:-1]) * 1000.0
                except ValueError:
                    score = 0.0
        if score > best_score or not best_url:
            best_score = score
            best_url = candidate_url
    return best_url or None


def _media_type_for_url(url: str, default: str = "image") -> str:
    path = (urlparse(url).path or "").lower()
    if path.endswith((".mp4", ".mov", ".webm", ".gif")):
        return "video"
    return default


def _select_embed_target_container(selector, hint_username: str | None):
    """
    喺 /embed 頁面入面隔離目標貼文容器，避免抓到上級主帖或其他路人內容：
      1. 優先揀 div.OuterContainer.OuterContainerFull
      2. 其次比對頭像 alt 或文字符合 hint_username 嘅 OuterContainer
      3. 否則揀最後一個 OuterContainer，再退回 body
    """
    full_containers = selector.css("div.OuterContainer.OuterContainerFull")
    if full_containers:
        if hint_username:
            hint_lower = hint_username.lower()
            for container in full_containers:
                alts = [a.lower() for a in container.css("img::attr(alt)").getall() if a]
                if any(a == hint_lower for a in alts):
                    return container
        return full_containers[-1]

    containers = selector.css("div.OuterContainer")
    if containers:
        if hint_username:
            hint_lower = hint_username.lower()
            for container in containers:
                alts = [a.lower() for a in container.css("img::attr(alt)").getall() if a]
                if any(a == hint_lower for a in alts):
                    return container
        return containers[-1]

    body = selector.css("body")
    return body[0] if body else selector


def parse_threads_embed_html(
    html_text: str,
    target_url: str,
    target_code: str,
    hint_username: str | None = None,
) -> ThreadsScrapeResult:
    """
    第一層解析器：由 /embed 公開嵌入頁提取目標貼文嘅高畫質圖片 / 影片 / Inline Sticker。
    過濾頭像 (profile_pic / s150x150)、小圖示同非目標貼文內容。
    """
    from parsel import Selector  # 懶載入

    selector = Selector(text=html_text)
    container = _select_embed_target_container(selector, hint_username)

    op_username = (hint_username or "").strip()
    if not op_username:
        avatar_alt = container.css("div.AvatarContainer img::attr(alt)").get()
        if avatar_alt:
            op_username = avatar_alt.strip()

    items: list[ThreadsMediaItem] = []
    seen_media_keys: set[str] = set()

    def _register_item(item: ThreadsMediaItem) -> None:
        url_key = _canonical_url_key(item.url)
        id_key = f"{item.media_type}:{item.media_id}" if item.media_id else ""
        if url_key in seen_media_keys or (id_key and id_key in seen_media_keys):
            return
        seen_media_keys.add(url_key)
        if id_key:
            seen_media_keys.add(id_key)
        items.append(item)

    # 1) 先收集 <video> 與 <source>
    for video_el in container.css("video"):
        poster = html_lib.unescape(video_el.attrib.get("poster", "") or "").strip()
        if poster:
            seen_media_keys.add(_canonical_url_key(poster))

        video_urls: list[str] = []
        vsrc = html_lib.unescape(video_el.attrib.get("src", "") or "").strip()
        if vsrc.startswith("http"):
            video_urls.append(vsrc)
        for src_el in video_el.css("source"):
            ssrc = html_lib.unescape(src_el.attrib.get("src", "") or "").strip()
            if ssrc.startswith("http"):
                video_urls.append(ssrc)

        for vurl in video_urls:
            if not _is_allowed_media_host(vurl) or _is_avatar_or_icon_url(vurl):
                continue
            _register_item(
                ThreadsMediaItem(
                    media_type="video",
                    url=vurl,
                    preview_url=poster or None,
                )
            )
            break

    # 2) 再收集 <img>（排除頭像 / Logo / 小圖示，支援一般貼圖照片同 InlineSticker GIF）
    for img_el in container.css("img"):
        ancestor_classes = " ".join(
            img_el.xpath(
                "ancestor::*[not(contains(@class, 'OuterContainer')) and not(contains(@class, 'EmbedContainer'))]/@class"
            ).getall()
        ).lower()
        img_class = (img_el.attrib.get("class") or "").lower()
        if any(
            marker in ancestor_classes or marker in img_class
            for marker in ("avatar", "profilepic", "logo", "badge", "icon")
        ):
            continue

        srcset = img_el.attrib.get("srcset") or ""
        raw_src = html_lib.unescape(img_el.attrib.get("src", "") or "").strip()
        chosen_url = _pick_highest_srcset(srcset) or raw_src
        if not chosen_url or not chosen_url.startswith("http"):
            continue
        if not _is_allowed_media_host(chosen_url) or _is_avatar_or_icon_url(chosen_url):
            continue

        chosen_path = (urlparse(chosen_url).path or "").lower()
        chosen_host = (urlparse(chosen_url).netloc or "").lower()
        is_inline_sticker = (
            "inlinesticker" in img_class
            or "sticker" in img_class
            or "emoji" in img_class
            or "giphy.com" in chosen_host
            or "tenor.com" in chosen_host
            or chosen_path.endswith((".gif", ".webp"))
        )
        if not is_inline_sticker:
            # 過濾極小圖示（明確標記寬或高 <= 64）
            try:
                w_attr = int(img_el.attrib.get("width", "0") or 0)
                h_attr = int(img_el.attrib.get("height", "0") or 0)
            except ValueError:
                w_attr, h_attr = 0, 0
            if (0 < w_attr <= 64) or (0 < h_attr <= 64):
                continue

        giphy_id = _extract_giphy_id(chosen_url)
        media_id = f"giphy:{giphy_id}" if giphy_id else ""
        if is_inline_sticker and chosen_path.endswith((".gif", ".mp4")):
            media_type = "video"
        else:
            media_type = "image"

        _register_item(
            ThreadsMediaItem(
                media_type=media_type,
                url=chosen_url,
                media_id=media_id,
            )
        )

    del selector
    gc.collect()
    return ThreadsScrapeResult(
        url=target_url,
        shortcode=target_code,
        op_username=op_username or "threads",
        items=items,
        main_post_count=len(items),
        self_reply_count=0,
    )


# ---------------------------------------------------------------------------
# 第二層：標準頁內嵌 JSON（Schema-Resilient Walker）
# ---------------------------------------------------------------------------
def _pick_best_candidate(candidates: Any) -> tuple[str, int, int] | None:
    """由 image_versions2.candidates 或 video_versions 挑選最高解像度 URL。"""
    if not isinstance(candidates, list) or not candidates:
        return None
    best_url = ""
    best_area = -1
    best_w = 0
    best_h = 0
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        url = cand.get("url")
        if not isinstance(url, str) or not url.startswith("http"):
            continue
        w = int(cand.get("width") or 0)
        h = int(cand.get("height") or 0)
        area = w * h
        if area > best_area or (area == best_area and not best_url):
            best_url = url
            best_area = area
            best_w = w
            best_h = h
    if not best_url:
        return None
    return best_url, best_w, best_h


_STICKER_WALK_SKIP_KEYS = frozenset({
    "user",
    "root_post_author",
    "reply_to_author",
    "profile_pic_url",
    "hd_profile_pic_url_info",
    "hd_profile_pic_versions",
    "quoted_post",
    "reposted_post",
    "quoted_attachment_post",
    "sharing_friction_info",
    "image_versions2",
    "video_versions",
    "carousel_media",
    "giphy_media_info",
})

_STICKER_URL_KEY_PRIORITY = (
    "sticker_url",
    "emoji_url",
    "webp_url",
    "gif_url",
    "animated_url",
    "image_url",
    "url",
)


def _walk_post_sticker_urls(
    obj: Any,
    out: list[ThreadsMediaItem],
    seen_urls: set[str],
    seen_ids: set[str],
    from_self_reply: bool,
    parent_key: str = "",
    seen_objs: set[int] | None = None,
) -> None:
    """遞迴掃描目標貼文內非作者子樹嘅 .webp / .gif / sticker / emoji_url 連結。"""
    if seen_objs is None:
        seen_objs = set()

    if isinstance(obj, list):
        for elem in obj:
            _walk_post_sticker_urls(
                elem, out, seen_urls, seen_ids, from_self_reply, parent_key, seen_objs
            )
        return

    if not isinstance(obj, dict):
        return

    oid = id(obj)
    if oid in seen_objs:
        return
    seen_objs.add(oid)

    def _try_add_url(candidate_url: str, hint_key: str) -> bool:
        if not isinstance(candidate_url, str) or not candidate_url.startswith("http"):
            return False
        if not _is_allowed_media_host(candidate_url) or _is_avatar_or_icon_url(candidate_url):
            return False
        path_lower = (urlparse(candidate_url).path or "").lower()
        key_lower = hint_key.lower()
        pkey_lower = parent_key.lower()
        is_sticker_ext = path_lower.endswith((".webp", ".gif"))
        is_sticker_key = (
            key_lower in ("sticker_url", "emoji_url", "webp_url", "gif_url", "animated_url")
            or ("sticker" in key_lower and not path_lower.endswith(".html"))
            or ("sticker" in pkey_lower and key_lower in ("url", "image_url", "src"))
            or ("media_entit" in pkey_lower and is_sticker_ext)
        )
        if not (is_sticker_ext or is_sticker_key):
            return False

        ukey = _canonical_url_key(candidate_url)
        gid = _extract_giphy_id(candidate_url)
        sid = str(
            obj.get("sticker_id")
            or obj.get("emoji_id")
            or obj.get("id")
            or obj.get("pk")
            or gid
            or ""
        )
        id_key = f"giphy:{gid}" if gid else (f"sticker:{sid}" if sid else "")
        if ukey in seen_urls or (id_key and id_key in seen_ids):
            return False
        seen_urls.add(ukey)
        if id_key:
            seen_ids.add(id_key)

        mtype = "video" if path_lower.endswith((".gif", ".mp4")) else "image"
        out.append(
            ThreadsMediaItem(
                media_type=mtype,
                url=candidate_url,
                width=int(obj.get("width") or 0) if str(obj.get("width") or "").isdigit() else 0,
                height=int(obj.get("height") or 0) if str(obj.get("height") or "").isdigit() else 0,
                media_id=id_key,
                from_self_reply=from_self_reply,
            )
        )
        return True

    # 若同一 dict 同時帶有多個 sticker URL 欄位，依優先次序只取 1 個代表 URL 避免重複
    matched_key: str | None = None
    has_explicit_sticker_key = any(
        k in obj for k in ("sticker_url", "emoji_url", "webp_url", "gif_url", "animated_url")
    )
    if has_explicit_sticker_key:
        for pk in _STICKER_URL_KEY_PRIORITY:
            val = obj.get(pk)
            if isinstance(val, str) and _try_add_url(val, pk):
                matched_key = pk
                break

    for k, v in obj.items():
        if k in _STICKER_WALK_SKIP_KEYS:
            continue
        if matched_key is not None and k in _STICKER_URL_KEY_PRIORITY and isinstance(v, str):
            continue
        if isinstance(v, str):
            _try_add_url(v, k)
        elif isinstance(v, (dict, list)):
            _walk_post_sticker_urls(
                v, out, seen_urls, seen_ids, from_self_reply, k, seen_objs
            )


def _extract_inline_stickers(node: dict[str, Any], from_self_reply: bool) -> list[ThreadsMediaItem]:
    """抽出 text_fragments、media_entities、giphy_media_info 及內嵌 .webp/.gif 貼圖連結。"""
    items: list[ThreadsMediaItem] = []
    seen_urls: set[str] = set()
    seen_ids: set[str] = set()

    giphy_info = node.get("giphy_media_info")
    if isinstance(giphy_info, dict):
        images = giphy_info.get("images")
        if isinstance(images, dict):
            for key in ("original", "fixed_height", "downsized_large", "fixed_width"):
                variant = images.get(key)
                if isinstance(variant, dict):
                    gurl = variant.get("mp4") or variant.get("webp") or variant.get("url")
                    if isinstance(gurl, str) and gurl.startswith("http"):
                        gid = str(giphy_info.get("id") or _extract_giphy_id(gurl) or "")
                        id_key = f"giphy:{gid}" if gid else ""
                        seen_urls.add(_canonical_url_key(gurl))
                        if id_key:
                            seen_ids.add(id_key)
                        items.append(
                            ThreadsMediaItem(
                                media_type=_media_type_for_url(gurl, default="video"),
                                url=gurl,
                                width=int(variant.get("width") or 0),
                                height=int(variant.get("height") or 0),
                                media_id=id_key,
                                from_self_reply=from_self_reply,
                            )
                        )
                        break

    _walk_post_sticker_urls(node, items, seen_urls, seen_ids, from_self_reply)
    return items


def _extract_media_from_node(node: dict[str, Any], from_self_reply: bool) -> list[ThreadsMediaItem]:
    """從單一貼文或 carousel 節點抽出圖片 / 影片 / Inline Sticker 清單。"""
    items: list[ThreadsMediaItem] = []

    carousel = node.get("carousel_media")
    if isinstance(carousel, list) and carousel:
        for child in carousel:
            if isinstance(child, dict):
                items.extend(_extract_single_media_object(child, from_self_reply))
        items.extend(_extract_inline_stickers(node, from_self_reply))
        if items:
            return items

    items.extend(_extract_single_media_object(node, from_self_reply))
    items.extend(_extract_inline_stickers(node, from_self_reply))
    return items


def _extract_single_media_object(
    obj: dict[str, Any], from_self_reply: bool
) -> list[ThreadsMediaItem]:
    """解析單一媒體物件：優先 video_versions，其次 image_versions2。"""
    media_id = str(obj.get("pk") or obj.get("id") or "")

    img_v2 = obj.get("image_versions2")
    img_cand = (
        _pick_best_candidate(img_v2.get("candidates"))
        if isinstance(img_v2, dict)
        else None
    )

    vid_v = obj.get("video_versions")
    vid_cand = _pick_best_candidate(vid_v) if isinstance(vid_v, list) else None

    if vid_cand:
        url, w, h = vid_cand
        return [
            ThreadsMediaItem(
                media_type="video",
                url=url,
                width=w,
                height=h,
                media_id=media_id,
                from_self_reply=from_self_reply,
                preview_url=img_cand[0] if img_cand else None,
            )
        ]

    if img_cand:
        url, w, h = img_cand
        return [
            ThreadsMediaItem(
                media_type="image",
                url=url,
                width=w,
                height=h,
                media_id=media_id,
                from_self_reply=from_self_reply,
            )
        ]

    return []


def _get_post_username(post: dict[str, Any]) -> str:
    user = post.get("user")
    if isinstance(user, dict):
        uname = user.get("username")
        if isinstance(uname, str):
            return uname.strip()
    return ""


def _get_post_caption(post: dict[str, Any]) -> str:
    cap = post.get("caption")
    if isinstance(cap, dict):
        text = cap.get("text")
        if isinstance(text, str):
            return text.strip()
    elif isinstance(cap, str):
        return cap.strip()
    return ""


def _looks_like_post_dict(obj: dict[str, Any]) -> bool:
    """判斷某個 dict 係咪 Threads 貼文物件（Schema-resilient，不寫死巢狀路徑）。"""
    has_identity = any(k in obj for k in ("code", "pk", "id"))
    has_post_signals = any(
        k in obj
        for k in (
            "carousel_media",
            "image_versions2",
            "video_versions",
            "text_post_app_info",
            "giphy_media_info",
            "caption",
            "user",
        )
    )
    return has_identity and has_post_signals


def _walk_collect_posts(
    data: Any,
    collected_posts: list[dict[str, Any]],
    seen_obj_ids: set[int],
) -> None:
    """
    遞迴走訪任意 JSON 結構，優先按 thread_items 順序收集貼文物件，
    同時兼容直接內嵌嘅 post / media 物件，避免依賴脆弱嘅固定巢狀路徑。
    """
    if isinstance(data, list):
        for elem in data:
            _walk_collect_posts(elem, collected_posts, seen_obj_ids)
        return

    if not isinstance(data, dict):
        return

    obj_id = id(data)
    if obj_id in seen_obj_ids:
        return
    seen_obj_ids.add(obj_id)

    thread_items = data.get("thread_items")
    if isinstance(thread_items, list):
        for ti in thread_items:
            if isinstance(ti, dict):
                post = ti.get("post")
                if isinstance(post, dict):
                    collected_posts.append(post)
                elif _looks_like_post_dict(ti):
                    collected_posts.append(ti)
                for k, v in ti.items():
                    if k != "post":
                        _walk_collect_posts(v, collected_posts, seen_obj_ids)

    direct_post = data.get("post")
    if isinstance(direct_post, dict) and _looks_like_post_dict(direct_post):
        collected_posts.append(direct_post)

    if "code" in data and _looks_like_post_dict(data):
        collected_posts.append(data)

    for key, val in data.items():
        if key in ("thread_items", "post"):
            continue
        if isinstance(val, (dict, list)):
            _walk_collect_posts(val, collected_posts, seen_obj_ids)


def extract_media_from_payloads(
    payloads: list[Any],
    target_url: str,
    target_code: str,
    hint_username: str | None = None,
) -> ThreadsScrapeResult:
    """
    從多個解析後嘅 JSON payload 抽出目標貼文（優先鎖定 target_code）與樓主自回串媒體，
    並過濾其他留言者與去重。
    """
    all_posts: list[dict[str, Any]] = []
    seen_obj_ids: set[int] = set()
    for payload in payloads:
        _walk_collect_posts(payload, all_posts, seen_obj_ids)

    unique_posts: list[dict[str, Any]] = []
    seen_post_keys: set[str] = set()
    for post in all_posts:
        pkey = str(post.get("code") or post.get("pk") or post.get("id") or "")
        if not pkey or pkey in seen_post_keys:
            continue
        seen_post_keys.add(pkey)
        unique_posts.append(post)

    # 優先精準鎖定目標 shortcode（兼容回覆貼文，唔會抓錯上級 root post）
    root_post: dict[str, Any] | None = None
    for post in unique_posts:
        if str(post.get("code") or "") == target_code:
            root_post = post
            break
    if root_post is None and unique_posts:
        if hint_username:
            for post in unique_posts:
                if _get_post_username(post).lower() == hint_username.lower():
                    root_post = post
                    break
        if root_post is None:
            root_post = unique_posts[0]

    op_username = (
        _get_post_username(root_post) if root_post else ""
    ) or (hint_username or "")
    caption = _get_post_caption(root_post) if root_post else ""

    items: list[ThreadsMediaItem] = []
    seen_media_keys: set[str] = set()
    main_post_count = 0
    self_reply_count = 0

    def _add_items(extracted: list[ThreadsMediaItem], is_reply: bool) -> None:
        nonlocal main_post_count, self_reply_count
        for item in extracted:
            url_key = _canonical_url_key(item.url)
            id_key = f"{item.media_type}:{item.media_id}" if item.media_id else ""
            if url_key in seen_media_keys or (id_key and id_key in seen_media_keys):
                continue
            seen_media_keys.add(url_key)
            if id_key:
                seen_media_keys.add(id_key)
            items.append(item)
            if is_reply:
                self_reply_count += 1
            else:
                main_post_count += 1

    # 1) 目標貼文 / 回覆媒體
    root_key = ""
    if root_post is not None:
        root_key = str(root_post.get("code") or root_post.get("pk") or root_post.get("id") or "")
        _add_items(_extract_media_from_node(root_post, from_self_reply=False), is_reply=False)

    # 2) 同作者自回串媒體（嚴格比對 user.username == op_username，忽略其他用戶）
    if op_username:
        op_lower = op_username.lower()
        for post in unique_posts:
            pkey = str(post.get("code") or post.get("pk") or post.get("id") or "")
            if pkey and pkey == root_key:
                continue
            post_user = _get_post_username(post)
            if not post_user or post_user.lower() != op_lower:
                continue
            _add_items(_extract_media_from_node(post, from_self_reply=True), is_reply=True)

    return ThreadsScrapeResult(
        url=target_url,
        shortcode=target_code,
        op_username=op_username or "threads",
        caption=caption,
        items=items,
        main_post_count=main_post_count,
        self_reply_count=self_reply_count,
    )


def parse_threads_html(
    html_text: str,
    target_url: str,
    target_code: str,
    hint_username: str | None = None,
) -> ThreadsScrapeResult:
    """從標準 Threads HTML 抽出所有 <script type='application/json'> 並解析媒體。"""
    raw_scripts: list[str] = []
    try:
        from parsel import Selector  # 懶載入

        selector = Selector(text=html_text)
        raw_scripts = selector.css('script[type="application/json"]::text').getall()
        del selector
    except ImportError:
        raw_scripts = JSON_SCRIPT_RE.findall(html_text)

    if not raw_scripts:
        raw_scripts = JSON_SCRIPT_RE.findall(html_text)

    payloads: list[Any] = []
    for raw in raw_scripts:
        raw_stripped = raw.strip()
        if not raw_stripped:
            continue
        if not (
            "image_versions2" in raw_stripped
            or "video_versions" in raw_stripped
            or "thread_items" in raw_stripped
            or "RelayPrefetchedStreamCache" in raw_stripped
            or "inline_sticker" in raw_stripped
            or "giphy_media_info" in raw_stripped
            or "media_entities" in raw_stripped
            or "emoji_url" in raw_stripped
            or "sticker_url" in raw_stripped
            or ".webp" in raw_stripped
            or ".gif" in raw_stripped
            or (target_code and target_code in raw_stripped)
        ):
            continue
        try:
            payloads.append(json.loads(raw_stripped))
        except json.JSONDecodeError:
            continue

    result = extract_media_from_payloads(
        payloads,
        target_url=target_url,
        target_code=target_code,
        hint_username=hint_username,
    )
    del raw_scripts, payloads
    gc.collect()
    return result


# ---------------------------------------------------------------------------
# 第三層：Login Wall 偵測、三層編排與 Debug Log
# ---------------------------------------------------------------------------
def _looks_like_login_wall(html_text: str, final_url: str) -> bool:
    lower_url = (final_url or "").lower()
    if "/login" in lower_url or "accounts/login" in lower_url:
        return True
    sample = (html_text or "")[:60000].lower()
    login_markers = (
        '"is_private":true',
        '"login_required":true',
        "log in to threads",
        "登入 threads",
        "此帳號為私密帳號",
        "this account is private",
    )
    return any(marker in sample for marker in login_markers)


def _looks_like_not_found(html_text: str, status_code: int) -> bool:
    if status_code == 404:
        return True
    sample = (html_text or "")[:60000].lower()
    return "page isn't available" in sample or "無法顯示此頁面" in sample


def scrape_threads_post(url: str, timeout: float = 20.0) -> ThreadsScrapeResult:
    """
    三層備援抓取公開 Threads 帖文媒體（同步函數，建議於 asyncio.to_thread 中執行）：
      1. 網址標準化：支援 /share/、/t/、清除 ?query parameters
      2. 第一層：/embed 公開嵌入頁（最抗封鎖）
      3. 第二層：標準頁內嵌 JSON（threads.com 失敗或無結果時補試 threads.net）
      4. 第三層：記錄詳細 Debug Log（HTTP status、最終 URL、HTML 長度、login wall）
    """
    attempts_log: list[dict[str, Any]] = []
    hosts_to_resolve = ["www.threads.com", "www.threads.net"]
    input_host = urlparse(url).hostname
    if input_host:
        hosts_to_resolve.append(input_host)

    with _create_session(resolve_hosts=hosts_to_resolve) as session:
        clean_url, hint_username, target_code = resolve_threads_url(
            url, session, timeout=timeout
        )

        # ---- 第一層：/embed 公開嵌入頁 ----
        if hint_username and target_code:
            embed_candidates = [
                f"https://www.threads.com/@{hint_username}/post/{target_code}/embed",
                f"https://www.threads.net/@{hint_username}/post/{target_code}/embed",
            ]
            for idx, embed_url in enumerate(embed_candidates):
                try:
                    resp = _get_with_retry(
                        session,
                        embed_url,
                        headers=BROWSER_HEADERS,
                        timeout=timeout,
                        allow_redirects=True,
                    )
                    status_code = int(getattr(resp, "status_code", 0) or 0)
                    final_url = str(getattr(resp, "url", embed_url) or embed_url)
                    html_text = resp.text or ""
                    login_wall = _looks_like_login_wall(html_text, final_url)
                    not_found = _looks_like_not_found(html_text, status_code)

                    if status_code < 400 and html_text:
                        embed_res = parse_threads_embed_html(
                            html_text,
                            target_url=clean_url,
                            target_code=target_code,
                            hint_username=hint_username,
                        )
                        attempts_log.append({
                            "layer": f"embed[{idx}]",
                            "url": embed_url,
                            "status": status_code,
                            "final_url": final_url,
                            "html_len": len(html_text),
                            "login_wall": login_wall,
                            "not_found": not_found,
                            "items": len(embed_res.items),
                            "error": None,
                        })
                        if embed_res.items:
                            logger.info(
                                "Threads 第一層 (/embed) 成功：%s → %d 個媒體（HTML=%d）",
                                embed_url,
                                len(embed_res.items),
                                len(html_text),
                            )
                            del html_text, resp
                            gc.collect()
                            return embed_res
                        del html_text, resp
                        gc.collect()
                        # 若 threads.com/embed 200 OK 但 0 個媒體，直接進入第二層 JSON
                        break

                    attempts_log.append({
                        "layer": f"embed[{idx}]",
                        "url": embed_url,
                        "status": status_code,
                        "final_url": final_url,
                        "html_len": len(html_text),
                        "login_wall": login_wall,
                        "not_found": not_found,
                        "items": 0,
                        "error": f"HTTP {status_code}",
                    })
                    del html_text, resp
                    gc.collect()
                except Exception as e:
                    attempts_log.append({
                        "layer": f"embed[{idx}]",
                        "url": embed_url,
                        "status": 0,
                        "final_url": embed_url,
                        "html_len": 0,
                        "login_wall": False,
                        "not_found": False,
                        "items": 0,
                        "error": str(e),
                    })

        # ---- 第二層：標準頁內嵌 JSON（threads.com 失敗或無結果時補試 threads.net） ----
        std_candidates = [clean_url]
        if "://www.threads.com/" in clean_url:
            std_candidates.append(clean_url.replace("://www.threads.com/", "://www.threads.net/", 1))
        elif "://www.threads.net/" in clean_url:
            std_candidates.append(clean_url.replace("://www.threads.net/", "://www.threads.com/", 1))

        last_result: ThreadsScrapeResult | None = None
        for idx, std_url in enumerate(std_candidates):
            try:
                resp = _get_with_retry(
                    session,
                    std_url,
                    headers=BROWSER_HEADERS,
                    timeout=timeout,
                    allow_redirects=True,
                )
                status_code = int(getattr(resp, "status_code", 0) or 0)
                final_url = str(getattr(resp, "url", std_url) or std_url)
                html_text = resp.text or ""
                login_wall = _looks_like_login_wall(html_text, final_url)
                not_found = _looks_like_not_found(html_text, status_code)

                if status_code >= 400:
                    attempts_log.append({
                        "layer": f"standard[{idx}]",
                        "url": std_url,
                        "status": status_code,
                        "final_url": final_url,
                        "html_len": len(html_text),
                        "login_wall": login_wall,
                        "not_found": not_found,
                        "items": 0,
                        "error": f"HTTP {status_code}",
                    })
                    del html_text, resp
                    gc.collect()
                    continue

                redirected_parsed = parse_threads_url(final_url)
                eff_user = hint_username
                eff_code = target_code
                if redirected_parsed:
                    r_user, r_code = redirected_parsed
                    eff_user = r_user or eff_user
                    eff_code = r_code or eff_code

                std_res = parse_threads_html(
                    html_text,
                    target_url=clean_url,
                    target_code=eff_code,
                    hint_username=eff_user,
                )
                attempts_log.append({
                    "layer": f"standard[{idx}]",
                    "url": std_url,
                    "status": status_code,
                    "final_url": final_url,
                    "html_len": len(html_text),
                    "login_wall": login_wall,
                    "not_found": not_found,
                    "items": len(std_res.items),
                    "error": None,
                })
                last_result = std_res
                del html_text, resp
                gc.collect()

                if std_res.items:
                    logger.info(
                        "Threads 第二層 (標準頁 JSON) 成功：%s → %d 個媒體",
                        std_url,
                        len(std_res.items),
                    )
                    return std_res
            except Exception as e:
                attempts_log.append({
                    "layer": f"standard[{idx}]",
                    "url": std_url,
                    "status": 0,
                    "final_url": std_url,
                    "html_len": 0,
                    "login_wall": False,
                    "not_found": False,
                    "items": 0,
                    "error": str(e),
                })

    # ---- 第三層：兩層均無媒體 → 印出詳細 Debug Log 並分類回應 ----
    logger.warning(
        "Threads 兩層抓取均未找到媒體 | input=%s | clean=%s | attempts=%s",
        url,
        clean_url,
        json.dumps(attempts_log, ensure_ascii=False),
    )

    if any(a["status"] in (401, 403) or a["login_wall"] for a in attempts_log):
        raise ThreadsAccessError(
            "🔒 呢條 Threads 帖文觸發咗登入牆或屬於私人帳號。\n"
            "Bot 免登入只能讀取**公開**嘅 Threads 帖文。"
        )
    if any(a["not_found"] for a in attempts_log):
        raise ThreadsNotFoundError("❌ 搵唔到呢條 Threads 帖文（404），帖文可能已被刪除或設為不公開。")
    if attempts_log and all(a["status"] == 0 or a["status"] >= 500 for a in attempts_log):
        raise ThreadsScraperError("⚠️ 未能連線到 Threads 伺服器，請稍後再試。")

    if last_result is not None:
        return last_result

    return ThreadsScrapeResult(
        url=clean_url,
        shortcode=target_code,
        op_username=hint_username or "threads",
    )


def _download_with_httpx(url: str, dst: Path, timeout: float) -> Path:
    """用 httpx（系統 DNS）作後備串流下載單個媒體。"""
    import httpx  # 懶載入

    headers = {
        **MEDIA_DOWNLOAD_HEADERS,
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }
    total = 0
    with httpx.Client(follow_redirects=True, timeout=timeout) as client:
        with client.stream("GET", url, headers=headers) as resp:
            if resp.status_code >= 400:
                raise ThreadsScraperError(f"下載媒體失敗（HTTP {resp.status_code}）")
            ctype = (resp.headers.get("content-type") or "").lower()
            if ctype.startswith("text/html"):
                raise ThreadsScraperError("媒體連結回傳 HTML 網頁而非圖片/影片")
            with dst.open("wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise ThreadsScraperError("媒體檔案超過 30MB 上限，已略過")
                    fh.write(chunk)
    return dst


def download_media_to_path(url: str, dst: Path, timeout: float = 30.0) -> Path:
    """串流下載單個 Threads 圖片 / 影片 / GIF 到磁碟（64KB chunk，限制最大 30MB）。"""
    host = urlparse(url).hostname
    resolve_hosts = [host] if host else None
    try:
        last_exc: Exception | None = None
        with _create_session(resolve_hosts=resolve_hosts) as session:
            for attempt in range(1, 3):
                total = 0
                try:
                    with session.get(
                        url,
                        headers=MEDIA_DOWNLOAD_HEADERS,
                        timeout=timeout,
                        stream=True,
                    ) as resp:
                        if resp.status_code >= 400:
                            raise ThreadsScraperError(f"下載媒體失敗（HTTP {resp.status_code}）")
                        ctype = (resp.headers.get("content-type") or "").lower()
                        if ctype.startswith("text/html"):
                            raise ThreadsScraperError("媒體連結回傳 HTML 網頁而非圖片/影片")
                        with dst.open("wb") as fh:
                            for chunk in resp.iter_content(chunk_size=65536):
                                if not chunk:
                                    continue
                                total += len(chunk)
                                if total > MAX_DOWNLOAD_BYTES:
                                    raise ThreadsScraperError("媒體檔案超過 30MB 上限，已略過")
                                fh.write(chunk)
                    return dst
                except ThreadsScraperError:
                    dst.unlink(missing_ok=True)
                    raise
                except Exception as e:
                    last_exc = e
                    dst.unlink(missing_ok=True)
                    if attempt < 2:
                        time.sleep(0.5)

        logger.debug("curl_cffi 下載媒體失敗，改用 httpx 後備下載：%s (%s)", url, last_exc)
        return _download_with_httpx(url, dst, timeout)
    except ThreadsScraperError:
        dst.unlink(missing_ok=True)
        raise
    except Exception as e:
        dst.unlink(missing_ok=True)
        raise ThreadsScraperError(f"下載媒體出錯：{e}") from e
    finally:
        gc.collect()
