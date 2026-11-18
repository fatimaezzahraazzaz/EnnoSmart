"""Behavioral tests with fake providers; no API key or billable calls required."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace

import httpx
import pytest

from agents.EnnoScholarV66.agent import Agent
from agents.EnnoScholarV66.budget import Budget, BudgetExceeded
from agents.EnnoScholarV66.config import Config
from agents.EnnoScholarV66.documents import Documents, download
from agents.EnnoScholarV66.memory import Busy, Memory, NotFound
from agents.EnnoScholarV66.service import Service
from agents.EnnoScholarV66.sources import Sources, article_id
from agents.EnnoScholarV66.tools import Tools, definitions, normalize_citations, cited_ids


PAPER = {"title": "A method with a documented limitation", "doi": "10.1234/test", "year": 2020,
         "authors": ["A. Author"], "abstract": "An actual provider abstract.",
         "url": "https://example.org/paper", "pdf_urls": [], "provider": "test"}
TEXT = ("Method: calibration uses a fixed reference. Experiments use two datasets. "
        "Results: error decreases from 12 to 8 under the same protocol. "
        "Limitation: performance for unseen instruments is not evaluated.\n") * 4


class Provider:
    def search(self, *args):
        return [PAPER], [{"provider": "other", "status": 429}]


def result(output, status="completed"):
    return {"output": output, "status": status, "usage": {
        "input_tokens": 100, "output_tokens": 60, "input_tokens_details": {"cached_tokens": 20}}}


def call(name, arguments, cid="call_1"):
    return {"type": "function_call", "name": name, "arguments": json.dumps(arguments), "call_id": cid, "id": "fc_" + cid}


def message(text):
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


@pytest.fixture
def config(tmp_path):
    return Config(data_dir=tmp_path, web_enabled=False, max_steps=8)


def test_free_conversation_research_read_compare_write_and_resume(config):
    memory = Memory(config.data_dir)
    session = memory.create(7, context={"topic": "instrument calibration"})
    sid = session["id"]
    aid = article_id(PAPER)
    memory.put(sid, aid, "article", PAPER)
    Documents(memory, config).attach(sid, aid, TEXT.encode(), "paper.txt")
    requests = []

    def respond(**payload):
        requests.append(payload)
        step = len(requests)
        if step == 1:
            return result([call("search_papers", {"query": "calibration", "providers": ["crossref"], "limit": 3, "offset": 0})])
        if step == 2:
            return result([call("read_article", {"article_id": aid, "url": "", "query": "", "offset": 0, "limit": 2}, "read")])
        if step == 3:
            read_output = json.loads(payload["input"][-1]["output"])
            eid = read_output["evidence"][0]["id"]
            body = f"Le protocole repose sur une référence fixe [{eid}]."
            return result([
                call("remember", {"title": "Analyse", "text": body, "refs": [eid]}, "note"),
                call("save_document", {"name": "Plan CIR", "kind": "outline", "content": "1. Méthodes\n2. Limites", "refs": [aid]}, "outline"),
                call("save_document", {"name": "Méthodes", "kind": "section", "content": body, "refs": [eid]}, "section"),
            ])
        if step == 4:
            return result([message(f"L'article [{aid}] utilise une référence fixe. Les instruments non vus restent à examiner.")])
        assert "Analyse" in payload["input"][0]["content"]
        assert "Méthodes" in payload["input"][0]["content"]
        return result([message("Pour ton état de l'art, place cette méthode dans la section de calibration.")])

    client = SimpleNamespace(responses=SimpleNamespace(create=respond))
    agent = Agent(memory, config, client, Provider())
    run = memory.start_run(sid, "Analyse puis rédige une section CIR", config.model, 660)
    finished = agent.run(sid, run["id"], session["context"])
    assert finished["status"] == "completed"
    assert finished["writing_updated"] is True
    assert finished["references"][0]["id"] == aid
    assert len(memory.documents(sid)) == 2
    assert memory.resources(sid, "note")
    assert all(p["model"] == "gpt-6.1-sol" and p["store"] is False for p in requests)
    outputs = [i["call_id"] for i in requests[3]["input"] if i.get("type") == "function_call_output"]
    assert set(outputs) >= {"call_1", "read", "note", "outline", "section"}
    again = memory.start_run(sid, "Comment utiliser cet article dans mon état de l'art ?", config.model, 660)
    followup = agent.run(sid, again["id"], session["context"])
    assert followup["status"] == "completed"
    assert followup["writing_updated"] is False
    assert memory.messages(sid)[-1]["extra"]["writing_updated"] is False
    restarted = Memory(config.data_dir)
    assert len(restarted.messages(sid)) == 4
    assert restarted.documents(sid)[1]["body"].startswith("Le protocole")


def test_unknown_citation_is_flagged_instead_of_published_as_valid(config):
    memory = Memory(config.data_dir)
    sid = memory.create(1)["id"]
    client = SimpleNamespace(responses=SimpleNamespace(create=lambda **_: result([message("Résultat [A_0000000000000000].")])) )
    run = memory.start_run(sid, "Explique", config.model, 660)
    final = Agent(memory, config, client).run(sid, run["id"], {})
    assert final["status"] == "partial"
    assert "référence non vérifiée" in final["answer"]
    assert final["references"] == []


def test_budget_blocks_before_billable_request_and_counts_cached_tokens(config):
    tiny = config.model_copy(update={"max_turn_usd": 0.000001})
    budget = Budget(tiny, 1)
    with pytest.raises(BudgetExceeded):
        budget.reserve({"input": "hello"}, web=False)
    budget = Budget(config, 1)
    budget.record({"input_tokens": 1000, "output_tokens": 100,
                   "input_tokens_details": {"cached_tokens": 500}}, 2)
    assert budget.usage["estimated_cost_usd"] == pytest.approx(.02205)
    assert budget.usage["cached_tokens"] == 500


def test_run_budget_stops_loop_and_keeps_messages(config):
    config = config.model_copy(update={"max_turn_usd": .000001})
    memory = Memory(config.data_dir)
    sid = memory.create(1)["id"]
    client = SimpleNamespace(responses=SimpleNamespace(create=lambda **_: pytest.fail("Unexpected billable call")))
    run = memory.start_run(sid, "Explique", config.model, 660)
    final = Agent(memory, config, client).run(sid, run["id"], {})
    assert final["status"] == "partial"
    assert final["usage"]["estimated_cost_usd"] == 0
    assert len(memory.messages(sid)) == 2


def test_sources_continue_after_independent_provider_failure():
    def transport(request):
        if request.url.host == "api.openalex.org":
            return httpx.Response(429, json={"error": "rate limit"})
        return httpx.Response(200, json={"message": {"items": [{"DOI": "10.1234/test", "title": ["Paper"], "URL": "https://doi.org/10.1234/test"}]}})
    rows, errors = Sources(httpx.MockTransport(transport)).search("query", ["openalex", "crossref"], 3)
    assert rows[0]["title"] == "Paper"
    assert errors == [{"provider": "openalex", "status": 429, "error": "HTTPStatusError"}]


def test_private_documents_notes_and_runs_are_owner_scoped(config):
    service = Service(config)
    try:
        session = service.create(1)
        sid = session["id"]
        with pytest.raises(NotFound):
            service.upload(2, sid, TEXT.encode(), "private.txt")
        service.upload(1, sid, TEXT.encode(), "private.txt")
        with pytest.raises(NotFound):
            service.read(2, sid)
        run = service.memory.start_run(sid, "Question", config.model, 660)
        with pytest.raises(NotFound):
            service.run(2, run["id"])
        with pytest.raises(NotFound):
            service.cancel(2, run["id"])
        with pytest.raises(Busy):
            service.memory.start_run(sid, "Concurrent question", config.model, 660)
        assert len(service.memory.messages(sid)) == 2  # upload + first question only
    finally:
        service.close()


def test_revision_preserves_old_section_and_export_uses_latest(config):
    service = Service(config)
    try:
        sid = service.create(1)["id"]
        tools = Tools(service.memory, config, sid)
        aid = tools.retain([PAPER])[0]["id"]
        for text in ["Ancien texte", "Texte révisé"]:
            tools.execute("save_document", {"name": "Méthodes", "kind": "section", "content": text, "refs": [aid]})
        assert len(service.memory.documents(sid)) == 2
        assert tools.execute("read_document", {"name": "Méthodes"})["body"] == "Texte révisé"
        exported = service.export(1, sid)
        assert "Texte révisé" in exported and "Ancien texte" not in exported
        assert PAPER["title"] in exported
        other = service.create(2)["id"]
        with pytest.raises(NotFound):
            Tools(service.memory, config, other).execute("remember", {"title": "Private ref", "text": "x", "refs": [aid]})
    finally:
        service.close()


@pytest.mark.parametrize("url", ["http://127.0.0.1/private", "http://169.254.169.254/", "file:///secret", "https://user:pass@example.org/", "http://[::1]/"])
def test_reading_rejects_private_or_non_http_locations(url):
    with pytest.raises(ValueError):
        download(url, 10000)


def test_all_tool_contracts_are_strict_and_independent():
    for tool in definitions():
        schema = tool["parameters"]
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])
    package = Path(__file__).parents[2] / "agents" / "EnnoScholarV66"
    for file in package.glob("*.py"):
        source = file.read_text(encoding="utf-8")
        assert "agents.EnnoScholarV4" not in source
        assert "agents.EnnoScholarV2" not in source


def test_no_silent_model_or_price_substitution(monkeypatch):
    monkeypatch.setenv("ENNOSCHOLAR_V66_MODEL", "another-model")
    for name in ("INPUT_PER_MILLION", "CACHED_PER_MILLION", "OUTPUT_PER_MILLION"):
        monkeypatch.delenv("ENNOSCHOLAR_V66_" + name, raising=False)
    with pytest.raises(ValueError, match="tarifs"):
        Config.from_env()


def test_grouped_citations_are_saved_and_validated_individually(config):
    memory = Memory(config.data_dir)
    sid = memory.create(1)["id"]
    tools = Tools(memory, config, sid)
    first = tools.retain([PAPER])[0]["id"]
    other = tools.retain([{**PAPER, "doi": "10.1234/second", "title": "Another method"}])[0]["id"]
    text = f"Comparaison [{first} ; {other}]."
    assert cited_ids(text) == [first, other]
    saved = tools.execute("save_document", {"name": "Comparaison", "kind": "section", "content": text, "refs": []})
    doc = memory.documents(sid)[0]
    assert doc["refs"] == [first, other]
    assert doc["body"] == f"Comparaison [{first}] [{other}]."
    with pytest.raises(NotFound):
        tools.execute("remember", {"title": "Missing", "text": f"[{first}; A_0000000000000000]", "refs": []})
    with pytest.raises(ValueError):
        tools.execute("remember", {"title": "Malformed", "text": "[A_unknown]", "refs": []})


def test_same_file_bound_to_two_articles_preserves_evidence_identity(config):
    memory = Memory(config.data_dir)
    sid = memory.create(1)["id"]
    tools = Tools(memory, config, sid)
    a = tools.retain([PAPER])[0]["id"]
    b = tools.retain([{**PAPER, "doi": "10.1234/other", "title": "Other identity"}])[0]["id"]
    documents = Documents(memory, config)
    first_doc = documents.attach(sid, a, TEXT.encode(), "a.txt")
    first_evidence = documents.read(sid, a)["evidence"][0]
    second_doc = documents.attach(sid, b, TEXT.encode(), "b.txt")
    second_evidence = documents.read(sid, b)["evidence"][0]
    assert first_doc != second_doc
    assert first_evidence["id"] != second_evidence["id"]
    assert memory.get(sid, first_evidence["id"])["article_id"] == a


def test_cancel_during_model_call_keeps_usage_without_running_more_tools(config):
    memory = Memory(config.data_dir)
    sid = memory.create(1)["id"]
    run = memory.start_run(sid, "Analyse", config.model, 660)
    def respond(**_):
        memory.cancel(run["id"])
        return result([call("search_papers", {"query": "test", "providers": ["crossref"], "limit": 1, "offset": 0})])
    client = SimpleNamespace(responses=SimpleNamespace(create=respond))
    final = Agent(memory, config, client).run(sid, run["id"], {})
    assert final["status"] == "cancelled"
    assert final["usage"]["input_tokens"] == 100
    assert memory.resources(sid, "article") == []


def test_stale_run_is_recoverable_after_server_interruption(config):
    service = Service(config)
    try:
        sid = service.create(1)["id"]
        run = service.memory.start_run(sid, "Analyse", config.model, 660)
        with service.memory.connect() as db:
            db.execute("UPDATE runs SET status='running',updated=0 WHERE id=?", (run["id"],))
        snapshot = service.read(1, sid)
        assert snapshot["active_run"] is None
        assert snapshot["messages"][-1]["extra"]["status"] == "interrupted"
        assert service.run(1, run["id"])["status"] == "interrupted"
        assert len(service.read(1, sid)["messages"]) == 2
        next_run = service.memory.start_run(sid, "Reprends", config.model, 660)
        assert next_run["status"] == "queued"
    finally:
        service.close()


def test_eight_consultants_share_two_workers_and_live_queue_survives_stale_timeout(config):
    service = Service(config)
    gate, release = Barrier(8), Event()
    sessions = [(owner, service.create(owner)["id"]) for owner in range(1, 10)]

    def run_job(sid, rid, context):
        service.memory.update_run(rid, status="running")
        assert release.wait(10)
        service.memory.update_run(rid, status="completed")

    def submit(pair):
        gate.wait(timeout=5)
        return service.start(*pair, "Question")["id"]

    service.agent.run = run_job
    try:
        with ThreadPoolExecutor(max_workers=8) as consultants:
            ids = list(consultants.map(submit, sessions[:8]))
        deadline = time.monotonic() + 3
        while True:
            runs = [service.memory.run(rid) for rid in ids]
            if sum(run["status"] == "running" for run in runs) == 2 or time.monotonic() >= deadline:
                break
            time.sleep(.01)
        assert [r["status"] for r in runs].count("running") == 2
        assert [r["status"] for r in runs].count("queued") == 6
        with pytest.raises(Busy, match="file d’attente"):
            service.start(*sessions[8], "Question en trop")
        index = next(i for i, run in enumerate(runs) if run["status"] == "queued")
        owner, sid = sessions[index]
        with service.memory.connect() as db:
            db.execute("UPDATE runs SET updated=0 WHERE id=?", (ids[index],))
        assert service.run(owner, ids[index])["status"] == "queued"
        assert service.read(owner, sid)["active_run"]["status"] == "queued"
    finally:
        release.set()
        service.close()
    assert all(service.memory.run(rid)["status"] == "completed" for rid in ids)
