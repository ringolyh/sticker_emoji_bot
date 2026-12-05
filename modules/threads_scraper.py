"""
modules/threads_scraper.py — Threads 公開帖文媒體擷取模組（免登入）。

特點：
  • 使用 curl_cffi (impersonate="chrome") 模擬瀏覽器 TLS 指紋，無需 Playwright / Chromium
  • 支援 threads.com / threads.net 各類連結（含 ?xmt=... 與手機分享連結）
  • 解析頁面內嵌 <script type="application/json"> / RelayPrefetchedStreamCache
  • Schema-Resilient 遞迴 JSON Walker：自動擷取 carousel_media / image_versions2 / video_versions，
    永遠挑選最高解像度版本
  • 支援樓主自回串（OP Self-Reply Chain）：只收集同原帖樓主 username 相同嘅回覆媒體，
    自動略過其他留言者並去重
"""

from __future__ import annotations

import gc
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger("sticker_bot.threads_scraper")

# 支援：
#   https://www.threads.net/@username/post/CODE?xmt=...
#   https://www.threads.com/@username/post/CODE
#   https://threads.net/t/CODE
#   https://threads.com/t/CODE?xmt=...
THREADS_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?threads\.(?:net|com)/"
    r"(?:@(?P<username>[A-Za-z0-9._]+)/post/(?P<code>[A-Za-z0-9_-]+)"
    r"|t/(?P<short_code>[A-Za-z0-9_-]+))"
    r"(?:[/?#][^\s]*)?",
    re.IGNORECASE,
)

JSON_SCRIPT_RE = re.compile(
    r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)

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
# URL 解析工具
# ---------------------------------------------------------------------------
def extract_threads_url(text: str) -> str | None:
    """由訊息文字中抽出第一條 Threads 帖文連結。"""
    match = THREADS_URL_RE.search(text or "")
    if not match:
        return None
    # 去掉結尾常見標點符號
    return match.group(0).rstrip(".,)!?\"'」）】》")


def parse_threads_url(url: str) -> tuple[str | None, str] | None:
    """解析 Threads 連結，回傳 (username_or_None, shortcode)。"""
    match = THREADS_URL_RE.search(url or "")
    if not match:
        return None
    username = match.group("username")
    code = match.group("code") or match.group("short_code")
    if not code:
        return None
    return (username, code)


def _canonical_url_key(url: str) -> str:
    """移除容易過期嘅 query signature，產生穩定去重 key。"""
    parsed = urlparse(url)
    return f"{parsed.netloc}{parsed.path}"


# ---------------------------------------------------------------------------
# 媒體候選選擇與 Schema-Resilient JSON Walker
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


def _extract_media_from_node(node: dict[str, Any], from_self_reply: bool) -> list[ThreadsMediaItem]:
    """從單一貼文或 carousel 節點抽出圖片 / 影片清單。"""
    items: list[ThreadsMediaItem] = []

    carousel = node.get("carousel_media")
    if isinstance(carousel, list) and carousel:
        for child in carousel:
            if isinstance(child, dict):
                items.extend(_extract_single_media_object(child, from_self_reply))
        if items:
            return items

    items.extend(_extract_single_media_object(node, from_self_reply))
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
        for k in ("carousel_media", "image_versions2", "video_versions", "caption", "user")
    )
    return has_identity and has_post_signals


def _walk_collect_posts(
    data: Any,
    collected_posts: list[dict[str, Any]],
    seen_obj_ids: set[int],
) -> None:
    """
    遞迴走訪任意 JSON 結構，優先按 thread_items 順序收集貼文物件，
    同時兼容直接內嵌嘅 post 物件，避免依賴脆弱嘅固定巢狀路徑。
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

    # 若有 thread_items，按順序先收集入面嘅 post
    thread_items = data.get("thread_items")
    if isinstance(thread_items, list):
        for ti in thread_items:
            if isinstance(ti, dict):
                post = ti.get("post")
                if isinstance(post, dict):
                    collected_posts.append(post)
                elif _looks_like_post_dict(ti):
                    collected_posts.append(ti)
                # 仍然遞迴檢查其他子欄位（例如 reply_threads）
                for k, v in ti.items():
                    if k != "post":
                        _walk_collect_posts(v, collected_posts, seen_obj_ids)

    # 亦處理直接包住 "post" 嘅節點（例如 quoted / root node）
    direct_post = data.get("post")
    if isinstance(direct_post, dict) and _looks_like_post_dict(direct_post):
        collected_posts.append(direct_post)

    # 若節點本身就係 post（帶 code 與 media/user）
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
    從多個解析後嘅 JSON payload 抽出主帖與樓主自回串媒體，並過濾其他留言者與去重。
    """
    all_posts: list[dict[str, Any]] = []
    seen_obj_ids: set[int] = set()
    for payload in payloads:
        _walk_collect_posts(payload, all_posts, seen_obj_ids)

    # 按 post pk / code 去重並保持原有出現次序
    unique_posts: list[dict[str, Any]] = []
    seen_post_keys: set[str] = set()
    for post in all_posts:
        pkey = str(post.get("code") or post.get("pk") or post.get("id") or "")
        if not pkey:
            continue
        if pkey in seen_post_keys:
            continue
        seen_post_keys.add(pkey)
        unique_posts.append(post)

    # 搵出主帖（優先符合 URL shortcode）
    root_post: dict[str, Any] | None = None
    for post in unique_posts:
        if str(post.get("code") or "") == target_code:
            root_post = post
            break
    if root_post is None and unique_posts:
        # 後備：若 shortcode 經過轉址改變，取第一個符合 hint_username 或首帖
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

    # 1) 先收主帖媒體
    root_key = ""
    if root_post is not None:
        root_key = str(root_post.get("code") or root_post.get("pk") or root_post.get("id") or "")
        _add_items(_extract_media_from_node(root_post, from_self_reply=False), is_reply=False)

    # 2) 再收樓主自回串媒體（嚴格比對 user.username == op_username，忽略其他留言者）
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
    """從 Threads HTML 抽出所有 <script type='application/json'> 並解析媒體。"""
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
        if not raw_stripped or (
            "image_versions2" not in raw_stripped
            and "video_versions" not in raw_stripped
            and "thread_items" not in raw_stripped
            and "RelayPrefetchedStreamCache" not in raw_stripped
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
# 網絡擷取與串流下載（curl_cffi 懶載入）
# ---------------------------------------------------------------------------
def _looks_like_login_wall(html_text: str, final_url: str) -> bool:
    lower_url = (final_url or "").lower()
    if "/login" in lower_url or "accounts/login" in lower_url:
        return True
    sample = html_text[:60000].lower()
    login_markers = (
        '"is_private":true',
        '"login_required":true',
        "log in to threads",
        "登入 threads",
        "此帳號為私密帳號",
        "this account is private",
    )
    return any(marker in sample for marker in login_markers)


def scrape_threads_post(url: str, timeout: float = 20.0) -> ThreadsScrapeResult:
    """
    擷取公開 Threads 帖文媒體（同步函數，建議於 asyncio.to_thread 中執行）。
    遇到登入牆 / 私人帳號 / 404 會拋出帶清晰中文訊息嘅例外。
    """
    parsed = parse_threads_url(url)
    if not parsed:
        raise ThreadsScraperError("連結格式唔正確，請貼上完整嘅 Threads 帖文連結。")
    hint_username, target_code = parsed

    from curl_cffi import requests as cffi_requests  # 懶載入

    try:
        resp = cffi_requests.get(
            url,
            impersonate="chrome",
            headers=BROWSER_HEADERS,
            timeout=timeout,
            allow_redirects=True,
        )
    except Exception as e:
        logger.warning("擷取 Threads 頁面失敗：%s", e)
        raise ThreadsScraperError(f"未能連線到 Threads，請稍後再試（{e}）。") from e

    final_url = str(getattr(resp, "url", url) or url)
    status_code = int(getattr(resp, "status_code", 0) or 0)
    html_text = resp.text or ""

    if status_code == 404:
        raise ThreadsNotFoundError("❌ 搵唔到呢條 Threads 帖文（404），帖文可能已被刪除或連結有誤。")
    if status_code in (401, 403):
        raise ThreadsAccessError(
            "🔒 Threads 拒絕存取或要求登入。請確認帖文係**公開**（唔係私人帳號），而且免登入可以睇到。"
        )
    if status_code >= 400:
        raise ThreadsScraperError(f"⚠️ Threads 伺服器回傳錯誤（HTTP {status_code}），請稍後再試。")

    # 若轉址後有更完整嘅 @username/post/CODE，更新解析結果
    redirected_parsed = parse_threads_url(final_url)
    if redirected_parsed:
        r_user, r_code = redirected_parsed
        hint_username = r_user or hint_username
        target_code = r_code or target_code

    result = parse_threads_html(
        html_text,
        target_url=final_url,
        target_code=target_code,
        hint_username=hint_username,
    )

    if not result.items:
        if _looks_like_login_wall(html_text, final_url):
            raise ThreadsAccessError(
                "🔒 呢條 Threads 帖文觸發咗登入牆或屬於私人帳號。\n"
                "Bot 免登入只能讀取**公開**嘅 Threads 帖文。"
            )
        if "page isn't available" in html_text.lower() or "無法顯示此頁面" in html_text:
            raise ThreadsNotFoundError("❌ 搵唔到呢條 Threads 帖文，可能已被刪除或設為不公開。")

    del html_text, resp
    gc.collect()
    return result


def download_media_to_path(url: str, dst: Path, timeout: float = 30.0) -> Path:
    """串流下載單個 Threads 圖片 / 影片到磁碟（64KB chunk，限制最大 30MB）。"""
    from curl_cffi import requests as cffi_requests  # 懶載入

    total = 0
    try:
        with cffi_requests.get(
            url,
            impersonate="chrome",
            headers={
                "Accept": "*/*",
                "Referer": "https://www.threads.net/",
            },
            timeout=timeout,
            stream=True,
        ) as resp:
            if resp.status_code >= 400:
                raise ThreadsScraperError(f"下載媒體失敗（HTTP {resp.status_code}）")
            with dst.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise ThreadsScraperError("媒體檔案超過 30MB 上限，已略過")
                    fh.write(chunk)
    except ThreadsScraperError:
        dst.unlink(missing_ok=True)
        raise
    except Exception as e:
        dst.unlink(missing_ok=True)
        raise ThreadsScraperError(f"下載媒體出錯：{e}") from e
    finally:
        gc.collect()

    return dst
