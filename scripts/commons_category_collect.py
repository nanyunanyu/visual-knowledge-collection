import html
import json
import re
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import Request, urlopen


API = "https://commons.wikimedia.org/w/api.php"
USER_AGENT = "VisualKnowledgeCollector/0.1 (educational visual-knowledge dataset; category collection)"
PAGE_SIZE = 50
SLICE_DOWNLOADS = 8
SLICE_ATTEMPTS = 16
SLICE_SECONDS = 240
DOWNLOAD_TIMEOUT = 12
DOWNLOAD_ATTEMPTS = 2
MAX_IMAGE_BYTES = 8 * 1024 * 1024
PREFERRED_WIDTH = 2048
SIZE_USE_SCALED = 2 * 1024 * 1024
ALLOWED = {"image/jpeg": "JPEG", "image/png": "PNG"}


def _wiki_path(title: str) -> str:
    encoded = quote(title.replace(" ", "_"), safe="")
    for src, dst in (
        ("%3B", ";"), ("%40", "@"), ("%24", "$"), ("%21", "!"),
        ("%2A", "*"), ("%28", "("), ("%29", ")"), ("%2C", ","),
        ("%2F", "/"), ("%7E", "~"), ("%3A", ":"),
    ):
        encoded = encoded.replace(src, dst)
    return encoded


def _plain(value: str) -> str:
    text = re.sub(r"<[^>]+>", " ", value or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _meta(info: dict, name: str) -> str:
    raw = ((info.get("extmetadata") or {}).get(name) or {}).get("value") or ""
    return _plain(raw)[:500]


def _category_title(entry_url: str) -> str:
    path = unquote(urlsplit(entry_url).path)
    marker = "/wiki/"
    if marker not in path:
        raise RuntimeError("入口不是维基页面: %s" % entry_url)
    title = path.split(marker, 1)[1].replace("_", " ")
    if not title.startswith("Category:"):
        raise RuntimeError("入口不是分类页: %s" % entry_url)
    return title


def _parse_cursor(cursor: str) -> tuple[str, int]:
    if not cursor or not cursor.startswith("cm:"):
        return "", 0
    token, _, index = cursor[3:].rpartition("|")
    if not index.isdigit():
        return cursor[3:], 0
    return token, int(index)


def _cursor(token: str, offset: int) -> str:
    return "cm:%s|%d" % (token, offset)


def _page_url(entry_url: str, token: str) -> str:
    base = entry_url.split("?", 1)[0]
    if not token:
        return base
    return base + "?cmcontinue=" + quote(token, safe="")


def _get(params: dict, *, allow_browser: bool = True) -> dict:
    url = API + "?" + urlencode(params)
    last = None
    for attempt in range(4):
        try:
            request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            with urlopen(request, timeout=20) as response:
                if response.status >= 500:
                    raise RuntimeError("HTTP %s" % response.status)
                payload = json.loads(response.read().decode("utf-8"))
            error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(error, dict):
                if error.get("code") in {"maxlag", "ratelimited"}:
                    raise TimeoutError(error.get("info") or error.get("code"))
                raise RuntimeError("分类接口返回错误: %s" % (error.get("info") or error.get("code") or "unknown"))
            return payload
        except Exception as exc:
            last = exc
            if isinstance(exc, RuntimeError) and str(exc).startswith("分类接口返回错误"):
                raise
            if attempt < 3:
                time.sleep(1.0 * (attempt + 1))
                continue
            break
    if allow_browser:
        return _get_browser(url, last)
    raise RuntimeError("分类接口请求失败: %s" % last)


def _get_browser(url: str, reason: Exception) -> dict:
    from playwright.sync_api import sync_playwright

    last = reason
    for attempt in range(2):
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch()
                page = browser.new_page(extra_http_headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=25000)
                    if response is None or response.status >= 500:
                        raise RuntimeError("HTTP %s" % (response.status if response else "none"))
                    payload = json.loads(response.text())
                finally:
                    browser.close()
            error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(error, dict):
                raise RuntimeError("分类接口返回错误: %s" % (error.get("info") or error.get("code") or "unknown"))
            return payload
        except Exception as exc:
            last = exc
            if isinstance(exc, RuntimeError) and str(exc).startswith("分类接口返回错误"):
                raise
            if attempt == 0:
                time.sleep(1.0)
                continue
            break
    raise RuntimeError("分类接口请求失败: %s" % last)


def _candidate_urls(info: dict) -> list[str]:
    original = str(info.get("url") or "").split("?", 1)[0]
    thumb = str(info.get("thumburl") or "").split("?", 1)[0]
    size = int(info.get("size") or 0)
    width = int(info.get("width") or 0)
    urls = []
    use_scaled = bool(thumb.startswith("https://upload.wikimedia.org/") and (
        size >= SIZE_USE_SCALED or width >= PREFERRED_WIDTH
    ))
    if use_scaled:
        urls.append(thumb)
    if original.startswith("https://upload.wikimedia.org/"):
        urls.append(original)
    if thumb.startswith("https://upload.wikimedia.org/") and thumb not in urls:
        urls.append(thumb)
    seen = set()
    ordered = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            ordered.append(url)
    return ordered


def _save_image(url: str, dest: Path) -> bool:
    clean = url.split("?", 1)[0]
    for attempt in range(DOWNLOAD_ATTEMPTS):
        try:
            request = Request(clean, headers={
                "User-Agent": USER_AGENT,
                "Accept": "image/jpeg,image/png,*/*",
                "Referer": "https://commons.wikimedia.org/",
            })
            with urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
                if response.status >= 400:
                    raise RuntimeError("HTTP %s" % response.status)
                payload = response.read(MAX_IMAGE_BYTES + 1)
            if len(payload) > MAX_IMAGE_BYTES or len(payload) < 32:
                return False
            if not (payload[:3] == b"\xff\xd8\xff" or payload.startswith(b"\x89PNG\r\n\x1a\n")):
                return False
            dest.write_bytes(payload)
            return True
        except Exception:
            if attempt + 1 < DOWNLOAD_ATTEMPTS:
                time.sleep(0.4 * (attempt + 1))
                continue
            return False
    return False


def collect(ctx):
    entry = ctx["entry_url"]
    category = _category_title(entry)
    token, offset = _parse_cursor(str(ctx.get("cursor") or ""))
    max_pages = int(ctx.get("max_pages") or 0)
    max_items = int(ctx.get("max_items") or 0)
    artifacts = Path(ctx.get("artifacts_dir") or ".")
    artifacts.mkdir(parents=True, exist_ok=True)
    page_count = 0
    item_count = 0
    attempts = 0
    deadline = time.monotonic() + SLICE_SECONDS
    batch_cap = max_items if max_items else SLICE_DOWNLOADS

    def _time_up() -> bool:
        return time.monotonic() >= deadline

    while True:
        if max_pages and page_count >= max_pages:
            yield {"event": "done", "next_cursor": _cursor(token, offset), "exhausted": False}
            return
        if item_count >= batch_cap or attempts >= SLICE_ATTEMPTS or _time_up():
            yield {"event": "done", "next_cursor": _cursor(token, offset), "exhausted": False}
            return
        if page_count:
            time.sleep(0.25)
        remaining = deadline - time.monotonic()
        data = _get({
            "action": "query",
            "format": "json",
            "formatversion": "2",
            "generator": "categorymembers",
            "gcmtitle": category,
            "gcmtype": "file",
            "gcmlimit": str(PAGE_SIZE),
            "prop": "imageinfo",
            "iiprop": "url|size|mime|extmetadata",
            "iiurlwidth": str(PREFERRED_WIDTH),
            "iiextmetadatafilter": "LicenseShortName|Artist|ImageDescription",
            "maxlag": "5",
        } | ({"gcmcontinue": token} if token else {}), allow_browser=remaining > 50)
        page_count += 1
        members = list((data.get("query") or {}).get("pages") or [])
        next_token = str((data.get("continue") or {}).get("gcmcontinue") or "")
        yield {"event": "page", "url": _page_url(entry, token), "cursor": _cursor(token, offset)}
        if offset > len(members):
            offset = 0
        for index in range(offset, len(members)):
            if item_count >= batch_cap or attempts >= SLICE_ATTEMPTS or _time_up():
                yield {"event": "done", "next_cursor": _cursor(token, index), "exhausted": False}
                return
            member = members[index]
            infos = member.get("imageinfo") or []
            info = infos[0] if infos else {}
            mime = str(info.get("mime") or "").lower()
            candidates = _candidate_urls(info)
            if mime not in ALLOWED or not candidates:
                continue
            title = str(member.get("title") or "")
            file_page = "https://commons.wikimedia.org/wiki/" + _wiki_path(title)
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", _wiki_path(title)).strip("._")[:80] or "image"
            local_name = "commons_%d_%s" % (item_count, safe_name)
            if not local_name.lower().endswith((".jpg", ".jpeg", ".png")):
                local_name += ".jpg" if mime == "image/jpeg" else ".png"
            dest = artifacts / local_name
            saved_url = ""
            attempts += 1
            for image_url in candidates:
                if _save_image(image_url, dest):
                    saved_url = image_url
                    break
            if not saved_url:
                continue
            item_count += 1
            yield {
                "event": "item",
                "image_url": saved_url,
                "local_file": local_name,
                "page_url": file_page,
                "stable_id": _wiki_path(title),
                "title": title.replace("File:", "", 1).replace("_", " "),
                "description": _meta(info, "ImageDescription"),
                "license": _meta(info, "LicenseShortName"),
                "attribution": _meta(info, "Artist"),
                "request_headers": {"Referer": file_page},
            }
            if item_count >= batch_cap or attempts >= SLICE_ATTEMPTS or _time_up():
                yield {"event": "done", "next_cursor": _cursor(token, index + 1), "exhausted": False}
                return
        offset = 0
        if not next_token:
            yield {"event": "done", "next_cursor": "", "exhausted": True}
            return
        if next_token == token:
            raise RuntimeError("分类接口返回了没有前进的续页标记")
        token = next_token
