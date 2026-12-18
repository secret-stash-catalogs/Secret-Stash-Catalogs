#!/usr/bin/env python3
"""Find Archive.org PKGs, read their PS4 metadata and build the catalog from what the packages contain."""

import argparse
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
import hashlib
import html
import http.client
import io
from itertools import islice
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
from threading import Condition
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from PIL import Image

from ps4_pkg_metadata import CONTENT_ID, TITLE_ID, VERSION, OutOfReach, inspect_pkg, read_background

ARCHIVE = "https://archive.org"
QUERY = (
    '((mediatype:software OR mediatype:data) AND (ps4 OR fpkg OR "PlayStation 4")) '
    'OR subject:PS4 OR subject:FPKG OR title:"PS4 PKG" OR format:PKG '
    'OR identifier:ps4* OR identifier:cusa*'
)
IDENTIFIER = re.compile(r"[a-zA-Z0-9_.-]+")
KINDS = {"game": 20, "updates": 200, "dlc": 500}
MAX_TITLES = 20000
MAX_SOURCES = 10
REGIONS = {"EP": "EU", "UP": "US", "JP": "JP", "HP": "ASIA", "KP": "KR"}
VALIDATOR = Path(__file__).with_name("superpsx_registry_validate.cjs")
ENV_FILE = Path(__file__).with_name(".env")  # local IA-S3 keys; ignored by git
INDEX_OVERLAP = timedelta(days=2)
# Only an explicit mention marks a backport; firmware differences are kept as metadata.
EXPLICIT_BACKPORT = {"filename", "changeinfo"}
# Seconds between the starts of two requests: the search and metadata API is asked gently, file reads go faster.
INTERVALS = {"api": 0.5, "download": 0.125}
# The first read of a PKG takes this much: the header and the entry table (which sits near 0x2A80). Archive.org
# serves a connection at tens of KB/s, so reading more up front costs more time than a second small request.
PREFIX = 16 * 1024
# Archive.org unpacks files from a ZIP or RAR without Range; read at most this much of such a stream. PARAM.SFO
# and the icon usually lie within the first megabyte; what lies further (a long changeinfo) is skipped.
STREAM_LIMIT = 4 * 1024 * 1024
ARCHIVES = (".zip", ".rar")
# Match Secret Stash and the registry, including full chroma for coloured text.
JPEG_QUALITY = 85
# Results of reading a file that never lead to a catalog entry.
UNAVAILABLE = "unavailable"
# A file whose read keeps failing (Archive.org times out or answers 5xx) is given up after this many scans.
# A ZIP or RAR member deep inside a large archive often cannot be unpacked by Archive.org in time at all.
FAILED, MAX_FAILURES = "failed", 3
# param.sfo categories of non-game applications (and their patches): video services, media players and the
# like; homebrew tools often use them too. PS2 classics (gdo) and ordinary games (gd) stay games.
APP_CATEGORIES = {"gdc", "gde", "gdk", "gdn", "gpc", "gpe", "gpk", "gpn"}
MISSING = "missing"
LISTING_ROW = re.compile(
    r'<tr><td><a href="(//archive\.org/download/[^"]+)">([^<]*)</a>.*?<td id="size">([0-9]+)</tr>')


class ArchivePaused(Exception):
    """The server requested a pause before any further requests."""


def is_archive_https(url):
    target = urlsplit(url)
    host = target.hostname or ""
    return (
        target.scheme == "https"
        and (host == "archive.org" or host.endswith(".archive.org"))
        and target.username is None
        and target.port in (443, None)
    )


class ArchiveRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, new_url):
        if not is_archive_https(new_url):
            raise URLError("Unexpected Archive.org redirect")
        return super().redirect_request(req, fp, code, msg, headers, new_url)


class ArchiveClient:
    def __init__(self, *, access_key="", secret_key=""):
        self.opener = build_opener(ArchiveRedirect())
        self.next_request = dict.fromkeys(INTERVALS, 0.0)
        self.request_gate = Condition()
        self.paused = False
        if bool(access_key) != bool(secret_key):
            raise ValueError("Set both IA_S3_ACCESS_KEY and IA_S3_SECRET_KEY, or leave both empty")
        if access_key and not all(
            re.fullmatch(r"[\x21-\x7e]+", key) and ":" not in key for key in (access_key, secret_key)
        ):
            raise ValueError("Invalid IA-S3 credentials")
        self.authorization = f"LOW {access_key}:{secret_key}" if access_key else None
        self.authenticated_urls = set()
        self.storage_urls = {}

    def wait_for_request(self, kind="api"):
        with self.request_gate:
            while not self.paused:
                delay = self.next_request[kind] - time.monotonic()
                if delay <= 0:
                    self.next_request[kind] = time.monotonic() + INTERVALS[kind]
                    return
                self.request_gate.wait(delay)
        raise ArchivePaused("Archive.org requested a pause")

    def delay_requests(self, delay):
        with self.request_gate:
            if delay is None:
                self.paused = True
                self.request_gate.notify_all()
            else:
                for kind in self.next_request:
                    self.next_request[kind] = max(self.next_request[kind], time.monotonic() + delay)

    def _headers(self, url, authenticated):
        headers = {
            "User-Agent": "Secret-Stash-Catalogs/1.0 (+https://github.com/secret-stash-catalogs/Secret-Stash-Catalogs)",
            "Accept-Encoding": "identity",
        }
        if authenticated:
            if not self.authorization or not is_archive_https(url):
                raise ValueError("IA-S3 authorization requires an Archive.org HTTPS URL")
            headers["Authorization"] = self.authorization
        return headers

    def _open(self, url, headers, timeout, kind):
        """Open a response, retrying network errors and asking for a pause when Archive.org wants one."""
        for attempt in range(3):
            self.wait_for_request(kind)
            try:
                return self.opener.open(Request(url, headers=headers), timeout=timeout)
            except HTTPError as error:
                retry_after = error.headers.get("Retry-After", "")
                error.close()
                delay = 0
                if retry_after:
                    try:
                        delay = int(retry_after) if retry_after.isdecimal() else (
                            parsedate_to_datetime(retry_after).timestamp() - time.time()
                        )
                    except (ValueError, OverflowError):
                        pass
                if (error.code == 429 and attempt == 2) or (error.code in {429, 503} and delay > 60):
                    self.delay_requests(None)
                    raise ArchivePaused("Archive.org requested a pause") from error
                if error.code not in {429, 500, 502, 503, 504} or attempt == 2:
                    raise
                self.delay_requests(max(delay, 2 ** attempt))
            except (URLError, OSError, http.client.HTTPException):
                if attempt == 2:
                    raise
                self.delay_requests(2 ** attempt)

    def _read(self, url, limit, byte_range=None, *, timeout=15, authenticated=False, canonical_url=None,
              kind="download"):
        headers = self._headers(url, authenticated)
        if byte_range:
            start, end, size = byte_range
            headers["Range"] = f"bytes={start}-{end}"
        for attempt in range(3):
            try:
                with self._open(url, headers, timeout, kind) as response:
                    if byte_range and (response.status != 206 or
                            response.headers.get("Content-Range") != f"bytes {start}-{end}/{size}" or
                            response.headers.get("Content-Encoding", "identity") != "identity"):
                        raise ValueError("Server returned an unexpected byte range")
                    data = response.read(limit + 1)
                    if len(data) > limit:
                        raise ValueError("Unexpected response length")
                    if byte_range and len(data) < limit:
                        # A connection that closes early is retried like other network errors.
                        raise http.client.IncompleteRead(data, limit - len(data))
                    if canonical_url:
                        storage_url = response.geturl()
                        if storage_url != canonical_url and is_archive_https(storage_url):
                            self.storage_urls[canonical_url] = storage_url
                    return data
            except HTTPError:
                raise
            except (http.client.HTTPException, OSError):
                # A connection that breaks while the body is read; opening already retried its own errors.
                if attempt == 2:
                    raise
                self.delay_requests(2 ** attempt)

    def _with_keys(self, url, fetch):
        """Run fetch(authenticated) anonymously first, and with the IA-S3 keys after HTTP 401 or 403."""
        if url in self.authenticated_urls:
            return fetch(True)
        try:
            return fetch(False)
        except HTTPError as error:
            if error.code not in {401, 403} or not self.authorization or not is_archive_https(url):
                raise
        result = fetch(True)
        self.authenticated_urls.add(url)
        return result

    def json(self, url, *, timeout=15):
        data = json.loads(self._read(url, 32 * 1024 * 1024, timeout=timeout, kind="api"))
        if not isinstance(data, dict) or data.get("error"):
            raise ValueError("Archive.org returned no metadata or reported an error")
        return data

    def text(self, url, *, limit=16 * 1024 * 1024, timeout=60):
        # Archive listings come from the storage servers, like file reads.
        return self._with_keys(url, lambda auth: self._read(
            url, limit, timeout=timeout, authenticated=auth, kind="download")).decode("utf-8", "replace")

    def range(self, url, offset, length, size):
        if not 0 <= offset < offset + length <= size:
            raise ValueError("Requested range lies outside the PKG")
        byte_range = (offset, offset + length - 1, size)
        storage_url = self.storage_urls.get(url)
        if storage_url:
            try:
                return self._read(storage_url, length, byte_range, authenticated=url in self.authenticated_urls)
            except HTTPError as error:
                if error.code not in {401, 403, 404, 410, 500, 502, 503, 504}:
                    raise
            except (URLError, OSError, http.client.HTTPException, ValueError):
                pass
            self.storage_urls.pop(url, None)
        return self._with_keys(url, lambda auth: self._read(
            url, length, byte_range, authenticated=auth, canonical_url=url))

    def stream(self, url, *, timeout=60):
        return self._with_keys(url, lambda auth: self._open(url, self._headers(url, auth), timeout, "download"))

    def search(self, query, after=""):
        # Advanced Search can filter by identifier and sort on it. Reading the
        # first page of each new range avoids its 10,000-result offset limit.
        while True:
            bounds = f" AND identifier:[{after} TO *]" if after else ""
            params = {
                "q": f"({query}){bounds}", "fl[]": "identifier",
                "sort[]": "identifier asc", "rows": 251, "page": 1, "output": "json",
            }
            page = self.json(f"{ARCHIVE}/advancedsearch.php?{urlencode(params)}", timeout=45)
            items = page.get("response", {}).get("docs")
            if not isinstance(items, list):
                raise ValueError("Archive.org search returned no item list")
            previous = after
            for item in items:
                identifier = item.get("identifier")
                if isinstance(identifier, str) and valid_identifier(identifier) and item_order(identifier) > item_order(after):
                    previous = identifier
                    yield identifier
            if len(items) < params["rows"]:
                return
            if previous == after:
                raise ValueError("Archive.org search did not advance")
            after = previous


class RangeReader:
    """Read a PKG with Range requests; the first request takes a larger prefix that later reads usually fit in."""

    def __init__(self, client, url, size):
        self.client, self.url, self.size, self.prefix = client, url, size, None

    def __call__(self, offset, length):
        if self.prefix is None:
            self.prefix = self.client.range(self.url, 0, min(self.size, PREFIX), self.size)
        if offset + length <= len(self.prefix):
            return self.prefix[offset:offset + length]
        return self.client.range(self.url, offset, length, self.size)


class StreamReader:
    """Read the start of a PKG that Archive.org unpacks from a ZIP or RAR; such downloads ignore Range."""

    def __init__(self, client, url, limit=STREAM_LIMIT):
        self.client, self.url, self.limit = client, url, limit
        self.data, self.response = bytearray(), None

    def __call__(self, offset, length):
        end = offset + length
        if end > self.limit:
            raise OutOfReach("This part of the PKG lies beyond the streamed prefix")
        if self.response is None:
            self.response = self.client.stream(self.url)
        while len(self.data) < end:
            chunk = self.response.read(min(end - len(self.data), 1024 * 1024))
            if not chunk:
                raise http.client.IncompleteRead(bytes(self.data), end - len(self.data))
            self.data += chunk
        return bytes(self.data[offset:end])

    def close(self):
        if self.response is not None:
            self.response.close()


def inspect_job(client, job, backgrounds=False):
    reader = StreamReader(client, job["url"]) if job["stream"] else RangeReader(client, job["url"], job["size"])
    try:
        return inspect_pkg(reader, job["size"], job["name"], backgrounds=backgrounds)
    finally:
        if job["stream"]:
            reader.close()


def valid_identifier(identifier):
    return identifier not in {".", ".."} and IDENTIFIER.fullmatch(identifier)


def item_order(identifier):
    return identifier.lower(), identifier


def archive_path(url):
    parsed = urlsplit(url)
    if parsed.hostname not in {"archive.org", "www.archive.org"}:
        return None
    parts = unquote(parsed.path).split("/")
    if len(parts) >= 4 and parts[1] == "download" and valid_identifier(parts[2]):
        return parts[2], "/".join(parts[3:])
    return None


def safe_name(name):
    return isinstance(name, str) and name and not any(part in {"", ".", ".."} for part in name.split("/"))


def catalog_text(value, fallback):
    cleaned = re.sub(r"[<>\x00-\x1f\x7f�]", " ", str(value))
    # The registry measures text in UTF-16 code units.
    return cleaned.strip().encode("utf-16-le")[:400].decode("utf-16-le", "ignore").rstrip() or fallback


def catalog_package(record, url, asset_url):
    sfo = record.get("param_sfo", {})
    header = record["header"]
    content_ids = [str(sfo.get("CONTENT_ID", "")), header["content_id"]]
    title_id = str(sfo.get("TITLE_ID", ""))
    if not TITLE_ID.fullmatch(title_id):
        title_id = next((match[1] for cid in content_ids if (match := CONTENT_ID.fullmatch(cid))), "")
    if not title_id:
        return None

    category = sfo.get("CATEGORY", "")
    content_type = header["content_type"]
    flags = header["content_flags"]
    if header["iro_tag"]:
        return None
    if category in {"ac", "al"} or content_type in {0x1B, 0x1C}:
        kind = "dlc"
    elif category == "gp" or content_type == 0x1E or flags & 0x40100000:
        kind = "updates"
    elif content_type == 0x1A or category in {"gd", "gda", "gdc", "gde"}:
        kind = "game"
    else:
        return None

    content_id = next((cid for cid in content_ids if CONTENT_ID.fullmatch(cid) and cid[7:16] == title_id), "")
    name = catalog_text(sfo.get("TITLE", ""), content_id or title_id)
    package = {"size": record["size"], "sources": [{"access": "direct", "urls": [url]}]}
    title = {}
    info = {"name": name}
    if kind == "game":
        if content_id:
            title["content_id"] = content_id
        if flags & 0x04000000 or sfo.get("CATEGORY") in APP_CATEGORIES:
            info["type"] = "app"
        cover = record.get("images", {}).get("cover")
        if asset_url and cover:
            info["cover_url"] = f"{asset_url.rstrip('/')}/{cover}"
    if kind == "dlc":
        package["name"] = name
        if content_id:
            package["content_id"] = content_id
    else:
        if EXPLICIT_BACKPORT & set(record.get("backport_evidence", [])):
            package["backport"] = True
    region = REGIONS.get(content_id[:2])
    if region:
        title["region"] = region
    if kind != "dlc":
        title["info"] = info
    app_version, master_version = (str(sfo.get(key, "")) for key in ("APP_VER", "VERSION"))
    if category == "gd" and VERSION.fullmatch(app_version) and VERSION.fullmatch(master_version):
        if len(app_version) == len(master_version) and master_version.replace(".", "") > app_version.replace(".", ""):
            app_version = master_version
    version = next((value for value in (app_version, master_version) if VERSION.fullmatch(value)), None)
    if version:
        package["version"] = version
    if record.get("min_fw"):
        package["min_fw"] = record["min_fw"]
    return title_id, title, kind, package


def version_order(version):
    return tuple(int(part) for part in version.split(".")) if version else ()


def build_catalog(records, asset_url, types=None):
    """Build every catalog entry from the PKGs read so far and note each record's place in it as its status.

    Copies of one package (same title, kind, content ID, version and size) become one entry with a source per copy.
    Themes stay out, and so do the license packages that make a theme permanent: those carry the theme's content ID
    without its theme tag and would otherwise look like add-ons of an unrelated game.
    types ({"app": [...], "game": [...]} by title ID, from types.json) corrects the app/game guess where the
    PKG data is misleading: homebrew tools that call themselves games, game ports that call themselves apps."""
    override = {title_id: kind for kind in ("app", "game") for title_id in (types or {}).get(kind, [])}
    readable = {url: record for url, record in records.items() if record.get("result") == "ok"}
    themes = {record["header"]["content_id"] for record in readable.values() if record["header"].get("iro_tag")}
    groups = {}
    for url in sorted(readable):
        record = readable[url]
        for key in ("title_id", "kind"):
            record.pop(key, None)
        if record["header"].get("iro_tag"):
            record["status"] = "theme"
            continue
        entry = catalog_package(record, url, asset_url)
        if not entry:
            record["status"] = "unsupported"
            continue
        title_id, title, kind, package = entry
        if kind == "dlc" and record["header"]["content_id"] in themes:
            record["status"] = "theme-license"
            continue
        key = (title_id, kind, record["header"]["content_id"], package.get("version"), package["size"])
        groups.setdefault(key, []).append((url, record, title, package))

    by_title = {}
    for key, copies in groups.items():
        by_title.setdefault(key[0], []).append((key, copies))
    titles = {}
    for title_id in sorted(by_title)[:MAX_TITLES]:
        title = {}
        # The newest game decides the title's details; updates and add-ons fill in what is missing.
        ordered = sorted(by_title[title_id], key=lambda group: (
            list(KINDS).index(group[0][1]), group[0][3] is None, tuple(-n for n in version_order(group[0][3])),
            -group[0][4]))
        for (_, kind, _, _, _), copies in ordered:
            # Public copies first; a copy that needs IA-S3 keys is a fallback.
            copies.sort(key=lambda copy: (bool(copy[1].get("requires_ia_s3")), copy[0]))
            for field, value in copies[0][2].items():
                if field == "info":
                    for name, info_value in value.items():
                        title.setdefault("info", {}).setdefault(name, info_value)
                else:
                    title.setdefault(field, value)
            packages = title.setdefault(kind, [])
            if len(packages) >= KINDS[kind]:
                for _, record, _, _ in copies:
                    record.update(status="catalog-limit", title_id=title_id, kind=kind)
                continue
            package = dict(copies[0][3])
            package["sources"] = [{"access": "direct", "urls": [url]} for url, *_ in copies[:MAX_SOURCES]]
            packages.append(package)
            for index, (_, record, _, _) in enumerate(copies):
                record.update(status="cataloged" if index < MAX_SOURCES else "catalog-limit", title_id=title_id,
                              kind=kind)
        if title_id in override and "info" in title:
            title["info"] = {key: value for key, value in title["info"].items() if key != "type"}
            if override[title_id] == "app":
                title["info"]["type"] = "app"
        titles[title_id] = title
    for title_id in sorted(by_title)[MAX_TITLES:]:
        for _, copies in by_title[title_id]:
            for _, record, _, _ in copies:
                record["status"] = "catalog-limit"
    return {"format": "secret-stash-catalog", "version": 1, "titles": titles}


def migrate_records(records):
    """Records from before the rebuild kept the catalog outcome in "status"; keep the reading outcome in "result"."""
    derived = {"cataloged", "unsupported", "catalog-limit", "theme-license", "theme"}
    for record in records.values():
        if "result" not in record:
            record["result"] = "ok" if record.get("status") in derived else record.get("status", "ok")


def read_json(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(data)
            handle.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def json_bytes(data, *, pretty=False):
    opts = {"indent": 2, "sort_keys": True} if pretty else {"separators": (",", ":")}
    return (json.dumps(data, ensure_ascii=False, **opts) + "\n").encode()


def write_json(path, data, *, pretty=False):
    atomic_write(path, json_bytes(data, pretty=pretty))


def validate_catalog(path):
    subprocess.run(
        ["node", "-e", """
const fs = require('node:fs');
const { validateCatalog } = require(process.argv[1]);
const result = validateCatalog(fs.readFileSync(process.argv[2], 'utf8'));
if (!result.ok) {
    for (const { path, message } of result.errors) console.error(path + ': ' + message);
    process.exitCode = 1;
}
""", str(VALIDATOR.resolve()), str(path)],
        check=True,
    )


class Store:
    """packages.json and the catalog built from it, saved together."""

    def __init__(self, catalog_path, output, asset_url):
        self.catalog_path, self.output, self.asset_url = catalog_path, output, asset_url
        self.metadata_path = output / "packages.json"
        self.records = read_json(self.metadata_path, {})
        migrate_records(self.records)
        self.done = {(r["item"], r["filename"]) for r in self.records.values()
                     if "item" in r and "filename" in r and settled(r)}

    def add(self, url, record):
        self.records[url] = record
        if settled(record):
            self.done.add((record["item"], record["filename"]))
        else:
            self.done.discard((record["item"], record["filename"]))

    def fail(self, job, error):
        """Count a failed read of a file. Returns whether it is worth another try in a later scan."""
        old = self.records.get(job["url"]) or {}
        failures = (old.get("failures", 0) if old.get("result") == FAILED else 0) + 1
        record = {"result": FAILED, "failures": failures, "error": str(error)[:200], "item": job["item"],
                  "filename": job["filename"]}
        if "size" in job:
            record["size"] = job["size"]
        self.add(job["url"], record)
        return failures < MAX_FAILURES

    def save(self):
        """Rebuild the catalog; validate it before replacing it, and only then mark the packages as read."""
        catalog = build_catalog(self.records, self.asset_url, read_json(self.output / "types.json", {}))
        data = json_bytes(catalog)
        changed = catalog["titles"] and (not self.catalog_path.exists() or self.catalog_path.read_bytes() != data)
        if changed:
            if len(data) > 20 * 1024 * 1024:
                raise ValueError("Catalog is larger than 20 MiB; split it before adding more titles")
            with tempfile.TemporaryDirectory() as temp_dir:
                candidate = Path(temp_dir) / self.catalog_path.name
                atomic_write(candidate, data)
                validate_catalog(candidate)
        write_json(self.metadata_path, self.records, pretty=True)
        if changed:
            atomic_write(self.catalog_path, data)
        return catalog


def file_jobs(client, identifier, files, store):
    """PKG files of an item that have not been read yet, and ZIP or RAR files that may hold some."""
    jobs, archives, seen = [], [], set()
    for file in files:
        name = file.get("name", "")
        if not safe_name(name) or not name.lower().endswith((".pkg", *ARCHIVES)):
            continue
        if file.get("private") in (True, "true", "1") and not client.authorization:
            continue
        url = f"{ARCHIVE}/download/{quote(identifier)}/{quote(name)}"
        if len(url) > 2000 or url in seen:
            continue
        seen.add(url)
        if name.lower().endswith(ARCHIVES):
            archives.append((url, name, file))
            continue
        try:
            size = int(file.get("size", 0))
        except (ValueError, TypeError):
            continue
        if 0 < size <= 2**53 - 1 and not already_read(store, url, client):
            jobs.append({"url": url, "name": name, "size": size, "stream": False, "item": identifier,
                         "filename": name, "file": file})
    return jobs, archives


def settled(record):
    """Whether a record is final; a file that failed fewer than MAX_FAILURES times is read again."""
    return not (record.get("result") == FAILED and record.get("failures", 0) < MAX_FAILURES)


def already_read(store, url, client):
    record = store.records.get(url)
    if record is None:
        return False
    if not settled(record):
        return False
    # A file refused before keys were set is worth another try with them.
    return not (record.get("result") == UNAVAILABLE and record.get("http") in (401, 403)
                and client.authorization and not record.get("authenticated"))


def archive_members(client, identifier, url, name):
    """The PKGs inside a ZIP or RAR, as Archive.org lists them, with a download address for each."""
    members = {}
    prefix = f"//archive.org/download/{identifier}/"
    for href, label, size in LISTING_ROW.findall(client.text(url + "/")):
        member = html.unescape(label)
        target = "https:" + html.unescape(href)
        if (member.lower().endswith(".pkg") and safe_name(member) and href.startswith(prefix)
                and is_archive_https(target) and len(target) <= 2000 and 0 < int(size) <= 2**53 - 1):
            members[target] = {"name": member, "size": int(size)}
    return members


def member_jobs(client, store, identifier, name, record):
    return [{"url": url, "name": member["name"], "size": member["size"], "stream": True, "item": identifier,
             "filename": f"{name}/{member['name']}", "archive": name, "file": {}}
            for url, member in record.get("members", {}).items() if not already_read(store, url, client)]


def archive_jobs(client, identifier, archives, store):
    """PKGs of archives listed before, and a listing job for each archive not listed yet."""
    jobs = []
    for url, name, file in archives:
        record = store.records.get(url)
        if record is None or (record.get("result") in (UNAVAILABLE, FAILED) and not already_read(store, url, client)):
            jobs.append({"list": True, "url": url, "name": name, "file": file, "item": identifier, "filename": name})
        else:
            jobs += member_jobs(client, store, identifier, name, record)
    return jobs


def run_job(client, job, backgrounds):
    if job.get("list"):
        return archive_members(client, job["item"], job["url"], job["name"])
    return inspect_job(client, job, backgrounds)


def record_listing(client, store, job, future):
    """Store an archive's listing. Returns (jobs for its new PKGs, error, retry, paused)."""
    label = f"  {job['item']}: {job['name']!r}"
    try:
        members = future.result()
    except ArchivePaused:
        print(f"{label}: paused by Archive.org.", flush=True)
        return [], True, True, True
    except HTTPError as error:
        print(f"{label}: HTTP {error.code}.", flush=True)
        if error.code not in {401, 403, 404, 410}:
            return [], True, store.fail(job, error), False
        store.add(job["url"], {"result": UNAVAILABLE, "http": error.code, "item": job["item"],
                               "filename": job["name"], "authenticated": bool(client.authorization)})
        return [], True, False, False
    except (OSError, http.client.HTTPException) as error:
        print(f"{label}: {error}", flush=True)
        return [], True, store.fail(job, error), False
    except ValueError as error:
        print(f"{label}: {error}", flush=True)
        return [], True, True, False
    record = {"result": "archive", "item": job["item"], "filename": job["name"], "members": members}
    for key in ("md5", "sha1", "mtime", "size"):
        if key in job["file"]:
            record[key] = job["file"][key]
    store.add(job["url"], record)
    jobs = member_jobs(client, store, job["item"], job["name"], record)
    print(f"{label}: {len(members)} PKGs inside, {len(jobs)} new.", flush=True)
    return jobs, False, False, False


def store_record(client, job, record, images, output):
    record.update(item=job["item"], filename=job["filename"], size=job["size"], result=record.pop("status", "ok"))
    if job.get("archive"):
        record["archive"] = job["archive"]
    if job["url"] in client.authenticated_urls:
        record["requires_ia_s3"] = True
    for key in ("md5", "sha1", "mtime"):
        if key in job["file"]:
            record[key] = job["file"][key]
    if record.get("header", {}).get("iro_tag"):
        return record  # themes stay out of the catalog, so their images are not kept either
    for role, data in images.items():
        path = save_image(output, data)
        if path:
            record.setdefault("images", {})[role] = path
    return record


def to_jpeg(data):
    image = Image.open(io.BytesIO(data))
    if image.width * image.height > 4096 * 2304:
        raise ValueError("Package picture exceeds the Secret Stash pixel limit")
    image.load()
    if image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        image = Image.new("RGB", rgba.size, (0, 0, 0))
        image.paste(rgba, mask=rgba.getchannel("A"))
    else:
        image = image.convert("RGB")
    out = io.BytesIO()
    image.save(out, "JPEG", quality=JPEG_QUALITY, subsampling=0, optimize=True)
    return out.getvalue()


def save_image(output, data):
    """Keep the smaller of the original PNG and the JPEG, deduplicated by content."""
    try:
        jpeg = to_jpeg(data)
    except (OSError, ValueError, Image.DecompressionBombError, SyntaxError):
        return None
    if len(jpeg) < len(data):
        data = jpeg
        path = Path("images") / (hashlib.sha256(data).hexdigest() + ".jpg")
    else:
        # Original PNGs cached directly under images/ are ignored by Git.
        path = Path("images/png") / (hashlib.sha256(data).hexdigest() + ".png")
    if not (output / path).exists():
        atomic_write(output / path, data)
    return path.as_posix()


def background_candidates(records):
    """Cataloged games read without a background (and titles with only an update: that update), not yet tried."""
    with_game = {r["title_id"] for r in records.values() if r.get("status") == "cataloged" and r.get("kind") == "game"}
    return [(url, record) for url, record in sorted(records.items())
            if record.get("status") == "cataloged" and "background" not in record.get("images", {})
            and not record.get("background_checked")
            and (record.get("kind") == "game" or (record.get("kind") == "updates"
                                                  and record["title_id"] not in with_game))]


def fetch_background(client, url, record):
    if record.get("archive"):
        reader = StreamReader(client, url, limit=16 * 1024 * 1024)
        try:
            return read_background(reader, record["size"])
        finally:
            reader.close()
    return read_background(RangeReader(client, url, record["size"]), record["size"])


def backfill_backgrounds(args, client):
    """Fetch only the background image of packages read without one, so it can be added to the catalog later."""
    deadline = time.monotonic() + args.seconds
    store = Store(args.catalog, args.output, asset_url_setting(args))
    candidates = background_candidates(store.records)
    jobs = deque(candidates[:args.max_packages])
    print(f"{len(candidates)} packages without a background; fetching up to {len(jobs)} in this run.", flush=True)
    found = tried = errors = unsaved = 0
    window = {}
    executor = ThreadPoolExecutor(max_workers=args.workers)
    try:
        while jobs or window:
            while jobs and len(window) < args.workers and time.monotonic() < deadline and not client.paused:
                url, record = jobs.popleft()
                window[executor.submit(fetch_background, client, url, record)] = url, record
            if not window:
                break
            done, _ = wait(window, return_when=FIRST_COMPLETED)
            for future in done:
                url, record = window.pop(future)
                try:
                    data = future.result()
                except ArchivePaused:
                    errors += 1
                    continue
                except HTTPError as error:
                    errors += 1
                    print(f"  {record['filename']!r}: HTTP {error.code}.", flush=True)
                    if error.code in {401, 403, 404, 410}:
                        record["background_checked"] = True
                    continue
                except (ValueError, TypeError, OSError, http.client.HTTPException) as error:
                    errors += 1
                    print(f"  {record['filename']!r}: {error}", flush=True)
                    continue
                tried += 1
                record["background_checked"] = True
                path = save_image(store.output, data) if data else None
                if path:
                    record.setdefault("images", {})["background"] = path
                    found += 1
                print(f"  {record['filename']!r}: {'background saved' if path else 'no background'}.", flush=True)
            unsaved += len(done)
            if unsaved >= args.workers:
                store.save()
                unsaved = 0
    except KeyboardInterrupt:
        client.delay_requests(None)
        raise
    finally:
        executor.shutdown(cancel_futures=True)
        store.save()
    left = len(background_candidates(store.records))
    print(f"Tried {tried} packages, saved {found} backgrounds, {errors} errors; {left} still without one.", flush=True)
    return not client.paused and tried > 0 and left > 0


def item_jobs(client, identifier, item, store):
    """The files of one item that still have to be read. ZIP and RAR files become listing jobs, which run
    alongside the reads like any other job, so an item with many archives holds up nothing."""
    if item.get("is_dark") or not isinstance(item.get("files"), list):
        return [], 0, False
    jobs, archives = file_jobs(client, identifier, item["files"], store)
    if archives:
        print(f"  {len(archives)} ZIP/RAR files.", flush=True)
    return jobs + archive_jobs(client, identifier, archives, store), 0, False


def record_outcome(client, store, job, future):
    """Store what reading one PKG gave. Returns (read, error, retry, paused)."""
    label = f"  {job['item']}: {job['filename']!r}"
    try:
        record, images = future.result()
    except ArchivePaused:
        print(f"{label}: paused by Archive.org.", flush=True)
        return False, True, True, True
    except HTTPError as error:
        print(f"{label}: HTTP {error.code}.", flush=True)
        if error.code not in {401, 403, 404, 410}:
            return False, True, store.fail(job, error), False
        # Refused or gone: remembered, so the catalog leaves it out and later scans skip it.
        store.add(job["url"], {"result": UNAVAILABLE, "http": error.code, "item": job["item"],
                               "filename": job["filename"], "size": job["size"],
                               "authenticated": bool(client.authorization)})
        return False, True, False, False
    except (OSError, http.client.HTTPException) as error:
        print(f"{label}: {error}", flush=True)
        return False, True, store.fail(job, error), False
    except (ValueError, TypeError) as error:
        print(f"{label}: {error}", flush=True)
        return False, True, False, False
    store.add(job["url"], store_record(client, job, record, images, store.output))
    print(f"{label}: {record['result'] if record['result'] != 'ok' else 'PS4 metadata read'}.", flush=True)
    return True, False, False, False


def load_seeds(output):
    """Download addresses that must be read even when the search does not find their item (the old catalog's)."""
    seeds = {}
    for url in read_json(output / "seeds.json", {}).get("urls", []):
        path = archive_path(url)
        if path:
            seeds.setdefault(path[0], set()).add(path[1])
    return seeds


def pending_seed_items(seeds, store):
    return [item for item in sorted(seeds, key=item_order)
            if any((item, name) not in store.done for name in seeds[item])]


def mark_missing_seeds(identifier, item, seeds, store, client):
    """Seed files that cannot be read are remembered, so they do not stay pending: files the item no longer has
    (or an item that is gone), formats the scanner cannot open (7z) and private files without IA-S3 keys."""
    files = item.get("files") if isinstance(item, dict) and not item.get("is_dark") else None
    by_name = {file.get("name"): file for file in files if isinstance(file, dict)} if isinstance(files, list) else {}
    marked = 0
    for name in seeds.get(identifier, ()):
        if (identifier, name) in store.done:
            continue
        file = by_name.get(name)
        if file is None:
            result = MISSING
        elif not name.lower().endswith((".pkg", *ARCHIVES)):
            result = "unsupported-format"
        elif file.get("private") in (True, "true", "1") and not client.authorization:
            result = "private"
        else:
            continue
        store.add(f"{ARCHIVE}/download/{quote(identifier)}/{quote(name)}",
                  {"result": result, "item": identifier, "filename": name})
        marked += 1
    return marked


def utc_stamp(timestamp):
    return timestamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def prefetch_items(client, items, executor, workers, deadline):
    remaining = iter(items)
    pending = deque()
    try:
        while time.monotonic() < deadline:
            for identifier, advance in islice(remaining, workers - len(pending)):
                future = executor.submit(client.json, f"{ARCHIVE}/metadata/{quote(identifier)}")
                pending.append((identifier, advance, future))
            if not pending:
                break
            yield pending.popleft()
    finally:
        for _, _, future in pending:
            future.cancel()


def asset_url_setting(args):
    """--asset-url is remembered, so a later run without it does not drop the covers from the catalog."""
    path = args.output / "config.json"
    config = read_json(path, {})
    if args.asset_url and config.get("asset_url") != args.asset_url:
        config["asset_url"] = args.asset_url
        write_json(path, config, pretty=True)
    return args.asset_url or config.get("asset_url")


def scan(args, client):
    deadline = time.monotonic() + args.seconds
    store = Store(args.catalog, args.output, asset_url_setting(args))
    store.save()
    seeds = load_seeds(args.output)
    progress_path = args.output / "progress.json"
    progress = read_json(progress_path, {})
    progress_key = f"{args.query}\nStarting from {args.since}" if args.since else args.query
    previous = progress.get(progress_key)
    seed_items = pending_seed_items(seeds, store)
    if args.item:
        items = [(item, True) for item in list(dict.fromkeys(args.item))[:args.max_items]]
        remaining = False
    else:
        state = dict(previous) if isinstance(previous, dict) else {}
        state.setdefault("since", f"{args.since}T00:00:00Z" if args.since else None)
        if not state.get("until"):
            state["until"] = utc_stamp(datetime.now(UTC))
        last_item = state.get("after", "")
        retry_queue = dict.fromkeys(state.get("retry", []))
        query = args.query
        known_items = set()
        if state["since"]:
            query = f'({query}) AND indexdate:[{state["since"]} TO {state["until"]}]'
            print(f'Scanning Archive.org index changes from {state["since"]} through {state["until"]}.', flush=True)
        else:
            print("Scanning historical Archive.org items.", flush=True)
            # Items already known can hold new files even when the search does not match them.
            known_items = {item for item, _ in store.done} | set(seeds)
            known_items = {item for item in known_items if valid_identifier(item)
                           and item_order(item) > item_order(last_item)}
        retry_items = list(retry_queue)[:min(10, args.max_items // 2)]
        # The old catalog's files come first: until they are read, the new catalog is incomplete.
        seed_batch = [item for item in seed_items if item not in retry_items][:args.max_items - len(retry_items)]
        limit = args.max_items - len(retry_items) - len(seed_batch)
        candidates = (set(islice(client.search(query, last_item), limit + 1)) | known_items) if limit else set()
        remaining = len(candidates) > limit or not limit
        selected = sorted(candidates, key=item_order)[:limit]
        if not selected and not retry_items and not seed_batch:
            retry_items = list(retry_queue)[:args.max_items]
        # A selected item can clear its retry entry during the normal scan.
        items = [(item, False) for item in dict.fromkeys(retry_items + seed_batch) if item not in selected]
        items.extend((item, True) for item in selected)
    print(
        f"Queued {len(items)} items ({len(seed_items)} old-catalog items still to read). {len(store.records)} files "
        f"read so far. Running up to {args.workers} concurrent requests.",
        flush=True,
    )

    records_before = len(store.records)
    inspected = errors = attempted = submitted = 0
    queue, order, window = deque(), deque(), {}
    feeding, stopped, all_complete, cursor_open = True, False, True, True
    unsaved, last_save = 0, time.monotonic()

    def finish_items():
        """Record progress for items whose files are all done, in item order, so "after" never skips an item."""
        nonlocal cursor_open, all_complete
        while order and order[0]["queued"] and order[0]["pending"] == 0:
            entry = order.popleft()
            all_complete &= entry["complete"]
            if args.item:
                continue
            retry_queue.pop(entry["id"], None)
            # An unfinished retry or seed item does not move "after", so only the queue brings it back.
            if entry["retry"] or (not entry["complete"] and not entry["advance"]):
                retry_queue[entry["id"]] = None
            if entry["advance"]:
                if entry["complete"] and cursor_open:
                    state["after"] = entry["id"]
                elif not entry["complete"]:
                    cursor_open = False
            state["retry"] = list(retry_queue)
            progress[progress_key] = state
            write_json(progress_path, progress, pretty=True)

    executor = ThreadPoolExecutor(max_workers=args.workers)
    feed = prefetch_items(client, items, executor, args.workers, deadline)
    try:
        while True:
            # Keep enough files queued that every connection has work, reading item metadata as needed.
            while feeding and not stopped and len(queue) < 2 * args.workers:
                try:
                    identifier, advance, metadata = next(feed)
                except StopIteration:
                    feeding = False
                    break
                attempted += 1
                print(f"Item {attempted}/{len(items)} {identifier!r}", flush=True)
                entry = {"id": identifier, "advance": advance, "pending": 0, "complete": True, "retry": False,
                         "queued": False}
                order.append(entry)
                jobs = []
                try:
                    item = metadata.result()
                except ArchivePaused as error:
                    print(error, flush=True)
                    errors += 1
                    entry["complete"] = False
                    stopped = True
                except HTTPError as error:
                    print(f"Item unavailable {identifier!r}: HTTP {error.code}", flush=True)
                    errors += 1
                    gone = error.code in {401, 403, 404, 410}
                    if gone:
                        mark_missing_seeds(identifier, {}, seeds, store, client)
                    entry["retry"] = not gone
                except (ValueError, OSError, http.client.HTTPException) as error:
                    print(f"Item unavailable {identifier!r}: {error}", flush=True)
                    errors += 1
                    entry["retry"] = True
                else:
                    mark_missing_seeds(identifier, item, seeds, store, client)
                    jobs, failed, entry["retry"] = item_jobs(client, identifier, item, store)
                    errors += failed
                    lists = sum(1 for job in jobs if job.get("list"))
                    print(f"  {len(jobs) - lists} new PKGs to read" + (f", {lists} archives to list" if lists else "")
                          + ".", flush=True)
                entry["pending"], entry["queued"] = len(jobs), True
                queue.extend((job, entry) for job in jobs)
                finish_items()
            if time.monotonic() >= deadline or submitted >= args.max_packages:
                stopped = True
            # A new read starts as soon as a connection is free, across items: one slow file holds up nothing.
            while not stopped and queue and len(window) < args.workers:
                job, entry = queue.popleft()
                window[executor.submit(run_job, client, job, args.backgrounds)] = job, entry
                # Listing an archive is not a file read and does not count toward --max-packages.
                submitted += not job.get("list")
                stopped = submitted >= args.max_packages
            if not window:
                break
            done, _ = wait(window, return_when=FIRST_COMPLETED)
            for future in done:
                job, entry = window.pop(future)
                entry["pending"] -= 1
                if job.get("list"):
                    new, failed, retry, paused = record_listing(client, store, job, future)
                    # The archive's PKGs go to the front, so its item is finished before later items.
                    entry["pending"] += len(new)
                    queue.extendleft((member, entry) for member in reversed(new))
                    read = 0
                else:
                    read, failed, retry, paused = record_outcome(client, store, job, future)
                inspected += read
                errors += failed
                if paused:
                    # The search position does not pass an unfinished item, so only retry and seed items
                    # need the retry queue to come back.
                    entry["complete"] = False
                    stopped = True
                    retry = not entry["advance"]
                entry["retry"] |= retry
            unsaved += len(done)
            # Save regularly, so stopping keeps what was read; the catalog is rebuilt and validated each time.
            if unsaved >= args.workers or time.monotonic() - last_save > 30:
                store.save()
                unsaved, last_save = 0, time.monotonic()
            finish_items()
        # Files that were never started leave their item unfinished.
        for _, entry in queue:
            entry["pending"] -= 1
            entry["complete"] = False
        queue.clear()
        if feeding:
            all_complete = False
        store.save()
        finish_items()
    except KeyboardInterrupt:
        # Everything read before the last save is kept. Reads still running stop at their next request.
        client.delay_requests(None)
        raise
    finally:
        feed.close()
        executor.shutdown(cancel_futures=True)

    completed_window = not remaining and all_complete and attempted == len(items)
    catalog = store.save()
    packages = sum(len(title.get(kind, [])) for title in catalog["titles"].values() for kind in KINDS)
    seeds_left = len(pending_seed_items(seeds, store))
    print(f"Checked {attempted} items, read {inspected} new files, {errors} errors. The catalog has "
          f"{len(catalog['titles'])} titles and {packages} packages; {seeds_left} old-catalog items still to read.",
          flush=True)
    if errors and not inspected and args.item:
        raise SystemExit(1)
    if not args.item:
        if completed_window:
            end = datetime.fromisoformat(state["until"])
            start = end - INDEX_OVERLAP
            if args.since:
                start = max(start, datetime.combine(args.since, datetime.min.time(), UTC))
            state.update(since=utc_stamp(start), until=None, after="")
        state["retry"] = list(retry_queue)
        if state != previous:
            progress[progress_key] = state
            write_json(progress_path, progress, pretty=True)
        progressed = len(store.records) > records_before or state.get("after", "") != last_item or inspected > 0
        return not client.paused and progressed and (state["since"] is None or seeds_left > 0)
    return False


def local_keys(path):
    """IA-S3 keys from a local, untracked KEY=value file; environment variables still take precedence."""
    keys = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            name, sep, value = line.strip().removeprefix("export ").partition("=")
            if sep and name.strip() in ("IA_S3_ACCESS_KEY", "IA_S3_SECRET_KEY"):
                keys[name.strip()] = value.strip().strip("'\"")
    return keys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, default=Path("Internet-Archive.json"))
    parser.add_argument("--output", type=Path, default=Path("archive-org"))
    parser.add_argument("--query", default=QUERY, help="override the Archive.org discovery query")
    parser.add_argument("--item", action="append", help="scan only this item identifier; repeatable")
    parser.add_argument("--since", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="start a separate scan at this Archive.org indexing date (UTC)")
    parser.add_argument("--workers", type=int, default=32, help="files read at the same time (default 32)")
    parser.add_argument("--max-items", type=int, default=250)
    parser.add_argument("--max-packages", type=int, default=100, help="cap successful new file inspections per run")
    parser.add_argument("--seconds", type=int, default=7200, help="stop starting new file reads after this time")
    parser.add_argument("--asset-url", help="public HTTPS base URL for the output directory (remembered)")
    parser.add_argument("--backgrounds", action="store_true",
                        help="also save background images (1-8 MB each; much slower)")
    parser.add_argument("--backfill-backgrounds", action="store_true",
                        help="only fetch the background images of cataloged packages read without one")
    parser.add_argument("--loop", action="store_true",
                        help="keep starting new runs until the historical scan and the old catalog's files are "
                             "done; after a pause requested by Archive.org, wait and continue")
    parser.add_argument("--pause-minutes", type=int, default=15,
                        help="with --loop, wait this long after Archive.org requests a pause (default 15)")
    args = parser.parse_args()
    if args.item and not all(valid_identifier(item) for item in args.item):
        parser.error("--item must contain Archive.org identifiers")
    if args.since and (args.item or args.since > datetime.now(UTC).date()):
        parser.error("--since must be today or earlier and cannot be combined with --item")
    if args.backfill_backgrounds and (args.item or args.since):
        parser.error("--backfill-backgrounds cannot be combined with --item or --since")
    if args.loop and (args.item or args.since):
        parser.error("--loop continues the normal discovery scan and cannot be combined with --item or --since")
    if args.pause_minutes <= 0:
        parser.error("--pause-minutes must be positive")
    if args.workers <= 0:
        parser.error("--workers must be positive")
    if min(args.max_items, args.max_packages, args.seconds) <= 0:
        parser.error("--max-items, --max-packages and --seconds must be positive")
    if args.asset_url and not re.fullmatch(r"https://[A-Za-z0-9.-]+/[^\s<>\x22\\^`{|}?#]*", args.asset_url):
        parser.error("--asset-url must be a public HTTPS base URL")
    keys = local_keys(ENV_FILE)

    def new_client():
        return ArchiveClient(
            access_key=os.environ.get("IA_S3_ACCESS_KEY", keys.get("IA_S3_ACCESS_KEY", "")).strip(),
            secret_key=os.environ.get("IA_S3_SECRET_KEY", keys.get("IA_S3_SECRET_KEY", "")).strip(),
        )

    try:
        new_client()
    except ValueError as error:
        parser.error(str(error))
    # Closing the terminal or cancelling a CI job stops the scan like Ctrl+C.
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.default_int_handler)
    try:
        run = 1
        while True:
            # A fresh client per run: a pause only blocks the run it happened in.
            client = new_client()
            continue_history = (backfill_backgrounds if args.backfill_backgrounds else scan)(args, client)
            if not args.loop:
                break
            if client.paused:
                print(f"Archive.org asked for a pause. Waiting {args.pause_minutes} minutes before run {run + 1}.",
                      flush=True)
                time.sleep(args.pause_minutes * 60)
            elif not continue_history:
                print("The scan is finished or made no progress in this run; stopping.", flush=True)
                break
            run += 1
            print(f"\nStarting run {run}.", flush=True)
    except KeyboardInterrupt:
        print("\nStopped. Everything read before the current batch of PKGs is saved; "
              "run the same command to continue.", flush=True)
        raise SystemExit(130) from None
    if output_path := os.environ.get("GITHUB_OUTPUT"):
        with open(output_path, "a", encoding="utf-8") as output:
            print(f"continue_history={str(continue_history).lower()}", file=output)


if __name__ == "__main__":
    main()
