#!/usr/bin/env python3
"""Export the PS4 apps of PKG-Zone as a Secret Stash catalog.

The source is the public catalog the pkg-zone.com website loads (/api/v1/catalog). Each PS4 app becomes one title
with one package: its active PS4 release, downloaded through the website's own link
https://pkg-zone.com/download/ps4/<title ID>/latest. That link redirects to a signed download that is valid for a
few hours, so the catalog keeps the stable link and the redirect is followed when someone downloads. Only the
active release can be downloaded, which is why older releases are not in the catalog.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import quote, urljoin
from urllib.request import Request, urlopen

BASE = "https://pkg-zone.com"
CATALOG_URL = f"{BASE}/api/v1/catalog"
USER_AGENT = "Secret-Stash-Catalogs/1.0 (+https://github.com/secret-stash-catalogs/Secret-Stash-Catalogs)"
VALIDATOR = Path(__file__).with_name("superpsx_registry_validate.cjs")
# PKG-Zone user names (comma-separated) whose apps stay out of the catalog. Read from the environment, or else
# from .env next to this script, so the names themselves never appear in the repository.
EXCLUDE_VARIABLE = "PKGZONE_EXCLUDE_AUTHORS"

TITLE_ID = re.compile(r"[A-Z]{4}[0-9]{5}")
PKG_VERSION = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3}){0,3}")
FIRMWARE = re.compile(r"([0-9]{1,2}\.[0-9]{2})\+?")
URL = re.compile(r"https://[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+/[^\s<>\"\\^`{|}]*")
# What the registry refuses in text: control characters and < >. Descriptions may keep their line breaks.
UNSAFE_TEXT = re.compile(r"[\x00-\x1f\x7f<>�]")
UNSAFE_LINES = re.compile(r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f<>�]")


def clean(value, limit, lines=False):
    text = (UNSAFE_LINES if lines else UNSAFE_TEXT).sub(" ", value or "")
    if lines:
        text = re.sub(r"\n{3,}", "\n\n", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = text.strip()
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text


def min_firmware(pv):
    """'5.05+, PS5 SUPPORTED' -> '5.05'. The lowest PS4 firmware named on its own; None when there is none."""
    found = [match[1] for part in (pv or "").split(",") if (match := FIRMWARE.fullmatch(part.strip()))]
    return min(found, key=lambda fw: tuple(map(int, fw.split(".")))) if found else None


def active_release(item):
    """The PS4 release the /latest link serves: the active one, and of those the one the site calls latest."""
    releases = [r for r in item.get("releases", []) if r.get("console") == "ps4" and r.get("active")]
    latest = (item.get("latest") or {}).get("ps4") or {}
    matching = [r for r in releases if r.get("version") == latest.get("version")] or releases
    return max(matching, key=lambda r: r.get("date") or "", default=None)


def excluded_authors():
    value = os.environ.get(EXCLUDE_VARIABLE)
    env_file = Path(__file__).with_name(".env")
    if value is None and env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            key, _, rest = line.partition("=")
            if key.strip() == EXCLUDE_VARIABLE:
                value = rest.strip().strip("\"'")
    return {name.strip().casefold() for name in (value or "").split(",") if name.strip()}


def convert_catalog(data, exclude=frozenset()):
    titles, stats = {}, Counter()
    for item in data["items"]:
        title_id = item.get("titleId") or ""
        names = {(item.get("author") or "").strip().casefold(), ((item.get("user") or {}).get("username") or "").strip().casefold()}
        if names & exclude:
            stats["excluded_author"] += 1
            continue
        if "ps4" not in item.get("consoles", []):
            stats["ps5_only"] += 1
            continue
        if not TITLE_ID.fullmatch(title_id):
            stats["invalid_title_id"] += 1
            continue
        release = active_release(item)
        if not release:
            stats["no_active_release"] += 1
            continue

        package = {"sources": [{"access": "direct", "urls": [f"{BASE}/download/ps4/{quote(title_id)}/latest"]}]}
        version = (release.get("version") or "").strip()
        if PKG_VERSION.fullmatch(version):
            package["version"] = version
        elif version:
            package["note"] = clean(f"Version {version}", 100)
            stats["version_as_note"] += 1
        if fw := min_firmware(release.get("pv")):
            package["min_fw"] = fw
        else:
            stats["no_min_fw"] += 1
        if isinstance(release.get("size"), int) and release["size"] > 0:
            package["size"] = release["size"]

        info = {
            "name": clean(item.get("name"), 200) or title_id,
            "type": "game" if item.get("category") == "game" else "app",
        }
        if description := clean(item.get("description"), 4000, lines=True):
            info["description"] = description
        if publisher := clean(item.get("author"), 100):
            info["publisher"] = publisher
        if genre := clean(item.get("categoryLabel"), 40):
            info["genres"] = [genre]
        cover = urljoin(BASE + "/", quote(item.get("cover") or "", safe="/%"))
        if item.get("cover") and URL.fullmatch(cover) and len(cover) <= 2000:
            info["cover_url"] = cover

        titles[title_id] = {"info": info, "game": [package]}
        stats[info["type"]] += 1
    return {"format": "secret-stash-catalog", "version": 1, "titles": dict(sorted(titles.items()))}, stats


def catalog_json(catalog):
    return json.dumps(catalog, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def fetch_catalog():
    request = Request(CATALOG_URL, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(request, timeout=60) as response:
        return json.load(response)


def validate_catalog(path):
    subprocess.run(
        ["node", "-e", """
const fs = require('node:fs');
const { validateCatalog } = require(process.argv[1]);
const result = validateCatalog(fs.readFileSync(process.argv[2], 'utf8'));
if (!result.ok) {
    for (const { path, message } of result.errors) console.error(path + ': ' + message);
    if (result.moreErrors) console.error('Additional validation errors: ' + result.moreErrors);
    process.exitCode = 1;
} else console.log('Validated ' + result.titles + ' titles: ' + JSON.stringify(result.counts));
""", str(VALIDATOR.resolve()), str(path)],
        check=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-o", "--output", type=Path, default=Path("PKG-Zone.json"))
    parser.add_argument("--input", type=Path, help="A saved copy of /api/v1/catalog instead of fetching it.")
    parser.add_argument("--no-validate", action="store_true", help="Skip the registry validator (needs Node.js).")
    args = parser.parse_args()

    data = json.loads(args.input.read_text(encoding="utf-8")) if args.input else fetch_catalog()
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        sys.exit("The PKG-Zone catalog has no item list; its format may have changed.")
    exclude = excluded_authors()
    if not exclude:
        print(f"Note: {EXCLUDE_VARIABLE} is not set; no authors are excluded.", file=sys.stderr)
    catalog, stats = convert_catalog(data, exclude)
    if not catalog["titles"]:
        sys.exit("The PKG-Zone catalog gave no PS4 titles; not replacing the output.")

    temporary = args.output.with_name(args.output.name + ".tmp")
    temporary.write_text(catalog_json(catalog), encoding="utf-8")
    try:
        if not args.no_validate:
            validate_catalog(temporary)
        temporary.replace(args.output)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"{len(catalog['titles'])} titles from {len(data['items'])} PKG-Zone items. Counts: {dict(stats)}")


if __name__ == "__main__":
    main()
