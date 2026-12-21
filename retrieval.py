"""ARC-001 v1. Give consumers the JSON request boundary only."""
from collections import defaultdict
from copy import deepcopy
import hashlib
import heapq
import json
import re
from threading import RLock

from retrieval_sources import cell_at, check, document, key, note

CATEGORIES = ("reference", "operator", "project", "verified_observation",
              "procedure", "hypothesis", "deferred_idea")
OPS = {
    "status": set(), "source": {"ref"}, "resolve": {"ref"},
    "expand": {"ref", "radius"},
    "table": {"doc_id", "layout_id", "row", "column"},
    "search": {"query", "phrases", "identifiers", "documents", "categories",
               "sources", "limit"},
}
# Preserve connectors within specifications and inch marks. Never strip # or
# decompose a compound number into smaller searchable numbers.
TOKEN = re.compile(r'M\d+\s*×\s*\d+(?:\.\d+)?(?![\w/-]|\.\d)|'
                   r'[#.±−+-]?\w+(?:[./·×–−+-]\w+)*(?:(?<=\d)["″%])?')


def tokens(text):
    for match in TOKEN.finditer(text):
        word = match[0]
        yield word if any(c.isdigit() for c in word) or "·" in word else word.casefold()


def bounded(value, maximum):
    check(type(value) is int and 1 <= value <= maximum)
    return value


def string(value, maximum=256):
    check(type(value) is str and 0 < len(value) <= maximum and value.strip()
          and value.isprintable())
    return value


def validate(req, scope):
    check(type(req) is dict and len(req) <= 12)
    op = string(req.get("op"), 16)
    check(op in OPS and req.keys() <= OPS[op] | {"op", "version", "scope", "max_bytes"})
    check(type(req.get("version")) is int and req["version"] == 1)
    check(string(req.get("scope"), 128) == scope)
    bounded(req.get("max_bytes", 65536), 262144)
    if op == "search":
        bounded(req.get("limit", 5), 32)
        if "query" in req:
            string(req["query"], 512)
        for name in ("phrases", "identifiers", "documents", "categories", "sources"):
            if name in req:
                items = req[name]
                check(type(items) is list and 1 <= len(items) <= 16)
                for item in items:
                    if name == "documents":
                        key(item)
                    else:
                        string(item)
        check(set(req.get("categories", [])) <= set(CATEGORIES))
        check(set(req.get("sources", [])) <= {"pdf", "note"})
        check(any(k in req for k in ("query", "phrases", "identifiers")))
    elif op == "table":
        key(req.get("doc_id"))
        key(req.get("layout_id"))
        for field in ("row", "column"):
            bounded(req.get(field), 1000000)
    elif op != "status":
        string(req.get("ref"), 320)
        if op == "expand":
            bounded(req.get("radius", 1), 4)
    return op


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode()


class Snapshot:
    def __init__(self, doc_id, category, source, data):
        meta, fingerprint, units, self.tables = data
        self.category = category
        self.source = source
        self.units = units
        self.structural_count = len(units)
        self.common = dict(doc_id=doc_id, category=category, source=source,
                           title=meta.get("title"), author=meta.get("author"),
                           edition=meta.get("edition") or meta.get("revision"),
                           fingerprint=fingerprint)
        aliases = meta.get("aliases", [])
        check(type(aliases) is list)
        metadata_text = " ".join([meta.get("title") or "", *aliases])
        check(len(metadata_text) <= 16384)
        self.metadata = set(tokens(metadata_text))
        self.postings = defaultdict(set)
        self.headings = []
        self.table_indices = {}
        # Bind citations to the exact snapshot, including extraction and edition.
        digest = hashlib.sha256(encode(self.common))
        for lid, layout in self.tables.items():
            digest.update(encode(layout))
            self.table_indices[lid] = len(units)
            page = layout.get("page_number")
            rows = [" | ".join("" if v is None else str(v) for v in row)
                    for row in layout["grid"]]
            units.append(dict(text="\n".join(rows), content_type="table",
                              sections=[layout.get("caption") or ""], layout_id=lid,
                              page_start=page, page_end=page, entry_index=None,
                              warnings=["verify grid, headers and units against original"]))
        remaining = 2_000_000
        for i, unit in enumerate(units):
            digest.update(encode(unit))
            heading = "\n".join([*unit["sections"], unit.get("figure_labels", ""),
                                 unit["content_type"]])
            self.headings.append(set(tokens(heading)))
            for word in tokens(unit["text"]):
                self.postings[word].add(i)
                remaining -= 1
                check(remaining >= 0)
            remaining -= len(self.headings[-1])
            check(remaining >= 0)
            for word in self.headings[-1]:
                self.postings[word].add(i)
        self.prefix = f"{doc_id}:{digest.hexdigest()}:"

    def search(self, req):
        query = set(tokens(req.get("query", "")))
        if "query" in req and not query:
            return
        required = set()
        for spec in req.get("identifiers", []):
            if list(tokens(spec)) != [spec]:
                return
            required.add(spec)
        for phrase in req.get("phrases", []):
            required.update(tokens(phrase))
        # A technical query token is mandatory even in mixed natural prose.
        required.update(t for t in query if any(c.isdigit() for c in t) or "·" in t)
        postings = [self.postings.get(t, set()) for t in required]
        if postings:
            candidates = set.intersection(*sorted(postings, key=len))
        elif query and not query & self.metadata:
            candidates = set().union(*(self.postings.get(t, ()) for t in query))
        else:
            candidates = range(len(self.units))
        for i in candidates:
            unit = self.units[i]
            if "phrases" in req:
                fields = [unit["text"], *unit["sections"], unit.get("figure_labels", "")]
                if not all(any(p in field for field in fields) for p in req["phrases"]):
                    continue
            score = sum(4 * (i in self.postings.get(t, ())) +
                        3 * (t in self.headings[i]) + (t in self.metadata)
                        for t in query | required)
            yield score, self.prefix + str(i), self, i

    def result(self, i, score=None, coords=None):
        unit = self.units[i]
        ref = self.prefix + str(i)
        neighbors = [self.prefix + str(j) for j in (i-1, i+1)
                     if i < self.structural_count and 0 <= j < self.structural_count]
        item = dict(self.common, **unit, ref=ref, score=score, neighbors=neighbors)
        if coords:
            if i < self.structural_count:
                return None
            cell = cell_at(self.tables[unit["layout_id"]], *coords)
            if cell is None:
                return None
            item.update(cell=cell, text="", ref=f"{ref}:{coords[0]}:{coords[1]}")
            if cell["value"] in ("", None) or not cell["heading"] or not cell["row_label"]:
                item["warnings"] = [*item["warnings"], "missing cell or context"]
        return item


class ArchiveIndex:
    """One trusted consumer scope. Only the host may construct or change grants."""
    def __init__(self, notes_root, scope):
        self._root = notes_root
        self._scope = key(scope)
        self._docs = {}
        self._lock = RLock()

    def approve_document(self, doc_id, category="reference"):
        self._install(doc_id, category, "pdf", lambda: document(self._root, doc_id))

    def approve_note(self, note_id, relative, category="operator"):
        self._install(note_id, category, "note", lambda: note(self._root, note_id, relative))

    def _install(self, doc_id, category, source, load):
        with self._lock:
            self.revoke(doc_id)
            check(category in CATEGORIES)
            self._docs[doc_id] = Snapshot(doc_id, category, source, load())

    def revoke(self, doc_id):
        with self._lock:
            self._docs.pop(key(doc_id), None)

    def request(self, req):
        with self._lock:
            op = validate(req, self._scope)
            reply = dict(version=1, scope=self._scope, model_disclosure=False,
                         untrusted=True, results=[], truncated=False)
            if op == "status":
                reply["status"] = dict(documents=len(self._docs), operations=list(OPS),
                                       units=sum(len(d.units) for d in self._docs.values()),
                                       categories=sorted({d.category for d in self._docs.values()}))
                return reply
            remaining = req.get("max_bytes", 65536) - 2
            for item in self._retrieve(op, req):
                size = len(encode(item)) + bool(reply["results"])
                if size > remaining:
                    reply["truncated"] = True
                    continue
                remaining -= size
                reply["results"].append(deepcopy(item))
            return reply

    def _retrieve(self, op, req):
        if op == "search":
            docs = (d for name, d in self._docs.items()
                    if name in req.get("documents", [name])
                    and d.category in req.get("categories", [d.category])
                    and d.source in req.get("sources", [d.source]))
            hits = (hit for d in docs for hit in d.search(req))
            for score, _, doc, i in heapq.nsmallest(
                    req.get("limit", 5), hits, key=lambda h: (-h[0], h[1])):
                yield doc.result(i, score)
            return
        if op == "table":
            doc = self._docs.get(req["doc_id"])
            if not doc or req["layout_id"] not in doc.tables:
                return
            i = doc.table_indices[req["layout_id"]]
            coords = (req["row"], req["column"])
        else:
            parts = req["ref"].split(":")
            doc = self._docs.get(parts[0])
            if not doc or not req["ref"].startswith(doc.prefix) or len(parts) not in (3, 5):
                return
            if any(not re.fullmatch(r"0|[1-9][0-9]{0,6}", p) for p in parts[2:]):
                return
            i, *coords = map(int, parts[2:])
            if i >= len(doc.units) or any(c < 1 or c > 1000000 for c in coords):
                return
        item = doc.result(i, coords=coords)
        if item is None:
            return
        if op == "expand":
            if i < doc.structural_count:
                radius = req.get("radius", 1)
                for j in range(max(0, i-radius), min(i+radius+1, doc.structural_count)):
                    if j != i:
                        yield doc.result(j)
            return
        if op == "source":
            item.pop("cell", None)
            item["text"] = ""
        yield item
