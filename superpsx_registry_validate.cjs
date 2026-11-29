// Catalog validation. Plain CommonJS without dependencies: PocketBase's hook runtime loads it with require(), and
// `node --test` runs the same file in backend/tests.
//
// One format, described in docs/FORMAT-AND-METADATA.md and on the website's "Catalog format" page:
//   { "format": "secret-stash-catalog", "version": 1,
//     "titles": { "CUSA12345": { "game": [package], "updates": [package], "dlc": [package], ... } } }
//   package: one .pkg file, with "sources": [ { "access": "direct" | "hoster", "urls": [...], "archive": {...} } ]
// Every field is named here: a field the format does not have is an error, so a typing mistake does not pass.

const FORMAT = "secret-stash-catalog";
const VERSION = 1;

const LIMITS = {
    maxBytes: 20 * 1024 * 1024,
    maxTitles: 20000,
    maxPackages: { game: 20, updates: 200, dlc: 500 },  // per title
    maxSources: 10,   // per package
    maxUrls: 50,      // per source: the parts of one archive
    maxUrl: 2000,
    maxName: 200,
    maxDescription: 4000,
    maxPublisher: 100,
    maxGenres: 5,
    maxGenre: 40,
    maxNote: 100,
    maxPassword: 100,
    maxPasswords: 3,  // tried in order: each wrong host password costs the user a minute's countdown at 1fichier
    maxErrors: 25,    // reported; the rest is counted
};

const KINDS = ["game", "updates", "dlc"];
const REGIONS = ["EU", "US", "JP", "ASIA", "KR"];
const ARCHIVE_FORMATS = ["rar", "zip", "7z"];

const TITLE_ID = /^[A-Z]{4}[0-9]{5}$/;
// EP9000-CUSA00001_00-0000000000000000: publisher, title ID, a two-digit number, a 16-character label.
const CONTENT_ID = /^[A-Z]{2}[0-9]{4}-[A-Z]{4}[0-9]{5}_[0-9]{2}-[A-Z0-9]{16}$/;
const PKG_VERSION = /^[0-9]{1,3}(?:\.[0-9]{1,3}){0,3}$/;
const FIRMWARE = /^[0-9]{1,2}\.[0-9]{2}$/;
const SHA256 = /^[0-9a-f]{64}$/;
// https only, a host name with a dot, an optional port, then a path. No user:password@ part.
const URL = /^https:\/\/([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)(?::[0-9]{1,5})?\/[^\s<>"\\^`{|}]*$/;
const IPV4 = /^[0-9]+(?:\.[0-9]+){3}$/;
// Control characters and angle brackets: nothing in a catalog needs them, and they are what markup is made of.
const UNSAFE_TEXT = /[\u0000-\u001f\u007f<>]/;
const UNSAFE_LINES = /[\u0000-\u0009\u000b\u000c\u000e-\u001f\u007f<>]/;  // the same, but line breaks may stay

const TITLE_FIELDS = ["game", "updates", "dlc", "content_id", "region", "info"];
const INFO_FIELDS = ["name", "type", "description", "cover_url", "publisher", "genres"];
// What a title is: a game (the default) or an application. Apps show it on their own tab.
const TYPES = ["game", "app"];
const PACKAGE_FIELDS = {
    game: ["sources", "version", "min_fw", "backport", "includes_update", "includes_dlc", "size", "sha256", "note"],
    updates: ["sources", "version", "min_fw", "backport", "size", "sha256", "note"],
    dlc: ["sources", "name", "content_id", "version", "min_fw", "size", "sha256", "note"],
};
const SOURCE_FIELDS = ["access", "urls", "archive", "host_passwords"];
const ARCHIVE_FIELDS = ["format", "passwords"];

function isObject(value) {
    return value !== null && typeof value === "object" && !Array.isArray(value);
}

function urlProblem(url) {
    if (typeof url !== "string" || url.length === 0) return "is not a link";
    if (url.length > LIMITS.maxUrl) return "is longer than " + LIMITS.maxUrl + " characters";
    const match = URL.exec(url);
    if (!match) return "must be an https:// link to a host name, without spaces or a user name";
    const host = match[1].toLowerCase();
    if (IPV4.test(host)) return "must use a host name, not an IP address";
    if (host === "localhost" || host.slice(-6) === ".local" || host.slice(-10) === ".localhost") return "points at a local machine";
    return "";
}

function textProblem(value, max, lines) {
    if (typeof value !== "string") return "must be text";
    if (value.trim().length === 0) return "is empty";
    if (value.length > max) return "is longer than " + max + " characters";
    if ((lines ? UNSAFE_LINES : UNSAFE_TEXT).test(value)) return "contains control characters or < >";
    return "";
}

// The whole document. Returns the counts; problems go to `errors` as {path, message}.
function validateDocument(doc, errors) {
    const counts = { titles: 0, packages: 0, game: 0, updates: 0, dlc: 0, direct: 0, hoster: 0, unpack: 0 };
    const add = (path, message) => errors.push({ path: path, message: message });
    const tooMany = () => errors.length > LIMITS.maxErrors * 4;  // enough to report; stop reading a hopeless file
    const unknownFields = (object, allowed, path) => {
        for (const key of Object.keys(object))
            if (allowed.indexOf(key) === -1) add(path, "has a field \"" + key.slice(0, 40) + "\" that is not part of the format");
    };
    const check = (object, key, path, problemOf) => {
        if (object[key] === undefined) return;
        const problem = problemOf(object[key]);
        if (problem) add(path + "." + key, problem);
    };
    const contentIdProblem = (titleId) => (value) => {
        if (typeof value !== "string" || !CONTENT_ID.test(value)) return "must look like EP9000-CUSA12345_00-ABCDEFGH12345678";
        if (value.slice(7, 16) !== titleId) return "must contain the title ID " + titleId;
        return "";
    };
    const versionProblem = (value) => (typeof value === "string" && PKG_VERSION.test(value) ? "" : "must look like 01.04");
    const booleanProblem = (value) => (typeof value === "boolean" ? "" : "must be true or false");

    unknownFields(doc, ["format", "version", "titles"], "file");
    if (doc.format !== FORMAT) add("format", "must be \"" + FORMAT + "\"");
    if (doc.version !== VERSION) add("version", "must be " + VERSION);
    const titles = doc.titles;
    if (!isObject(titles)) {
        add("titles", "must be an object with one entry per title ID");
        return counts;
    }
    const ids = Object.keys(titles);
    counts.titles = ids.length;
    if (ids.length === 0) add("titles", "is empty");
    if (ids.length > LIMITS.maxTitles) {
        add("titles", "has " + ids.length + " entries; the limit is " + LIMITS.maxTitles);
        return counts;
    }

    // "title ID link" -> where it was first used. A link may stand under several title IDs (28 November 2026): a
    // scraper cannot always tell which game a file host link is for (its file name is behind the host), and a link too
    // many beats a game without one; the app checks the package's title ID when it downloads, and a wrong one comes
    // back as a broken-link report. Within one title the same link twice is a mistake.
    const seenUrls = Object.create(null);

    // A list of passwords tried in order: 1 to LIMITS.maxPasswords different ones.
    const passwordsProblems = (list, path) => {
        if (!Array.isArray(list) || list.length === 0) { add(path, "must be a list with at least one password"); return; }
        if (list.length > LIMITS.maxPasswords) { add(path, "has " + list.length + " passwords; the limit is " + LIMITS.maxPasswords); return; }
        for (let i = 0; i < list.length; i++) {
            const problem = textProblem(list[i], LIMITS.maxPassword, false);
            if (problem) add(path + "[" + (i + 1) + "]", problem);
            else if (list.indexOf(list[i]) !== i) add(path + "[" + (i + 1) + "]", "is the same password as number " + (list.indexOf(list[i]) + 1));
        }
    };

    const validateSource = (source, path) => {
        // Returns what the source asks of a user: {direct, archive}, or null when it is unusable.
        if (!isObject(source)) { add(path, "must be an object"); return null; }
        unknownFields(source, SOURCE_FIELDS, path);
        const access = source.access;
        if (access !== "direct" && access !== "hoster") add(path + ".access", "must be \"direct\" or \"hoster\"");
        const urls = source.urls;
        if (!Array.isArray(urls) || urls.length === 0) add(path + ".urls", "must be a list with at least one link");
        else if (urls.length > LIMITS.maxUrls) add(path + ".urls", "has " + urls.length + " links; the limit is " + LIMITS.maxUrls);
        else {
            for (let i = 0; i < urls.length; i++) {
                const at = path + ".urls[" + (i + 1) + "]";
                const problem = urlProblem(urls[i]);
                if (problem) add(at, problem);
                else {
                    const key = path.split(".")[0] + " " + urls[i];
                    if (seenUrls[key]) add(at, "is the same link as " + seenUrls[key]);
                    else seenUrls[key] = at;
                }
            }
            if (urls.length > 1 && source.archive === undefined) add(path, "has several links, so it needs \"archive\": parts only exist for archives");
        }
        // The passwords a file host page asks for before it hands out the file (a protected 1fichier file), tried in
        // order: a release page may name its uploader's archive password while the file host copy has another.
        if (source.host_passwords !== undefined) {
            if (access !== "hoster") add(path + ".host_passwords", "is only for \"hoster\" links: a file host page that asks for a password");
            passwordsProblems(source.host_passwords, path + ".host_passwords");
        }
        const archive = source.archive;
        if (archive !== undefined) {
            if (!isObject(archive)) add(path + ".archive", "must be an object");
            else {
                unknownFields(archive, ARCHIVE_FIELDS, path + ".archive");
                if (ARCHIVE_FORMATS.indexOf(archive.format) === -1) add(path + ".archive.format", "must be \"rar\", \"zip\" or \"7z\"");
                if (archive.passwords !== undefined) passwordsProblems(archive.passwords, path + ".archive.passwords");
            }
        }
        return { direct: access === "direct", archive: archive !== undefined };
    };

    const validatePackage = (pkg, kind, titleId, path) => {
        if (!isObject(pkg)) { add(path, "must be an object"); return; }
        unknownFields(pkg, PACKAGE_FIELDS[kind], path);
        check(pkg, "version", path, versionProblem);
        check(pkg, "min_fw", path, (v) => (typeof v === "string" && FIRMWARE.test(v) ? "" : "must look like 9.00"));
        check(pkg, "backport", path, booleanProblem);
        check(pkg, "includes_update", path, versionProblem);
        check(pkg, "includes_dlc", path, booleanProblem);
        check(pkg, "size", path, (v) => (typeof v === "number" && isFinite(v) && v > 0 && Math.floor(v) === v ? "" : "must be a whole number of bytes above 0"));
        check(pkg, "sha256", path, (v) => (typeof v === "string" && SHA256.test(v) ? "" : "must be 64 characters of 0-9 and a-f"));
        check(pkg, "note", path, (v) => textProblem(v, LIMITS.maxNote, false));
        check(pkg, "content_id", path, contentIdProblem(titleId));
        if (kind === "dlc") {
            if (pkg.name === undefined) add(path + ".name", "is required for an add-on");
            else check(pkg, "name", path, (v) => textProblem(v, LIMITS.maxName, false));
        }

        const sources = pkg.sources;
        if (!Array.isArray(sources) || sources.length === 0) { add(path + ".sources", "must be a list with at least one source"); return; }
        if (sources.length > LIMITS.maxSources) { add(path + ".sources", "has " + sources.length + " entries; the limit is " + LIMITS.maxSources); return; }
        let direct = false, usable = 0, allArchives = true;
        for (let i = 0; i < sources.length; i++) {
            const what = validateSource(sources[i], path + ".sources[" + (i + 1) + "]");
            if (!what) continue;
            usable++;
            if (!what.archive) allArchives = false;
            if (what.direct && !what.archive) direct = true;
        }
        counts.packages++;
        counts[kind]++;
        if (usable > 0) {
            if (direct) counts.direct++;                 // a plain download exists
            else if (allArchives) counts.unpack++;        // every way in ends in unpacking
            else counts.hoster++;                         // a file host page, no unpacking
        }
    };

    for (const id of ids) {
        if (tooMany()) break;
        const title = titles[id];
        const label = id.slice(0, 20);
        if (!TITLE_ID.test(id)) add("titles." + label, "is not a title ID; it must look like CUSA12345");
        if (!isObject(title)) { add(label, "must be an object"); continue; }
        unknownFields(title, TITLE_FIELDS, label);
        check(title, "content_id", label, contentIdProblem(id));
        check(title, "region", label, (v) => (REGIONS.indexOf(v) === -1 ? "must be one of " + REGIONS.join(", ") : ""));

        const info = title.info;
        if (info !== undefined) {
            if (!isObject(info)) add(label + ".info", "must be an object");
            else {
                unknownFields(info, INFO_FIELDS, label + ".info");
                if (info.name === undefined) add(label + ".info.name", "is required when \"info\" is given");
                check(info, "name", label + ".info", (v) => textProblem(v, LIMITS.maxName, false));
                check(info, "type", label + ".info", (v) => (TYPES.indexOf(v) === -1 ? "must be one of " + TYPES.join(", ") : ""));
                check(info, "description", label + ".info", (v) => textProblem(v, LIMITS.maxDescription, true));
                check(info, "cover_url", label + ".info", urlProblem);
                check(info, "publisher", label + ".info", (v) => textProblem(v, LIMITS.maxPublisher, false));
                if (info.genres !== undefined) {
                    if (!Array.isArray(info.genres) || info.genres.length === 0) add(label + ".info.genres", "must be a list of texts");
                    else if (info.genres.length > LIMITS.maxGenres) add(label + ".info.genres", "has more than " + LIMITS.maxGenres + " entries");
                    else for (let i = 0; i < info.genres.length; i++) {
                        const problem = textProblem(info.genres[i], LIMITS.maxGenre, false);
                        if (problem) add(label + ".info.genres[" + (i + 1) + "]", problem);
                    }
                }
            }
        }

        let any = false;
        for (const kind of KINDS) {
            const list = title[kind];
            if (list === undefined) continue;
            if (!Array.isArray(list) || list.length === 0) { add(label + "." + kind, "must be a list with at least one package; leave it out otherwise"); continue; }
            any = true;
            if (list.length > LIMITS.maxPackages[kind]) { add(label + "." + kind, "has " + list.length + " packages; the limit is " + LIMITS.maxPackages[kind]); continue; }
            for (let i = 0; i < list.length; i++) validatePackage(list[i], kind, id, label + "." + kind + "[" + (i + 1) + "]");
        }
        if (!any && isObject(title) && KINDS.every((kind) => title[kind] === undefined)) add(label, "needs at least one of \"game\", \"updates\" or \"dlc\"");
    }
    return counts;
}

// text: the uploaded file as a string.
// Returns { ok, format, titles, counts, errors: [{path, message}], moreErrors }.
//   counts: titles, packages, game, updates, dlc, and what the packages ask of a user:
//           direct (a plain download exists), hoster (file host pages only), unpack (only archives).
function validateCatalog(text) {
    const result = { ok: false, format: "", titles: 0, counts: null, errors: [], moreErrors: 0 };
    const fail = (path, message) => { result.errors.push({ path: path, message: message }); return result; };
    if (typeof text !== "string" || text.trim().length === 0) return fail("file", "is empty");
    if (text.length > LIMITS.maxBytes) return fail("file", "is larger than " + (LIMITS.maxBytes / 1024 / 1024) + " MB");
    if (text.indexOf("\uFFFD") !== -1) return fail("file", "is not valid UTF-8 text");
    let doc;
    try {
        doc = JSON.parse(text);
    } catch (err) {
        return fail("file", "is not valid JSON: " + String(err && err.message ? err.message : err).slice(0, 160));
    }
    if (!isObject(doc)) return fail("file", "must be a JSON object");
    if (doc.format === undefined && isObject(doc.DATA))
        return fail("file", "is an FPKGi list; the registry takes the Secret Stash catalog format only (see the Catalog format page)");
    if (doc.format === undefined) return fail("format", "is missing; a catalog starts with {\"format\": \"" + FORMAT + "\", \"version\": 1, \"titles\": {...}}");

    const errors = [];
    result.format = FORMAT;
    result.counts = validateDocument(doc, errors);
    result.titles = result.counts.titles;
    result.moreErrors = Math.max(0, errors.length - LIMITS.maxErrors);
    result.errors = errors.slice(0, LIMITS.maxErrors);
    result.ok = errors.length === 0;
    return result;
}

module.exports = { validateCatalog: validateCatalog, LIMITS: LIMITS, FORMAT: FORMAT };
