"""Single-file page inlining, shared by both crawl engines.

Pages are rewritten so images, fonts, stylesheets, iframes and classic scripts
travel inside the HTML as data URIs or ``srcdoc``. A host class supplies the
state and the primitives below.

Host state: ``work_dir``, ``config``, ``log``, ``url_to_local``,
``local_to_url``, ``cache_map``, ``_max_bytes``, ``_data_uri_cache``,
``_shared_assets``.
"""

from __future__ import annotations

import base64
import mimetypes
import posixpath
import re
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from crawler import (
    ASSET_URL_ATTRS,
    CSS_REF_RE,
    HTML_EXTS,
    LINK_ASSET_RELS,
    SKIP_SCHEMES,
    SRCSET_ATTRS,
    extract_css_urls,
    normalize_url,
    parse_srcset,
)

CSS_IMPORT_RE = re.compile(
    r'@import\s+(?:url\(\s*)?(["\']?)([^"\')\s;]+)\1\s*\)?\s*([^;]*);',
    re.I,
)
FONT_MIMES = {
    "application/font-woff",
    "application/font-woff2",
    "application/vnd.ms-fontobject",
    "application/x-font-opentype",
    "application/x-font-ttf",
}
MIME_OVERRIDES = {
    ".avif": "image/avif",
    ".otf": "font/otf",
    ".svg": "image/svg+xml",
    ".ttf": "font/ttf",
    ".webp": "image/webp",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}


class SingleFileInliner:
    """Mixin that turns a finished archive into standalone pages."""

    def __init__(self, host) -> None:
        self.work_dir = host.work_dir
        self.config = host.config
        self.log = host.log
        self.url_to_local = host.url_to_local
        self.local_to_url = host.local_to_url
        self.cache_map = host.cache_map
        self._max_bytes = host._max_bytes
        self._data_uri_cache: dict[str, str] = {}
        self._shared_assets: set[str] = set()

    def _base_url_for(self, rel: str) -> str | None:
        return self.local_to_url.get(rel)

    # ------------------------------------------------------- single-file mode
    async def inline_single_file_pages(self) -> None:
        html_files = [
            path.relative_to(self.work_dir).as_posix()
            for path in self.work_dir.rglob("*")
            if path.is_file()
            and path.suffix.lower() in HTML_EXTS
            and "_resources" not in path.parts
        ]
        if not html_files:
            return
        if not self.config.single_file_shared:
            shared = self._find_shared_assets(html_files)
            limit = max(0, int(self.config.single_file_shared_max_kb)) * 1024
            kept = set()
            embedded = 0
            for asset in shared:
                if limit <= 0 or self._asset_size(asset) > limit:
                    kept.add(asset)
                else:
                    embedded += 1
            self._shared_assets = kept
            if kept:
                detail = f" and embedding {embedded} under {limit // 1024} KB" if embedded else ""
                self.log(
                    f"Keeping {len(kept)} shared asset(s) in one copy{detail}; "
                    "enable 'Also inline shared assets' for fully standalone pages."
                )
        else:
            self._shared_assets = set()
        self.log("Inlining page assets into single-file pages")
        for rel in html_files:
            try:
                await self._inline_page(rel)
            except Exception as exc:  # noqa: BLE001 - one bad page must not stop the archive
                self.log(f"Could not inline {rel}: {exc}", "warn")

    def _asset_size(self, rel: str) -> int:
        try:
            return (self.work_dir / rel).stat().st_size
        except OSError:
            return 1 << 62

    def _find_shared_assets(self, html_files: list[str]) -> set[str]:
        counts: dict[str, int] = {}
        for rel in html_files:
            for ref in self._page_refs_all(rel):
                counts[ref] = counts.get(ref, 0) + 1
        shared = {ref for ref, count in counts.items() if count > 1}
        # Anything a shared stylesheet or shared embedded page pulls in is
        # shared too, even when only the top-level pages were counted above.
        queue = list(shared)
        index = 0
        while index < len(queue):
            rel = queue[index]
            index += 1
            path = self.work_dir / rel
            suffix = path.suffix.lower()
            if suffix == ".css":
                children = self._page_refs_all(rel)
            elif suffix in HTML_EXTS:
                children = self._iframe_refs(rel)
            else:
                continue
            for child in children:
                if child not in shared:
                    shared.add(child)
                    queue.append(child)
        return shared

    def _page_refs(self, rel: str) -> set[str]:
        return set(self._page_refs_all(rel))

    def _page_refs_all(self, rel: str) -> list[str]:
        """Local files that ``rel`` (a page or a stylesheet) points at."""
        path = self.work_dir / rel
        refs: list[str] = []
        try:
            if path.suffix.lower() == ".css":
                text = path.read_text(encoding="utf-8", errors="replace")
                for raw in extract_css_urls(text):
                    local = self._resolve_local_asset(raw, rel)
                    if local:
                        refs.append(local[0])
                return refs
            soup = BeautifulSoup(path.read_bytes(), "html.parser")
        except OSError:
            return refs

        def add(raw: str | None) -> None:
            if not raw:
                return
            local = self._resolve_local_asset(raw, rel)
            if local:
                refs.append(local[0])

        for tag in soup.find_all("link", href=True):
            rels = {r.lower() for r in (tag.get("rel") or [])}
            if rels & LINK_ASSET_RELS:
                add(tag["href"])
        for tag in soup.find_all("a", href=True):
            add(tag["href"])
        for name, attrs in ASSET_URL_ATTRS.items():
            for tag in soup.find_all(name):
                for attr in attrs:
                    add(tag.get(attr))
        for name, attrs in SRCSET_ATTRS.items():
            for tag in soup.find_all(name):
                for attr in attrs:
                    value = tag.get(attr)
                    if value:
                        for raw in parse_srcset(value):
                            add(raw)
        for tag in soup.find_all(style=True):
            for raw in extract_css_urls(tag["style"]):
                add(raw)
        for style in soup.find_all("style"):
            for raw in extract_css_urls(style.get_text() or ""):
                add(raw)
        return refs

    def _refs_available(self, rel: str) -> bool:
        for ref in self._page_refs(rel):
            path = self.work_dir / ref
            if not path.is_file() and path.suffix.lower() not in HTML_EXTS:
                return False
        return True

    def _iframe_refs(self, rel: str) -> list[str]:
        path = self.work_dir / rel
        refs: list[str] = []
        try:
            soup = BeautifulSoup(path.read_bytes(), "html.parser")
        except OSError:
            return refs
        for tag in soup.find_all(["iframe", "frame"]):
            src = tag.get("src")
            if not src:
                continue
            local = self._resolve_local_asset(src, rel)
            if local:
                refs.append(local[0])
        return refs

    def prune_unreferenced_assets(self) -> int:
        return self._prune()

    def prune_unreferenced_images(self) -> int:
        return self._prune(only_images=True)

    def _is_image(self, path: Path) -> bool:
        return self._mime_for(path).startswith("image/")

    def _prune(self, only_images: bool = False) -> int:
        """Delete files no page or stylesheet points at any more.

        After inlining, a page carries its images and styles inside itself, so
        the loose copies left on disk would only pad the archive. With
        ``only_images`` the sweep leaves every other unreferenced file alone,
        which is what the no-images option needs outside single-file mode.
        """
        files = {
            path.relative_to(self.work_dir).as_posix(): path
            for path in self.work_dir.rglob("*")
            if path.is_file()
        }
        keep = {rel for rel in files if rel.lower().endswith(tuple(HTML_EXTS))}
        stack = list(keep)
        while stack:
            for ref in self._page_refs(stack.pop()):
                if ref in files and ref not in keep:
                    keep.add(ref)
                    stack.append(ref)
        removed = 0
        for rel, path in files.items():
            if rel in keep:
                continue
            if only_images and not self._is_image(path):
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    async def _inline_page(self, rel: str) -> None:
        path = self.work_dir / rel
        try:
            soup = BeautifulSoup(path.read_bytes(), "html.parser")
        except OSError:
            return
        await self._inline_soup(soup, rel, {rel})
        path.write_text(str(soup), encoding="utf-8")

    async def _inline_soup(self, soup, rel: str, seen_pages: set[str]) -> None:
        for iframe in list(soup.find_all("iframe", src=True)):
            local = self._resolve_local_asset(iframe["src"], rel)
            if not local:
                continue
            frame_rel, frame_path = local
            if frame_rel in self._shared_assets:
                iframe["src"] = posixpath.relpath(
                    frame_rel, posixpath.dirname(rel) or "."
                )
                continue
            if frame_path.suffix.lower() not in HTML_EXTS or frame_rel in seen_pages:
                continue
            try:
                frame_soup = BeautifulSoup(frame_path.read_bytes(), "html.parser")
            except OSError:
                continue
            await self._inline_soup(frame_soup, frame_rel, seen_pages | {frame_rel})
            self._add_srcdoc_base(frame_soup, frame_rel, rel)
            srcdoc = str(frame_soup)
            limit = max(0, int(self.config.single_file_shared_max_kb)) * 1024
            if (
                not self.config.single_file_shared
                and (limit <= 0 or len(srcdoc) > limit)
                and self._refs_available(frame_rel)
            ):
                # A large embedded document would repeat its scripts and fonts
                # in every page that frames it; keep the document as one file.
                iframe["src"] = posixpath.relpath(
                    frame_rel, posixpath.dirname(rel) or "."
                )
                continue
            iframe["srcdoc"] = srcdoc
            iframe.attrs.pop("src", None)

        for tag in list(soup.find_all("link", href=True)):
            rels = {r.lower() for r in (tag.get("rel") or [])}
            if "stylesheet" in rels and "alternate" not in rels:
                local = self._resolve_local_asset(tag["href"], rel)
                if not local:
                    continue
                css_rel, css_path = local
                if css_rel in self._shared_assets:
                    tag["href"] = posixpath.relpath(
                        css_rel, posixpath.dirname(rel) or "."
                    )
                    continue
                try:
                    css = css_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                css = await self._inline_css_text(css, css_rel, rel, set())
                style = soup.new_tag("style")
                if tag.get("media"):
                    style["media"] = tag["media"]
                style["data-offline-inlined"] = "1"
                style.string = css
                tag.replace_with(style)
            elif rels & {"icon", "shortcut icon", "apple-touch-icon", "mask-icon"}:
                local = self._resolve_local_asset(tag["href"], rel)
                if local:
                    tag["href"] = self._inline_or_relative(local, rel)

        for style in soup.find_all("style"):
            if style.get("data-offline-inlined"):
                style.attrs.pop("data-offline-inlined", None)
                continue
            css = style.string if style.string is not None else style.get_text()
            if css:
                style.string = await self._inline_css_text(css, rel, rel, set())
        for tag in soup.find_all(style=True):
            tag["style"] = await self._inline_css_text(tag["style"], rel, rel, set())

        for name, attrs in ASSET_URL_ATTRS.items():
            for tag in soup.find_all(name):
                for attr in attrs:
                    value = tag.get(attr)
                    if not value:
                        continue
                    if name == "script":
                        if attr == "src":
                            self._inline_script(tag, value, rel)
                        continue
                    if name in ("iframe", "frame", "embed", "track", "audio"):
                        continue
                    if name == "video" and attr == "src":
                        continue
                    if name == "source":
                        parent = tag.find_parent(["picture", "video", "audio"])
                        if not parent or parent.name != "picture":
                            continue
                    if name == "use" and value.strip().startswith("#"):
                        continue
                    local = self._resolve_local_asset(value, rel)
                    if not local:
                        continue
                    tag[attr] = self._inline_or_relative(local, rel)

        for name, attrs in SRCSET_ATTRS.items():
            for tag in soup.find_all(name):
                if name == "source":
                    parent = tag.find_parent(["picture", "video", "audio"])
                    if not parent or parent.name != "picture":
                        continue
                chosen = None
                if name == "img" and tag.get("src"):
                    local = self._resolve_local_asset(tag["src"], rel)
                    if local:
                        chosen = self._inline_or_relative(local, rel)
                if chosen is None:
                    for attr in attrs:
                        value = tag.get(attr)
                        if not value:
                            continue
                        for part in value.split(","):
                            tokens = part.strip().split()
                            if not tokens:
                                continue
                            local = self._resolve_local_asset(tokens[0], rel)
                            chosen = self._inline_or_relative(local, rel) if local else tokens[0]
                            break
                        if chosen:
                            break
                for attr in attrs:
                    tag.attrs.pop(attr, None)
                if chosen:
                    if name == "img":
                        tag["src"] = chosen
                    else:
                        tag["srcset"] = chosen

    def _add_srcdoc_base(self, soup, frame_rel: str, page_rel: str) -> None:
        frame_dir = posixpath.dirname(frame_rel) or "."
        page_dir = posixpath.dirname(page_rel) or "."
        base_href = posixpath.relpath(frame_dir, page_dir)
        if base_href == ".":
            return
        if not base_href.endswith("/"):
            base_href += "/"
        root = soup.find("html") or soup
        head = soup.find("head")
        if head is None:
            head = soup.new_tag("head")
            root.insert(0, head)
        head.insert(0, soup.new_tag("base", href=base_href))

    def _inline_script(self, tag, value: str, page_rel: str) -> None:
        type_attr = (tag.get("type") or "").lower().strip()
        if type_attr == "module":
            return
        if type_attr and "javascript" not in type_attr and type_attr not in (
            "text/ecmascript",
            "application/ecmascript",
        ):
            return
        local = self._resolve_local_asset(value, page_rel)
        if not local:
            return
        script_rel, script_path = local
        if script_rel in self._shared_assets:
            return
        try:
            if script_path.stat().st_size > self._max_bytes:
                return
            data = script_path.read_bytes()
        except OSError:
            return
        tag["src"] = "data:text/javascript;base64," + base64.b64encode(data).decode("ascii")
        tag.attrs.pop("integrity", None)
        tag.attrs.pop("crossorigin", None)

    async def _inline_css_text(
        self, css: str, css_rel: str, page_rel: str, seen: set[str]
    ) -> str:
        if css_rel in seen:
            return ""
        seen.add(css_rel)
        css = re.sub(r"^\s*@charset[^;]+;", "", css, flags=re.I)

        parts: list[str] = []
        position = 0
        for match in CSS_IMPORT_RE.finditer(css):
            parts.append(css[position : match.start()])
            raw = match.group(2).strip()
            media = (match.group(3) or "").strip()
            local = self._resolve_local_asset(raw, css_rel)
            if not local:
                parts.append(match.group(0))
            else:
                imported_rel, imported_path = local
                if imported_rel in self._shared_assets:
                    parts.append(match.group(0))
                    position = match.end()
                    continue
                try:
                    imported = imported_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    parts.append(match.group(0))
                else:
                    imported = re.sub(r"@charset[^;]+;", "", imported, flags=re.I)
                    imported = await self._inline_css_text(imported, imported_rel, page_rel, seen)
                    if media and not media.lower().startswith(("layer", "supports")):
                        parts.append(f"@media {media} {{\n{imported}\n}}")
                    else:
                        parts.append(imported)
            position = match.end()
        parts.append(css[position:])
        css = "".join(parts)

        parts = []
        position = 0
        for match in CSS_REF_RE.finditer(css):
            if match.group("import") is not None:
                continue
            raw = (match.group("u") or "").strip()
            parts.append(css[position : match.start()])
            if not raw or raw.startswith(SKIP_SCHEMES) or raw.startswith("#"):
                parts.append(match.group(0))
            else:
                local = self._resolve_local_asset(raw, css_rel)
                if local:
                    parts.append(f'url("{self._inline_or_relative(local, page_rel)}")')
                else:
                    parts.append(match.group(0))
            position = match.end()
        parts.append(css[position:])
        return "".join(parts)

    def _resolve_local_asset(self, raw: str, from_rel: str) -> tuple[str, Path] | None:
        raw = raw.strip().strip("\"'")
        if not raw or raw.startswith(("#", *SKIP_SCHEMES)) or raw.startswith("//"):
            return None
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw):
            return None
        parts = urlsplit(raw)
        path = unquote(parts.path)
        candidates: list[str] = []
        if path:
            if path.startswith("/"):
                candidates.append(path.lstrip("/"))
            else:
                candidates.append(
                    posixpath.normpath(posixpath.join(posixpath.dirname(from_rel), path))
                )
                candidates.append(posixpath.normpath(path))
        root = self.work_dir.resolve()
        for candidate in candidates:
            if candidate in ("", ".", "..") or candidate.startswith("../"):
                continue
            target = (self.work_dir / candidate).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                continue
            if target.is_file():
                return candidate, target

        base = self._base_url_for(from_rel)
        if base:
            absolute = urljoin(base, raw)
            key = normalize_url(absolute)
            local = self.url_to_local.get(key) or self.cache_map.get(key)
            if local:
                target = self.work_dir / local
                if target.is_file():
                    return local, target
        return None

    def _mime_for(self, path: Path) -> str:
        return (
            mimetypes.guess_type(path.name)[0]
            or MIME_OVERRIDES.get(path.suffix.lower())
            or "application/octet-stream"
        )

    def _is_inlineable(self, path: Path) -> bool:
        mime = self._mime_for(path)
        return mime.startswith(("image/", "font/")) or mime in FONT_MIMES

    def _data_uri(self, path: Path) -> str:
        key = str(path)
        cached = self._data_uri_cache.get(key)
        if cached:
            return cached
        data = path.read_bytes()
        uri = f"data:{self._mime_for(path)};base64,{base64.b64encode(data).decode('ascii')}"
        self._data_uri_cache[key] = uri
        return uri

    def _inline_or_relative(self, local: tuple[str, Path], page_rel: str) -> str:
        asset_rel, asset_path = local
        if asset_rel in self._shared_assets:
            return posixpath.relpath(asset_rel, posixpath.dirname(page_rel) or ".")
        try:
            if asset_path.stat().st_size <= self._max_bytes and self._is_inlineable(asset_path):
                return self._data_uri(asset_path)
        except OSError:
            pass
        return posixpath.relpath(asset_rel, posixpath.dirname(page_rel) or ".")


async def inline_archive(host) -> None:
    """Inline a finished archive for a host that does not subclass this mixin."""
    await SingleFileInliner(host).inline_single_file_pages()


def prune_unreferenced_assets(host) -> int:
    """Drop loose assets a host no longer references after inlining."""
    return SingleFileInliner(host)._prune()


def prune_unreferenced_images(host) -> int:
    """Drop image files a host no longer references after stubbing them out."""
    return SingleFileInliner(host)._prune(only_images=True)
