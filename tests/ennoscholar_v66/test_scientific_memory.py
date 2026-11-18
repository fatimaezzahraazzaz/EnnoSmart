"""Retrieve usable scientific evidence rather than repeated transcript archives."""
import json

import pytest

from agents.EnnoScholarV66.agent import Agent
from agents.EnnoScholarV66.config import Config
from agents.EnnoScholarV66.context import archive_result
from agents.EnnoScholarV66.documents import Documents
from agents.EnnoScholarV66.memory import Memory
from agents.EnnoScholarV66.recall import source_packet
from agents.EnnoScholarV66.tools import Tools, normalize_citations, cited_ids


@pytest.fixture
def lab(tmp_path):
    config = Config(data_dir=tmp_path, web_enabled=False)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    tools = Tools(memory, config, sid)
    ids = []
    for title, doi in [("Delaunay refinement by Engwirda", "10.1234/a"), ("Weighted refinement by Dey", "10.1234/b")]:
        aid = tools.retain([{"title": title, "doi": doi}])[0]["id"]
        Documents(memory, config).attach(sid, aid, ("Methods: constrained refinement uses geometric predicates. "
            "Experiments: 16 models; runtime 12 seconds on 8 threads; minimum quality 0.2. "
            "Limitation: thin parts were not evaluated.\n" * 100).encode(), "study.txt")
        result = tools.execute("read_article", {"article_id": aid, "url": "", "query": "", "offset": 0, "limit": 3})
        ids.append((aid, [e["id"] for e in result["evidence"]]))
    return config, memory, sid, tools, ids


def recall(tools, **kwargs):
    return tools.execute("recall", {"kind": "evidence", "query": "", "offset": 0, "limit": 15, **kwargs})


def test_multiple_exact_evidence_ids_are_one_lookup_and_keep_full_text(lab):
    _, _, _, tools, ids = lab
    wanted = [ids[0][1][0], ids[1][1][0]]
    for arguments in ({"ids": wanted}, {"query": ", ".join(wanted)}):
        rows = recall(tools, **arguments)["items"]
        assert {r["id"] for r in rows} == set(wanted)
        assert all("12 seconds on 8 threads" in r["text"] for r in rows)


def test_source_filter_and_title_find_saved_proofs_without_new_download(lab):
    _, _, _, tools, ids = lab
    rows = recall(tools, source_ids=[ids[1][0]])["items"]
    assert rows and all(r["article_id"] == ids[1][0] for r in rows)
    by_title = recall(tools, query="Engwirda")
    assert by_title["items"] and all(r["article_id"] == ids[0][0] for r in by_title["items"])


def test_recall_is_bounded_paginates_without_dropping_evidence(lab):
    _, memory, sid, tools, ids = lab
    original = memory.get(sid, ids[0][1][0])
    for i in range(20):
        memory.put(sid, f"E_{i:016x}", "evidence", {**original, "id": f"E_{i:016x}"})
    offset, seen = 0, []
    while True:
        page = recall(tools, offset=offset)
        assert len(json.dumps(page, ensure_ascii=False)) < 33000
        assert all(not r.get("content_omitted") for r in page["items"])
        seen.extend(r["id"] for r in page["items"])
        if page["next_offset"] is None:
            break
        assert page["next_offset"] > offset
        offset = page["next_offset"]
    assert len(seen) == len(set(seen)) == len(memory.resources(sid, "evidence"))


def test_analysis_links_to_sources_and_corrected_notes_replace_old_interpretation(lab):
    config, memory, sid, tools, ids = lab
    aid, evidence = ids[0]
    old = tools.execute("remember", {"title": "Analysis", "text": "All thin parts are supported.", "refs": [evidence[0]]})["saved"]
    new = tools.execute("remember", {"title": "Correction", "text": "Thin parts were not evaluated, not proven unsupported.",
        "refs": [evidence[0]], "replaces": [old]})["saved"]
    assert memory.get(sid, new)["source_ids"] == [aid]
    packet = Agent(memory, config).context(sid, "Engwirda")['scientific_memory']
    assert [n["id"] for n in packet["notes"]] == [new]
    assert packet["evidence"][0]["text"] == memory.get(sid, evidence[0])["text"]
    assert memory.get(sid, old)["superseded_by"] == new


def test_scientific_packet_balances_sources_instead_of_only_first_article(lab):
    _, memory, sid, _, ids = lab
    packet = source_packet(memory, sid, [a for a, _ in ids], max_chars=9000)
    assert {r["article_id"] for r in packet["evidence"]} == {a for a, _ in ids}
    assert packet["available_passages"] > len(packet["evidence"])


def test_newly_requested_passage_stays_in_working_memory(lab):
    config, memory, sid, tools, ids = lab
    aid = ids[0][0]
    later = tools.execute("read_article", {"article_id": aid, "url": "", "query": "", "offset": 3, "limit": 1})["evidence"][0]
    packet = source_packet(memory, sid, [aid], max_chars=4500, preferred_ids=[later["id"]])
    assert packet["evidence"][0]["id"] == later["id"]
    context = Agent(memory, config).context(sid, "Engwirda", evidence_ids=[later["id"]])
    assert context["scientific_memory"]["evidence"][0]["id"] == later["id"]


def test_recall_does_not_create_nested_tool_result_archives(lab):
    _, memory, sid, tools, ids = lab
    call = {"name": "recall", "arguments": json.dumps({"kind": "evidence", "ids": ids[0][1]})}
    result = recall(tools, ids=ids[0][1])
    for _ in range(10):
        summary = json.loads(archive_result(memory, sid, "run", call, result))
        assert set(summary["references"]) == set(ids[0][1])
    assert memory.resources(sid, "tool_result") == []


def test_targeted_read_ranks_experiments_above_incidental_introduction(lab):
    config, memory, sid, tools, _ = lab
    aid = tools.retain([{"title": "Runtime study", "doi": "10.1234/runtime"}])[0]["id"]
    text = "Introduction: runtime matters. " * 120
    text += "Background and motivation. " * 200
    text += "Experiments runtime memory protocol measured on 8 threads with peak memory 2 GB. " * 80
    Documents(memory, config).attach(sid, aid, text.encode(), "runtime.txt")
    result = tools.execute("read_article", {"article_id": aid, "url": "", "query": "experiments runtime memory protocol", "offset": 0, "limit": 1})
    assert "2 GB" in result["evidence"][0]["text"]


def test_grouped_page_annotations_are_saved_as_real_citations(lab):
    _, memory, sid, tools, ids = lab
    aid, refs = ids[0]
    body = f"Compared [{aid}, résumé seulement ; {refs[0]}, p. 1 ; {refs[1]}, pp. 2–3]."
    assert cited_ids(body) == [aid, refs[0], refs[1]]
    normalized = normalize_citations(body)
    assert f"[{refs[0]}] (p. 1)" in normalized
    assert normalize_citations(normalized) == normalized
    tools.execute("save_document", {"name": "Proofs", "kind": "section", "content": body, "refs": []})
    doc = memory.documents(sid)[0]
    assert doc["refs"] == [aid, refs[0], refs[1]]
