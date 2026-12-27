"""Shared archive rewriting and packaging helpers.

The Chromium engine subclasses this class; single-file inlining lives in
``inliner.py`` and is mixed in here.
"""

from __future__ import annotations

import json
import posixpath
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from crawler import (
    ASSET_URL_ATTRS,
    _inside_font_face,
    CSS_REF_RE,
    HTML_EXTS,
    LINK_ASSET_RELS,
    SKIP_SCHEMES,
    SRCSET_ATTRS,
    CrawlConfig,
    normalize_url,
    render_archive_index,
    sanitize_component,
    site_key,
    write_zip,
    zip_reporter,
    ZipStats,
)
from image_stub import (
    is_image_url,
    placeholder_data_uri,
    placeholder_for_ref,
    stub_images_in_soup,
)
from inliner import SingleFileInliner


class ArchiveEngine(SingleFileInliner):
    def __init__(
        self,
        config: CrawlConfig,
        work_dir: Path,
        on_event,
    ) -> None:
        self.config = config
        self.work_dir = work_dir
        self.on_event = on_event

        self.cancelled = False
        self.pages_done = 0
        self.assets_done = 0
        self.bytes_total = 0
        self.progress = 0.0
        self.current = ""

        self.cache_map: dict[str, str] = {}
        self.url_to_local: dict[str, str] = {}
        self.local_to_url: dict[str, str] = {}
        self.root_targets: dict[str, str] = {}
        self.page_titles: dict[str, str] = {}
        self.failures: list[dict] = []

        self._max_bytes = max(1, config.max_file_mb) * 1024 * 1024
        self._max_archive_bytes = max(1, config.max_archive_mb) * 1024 * 1024
        self._archive_full = False
        self._archive_limit_logged = False
        self._processed_html: set[str] = set()
        self._processed_css: set[str] = set()
        self._data_uri_cache: dict[str, str] = {}
        self._shared_assets: set[str] = set()
        self._last_emit = 0.0
        self.engine_label = "Archive"
        self.index_subtitle = "Captured from a real browser session, including the requests the page actually made."
        self.rewrite_page_links = True

    # ------------------------------------------------------------------ logging
    def log(self, message: str, level: str = "info") -> None:
        self.on_event({"type": "log", "level": level, "message": message})

    def _emit(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_emit < 0.2:
            return
        self._last_emit = now
        self.on_event(
            {
                "type": "progress",
                "pages_done": self.pages_done,
                "assets_done": self.assets_done,
                "bytes": self.bytes_total,
                "progress": self.progress,
                "current": self.current,
            }
        )


    def _local_ref_exists(self, raw: str, from_rel: str) -> bool:
        if not raw or raw.startswith(("#", "/", "//")):
            return False
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw):
            return False
        local_part = urlsplit(raw).path
        if not local_part:
            return False
        candidate = posixpath.normpath(
            posixpath.join(posixpath.dirname(from_rel), local_part)
        )
        return (self.work_dir / candidate).is_file()

    def _absolute_fallback(self, raw: str, base_url: str, from_rel: str) -> str | None:
        if not raw or raw.startswith(("#", *SKIP_SCHEMES)):
            return None
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw) or raw.startswith("//"):
            return None
        if self._local_ref_exists(raw, from_rel):
            return None
        try:
            absolute = urljoin(base_url, raw)
        except ValueError:
            return None
        if absolute.startswith(("http://", "https://")):
            return absolute
        return None

    async def _rewrite_css_text(self, css: str, base_url: str, from_rel: str) -> str:
        parts: list[str] = []
        position = 0
        for match in CSS_REF_RE.finditer(css):
            parts.append(css[position : match.start()])
            is_import = match.group("import") is not None
            raw = match.group("import") or match.group("u")
            if not raw:
                parts.append(match.group(0))
            else:
                new = await self._resolve_ref(raw, base_url, from_rel)
                if new is None:
                    new = self._absolute_fallback(raw, base_url, from_rel)
                if (
                    self.config.no_images
                    and not is_import
                    and not _inside_font_face(css, match.start())
                ):
                    stub = placeholder_for_ref(self.work_dir, new or raw, from_rel)
                    if not stub and is_image_url(new or raw):
                        stub = placeholder_data_uri(1, 1)
                    if stub:
                        new = stub
                if new is None:
                    parts.append(match.group(0))
                elif is_import:
                    parts.append(f'@import url("{new}")')
                else:
                    parts.append(f'url("{new}")')
            position = match.end()
        parts.append(css[position:])
        return "".join(parts)

    async def _process_css(self, rel: str, base_url: str) -> None:
        if rel in self._processed_css:
            return
        self._processed_css.add(rel)
        path = self.work_dir / rel
        try:
            css = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        rewritten = await self._rewrite_css_text(css, base_url, rel)
        if rewritten != css:
            path.write_text(rewritten, encoding="utf-8")

    async def _process_html(self, rel: str, base_url: str) -> None:
        if rel in self._processed_html:
            return
        self._processed_html.add(rel)
        path = self.work_dir / rel
        try:
            data = path.read_bytes()
        except OSError:
            return
        soup = BeautifulSoup(data, "html.parser")
        base_tag = soup.find("base", href=True)
        doc_base = urljoin(base_url, base_tag["href"].strip()) if base_tag else base_url
        if base_tag:
            base_tag.decompose()

        async def resolve(value: str) -> str | None:
            return await self._resolve_ref(value, doc_base, rel)

        for tag in soup.find_all("link", href=True):
            rels = {r.lower() for r in (tag.get("rel") or [])}
            if rels & LINK_ASSET_RELS:
                new = await resolve(tag["href"])
                if not new:
                    new = self._absolute_fallback(tag["href"], doc_base, rel)
                if new:
                    tag["href"] = new
            if tag.has_attr("integrity"):
                del tag["integrity"]
            if tag.has_attr("crossorigin"):
                del tag["crossorigin"]

        for name, attrs in ASSET_URL_ATTRS.items():
            for tag in soup.find_all(name):
                for attr in attrs:
                    value = tag.get(attr)
                    if not value:
                        continue
                    new = await resolve(value)
                    if not new:
                        new = self._absolute_fallback(value, doc_base, rel)
                    if new:
                        tag[attr] = new
                if tag.has_attr("integrity"):
                    del tag["integrity"]
                if tag.has_attr("crossorigin"):
                    del tag["crossorigin"]

        for name, attrs in SRCSET_ATTRS.items():
            for tag in soup.find_all(name):
                for attr in attrs:
                    value = tag.get(attr)
                    if not value:
                        continue
                    output = []
                    for part in value.split(","):
                        tokens = part.strip().split()
                        if not tokens:
                            continue
                        new = await resolve(tokens[0])
                        if not new:
                            new = self._absolute_fallback(tokens[0], doc_base, rel)
                        if new:
                            tokens[0] = new
                        output.append(" ".join(tokens))
                    tag[attr] = ", ".join(output)

        for tag in soup.find_all(style=True):
            tag["style"] = await self._rewrite_css_text(tag["style"], doc_base, rel)
        for style in soup.find_all("style"):
            css = style.string if style.string is not None else style.get_text()
            if css:
                style.string = await self._rewrite_css_text(css, doc_base, rel)

        if self.rewrite_page_links:
            for tag in soup.find_all("a", href=True):
                new = await resolve(tag["href"])
                if not new:
                    new = self._absolute_fallback(tag["href"], doc_base, rel)
                if new:
                    tag["href"] = new

        for meta in list(soup.find_all("meta")):
            http_equiv = (meta.get("http-equiv") or "").lower()
            if http_equiv == "content-security-policy":
                meta.decompose()
            elif http_equiv == "refresh":
                content = meta.get("content", "")
                match = re.match(r"\s*\d+\s*;\s*url\s*=\s*['\"]?([^'\"]+)", content, re.I)
                if match:
                    target = match.group(1).strip()
                    new = await resolve(target)
                    if not new:
                        new = self._absolute_fallback(target, doc_base, rel)
                    if new:
                        meta["content"] = f"0; url={new}"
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
            stub_images_in_soup(soup, self.work_dir, rel)

        path.write_text(str(soup), encoding="utf-8")

    def _find_root_rel(self, root: str) -> str | None:
        target = self.root_targets.get(root, root)
        key = normalize_url(target)
        if key and key in self.cache_map:
            return self.cache_map[key]
        parts = urlsplit(target)
        host = (parts.hostname or "").lower()
        path = parts.path or "/"
        # A redirect (http -> https, bare domain -> www) changes the folder
        # name, so match the cache by host and path before guessing paths.
        for url, rel in self.cache_map.items():
            cached = urlsplit(url)
            if (cached.hostname or "").lower() != host:
                continue
            cached_path = cached.path or "/"
            if cached_path == path or (path.endswith("/") and cached_path == path + "index.html"):
                return rel
        folders = {site_key(target)}
        if ":" not in (parts.netloc or ""):
            if host.startswith("www."):
                folders.add(sanitize_component(host[4:]))
            else:
                folders.add(sanitize_component("www." + host))
        candidates: list[str] = []
        for folder in folders:
            if path.endswith("/"):
                candidates.append(f"{folder}/{path.lstrip('/')}index.html")
            else:
                candidates.append(f"{folder}/{path.lstrip('/')}")
                candidates.append(f"{folder}/{path.lstrip('/')}.html")
                candidates.append(f"{folder}/{path.lstrip('/')}/index.html")
        for candidate in candidates:
            candidate = posixpath.normpath(candidate)
            if (self.work_dir / candidate).is_file():
                return candidate
        return None

    # ------------------------------------------------------------------ output
    def _refresh_stats(self) -> None:
        pages = assets = size = 0
        for path in self.work_dir.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(self.work_dir).as_posix()
            if rel in ("index.html", "manifest.json"):
                continue
            size += path.stat().st_size
            if path.suffix.lower() in HTML_EXTS:
                pages += 1
            else:
                assets += 1
        self.pages_done = pages
        self.assets_done = assets
        self.bytes_total = size

    def _page_title_for(self, root: str, target: str) -> str:
        for candidate in (target, root):
            key = normalize_url(candidate)
            if key and self.page_titles.get(key):
                return self.page_titles[key]
        return ""

    def _write_index(self, roots: list[str]) -> None:
        entries = []
        for root in roots:
            target = self.root_targets.get(root, root)
            rel = self._find_root_rel(root)
            title = self._page_title_for(root, target)
            label = title or urlsplit(target).path or "/"
            if rel:
                kind = "Web page" if rel.lower().endswith(tuple(HTML_EXTS)) else "File"
                entry = {"href": rel, "label": label, "kind": kind, "url": root}
                if target != root:
                    entry["target"] = target
            else:
                entry = {
                    "href": target,
                    "label": label,
                    "kind": "Original URL",
                    "url": root,
                }
            entries.append(entry)
        subtitle = f"{self.index_subtitle} Open any entry below directly from disk."
        (self.work_dir / "index.html").write_text(
            render_archive_index(entries, subtitle), encoding="utf-8"
        )

    def _write_manifest(self, roots: list[str], elapsed: float) -> None:
        reverse = {rel: url for url, rel in self.url_to_local.items()}
        files = []
        for path in sorted(self.work_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(self.work_dir).as_posix()
            if rel in ("manifest.json",):
                continue
            files.append(
                {
                    "path": rel,
                    "url": reverse.get(rel),
                    "bytes": path.stat().st_size,
                }
            )
        manifest = {
            "engine": self.engine_label,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "roots": roots,
            "resolved_roots": self.root_targets,
            "depth": self.config.depth,
            "single_file": self.config.single_file,
            "single_file_shared": self.config.single_file_shared,
            "single_file_shared_max_kb": self.config.single_file_shared_max_kb,
            "no_images": self.config.no_images,
            "scripts": self.config.scripts,
            "run_js": self.config.run_js,
            "exclude_paths": list(self.config.exclude_patterns),
            "include_paths": list(self.config.include_patterns),
            "exclude_assets": self.config.exclude_assets,
            "include_assets": self.config.include_assets,
            "page_concurrency": self.config.page_concurrency,
            "viewport": {
                "width": self.config.viewport_width,
                "height": self.config.viewport_height,
                "device_scale_factor": self.config.device_scale_factor,
            },
            "user_agent": self.config.user_agent,
            "pages": self.pages_done,
            "assets": self.assets_done,
            "bytes": self.bytes_total,
            "elapsed_seconds": round(elapsed, 2),
            "files": files,
            "failures": self.failures,
        }
        (self.work_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2), encoding="utf-8"
        )

    def build_zip(
        self,
        roots: list[str],
        output_path: Path,
        elapsed: float,
        on_progress=None,
    ) -> ZipStats:
        self._write_index(roots)
        if self.config.single_file:
            removed = self.prune_unreferenced_assets()
            if removed:
                self.log(f"Dropped {removed} asset(s) now inlined into pages")
        elif self.config.no_images:
            removed = self.prune_unreferenced_images()
            if removed:
                self.log(f"Dropped {removed} image file(s) replaced by placeholders")
        self._write_manifest(roots, elapsed)
        files = sum(1 for path in self.work_dir.rglob("*") if path.is_file())
        self.log(f"Compressing {files} file(s) into the zip...")
        return write_zip(self.work_dir, output_path, zip_reporter(self.log, on_progress))
