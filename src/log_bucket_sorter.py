#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════════╗
║         LOG BUCKETING · SORTING · FORMATTING TOOL  v2               ║
║                                                                      ║
║  Input : A .zip file OR a flat folder containing raw .txt log files  ║
║          A zip is read directly; nothing is extracted to disk        ║
║          unless --keep-extracted or --extract-dir is given.          ║
║  Output: A structured output folder (optionally zipped)              ║
║                                                                      ║
║  BUCKETS:                                                            ║
║  ┌─────────────────────────────────────────────────────────────────┐ ║
║  │ 1. Java Backend Logs  → "API Request-*" / "API Response-*"     │ ║
║  │    (Java logs embed the REST URL path with "/" in the entry     │ ║
║  │     name, e.g.  "API Request-fms/v1/review/:599963:…")          │ ║
║  │    Action: sort by timestamp  → pretty JSON                     │ ║
║  ├─────────────────────────────────────────────────────────────────┤ ║
║  │ 2. JS Node Logs       → Supplier-operation log files            │ ║
║  │    Detected by the  *-Request-*  /  *-Response-*  pattern       │ ║
║  │    embedded in the filename  (e.g. Review-, Book-, SeatMap-,    │ ║
║  │    FareRule-, ConfirmBook-, Retrieve Booking-, any future op).   │ ║
║  │    Content is RAW JSON (no wrapper). Not a supplier wrapper.     │ ║
║  │    Action: sort by timestamp  → pretty JSON                     │ ║
║  ├─────────────────────────────────────────────────────────────────┤ ║
║  │ 3. Supplier Logs  → Wrapper format:                             │ ║
║  │    { "generationTime": "...", "logData": "...",                 │ ║
║  │      "isXML": true/false, "isJSON": true/false,                │ ║
║  │      "sourceName": "LH", "type": "offerPriceRQ-Req" }          │ ║
║  │    Action: unwrap → sort by generationTime →                    │ ║
║  │            pretty-print XML or JSON → .xml / .json              │ ║
║  │    Grouped per sourceName  →  "<sourceName> Logs" folder    │ ║
║  └─────────────────────────────────────────────────────────────────┘ ║
║                                                                      ║
║  SORT TIE-BREAKING (same timestamp):                                 ║
║    Within any bucket, when two files share the same timestamp,       ║
║    "Request" files always sort before "Response" files.              ║
╚══════════════════════════════════════════════════════════════════════╝

Usage:
    python log_bucket_sorter.py <input_zip_or_folder> [options]

Options:
    --output-dir  DIR       Output directory (default: <input_name> - Formatted Logs)
    --keep-extracted        Also extract the zip to "<zip_name> - Extracted" and keep it
    --extract-dir DIR       Extract the zip to DIR and keep it (implies --keep-extracted)
    --safe-names            Replace : * ? " < > | in output names with - (for Windows)
    --zip-output            Also create a .zip of the output folder
    --java-dir    NAME      Java Backend folder name   (default: "Java Backend Logs")
    --jsnode-dir  NAME      JS Node folder name        (default: "JS Node Logs")
    --supplier-dir NAME     Override supplier folder name (default: "<sourceName> Logs")
    --no-format-java        Save Java Backend logs as raw .txt instead of pretty .json
    --no-format-jsnode      Save JS Node logs as raw .txt instead of pretty .json
    -v, --verbose           Show per-file processing details

Examples:
    python log_bucket_sorter.py TJS11700000127818.zip
    python log_bucket_sorter.py TJS11700000127818          (".zip" added automatically)
    python log_bucket_sorter.py TJS11700000127818.zip --zip-output --verbose
    python log_bucket_sorter.py ./raw_logs_folder --output-dir MyTicket-Formatted Logs
    python log_bucket_sorter.py ticket.zip --no-format-java --verbose
"""

from __future__ import annotations

import os
import re
import sys
import json
import zipfile
import shutil
import argparse
import traceback
from datetime import datetime
from xml.dom import minidom
from collections import defaultdict

# ─────────────────────────────────────────────────────────────────────────────
#  CLASSIFICATION CONFIG
# ─────────────────────────────────────────────────────────────────────────────

# Java Backend: full entry path starts with one of these.
# Java logs embed REST URL paths with "/" separators:
#   "API Request-fms/v1/review/:599963:2026-03-19_11:20:11.344.txt"
JAVA_BACKEND_PREFIXES = (
    "API Request-",
    "API Response-",
)

# JS Node smart detection (future-proof):
# Any filename containing  -Request-  or  -Response-  (hyphen on BOTH sides)
# is a JS Node supplier-operation log — regardless of the operation name prefix.
#
# This covers ALL current and future patterns:
#   Review-LH-NDC-378-Request-LH-NDC-378:...
#   Book-Sabre - NDC-1820-Response-Sabre - NDC-1820:...
#   ConfirmBook-Sabre - NDC-1820-Request-Sabre - NDC-1820:...
#   <AnyFutureOp>-<SupplierRef>-Request-<SupplierRef>:...
#
# Does NOT match:
#   AirSalesERP-Request:NA:...          (no second hyphen after "Request")
#   2_SessionCreate-ITX-1898Request:... (no hyphen on both sides of "Request")
# JS Node supplier calls, in both naming styles:
#   older:  "Review-Air_France-357-Request-Air_France-357:NA:<time>"
#   newer:  "Review-Sabre - NDC-1820-Request:NA:<time>"  (supplier id, then ":")
JS_NODE_RE = re.compile(r"-(?:Request|Response)-|-\d+-(?:Request|Response):", re.IGNORECASE)

# Timestamp regex in filenames:  …:2026-03-19_11:20:11.344.txt
TIMESTAMP_RE = re.compile(
    r":(\d{4}-\d{2}-\d{2}_\d{2}:\d{2}:\d{2}\.\d+)\.txt$",
    re.IGNORECASE,
)

# Secondary sort: "Request" sorts before "Response" when timestamps tie.
# Returns 0 for Request, 1 for Response, 2 for anything else.
def _req_res_order(name: str) -> int:
    low = name.lower()
    # Check for -Request- or -Request: or ending in Request etc.
    if re.search(r"-request[-:]", low) or "request" in low:
        return 0
    if re.search(r"-response[-:]", low) or "response" in low:
        return 1
    return 2


# ─────────────────────────────────────────────────────────────────────────────
#  FOLDER SEGMENT STRIPPING
# ─────────────────────────────────────────────────────────────────────────────

# These path components are folder wrappers added by zip tools; strip them
# before classifying or building output filenames.
_FOLDER_SEGMENTS = frozenset({
    "Java Backend Logs", "JS Node Logs",
    "LH Logs", "SabreNDCAPIService Logs",
    "_Unknown Logs",
})
# Zip root folders like "TJS11700000127818 - RCA" or "TJ1153165387306 - RCA"
_ZIP_ROOT_RE = re.compile(r"^TJ[A-Z0-9]+ - (RCA|Formatted Logs)$", re.IGNORECASE)

KNOWN_LOG_STARTS = (
    "API ", "LH ", "SabreNDCAPIService ",
    "Review", "REVIEW", "Book-", "Book ",
    "SeatMap", "FareRule",
    "Retrieve", "ConfirmBook",
    "Cancel", "Void", "Reissue", "Split",
    "Ticketing", "Ancillary", "Reprice",
    "2_Session", "Structure", "Session", "TravelPort", "AirSales",
    "TripInfo",
)


def ident_from_entry(entry_name: str) -> str:
    """
    Strip wrapping folder segments and return the meaningful identifier
    portion of the entry path — preserving embedded "/" in Java log paths.
    """
    name = entry_name.replace("\\", "/")
    parts = name.split("/")

    for i, part in enumerate(parts):
        # Skip macOS junk and known folder wrappers
        if (part in _FOLDER_SEGMENTS
                or _ZIP_ROOT_RE.match(part)
                or part in ("__MACOSX", ".DS_Store")
                or part.startswith("._")):
            continue
        clean = re.sub(r"^\d+\.", "", part)  # strip leading "N." index
        if any(clean.startswith(k) for k in KNOWN_LOG_STARTS):
            rebuilt = "/".join(parts[i:])
            return re.sub(r"^\d+\.", "", rebuilt)

    return re.sub(r"^\d+\.", "", parts[-1])


# ─────────────────────────────────────────────────────────────────────────────
#  TIMESTAMP & SORT HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def extract_timestamp(name: str) -> datetime | None:
    """Extract datetime from a filename/entry path."""
    match = TIMESTAMP_RE.search(name)
    raw = match.group(1) if match else None

    if raw is None:
        alt = re.search(r"(\d{4}-\d{2}-\d{2}_\d{2}:\d{2}:\d{2}\.\d+)", name)
        raw = alt.group(1) if alt else None

    if raw is None:
        return None

    try:
        return datetime.strptime(raw, "%Y-%m-%d_%H:%M:%S.%f")
    except ValueError:
        try:
            dt_part, ms = raw.split(".")
            return datetime.strptime(
                f"{dt_part}.{ms.ljust(6,'0')}", "%Y-%m-%d_%H:%M:%S.%f"
            )
        except Exception:
            return None


def sort_key_ts_reqres(entry_name: str):
    """
    Primary sort  : timestamp (ascending)
    Tie-break sort: Request (0) before Response (1) before other (2)
    """
    ts   = extract_timestamp(entry_name) or datetime.max
    order = _req_res_order(entry_name)
    return (ts, order)


def sort_key_ts_reqres_dict(pe: dict):
    """Same but for parsed supplier dicts (uses gen_time + full_name)."""
    order = _req_res_order(pe["full_name"])
    return (pe["gen_time"], order)


# ─────────────────────────────────────────────────────────────────────────────
#  FILENAME HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def flat_stem(entry_name: str) -> str:
    """
    Return a clean, flat stem (no "/" separators, no leading index, no ext).
    "API Request-fms/v1/review/:599963:…txt"
      → "API Request-fms_v1_review_:599963:…"
    """
    ident = ident_from_entry(entry_name)
    flat  = ident.replace("/", "_")
    flat  = os.path.splitext(flat)[0]
    flat  = re.sub(r"^\d+\.", "", flat)
    return flat


WINDOWS_BAD_CHARS = re.compile(r'[:*?"<>|\\]')
SAFE_NAMES = False   # set from --safe-names


def out_name(name: str) -> str:
    """Output file or folder name; with --safe-names, valid on Windows too."""
    return WINDOWS_BAD_CHARS.sub("-", name) if SAFE_NAMES else name


# ─────────────────────────────────────────────────────────────────────────────
#  FORMAT HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def fmt_json_bytes(raw: bytes) -> tuple[str, bool]:
    try:
        return json.dumps(json.loads(raw.decode("utf-8")),
                          indent=4, ensure_ascii=False), True
    except Exception:
        return raw.decode("utf-8", errors="replace"), False


def fmt_json_str(s: str) -> tuple[str, bool]:
    try:
        return json.dumps(json.loads(s), indent=4, ensure_ascii=False), True
    except Exception:
        return s, False


def fmt_xml_str(s: str) -> tuple[str, bool]:
    try:
        parsed = minidom.parseString(s.encode("utf-8"))
        pretty = parsed.toprettyxml(indent="    ", encoding="UTF-8").decode("utf-8")
        lines  = [ln for ln in pretty.splitlines() if ln.strip()]
        return "\n".join(lines), True
    except Exception:
        return s, False


# ─────────────────────────────────────────────────────────────────────────────
#  CLASSIFICATION
# ─────────────────────────────────────────────────────────────────────────────

def classify(full_entry: str, content: bytes) -> str:
    """
    Classify a log entry into:
      'java_backend' | 'js_node' | 'supplier' | 'unknown'

    Priority
    --------
    1. Java Backend  — identifier starts with "API Request-" or "API Response-"
    2. Supplier      — content is a JSON wrapper {generationTime, logData, …}
                       (checked BEFORE JS Node so supplier-named files
                        aren't mis-classified by the JS Node regex)
    3. JS Node       — identifier contains  -Request-  or  -Response-
                       (hyphen on both sides), or the newer
                       -<supplier id>-Request:  /  -<supplier id>-Response:
    4. unknown
    """
    ident = ident_from_entry(full_entry)

    # 1. Java Backend (hardest prefix rule — unambiguous)
    if any(ident.startswith(p) for p in JAVA_BACKEND_PREFIXES):
        return "java_backend"

    # 2. Supplier wrapper (content-based — detect BEFORE JS Node regex)
    try:
        candidate = json.loads(content.decode("utf-8").strip())
        if (isinstance(candidate, dict)
                and "generationTime" in candidate
                and "logData" in candidate):
            return "supplier"
    except Exception:
        pass

    # 3. JS Node — smart future-proof pattern match
    #    Any filename with  -Request-  or  -Response-  (hyphen both sides)
    if JS_NODE_RE.search(ident):
        return "js_node"

    return "unknown"


# ─────────────────────────────────────────────────────────────────────────────
#  SOURCE READER
# ─────────────────────────────────────────────────────────────────────────────

def iter_txt_files(source: str):
    """Yield (full_entry_name, content_bytes) for every .txt in zip or folder."""
    def is_junk(name: str) -> bool:
        return any(
            p.startswith("._") or p in ("__MACOSX", ".DS_Store")
            for p in name.replace("\\", "/").split("/")
        )

    if zipfile.is_zipfile(source):
        with zipfile.ZipFile(source, "r") as zf:
            for info in zf.infolist():
                entry = info.filename.replace("\\", "/")
                if is_junk(entry) or info.is_dir():
                    continue
                if not entry.lower().endswith(".txt"):
                    continue
                yield entry.lstrip("/"), zf.read(info)

    elif os.path.isdir(source):
        for dp, dns, fns in os.walk(source):
            dns.sort()  # fixed order, so logs with equal timestamps keep a stable order
            for fn in sorted(fns):
                if not fn.lower().endswith(".txt"):
                    continue
                full = os.path.join(dp, fn)
                rel  = os.path.relpath(full, source)
                if is_junk(rel):
                    continue
                with open(full, "rb") as f:
                    yield rel.replace("\\", "/"), f.read()

    else:
        raise ValueError(f"Source must be a .zip file or a directory: {source!r}")


# ─────────────────────────────────────────────────────────────────────────────
#  ZIP RESOLUTION & EXTRACTION
# ─────────────────────────────────────────────────────────────────────────────

def resolve_source(name: str) -> str | None:
    """
    Accept a zip path, a zip name without the ".zip" extension, or a folder.
    Returns the existing path, or None when nothing matches.
    """
    if os.path.exists(name):
        return name
    if not name.lower().endswith(".zip") and os.path.isfile(name + ".zip"):
        return name + ".zip"
    return None


def zip_base_name(zip_path: str) -> str:
    base = os.path.basename(os.path.normpath(zip_path))
    if base.lower().endswith(".zip"):
        base = base[:-4]
    return base


# Every folder this tool creates gets this marker file. An existing folder is
# only deleted and rebuilt when it has the marker (or is clearly an output of
# an older version), so a mistyped --output-dir can never wipe real data.
MARKER = ".created_by_log_bucket_sorter"


class SafetyError(Exception):
    pass


def _old_version_folder(path: str, kind: str) -> bool:
    """Folders made before markers existed: recognised by name and contents."""
    name = os.path.basename(os.path.normpath(path))
    if kind == "extract":
        return name.endswith(" - Extracted")
    if not name.endswith(" - Formatted Logs"):
        return False
    return all(
        e in (MARKER, ".DS_Store")
        or (os.path.isdir(os.path.join(path, e)) and e.endswith(" Logs"))
        for e in os.listdir(path)
    )


def check_clearable(path: str, kind: str) -> None:
    """Raise SafetyError unless path is absent, empty, or a folder this tool made."""
    if os.path.islink(path) or (os.path.exists(path) and not os.path.isdir(path)):
        raise SafetyError(f"{path!r} exists and is not a folder. Pick another {kind} folder.")
    if os.path.isdir(path) and os.listdir(path) and not (
            os.path.exists(os.path.join(path, MARKER)) or _old_version_folder(path, kind)):
        raise SafetyError(
            f"Refusing to clear {path!r}: it has files and was not created by this tool. "
            f"Pick another {kind} folder, or empty it yourself.")


def prepare_dir(path: str, kind: str) -> None:
    """Create an empty folder at path, clearing it only if this tool made it."""
    check_clearable(path, kind)
    if os.path.isdir(path):
        print(f"  ⚠  Clearing existing {kind} folder: {path!r}")
        shutil.rmtree(path)
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, MARKER), "w", encoding="utf-8") as f:
        f.write("Created by log_bucket_sorter.py. This folder is rebuilt on every run.\n")


def _is_within(child: str, parent: str) -> bool:
    child, parent = os.path.realpath(child), os.path.realpath(parent)
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def extract_zip(zip_path: str, extract_dir: str, verbose: bool) -> int:
    """
    Extract every entry of zip_path into extract_dir.
    Skips macOS junk (__MACOSX, ._*, .DS_Store) and refuses entries that
    would land outside extract_dir (zip-slip protection).
    Returns the number of files extracted.
    """
    prepare_dir(extract_dir, "extract")

    root = os.path.realpath(extract_dir)
    count = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            parts = [p for p in name.split("/") if p]
            if not parts or info.is_dir():
                continue
            if any(p == "__MACOSX" or p == ".DS_Store" or p.startswith("._")
                   for p in parts):
                continue

            target = os.path.realpath(os.path.join(root, *parts))
            if os.path.commonpath([root, target]) != root:
                print(f"    ❌ Skipping unsafe zip entry: {info.filename!r}")
                continue

            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            count += 1
            if verbose:
                print(f"    📄 extracted {name}")

    print(f"  📂 Extracted {count} files → {extract_dir}/\n")
    return count


# ─────────────────────────────────────────────────────────────────────────────
#  BUCKET PROCESSORS
# ─────────────────────────────────────────────────────────────────────────────

def process_java_backend(entries, output_dir, folder_name, do_format, verbose):
    """
    Sort Java Backend logs by timestamp, tie-break Request before Response,
    write numbered pretty .json (or raw .txt if --no-format-java).
    """
    bucket_dir = os.path.join(output_dir, folder_name)
    os.makedirs(bucket_dir, exist_ok=True)

    entries.sort(key=lambda x: sort_key_ts_reqres(x[0]))

    saved = 0
    for idx, (full_name, content) in enumerate(entries, 1):
        stem = flat_stem(full_name)
        if do_format:
            text, ok = fmt_json_bytes(content)
            if not ok and verbose:
                print(f"    ⚠  Java – not valid JSON, saving raw:  {full_name}")
            ext = ".json"
        else:
            text = content.decode("utf-8", errors="replace")
            ext  = ".txt"

        out = out_name(f"{idx}.{stem}{ext}")
        with open(os.path.join(bucket_dir, out), "w", encoding="utf-8") as f:
            f.write(text)
        saved += 1
        if verbose:
            ts = extract_timestamp(full_name)
            print(f"    ✅ [{idx:03d}] {out}  (ts={ts})")

    print(f"  📁 {folder_name:<34} → {saved} files written")
    return saved


def process_js_node(entries, output_dir, folder_name, do_format, verbose):
    """
    Sort JS Node logs by timestamp, tie-break Request before Response,
    write numbered pretty .json (or raw .txt if --no-format-jsnode).
    """
    bucket_dir = os.path.join(output_dir, folder_name)
    os.makedirs(bucket_dir, exist_ok=True)

    entries.sort(key=lambda x: sort_key_ts_reqres(x[0]))

    saved = 0
    for idx, (full_name, content) in enumerate(entries, 1):
        stem = flat_stem(full_name)
        if do_format:
            text, ok = fmt_json_bytes(content)
            if not ok and verbose:
                print(f"    ⚠  JS Node – not valid JSON, saving raw:  {full_name}")
            ext = ".json"
        else:
            text = content.decode("utf-8", errors="replace")
            ext  = ".txt"

        out = out_name(f"{idx}.{stem}{ext}")
        with open(os.path.join(bucket_dir, out), "w", encoding="utf-8") as f:
            f.write(text)
        saved += 1
        if verbose:
            ts = extract_timestamp(full_name)
            print(f"    ✅ [{idx:03d}] {out}  (ts={ts})")

    print(f"  📁 {folder_name:<34} → {saved} files written")
    return saved


def process_supplier(entries, output_dir, supplier_dir_override, verbose):
    """
    Unwrap supplier logs, group by sourceName, sort by generationTime
    (tie-break: Request before Response), write pretty XML or JSON.
    """
    parsed = []
    for full_name, content in entries:
        try:
            wrapper = json.loads(content.decode("utf-8").strip())
        except Exception as e:
            print(f"    ❌ Wrapper parse error [{full_name}]: {e}")
            continue

        gen_time = None
        gen_time_str = wrapper.get("generationTime", "")
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S",
                    "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
            try:
                gen_time = datetime.strptime(gen_time_str, fmt)
                break
            except Exception:
                pass

        if gen_time is None:
            gen_time = extract_timestamp(full_name) or datetime.max
            if verbose and gen_time is not datetime.max:
                print(f"    ⚠  Supplier – used filename ts as fallback: {full_name}")

        parsed.append({
            "full_name":   full_name,
            "gen_time":    gen_time,
            "log_data":    wrapper.get("logData", ""),
            "is_xml":      bool(wrapper.get("isXML", False)),
            "is_json":     bool(wrapper.get("isJSON", False)),
            "source_name": (wrapper.get("sourceName") or "UNKNOWN").strip(),
        })

    if not parsed:
        print("  ⚠  Supplier Logs — no parseable entries found.")
        return 0

    groups: dict[str, list] = defaultdict(list)
    for pe in parsed:
        groups[pe["source_name"]].append(pe)

    total = 0
    for source_name, group in sorted(groups.items()):
        # Sort by generationTime, then Request before Response on tie
        group.sort(key=sort_key_ts_reqres_dict)

        folder_name = out_name(supplier_dir_override or f"{source_name} Logs")
        bucket_dir  = os.path.join(output_dir, folder_name)
        os.makedirs(bucket_dir, exist_ok=True)

        saved = 0
        for idx, pe in enumerate(group, 1):
            data    = pe["log_data"]
            is_xml  = pe["is_xml"]
            is_json = pe["is_json"]
            fn      = pe["full_name"]
            stripped = data.strip()

            if is_xml:
                text, ok = fmt_xml_str(data)
                ext = ".xml"
                if not ok and verbose:
                    print(f"    ⚠  XML pretty-print failed, raw saved: {fn}")
            elif is_json:
                text, ok = fmt_json_str(data)
                ext = ".json"
                if not ok and verbose:
                    print(f"    ⚠  JSON pretty-print failed, raw saved: {fn}")
            else:
                if stripped.startswith("<"):
                    text, ok = fmt_xml_str(data)
                    ext = ".xml"
                elif stripped.startswith(("{", "[")):
                    text, ok = fmt_json_str(data)
                    ext = ".json"
                else:
                    text = data
                    ext  = ".txt"
                    if verbose:
                        print(f"    ⚠  Unknown format → .txt: {fn}")

            stem = flat_stem(fn)
            out  = out_name(f"{idx}.{stem}{ext}")
            with open(os.path.join(bucket_dir, out), "w", encoding="utf-8") as f:
                f.write(text)
            saved += 1
            if verbose:
                print(f"    ✅ [{idx:03d}] {out}  (ts={pe['gen_time']})")

        print(f"  📁 {folder_name:<34} → {saved} files written")
        total += saved

    return total


def process_unknown(entries, output_dir, verbose):
    """Copy unclassified files to '_Unknown Logs/' for manual review."""
    if not entries:
        return 0
    bucket_dir = os.path.join(output_dir, "_Unknown Logs")
    os.makedirs(bucket_dir, exist_ok=True)

    # Still sort unknowns by timestamp + Request/Response order
    entries.sort(key=lambda x: sort_key_ts_reqres(x[0]))

    # Numbered like the other buckets, so two files with the same name can't
    # overwrite each other.
    for idx, (full_name, content) in enumerate(entries, 1):
        out = out_name(f"{idx}.{flat_stem(full_name)}{os.path.splitext(full_name)[-1]}")
        with open(os.path.join(bucket_dir, out), "wb") as f:
            f.write(content)
        if verbose:
            print(f"    ⚠  Unknown → {out}")

    print(f"  📁 {'_Unknown Logs':<34} → {len(entries)} files  (review manually)")
    return len(entries)


# ─────────────────────────────────────────────────────────────────────────────
#  MAIN ORCHESTRATOR
# ─────────────────────────────────────────────────────────────────────────────

def run(source: str, args: argparse.Namespace):
    global SAFE_NAMES
    SAFE_NAMES = bool(getattr(args, "safe_names", False))
    is_zip = zipfile.is_zipfile(source)

    # ── Determine output directory ────────────────────────────────────────────
    if args.output_dir:
        output_dir = args.output_dir
    else:
        base = zip_base_name(source) if is_zip else os.path.basename(os.path.normpath(source))
        # Strip any existing " - RCA" or " - Formatted Logs" suffix to avoid doubling
        base = re.sub(r"\s*-\s*(RCA|Formatted\s+Logs)\s*$", "", base, flags=re.IGNORECASE)
        output_dir = f"{base} - Formatted Logs"

    # A zip is read directly. It is extracted to disk only when asked to,
    # and that copy is kept.
    extract_dir = None
    if is_zip and (args.keep_extracted or args.extract_dir):
        extract_dir = args.extract_dir or os.path.join(
            os.path.dirname(os.path.abspath(source)),
            f"{zip_base_name(source)} - Extracted",
        )

    # ── Safety checks before anything is deleted ──────────────────────────────
    if _is_within(source, output_dir):
        raise SafetyError(f"The output folder {output_dir!r} contains the source. "
                          f"Pick another --output-dir.")
    if extract_dir:
        if _is_within(extract_dir, output_dir) or _is_within(output_dir, extract_dir):
            raise SafetyError("--extract-dir and --output-dir must be separate folders.")
        if _is_within(source, extract_dir):
            raise SafetyError(f"The extract folder {extract_dir!r} contains the source zip. "
                              f"Pick another --extract-dir.")
        check_clearable(extract_dir, "extract")   # check both before clearing either

    prepare_dir(output_dir, "output")

    print(f"\n{'═' * 68}")
    print(f"  LOG BUCKETING & FORMATTING")
    print(f"  Source  : {source}")
    print(f"  Output  : {output_dir}/")
    print(f"{'═' * 68}\n")

    # ── Read the zip (or folder); extract a copy only if asked ───────────────
    if extract_dir:
        extract_zip(source, extract_dir, args.verbose)
    work_dir = source

    # ── Collect & classify ────────────────────────────────────────────────────
    java:     list[tuple[str, bytes]] = []
    jsnode:   list[tuple[str, bytes]] = []
    supplier: list[tuple[str, bytes]] = []
    unknown:  list[tuple[str, bytes]] = []

    total = 0
    for full_name, content in iter_txt_files(work_dir):
        total += 1
        bucket = classify(full_name, content)
        if   bucket == "java_backend": java.append((full_name, content))
        elif bucket == "js_node":      jsnode.append((full_name, content))
        elif bucket == "supplier":     supplier.append((full_name, content))
        else:                          unknown.append((full_name, content))

    print(f"  Scanned {total} .txt files:")
    print(f"    ├─ Java Backend  : {len(java)}")
    print(f"    ├─ JS Node       : {len(jsnode)}")
    print(f"    ├─ Supplier      : {len(supplier)}")
    print(f"    └─ Unknown       : {len(unknown)}\n")

    # ── Process each bucket ───────────────────────────────────────────────────
    process_java_backend(java,     output_dir, args.java_dir,
                         not args.no_format_java,   args.verbose)
    process_js_node(     jsnode,   output_dir, args.jsnode_dir,
                         not args.no_format_jsnode, args.verbose)
    process_supplier(    supplier, output_dir, args.supplier_dir, args.verbose)
    process_unknown(     unknown,  output_dir, args.verbose)

    # ── Optional ZIP ──────────────────────────────────────────────────────────
    if args.zip_output:
        zip_path = f"{output_dir}.zip"
        print(f"\n  📦 Packing: {zip_path}")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for dp, _, fns in os.walk(output_dir):
                for fn in fns:
                    if fn == MARKER:
                        continue
                    full = os.path.join(dp, fn)
                    arc  = os.path.relpath(full, os.path.dirname(output_dir))
                    zf.write(full, arc)
        print(f"  ✅ {zip_path}  ({os.path.getsize(zip_path)//1024:,} KB)")

    if extract_dir:
        print(f"\n  📂 Extracted copy kept: {extract_dir}/")

    print(f"\n{'═' * 68}")
    print(f"  ✅ ALL DONE  →  {output_dir}/")
    print(f"{'═' * 68}\n")


# ─────────────────────────────────────────────────────────────────────────────
#  CLI
# ─────────────────────────────────────────────────────────────────────────────

def build_parser():
    p = argparse.ArgumentParser(
        prog="log_bucket_sorter.py",
        description="Bucket, sort by timestamp, and format log files from a ZIP or folder.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("source",
        help="Input .zip file (\".zip\" extension optional) or folder of raw .txt log files")
    p.add_argument("--extract-dir", default=None, metavar="DIR",
        help="Also extract the zip to DIR and keep it (implies --keep-extracted)")
    p.add_argument("--keep-extracted", action="store_true",
        help="Also extract the zip to '<zip_name> - Extracted' next to it and keep it "
             "(default: the zip is read directly, nothing is extracted)")
    p.add_argument("--safe-names", action="store_true",
        help='Replace : * ? " < > | in output file and folder names with "-", '
             "so the output also works on Windows")
    p.add_argument("--output-dir", default=None, metavar="DIR",
        help="Output directory  (default: '<source_name> - Formatted Logs')")
    p.add_argument("--zip-output", action="store_true",
        help="Also create a .zip archive of the output folder")
    p.add_argument("--java-dir",  default="Java Backend Logs", metavar="NAME",
        help='Java Backend folder name  (default: "Java Backend Logs")')
    p.add_argument("--jsnode-dir", default="JS Node Logs", metavar="NAME",
        help='JS Node folder name  (default: "JS Node Logs")')
    p.add_argument("--supplier-dir", default=None, metavar="NAME",
        help='Override supplier folder name  (default: "<sourceName> Logs")')
    p.add_argument("--no-format-java", action="store_true",
        help="Save Java Backend logs as raw .txt instead of formatted .json")
    p.add_argument("--no-format-jsnode", action="store_true",
        help="Save JS Node logs as raw .txt instead of formatted .json")
    p.add_argument("-v", "--verbose", action="store_true",
        help="Print per-file processing details")
    return p


if __name__ == "__main__":
    parser = build_parser()
    args   = parser.parse_args()

    source = resolve_source(args.source)
    if source is None:
        print(f"❌  Source not found: {args.source!r} (also tried {args.source + '.zip'!r})")
        sys.exit(1)

    try:
        run(source, args)
    except SafetyError as exc:
        print(f"\n❌  {exc}")
        sys.exit(2)
    except Exception as exc:
        print(f"\n❌  Fatal error: {exc}")
        traceback.print_exc()
        sys.exit(1)
