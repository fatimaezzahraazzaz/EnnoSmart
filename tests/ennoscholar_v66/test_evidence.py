"""Scientific reading and correction behavior across Web, PDFs and conversation turns."""
import json
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest

from agents.EnnoScholarV66.agent import Agent
from agents.EnnoScholarV66.config import Config
from agents.EnnoScholarV66.documents import Documents
from agents.EnnoScholarV66.evidence import capture_web_sources, register_web_source, unique_web_links
from agents.EnnoScholarV66.memory import Memory, NotFound
from agents.EnnoScholarV66.service import Service
from agents.EnnoScholarV66.tools import Tools, cited_ids


def response(output):
    return {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 40}, "output": output}


def tool_call(name, args, cid="call1"):
    return {"type": "function_call", "id": "fc_" + cid, "call_id": cid,
            "name": name, "arguments": json.dumps(args)}


def answer(text):
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


@pytest.fixture
def setup(tmp_path):
    config = Config(data_dir=tmp_path, web_enabled=False, max_steps=6)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    return config, memory, sid, Tools(memory, config, sid)


def test_web_discovery_and_citation_are_persistent_but_not_claimed_as_read(setup):
    _, memory, sid, _ = setup
    url = "https://example.org/manual?section=quality"
    output = [{"type": "web_search_call", "action": {"sources": [
        {"url": url + "&utm_source=openai"}, {"url": url}]}},
        {"type": "message", "content": [{"type": "output_text", "text": "A citation", "annotations": [
            {"type": "url_citation", "url": url + "#quality", "title": "Official manual"}]}]}]
    saved = capture_web_sources(memory, sid, output)
    assert len(saved) == 1 and saved[0]["id"].startswith("W_")
    assert saved[0]["title"] == "Official manual"
    assert saved[0]["access"] == "cited"
    assert memory.resources(sid, "evidence") == []
    assert memory.resources(sid, "document") == []
    assert len(unique_web_links([*saved, {"url": url + "&utm_medium=test"}])) == 1
    assert len(Memory(memory.path.parent).resources(sid, "web_source")) == 1


def test_web_manual_has_real_passages_is_reused_and_exports_separately(setup, monkeypatch):
    config, memory, sid, tools = setup
    calls = []
    html = ("<html><head><title>Official quality manual</title></head><body><main>"
            "<h1>Quality manual</h1><h2>Methods</h2><p>" + "Calibration uses a reference. " * 160
            + "</p><h2>Limitations</h2><p>Not evaluated on unseen devices.</p></main></body></html>").encode()

    def fetch(url, limit, check, **kwargs):
        calls.append(url)
        return html, url, "text/html"
    monkeypatch.setattr("agents.EnnoScholarV66.documents.download", fetch)
    url = "https://example.org/manual"
    first = tools.execute("read_web_source", {"url": url, "query": "", "offset": 0, "limit": 1})
    second = tools.execute("read_web_source", {"url": url + "?utm_source=test", "query": "", "offset": 0, "limit": 1, "only_unread": True})
    assert len(calls) == 1
    assert first["source_id"].startswith("W_") and first["article_id"] == ""
    assert first["evidence"][0]["source_type"] == "web"
    assert first["evidence"][0]["article_id"] == ""
    assert second["evidence"][0]["id"] != first["evidence"][0]["id"]
    assert second["reading"]["all_extracted_text_consulted"] is True
    assert "Limitations" in first["reading"]["headings"]
    assert memory.resources(sid, "article") == []
    eid = first["evidence"][0]["id"]
    tools.execute("save_document", {"name": "Manual contribution", "kind": "section", "content": f"Manual evidence [{eid}].", "refs": []})
    service = Service(config)
    try:
        exported = service.export(1, sid)
        assert "https://example.org/manual" in exported and first["source_id"] in exported
        snapshot = service.read(1, sid)
        assert snapshot["document_sources"][eid]["source_type"] == "web"
        assert snapshot["reading_manifest"][0]["consulted_passages"] == 2
    finally:
        service.close()


def test_reading_can_target_late_pdf_pages_without_claiming_complete_analysis(setup):
    config, memory, sid, tools = setup
    aid = tools.retain([{"title": "Three-page study", "doi": "10.1234/coverage", "url": "https://example.org/paper"}])[0]["id"]
    with pymupdf.open() as pdf:
        for text in ["Abstract and introduction. We study calibration.",
                     "Methods. A fixed reference is used and the calibration is repeated.",
                     "Experiments and conclusion. Error decreases from twelve to eight under one protocol."]:
            page = pdf.new_page()
            page.insert_text((60, 80), (text + "\n") * 4)
        data = pdf.tobytes()
    reader = Documents(memory, config)
    reader.attach(sid, aid, data, "paper.pdf", "https://example.org/paper.pdf")
    first = tools.execute("read_article", {"article_id": aid, "url": "", "query": "", "offset": 0, "limit": 1})
    assert first["reading"]["consulted_pages"] == [1]
    assert first["reading"]["all_extracted_text_consulted"] is False
    assert first["reading"]["page_index"][2]["page"] == 3
    later = tools.execute("read_article", {"article_id": aid, "url": "", "query": "", "offset": 0, "limit": 2,
                                            "page_start": 3, "page_end": 3, "only_unread": True})
    assert later["evidence"][0]["page"] == 3
    assert "Error decreases" in later["evidence"][0]["text"]
    assert later["reading"]["consulted_pages"] == [1, 3]
    assert later["reading"]["all_extracted_text_consulted"] is False
    assert reader.read(sid, aid, only_unread=True)["evidence"][0]["page"] == 2
    assert reader.manifest(sid)[0]["all_extracted_text_consulted"] is True


def test_explicit_document_url_reuses_the_same_saved_version(setup, monkeypatch):
    config, memory, sid, tools = setup
    aid = tools.retain([{"title": "Cached paper", "doi": "10.1234/cache"}])[0]["id"]
    reader = Documents(memory, config)
    reader.attach(sid, aid, ("A documented calibration method and its limitation. " * 10).encode(),
                  "paper.txt", "https://example.org/paper?utm_source=old")
    monkeypatch.setattr("agents.EnnoScholarV66.documents.download", lambda *a: pytest.fail("Unexpected re-download"))
    one = reader.read(sid, aid, url="https://example.org/paper")
    two = reader.read(sid, aid, url="https://example.org/paper?utm_source=new")
    assert one["evidence"][0]["id"] == two["evidence"][0]["id"]
    assert two["reading"]["consulted_passages"] == 1


def test_correction_replaces_active_notes_but_history_is_preserved(setup):
    config, memory, sid, tools = setup
    old = tools.execute("remember", {"title": "Initial", "text": "The method always terminates.", "refs": []})["saved"]
    new = tools.execute("remember", {"title": "Correction", "text": "Termination is conditional; the hypotheses remain to verify.", "refs": [], "replaces": [old]})["saved"]
    assert [n["id"] for n in memory.resources(sid, "note")] == [new]
    assert memory.get(sid, old)["superseded_by"] == new
    context = Agent(memory, config).context(sid)
    assert old not in [n["id"] for n in context["notes"]]
    active = tools.execute("recall", {"kind": "notes", "query": "", "offset": 0, "limit": 15})
    history = tools.execute("recall", {"kind": "notes", "query": "", "offset": 0, "limit": 15, "include_superseded": True})
    assert len(active["items"]) == 1 and len(history["items"]) == 2
    assert Memory(config.data_dir).get(sid, old)["text"] == "The method always terminates."


def test_invalid_cross_session_replacement_has_no_partial_effect(setup):
    _, memory, sid, tools = setup
    other = memory.create(2)["id"]
    memory.put(other, "N_private", "note", {"title": "Private", "text": "Private note", "refs": []})
    before = memory.resources(sid, "note")
    with pytest.raises(NotFound):
        tools.execute("remember", {"title": "Bad replacement", "text": "New text", "refs": [], "replaces": ["N_private"]})
    assert memory.resources(sid, "note") == before
    assert not memory.get(other, "N_private").get("superseded_by")


def test_web_proofs_and_reading_history_survive_the_next_model_turn(setup, monkeypatch):
    config, memory, sid, _ = setup
    url = "https://example.org/manual"
    monkeypatch.setattr("agents.EnnoScholarV66.documents.download", lambda u, *args, **kwargs:
                        (("<html><main><h1>Calibration manual</h1><p>" + "Only calibrated devices are covered. " * 10 + "</p></main></html>").encode(), u, "text/html"))
    requests = []
    evidence_id = None

    def respond(**payload):
        nonlocal evidence_id
        requests.append(payload)
        if len(requests) == 1:
            return response([{"type": "web_search_call", "action": {"sources": [{"url": url}, {"url": url + "?utm_source=test"}]}},
                             tool_call("read_web_source", {"url": url, "query": "", "offset": 0, "limit": 2})])
        if len(requests) == 2:
            outputs = [i for i in payload["input"] if i.get("type") == "function_call_output"]
            result = json.loads(outputs[-1]["output"])
            evidence_id = result["evidence"][0]["id"]
            return response([answer(f"The manual restricts the method to calibrated devices [{evidence_id}].")])
        context = json.loads(payload["input"][0]["content"].split(" : ", 1)[1])
        assert context["web_sources"][0]["url"] == url
        assert context["readings"][0]["consulted_passages"] == 1
        return response([answer(f"The previously saved passage establishes this restriction [{evidence_id}].")])

    client = SimpleNamespace(responses=SimpleNamespace(create=respond))
    agent = Agent(memory, config, client=client)
    first = memory.start_run(sid, "Explain this official Web source", config.model, 660)
    result = agent.run(sid, first["id"], {})
    assert result["status"] == "completed"
    assert len(result["web_sources"]) == 1
    assert result["references"][0]["source_type"] == "web"
    second = memory.start_run(sid, "Reuse the proof without searching again", config.model, 660)
    assert agent.run(sid, second["id"], {})["status"] == "completed"
    assert len(requests) == 3
    assert all(p["model"] == config.model for p in requests)


def test_web_source_ids_can_be_cited_but_do_not_fabricate_passages(setup):
    _, memory, sid, tools = setup
    wid = register_web_source(memory, sid, "https://example.org/manual")["id"]
    assert cited_ids(f"Notice [{wid}].") == [wid]
    tools.execute("remember", {"title": "Candidate", "text": f"Source to consult [{wid}].", "refs": []})
    assert memory.resources(sid, "evidence") == []
