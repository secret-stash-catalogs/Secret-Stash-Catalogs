#!/usr/bin/env python3
"""Export SuperPSX PS4 listings as a Secret Stash catalog."""

import argparse
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup
from superpsx_secret_stash import catalog_json, convert_catalog


BASE = "https://www.superpsx.com"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CATALOGS = (
    f"{BASE}/category/ps4/ps4-games-free/",
    f"{BASE}/category/ps4/ps4-ported-games/",
)
CUSA = re.compile(r"\bCUSA\s*[-#]?\s*(\d{5})\b", re.I)
REGION = re.compile(
    r"\b(EUR|EU|EUROPE|USA|US|NA|ASIA|ASIAN|JPN|JP|JAPAN|KOR|KOREA|"
    r"CHN|CHINA|HK|HKG|RUS|RUSSIA|UK|AUS|AUSTRALIA|WORLD|GLOBAL|MULTI|ALL)\b",
    re.I,
)


def site_url(href, base=BASE):
    """Normalize both site hostnames and strip queries and fragments."""
    parts = urlsplit(urljoin(base, href))
    if parts.scheme in ("http", "https") and parts.netloc in ("superpsx.com", "www.superpsx.com"):
        return BASE + parts.path.rstrip("/") + "/"
    return None


def node_text(root, selector):
    node = root.select_one(selector)
    return node.get_text(" ", strip=True) or None if node else None


def version_rows(page, url):
    for block in page.select(".spsx-ver"):
        label = node_text(block, ".spsx-ver-t") or ""
        cusa = CUSA.search(label)
        region = REGION.search(CUSA.sub("", label))
        files = []
        fix_description = None
        for file in block.select(".spsx-file"):
            urls = {}
            for anchor in file.select("a[href]"):
                href = anchor["href"].strip()
                if not href or href.startswith("#"):
                    continue
                target = urljoin(url, href)
                parts = urlsplit(target)
                if parts.scheme in ("http", "https") and parts.netloc:
                    urls.setdefault(target, None)
            name = node_text(file, ".spsx-file-name")
            extra = node_text(file, ".spsx-file-extra") or ""
            if name == "Game Info Fix" and not urls and extra.startswith(
                "(Fixes update version number inside Information menu)"
            ):
                fix_description = extra
                continue
            if not urls:
                continue
            files.append({
                "name": name,
                "note": node_text(file, ".spsx-file-note"),
                "urls": list(urls),
            })
        if fix_description:
            fixes = [file for file in files if file["name"] == "Game Info Fix" and file["urls"]]
            if len(fixes) == 1:
                fix = fixes[0]
                fix["note"] = " · ".join(filter(None, (fix["note"], fix_description)))
        if not files:
            continue
        yield {
            "version": node_text(block, ".spsx-ver-n"),
            "label": label,
            "cusa": f"CUSA{cusa[1]}" if cusa else None,
            "region": region[1].upper() if region else None,
            "password": node_text(block, ".spsx-pass-v"),
            "source_url": url,
            "files": files,
        }


def catalog_entries(start, fetch, max_pages):
    page_url = start
    visited = set()
    while page_url and page_url not in visited:
        visited.add(page_url)
        page = fetch(page_url)
        items = page.select("article.item h2 a[href], article.item h3 a[href]")
        if not items:
            raise ValueError(f"No game listings found at {page_url}")
        for anchor in items:
            url = site_url(anchor["href"], page_url)
            if url:
                yield url
        if max_pages and len(visited) >= max_pages:
            break
        next_link = page.select_one("a.next.page-numbers[href], link[rel=next][href]")
        page_url = site_url(next_link["href"], page_url) if next_link else None


def scrape_game(url, fetch):
    page = fetch(url)
    meta = page.select_one('meta[property="og:title"]')
    title = node_text(page, "h1") or (meta.get("content") if meta else None)
    versions = list(version_rows(page, url))
    download_pages = {}
    direct_urls = {}
    for anchor in page.select(".spsx-ph-act a[href], .entry-content a[href], .spsx-mbuy a[href]"):
        is_download_button = (
            "spsx-cta-lg" in anchor.get("class", [])
            and anchor.get_text(" ", strip=True).casefold() == "download"
        )
        target = site_url(anchor["href"], url)
        if target and target != url and (is_download_button or urlsplit(target).path.startswith("/dll-")):
            download_pages.setdefault(target, None)
        elif is_download_button and not target:
            direct = urljoin(url, anchor["href"])
            if urlsplit(direct).scheme in ("http", "https"):
                direct_urls.setdefault(direct, None)

    if direct_urls:
        stats = {
            node_text(stat, ".spsx-stat-k"): node_text(stat, ".spsx-stat-v")
            for stat in page.select(".spsx-stat")
        }
        label = stats.get("Version") or stats.get("ID") or ""
        cusa = CUSA.search(label)
        region = REGION.search(stats.get("Region") or label)
        versions.append({
            "version": None,
            "label": label,
            "cusa": f"CUSA{cusa[1]}" if cusa else None,
            "region": region[1].upper() if region else None,
            "password": node_text(page, ".spsx-pass-v"),
            "source_url": url,
            "files": [{"name": "Game", "note": None, "urls": list(direct_urls)}],
        })
    errors = []
    for target in download_pages:
        try:
            download_page = fetch(target)
            rows = list(version_rows(download_page, target))
            if not rows:
                status = node_text(download_page, ".entry-content")
                if status and re.fullmatch(r"Uploading[.\s…]*", status, re.I):
                    continue
                raise ValueError("No recognizable version blocks")
            versions.extend(rows)
        except (OSError, ValueError) as exc:
            errors.append({"url": target, "error": str(exc)})

    if not versions and not errors and not download_pages:
        errors.append({"url": url, "error": "No recognizable version blocks or download page"})
    return {"title": title, "url": url, "versions": versions}, errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("urls", nargs="*", help="Game or download page URLs. Defaults to all catalog pages.")
    parser.add_argument("-o", "--output", type=Path, help="Output JSON file. Defaults to stdout.")
    parser.add_argument("--reference", type=Path, help="Optional Secret Stash catalog for resolving missing CUSA IDs.")
    parser.add_argument("--max-pages", type=int, help="Limit catalog pages per category for a test run.")
    parser.add_argument("--delay", type=float, default=1.0, help="Delay between requests in seconds.")
    args = parser.parse_args()
    if args.delay < 0 or (args.max_pages is not None and args.max_pages < 1):
        parser.error("--delay must be nonnegative and --max-pages must be at least 1")

    last_request = None

    def fetch(url):
        nonlocal last_request
        if last_request is not None:
            time.sleep(max(0, args.delay - (time.monotonic() - last_request)))
        last_request = time.monotonic()
        request = Request(url, headers={"User-Agent": USER_AGENT})
        with urlopen(request, timeout=25) as response:
            if not site_url(response.geturl()):
                raise ValueError("Redirect to an external website")
            return BeautifulSoup(response.read(), "html.parser")

    urls = {}
    errors = []
    for raw_url in args.urls:
        url = site_url(raw_url)
        if not url:
            parser.error(f"Not a SuperPSX URL: {raw_url}")
        urls.setdefault(url, None)
    if not urls:
        for catalog in CATALOGS:
            try:
                for url in catalog_entries(catalog, fetch, args.max_pages):
                    urls.setdefault(url, None)
            except (OSError, ValueError) as exc:
                errors.append({"url": catalog, "error": str(exc)})

    games = []
    for index, url in enumerate(urls, 1):
        if index == 1 or index % 25 == 0:
            print(f"Game page {index}/{len(urls)}", file=sys.stderr)
        try:
            game, page_errors = scrape_game(url, fetch)
            if game["versions"]:
                games.append(game)
            errors.extend(page_errors)
        except (OSError, ValueError) as exc:
            errors.append({"url": url, "error": str(exc)})

    data = {"games": games, "errors": errors}
    reference = json.loads(args.reference.read_text(encoding="utf-8")) if args.reference else None
    catalog, _ = convert_catalog(data, reference)
    output = catalog_json(catalog)
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    else:
        sys.stdout.write(output)
    for error in errors:
        print(f"{error['url']}: {error['error']}", file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
