"""Convert a SuperPSX scrape to Secret Stash Catalog v1."""

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit, unquote

regions = {"EUR": "EU", "EU": "EU", "USA": "US", "US": "US", "JPN": "JP", "JAPAN": "JP", "JP": "JP", "ASIA": "ASIA"}
version_pattern = r"(\d{1,3}(?:\.\d{1,3}){1,3})"
cusa_pattern = r"(?<![A-Z0-9])CUSA\d{5}(?!\d)"

def clean(value, limit):
    return re.sub(r"[\x00-\x1f\x7f<>\ufffd]", " ", value or "").strip()[:limit]

def source_url(raw):
    p = urlsplit(raw)
    if p.scheme != "https" or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+(?::\d{1,5})?", p.netloc, re.I):
        return None
    url = urlunsplit((p.scheme, p.netloc.lower(), quote(p.path or "/", safe="/%[]()!$&'*,;=+:@~-._"), quote(p.query, safe="/?%[]()!$&'*,;=+:@~-._"), ""))
    return url if len(url) <= 2000 else None

# This exact 1fichier download was confirmed as RAR5 on the PS4.
KNOWN_ARCHIVES = {("1fichier.com", "ih41r6idob62ceybx60h"): "rar"}


def password_candidates(value):
    candidates = (part.strip() for part in re.split(r"\s+or\s+", value or "", flags=re.I))
    return list(dict.fromkeys(
        part for part in candidates if part and clean(part, 100) == part
    ))[:3]


def download_source(url, password):
    source = {"access": "hoster", "urls": [url]}
    parsed = urlsplit(url)
    candidates = password_candidates(password)
    host = (parsed.hostname or "").removeprefix("www.")
    if host == "1fichier.com":
        source["host_passwords"] = list(dict.fromkeys(["SuperPSX", *candidates]))[:3]

    extension = re.search(r"\.(rar|zip|7z)(?:/file)?/?$", unquote(parsed.path), re.I)
    file_id = parsed.query.partition("&")[0]
    archive_format = extension[1].lower() if extension else KNOWN_ARCHIVES.get((host, file_id))
    if archive_format:
        source["archive"] = {"format": archive_format}
        if candidates:
            source["archive"]["passwords"] = candidates
    return source


def convert_catalog(data, reference=None):
    titles, claims, conflicts, stats = {}, {}, {}, Counter()
    reference_ids = {}
    for title_id, title in (reference or {}).get("titles", {}).items():
        for kind in ("game", "updates", "dlc"):
            for package in title.get(kind, []):
                for source in package["sources"]:
                    for url in source["urls"]:
                        reference_ids.setdefault(source_url(url), set()).add(title_id)

    for game in data["games"]:
        for version in game["versions"]:
            cusa = version["cusa"]
            if not cusa:
                matches = {match.upper() for file in version["files"] for url in file["urls"]
                           for match in re.findall(cusa_pattern, unquote(url), re.I)}
                if not matches:
                    matches = {title_id for file in version["files"] for url in file["urls"]
                               for title_id in reference_ids.get(source_url(url), ())
                               if re.fullmatch(cusa_pattern, title_id)}
                if len(matches) == 1:
                    cusa = matches.pop()
                    stats["inferred_id"] += 1
                else:
                    stats["missing_id_versions"] += 1
                    stats["missing_id_urls"] += sum(len(f["urls"]) for f in version["files"])
                    continue
            for file in version["files"]:
                name = file["name"] or "Game"
                note = file["note"] or ""
                combined = re.search(r"\bgame\s*(?:\+|&|with|[-–])\s*update", name, re.I)
                if re.fullmatch(r"game\s+info\s+fix", name.strip(), re.I):
                    kind = "updates"
                elif combined or re.match(r"^(?:base\s+)?game\b", name, re.I):
                    kind = "game"
                elif re.search(r"\bdlcs?\b|\badd[ -]?ons?\b", name, re.I) or re.match(r"^(?:language|audio|voice)\b", name, re.I):
                    kind = "dlc"
                elif re.search(r"\b(?:update|fix|backport|patch)s?\b", name, re.I):
                    kind = "updates"
                else:
                    kind = "game"
                sources = []
                for raw in file["urls"]:
                    url = source_url(raw)
                    if not url:
                        stats["invalid_urls"] += 1
                        continue
                    source_key = (cusa, url)
                    claim = (kind, name, note)
                    if source_key in claims:
                        stats["duplicate_urls"] += 1
                        if claims[source_key] != claim:
                            conflicts.setdefault(source_key, {claims[source_key]}).add(claim)
                        continue
                    sources.append(download_source(url, version["password"]))
                    claims[source_key] = claim
                if not sources:
                    continue
                title = titles.setdefault(cusa, {"info": {"name": clean(game["title"], 200) or cusa}})
                if region := regions.get(version["region"]):
                    title.setdefault("region", region)
                package = {"sources": sources}
                match = re.search(r"(?:\bupdate[\s_-]*v?\s*|\bv\s*)" + version_pattern, name, re.I)
                if match:
                    package["version"] = match[1]
                    if combined:
                        package["includes_update"] = match[1]
                if kind == "dlc":
                    package["name"] = clean(name, 200) or "DLC"
                elif re.search(r"\b(?:fix|backport)\b", f"{name} {note}", re.I):
                    package["backport"] = True
                if fw := re.fullmatch(r"(\d{1,2}\.\d{2})\+?", note.strip()):
                    package["min_fw"] = fw[1]
                if description := clean(" · ".join(filter(None, (name if name != "Game" else "", note))), 100):
                    package["note"] = description
                title.setdefault(kind, []).append(package)

    for (cusa, url), packages in sorted(conflicts.items()):
        labels = " / ".join(" · ".join(filter(None, claim)) for claim in sorted(packages))
        print(f"Skipped conflicting link for {cusa} ({labels}): {url}", file=sys.stderr)
    if conflicts:
        for cusa in {cusa for cusa, _ in conflicts}:
            title = titles[cusa]
            for kind in ("game", "updates", "dlc"):
                if kind not in title:
                    continue
                for package in title[kind]:
                    package["sources"] = [
                        source for source in package["sources"]
                        if (cusa, source["urls"][0]) not in conflicts
                    ]
                title[kind] = [package for package in title[kind] if package["sources"]]
                if not title[kind]:
                    del title[kind]
            if not any(kind in title for kind in ("game", "updates", "dlc")):
                del titles[cusa]
    stats["conflicting_urls"] = len(conflicts)
    return {"format": "secret-stash-catalog", "version": 1, "titles": titles}, stats


def catalog_json(catalog):
    return json.dumps(catalog, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("-o", "--output", type=Path, default=Path("SuperPSX-scraped.json"))
    parser.add_argument("--reference", type=Path, help="Optional catalog for matching missing title IDs by URL.")
    args = parser.parse_args()
    data = json.loads(args.input.read_text(encoding="utf-8"))
    reference = json.loads(args.reference.read_text(encoding="utf-8")) if args.reference else None
    catalog, stats = convert_catalog(data, reference)
    args.output.write_text(catalog_json(catalog), encoding="utf-8")
    print(f"{len(catalog['titles'])} titles. Conversion counts: {dict(stats)}")


if __name__ == "__main__":
    main()
