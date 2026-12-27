"""Chromium-backed mirror engine.

The browser loads each page, waits for the rendered page and its lazy assets to
settle, captures the responses the page actually makes, then follows links to
the requested depth.
"""

from __future__ import annotations

import asyncio
import hashlib
import heapq
import posixpath
import re
import shutil
import time
from collections import deque
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from playwright.async_api import (
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

from archive_engine import ArchiveEngine
from crawler import (
    ASSET_WEIGHT,
    EXT_BY_TYPE,
    HTML_EXTS,
    MAX_REL_PATH,
    SKIP_SCHEMES,
    CrawlCancelled,
    CrawlConfig,
    effective_port,
    is_excluded_url,
    is_included_url,
    normalize_url,
    sanitize_component,
    site_key,
)

PAGE_EXTS = {
    ".html",
    ".htm",
    ".xhtml",
    ".shtml",
    ".php",
    ".asp",
    ".aspx",
    ".jsp",
    ".jspx",
    ".cgi",
    ".pl",
    ".do",
    ".action",
}
CHROMIUM_NAMES = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable")
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
)
TRACKER_HOSTS = {
    "2o7.net",
    "360yield.com",
    "adnxs.com",
    "adroll.com",
    "adsafeprotected.com",
    "adsrvr.org",
    "amazon-adsystem.com",
    "bidswitch.net",
    "casalemedia.com",
    "chartbeat.com",
    "cxense.com",
    "criteo.com",
    "demdex.net",
    "doubleclick.net",
    "doubleverify.com",
    "emp.bbci.co.uk",
    "freewheel.tv",
    "google-analytics.com",
    "googlesyndication.com",
    "googletagmanager.com",
    "googletagservices.com",
    "gumgum.com",
    "hotjar.com",
    "id5-tech.io",
    "imasdk.googleapis.com",
    "imrworldwide.com",
    "indexexchange.com",
    "krxd.net",
    "moatads.com",
    "mybbc-analytics.files.bbci.co.uk",
    "omtrdc.net",
    "openx.net",
    "optimizely.com",
    "outbrain.com",
    "permutive.app",
    "piano.io",
    "privacy-mgmt.com",
    "pubmatic.com",
    "quantserve.com",
    "rubiconproject.com",
    "scorecardresearch.com",
    "secretivesponge.com",
    "segment.io",
    "sharethrough.com",
    "smartadserver.com",
    "speedcurve.com",
    "spotxchange.com",
    "springserve.com",
    "taboola.com",
    "teads.tv",
    "the-ozone-project.com",
    "tinypass.com",
    "tremorhub.com",
    "triplelift.com",
    "webcontentassessor.com",
    "yieldmo.com",
}


def is_tracker(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == domain or host.endswith("." + domain) for domain in TRACKER_HOSTS)


def chromium_path() -> str | None:
    for name in CHROMIUM_NAMES:
        path = shutil.which(name)
        if path:
            return path
    return None


def browser_available() -> bool:
    """True when the browser engine can really start a browser.

    The playwright package alone is not enough: images without the Chromium
    binary import fine and then fail on the first launch, so a host that only
    ships the fast engine reports itself as browser-capable and every job dies.
    """
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    return chromium_path() is not None


def is_probable_page(url: str) -> bool:
    path = urlsplit(url).path
    ext = posixpath.splitext(path)[1].lower()
    if not ext:
        return True
    return ext in HTML_EXTS or ext in PAGE_EXTS


def _hosts_match(a: str, b: str) -> bool:
    a = a.lower()
    b = b.lower()
    if a == b:
        return True
    return a.removeprefix("www.") == b.removeprefix("www.")


def same_site(a: str, b: str) -> bool:
    oa = effective_port(a)
    ob = effective_port(b)
    if not oa or not ob:
        return False
    if not _hosts_match(oa[0], ob[0]):
        return False
    if oa[1] == ob[1]:
        return True
    return oa[1] in (80, 443) and ob[1] in (80, 443)


# Measured cost of one rendered tab on real news sites. Used only to warn about
# settings that cannot fit in memory.
PAGE_MEMORY_MB = 250


def available_memory_mb() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


class NetworkIdle:
    """Track in-flight requests so a page can settle without a fixed sleep.

    Playwright's ``networkidle`` always costs 500 ms of quiet time. This waits
    for a much shorter gap, which is enough to catch the requests a page starts
    as it parses, and gives up at a timeout so a long-poll or a video stream
    cannot stall the crawl.
    """

    def __init__(self) -> None:
        self.inflight = 0
        self.last_change = time.monotonic()

    def request(self, *_args) -> None:
        self.inflight += 1
        self.last_change = time.monotonic()

    def finished(self, *_args) -> None:
        self.inflight = max(0, self.inflight - 1)
        self.last_change = time.monotonic()

    async def wait(self, quiet_s: float = 0.12, timeout_s: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.inflight == 0 and time.monotonic() - self.last_change >= quiet_s:
                return True
            await asyncio.sleep(0.03)
        return False


class BrowserEngine(ArchiveEngine):
    def __init__(self, config: CrawlConfig, work_dir: Path, on_event) -> None:
        super().__init__(config, work_dir, on_event)
        self.engine_label = "Chromium browser"
        self.index_subtitle = (
            "Captured from a real browser session, including the requests the page actually made."
        )
        self.rewrite_page_links = True

        self._page_queue: list[tuple[int, tuple[int, ...], int, str]] = []
        self._file_queue: deque[tuple[str, int]] = deque()
        self._queued: set[str] = set()
        self._visited_pages: set[str] = set()
        self._pages_started = 0
        self._active_pages = 0
        self._next_seq = 0
        self._limit_logged = False
        self._excluded_count = 0
        self._include_skipped = 0
        self._seen_resources: set[str] = set()
        self._page_count = 0
        self._file_count = 0
        self._resource_count = 0
        self._total_bytes = 0
        self._capture_tasks: set[asyncio.Task] = set()
        self._capture_sem = asyncio.Semaphore(max(1, config.concurrency))
        self._html_files: dict[str, str] = {}
        self._css_files: dict[str, str] = {}
        self._page_files: dict[str, str] = {}
        self._root_by_url: dict[str, str] = {}
        self._context = None
        self._browser = None
        self._playwright = None

    async def run(self, roots: list[str]) -> None:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        for junk in ("index.html", "manifest.json"):
            (self.work_dir / junk).unlink(missing_ok=True)

        self._root_by_url = {}
        usable_roots: list[str] = []
        for root in roots:
            key = normalize_url(root)
            if not key:
                continue
            if is_excluded_url(key, self.config.exclude_patterns) and (
                is_probable_page(root) or self.config.exclude_assets
            ):
                self._excluded_count += 1
                self.log(f"Skipping excluded starting URL {root}", "warn")
                continue
            self._root_by_url[key] = root
            usable_roots.append(root)
        if not usable_roots:
            raise RuntimeError("All starting URLs are excluded by the exclude paths.")
        self._queued.update(self._root_by_url)
        for index, root in enumerate(usable_roots):
            if is_probable_page(root):
                heapq.heappush(self._page_queue, (0, (index,), self._next_seq, root))
                self._next_seq += 1
            else:
                self._file_queue.append((root, 0))

        self.log(f"Loading {len(roots)} URL(s)")
        if self.config.run_js.strip():
            self.log("Running custom JavaScript on each page")
        self._warn_memory()

        async with async_playwright() as playwright:
            self._playwright = playwright
            executable = chromium_path()
            try:
                self._browser = await playwright.chromium.launch(
                    headless=True,
                    executable_path=executable,
                    args=[
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                        "--disable-blink-features=AutomationControlled",
                        f"--max-connections-per-host={max(6, self.config.page_concurrency)}",
                        # Parallel tabs are only useful if Chromium keeps them
                        # running: by default background tabs get throttled and
                        # their timers slow to once a second.
                        "--disable-renderer-backgrounding",
                        "--disable-backgrounding-occluded-windows",
                        "--disable-background-timer-throttling",
                        # Nothing here needs the browser's own background work.
                        "--disable-background-networking",
                        "--disable-component-update",
                        "--disable-sync",
                        "--disable-extensions",
                        "--disable-default-apps",
                        "--disable-breakpad",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--mute-audio",
                        "--hide-scrollbars",
                        "--metrics-recording-only",
                        "--disable-features=Translate,BackForwardCache,MediaRouter,"
                        "OptimizationHints,AcceptCHFrame,CalculateNativeWinOcclusion",
                    ],
                )
            except Exception as exc:  # noqa: BLE001 - install/browser problem
                raise RuntimeError(
                    "Could not start Chromium. Install Playwright and Chromium, then retry."
                ) from exc
            self._context = await self._browser.new_context(
                user_agent=self.config.user_agent or BROWSER_UA,
                viewport={
                    "width": self.config.viewport_width,
                    "height": self.config.viewport_height,
                },
                device_scale_factor=self.config.device_scale_factor,
                locale="en-US",
                color_scheme="light",
                service_workers="block",
                java_script_enabled=self.config.scripts,
                ignore_https_errors=True,
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            )
            self._context.set_default_timeout(30_000)
            self._context.set_default_navigation_timeout(45_000)
            if (
                self.config.block_trackers
                or self.config.exclude_patterns
                or self.config.include_assets
            ):
                await self._context.route("**/*", self._route_request)
            try:
                await self._crawl()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
            finally:
                await self._drain_capture_tasks(5)
                if self._context:
                    await self._context.close()
                if self._browser:
                    await self._browser.close()
                self._context = None
                self._browser = None

        if self.cancelled:
            raise CrawlCancelled()

        self.cache_map = dict(self.url_to_local)
        self.progress = max(self.progress, 91.0)
        self._emit(force=True)
        await self._rewrite_captured()
        if self.config.single_file:
            await self.inline_single_file_pages()
        self._refresh_stats()
        self._emit(force=True)
        if self.pages_done == 0 and self.assets_done == 0:
            raise RuntimeError("The browser did not capture any files. Check the URLs and try again.")

    # ------------------------------------------------------------------ crawl
    async def _crawl(self) -> None:
        workers = max(1, min(self.config.page_concurrency, self.config.max_pages))
        heartbeat = asyncio.create_task(self._heartbeat())
        try:
            results = await asyncio.gather(
                *(self._page_worker() for _ in range(workers)), return_exceptions=True
            )
        finally:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
        for result in results:
            if isinstance(result, Exception):
                self.log(f"A crawl worker stopped: {result}", "warn")

    async def _heartbeat(self) -> None:
        """Keep the progress bar moving while pages are still loading.

        Workers only reported progress when a page finished, so a batch of slow
        pages left the bar frozen at whatever the previous page reported.
        """
        while True:
            self._update_progress()
            await asyncio.sleep(0.25)

    def _claim_page(self) -> tuple[str, int, tuple[int, ...]] | None:
        while self._page_queue and not self.cancelled:
            if self._archive_full:
                if not self._archive_limit_logged:
                    self.log(
                        f"Archive size limit reached ({self.config.max_archive_mb} MB); "
                        "not following more links.",
                        "warn",
                    )
                    self._archive_limit_logged = True
                self._page_queue.clear()
                return None
            if self._pages_started >= self.config.max_pages:
                if not self._limit_logged:
                    self.log(
                        f"Page limit reached ({self.config.max_pages}); not following more links.",
                        "warn",
                    )
                    self._limit_logged = True
                self._page_queue.clear()
                return None
            depth, order, _, url = heapq.heappop(self._page_queue)
            if is_excluded_url(url, self.config.exclude_patterns):
                self._excluded_count += 1
                continue
            if depth > 0 and not is_included_url(url, self.config.include_patterns):
                self._include_skipped += 1
                continue
            if url in self._visited_pages:
                continue
            self._visited_pages.add(url)
            self._pages_started += 1
            self._active_pages += 1
            return url, depth, order
        return None

    async def _page_worker(self) -> None:
        while not self.cancelled:
            claimed = self._claim_page()
            if claimed:
                url, depth, order = claimed
                try:
                    await self._process_page(url, depth, order)
                finally:
                    self._active_pages -= 1
                    self._update_progress()
                if self.config.delay_ms > 0:
                    await asyncio.sleep(self.config.delay_ms / 1000)
                continue
            if self._active_pages == 0:
                if self._file_queue:
                    url, depth = self._file_queue.popleft()
                    try:
                        await self._fetch_file(url, depth)
                    finally:
                        self._update_progress()
                    continue
                break
            await asyncio.sleep(0.05)

    def _update_progress(self) -> None:
        # A page only counts as done once its assets are captured, so pages are
        # the honest unit here. Assets cannot be counted the same way: they are
        # discovered from the responses the page makes, and crediting them as
        # they arrive made a crawl of one finished page read as 80% done.
        done = self._page_count + ASSET_WEIGHT * self._file_count
        # Queued links beyond the page cap will never be crawled, so counting
        # them would leave the bar near zero until the queue is dropped.
        known_pages = min(
            max(self._pages_started, self._page_count) + len(self._page_queue),
            max(1, self.config.max_pages),
        )
        known = known_pages + ASSET_WEIGHT * (self._file_count + len(self._file_queue))
        if known:
            self.progress = max(self.progress, min(90.0, 90.0 * done / known))
        self.pages_done = self._page_count
        self.assets_done = self._resource_count
        self.bytes_total = self._total_bytes
        self._emit()

    async def _process_page(self, url: str, depth: int, order: tuple[int, ...]) -> None:
        self.current = url
        self.log(f"Loading {url}")
        self._emit(force=True)

        page = await self._context.new_page()
        idle = NetworkIdle()
        page.on("request", idle.request)
        page.on("requestfinished", idle.finished)
        page.on("requestfailed", idle.finished)
        page.on("response", lambda response: self._queue_capture(response, page))
        page.on("dialog", lambda dialog: asyncio.create_task(self._dismiss_dialog(dialog)))

        final_url = url
        status = 0
        html = ""
        try:
            response = await page.goto(url, wait_until="load", timeout=45_000)
            if response:
                status = response.status
            final_url = page.url or url
            if is_excluded_url(final_url, self.config.exclude_patterns):
                self._excluded_count += 1
                self.log(f"Skipping excluded page {final_url}", "warn")
                await page.close()
                return
            if depth > 0 and not is_included_url(final_url, self.config.include_patterns):
                self._include_skipped += 1
                self.log(f"Skipping page outside include paths {final_url}", "warn")
                await page.close()
                return
            await self._settle_page(page, url, idle)
            await self._run_custom_js(page, url)
            if self.config.settle_ms > 0:
                await page.wait_for_timeout(self.config.settle_ms)
            title = ""
            try:
                title = (await page.title()).strip()
            except PlaywrightError:
                pass
            if title:
                for candidate in (url, final_url):
                    key = normalize_url(candidate)
                    if key:
                        self.page_titles[key] = title
            if self.config.single_file:
                await self._freeze_used_images(page)
            await self._strip_lazy_attrs(page)
            await self._snapshot_cssom(page)
            html = await page.content()
            await self._drain_capture_tasks(15)
        except PlaywrightTimeoutError:
            self.log(f"Timed out waiting for {url}; keeping the current DOM.", "warn")
            final_url = page.url or url
            await self._settle_page(page, url, idle)
            await self._run_custom_js(page, url)
            try:
                title = (await page.title()).strip()
                if title:
                    for candidate in (url, final_url):
                        key = normalize_url(candidate)
                        if key:
                            self.page_titles[key] = title
                if self.config.single_file:
                    await self._freeze_used_images(page)
                await self._strip_lazy_attrs(page)
                await self._snapshot_cssom(page)
                html = await page.content()
            except PlaywrightError:
                html = ""
            await self._drain_capture_tasks(10)
        except PlaywrightError as exc:
            self.failures.append({"url": url, "error": str(exc)})
            self.log(f"Could not load {url}: {exc}", "warn")
            if not self.cancelled:
                # A link with no file extension can still return a download;
                # Chromium reports that as a navigation error.
                await self._fetch_file(url, depth)
            await self._drain_capture_tasks(5)
            await page.close()
            return

        if html and is_excluded_url(final_url, self.config.exclude_patterns):
            self._excluded_count += 1
            self.log(f"Skipping excluded page {final_url}", "warn")
            html = ""
        if html and depth > 0 and not is_included_url(final_url, self.config.include_patterns):
            self._include_skipped += 1
            self.log(f"Skipping page outside include paths {final_url}", "warn")
            html = ""

        try:
            if html:
                # Queue the page's links before it is counted as saved, so a
                # progress sample never sees a finished page with no work left.
                if depth < self.config.depth and not self.cancelled:
                    links = await self._extract_links(page)
                    self._enqueue_links(links, depth + 1, final_url, order)
                rel = self._save_page(final_url, html)
                key = normalize_url(url)
                final_key = normalize_url(final_url)
                if rel:
                    if key:
                        self.url_to_local[key] = rel
                    if final_key:
                        self.url_to_local[final_key] = rel
                original = self._root_by_url.get(key or "")
                if original:
                    self.root_targets[original] = final_url
                if status >= 400:
                    self.log(f"HTTP {status} for {url}; saved the error page.", "warn")
        finally:
            await page.close()

    def _warn_memory(self) -> None:
        available = available_memory_mb()
        if available is None:
            return
        needed = PAGE_MEMORY_MB * max(1, self.config.page_concurrency) + 500
        if needed > available:
            self.log(
                f"{self.config.page_concurrency} parallel pages need about {needed} MB "
                f"but only {available} MB is free; Chromium may be killed. "
                "Lower parallel pages to keep the crawl stable.",
                "warn",
            )

    async def _settle_page(self, page, url: str, idle: NetworkIdle) -> None:
        """Let the page finish the requests it starts while loading.

        Most pages need nothing beyond the document load: their images are
        ordinary ``src`` images that were fetched before the load event fired.
        Scrolling is only worth its cost when the page actually loads content
        on scroll, so the walk is skipped unless the markup shows lazy-loading
        signals. Native ``loading="lazy"`` images are switched to eager first,
        which fetches them without moving the viewport at all.
        """
        try:
            await page.wait_for_load_state("load", timeout=10_000)
        except PlaywrightTimeoutError:
            self.log(f"Page load did not settle quickly for {url}; continuing.", "warn")

        await idle.wait(quiet_s=0.12, timeout_s=3.0)

        try:
            await page.evaluate(
                """() => {
                    for (const el of document.querySelectorAll('img[loading="lazy"], iframe[loading="lazy"]')) {
                        el.loading = 'eager';
                    }
                }"""
            )
        except PlaywrightError:
            pass

        scrolled = await self._needs_scroll(page)
        if scrolled:
            await self._scroll_through(page, url)
            try:
                await page.wait_for_function(
                    "() => Array.from(document.images || []).every((img) => img.complete)",
                    timeout=self.config.image_timeout_ms,
                )
            except PlaywrightTimeoutError:
                self.log(
                    f"Some images did not finish loading on {url}; the page was still saved.",
                    "warn",
                )

        try:
            await page.evaluate(
                "() => document.fonts && document.fonts.ready ? document.fonts.ready.then(() => true) : true"
            )
        except PlaywrightError:
            pass

        await idle.wait(quiet_s=0.12, timeout_s=1.5)

    async def _run_custom_js(self, page, url: str) -> None:
        script = (self.config.run_js or "").strip()
        if not script:
            return
        wrapped = "async () => {\n" + script + "\nreturn undefined;\n}"
        try:
            await asyncio.wait_for(page.evaluate(wrapped), timeout=30)
        except asyncio.TimeoutError:
            self.log(f"Custom JavaScript timed out on {url}; saving the page anyway.", "warn")
        except PlaywrightError as exc:
            self.log(f"Custom JavaScript failed on {url}: {exc}", "warn")

    async def _needs_scroll(self, page) -> bool:
        """True when the page loads content as the viewport moves."""
        try:
            return bool(
                await page.evaluate(
                    """() => {
                        const marked = document.querySelector(
                            'img[data-src], img[data-srcset], source[data-srcset],' +
                            '[data-bg], [data-lazy], [data-background-image]'
                        );
                        if (marked) return true;
                        const html = document.documentElement ? document.documentElement.innerHTML : '';
                        return /IntersectionObserver|lazy-?load|lazyload/i.test(html);
                    }"""
                )
            )
        except PlaywrightError:
            return True

    async def _scroll_through(self, page, url: str) -> None:
        """Walk to the bottom in viewport-sized steps until the height stops growing.

        Each step waits two animation frames instead of a fixed delay: enough
        for an IntersectionObserver to fire and queue its request, without
        paying 70 ms per step.
        """
        try:
            viewport = page.viewport_size or {
                "width": self.config.viewport_width,
                "height": self.config.viewport_height,
            }
            step = max(400, int(viewport["height"] * 0.9))
            previous_height = -1
            steps = 0
            for _ in range(12):
                height = await page.evaluate(
                    """() => Math.max(
                        document.body ? document.body.scrollHeight : 0,
                        document.documentElement ? document.documentElement.scrollHeight : 0
                    )"""
                )
                if height <= previous_height + 4 or steps >= 120:
                    break
                previous_height = height
                y = 0
                while y < height and steps < 120:
                    await page.evaluate("(y) => window.scrollTo(0, y)", y)
                    await page.evaluate(
                        "() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))"
                    )
                    y += step
                    steps += 1
                await page.wait_for_timeout(120)
            await page.evaluate(
                "() => window.scrollTo(0, document.documentElement.scrollHeight)"
            )
            await page.wait_for_timeout(150)
        except PlaywrightError as exc:
            self.log(f"Could not finish scrolling {url}: {exc}", "warn")

    async def _strip_lazy_attrs(self, page) -> None:
        """Drop lazy-loading attributes once the real source is in place.

        A page that swaps ``data-src`` into ``src`` keeps the attribute, so the
        saved copy still carries a script that would point the image back at the
        original path when opened offline.
        """
        try:
            await page.evaluate(
                """() => {
                    for (const img of Array.from(document.images || [])) {
                        if (!img.getAttribute('src')) continue;
                        img.removeAttribute('data-src');
                        img.removeAttribute('data-srcset');
                        img.removeAttribute('data-lazy');
                        img.removeAttribute('data-original');
                    }
                    for (const el of document.querySelectorAll('[data-bg]')) {
                        if ((el.getAttribute('style') || '').includes('background')) {
                            el.removeAttribute('data-bg');
                        }
                    }
                }"""
            )
        except PlaywrightError:
            pass

    async def _freeze_used_images(self, page) -> None:
        """Keep only the srcset candidate the browser actually rendered.

        Responsive images can list many candidates; inlining all of them would
        bloat the page and pull images the user never saw. currentSrc is the
        candidate Chromium chose, so promote it to src and drop the rest.
        """
        try:
            await page.evaluate(
                """() => {
                    for (const img of Array.from(document.images || [])) {
                        const used = img.currentSrc || img.getAttribute('src') || '';
                        if (!used || used.startsWith('blob:') || used.startsWith('filesystem:')) {
                            continue;
                        }
                        img.setAttribute('src', used);
                        img.removeAttribute('srcset');
                        img.removeAttribute('data-srcset');
                    }
                    for (const picture of document.querySelectorAll('picture')) {
                        for (const source of picture.querySelectorAll('source')) {
                            source.remove();
                        }
                    }
                }"""
            )
        except PlaywrightError:
            pass

    async def _snapshot_cssom(self, page) -> None:
        """Serialize CSSOM rules that live only in JS-injected stylesheets.

        CSS-in-JS libraries such as styled-components use insertRule(), which
        does not change a style tag's textContent. page.content() would otherwise
        save empty style tags and the offline copy would render unstyled.
        """
        try:
            css = await page.evaluate(
                """() => {
                    const sheets = [...document.styleSheets];
                    if (document.adoptedStyleSheets) sheets.push(...document.adoptedStyleSheets);
                    const out = [];
                    for (const sheet of sheets) {
                        const owner = sheet.ownerNode;
                        if (owner && owner.tagName === 'LINK') continue;
                        if (owner && owner.tagName === 'STYLE' && owner.textContent.trim()) continue;
                        try {
                            for (const rule of sheet.cssRules) out.push(rule.cssText);
                        } catch (e) { /* cross-origin sheet */ }
                    }
                    return out.join('\\n');
                }"""
            )
            if not css:
                return
            await page.evaluate(
                """(css) => {
                    let tag = document.getElementById('__offline_cssom');
                    if (!tag) {
                        tag = document.createElement('style');
                        tag.id = '__offline_cssom';
                        document.head.appendChild(tag);
                    }
                    tag.textContent = css;
                }""",
                css,
            )
            await page.wait_for_timeout(250)
        except PlaywrightError:
            pass

    async def _route_request(self, route) -> None:
        request = route.request
        url = request.url
        if is_tracker(url):
            await route.abort()
            return
        is_navigation = request.resource_type in ("document", "subdocument")
        if is_excluded_url(url, self.config.exclude_patterns) and (
            is_navigation or self.config.exclude_assets
        ):
            self._excluded_count += 1
            await route.abort()
            return
        if (
            not is_navigation
            and self.config.include_assets
            and not is_included_url(url, self.config.include_patterns)
        ):
            self._include_skipped += 1
            await route.abort()
            return
        await route.continue_()

    async def _dismiss_dialog(self, dialog) -> None:
        try:
            await dialog.dismiss()
        except PlaywrightError:
            pass

    async def _extract_links(self, page) -> list[str]:
        try:
            hrefs = await page.eval_on_selector_all(
                "a[href], area[href]",
                """els => {
                    const items = els.map((el, index) => {
                        const rect = el.getBoundingClientRect();
                        return {
                            href: el.href,
                            top: rect.top + window.scrollY,
                            left: rect.left + window.scrollX,
                            area: rect.width * rect.height,
                            index,
                        };
                    }).filter(item => item.href);
                    const visible = items.filter(item => item.area > 0);
                    return (visible.length ? visible : items)
                        .sort((a, b) => (a.top - b.top) || (a.left - b.left) || (a.index - b.index))
                        .map(item => item.href);
                }""",
            )
        except PlaywrightError:
            return []
        return [href for href in hrefs if isinstance(href, str)]

    def _enqueue_links(
        self,
        links: list[str],
        depth: int,
        from_url: str,
        parent_order: tuple[int, ...],
    ) -> None:
        if depth > self.config.depth:
            return
        for index, raw in enumerate(links):
            url = normalize_url(raw)
            if not url or url in self._queued:
                continue
            page = is_probable_page(url)
            if is_excluded_url(url, self.config.exclude_patterns) and (
                page or self.config.exclude_assets
            ):
                self._excluded_count += 1
                continue
            if not is_included_url(url, self.config.include_patterns) and (
                page or self.config.include_assets
            ):
                self._include_skipped += 1
                continue
            if not same_site(url, from_url):
                continue
            self._queued.add(url)
            if page:
                heapq.heappush(
                    self._page_queue,
                    (depth, parent_order + (index,), self._next_seq, url),
                )
                self._next_seq += 1
            else:
                self._file_queue.append((url, depth))

    async def _fetch_file(self, url: str, depth: int) -> None:
        if self._archive_full:
            return
        key = normalize_url(url)
        if not key or key in self._seen_resources:
            return
        if (
            is_excluded_url(key, self.config.exclude_patterns)
            and self.config.exclude_assets
        ):
            self._excluded_count += 1
            return
        if (
            depth > 0
            and self.config.include_assets
            and not is_included_url(key, self.config.include_patterns)
        ):
            self._include_skipped += 1
            return
        if self._resource_count >= self.config.max_assets:
            return
        self._seen_resources.add(key)
        self.current = url
        self.log(f"Saving file {url}")
        self._emit(force=True)
        try:
            response = await self._context.request.get(url, timeout=45_000)
            if response.status >= 400:
                self.failures.append({"url": url, "error": f"HTTP {response.status}"})
                return
            final_url = response.url or url
            if (
                is_excluded_url(final_url, self.config.exclude_patterns)
                and self.config.exclude_assets
            ):
                self._excluded_count += 1
                self.log(f"Skipping excluded file {final_url}", "warn")
                return
            content_type = response.headers.get("content-type", "")
            length = response.headers.get("content-length")
            if length and int(length) > self._max_bytes:
                self.failures.append({"url": url, "error": "file too large"})
                self.log(f"Skipped {url}: larger than the file-size limit.", "warn")
                return
            body = await response.body()
            if len(body) > self._max_bytes:
                self.failures.append({"url": url, "error": "file too large"})
                return
            self._save_resource(response.url or url, body, content_type)
            self._file_count += 1
            original = self._root_by_url.get(key)
            if original:
                self.root_targets[original] = response.url or url
        except (PlaywrightError, ValueError) as exc:
            self.failures.append({"url": url, "error": str(exc)})
            self.log(f"Could not save {url}: {exc}", "warn")

    # --------------------------------------------------------------- capture
    def _queue_capture(self, response, page) -> None:
        task = asyncio.create_task(self._capture_response(response, page))
        self._capture_tasks.add(task)
        task.add_done_callback(self._capture_tasks.discard)

    async def _capture_response(self, response, page) -> None:
        async with self._capture_sem:
            if self.cancelled or self._archive_full:
                return
            url = response.url
            key = normalize_url(url)
            if not key or key in self._seen_resources:
                return
            request = response.request
            is_navigation = request.resource_type in ("document", "subdocument")
            if is_excluded_url(key, self.config.exclude_patterns) and (
                is_navigation or self.config.exclude_assets
            ):
                self._excluded_count += 1
                return
            if (
                not is_navigation
                and self.config.include_assets
                and not is_included_url(key, self.config.include_patterns)
            ):
                self._include_skipped += 1
                return
            content_type = response.headers.get("content-type", "")
            if is_navigation and response.frame == page.main_frame:
                # The rendered main document is saved with page.content().
                if "html" in content_type.lower() or not content_type:
                    return
            if response.status >= 400:
                return
            if self._resource_count >= self.config.max_assets:
                return
            if content_type.lower().startswith("text/event-stream"):
                return
            length = response.headers.get("content-length")
            if length:
                try:
                    if int(length) > self._max_bytes:
                        self._seen_resources.add(key)
                        self.failures.append({"url": url, "error": "file too large"})
                        self.log(f"Skipped {url}: larger than the file-size limit.", "warn")
                        return
                except ValueError:
                    pass
            self._seen_resources.add(key)
            try:
                body = await asyncio.wait_for(response.body(), timeout=30)
            except (PlaywrightError, asyncio.TimeoutError):
                return
            if not body or len(body) > self._max_bytes:
                return
            self._save_resource(url, body, content_type)

    async def _drain_capture_tasks(self, timeout: float) -> None:
        tasks = [task for task in self._capture_tasks if not task.done()]
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    # ----------------------------------------------------------------- paths
    def _unique_rel(self, base: str, url: str) -> str:
        if not (self.work_dir / base).exists():
            return base
        stem, ext = posixpath.splitext(base)
        digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:8]
        candidate = f"{stem}__{digest}{ext}"
        counter = 2
        while (self.work_dir / candidate).exists():
            candidate = f"{stem}__{digest}_{counter}{ext}"
            counter += 1
        return candidate

    def _fit(self, rel: str, url: str, components: list[str], root: str = "sites") -> str:
        """Keep mapped paths under the filesystem's limits."""
        if len(rel) <= MAX_REL_PATH:
            return rel
        digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:10]
        name = components[-1] if components else "index.html"
        return posixpath.join(root, site_key(url), "_deep", digest, name)

    def _query_suffix(self, parts) -> str:
        if not parts.query:
            return ""
        return "__q" + hashlib.md5(parts.query.encode("utf-8")).hexdigest()[:8]

    def _page_rel(self, url: str) -> str:
        parts = urlsplit(url)
        path = parts.path or "/"
        ext = posixpath.splitext(path)[1].lower()
        if path.endswith("/") or not ext:
            path = path.rstrip("/") + "/index.html"
        elif ext not in HTML_EXTS:
            path = path + ".html"
        base, page_ext = posixpath.splitext(path)
        path = base + self._query_suffix(parts) + page_ext
        components = [sanitize_component(part) for part in path.split("/") if part]
        base_rel = posixpath.join("sites", site_key(url), *components)
        return self._unique_rel(self._fit(base_rel, url, components), url)

    def _resource_rel(self, url: str, content_type: str) -> str:
        parts = urlsplit(url)
        path = parts.path or "/"
        ext = posixpath.splitext(path)[1].lower()
        if path.endswith("/") or not ext:
            ctype = content_type.split(";")[0].strip().lower()
            suffix = EXT_BY_TYPE.get(ctype)
            if not suffix:
                suffix = ".bin"
            path = path.rstrip("/") + "/index" + suffix
        base, resource_ext = posixpath.splitext(path)
        path = base + self._query_suffix(parts) + resource_ext
        components = [sanitize_component(part) for part in path.split("/") if part]
        base_rel = posixpath.join("_resources", site_key(url), *components)
        return self._unique_rel(self._fit(base_rel, url, components, "_resources"), url)

    def _save_page(self, url: str, html: str) -> str:
        rel = self._page_rel(url)
        target = self.work_dir / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._write_failure(rel, exc)
            return ""
        data = html.encode("utf-8")
        if self._total_bytes + len(data) > self._max_archive_bytes:
            self._archive_full = True
            if not self._archive_limit_logged:
                self.log(
                    f"Archive size limit reached ({self.config.max_archive_mb} MB); "
                    "skipping remaining files.",
                    "warn",
                )
                self._archive_limit_logged = True
        try:
            target.write_bytes(data)
        except OSError as exc:
            self._write_failure(rel, exc)
            return ""
        if rel not in self._page_files:
            self._page_count += 1
            self._total_bytes += len(data)
        self._page_files[rel] = url
        self._html_files[rel] = url
        self.local_to_url[rel] = url
        return rel

    def _save_resource(self, url: str, body: bytes, content_type: str) -> None:
        if self._archive_full or self._total_bytes + len(body) > self._max_archive_bytes:
            self._archive_full = True
            if not self._archive_limit_logged:
                self.log(
                    f"Archive size limit reached ({self.config.max_archive_mb} MB); "
                    "skipping remaining files.",
                    "warn",
                )
                self._archive_limit_logged = True
            return
        key = normalize_url(url)
        if not key:
            return
        existing = self.url_to_local.get(key)
        if existing and (self.work_dir / existing).is_file():
            return
        if self._resource_count >= self.config.max_assets:
            return
        rel = self._resource_rel(url, content_type)
        target = self.work_dir / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        except OSError as exc:
            self._write_failure(rel, exc)
            return
        self.url_to_local[key] = rel
        self.local_to_url[rel] = url
        self._resource_count += 1
        self._total_bytes += len(body)
        lower = content_type.lower()
        if "text/css" in lower or rel.lower().endswith(".css"):
            self._css_files[rel] = url
        elif "html" in lower or rel.lower().endswith(tuple(HTML_EXTS)):
            self._html_files[rel] = url

    # ------------------------------------------------------------- rewriting
    async def _resolve_ref(self, raw: str, base_url: str, from_rel: str) -> str | None:
        raw = raw.strip()
        if not raw or raw.startswith(("#", *SKIP_SCHEMES)):
            return None
        try:
            absolute = urljoin(base_url, raw)
        except ValueError:
            return None
        if not absolute.startswith(("http://", "https://")):
            return None
        key = normalize_url(absolute)
        if not key:
            return None
        target = self.url_to_local.get(key)
        if target and (self.work_dir / target).is_file():
            return posixpath.relpath(target, posixpath.dirname(from_rel) or ".")
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw) and not raw.startswith("//"):
            local_part = urlsplit(raw).path
            if local_part and not local_part.startswith("/"):
                candidate = posixpath.normpath(
                    posixpath.join(posixpath.dirname(from_rel), local_part)
                )
                if (self.work_dir / candidate).is_file():
                    return None
        return None

    def _refresh_stats(self) -> None:
        self.pages_done = self._page_count
        self.assets_done = self._resource_count
        total = 0
        for path in self.work_dir.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(self.work_dir).as_posix()
            if rel in ("index.html", "manifest.json"):
                continue
            total += path.stat().st_size
        self.bytes_total = total

    async def _rewrite_captured(self) -> None:
        sem = asyncio.Semaphore(max(1, self.config.concurrency))

        async def rewrite_html(rel: str, base: str) -> None:
            async with sem:
                await self._process_html(rel, base)

        async def rewrite_css(rel: str, base: str) -> None:
            async with sem:
                await self._process_css(rel, base)

        await asyncio.gather(
            *(rewrite_html(rel, base) for rel, base in list(self._html_files.items())),
            return_exceptions=True,
        )
        await asyncio.gather(
            *(rewrite_css(rel, base) for rel, base in list(self._css_files.items())),
            return_exceptions=True,
        )
