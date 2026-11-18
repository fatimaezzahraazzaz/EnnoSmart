"""Diag profiles use the same agent, retain provenance and enforce project access."""
import copy
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from agents.EnnoScholarV66.config import Config
from agents.EnnoScholarV66.memory import Memory, NotFound
from agents.EnnoScholarV66.project import import_profile
from agents.EnnoScholarV66.service import Service
from agents.EnnoScholarV66.tools import Tools

sys.path.insert(0, str(Path(__file__).parents[2] / "backend_api"))
from db.database import Base
from db.models import User, Project, DiagnosticRun, Verrou, ProjectAccessRequest
from routers import scholar_v66 as routes


def profile():
    proof = {"evidence_id": "project_result_1", "document_id": 10, "document_name": "Rapport essais interne",
        "quote": "Sur 100 pièces, erreur 8.0 avec la méthode X, 4 threads et tolérance 0.01.", "page": 7,
        "quote_verified": True}
    return {"project": {"id": 1, "name": "Maillage fixture", "organisme": "Test", "year": "2025"},
        "diagnostic": {"id": 5, "status": "completed", "completed_at": "2026-11-04T10:00:00"},
        "synthesis": {"project_summary": "Étude de maillage.", "main_objective": "Préserver les détails.",
            "methods_summary": "Méthode X avec 4 threads.", "results_summary": "Erreur 8.0 sur 100 pièces.",
            "methods": [{"text": "Méthode X", "evidence_ids": [proof["evidence_id"]], "source_role": "project"}],
            "demarches": [{"text": "Comparer X et le témoin à tolérance identique.", "evidence_ids": [proof["evidence_id"]]}],
            "results": [{"text": "Erreur 8.0", "evidence_ids": [proof["evidence_id"]], "source_role": "project"}]},
        "locks": [{"id": 1, "title": "Fidélité et coût", "consultant_status": "garde"}],
        "extractions": [{"kind": "result", "statement": "Erreur 8.0", "evidence": proof, "metadata": {"source_role": "project"}}],
        "entities": [], "lock_families": {}, "approach": {}}


@pytest.fixture
def api(tmp_path, monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    db.add_all([User(id=i, full_name=f"User {i}", email=f"u{i}@example.invalid", hashed_password="test", role="consultant") for i in (1, 2)])
    project = Project(id=1, consultant_id=1, organisme="Test", project_name="Maillage fixture", year="2025")
    payload = profile()
    run = DiagnosticRun(id=5, project_id=1, status="completed_ennodiagnostic_v2", completed_at=datetime(2026, 11, 4, 10),
        raw_result_json={"diagnostic_snapshot": {"project_synthesis": payload["synthesis"], "extractions": payload["extractions"]}})
    db.add_all([project, run, Verrou(diagnostic_run_id=5, title="Fidélité et coût", consultant_status="garde"),
        Verrou(diagnostic_run_id=5, title="Écart rejeté", consultant_status="rejete")]); db.commit()
    requests = []
    def respond(**payload):
        requests.append(payload)
        return {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 50}, "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "Comparons les méthodes, les conditions et les preuves sans présupposer le gap."}]}]}
    service = Service(Config(data_dir=tmp_path / "scholar", web_enabled=False),
        client=SimpleNamespace(responses=SimpleNamespace(create=respond)))
    monkeypatch.setattr(routes, "get_service", lambda: service)
    app = FastAPI(); app.include_router(routes.router)
    app.dependency_overrides[routes.get_db] = lambda: db
    current = {"id": 1}
    app.dependency_overrides[routes.get_current_user] = lambda: SimpleNamespace(id=current["id"], role="consultant")
    try:
        with TestClient(app) as client:
            yield client, db, service, current, requests
    finally:
        service.close(); db.close(); engine.dispose()


def test_automatic_profile_kept_locks_and_idempotent_open(api):
    client, db, service, user, _ = api
    choices = client.get("/scholar-v66/projects").json()
    assert len(choices) == 1 and choices[0]["ready"]
    first = client.post("/scholar-v66/projects/1/sessions").json()
    assert first["context"]["mode"] == "diag"
    assert first["context"]["project_summary"]["results_summary"] == "Erreur 8.0 sur 100 pièces."
    assert [l["title"] for l in first["context"]["locks"]] == ["Fidélité et coût"]
    assert client.post("/scholar-v66/projects/1/sessions").json()["id"] == first["id"]
    assert client.post("/scholar-v66/projects/1/sessions", json={"fresh": True}).json()["id"] != first["id"]
    assert client.post("/scholar-v66/sessions", json={"context": {"mode": "diag", "project": {"id": 999}}}).status_code == 422


def test_project_quotes_remapped_persisted_and_never_become_article_notices(api):
    client, db, service, user, _ = api
    sid = client.post("/scholar-v66/projects/1/sessions").json()["id"]
    tools = Tools(service.memory, service.config, sid)
    rows = tools.execute("recall", {"kind": "project", "query": "results", "offset": 0, "limit": 15})["items"]
    points = json.loads("".join(r["text"] for r in sorted(rows, key=lambda r: r["start"])))
    eid = points[0]["evidence_ids"][0]
    quote = service.memory.get(sid, eid)
    assert eid.startswith("E_") and quote["page"] == 7 and "100 pièces" in quote["text"]
    assert quote["source_type"] == "project" and quote["source_role"] == "project" and quote["quote_verified"]
    assert not service.memory.resources(sid, "article")
    assert Memory(service.config.data_dir).get(sid, eid) == quote
    tools.execute("save_document", {"name": "Comparaison", "kind": "section", "content": f"Le rapport interne déclare une erreur de 8.0 [{eid}]. La comparaison aux articles reste à établir.", "refs": []})
    assert "Rapport essais interne" in service.export(1, sid)


def test_foreign_and_revoked_project_access_cannot_leak_context_or_run(api):
    client, db, service, user, _ = api
    user["id"] = 2
    assert client.get("/scholar-v66/projects").json() == []
    assert client.post("/scholar-v66/projects/1/sessions").status_code == 403
    share = ProjectAccessRequest(project_id=1, requester_id=2, owner_id=1, status="accepted")
    db.add(share); db.commit()
    sid = client.post("/scholar-v66/projects/1/sessions").json()["id"]
    run = service.memory.start_run(sid, "Private", service.config.model, 660)
    service.memory.update_run(run["id"], status="partial")
    share.status = "refused"; db.commit()
    assert client.get("/scholar-v66/sessions").json() == []
    for url in (f"/scholar-v66/sessions/{sid}", f"/scholar-v66/runs/{run['id']}", f"/scholar-v66/sessions/{sid}/export"):
        assert client.get(url).status_code == 403
    assert client.post(f"/scholar-v66/sessions/{sid}/messages", json={"message": "private"}).status_code == 403
    user["id"] = 1
    assert client.get(f"/scholar-v66/sessions/{sid}").status_code == 404


def test_new_diagnostic_creates_new_snapshot_without_rewriting_old_chat(api):
    client, db, service, user, _ = api
    old = client.post("/scholar-v66/projects/1/sessions").json()
    article = Tools(service.memory, service.config, old["id"]).retain([{"title": "Article fixture déjà trouvé", "doi": "10.1234/cached"}])[0]
    service.memory.save_document(old["id"], "Plan", "outline", "Saved plan", [])
    latest = DiagnosticRun(project_id=1, status="running", created_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=1))
    db.add(latest); db.commit()
    assert client.post("/scholar-v66/projects/1/sessions").status_code == 409
    latest.status = "completed"; latest.raw_result_json = {"project_synthesis": {"project_summary": "Nouvelle synthèse", "results_summary": "Erreur 7.0"}}
    db.commit()
    new = client.post("/scholar-v66/projects/1/sessions").json()
    assert new["id"] != old["id"] and new["context"]["diagnostic"]["id"] == latest.id
    assert service.memory.owned(1, old["id"])["context"] == old["context"]
    assert service.memory.documents(old["id"])[0]["body"] == "Saved plan"
    assert service.memory.get(new["id"], article["id"])["title"] == article["title"]
    assert not service.memory.resources(new["id"], "evidence")  # Old project quotes do not migrate.


def test_diag_and_express_use_identical_agent_tools_for_free_questions(api):
    client, db, service, user, requests = api
    diag = client.post("/scholar-v66/projects/1/sessions").json()["id"]
    express = client.post("/scholar-v66/sessions", json={}).json()["id"]
    for sid, question in [(diag, "Explique cet article et compare ses méthodes à mon projet"),
                          (express, "Explique cet article et compare ses méthodes")]:
        response = client.post(f"/scholar-v66/sessions/{sid}/messages", json={"message": question})
        assert response.status_code == 202
        rid = response.json()["id"]
        for _ in range(100):
            run = service.memory.run(rid)
            if run["status"] not in {"running", "queued"}: break
            time.sleep(.02)
        assert run["status"] == "completed"
    assert {t["name"] for t in requests[0]["tools"]} == {t["name"] for t in requests[1]["tools"]}
    assert "Erreur 8.0" in requests[0]["input"][0]["content"]
    assert "Erreur 8.0" not in requests[1]["input"][0]["content"]


def test_large_method_result_lists_remain_exact_and_retrievable(tmp_path):
    memory = Memory(tmp_path); data = profile()
    data["synthesis"]["results"] = [{"text": f"Result {i}: " + "mesure précise " * 200} for i in range(50)]
    saved = import_profile(memory, 1, data)
    assert len(json.dumps(saved["context"])) < 30000
    tools = Tools(memory, Config(data_dir=tmp_path), saved["id"])
    rows, offset = [], 0
    while True:
        page = tools.execute("recall", {"kind": "project", "project_field": "results", "query": "", "offset": offset, "limit": 15})
        rows.extend(page["items"])
        if page["next_offset"] is None: break
        offset = page["next_offset"]
    recovered = json.loads("".join(r["text"] for r in sorted(rows, key=lambda r: r["start"])))
    assert recovered == data["synthesis"]["results"]


def test_project_results_are_kept_when_literature_fills_the_working_window(tmp_path):
    from agents.EnnoScholarV66.context import fit_context, visible_texts
    from agents.EnnoScholarV66.recall import project_packet

    data = profile()
    data["synthesis"]["results"] = [{"text": "Unquoted result preserved in the exact results chapter."}]
    for i in range(7):
        item = copy.deepcopy(data["extractions"][0])
        item["evidence"].update(evidence_id=f"result_{i}", quote=f"Metric {i}: 53/80 versus 74/80." if i == 6 else f"Metric {i}: {i * 10} ms.")
        data["extractions"].append(item)
    memory = Memory(tmp_path)
    session = import_profile(memory, 1, data)
    packet = project_packet(memory, session["id"], "Périmètre et méthode")
    recent = {"id": "E_abcdef1234567890", "text": "Literature experiment under a different protocol. " * 4500}
    request = {"instructions": "Draft from the exact evidence", "input": [
        {"role": "developer", "content": ""},
        {"role": "user", "content": "Rédige l’état de l’art"},
        {"type": "function_call_output", "call_id": "long", "output": json.dumps(recent)}]}
    fitted, _ = fit_context(request, 12000, {}, memory={"initial_context": session["context"], "project_data": packet})
    texts = visible_texts(fitted)
    assert all(row["text"] == texts[row["id"]] for row in packet["quotes"])
    assert any("53/80 versus 74/80" in value for value in texts.values())
    assert any("Unquoted result preserved" in value for value in texts.values())


def test_literature_role_and_ambiguous_project_citations_remain_explicit(tmp_path):
    memory = Memory(tmp_path); data = profile()
    data["extractions"][0]["metadata"]["source_role"] = "literature"
    conflicting = copy.deepcopy(data["extractions"][0]); conflicting["evidence"]["quote"] = "Different text under the same original ID."
    data["extractions"].append(conflicting)
    saved = import_profile(memory, 1, data)
    assert saved["context"]["ambiguous_evidence_count"] == 1
    quotes = memory.resources(saved["id"], "evidence")
    assert len(quotes) == 2 and all(q["source_role"] == "mixed_or_unknown" for q in quotes)
    other = memory.create(2)["id"]
    with pytest.raises(NotFound): memory.get(other, quotes[0]["id"])


def test_project_summary_does_not_crowd_out_active_writing_state(tmp_path):
    from agents.EnnoScholarV66.context import pack_memory
    memory = Memory(tmp_path); data = profile()
    data["synthesis"]["results_summary"] = "Long measured description. " * 100
    saved = import_profile(memory, 1, data)
    context = copy.deepcopy(saved["context"])
    packed = pack_memory({"initial_context": context, "writing": {"run_id": "current", "pending": ["Cost"],
        "active_section": {"name": "Cost", "source_ids": []}, "sections": [{"name": "Cost", "saved": False}]}}, 2200)
    assert packed["writing"]["active_section"]["name"] == "Cost"
    assert packed["initial_context"]["mode"] == "diag" and packed["initial_context"]["summary_preview_only"]
    assert context == saved["context"]


def test_empty_completed_diagnostic_cannot_masquerade_as_loaded_project_context(api):
    client, db, service, user, _ = api
    db.query(Verrou).filter(Verrou.diagnostic_run_id == 5).delete()
    run = db.get(DiagnosticRun, 5)
    run.raw_result_json = {"diagnostic_snapshot": {"project_synthesis": {"needs_review": True, "generation_error": "missing", "methods": [], "results": []}}}
    db.commit()
    assert client.post("/scholar-v66/projects/1/sessions").status_code == 422
    assert not service.memory.sessions(1)
    assert client.post("/scholar-v66/sessions", json={}).status_code == 201


def test_diag_profile_comparison_and_cited_writing_use_project_and_paper_proofs(tmp_path):
    memory = Memory(tmp_path); config = Config(data_dir=tmp_path, web_enabled=False)
    saved = import_profile(memory, 1, profile()); sid = saved["id"]
    tools = Tools(memory, config, sid)
    project_eid = memory.resources(sid, "evidence")[0]["id"]
    aid = tools.retain([{"title": "Publication simulée pour test", "doi": "10.1234/fixture-comparison"}])[0]["id"]
    tools.documents.attach(sid, aid, b"Fixture publication: method Y, error 9.0 on a different dataset and 8 threads. Protocols differ.", "fixture.txt")
    science_eid = tools.documents.read(sid, aid, limit=1)["evidence"][0]["id"]
    requests = []
    def respond(**payload):
        requests.append(payload)
        step = len(requests)
        if step == 1:
            actions = [("recall", {"kind": "project", "query": "methods", "offset": 0, "limit": 15}),
                ("recall", {"kind": "evidence", "query": "", "ids": [project_eid, science_eid], "offset": 0, "limit": 15})]
        elif step == 2:
            actions = [("save_document", {"name": "Plan projet", "kind": "outline", "content": "1. Comparaison", "refs": [aid, project_eid]}),
                ("prepare_writing", {"outline_name": "Plan projet", "sections": [{"name": "Comparaison", "source_ids": [aid]}]})]
        elif step == 3:
            actions = [("save_document", {"name": "Comparaison", "kind": "section", "content":
                f"Le rapport interne déclare 8.0 sur 100 pièces et 4 threads [{project_eid}]. La publication de test indique 9.0 avec 8 threads sur un autre jeu [{science_eid}]. Ces protocoles différents ne démontrent pas la supériorité du projet ; le gap reste non démontré.", "refs": []})]
        else:
            return {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 50}, "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "Comparaison sauvegardée, sans classement sur des protocoles différents."}]}]}
        return {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 50}, "output": [
            {"type": "function_call", "name": name, "arguments": json.dumps(args), "call_id": f"{step}_{i}"} for i, (name, args) in enumerate(actions)]}
    from agents.EnnoScholarV66.agent import Agent
    run = memory.start_run(sid, "Compare les résultats et rédige", config.model, 660)
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], saved["context"])
    assert final["status"] == "completed" and final["writing"]["complete"]
    service = Service(config)
    try:
        artifact = service.artifact(1, sid)
        assert artifact["sources"][project_eid]["source_type"] == "project"
        export = service.export(1, sid)
        assert "gap reste non démontré" in export and "preuve originale project_result_1" in export
        assert "Publication simulée pour test" in export and "Document du projet" in export
    finally:
        service.close()
