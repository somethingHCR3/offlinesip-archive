"""Image size sniffing and same-size SVG placeholders.

Both crawl engines use these helpers for the "no images" option: an image is
replaced by a plain grey rectangle whose width and height match the original.
"""

from __future__ import annotations

import base64
import posixpath
import re
import struct
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, unquote_to_bytes, urlsplit

SKIP_PREFIXES = (
    "#",
    "data:",
    "mailto:",
    "tel:",
    "javascript:",
    "blob:",
    "about:",
    "ftp:",
    "file:",
)
PLACEHOLDER_FILL = "#d0d0d0"
MAX_DIMENSION = 100_000
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _positive(width: int, height: int) -> tuple[int, int] | None:
    if width <= 0 or height <= 0:
        return None
    return min(width, MAX_DIMENSION), min(height, MAX_DIMENSION)


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    index = 2
    length = len(data)
    while index + 4 <= length:
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker == 0xFF:
            index += 1
            continue
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        segment = struct.unpack(">H", data[index + 2 : index + 4])[0]
        if segment < 2:
            break
        is_sof = 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC)
        if is_sof and index + 9 <= length:
            height, width = struct.unpack(">HH", data[index + 5 : index + 9])
            return _positive(width, height)
        index += 2 + segment
    return None


def _webp_dimensions(data: bytes) -> tuple[int, int] | None:
    chunk = data[12:16]
    if chunk == b"VP8X" and len(data) >= 30:
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
        return _positive(width, height)
    if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
        width = int.from_bytes(data[26:28], "little") & 0x3FFF
        height = int.from_bytes(data[28:30], "little") & 0x3FFF
        return _positive(width, height)
    if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        bits = int.from_bytes(data[21:25], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return _positive(width, height)
    return None


def _svg_length(value: str | None) -> int | None:
    if not value:
        return None
    match = re.match(r"^\s*([0-9]*\.?[0-9]+)\s*(px|pt|pc|mm|cm|in)?\s*$", value, re.I)
    if not match:
        return None
    number = float(match.group(1))
    unit = (match.group(2) or "").lower()
    factor = {
        "": 1.0,
        "px": 1.0,
        "pt": 96.0 / 72.0,
        "pc": 16.0,
        "mm": 96.0 / 25.4,
        "cm": 96.0 / 2.54,
        "in": 96.0,
    }[unit]
    return max(1, round(number * factor))


def _svg_dimensions(data: bytes) -> tuple[int, int] | None:
    head = data[:200_000].decode("utf-8", "ignore")
    match = re.search(r"<svg\b[^>]*>", head, re.I | re.S)
    if not match:
        return None
    tag = match.group(0)

    def attr(name: str) -> str | None:
        found = re.search(rf'\b{name}\s*=\s*["\']\s*([^"\']+?)\s*["\']', tag, re.I)
        return found.group(1) if found else None

    width = _svg_length(attr("width"))
    height = _svg_length(attr("height"))
    if width and height:
        return _positive(width, height)

    viewbox = attr("viewBox")
    if viewbox:
        parts = re.split(r"[\s,]+", viewbox.strip())
        if len(parts) == 4:
            try:
                view_width = float(parts[2])
                view_height = float(parts[3])
            except ValueError:
                view_width = view_height = 0
            if view_width > 0 and view_height > 0:
                return _positive(round(view_width), round(view_height))

    if width and not height:
        return _positive(width, width)
    if height and not width:
        return _positive(height, height)
    return None


def image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Read the pixel size of a PNG, JPEG, GIF, WebP, BMP, ICO, AVIF or SVG."""
    if len(data) >= 24 and data.startswith(b"\x89PNG\r\n\x1a\n"):
        return _positive(*struct.unpack(">II", data[16:24]))
    if len(data) >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
        return _positive(*struct.unpack("<HH", data[6:10]))
    if data.startswith(b"\xff\xd8"):
        return _jpeg_dimensions(data)
    if len(data) >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return _webp_dimensions(data)
    if len(data) >= 26 and data[:2] == b"BM":
        width = struct.unpack("<i", data[18:22])[0]
        height = struct.unpack("<i", data[22:26])[0]
        return _positive(abs(width), abs(height))
    if len(data) >= 22 and data[:4] == b"\x00\x00\x01\x00":
        width = data[6] or 256
        height = data[7] or 256
        return _positive(width, height)
    if data[4:8] == b"ftyp" and (b"avif" in data[8:32] or b"avis" in data[8:32]):
        index = data.find(b"ispe")
        if index != -1 and index + 16 <= len(data):
            width = int.from_bytes(data[index + 8 : index + 12], "big")
            height = int.from_bytes(data[index + 12 : index + 16], "big")
            return _positive(width, height)
    if b"<svg" in data[:4096].lower():
        return _svg_dimensions(data)
    return None


def placeholder_data_uri(width: int, height: int) -> str:
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">'
        f'<rect width="100%" height="100%" fill="{PLACEHOLDER_FILL}"/></svg>'
    )
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


@lru_cache(maxsize=4096)
def _placeholder_for_file(path: str, size: int, mtime_ns: int) -> str | None:
    del size, mtime_ns  # cache key only
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    dimensions = image_dimensions(data)
    return placeholder_data_uri(*dimensions) if dimensions else None


def placeholder_for_path(path: Path) -> str | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return _placeholder_for_file(str(path.resolve()), stat.st_size, stat.st_mtime_ns)


def resolve_local_path(work_dir: Path, raw: str, from_rel: str) -> Path | None:
    """Resolve an archive-relative reference to a file inside ``work_dir``."""
    raw = (raw or "").strip().strip("\"'")
    if not raw or raw.startswith(SKIP_PREFIXES) or raw.startswith("//"):
        return None
    if _SCHEME_RE.match(raw):
        return None
    path = unquote(urlsplit(raw).path)
    if not path:
        return None
    if path.startswith("/"):
        candidate = path.lstrip("/")
    else:
        candidate = posixpath.normpath(
            posixpath.join(posixpath.dirname(from_rel), path)
        )
    if candidate in ("", ".", "..") or candidate.startswith("../"):
        return None
    root = work_dir.resolve()
    target = (work_dir / candidate).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target if target.is_file() else None


IMAGE_EXTENSIONS = {
    ".avif", ".bmp", ".gif", ".ico", ".jpeg", ".jpg", ".png", ".svg",
    ".tif", ".tiff", ".webp",
}
FONT_EXTENSIONS = {".eot", ".otf", ".ttf", ".woff", ".woff2"}


def is_image_url(raw: str) -> bool:
    value = (raw or "").strip().lower()
    if value.startswith("data:"):
        return value.startswith("data:image/")
    path = urlsplit(value).path
    ext = posixpath.splitext(path)[1]
    if ext in FONT_EXTENSIONS:
        return False
    return ext in IMAGE_EXTENSIONS


_DATA_URI_RE = re.compile(r"^data:([^;,]+)?(;[^,]*)?,(.*)$", re.I | re.S)


def placeholder_for_data_uri(raw: str) -> str | None:
    match = _DATA_URI_RE.match((raw or "").strip())
    if not match:
        return None
    mime = (match.group(1) or "").lower()
    if mime and not mime.startswith("image/"):
        return None
    params = match.group(2) or ""
    payload = match.group(3)
    if ";base64" in params.lower():
        try:
            data = base64.b64decode(payload, validate=False)
        except (ValueError, TypeError):
            return None
    else:
        data = unquote_to_bytes(payload)
    dimensions = image_dimensions(data)
    return placeholder_data_uri(*dimensions) if dimensions else None


def placeholder_for_ref(work_dir: Path, raw: str, from_rel: str) -> str | None:
    stub = placeholder_for_data_uri(raw)
    if stub:
        return stub
    target = resolve_local_path(work_dir, raw, from_rel)
    return placeholder_for_path(target) if target else None


def _attr_pixels(tag, name: str) -> int | None:
    value = tag.get(name)
    if value is None:
        return None
    match = re.match(r"\s*(\d+)", str(value))
    if not match:
        return None
    return max(1, min(int(match.group(1)), MAX_DIMENSION))


def _fallback_dimensions(tag, default: tuple[int, int]) -> tuple[int, int]:
    width = _attr_pixels(tag, "width")
    height = _attr_pixels(tag, "height")
    if width and height:
        return width, height
    if width:
        return width, width
    if height:
        return height, height
    return default


def _replace_attr(
    tag,
    attr: str,
    work_dir: Path,
    page_rel: str,
    fallback: tuple[int, int] | None = None,
) -> bool:
    value = tag.get(attr)
    if not value:
        return False
    placeholder = placeholder_for_ref(work_dir, value, page_rel)
    if not placeholder and fallback:
        placeholder = placeholder_data_uri(*fallback)
    if not placeholder:
        return False
    tag[attr] = placeholder
    return True


def stub_images_in_soup(soup, work_dir: Path, page_rel: str) -> int:
    """Point every image reference in a parsed page at an SVG placeholder.

    Returns the number of ``<img>`` sources replaced.
    """
    replaced = 0

    # Scripts can still create image elements at runtime. Block those loads so
    # the page cannot fetch a real image after it is opened offline.
    if soup.head is not None:
        csp = soup.new_tag("meta")
        csp["http-equiv"] = "Content-Security-Policy"
        csp["content"] = "img-src data: blob:;"
        soup.head.insert(0, csp)
        style = soup.new_tag("style")
        style.string = 'img:not([src^="data:image/svg+xml"]){visibility:hidden!important}'
        soup.head.append(style)

    # A <picture> would otherwise keep loading its <source> candidates instead
    # of the placeholder on the <img>.
    for source in list(soup.find_all("source")):
        if source.find_parent("picture") is not None:
            source.decompose()

    for img in soup.find_all("img"):
        fallback = _fallback_dimensions(img, (100, 100))
        if _replace_attr(img, "src", work_dir, page_rel, fallback):
            replaced += 1
        for attr in ("srcset", "data-srcset", "sizes", "data-src", "data-original", "data-lazy-src"):
            img.attrs.pop(attr, None)

    for tag in soup.find_all("input"):
        if (tag.get("type") or "").lower() == "image":
            _replace_attr(tag, "src", work_dir, page_rel, _fallback_dimensions(tag, (16, 16)))

    for tag in soup.find_all("video"):
        _replace_attr(tag, "poster", work_dir, page_rel, _fallback_dimensions(tag, (100, 100)))

    icon_rels = {
        "icon",
        "shortcut icon",
        "apple-touch-icon",
        "apple-touch-icon-precomposed",
        "mask-icon",
    }
    for tag in soup.find_all("link", href=True):
        rels = {r.lower() for r in (tag.get("rel") or [])}
        if rels & icon_rels:
            _replace_attr(tag, "href", work_dir, page_rel, _fallback_dimensions(tag, (16, 16)))
        elif (tag.get("as") or "").lower() == "image" or "image_src" in rels:
            _replace_attr(tag, "href", work_dir, page_rel, _fallback_dimensions(tag, (16, 16)))
            tag.attrs.pop("imagesrcset", None)
            tag.attrs.pop("imagesizes", None)

    for tag in soup.find_all("object", data=True):
        value = tag.get("data") or ""
        if is_image_url(value):
            _replace_attr(tag, "data", work_dir, page_rel, _fallback_dimensions(tag, (100, 100)))

    for tag in soup.find_all("image"):
        fallback = _fallback_dimensions(tag, (100, 100))
        _replace_attr(tag, "href", work_dir, page_rel, fallback)
        _replace_attr(tag, "xlink:href", work_dir, page_rel, fallback)

    for meta in soup.find_all("meta", content=True):
        prop = (meta.get("property") or meta.get("name") or "").lower()
        if prop in {"og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src"}:
            meta["content"] = placeholder_data_uri(16, 16)

    return replaced
