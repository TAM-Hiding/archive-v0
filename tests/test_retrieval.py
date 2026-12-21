import json
import os

import pytest

from retrieval import ArchiveIndex
from tools.arc_benchmark import make_fixture, fetch, TABLE, write_document
from tools.arc_client import Client


@pytest.fixture
def shop(tmp_path):
    return make_fixture(tmp_path)


@pytest.mark.parametrize("bad", [
    {"query": ""}, {"query": 4}, {"query": "x"*513}, {"version": True},
    {"op": "delete"}, {"scope": "other"}, {"limit": True}, {"limit": 33},
    {"phrases": "x"}, {"phrases": [""]}, {"identifiers": ["x"]*17},
    {"documents": ["../x"]}, {"categories": ["private"]}, {"sources": [None]},
    {"max_bytes": -1}, {"max_bytes": 262145}, {"path": "/etc/passwd"},
    {"op": "expand", "radius": 5, "ref": "x"}, {"op": "table", **TABLE, "row": 0, "column": 1},
])
def test_invalid(shop, bad):
    with pytest.raises(ValueError):
        shop.request({"op": "search", "scope": "shop", "version": 1, "query": "x", **bad})


def test_default_deny_and_revoke(shop, tmp_path):
    empty = ArchiveIndex(tmp_path, "shop")
    ref = fetch(shop, "search", query="engagement")[0]["ref"]
    assert empty.request(dict(op="status", version=1, scope="shop"))["status"]["documents"] == 0
    shop.revoke("handbook")
    for index in (shop, empty):
        for op in ("resolve", "source", "expand"):
            assert not fetch(index, op, ref=ref)
        assert not fetch(index, "table", **TABLE, row=2, column=2)
        for name in ("hidden", "unknown", "handbook"):
            assert not fetch(index, "search", query="panel", documents=[name])


def test_budget_and_copy(shop):
    req = dict(version=1, scope="shop", op="search", query="panel", max_bytes=40)
    assert shop.request(req)["truncated"] and not shop.request(req)["results"]
    hit = fetch(shop, "table", **TABLE, row=2, column=2)[0]
    hit["cell"]["footnotes"].clear()
    assert fetch(shop, "resolve", ref=hit["ref"])[0]["cell"]["footnotes"]
    assert not fetch(shop, "resolve", ref=hit["ref"] + ":1")
    assert fetch(shop, "search", phrases=["Panel clearance"], limit=1)
    assert not fetch(shop, "search", phrases=["Panel Clearance"])
    assert not fetch(shop, "search", query=".*")
    assert not fetch(shop, "search", query="10-320")


def test_notes_and_grants(tmp_path, shop):
    path = tmp_path / "memo.md"
    path.write_text("note_id: memo\ntitle: Tip\nauthor: A\ncategory: verified_observation\n\nPanel")
    shop.approve_note("memo", "memo.md", category="hypothesis")
    item, = fetch(shop, "search", query="panel", categories=["hypothesis"], sources=["note"])
    assert item["author"] == "A" and item["page_start"] is None
    assert not fetch(shop, "search", query="panel", categories=["verified_observation"])
    path.write_text(path.read_text() + " revised")
    shop.approve_note("memo", "memo.md")
    assert not fetch(shop, "resolve", ref=item["ref"])
    with pytest.raises(ValueError):
        shop.approve_note("another", "memo.md")
    with pytest.raises(ValueError):
        shop.approve_note("memo", "../memo.md")
    assert not fetch(shop, "search", sources=["note"], query="panel")


@pytest.mark.parametrize("attack", ["hardlink", "symlink", "directory", "manifest", "metadata"])
def test_cross_document_reads_fail_closed(tmp_path, shop, attack):
    docs = tmp_path / "_archive_data" / "documents"
    folder = docs / "handbook"
    path = folder / "structural_index.json"
    other = docs / "hidden" / path.name
    if attack in ("hardlink", "symlink"):
        path.unlink()
        (os.link if attack == "hardlink" else os.symlink)(other, path)
    elif attack == "directory":
        folder.rename(docs / "moved")
        folder.symlink_to(docs / "hidden")
    elif attack == "manifest":
        manifest = folder / "table_layout.json"
        data = json.loads(manifest.read_text())
        data["layouts"][0]["file"] = "../hidden/structural_index.json"
        manifest.write_text(json.dumps(data))
    else:
        path = folder / "metadata.json"
        path.write_text(json.dumps(dict(doc_id="handbook", stored_source_filename="../hidden/source.pdf")))
    with pytest.raises((ValueError, OSError)):
        shop.approve_document("handbook")
    assert not fetch(shop, "search", query="engagement")


def test_full_span_and_structure(tmp_path, shop):
    text = "a"*300 + " definition"
    folder = write_document(tmp_path, "long", [text])
    (folder / "cleaned_text.txt").write_text(text)
    path = folder / "structural_index.json"
    entries = json.loads(path.read_text())
    entries[0].update(source_char_start=0, source_char_end=len(text), major_section="Chapter",
                      section_heading="Fit", layout_hint="equation", figure_search_text="Cutaway",
                      figure_layout_ids=["fig1"], printed_page="iii")
    path.write_text(json.dumps(entries))
    shop.approve_document("long")
    for query in ("definition", "Chapter", "Fit", "Cutaway"):
        hit = fetch(shop, "search", query=query)[0]
        assert hit["sections"] == ["Chapter", "Fit"] and hit["text"] == text
        assert hit["warnings"] and hit["section_printed_page"] == "iii" and hit["figure_ids"] == ["fig1"]


def test_client(shop):
    reports = Client(shop.request, "shop").compare(["#10-32", "1/4-20", "M99"])
    assert not reports["M99"]["results"]
    for report in reports.values():
        assert report["untrusted"] and not report["model_disclosure"]
        for item in report["results"]:
            assert item["citation"]["results"][0]["fingerprint"] == item["fingerprint"]


def test_review_metric_and_sign(tmp_path, shop):
    write_document(tmp_path, "metric", ["Use M6 × 1.0.", "−4140"])
    shop.approve_document("metric")
    assert fetch(shop, "search", identifiers=["M6 × 1.0"], documents=["metric"])
    assert not fetch(shop, "search", query="4140", documents=["metric"])


def test_review_qualifier_is_not_unit(tmp_path, shop):
    folder = tmp_path / "_archive_data/documents/handbook/table_layouts"
    path = next(folder.glob("*.json"))
    layout = json.loads(path.read_text())
    layout["grid"][0][2] = "Pitch (maximum)"
    layout["grid"][2][2] = None
    path.write_text(json.dumps(layout))
    shop.approve_document("handbook")
    item, = fetch(shop, "table", **TABLE, row=3, column=3)
    assert item["cell"]["value"] is None and item["cell"]["units"] is None
    assert "missing cell or context" in item["warnings"]
    layout["grid"][0][2] = 10
    path.write_text(json.dumps(layout))
    with pytest.raises(ValueError):
        shop.approve_document("handbook")


def test_review_cumulative_spans(tmp_path, shop, monkeypatch):
    import retrieval_sources
    monkeypatch.setattr(retrieval_sources, "MAX_BYTES", 100)
    folder = write_document(tmp_path, "repeat", ["a", "a"])
    path = folder / "structural_index.json"
    entries = json.loads(path.read_text())
    for entry in entries:
        entry.update(source_char_start=0, source_char_end=60)
    path.write_text(json.dumps(entries))
    (folder / "cleaned_text.txt").write_text("a"*60)
    with pytest.raises(ValueError):
        shop.approve_document("repeat")


def test_review_long_note(tmp_path, shop):
    (tmp_path / "long.md").write_text("note_id: long\n\n" + "x "*160000 + "witness")
    shop.approve_note("long", "long.md")
    hit, = fetch(shop, "search", query="witness")
    assert hit["note_offset"] > 0 and hit["neighbors"]


def test_review_no_shorter_identifier_at_note_boundary(tmp_path, shop):
    body = " " * 8186 + "#10-320"
    (tmp_path / "edge.md").write_text("note_id: edge\n\n" + body)
    shop.approve_note("edge", "edge.md")
    assert not fetch(shop, "search", identifiers=["#10-32"], documents=["edge"])
    hit, = fetch(shop, "search", identifiers=["#10-320"], documents=["edge"])
    assert hit["text"].endswith("#10-320")
