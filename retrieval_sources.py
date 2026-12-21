"""Trusted, explicit snapshot construction. No request-supplied filesystem paths."""
from contextlib import contextmanager
import hashlib
import json
import os
import re
import stat


MAX_BYTES = 64 * 1024**2
MAX_UNITS = 100000
UNITS = frozenset(("in", "mm", "cm", "m", "ft", "µm", "kg", "g", "lb", "N", "lbf",
                   "N·m", "ft·lbf", "Pa", "kPa", "MPa", "GPa", "psi", "ksi", "TPI",
                   "°C", "°F", "s", "ms", "Hz", "V", "A", "W", "%"))


def check(condition):
    if not condition:
        raise ValueError("invalid retrieval input")


def key(value):
    check(type(value) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value))
    return value


@contextmanager
def directory(root, parts):
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in parts:
            check(part not in ("", ".", "..") and "/" not in part and "\\" not in part)
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def read(fd, name, *, optional=False, digest=False, maximum=MAX_BYTES):
    check("/" not in name and "\\" not in name and name not in ("", ".", ".."))
    try:
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        if optional:
            return None
        raise
    with os.fdopen(handle, "rb") as stream:
        info = os.fstat(handle)
        check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        if digest:
            return hashlib.file_digest(stream, "sha256").hexdigest()
        check(info.st_size <= maximum)
        data = stream.read(info.st_size + 1)
        check(len(data) == info.st_size)
        return data


def layouts(fd, doc_id):
    raw = read(fd, "table_layout.json", optional=True)
    if raw is None:
        return
    manifest = json.loads(raw)
    check(manifest.get("doc_id", doc_id) in ("", doc_id))
    remaining = MAX_BYTES
    check(len(manifest["layouts"]) <= 4096)
    for item in manifest["layouts"]:
        lid = key(item["layout_id"])
        if manifest.get("storage_mode") == "sharded":
            check(item["file"] == f"table_layouts/{lid}.json")
            with directory_at(fd, "table_layouts") as shards:
                payload = read(shards, lid + ".json", maximum=remaining)
                remaining -= len(payload)
                layout = json.loads(payload)
            check(layout["layout_id"] == lid and layout.get("doc_id", doc_id) == doc_id)
            check(item.get("page_number", layout.get("page_number")) == layout.get("page_number"))
            yield layout
        else:
            yield item


@contextmanager
def directory_at(fd, name):
    child = os.open(name, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
    try:
        yield child
    finally:
        os.close(child)


def passage(entry, cleaned, remaining):
    start, end = entry.get("source_char_start"), entry.get("source_char_end")
    warnings = []
    if type(start) is int and type(end) is int and 0 <= start < end <= len(cleaned):
        check(end - start <= remaining)
        remaining -= end - start
        text = cleaned[start:end].strip()
    else:
        text = entry.get("search_text") or entry.get("preview", "")
        warnings.append("index text only; may be incomplete")
    kind = entry.get("content_type", "prose")
    if entry.get("extraction_warning") or entry.get("layout_hint") == "equation" or kind in (
        "equation", "table", "figure"
    ):
        warnings.append("verify extraction against original")
    fields = ("major_section", "section_heading", "subheading", "table_caption")
    return remaining, dict(text=text, content_type=kind, warnings=warnings,
                sections=[entry[f] for f in fields if entry.get(f)],
                page_start=entry.get("page_start"), page_end=entry.get("page_end"),
                section_printed_page=entry.get("section_printed_page") or entry.get("printed_page"),
                estimated_printed_page=entry.get("estimated_printed_page"),
                entry_index=entry["entry_index"],
                layout_id=entry.get("table_layout_id"),
                figure_ids=entry.get("figure_layout_ids", []),
                figure_labels=entry.get("figure_search_text", ""))


def document(root, doc_id):
    with directory(root, ["_archive_data", "documents", key(doc_id)]) as fd:
        meta = json.loads(read(fd, "metadata.json"))
        check(meta["doc_id"] == doc_id)
        check(meta.get("stored_source_filename", "source.pdf") == "source.pdf")
        fingerprint = read(fd, "source.pdf", digest=True)
        cleaned = (read(fd, "cleaned_text.txt", optional=True) or b"").decode()
        entries = json.loads(read(fd, "structural_index.json"))
        check(len(entries) <= MAX_UNITS)
        remaining = MAX_BYTES
        units = []
        for i, entry in enumerate(entries):
            check(type(entry["entry_index"]) is int and entry["entry_index"] == i)
            remaining, unit = passage(entry, cleaned, remaining)
            units.append(unit)
        tables = {}
        for layout in layouts(fd, doc_id):
            lid = layout["layout_id"]
            check(lid not in tables)
            grid = layout["grid"]
            check(type(grid) is list and all(
                type(row) is list and all(v is None or type(v) is str for v in row)
                for row in grid))
            check(all(type(cell) is dict for cell in layout.get("cells", [])))
            tables[lid] = layout
    return meta, fingerprint, units, tables


def note(root, note_id, relative):
    parts = str(relative).split("/")
    check(parts[0] not in ("_archive_data", "_generated") and parts[-1].endswith(".md"))
    with directory(root, parts[:-1]) as fd:
        raw = read(fd, parts[-1])
    header, sep, body = raw.decode().replace("\r\n", "\n").partition("\n\n")
    meta = {}
    for line in header.splitlines():
        name, _, value = line.partition(":")
        field = name.strip().lower()
        check(field != "note_id" or field not in meta)
        meta[field] = value.strip()
    check(sep and meta.get("note_id") == key(note_id))
    meta["aliases"] = [s.strip() for s in meta.get("aliases", "").split(",") if s.strip()]
    units = []
    start = 0
    while start < len(body) or not units:
        end = min(start + 8192, len(body))
        if end < len(body):
            boundary = body.rfind("\n", start + 4096, end)
            if boundary < 0:
                # Prefer a word boundary over cutting a designation in two.
                boundary = max(body.rfind(char, start + 4096, end) for char in " \t")
            if boundary < 0:
                # An unusually long token stays intact, even if it exceeds the wire budget.
                match = re.compile(r"\s").search(body, end)
                boundary = match.start() if match else len(body) - 1
            end = boundary + 1
        units.append(dict(text=body[start:end], content_type="note", warnings=[], sections=[],
                          entry_index=None, note_offset=start, page_start=None, page_end=None,
                          layout_id=None))
        start = end
    return meta, hashlib.sha256(raw).hexdigest(), units, {}


def cell_at(layout, row, column):
    grid = layout["grid"]
    if row > len(grid) or column > len(grid[row-1]):
        return None
    heading = grid[0][column-1] if column <= len(grid[0]) else None
    label = grid[row-1][0]
    match = re.search(r"\(([^()]+)\)\s*$", heading or "")
    coords = next((c for c in layout.get("cells", [])
                   if (c.get("row_index"), c.get("column_index")) == (row-1, column-1)), {})
    return dict(row=row, column=column, value=grid[row-1][column-1],
                heading=heading, row_label=label, units=match[1] if match and match[1] in UNITS else None,
                caption=layout.get("caption"), footnotes=layout.get("footnotes"),
                bbox=coords.get("bbox"), source_cell_bbox=coords.get("source_cell_bbox"),
                table_bbox=layout.get("bbox"), recovery_status=layout.get("recovery_status"))
