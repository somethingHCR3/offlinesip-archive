#!/usr/bin/env python3
"""Build latest.zip from config.json and URLs.txt for GitHub Actions."""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
import time
from dataclasses import fields
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "backend"))

from browser_engine import BrowserEngine, browser_available  # noqa: E402
from crawler import (  # noqa: E402
    CrawlConfig,
    Crawler,
    normalize_exclude_patterns,
    normalize_url,
)

CONFIG_ALIASES = {
    "exclude_paths": "exclude_patterns",
    "include_paths": "include_patterns",
}
CONFIG_FIELDS = {field.name: field for field in fields(CrawlConfig)}
TRUE_VALUES = {"1", "true", "yes", "on"}


def fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


def load_config(path: Path) -> tuple[CrawlConfig, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        fail(f"{path} does not exist.")
    except json.JSONDecodeError as exc:
        fail(f"{path} is not valid JSON: {exc}")

    if not isinstance(data, dict):
        fail(f"{path} must contain a JSON object.")

    engine = str(data.pop("engine", "browser")).strip().lower()
    if engine not in {"browser", "static"}:
        fail('config "engine" must be "browser" or "static".')

    unknown = sorted(
        key for key in data if CONFIG_ALIASES.get(key, key) not in CONFIG_FIELDS
    )
    if unknown:
        fail(f"unknown config option(s): {', '.join(unknown)}")

    options: dict[str, object] = {}
    for key, value in data.items():
        name = CONFIG_ALIASES.get(key, key)
        default = CONFIG_FIELDS[name].default
        if name in {"exclude_patterns", "include_patterns"}:
            if not isinstance(value, (list, tuple, str)):
                fail(f'config "{key}" must be a string or a list of strings.')
            options[name] = tuple(normalize_exclude_patterns(value))
        elif isinstance(default, bool):
            if isinstance(value, str):
                value = value.strip().lower() in TRUE_VALUES
            options[name] = bool(value)
        elif isinstance(default, int):
            try:
                options[name] = int(value)
            except (TypeError, ValueError):
                fail(f'config "{key}" must be an integer.')
        elif isinstance(default, float):
            try:
                options[name] = float(value)
            except (TypeError, ValueError):
                fail(f'config "{key}" must be a number.')
        elif name == "user_agent":
            options[name] = str(value).strip() or None if value is not None else None
        else:
            options[name] = value

    config = CrawlConfig(**options)
    if config.run_js.strip() and engine != "browser":
        fail('config "run_js" requires "engine": "browser".')
    return config, engine


def load_urls(path: Path) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        fail(f"{path} does not exist.")

    urls: list[str] = []
    invalid: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        normalized = normalize_url(line)
        if not normalized:
            invalid.append(line)
        elif normalized not in urls:
            urls.append(normalized)

    if invalid:
        print(f"warning: ignored invalid URL(s): {', '.join(invalid)}", file=sys.stderr)
    if not urls:
        fail(f"{path} does not contain any valid http(s) URLs.")
    return urls


def make_crawler(config: CrawlConfig, engine: str, work_dir: Path, on_event):
    if engine == "static":
        return Crawler(config, work_dir, on_event)
    if not browser_available():
        fail('the browser engine is not available; use "engine": "static".')
    return BrowserEngine(config, work_dir, on_event)


async def build_archive(urls: list[str], config: CrawlConfig, engine: str, out: Path) -> None:
    work_dir = Path(tempfile.mkdtemp(prefix="offlinesip-"))
    started = time.monotonic()
    last_percent = [-1]

    def on_event(event: dict) -> None:
        if event.get("type") == "log":
            message = str(event.get("message") or "").strip()
            if message:
                print(message, flush=True)
        elif event.get("type") == "progress" and event.get("current"):
            print(str(event["current"]), flush=True)

    def on_package_progress(done: int, total: int) -> None:
        percent = int(done * 100 / total) if total else 0
        if percent >= last_percent[0] + 10:
            last_percent[0] = percent
            print(f"Packaging: {percent}%", flush=True)

    try:
        crawler = make_crawler(config, engine, work_dir, on_event)
        print(f"Archiving {len(urls)} URL(s) with the {engine} engine...", flush=True)
        await crawler.run(urls)
        if crawler.cancelled:
            fail("archive was cancelled.")
        out.parent.mkdir(parents=True, exist_ok=True)
        stats = await asyncio.to_thread(
            crawler.build_zip,
            urls,
            out,
            time.monotonic() - started,
            on_package_progress,
        )
        size = out.stat().st_size
        print(
            f"Wrote {out} ({size / (1024 * 1024):.1f} MB, {stats.entries} entries).",
            flush=True,
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--urls", type=Path, default=ROOT / "URLs.txt")
    parser.add_argument("--out", type=Path, default=ROOT / "public" / "latest.zip")
    args = parser.parse_args()

    config, engine = load_config(args.config)
    urls = load_urls(args.urls)
    asyncio.run(build_archive(urls, config, engine, args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
