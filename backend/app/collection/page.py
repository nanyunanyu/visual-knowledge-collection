from __future__ import annotations

import json
import re
from typing import Any
from pathlib import Path, PurePosixPath
from urllib.error import URLError
from urllib.parse import parse_qsl, urljoin, urlparse, urlunparse
from PIL import Image
from .. import constants
from .. import config as config_store
from ..infrastructure import agent, fetch

_CHROME_TOKENS = {"logo", "icon", "favicon", "sprite", "banner"}

_UNRESOLVED_TOKEN = re.compile(
    r"(?:^|[^a-z0-9])(?:thumb(?:nail)?s?|icon|logo|favicon|sprite|banner)(?:[^a-z0-9]|$)", re.I)

_SIZE_SUFFIX = re.compile(r"-(?:\d+x\d+|cu_e\d+)$", re.I)

def _image_extension(path: str) -> str:
    return PurePosixPath(path).suffix.lower()

def _allowed_image_path(path: str) -> bool:
    return _image_extension(path) in constants.ALLOWED_IMAGES

def _best_srcset(values: list[str]) -> tuple[str, int] | None:
    """Keep the largest width, or the largest pixel density when no width is given."""
    widths: list[tuple[float, str]] = []
    densities: list[tuple[float, str]] = []
    for value in values:
        for item in value.split(","):
            bits = item.strip().split()
            if len(bits) < 2 or not bits[0]:
                continue
            descriptor = bits[1].lower()
            if descriptor.endswith("w") and descriptor[:-1].replace(".", "", 1).isdigit():
                widths.append((float(descriptor[:-1]), bits[0]))
            elif descriptor.endswith("x"):
                try:
                    densities.append((float(descriptor[:-1]), bits[0]))
                except ValueError:
                    continue
    if widths:
        score, url = max(widths)
        return url, int(score)
    if densities:
        _, url = max(densities)
        return url, 0
    return None

def _restore_thumbnail_url(url: str) -> str:
    parts = urlparse(url)
    path = re.sub(r"/thumbs/thumbs_", "/", parts.path, flags=re.I)
    name = PurePosixPath(path).name
    stem, dot, ext = name.rpartition(".")
    if dot and _allowed_image_path(path) and stem:
        stem = _SIZE_SUFFIX.sub("", stem)
        if stem:
            path = str(PurePosixPath(path).with_name(f"{stem}.{ext}"))
    if path == parts.path:
        return url
    return urlunparse(parts._replace(path=path))

def _chrome_path(url: str) -> bool:
    tokens = [token for token in re.split(r"[^a-z0-9]+", urlparse(url).path.lower()) if token]
    return any(token in _CHROME_TOKENS for token in tokens)

def _path_unresolved(url: str) -> bool:
    path = urlparse(url).path
    stem = PurePosixPath(path).stem
    return bool(_UNRESOLVED_TOKEN.search(path) or _SIZE_SUFFIX.search(stem))

def _empty_image_select() -> dict[str, list[str]]:
    return {"drop_fragments": [], "strip_suffixes": []}

def _strip_suffix(url: str, suffix: str) -> str:
    parts = urlparse(url)
    name = PurePosixPath(parts.path).name
    stem, dot, ext = name.rpartition(".")
    if not dot or not _allowed_image_path(parts.path) or not stem.endswith(suffix) or len(stem) == len(suffix):
        return url
    path = str(PurePosixPath(parts.path).with_name(f"{stem[: -len(suffix)]}.{ext}"))
    return urlunparse(parts._replace(path=path))

def _is_thumbnail_suffix(suffix: str) -> bool:
    return bool(re.fullmatch(r"[-_]?thumb(?:nail)?s?", suffix, re.I) or _SIZE_SUFFIX.fullmatch(suffix))

def _apply_image_select(items: list[dict[str, Any]], image_select: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not image_select:
        return items
    drops = [fragment for fragment in image_select.get("drop_fragments") or [] if isinstance(fragment, str) and fragment]
    suffixes = [suffix for suffix in image_select.get("strip_suffixes") or []
                if isinstance(suffix, str) and _is_thumbnail_suffix(suffix)]
    selected = []
    for item in items:
        path = urlparse(item["url"]).path
        if _chrome_path(item["url"]) and any(fragment in path for fragment in drops):
            continue
        url = item["url"]
        for suffix in suffixes:
            url = _strip_suffix(url, suffix)
        selected.append({**item, "url": url})
    return selected

def _drop_chrome(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept = [item for item in items if not _chrome_path(item["url"])]
    return kept or items

def thin_numbered_series(urls: list[str], *, minimum_run: int = 15, step: int = 10) -> list[str]:
    """Compatibility shim: numbered image series are data, never a sampling hint."""
    del minimum_run, step
    return list(dict.fromkeys(urls))


def _dedupe_candidates(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    chosen: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in items:
        current = chosen.get(item["url"])
        if current is None:
            chosen[item["url"]] = item
            order.append(item["url"])
            continue
        if item.get("alt") and not current.get("alt"):
            current["alt"] = item["alt"]
        if item.get("width") and not current.get("width"):
            current["width"] = item["width"]
    return [chosen[url] for url in order]

class _Links(__import__("html.parser", fromlist=["HTMLParser"]).HTMLParser):
    def __init__(self):
        super().__init__()
        self.images: list[str] = []
        self.links: list[str] = []
        self.meta_images: list[str] = []
        self.figures: list[dict[str, Any]] = []
        self.page_links: list[dict[str, str]] = []
        self.next = ""
        self._anchors: list[str] = []
        self._anchor_text: list[str] = []
        self._picture: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "picture":
            self._picture = []
        elif tag == "source" and self._picture is not None and values.get("srcset"):
            self._picture.append(values["srcset"])
        elif tag == "img":
            if self._anchor_text and not self._anchor_text[-1].strip():
                self._anchor_text[-1] = values.get("alt") or ""
            srcsets = [values.get("srcset") or "", *(self._picture or [])]
            described = _best_srcset([item for item in srcsets if item])
            self.figures.append({
                "src": values.get("src") or values.get("data-src") or values.get("data-lazy-src") or "",
                "data_original": values.get("data-original") or "",
                "alt": values.get("alt") or "",
                "described": described[0] if described else "",
                "width": described[1] if described else 0,
                "href": self._anchors[-1] if self._anchors else "",
            })
        elif tag == "meta":
            label = (values.get("property") or values.get("name") or "").lower()
            if label in {"og:image", "og:image:url", "twitter:image", "twitter:image:src"} and values.get("content"):
                self.meta_images.append(values["content"])
        elif tag in {"a", "link"} and values.get("href"):
            rel = (values.get("rel") or "").lower().split()
            if "next" in rel:
                self.next = values["href"]
            if tag != "a":
                return
            self._anchors.append(values["href"])
            self.links.append(values["href"])
            self._anchor_text.append("")

    def handle_data(self, data):
        if self._anchor_text:
            self._anchor_text[-1] += data

    def handle_endtag(self, tag):
        if tag == "a" and self._anchors:
            text = re.sub(r"\s+", " ", self._anchor_text.pop()).strip()[:80] if self._anchor_text else ""
            self.page_links.append({"href": self._anchors.pop(), "text": text})
        elif tag == "picture":
            self._picture = None

def _figure_candidate(figure: dict[str, Any], base_url: str) -> dict[str, Any] | None:
    raw = figure["described"] or figure["data_original"]
    width = figure["width"] if figure["described"] else 0
    if not raw and figure["href"] and _allowed_image_path(urljoin(base_url, figure["href"])):
        raw = figure["href"]
    if not raw:
        raw = figure["src"]
    if not raw:
        return None
    absolute = _restore_thumbnail_url(urljoin(base_url, raw))
    if not _allowed_image_path(urlparse(absolute).path):
        return None
    return {"url": absolute, "alt": figure["alt"], "width": width}

def select_html_candidates(parser: _Links, base_url: str, *, hosts: set[str] | None = None,
                           extra_hosts: set[str] | None = None, image_select: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Choose JPEG/PNG originals from one parsed page. SVG and WebP never take a slot."""
    found: list[dict[str, Any]] = []
    for figure in parser.figures:
        candidate = _figure_candidate(figure, base_url)
        if candidate:
            found.append(candidate)
    for raw in [*parser.meta_images, *parser.links]:
        absolute = _restore_thumbnail_url(urljoin(base_url, raw))
        if _allowed_image_path(urlparse(absolute).path):
            found.append({"url": absolute, "alt": "", "width": 0})
    if hosts is not None:
        found = [item for item in found if fetch._host_allowed(item["url"], hosts, extra_hosts)]
    found = _drop_chrome(_apply_image_select(found, image_select))
    return _dedupe_candidates(found)

def _page_mentions(page: bytes, url: str) -> bool:
    text = page.decode("utf-8", "replace")
    path = urlparse(url).path
    return url in text or (len(path) > 1 and path in text)

def _credential_wall(notes: str) -> bool:
    return any(word in notes for word in ("登录", "验证码", "付费"))

def recover_collection(page: bytes, content_type: str, final_url: str, hosts: set[str]) -> dict:
    """Ask the sub-agent for image URLs or a declarative rule grounded in one fetched page."""
    host = urlparse(final_url).hostname or ""
    answer = agent._run_codex(
        "固定抽取器没有从这个公开页面得到 JPEG/PNG。只根据页面里已经出现的地址给出规则，不要发明地址，不要输出代码。"
        "image_urls 只能填写页面文本中已经出现的图片地址。JSON 列表填写 items_path 和 image_field，路径必须能取到页面里的图片地址。"
        "sitemap 或 XML 索引用 kind=sitemap。只有页面要求交互登录、验证码或付费、且没有任何图片地址时，kind 才填 manual。"
        f"入口：{final_url}；内容类型：{content_type}。\n"
        + json.dumps({"page": page.decode("utf-8", "replace")[:8000]}, ensure_ascii=False),
        config_store._profile("agent")["sub_agent_model"], schema=agent.RECOVER_SCHEMA)
    notes = answer.get("notes") if isinstance(answer.get("notes"), str) else ""
    if answer.get("kind") == "manual" and _credential_wall(notes):
        raise ValueError(f"该来源需人工或凭据接入：{notes or '模型未能给出自动适配方案'}")
    image_urls = []
    for raw in answer.get("image_urls") or []:
        if not isinstance(raw, str) or not raw.strip():
            continue
        absolute = urljoin(final_url, raw.strip())
        if (Path(urlparse(absolute).path).suffix.lower() in constants.ALLOWED_IMAGES and _page_mentions(page, absolute)
                and fetch._host_allowed(absolute, hosts, set())):
            image_urls.append(absolute)
    image_urls = list(dict.fromkeys(image_urls))
    json_types = {"application/json", "application/ld+json", "text/json"}
    if answer.get("kind") == "json_list" or content_type in json_types:
        try:
            document = json.loads(page.decode("utf-8", "replace") or "null")
        except ValueError:
            document = None
        if answer.get("image_field") and isinstance(document, (dict, list)):
            found = _collect_json_images(document, final_url, {**answer, "next_path": ""}, lambda _url: None, hosts, set())
            found = [url for url in found if _page_mentions(page, url)]
            if found:
                return {"kind": "json_list", "entry_url": final_url, "media_hosts": sorted(hosts),
                        "items_path": answer.get("items_path") or "", "image_field": answer.get("image_field") or "",
                        "id_field": answer.get("id_field") if isinstance(answer.get("id_field"), str) else "",
                        "next_path": answer.get("next_path") if isinstance(answer.get("next_path"), str) else "",
                        "image_urls": [], "image_select": _empty_image_select()}
    if image_urls:
        media_hosts = sorted(hosts | {(urlparse(url).hostname or "").lower().rstrip(".") for url in image_urls})
        return {"kind": "html_images", "entry_url": final_url, "media_hosts": [item for item in media_hosts if item],
                "items_path": "", "image_field": "", "id_field": "", "next_path": "",
                "image_urls": image_urls, "image_select": _empty_image_select()}
    if not host:
        raise ValueError("入口页面没有可下载的 JPEG/PNG")
    raise ValueError("入口页面没有可下载的 JPEG/PNG")

def _absolute_image_urls(values: list[str], base_url: str, hosts: set[str]) -> list[str]:
    found: list[str] = []
    for raw in values:
        if not isinstance(raw, str) or not raw.strip():
            continue
        pieces = [part.strip().split(" ")[0] for part in raw.split(",") if part.strip()]
        for piece in pieces or [raw.strip()]:
            absolute = urljoin(base_url, piece)
            if _allowed_image_path(urlparse(absolute).path) and fetch._host_allowed(absolute, hosts, set()):
                found.append(absolute)
    return list(dict.fromkeys(found))

def _rendered_page_urls(browser, url: str, hosts: set[str]) -> tuple[list[str], list[str]]:
    page = browser.new_page(user_agent=constants.BROWSER_USER_AGENT)
    page.goto(url, wait_until="domcontentloaded", timeout=constants.FETCH_TIMEOUT * 1000)
    page.wait_for_timeout(1500)
    payload = page.evaluate(constants._RENDER_SCRIPT)
    images = payload.get("images") if isinstance(payload, dict) and isinstance(payload.get("images"), list) else []
    pages = payload.get("pages") if isinstance(payload, dict) and isinstance(payload.get("pages"), list) else []
    page_links = [item for item in pages if isinstance(item, str)]
    return _absolute_image_urls([*images, *page_links], url, hosts), page_links

def _navigation_targets(raw_links: list[dict[str, str]], base_url: str, hosts: set[str]) -> list[dict[str, str]]:
    """Keep same-site pages that already appear on a fetched page. Image files are not navigation."""
    entry = base_url.split("#", 1)[0]
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_links:
        raw = item.get("url") or item.get("href") or ""
        if not raw:
            continue
        absolute = urljoin(base_url, raw).split("#", 1)[0]
        parsed = urlparse(absolute)
        if absolute == entry or parsed.scheme not in {"http", "https"}:
            continue
        if _allowed_image_path(parsed.path) or not fetch._host_allowed(absolute, hosts, set()):
            continue
        if absolute in seen:
            continue
        seen.add(absolute)
        found.append({"url": absolute, "text": (item.get("text") or "")[:80]})
        if len(found) == 500:
            break
    return found

def _html_navigation(page: bytes, base_url: str, hosts: set[str]) -> list[dict[str, str]]:
    parser = _Links()
    try:
        parser.feed(page.decode("utf-8", "replace"))
        parser.close()
    except Exception:
        return []
    return _navigation_targets(parser.page_links, base_url, hosts)

def choose_download_pages(pages: list[dict[str, str]], entry_url: str, *, limit: int = 20) -> list[str]:
    """Ask the sub-agent which existing links lead to a gallery or download entry."""
    catalog = pages[:100]
    if not catalog:
        return []
    known = {item["url"] for item in catalog}
    answer = agent._run_codex(
        "从已观察到的站内链接中，选择可通往更多专业图片的图库、专辑、栏目、教学资源目录或分页。即使本页已有图片，也应选择可扩展覆盖面的链接。"
        "跳过登录、账户、订阅、条款和与采集无关的菜单。"
        f"按优先顺序最多返回 {limit} 个。page_urls 只能填写列表里的 url，不要发明地址，不要输出代码。"
        "若这些链接都不像图片入口，page_urls 留空。\n"
        + json.dumps({"entry": entry_url, "links": catalog}, ensure_ascii=False),
        config_store._profile("agent")["sub_agent_model"], schema=agent.EXPLORE_SCHEMA)
    chosen: list[str] = []
    for raw in answer.get("page_urls") or []:
        if not isinstance(raw, str) or not raw.strip():
            continue
        absolute = urljoin(entry_url, raw.strip()).split("#", 1)[0]
        if absolute in known and absolute not in chosen:
            chosen.append(absolute)
        if len(chosen) == limit:
            break
    return chosen

_SECTION_TOKENS = ("gallery", "atlas", "category", "topics", "images", "collections", "album", "plates", "image archive", "image index", "图谱", "栏目", "分类", "图库", "图集", "专辑", "相册", "图版")
_NEXT_LABELS = {"next", "下一页", "下页", "nextpage"}
_PAGE_KEYS = {"page", "pageno", "page_number", "pagenum", "pageindex", "offset", "start"}

def _next_label(text: str) -> bool:
    return re.sub(r"[\s»›>]+", "", text or "").lower() in _NEXT_LABELS

_HTML_DOCUMENT = {".html", ".htm"}
_INDEX_NAME = re.compile(r"(?:index|idx|menu)$", re.I)
_NUMBERED_DOCUMENT = re.compile(r"([a-z][a-z_-]*?)\d+[a-z]?", re.I)


def _keyword_sections(pages: list[dict[str, str]], entry_url: str) -> list[str]:
    entry_path = PurePosixPath(urlparse(entry_url).path)
    entry_folder = entry_path if urlparse(entry_url).path.endswith("/") else entry_path.parent
    conventional = []
    series: dict[tuple[PurePosixPath, str], list[str]] = {}
    for item in pages:
        url = item["url"]
        path = PurePosixPath(urlparse(url).path)
        label = item["text"].lower()
        if re.match(r"(?:return|back)\s+to\b", label):
            continue
        blob = f"{label} {path}".lower()
        if any(token in blob for token in _SECTION_TOKENS):
            conventional.append(url)
        if path.suffix.lower() not in _HTML_DOCUMENT:
            continue
        if (path.parent != entry_folder and path.parent.is_relative_to(entry_folder)
                and (_INDEX_NAME.search(path.stem) or path.stem.casefold() == path.parent.name.casefold())):
            conventional.append(url)
        if path.parent == entry_folder and (match := _NUMBERED_DOCUMENT.fullmatch(path.stem)):
            series.setdefault((path.parent, match[1].casefold()), []).append(url)
    # Several links with the same filename pattern are likely a collection of detail pages.
    siblings = [url for urls in series.values() if len(urls) >= 2 for url in urls]
    return list(dict.fromkeys([*conventional, *siblings]))


def select_section_pages(raw_links: list[dict[str, str]], entry_url: str, hosts: set[str], *,
                         skip: set[str] | None = None, use_agent: bool = False) -> list[str]:
    """Pick gallery or category links that already appear on the page."""
    pages = _navigation_targets(raw_links, entry_url, hosts)
    keyword_matches = [url for url in _keyword_sections(pages, entry_url) if not skip or url not in skip]
    if skip:
        pages = [item for item in pages if item["url"] not in skip]
    if not use_agent or not pages:
        return keyword_matches
    try:
        agent_matches = choose_download_pages(pages, entry_url)
    except Exception:
        agent_matches = []
    return list(dict.fromkeys([*keyword_matches, *agent_matches]))

def next_page_urls(raw_links: list[dict[str, str]], rel_next: str, base_url: str, hosts: set[str]) -> list[str]:
    """Keep observed next or numbered links that use the same listing route."""
    found: list[str] = []
    base = urlparse(base_url)

    def add(raw: str) -> None:
        if not raw:
            return
        absolute = urljoin(base_url, raw).split("#", 1)[0]
        parsed = urlparse(absolute)
        if parsed.scheme not in {"http", "https"} or absolute == base_url.split("#", 1)[0]:
            return
        if not fetch._host_allowed(absolute, hosts, set()) or absolute in found:
            return
        found.append(absolute)

    add(rel_next)
    for item in raw_links:
        label = (item.get("text") or "").strip()
        raw = item.get("href") or item.get("url") or ""
        if _next_label(label):
            add(raw)
        elif label.isdecimal() and raw:
            target = urlparse(urljoin(base_url, raw))
            if target.path == base.path and any(key.lower() in _PAGE_KEYS and value.isdecimal()
                                                for key, value in parse_qsl(target.query)):
                add(raw)
    return found

def explore_download_entries(page: bytes, content_type: str, final_url: str, hosts: set[str], fetch_document) -> tuple[list[str], bool]:
    """Follow agent-chosen links that already appear on the page and collect JPEG/PNG from those pages."""
    html_types = {"text/html", "application/xhtml+xml"}
    if content_type not in html_types:
        return [], False
    pending = _html_navigation(page, final_url, hosts)
    images: list[str] = []
    visited = {final_url.split("#", 1)[0]}
    fetches = 0
    while pending and fetches < agent.EXPLORE_FETCHES and len(images) < 1000:
        try:
            chosen = choose_download_pages(pending, final_url)
        except ValueError:
            chosen = [item["url"] for item in pending[:4]]
        if not chosen:
            break
        pending = []
        for target in chosen:
            if target in visited or fetches >= agent.EXPLORE_FETCHES:
                continue
            visited.add(target)
            fetches += 1
            try:
                blob, mime, observed = fetch_document(target)
            except (ValueError, URLError, OSError, TimeoutError):
                continue
            if mime not in html_types:
                continue
            for image_url in _collect_html_images(blob, observed, hosts):
                if image_url not in images:
                    images.append(image_url)
            if not images:
                pending.extend(item for item in _html_navigation(blob, observed, hosts) if item["url"] not in visited)
        if images:
            break
    return images, fetches > 0

def _same_host_pages(pages: list[str], entry_url: str, hosts: set[str]) -> list[str]:
    entry = entry_url.split("#", 1)[0]
    found: list[str] = []
    for raw in pages:
        absolute = urljoin(entry_url, raw).split("#", 1)[0]
        parsed = urlparse(absolute)
        if absolute == entry or parsed.scheme not in {"http", "https"}:
            continue
        if _allowed_image_path(parsed.path) or not fetch._host_allowed(absolute, hosts, set()):
            continue
        if absolute not in found:
            found.append(absolute)
        if len(found) == 5:
            break
    return found

def render_image_urls(entry_url: str, hosts: set[str]) -> list[str]:
    """Open the entry in Chromium when the static document has no JPEG/PNG."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, chromium_sandbox=True)
            try:
                images, pages = _rendered_page_urls(browser, entry_url, hosts)
                if images:
                    return images
                listed = _navigation_targets([{"url": item, "text": ""} for item in pages if isinstance(item, str)], entry_url, hosts)
                try:
                    chosen = choose_download_pages(listed, entry_url)
                except ValueError:
                    chosen = _same_host_pages(pages, entry_url, hosts)
                for target in chosen:
                    extra, _pages = _rendered_page_urls(browser, target, hosts)
                    images.extend(url for url in extra if url not in images)
                return images
            finally:
                browser.close()
    except Exception:
        return []

def _json_path(document: Any, path: str) -> Any:
    """极简路径求值：支持 a.b[0].c 与空路径，不引入额外依赖。"""
    if not path or path == ".":
        return document
    parts: list[Any] = []
    token = ""
    index = 0
    while index < len(path):
        char = path[index]
        if char == ".":
            if token:
                parts.append(token); token = ""
        elif char == "[":
            if token:
                parts.append(token); token = ""
            end = path.find("]", index)
            if end == -1:
                raise ValueError(f"无效的 JSON 路径：{path}")
            parts.append(int(path[index + 1:end]))
            index = end
        else:
            token += char
        index += 1
    if token:
        parts.append(token)
    current = document
    for part in parts:
        if isinstance(part, int):
            if not isinstance(current, list) or part >= len(current):
                return None
            current = current[part]
        elif isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and str(part).isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
        if current is None:
            return None
    return current

def _collect_json_images(document: Any, base_url: str, adapter: dict[str, Any], fetch_json,
                         hosts: set[str], extra_hosts: set[str]) -> list[str]:
    items_path = adapter.get("items_path") or ""
    image_field = adapter.get("image_field") or ""
    next_path = adapter.get("next_path") or ""
    found: list[str] = []
    seen_pages: set[str] = set()
    data = document
    while True:
        if data is None:
            break
        items = _json_path(data, items_path)
        if isinstance(items, dict):
            items = [items]
        if isinstance(items, list):
            for item in items:
                value = _json_path(item, image_field) if image_field else (item if isinstance(item, str) else None)
                if not isinstance(value, str) or not value.strip():
                    continue
                absolute = urljoin(base_url, value.strip())
                if Path(urlparse(absolute).path).suffix.lower() not in constants.ALLOWED_IMAGES:
                    continue
                if not fetch._host_allowed(absolute, hosts, extra_hosts):
                    continue
                found.append(absolute)
        token = _json_path(data, next_path) if next_path else None
        if not isinstance(token, str) or not token.strip():
            break
        target = urljoin(base_url, token.strip())
        if target in seen_pages or not fetch._host_allowed(target, hosts, extra_hosts):
            break
        seen_pages.add(target)
        try:
            data = fetch_json(target)
        except Exception:
            break
    return list(dict.fromkeys(found))

def _collect_sitemap(page: bytes, base_url: str, hosts: set[str], extra_hosts: set[str] | None = None) -> list[str]:
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(page)
    except ET.ParseError as exc:
        raise ValueError(f"sitemap 无法解析：{exc}") from exc
    found: list[str] = []
    for element in root.iter():
        tag = element.tag.split("}")[-1].lower()
        if tag not in {"loc", "content"}:
            continue
        value = (element.text or "").strip()
        if not value:
            continue
        absolute = urljoin(base_url, value)
        if Path(urlparse(absolute).path).suffix.lower() not in constants.ALLOWED_IMAGES:
            continue
        if not fetch._host_allowed(absolute, hosts, extra_hosts):
            continue
        found.append(absolute)
    return list(dict.fromkeys(found))

def _collect_html_images(page: bytes, base_url: str, hosts: set[str], extra_hosts: set[str] | None = None) -> list[str]:
    parser = _Links()
    parser.feed(page.decode("utf-8", errors="replace"))
    return [item["url"] for item in select_html_candidates(parser, base_url, hosts=hosts, extra_hosts=extra_hosts)]
