"""Static website mirroring engine.

Crawls a set of URLs, downloads pages plus the assets they reference, rewrites
links so the result works from a local folder, and packs everything into a zip.
"""

from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import posixpath
import re
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, NamedTuple
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from image_stub import (
    is_image_url,
    placeholder_data_uri,
    placeholder_for_ref,
    stub_images_in_soup,
)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 OfflineSip/1.0"
)

HTML_EXTS = {".html", ".htm", ".xhtml", ".shtml"}

# An asset costs a fraction of a page: a crawl that pulls 500 images off 5
# pages should read as "5 pages done", not "505 units". A twentieth matches the
# measured split on real sites, where pages are most of the wall time.
ASSET_WEIGHT = 0.05

_GLOB_CACHE: dict[str, re.Pattern[str]] = {}
SKIP_SCHEMES = ("data:", "mailto:", "tel:", "javascript:", "blob:", "about:", "ftp:", "file:")


def normalize_exclude_patterns(patterns: list[str] | tuple[str, ...] | str | None) -> tuple[str, ...]:
    if not patterns:
        return ()
    if isinstance(patterns, str):
        patterns = patterns.splitlines()
    cleaned: list[str] = []
    for item in patterns:
        if not isinstance(item, str):
            continue
        for line in item.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                cleaned.append(line)
    return tuple(cleaned)


def _glob_regex(pattern: str) -> re.Pattern[str]:
    """Translate a glob into a regex where ``*`` stops at ``/``.

    ``*`` and ``?`` match inside one path segment, ``**`` crosses segments
    (``/a/**/b`` also matches ``/a/b``), and ``[abc]`` / ``[!abc]`` work as
    character classes.
    """
    cached = _GLOB_CACHE.get(pattern)
    if cached is not None:
        return cached

    out: list[str] = []
    index = 0
    length = len(pattern)
    while index < length:
        char = pattern[index]
        if char == "*":
            if pattern.startswith("**", index):
                index += 2
                if pattern.startswith("/", index):
                    out.append("(?:.*/)?")
                    index += 1
                elif index == length and out and out[-1] == "/":
                    out[-1] = "(?:/.*)?"
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            end = pattern.find("]", index + 1)
            if end == -1:
                out.append(re.escape(char))
            else:
                body = pattern[index + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body.replace(chr(92), chr(92) * 2)}]")
                index = end
        else:
            out.append(re.escape(char))
        index += 1

    compiled = re.compile("".join(out) + r"\Z")
    if len(_GLOB_CACHE) > 512:
        _GLOB_CACHE.clear()
    _GLOB_CACHE[pattern] = compiled
    return compiled


def _glob_match(value: str, pattern: str) -> bool:
    return _glob_regex(pattern).match(value) is not None


def matches_url_patterns(url: str, patterns: tuple[str, ...] | list[str] | str) -> bool:
    if not patterns:
        return False
    if isinstance(patterns, str):
        patterns = normalize_exclude_patterns(patterns)
    parts = urlsplit(url)
    path = parts.path or "/"
    with_query = f"{path}?{parts.query}" if parts.query else path
    host_path = f"{parts.netloc}{path}"
    for pattern in patterns:
        if pattern.startswith(("http://", "https://")):
            if _glob_match(url, pattern):
                return True
            continue
        candidate = pattern if pattern.startswith("/") else "/" + pattern
        if _glob_match(path, candidate) or _glob_match(with_query, candidate):
            return True
        if _glob_match(host_path, pattern) or _glob_match(url, pattern):
            return True
    return False


def is_excluded_url(url: str, patterns: tuple[str, ...] | list[str]) -> bool:
    return bool(patterns) and matches_url_patterns(url, patterns)


def is_probable_page(url: str) -> bool:
    path = urlsplit(url).path
    ext = posixpath.splitext(path)[1].lower()
    return not ext or ext in HTML_EXTS


def is_included_url(url: str, patterns: tuple[str, ...] | list[str]) -> bool:
    return not patterns or matches_url_patterns(url, patterns)


INVALID_FILENAME = re.compile(r'[<>:"\\|?*\x00-\x1f]')
WINDOWS_RESERVED = {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} | {
    f"lpt{i}" for i in range(1, 10)
}

CSS_REF_RE = re.compile(
    r'@import\s+(?:url\(\s*)?(["\'])(?P<import>[^"\']+)\1\s*\)?'
    r'|url\(\s*(?P<q>["\']?)(?P<u>[^)"\']+)(?P=q)\s*\)',
    re.I,
)

META_CHARSET_RE = re.compile(rb'<meta[^>]+charset\s*=\s*["\']?\s*([\w.:-]+)', re.I)
CSS_CHARSET_RE = re.compile(r'@charset\s+["\']([\w.:-]+)["\']', re.I)

LINK_ASSET_RELS = {
    "stylesheet",
    "icon",
    "shortcut icon",
    "apple-touch-icon",
    "apple-touch-icon-precomposed",
    "mask-icon",
    "manifest",
    "preload",
    "modulepreload",
    "prefetch",
}

# tag -> attributes holding a single URL
ASSET_URL_ATTRS: dict[str, tuple[str, ...]] = {
    "img": ("src", "data-src", "data-original", "data-lazy-src"),
    "script": ("src",),
    "source": ("src",),
    "video": ("src", "poster"),
    "audio": ("src",),
    "track": ("src",),
    "iframe": ("src",),
    "frame": ("src",),
    "embed": ("src",),
    "object": ("data",),
    "input": ("src",),
    "image": ("href", "xlink:href"),
    "use": ("href", "xlink:href"),
}

SRCSET_ATTRS: dict[str, tuple[str, ...]] = {
    "img": ("srcset", "data-srcset"),
    "source": ("srcset", "data-srcset"),
}

EXT_BY_TYPE = {
    "text/html": ".html",
    "application/xhtml+xml": ".html",
    "text/css": ".css",
    "text/javascript": ".js",
    "application/javascript": ".js",
    "application/json": ".json",
    "application/ld+json": ".json",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/svg+xml": ".svg",
    "image/webp": ".webp",
    "image/avif": ".avif",
    "image/x-icon": ".ico",
    "image/vnd.microsoft.icon": ".ico",
    "application/pdf": ".pdf",
    "font/woff": ".woff",
    "font/woff2": ".woff2",
    "font/ttf": ".ttf",
    "font/otf": ".otf",
    "application/zip": ".zip",
    "text/plain": ".txt",
    "application/xml": ".xml",
    "text/xml": ".xml",
}


class ResourceTooLarge(Exception):
    """A response body crossed the per-file size limit."""


class CrawlCancelled(Exception):
    pass


@dataclass
class CrawlConfig:
    depth: int = 1
    max_pages: int = 100
    max_assets: int = 5000
    max_file_mb: int = 50
    max_archive_mb: int = 500
    image_timeout_ms: int = 10000
    include_external: bool = True
    delay_ms: int = 0
    concurrency: int = 8
    timeout_s: int = 30
    settle_ms: int = 0
    block_trackers: bool = True
    scripts: bool = True
    run_js: str = ""
    single_file: bool = False
    single_file_shared: bool = False
    single_file_shared_max_kb: int = 16
    no_images: bool = False
    exclude_patterns: tuple[str, ...] = ()
    include_patterns: tuple[str, ...] = ()
    exclude_assets: bool = False
    include_assets: bool = False
    user_agent: str | None = None
    viewport_width: int = 1440
    viewport_height: int = 900
    device_scale_factor: float = 1.0
    page_concurrency: int = 4


@dataclass
class Resource:
    url: str
    final_url: str
    status: int = 0
    content_type: str = ""
    data: bytes = b""
    is_html: bool = False
    is_css: bool = False
    title: str = ""
    local_path: str = ""
    error: str | None = None

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and not self.error


@dataclass
class HtmlRefs:
    pages: list[str] = field(default_factory=list)
    assets: list[str] = field(default_factory=list)


MAX_COMPONENT_BYTES = 120
MAX_REL_PATH = 700


def _truncate_bytes(text: str, limit: int) -> str:
    return text.encode("utf-8")[:limit].decode("utf-8", "ignore")


def sanitize_component(name: str) -> str:
    """Make one path component safe to create on disk.

    The limit is in bytes, not characters: 150 accented characters are 300
    bytes and the filesystem refuses the name. Truncated names keep a short
    digest so two long names never collapse into the same file.
    """
    name = INVALID_FILENAME.sub("_", name).strip().strip(".")
    if not name:
        return "_"
    if name.split(".")[0].lower() in WINDOWS_RESERVED:
        name = "_" + name
    if len(name.encode("utf-8")) > MAX_COMPONENT_BYTES:
        digest = hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
        stem, dot, ext = name.rpartition(".")
        if not dot or len(ext) > 10:
            stem, ext = name, ""
        room = MAX_COMPONENT_BYTES - len(digest) - 1 - (len(ext) + 1 if ext else 0)
        stem = _truncate_bytes(stem, max(8, room))
        name = f"{stem}-{digest}" + (f".{ext}" if ext else "")
    return name


def normalize_url(raw: str, base: str | None = None) -> str | None:
    raw = raw.strip()
    if not raw:
        return None
    if base:
        try:
            raw = urljoin(base, raw)
        except ValueError:
            return None
    else:
        if raw.startswith("//"):
            raw = "https:" + raw
        elif not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw):
            raw = "https://" + raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    else:
        netloc = host
    path = parts.path or "/"
    trailing = path.endswith("/")
    path = posixpath.normpath(path)
    if not path.startswith("/"):
        path = "/" + path
    if trailing and not path.endswith("/"):
        path += "/"
    if path.startswith("//"):
        path = "/" + path.lstrip("/")
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def effective_port(url: str) -> tuple[str, int] | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if not parts.hostname:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return parts.hostname.lower(), port


def site_key(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "site").lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    if port and not ((parts.scheme == "http" and port == 80) or (parts.scheme == "https" and port == 443)):
        host += f"_{port}"
    return sanitize_component(host)


def decode_text(data: bytes, content_type: str, is_html: bool) -> str:
    charset = None
    match = re.search(r"charset\s*=\s*[\"']?([\w.:-]+)", content_type, re.I)
    if match:
        charset = match.group(1)
    if not charset and is_html:
        found = META_CHARSET_RE.search(data[:8192])
        if found:
            charset = found.group(1).decode("ascii", "ignore")
    if not charset:
        found = CSS_CHARSET_RE.search(data[:1024].decode("ascii", "ignore"))
        if found:
            charset = found.group(1)
    candidates = [charset, "utf-8", "windows-1252", "latin-1"]
    for enc in candidates:
        if not enc:
            continue
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", "replace")


@dataclass(frozen=True)
class SrcsetCandidate:
    url: str
    width: int | None = None
    density: float | None = None


def split_srcset(value: str) -> list[tuple[str, str]]:
    """Split a srcset into ``(url, descriptor)`` pairs.

    A ``data:`` URL carries commas of its own, so splitting the attribute on
    commas tears it apart and turns the base64 payload into a second, bogus
    candidate. Per the HTML spec a URL runs to the next space, and only the
    descriptor list ends at a comma.
    """
    parts: list[tuple[str, str]] = []
    index, length = 0, len(value)
    while index < length:
        while index < length and (value[index].isspace() or value[index] == ","):
            index += 1
        start = index
        while index < length and not value[index].isspace():
            index += 1
        url = value[start:index]
        if not url:
            break
        if url.endswith(","):
            parts.append((url.rstrip(","), ""))
            continue
        if "," in url and not url.startswith("data:"):
            parts.extend((piece, "") for piece in url.split(",") if piece)
            continue
        descriptor_start = index
        while index < length and value[index] != ",":
            index += 1
        parts.append((url, value[descriptor_start:index].strip()))
        index += 1
    return [(url, descriptor) for url, descriptor in parts if url]


def parse_srcset_candidates(value: str) -> list[SrcsetCandidate]:
    candidates: list[SrcsetCandidate] = []
    for url, descriptor in split_srcset(value):
        if url.startswith(SKIP_SCHEMES):
            continue  # embedded images are already part of the page
        descriptor = descriptor.lower()
        if descriptor.endswith("w"):
            try:
                candidates.append(SrcsetCandidate(url, width=int(descriptor[:-1])))
            except ValueError:
                continue
        elif descriptor.endswith("x"):
            try:
                candidates.append(SrcsetCandidate(url, density=float(descriptor[:-1])))
            except ValueError:
                continue
        else:
            candidates.append(SrcsetCandidate(url, density=1.0))
    return candidates


def parse_srcset(value: str) -> list[str]:
    return [candidate.url for candidate in parse_srcset_candidates(value)]


def choose_srcset_url(value: str, viewport_width: int, device_scale_factor: float) -> str | None:
    candidates = parse_srcset_candidates(value)
    if not candidates:
        return None
    width_candidates = [c for c in candidates if c.width]
    if width_candidates:
        target = max(1, viewport_width) * max(1.0, device_scale_factor)
        wider = [c for c in width_candidates if c.width >= target]
        chosen = min(wider, key=lambda c: c.width) if wider else max(
            width_candidates, key=lambda c: c.width
        )
        return chosen.url
    target_density = max(1.0, device_scale_factor)
    denser = [c for c in candidates if (c.density or 1.0) >= target_density]
    chosen = min(denser, key=lambda c: c.density or 1.0) if denser else max(
        candidates, key=lambda c: c.density or 1.0
    )
    return chosen.url


def extract_css_urls(css: str) -> list[str]:
    urls: list[str] = []
    for match in CSS_REF_RE.finditer(css):
        raw = match.group("import") or match.group("u")
        if not raw:
            continue
        raw = raw.strip()
        if not raw or raw.startswith(SKIP_SCHEMES) or raw.startswith("#"):
            continue
        urls.append(raw)
    return urls


def extract_html_refs(
    html: str,
    base_url: str,
    srcset_selector: Callable[[str], str | None] | None = None,
) -> HtmlRefs:
    soup = BeautifulSoup(html, "html.parser")
    base_tag = soup.find("base", href=True)
    doc_base = urljoin(base_url, base_tag["href"].strip()) if base_tag else base_url
    refs = HtmlRefs()

    def add_page(raw: str | None) -> None:
        if not raw:
            return
        raw = raw.strip()
        if raw.startswith(SKIP_SCHEMES) or raw.startswith("#"):
            return
        refs.pages.append(urljoin(doc_base, raw))

    def add_asset(raw: str | None) -> None:
        if not raw:
            return
        raw = raw.strip()
        if raw.startswith(SKIP_SCHEMES) or raw.startswith("#"):
            return
        refs.assets.append(urljoin(doc_base, raw))

    for tag in soup.find_all(["a", "area"]):
        add_page(tag.get("href"))

    for tag in soup.find_all("link", href=True):
        rels = {r.lower() for r in (tag.get("rel") or [])}
        if rels & LINK_ASSET_RELS:
            add_asset(tag["href"])

    for name, attrs in ASSET_URL_ATTRS.items():
        for tag in soup.find_all(name):
            if name == "img" and srcset_selector:
                if any(
                    tag.get(attr) and srcset_selector(tag.get(attr))
                    for attr in SRCSET_ATTRS["img"]
                ):
                    continue
            for attr in attrs:
                add_asset(tag.get(attr))

    for name, attrs in SRCSET_ATTRS.items():
        for tag in soup.find_all(name):
            if srcset_selector:
                chosen = None
                for attr in attrs:
                    value = tag.get(attr)
                    if value and chosen is None:
                        chosen = srcset_selector(value)
                if chosen:
                    add_asset(chosen)
                    continue
            for attr in attrs:
                value = tag.get(attr)
                if value:
                    for raw in parse_srcset(value):
                        add_asset(raw)

    for tag in soup.find_all(style=True):
        for raw in extract_css_urls(tag["style"]):
            add_asset(raw)
    for style in soup.find_all("style"):
        for raw in extract_css_urls(style.get_text() or ""):
            add_asset(raw)

    for meta in soup.find_all("meta"):
        if (meta.get("http-equiv") or "").lower() != "refresh":
            continue
        content = meta.get("content") or ""
        match = re.search(r"url\s*=\s*([^;]+)", content, re.I)
        if match:
            add_page(match.group(1).strip().strip("'\""))

    # de-duplicate while preserving order
    refs.pages = list(dict.fromkeys(refs.pages))
    refs.assets = list(dict.fromkeys(refs.assets))
    return refs


def _inside_font_face(css: str, position: int) -> bool:
    start = css.rfind("@font-face", 0, position)
    if start == -1:
        return False
    return css.find("}", start, position) == -1


class Crawler:
    def __init__(
        self,
        config: CrawlConfig,
        work_dir: Path,
        on_event: Callable[[dict], None] | None = None,
    ) -> None:
        self.config = config
        self.work_dir = work_dir
        self.on_event = on_event or (lambda event: None)

        self.resources: dict[str, Resource] = {}
        self.inflight: dict[str, asyncio.Future[Resource]] = {}
        self.paths: dict[str, str] = {}
        self.used_paths: dict[str, str] = {}
        self.all_resources: list[Resource] = []
        self.page_seen: set[str] = set()
        self.asset_seen: set[str] = set()
        self.root_resources: list[Resource] = []
        self.failures: list[dict] = []

        self.pages_done = 0
        self.assets_done = 0
        self.bytes_total = 0
        self.pages_started = 0
        self.assets_started = 0
        self.cancelled = False
        self._limit_logged = set()
        self._last_event = 0.0
        self._progress = 0.0
        # Roots are crawled one after another, so each one owns an equal slice
        # of the bar; without that the first root filled it and the rest of the
        # URLs crawled against a bar that was already at the top.
        self._root_total = 1
        self._root_index = 0
        self._root_pages_base = 0
        self._root_assets_base = 0
        # The page cap is shared across starting URLs. Letting the first URL
        # spend all of it left the other URLs uncrawled.
        self._page_budget = max(1, config.max_pages)

        self.max_bytes = max(1, config.max_file_mb) * 1024 * 1024
        self._max_bytes = self.max_bytes
        self.url_to_local = self.paths
        self.local_to_url: dict[str, str] = {}
        self.cache_map: dict[str, str] = {}
        self.max_archive_bytes = max(1, config.max_archive_mb) * 1024 * 1024
        self._archive_full = False
        self._archive_limit_logged = False
        self._tree_written = False
        self._write_failures = 0
        # A server that trickles bytes never trips a per-read timeout, so every
        # request also gets a total budget.
        self.request_deadline = max(20.0, min(config.timeout_s * 2.0, 120.0))
        self.sem = asyncio.Semaphore(max(1, config.concurrency))
        self._host_locks: dict[str, asyncio.Lock] = {}
        self.client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(config.timeout_s, connect=min(15, config.timeout_s)),
            headers={
                "User-Agent": self.config.user_agent or USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
            limits=httpx.Limits(max_connections=max(8, config.concurrency * 2)),
        )

    # ------------------------------------------------------------------ logging
    def log(self, message: str, level: str = "info") -> None:
        self.on_event({"type": "log", "level": level, "message": message})

    def _emit_progress(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_event < 0.15:
            return
        self._last_event = now
        done = self._root_done()
        total = self._root_total_work(done)
        share = (done / total) if total > 0 else 0.0
        raw = (self._root_index + min(1.0, share)) / max(1, self._root_total) * 100.0
        # Discovery can add work mid-crawl and pull the ratio back down; a bar
        # that walks backwards is worse than one that waits.
        self._progress = max(self._progress, min(100.0, raw))
        self.on_event(
            {
                "type": "progress",
                "pages_done": self.pages_done,
                "assets_done": self.assets_done,
                "bytes": self.bytes_total,
                "progress": self._progress,
            }
        )

    def _root_done(self) -> float:
        """Work finished for the root currently being crawled."""
        pages = max(0, self.pages_done - self._root_pages_base)
        assets = max(0, self.assets_done - self._root_assets_base)
        return pages + ASSET_WEIGHT * assets

    def _root_total_work(self, done: float) -> float:
        pages = max(0, self.pages_started - self._root_pages_base)
        assets = max(0, self.assets_started - self._root_assets_base)
        return max(done, pages + ASSET_WEIGHT * assets)

    def _write_failure(self, rel: str, exc: OSError) -> None:
        self._write_failures += 1
        if self._write_failures <= 5:
            self.log(f"Could not save {rel}: {exc.strerror or exc}", "warn")
        elif self._write_failures == 6:
            self.log("More files could not be saved; skipping them.", "warn")

    def _limit(self, key: str, message: str) -> None:
        if key in self._limit_logged:
            return
        self._limit_logged.add(key)
        self.log(message, "warn")

    # ------------------------------------------------------------------ helpers
    def _in_scope(self, url: str, scope: tuple[str, int]) -> bool:
        origin = effective_port(url)
        if not origin:
            return False
        host, port = origin
        if host != scope[0]:
            return False
        if scope[1] in (80, 443) and port in (80, 443):
            return True
        return port == scope[1]

    async def _polite_delay(self, url: str) -> None:
        if self.config.delay_ms <= 0:
            return
        host = urlsplit(url).hostname or ""
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            await asyncio.sleep(self.config.delay_ms / 1000.0)

    def _check_cancel(self) -> None:
        if self.cancelled:
            raise CrawlCancelled()

    # -------------------------------------------------------------- path mapping
    def _unique_path(self, rel: str, url: str) -> str:
        if rel not in self.used_paths or self.used_paths[rel] == url:
            self.used_paths[rel] = url
            return rel
        base, ext = posixpath.splitext(rel)
        digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:8]
        candidate = f"{base}__{digest}{ext}"
        counter = 2
        while candidate in self.used_paths:
            candidate = f"{base}__{digest}_{counter}{ext}"
            counter += 1
        self.used_paths[candidate] = url
        return candidate

    def _allocate_path(self, res: Resource) -> None:
        parts = urlsplit(res.final_url)
        if parts.scheme not in ("http", "https"):
            res.error = "not an http(s) URL"
            return
        path = parts.path or "/"
        base, ext = posixpath.splitext(path)
        ext_lower = ext.lower()
        if res.is_html:
            if path.endswith("/"):
                path += "index.html"
            elif ext_lower not in HTML_EXTS:
                path += ".html"
        else:
            if path.endswith("/"):
                suffix = EXT_BY_TYPE.get(res.content_type.split(";")[0].strip().lower())
                if not suffix:
                    guessed = mimetypes.guess_extension(res.content_type.split(";")[0].strip().lower() or "")
                    suffix = guessed if guessed and len(guessed) <= 6 else ".bin"
                path += "index" + suffix
            elif not ext:
                ctype = res.content_type.split(";")[0].strip().lower()
                suffix = EXT_BY_TYPE.get(ctype)
                if not suffix:
                    guessed = mimetypes.guess_extension(ctype) if ctype else None
                    suffix = guessed if guessed and len(guessed) <= 6 else ".bin"
                path += suffix
        if parts.query:
            digest = hashlib.md5(parts.query.encode("utf-8")).hexdigest()[:8]
            path_base, path_ext = posixpath.splitext(path)
            path = f"{path_base}__q{digest}{path_ext}"
        components = [sanitize_component(c) for c in path.split("/") if c]
        site = site_key(res.final_url)
        rel = posixpath.join("sites", site, *components)
        if len(rel) > MAX_REL_PATH:
            # A very deep URL cannot be mirrored at its own depth; keep the
            # file name and pin it under a digest so it stays unique.
            digest = hashlib.md5(res.final_url.encode("utf-8")).hexdigest()[:10]
            name = components[-1] if components else "index.html"
            rel = posixpath.join("sites", site, "_deep", digest, name)
        rel = self._unique_path(rel, res.final_url)
        res.local_path = rel
        self.paths[res.final_url] = rel
        self.paths[res.url] = rel
        self.all_resources.append(res)

    # -------------------------------------------------------------------- fetch
    async def _fetch(self, url: str) -> Resource:
        await self._polite_delay(url)
        async with self.sem:
            self._check_cancel()
            last_error: Exception | None = None
            for attempt in range(2):
                try:
                    async with asyncio.timeout(self.request_deadline):
                        return await self._read_response(url)
                except ResourceTooLarge as exc:
                    # Retrying hits the same limit; give up on this file.
                    raise exc
                except TimeoutError as exc:
                    # The server trickled or stalled for the whole budget;
                    # a second round would only double the wait.
                    raise TimeoutError(
                        f"no answer within {self.request_deadline:.0f}s"
                    ) from exc
                except (httpx.TransportError, ValueError) as exc:
                    last_error = exc
                    if attempt == 0:
                        await asyncio.sleep(0.4)
            raise last_error or RuntimeError("request failed")

    async def _read_response(self, url: str) -> Resource:
        async with self.client.stream("GET", url) as response:
            content_type = response.headers.get("content-type", "")
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > self.max_bytes:
                    raise ResourceTooLarge(
                        f"file larger than {self.config.max_file_mb} MB limit"
                    )
                chunks.append(chunk)
            data = b"".join(chunks)
            final_url = normalize_url(str(response.url)) or url
            ctype = content_type.split(";")[0].strip().lower()
            is_html = ctype in ("text/html", "application/xhtml+xml")
            if not ctype or ctype == "application/octet-stream":
                head = data[:1024].lstrip().lower()
                if head.startswith((b"<!doctype html", b"<html", b"<head", b"<body")):
                    is_html = True
            is_css = ctype == "text/css" or urlsplit(final_url).path.lower().endswith(".css")
            title = ""
            if is_html:
                try:
                    title_tag = BeautifulSoup(data, "html.parser").find("title")
                    if title_tag:
                        title = title_tag.get_text(" ", strip=True)
                except Exception:  # noqa: BLE001 - malformed HTML is not fatal
                    pass
            return Resource(
                url=url,
                final_url=final_url,
                status=response.status_code,
                content_type=content_type,
                data=data,
                is_html=is_html,
                is_css=is_css,
                title=title,
            )

    async def get_resource(self, url: str) -> Resource | None:
        if self._archive_full:
            return None
        key = normalize_url(url)
        if not key:
            return None
        if key in self.resources:
            return self.resources[key]
        if key in self.inflight:
            return await self.inflight[key]

        self._check_cancel()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Resource] = loop.create_future()
        self.inflight[key] = future
        res = Resource(url=key, final_url=key, error="cancelled")
        try:
            try:
                res = await self._fetch(key)
            except CrawlCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - per-resource failure is non-fatal
                res = Resource(url=key, final_url=key, error=str(exc) or exc.__class__.__name__)
                self.failures.append({"url": key, "error": res.error})
                self.log(f"Failed: {key} ({res.error})", "error")
            self.resources[key] = res
            if res.final_url and res.final_url != key:
                existing = self.resources.get(res.final_url)
                if existing is None or existing is res:
                    self.resources[res.final_url] = res
            if res.ok:
                size = len(res.data)
                if self.bytes_total + size > self.max_archive_bytes:
                    res.error = "archive size limit reached"
                    res.data = b""
                    self._archive_full = True
                    self.failures.append({"url": key, "error": res.error})
                    if not self._archive_limit_logged:
                        self.log(
                            f"Archive size limit reached ({self.config.max_archive_mb} MB); "
                            "skipping remaining files.",
                            "warn",
                        )
                        self._archive_limit_logged = True
                else:
                    self._allocate_path(res)
                    self.bytes_total += size
        finally:
            # Anyone already waiting on this URL must be released whatever
            # happened here, or the whole crawl waits on a future nobody sets.
            if not future.done():
                future.set_result(res)
            self.inflight.pop(key, None)
        return self.resources.get(key)

    async def ensure_asset(self, url: str, scope: tuple[str, int] | None = None) -> None:
        if self._archive_full:
            return
        key = normalize_url(url)
        if not key or key in self.asset_seen:
            return
        if is_excluded_url(key, self.config.exclude_patterns) and self.config.exclude_assets:
            return
        if (
            self.config.include_assets
            and not is_included_url(key, self.config.include_patterns)
        ):
            return
        if self.assets_started >= self.config.max_assets:
            self._limit("assets", f"Asset limit reached ({self.config.max_assets}); skipping more files.")
            return
        self.asset_seen.add(key)
        self.assets_started += 1
        try:
            res = await self.get_resource(url)
            if not res or not res.ok:
                return
            if res.is_css:
                text = decode_text(res.data, res.content_type, is_html=False)
                for raw in extract_css_urls(text):
                    child = normalize_url(raw, res.final_url)
                    if not child:
                        continue
                    if scope and not self.config.include_external and not self._in_scope(child, scope):
                        continue
                    await self.ensure_asset(child, scope)
            elif res.is_html:
                # Embedded documents (iframes) still need their assets, but their
                # links are not followed as part of the crawl.
                html = decode_text(res.data, res.content_type, is_html=True)
                refs = extract_html_refs(html, res.final_url, self._select_srcset)
                for raw in refs.assets:
                    child = normalize_url(raw, res.final_url)
                    if not child:
                        continue
                    if scope and not self.config.include_external and not self._in_scope(child, scope):
                        continue
                    await self.ensure_asset(child, scope)
        finally:
            self.assets_done += 1
            self._emit_progress()

    # -------------------------------------------------------------------- crawl
    async def crawl_page(self, url: str, depth: int, scope: tuple[str, int]) -> None:
        if self._archive_full:
            return
        self._check_cancel()
        key = normalize_url(url)
        if not key or key in self.page_seen:
            return
        page = is_probable_page(key)
        if is_excluded_url(key, self.config.exclude_patterns) and (
            page or self.config.exclude_assets
        ):
            return
        if (
            depth > 0
            and not is_included_url(key, self.config.include_patterns)
            and (page or self.config.include_assets)
        ):
            return
        if depth > 0 and self.pages_started >= self._page_budget:
            self._limit(
                "pages",
                f"Page limit reached ({self._page_budget} of {self.config.max_pages}); "
                "not following more links.",
            )
            return
        self.page_seen.add(key)
        self.pages_started += 1
        counted = False
        try:
            res = await self.get_resource(key)
            if not res or not res.ok:
                return
            self.page_seen.add(res.final_url)
            self._emit_progress()

            if not res.is_html:
                # A linked file (PDF, image, zip, ...) that was reached through
                # an <a> tag: it is downloaded, but there is nothing to parse.
                return

            html = decode_text(res.data, res.content_type, is_html=True)
            refs = extract_html_refs(html, res.final_url, self._select_srcset)
            tasks: list[asyncio.Task] = []

            for raw in refs.pages:
                child = normalize_url(raw, res.final_url)
                if not child or not self._in_scope(child, scope):
                    continue
                if depth < self.config.depth and not self._archive_full:
                    tasks.append(asyncio.create_task(self.crawl_page(child, depth + 1, scope)))

            for raw in refs.assets:
                child = normalize_url(raw, res.final_url)
                if not child:
                    continue
                if not self.config.include_external and not self._in_scope(child, scope):
                    continue
                tasks.append(asyncio.create_task(self.ensure_asset(child, scope)))

            # Count the page as saved before waiting on its children: a page's
            # own work is over once it is parsed, and holding the counter back
            # until the whole subtree finished made the bar read zero for most
            # of a crawl.
            self.pages_done += 1
            counted = True
            if tasks:
                # One loop turn lets the children register themselves as
                # pending, so the report below already includes the work just
                # queued.
                await asyncio.sleep(0)
            self._emit_progress(force=True)

            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if not counted:
                self.pages_done += 1
                self._emit_progress()

    async def run(self, roots: list[str]) -> None:
        try:
            roots = [
                root for root in roots
                if not (
                    is_excluded_url(normalize_url(root) or root, self.config.exclude_patterns)
                    and (is_probable_page(root) or self.config.exclude_assets)
                )
            ]
            if not roots:
                raise RuntimeError("All starting URLs are excluded by the exclude paths.")
            self._root_total = len(roots)
            per_root = max(1, (self.config.max_pages + len(roots) - 1) // len(roots))
            for index, root in enumerate(roots):
                self._root_index = index
                self._root_pages_base = self.pages_started
                self._root_assets_base = self.assets_started
                self._page_budget = min(self.config.max_pages, self.pages_started + per_root)
                try:
                    self._check_cancel()
                    res = await self.get_resource(root)
                    if not res or not res.ok:
                        self.log(f"Could not download {root}", "error")
                        continue
                    self.root_resources.append(res)
                    scope = effective_port(res.final_url)
                    if not scope:
                        continue
                    self.log(f"Loading {res.final_url}", "info")
                    await self.crawl_page(res.final_url, 0, scope)
                finally:
                    # A URL that failed or was already crawled still finishes
                    # its slice, so the bar reaches the end with the last URL.
                    self._root_index = index + 1
                    self._root_pages_base = self.pages_started
                    self._root_assets_base = self.assets_started
                    self._emit_progress(force=True)
        finally:
            await self.client.aclose()
            self._emit_progress(force=True)

        if self.config.single_file:
            # Local import: inliner imports this module for its shared helpers.
            from inliner import inline_archive

            self._write_tree()
            self.local_to_url = {rel: url for url, rel in self.paths.items()}
            await inline_archive(self)
            self._emit_progress(force=True)

    # ----------------------------------------------------------------- rewriting
    def _local_ref(self, raw: str, doc_base: str, from_path: str) -> str:
        raw = raw.strip()
        if not raw:
            return raw
        if raw.startswith(("#", "data:", "mailto:", "tel:", "javascript:", "blob:", "about:")):
            return raw
        try:
            absolute = urljoin(doc_base, raw)
        except ValueError:
            return raw
        fragment = urlsplit(absolute).fragment
        key = normalize_url(absolute)
        if key and key in self.paths:
            target = self.paths[key]
            rel = posixpath.relpath(target, posixpath.dirname(from_path) or ".")
            if fragment:
                rel += "#" + fragment
            return rel
        # Not downloaded: keep an absolute URL so it still works when online.
        return absolute

    def _rewrite_css(self, css: str, base_url: str, local_path: str) -> str:
        def replace(match: re.Match) -> str:
            is_import = match.group("import") is not None
            raw = match.group("import") or match.group("u")
            if not raw:
                return match.group(0)
            new = self._local_ref(raw, base_url, local_path)
            if is_import:
                return f'@import url("{new}")'
            if self.config.no_images and not _inside_font_face(css, match.start()):
                stub = placeholder_for_ref(self.work_dir, new, local_path)
                if not stub and is_image_url(new):
                    stub = placeholder_data_uri(1, 1)
                if stub:
                    new = stub
            return f'url("{new}")'

        return CSS_REF_RE.sub(replace, css)

    def _select_srcset(self, value: str) -> str | None:
        return choose_srcset_url(
            value,
            self.config.viewport_width,
            self.config.device_scale_factor,
        )

    def _rewrite_srcset(self, value: str, doc_base: str, from_path: str) -> str:
        selected = self._select_srcset(value)
        return self._local_ref(selected, doc_base, from_path) if selected else value

    def _rewrite_html(self, res: Resource) -> str:
        html = decode_text(res.data, res.content_type, is_html=True)
        soup = BeautifulSoup(html, "html.parser")
        base_tag = soup.find("base", href=True)
        doc_base = urljoin(res.final_url, base_tag["href"].strip()) if base_tag else res.final_url
        if base_tag:
            base_tag.decompose()
        page_path = res.local_path

        for tag in soup.find_all(["a", "area"]):
            href = tag.get("href")
            if href:
                tag["href"] = self._local_ref(href, doc_base, page_path)

        for tag in soup.find_all("link", href=True):
            rels = {r.lower() for r in (tag.get("rel") or [])}
            if rels & LINK_ASSET_RELS:
                tag["href"] = self._local_ref(tag["href"], doc_base, page_path)
            if tag.has_attr("integrity"):
                del tag["integrity"]
            if tag.has_attr("crossorigin"):
                del tag["crossorigin"]

        for name, attrs in ASSET_URL_ATTRS.items():
            for tag in soup.find_all(name):
                for attr in attrs:
                    value = tag.get(attr)
                    if value:
                        tag[attr] = self._local_ref(value, doc_base, page_path)
                if tag.has_attr("integrity"):
                    del tag["integrity"]
                if tag.has_attr("crossorigin"):
                    del tag["crossorigin"]

        for tag in soup.find_all("img"):
            selected: str | None = None
            for attr in SRCSET_ATTRS["img"]:
                value = tag.get(attr)
                if value:
                    if selected is None:
                        selected = self._select_srcset(value)
                    del tag[attr]
            if selected:
                tag["src"] = self._local_ref(selected, doc_base, page_path)
            if tag.has_attr("sizes"):
                del tag["sizes"]

        for tag in soup.find_all("source"):
            for attr in SRCSET_ATTRS["source"]:
                value = tag.get(attr)
                if value:
                    tag[attr] = self._rewrite_srcset(value, doc_base, page_path)

        for tag in soup.find_all(style=True):
            tag["style"] = self._rewrite_css(tag["style"], doc_base, page_path)
        for style in soup.find_all("style"):
            css = style.string if style.string is not None else style.get_text()
            if css:
                style.string = self._rewrite_css(css, doc_base, page_path)

        for meta in list(soup.find_all("meta")):
            equiv = (meta.get("http-equiv") or "").lower()
            if equiv == "content-security-policy":
                meta.decompose()
                continue
            if equiv == "refresh":
                content = meta.get("content") or ""
                match = re.search(r"(url\s*=\s*)([^;]+)", content, re.I)
                if match:
                    target = match.group(2).strip().strip("'\"")
                    new = self._local_ref(target, doc_base, page_path)
                    meta["content"] = content[: match.start(2)] + new + content[match.end(2) :]

        head = soup.find("head")
        if head:
            has_charset = False
            for meta in head.find_all("meta"):
                if meta.has_attr("charset"):
                    meta["charset"] = "utf-8"
                    has_charset = True
                elif (meta.get("http-equiv") or "").lower() == "content-type":
                    meta["content"] = "text/html; charset=utf-8"
                    has_charset = True
            if not has_charset:
                meta = soup.new_tag("meta")
                meta["charset"] = "utf-8"
                head.insert(0, meta)

        if self.config.no_images:
            stub_images_in_soup(soup, self.work_dir, page_path)

        return str(soup)

    # ------------------------------------------------------------------- output
    def _write_index(self) -> None:
        entries = []
        for res in self.root_resources:
            kind = "Web page" if res.is_html else (res.content_type or "File")
            entries.append(
                {
                    "href": res.local_path,
                    "label": res.title or urlsplit(res.final_url).path or "/",
                    "kind": kind,
                    "url": res.final_url,
                }
            )
        subtitle = "Captured with the built-in crawler. Open any entry below directly from disk."
        (self.work_dir / "index.html").write_text(
            render_archive_index(entries, subtitle), encoding="utf-8"
        )

    def _write_manifest(self, roots: list[str], elapsed: float) -> None:
        import json

        entries = []
        for res in self.all_resources:
            entries.append(
                {
                    "url": res.final_url,
                    "path": res.local_path,
                    "status": res.status,
                    "type": res.content_type,
                    "bytes": len(res.data),
                }
            )
        manifest = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "roots": roots,
            "depth": self.config.depth,
            "scripts": self.config.scripts,
            "run_js": self.config.run_js,
            "single_file": self.config.single_file,
            "single_file_shared": self.config.single_file_shared,
            "single_file_shared_max_kb": self.config.single_file_shared_max_kb,
            "no_images": self.config.no_images,
            "pages": self.pages_done,
            "assets": self.assets_done,
            "bytes": self.bytes_total,
            "elapsed_seconds": round(elapsed, 2),
            "files": entries,
            "failures": self.failures,
        }
        (self.work_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2), encoding="utf-8"
        )

    def _write_tree(self) -> None:
        if self._tree_written:
            return
        self._tree_written = True
        self.work_dir.mkdir(parents=True, exist_ok=True)
        # Images must exist on disk before pages and stylesheets are rewritten:
        # the no-images option measures them to size its placeholders.
        resources = sorted(
            self.all_resources, key=lambda res: 1 if (res.is_html or res.is_css) else 0
        )
        for res in resources:
            if not res.local_path:
                continue
            target = self.work_dir / res.local_path
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                if res.is_html:
                    data = self._rewrite_html(res).encode("utf-8")
                elif res.is_css:
                    css = decode_text(res.data, res.content_type, is_html=False)
                    data = self._rewrite_css(css, res.final_url, res.local_path).encode("utf-8")
                else:
                    data = res.data
                target.write_bytes(data)
            except OSError as exc:
                # One unwritable file must not cost the whole archive.
                self._write_failure(res.local_path, exc)

    def build_zip(
        self,
        roots: list[str],
        output_path: Path,
        elapsed: float,
        on_progress=None,
    ) -> ZipStats:
        self._write_tree()
        self._write_index()
        if self.config.single_file:
            from inliner import prune_unreferenced_assets

            removed = prune_unreferenced_assets(self)
            if removed:
                self.log(f"Dropped {removed} asset(s) now inlined into pages")
        elif self.config.no_images:
            from inliner import prune_unreferenced_images

            removed = prune_unreferenced_images(self)
            if removed:
                self.log(f"Dropped {removed} image file(s) replaced by placeholders")
        self._write_manifest(roots, elapsed)
        files = sum(1 for path in self.work_dir.rglob("*") if path.is_file())
        self.log(f"Compressing {files} file(s) into the zip...")
        return write_zip(self.work_dir, output_path, zip_reporter(self.log, on_progress))


# Already-compressed payloads gain nothing from deflate, so they are stored.
STORE_SUFFIXES = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico",
        ".mp4", ".m4v", ".webm", ".mp3", ".m4a", ".ogg", ".opus",
        ".woff2", ".zip", ".gz", ".br", ".zst", ".7z", ".rar", ".pdf",
    }
)
GENERATED_ENTRIES = frozenset({"index.html", "manifest.json"})


class ZipStats(NamedTuple):
    """What a finished archive actually holds."""

    pages: int
    files: int
    entries: int


def zip_reporter(log, on_progress=None):
    """Announce compression at 25, 50 and 75 percent.

    Deflate level 9 on a large archive takes a while, and a silent wait looks
    like a hang, so the progress is visible in the log as well.
    """
    state = {"next": 25}

    def report(done: int, total: int) -> None:
        if on_progress is not None:
            on_progress(done, total)
        if total <= 0 or done >= total:
            return
        percent = done * 100 // total
        while state["next"] <= percent:
            log(f"Compressing files: {state['next']}% ({done}/{total})")
            state["next"] += 25

    return report


def write_zip(work_dir: Path, output_path: Path, on_progress=None) -> ZipStats:
    """Zip ``work_dir`` and report what the archive really holds.

    The counts come from the archive itself, so they match the download rather
    than the crawl that produced it. ``on_progress(done, total)`` fires for
    every file written.
    """
    pages = files = entries = 0
    paths = [path for path in sorted(work_dir.rglob("*")) if path.is_file()]
    total = len(paths)
    with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for index, path in enumerate(paths, 1):
            rel = path.relative_to(work_dir).as_posix()
            suffix = path.suffix.lower()
            if suffix in STORE_SUFFIXES:
                archive.write(path, rel, compress_type=zipfile.ZIP_STORED)
            else:
                archive.write(path, rel, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
            entries += 1
            if rel in GENERATED_ENTRIES:
                continue
            if suffix in HTML_EXTS:
                pages += 1
            else:
                files += 1
            if on_progress is not None:
                on_progress(index, total)
    return ZipStats(pages, files, entries)


def _escape_html(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


_escape_attr = _escape_html


def render_archive_index(entries: list[dict[str, str]], subtitle: str) -> str:
    items = []
    for entry in entries:
        label = _escape_html(entry.get("label") or entry["url"])
        href = _escape_attr(entry["href"])
        kind = _escape_html(entry.get("kind") or "Web page")
        url = _escape_html(entry["url"])
        target = entry.get("target")
        meta = f'<span class="kind">{kind}</span><span class="sep">/</span><span class="url">{url}</span>'
        if target:
            meta += (
                f'<span class="sep">/</span><span class="url">{_escape_html(target)}</span>'
            )
        items.append(
            f'<li><a href="{href}"><span class="item-title">{label}</span>'
            f'<span class="item-meta">{meta}</span></a></li>'
        )
    body = "\n".join(items)
    count = len(entries)
    noun = "entry" if count == 1 else "entries"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#19211c">
<title>Offline archive — OfflineSip</title>
<style>
  :root {{
    color-scheme: light;
    --paper: #f1ebdf;
    --paper-raised: #faf6ec;
    --paper-deep: #e7dece;
    --ink: #19211c;
    --ink-soft: #3f4942;
    --muted: #6d7369;
    --faint: #8b8f84;
    --line: rgba(25, 33, 28, 0.16);
    --line-strong: rgba(25, 33, 28, 0.36);
    --accent: #c94728;
    --accent-deep: #9d2f17;
    --font-display: "Newsreader", "Iowan Old Style", "Palatino Linotype", Georgia, serif;
    --font-body: "Archivo", "Helvetica Neue", Arial, sans-serif;
    --font-mono: "IBM Plex Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }}
  * {{ box-sizing: border-box; }}
  ::selection {{ background: var(--accent); color: var(--paper-raised); }}
  body {{
    margin: 0;
    min-height: 100vh;
    background:
      radial-gradient(circle at 100% 0%, rgba(201, 71, 40, 0.09), transparent 30rem),
      radial-gradient(circle at 0% 72%, rgba(29, 91, 74, 0.08), transparent 34rem),
      var(--paper);
    color: var(--ink);
    font: 16px/1.6 var(--font-body);
    -webkit-font-smoothing: antialiased;
  }}
  body::before {{
    content: "";
    position: fixed;
    inset: 0;
    z-index: -1;
    pointer-events: none;
    opacity: 0.32;
    background-image: repeating-linear-gradient(
      0deg, transparent 0, transparent 47px,
      rgba(25, 33, 28, 0.045) 47px, rgba(25, 33, 28, 0.045) 48px
    );
  }}
  .shell {{ width: min(900px, calc(100% - 48px)); margin: 0 auto; }}
  .topbar {{
    display: flex; align-items: center; justify-content: space-between; gap: 18px;
    padding: 24px 0 18px; border-bottom: 1px solid var(--line-strong);
  }}
  .brand {{
    display: inline-flex; align-items: center; gap: 11px;
    color: var(--ink); text-decoration: none;
  }}
  .brand-mark {{
    width: 38px; height: 38px; flex: none; display: grid; place-items: center;
    border-radius: 50%; background: var(--ink); color: var(--paper-raised);
  }}
  .brand-mark svg {{ width: 19px; height: 19px; }}
  .brand-name {{
    font-family: var(--font-display); font-size: 24px; font-weight: 600;
    letter-spacing: -0.02em;
  }}
  .tagline {{
    font-family: var(--font-mono); font-size: 10px; font-weight: 500;
    letter-spacing: 0.14em; text-transform: uppercase; color: var(--muted);
  }}
  main {{ padding: 64px 0 28px; }}
  .eyebrow {{
    display: inline-flex; align-items: center; gap: 9px;
    padding: 7px 12px; border: 1px solid var(--line);
    background: var(--paper-raised); color: var(--ink-soft);
    font-family: var(--font-mono); font-size: 10px; font-weight: 500;
    letter-spacing: 0.12em; text-transform: uppercase;
  }}
  .eyebrow::before {{
    content: ""; width: 7px; height: 7px; border-radius: 50%;
    background: var(--accent);
  }}
  h1 {{
    margin: 22px 0 18px; font-family: var(--font-display);
    font-size: clamp(46px, 8vw, 76px); font-weight: 500;
    line-height: 0.94; letter-spacing: -0.045em;
  }}
  h1 em {{ color: var(--accent); font-style: italic; }}
  .lede {{
    max-width: 620px; margin: 0; color: var(--ink-soft);
    font-size: 18px; line-height: 1.6;
  }}
  .archive-list {{
    list-style: none; margin: 40px 0 0; padding: 0;
    display: grid; gap: 12px;
  }}
  .archive-list li {{
    background: var(--paper-raised); border: 1px solid var(--line-strong);
    box-shadow: 5px 5px 0 rgba(25, 33, 28, 0.08);
  }}
  .archive-list a {{
    display: block; padding: 18px 20px; color: var(--ink); text-decoration: none;
  }}
  .archive-list a:hover {{ background: #fffdf8; }}
  .archive-list a:focus-visible {{ outline: 3px solid var(--accent); outline-offset: 3px; }}
  .item-title {{
    display: block; font-family: var(--font-display); font-size: 22px;
    font-weight: 600; line-height: 1.25;
  }}
  .item-meta {{
    display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
    margin-top: 7px; font-family: var(--font-mono); font-size: 11px;
    color: var(--muted); word-break: break-all;
  }}
  .kind {{
    color: var(--accent-deep); text-transform: uppercase; letter-spacing: 0.08em;
  }}
  .sep {{ color: var(--faint); }}
  .note {{
    margin-top: 34px; padding: 16px 18px; border-left: 4px solid var(--accent);
    background: var(--paper-deep); color: var(--ink-soft);
    font-size: 14px; line-height: 1.6;
  }}
  footer {{
    margin-top: 48px; padding: 18px 0 0; border-top: 1px solid var(--line);
    font-family: var(--font-mono); font-size: 10px; letter-spacing: 0.12em;
    text-transform: uppercase; color: var(--muted);
  }}
  @media (max-width: 640px) {{
    .shell {{ width: calc(100% - 32px); }}
    main {{ padding-top: 44px; }}
    .tagline {{ display: none; }}
    .archive-list a {{ padding: 16px; }}
    .item-title {{ font-size: 20px; }}
  }}
</style>
</head>
<body>
<div class="shell">
  <header class="topbar">
    <a class="brand" href="index.html">
      <span class="brand-mark" aria-hidden="true">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12 3v11"></path>
          <path d="m7.5 10.5 4.5 4.5 4.5-4.5"></path>
          <path d="M4 17.5V19a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-1.5"></path>
        </svg>
      </span>
      <span class="brand-name">OfflineSip</span>
    </a>
    <span class="tagline">The web, in a folder you own</span>
  </header>
  <main>
    <p class="eyebrow">Offline edition / {count} {noun}</p>
    <h1>Read it <em>offline.</em></h1>
    <p class="lede">{_escape_html(subtitle)}</p>
    <ul class="archive-list">
{body}
    </ul>
    <p class="note">Links to pages outside the selected depth still point at the live web.
    JavaScript-heavy sites may not work fully offline.</p>
  </main>
  <footer>Saved with OfflineSip. Open index.html from this folder anytime.</footer>
</div>
</body>
</html>
"""
