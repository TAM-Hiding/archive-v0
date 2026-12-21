"""Trusted, explicit snapshot construction. No request-supplied filesystem paths."""
from contextlib import contextmanager
import hashlib
import json
import os
import re
import stat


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


def read(fd, name, *, optional=False, digest=False):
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
        check(info.st_size <= 64 * 1024**2)
        data = stream.read(info.st_size + 1)
        check(len(data) == info.st_size)
        return data


def layouts(fd, doc_id):
    raw = read(fd, "table_layout.json", optional=True)
    if raw is None:
        return
    manifest = json.loads(raw)
    check(manifest.get("doc_id", doc_id) in ("", doc_id))
    for item in manifest["layouts"]:
        lid = key(item["layout_id"])
        if manifest.get("storage_mode") == "sharded":
            check(item["file"] == f"table_layouts/{lid}.json")
            with directory_at(fd, "table_layouts") as shards:
                layout = json.loads(read(shards, lid + ".json"))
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


def passage(entry, cleaned):
    start, end = entry.get("source_char_start"), entry.get("source_char_end")
    warnings = []
    if type(start) is int and type(end) is int and 0 <= start < end <= len(cleaned):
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
    return dict(text=text, content_type=kind, warnings=warnings,
                sections=[entry[f] for f in fields if entry.get(f)],
                page_start=entry.get("page_start"), page_end=entry.get("page_end"),
                printed_page=entry.get("printed_page"), entry_index=entry["entry_index"],
                layout_id=entry.get("table_layout_id"),
                figure_ids=entry.get("figure_layout_ids", []),
                figure_caption=entry.get("figure_search_text", ""))


def document(root, doc_id):
    with directory(root, ["_archive_data", "documents", key(doc_id)]) as fd:
        meta = json.loads(read(fd, "metadata.json"))
        check(meta["doc_id"] == doc_id)
        check(meta.get("stored_source_filename", "source.pdf") == "source.pdf")
        fingerprint = read(fd, "source.pdf", digest=True)
        cleaned = (read(fd, "cleaned_text.txt", optional=True) or b"").decode()
        entries = json.loads(read(fd, "structural_index.json"))
        units = []
        for i, entry in enumerate(entries):
            check(type(entry["entry_index"]) is int and entry["entry_index"] == i)
            units.append(passage(entry, cleaned))
        tables = {}
        for layout in layouts(fd, doc_id):
            lid = layout["layout_id"]
            check(lid not in tables)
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
    unit = dict(text=body, content_type="note", warnings=[], sections=[],
                entry_index=None, page_start=None, page_end=None, layout_id=None)
    return meta, hashlib.sha256(raw).hexdigest(), [unit], {}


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
                heading=heading, row_label=label, units=match[1] if match else None,
                caption=layout.get("caption"), footnotes=layout.get("footnotes"),
                bbox=coords.get("bbox"), source_cell_bbox=coords.get("source_cell_bbox"),
                table_bbox=layout.get("bbox"), recovery_status=layout.get("recovery_status"))
