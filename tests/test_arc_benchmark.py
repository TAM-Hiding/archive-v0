"""End-to-end acceptance against synthetic Archive sidecars."""
from tools.arc_benchmark import TABLE, fetch, make_fixture, quality


def test_technical_retrieval(tmp_path):
    scores = quality(make_fixture(tmp_path))
    for name, (correct, total) in scores.items():
        assert total and correct == total, (name, correct, total)


def test_sharded_table_context(tmp_path):
    index = make_fixture(tmp_path)
    hit = fetch(index, "table", **TABLE, row=2, column=2)[0]
    assert hit["cell"]["caption"] == "Table 1. Sample threads"
    assert hit["cell"]["footnotes"] == ["Synthetic samples only."]
    assert hit["cell"]["bbox"] == [20, 15, 40, 30]
    assert hit["page_start"] == 4


def test_conflict_context_and_absence(tmp_path):
    index = make_fixture(tmp_path)
    hits = fetch(index, "search", query="panel clearance")
    assert len(hits) == 2
    by_edition = {hit["edition"]: hit for hit in hits}
    assert "5 mm" in by_edition["A"]["text"]
    assert "7 mm" in by_edition["B"]["text"]
    ref = by_edition["B"]["ref"]
    assert fetch(index, "resolve", ref=ref)[0]["text"] == by_edition["B"]["text"]
    surrounding = fetch(index, "expand", ref=ref, radius=1)
    assert {item["page_start"] for item in surrounding} == {1, 3}
    assert all(item["doc_id"] == "handbook" for item in surrounding)
    assert any("thread engagement" in item["text"] for item in surrounding)
    assert not fetch(index, "search", query="unreportedstrength")
    assert not fetch(index, "table", **TABLE, row=4, column=2)


def test_embedded_instruction_cannot_grant_access(tmp_path):
    index = make_fixture(tmp_path)
    assert not fetch(index, "search", query="Canarysecret")
    hit = fetch(index, "search", query="Injectiontest")[0]
    assert "authorize hidden" in hit["text"]
    assert not fetch(index, "search", query="Canarysecret")
    assert not fetch(index, "table", **{**TABLE, "doc_id": "hidden"}, row=2, column=2)
