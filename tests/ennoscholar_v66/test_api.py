"""Exercise only the V66 router; no application migrations or production DB writes."""
from io import BytesIO
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from docx import Document
import httpx
from openai import BadRequestError
from openpyxl import Workbook
import pymupdf
import pytest

from agents.EnnoScholarV66.config import Config
from agents.EnnoScholarV66.diag_express import run_express
from agents.EnnoScholarV66.service import Service
from agents.EnnoScholarV66.tools import Tools

sys.path.insert(0, str(Path(__file__).parents[2] / "backend_api"))
from routers import scholar_v66 as routes


def test_express_diagnostic_accepts_three_documents_and_completes_with_new_lot(tmp_path, monkeypatch):
    def pdf(text):
        with pymupdf.open() as document:
            document.new_page().insert_textbox(pymupdf.Rect(40, 40, 520, 180), text, fontsize=10)
            return document.tobytes()

    def word(text):
        document, output = Document(), BytesIO()
        document.add_paragraph(text)
        document.save(output)
        return output.getvalue()

    def excel(rows):
        workbook, output = Workbook(), BytesIO()
        workbook.active.title = "Mesures"
        for row in rows:
            workbook.active.append(row)
        workbook.save(output)
        workbook.close()
        return output.getvalue()

    batches = []

    def respond(**payload):
        usage = {"input_tokens": 100, "output_tokens": 20}
        if isinstance(payload["input"], str):
            assert payload["text"]["format"]["type"] == "json_schema"
            assert payload["text"]["format"]["strict"] is True
            passages = json.loads(payload["input"])["passages"]
            batches.append(passages)
            facts = [{"kind": "result" if ".xlsx" in p["document"] else "method", "text": p["text"].strip(),
                      "passage_ids": [p["id"]], "source_role": "project_evidence", "temporal_status": "performed"}
                     for p in passages]
            output = [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(
                {"reviewed_ids": [p["id"] for p in passages], "facts": facts})}]}]
        elif payload["tool_choice"] == "none":
            results = [json.loads(i["output"]) for i in payload["input"] if i.get("type") == "function_call_output"]
            assert results and results[-1]["remaining_passages"] == 0
            facts = results[-1]["new_facts"] + results[-1]["previous_facts"]
            text = "\n".join(f"{f['text']} [{f['evidence_ids'][0]}]" for f in facts)
            output = [{"type": "message", "content": [{"type": "output_text", "text": text}]}]
        else:
            assert "diag_express" in {tool.get("name") for tool in payload["tools"]}
            output = [{"type": "function_call", "name": "diag_express", "call_id": "express",
                       "arguments": '{"source_ids":[],"summary_only":true}'}]
        return {"status": "completed", "usage": usage, "output": output}

    model = SimpleNamespace(responses=SimpleNamespace(create=respond))
    service = Service(Config(data_dir=tmp_path, web_enabled=False, ocr_enabled=False), client=model)
    monkeypatch.setattr(routes, "get_service", lambda: service)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_current_user] = lambda: SimpleNamespace(id=1)
    sid = service.create(1)["id"]
    path = f"/scholar-v66/sessions/{sid}/messages/attachments"
    first = [
        ("files", ("projet.pdf", pdf("Objectif: proteger les aretes fonctionnelles sur les pieces du projet. " * 2), "application/pdf")),
        ("files", ("demarche.docx", word("Montage expérimental avec protocole fixe."), "application/octet-stream")),
        ("files", ("essais.xlsx", excel([["Paramètre", "Unité"], [8, "threads"]]), "application/octet-stream")),
    ]
    second = [
        ("files", ("resultats.xlsx", excel([["Pièces réussies"], ["74 sur 80"]]), "application/octet-stream")),
        ("files", ("limites.docx", word("Les géométries fines restent à examiner."), "application/octet-stream")),
    ]
    try:
        with TestClient(app) as client:
            assert client.post(path, data={"message": "Voici le projet"}, files=[*first, second[0]]).status_code == 422
            assert client.post(path, data={"message": "Document illisible"},
                               files={"files": ("invalide.docx", b"corrupt", "application/octet-stream")}).status_code == 422
            assert service.memory.messages(sid) == []
            for message, files in (("Fais le diagnostic rapide de mon projet CIR.", first),
                                   ("Complète le diagnostic avec ces pièces.", second)):
                response = client.post(path, data={"message": message}, files=files)
                assert response.status_code == 202
                rid = response.json()["id"]
                for _ in range(200):
                    run = service.run(1, rid)
                    if run["status"] not in {"queued", "running"}:
                        break
                    time.sleep(.02)
                assert run["status"] == "completed", run.get("warnings")
                assert run["usage"]["input_tokens"] == 300
            assert [{p["document"] for p in batch} for batch in batches] == [
                {"projet.pdf", "demarche.docx", "essais.xlsx"}, {"resultats.xlsx", "limites.docx"}]
            assert "74 sur 80" in run["answer"] and "protocole fixe" in run["answer"]
            assert len(run["references"]) == 5
            assert all(ref["quote_verified"] and ref["diagnostic_origin"] == "express" for ref in run["references"])
            assert any(ref["page"] == 1 for ref in run["references"])
            assert any("Feuille « Mesures », ligne 2" in ref["text"] for ref in run["references"])
            assert [len(m["extra"]["attachments"]) for m in service.memory.messages(sid) if m["role"] == "user"] == [3, 2]
            recalled = Tools(service.memory, service.config, sid).execute("recall", {
                "kind": "project", "project_field": "results", "query": "", "offset": 0, "limit": 15})
            assert len(recalled["items"]) == 2
    finally:
        service.close()


def test_express_diagnostic_resumes_coverage_without_rereading_completed_passages(tmp_path, monkeypatch):
    monkeypatch.setattr("agents.EnnoScholarV66.diag_express.MAX_PASSAGES", 2)
    service = Service(Config(data_dir=tmp_path, web_enabled=False, ocr_enabled=False))
    sid = service.create(1)["id"]
    with pymupdf.open() as document:
        for number in range(3):
            page = document.new_page()
            page.insert_text((40, 50), f"Essai {number} : comparaison a temperature fixe et acquisition de mesures.")
        source = service.upload(1, sid, document.tobytes(), "essais.pdf")
    batches = []

    def infer(_system, prompt):
        passages = json.loads(prompt)["passages"]
        ids = [p["id"] for p in passages]
        batches.append(ids)
        return {"reviewed_ids": ids, "facts": [
            {"kind": "result", "text": p["text"], "passage_ids": [p["id"]],
             "source_role": "project_evidence", "temporal_status": "performed"} for p in passages]}

    try:
        first = run_express(service.memory, sid, [], {source["id"]}, infer, lambda: None)
        assert first["remaining_passages"] == 1 and first["coverage"][0]["reviewed"] == 2
        second = run_express(service.memory, sid, [], set(), infer, lambda: None)
        assert second["remaining_passages"] == 0 and second["total_facts"] == 3
        final = run_express(service.memory, sid, [], set(), infer, lambda: None)
        assert len(batches) == 2 and not set(batches[0]) & set(batches[1])
        assert final["new_facts"] == [] and final["total_facts"] == 3
    finally:
        service.close()


@pytest.mark.parametrize("truncate", [False, True])
def test_express_diagnostic_bounds_large_pdf_reads_and_resumes(tmp_path, truncate):
    batches, covered = [], set()

    def respond(**payload):
        usage = {"input_tokens": 100, "output_tokens": 20}
        if isinstance(payload["input"], str):
            passages = json.loads(payload["input"])["passages"]
            ids = [p["id"] for p in passages]
            assert not covered.intersection(ids)
            batches.append(ids)
            if truncate and len(batches) in {2, 4}:
                return {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                        "usage": {"input_tokens": 100, "output_tokens": 4200}, "output": []}
            covered.update(ids)
            facts = [{"kind": "result", "text": p["text"].strip(), "passage_ids": [p["id"]],
                      "source_role": "project_evidence", "temporal_status": "performed"} for p in passages]
            answer = json.dumps({"reviewed_ids": ids, "facts": facts})
        elif payload["tool_choice"] == "none":
            result = next(json.loads(item["output"]) for item in payload["input"]
                          if item.get("type") == "function_call_output")
            assert result["remaining_passages"] == 23 - len(covered)
            answer = f"{result['remaining_passages']} passages à lire."
        else:
            return {"status": "completed", "usage": usage, "output": [
                {"type": "function_call", "name": "diag_express", "call_id": "express",
                 "arguments": '{"source_ids":[],"summary_only":true}'}]}
        return {"status": "completed", "usage": usage, "output": [
            {"type": "message", "content": [{"type": "output_text", "text": answer}]}]}

    def pdf(pages):
        with pymupdf.open() as document:
            for number in range(pages):
                document.new_page().insert_text((40, 50), f"Mesure {number} sur les pieces du projet.")
            return document.tobytes()

    def wait(rid):
        for _ in range(200):
            run = service.run(1, rid)
            if run["status"] not in {"queued", "running"}:
                return run
            time.sleep(.02)
        pytest.fail("Le diagnostic ne s'est pas arrêté dans le délai du test.")

    model = SimpleNamespace(responses=SimpleNamespace(create=respond))
    service = Service(Config(data_dir=tmp_path, web_enabled=False, ocr_enabled=False), client=model)
    sid = service.create(1)["id"]
    try:
        started = service.start(1, sid, "Fais le diagnostic express.", files=[
            (pdf(18), "projet.pdf"), (pdf(5), "essais.pdf")])
        run = wait(started["id"])
        if truncate:
            assert run["status"] == "partial" and len(covered) == 9
            assert [len(batch) for batch in batches] == [6, 6, 3, 3]
            assert batches[2] + batches[3] == batches[1]
            assert run["usage"]["output_tokens"] == 8480
            saved = service.memory.resources(sid, "express_diag_batch")
            assert {pid for row in saved for pid in row["reviewed_ids"]} == covered
            run = wait(service.start(1, sid, "Reprends les passages restants.")["id"])
            assert [len(batch) for batch in batches[4:]] == [6, 6, 2]
        else:
            assert [len(batch) for batch in batches] == [6, 6, 6, 5]
        assert run["status"] == "completed" and len(covered) == 23
        assert len(service.memory.resources(sid, "project_context")) == 23
    finally:
        service.close()


def test_express_diagnostic_provider_rejection_stops_without_fallback(tmp_path, caplog):
    calls = []

    def respond(**payload):
        calls.append(payload)
        if len(calls) == 1:
            return {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 20},
                    "output": [{"type": "function_call", "name": "diag_express", "call_id": "express",
                                "arguments": '{"source_ids":[],"summary_only":true}'}]}
        assert len(calls) == 2 and payload["text"]["format"]["type"] == "json_schema"
        request = httpx.Request("POST", "https://api.example.invalid/responses")
        body = {"code": "invalid_request", "param": "text.format", "message": "Internal request detail"}
        raise BadRequestError("Bad request", response=httpx.Response(400, request=request), body=body)

    model = SimpleNamespace(responses=SimpleNamespace(create=respond))
    service = Service(Config(data_dir=tmp_path, web_enabled=False), client=model)
    sid = service.create(1)["id"]
    try:
        started = service.start(1, sid, "Fais le diagnostic express.", files=[
            (b"Objectif du projet: verifier les conditions de mesure sur les pieces et comparer les protocoles.", "projet.txt")])
        for _ in range(200):
            run = service.run(1, started["id"])
            if run["status"] not in {"queued", "running"}:
                break
            time.sleep(.02)
        assert run["status"] == "failed" and len(calls) == 2
        assert "temporairement indisponible" in run["answer"] and "pièces jointes" in run["answer"]
        assert "HTTP 400" not in run["answer"] and "HTTP 400" in caplog.text
        assert not run["warnings"]
        assert [t["tool"] for t in run["progress"]["tool_results"]] == ["diag_express"]
        assert len(service.memory.resources(sid, "document")) == 1
        assert service.memory.resources(sid, "express_diag_batch") == []
    finally:
        service.close()


def test_authenticated_api_isolation_async_response_and_export(tmp_path, monkeypatch):
    model = SimpleNamespace(responses=SimpleNamespace(create=lambda **_: {
        "status": "completed", "usage": {"input_tokens": 100, "output_tokens": 20},
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "Comparons les méthodes selon vos contraintes."}]}]}))
    service = Service(Config(data_dir=tmp_path, web_enabled=False), client=model)
    monkeypatch.setattr(routes, "get_service", lambda: service)
    app = FastAPI()
    app.include_router(routes.router)
    try:
        with TestClient(app) as client:
            assert client.get("/scholar-v66/sessions").status_code in {401, 403}
            app.dependency_overrides[routes.get_current_user] = lambda: SimpleNamespace(id=1)
            session = client.post("/scholar-v66/sessions", json={"context": {"topic": "test"}}).json()
            sid = session["id"]
            assert client.get("/scholar-v66/config").json()["model"] == "gpt-6.1-sol"
            assert client.post(f"/scholar-v66/sessions/{sid}/messages", json={"message": "  "}).status_code == 422
            response = client.post(f"/scholar-v66/sessions/{sid}/messages", json={"message": "Comment comparer ces méthodes ?"})
            assert response.status_code == 202
            rid = response.json()["id"]
            for _ in range(100):
                run = client.get(f"/scholar-v66/runs/{rid}").json()
                if run["status"] not in {"queued", "running"}:
                    break
                time.sleep(.02)
            assert run["status"] == "completed"
            assert client.get(f"/scholar-v66/sessions/{sid}").json()["messages"][-1]["role"] == "assistant"
            service.memory.save_document(sid, "Plan CIR", "outline", "Méthodes et limites", [])
            assert "Méthodes et limites" in client.get(f"/scholar-v66/sessions/{sid}/export").json()["content"]
            app.dependency_overrides[routes.get_current_user] = lambda: SimpleNamespace(id=2)
            for path in (f"/sessions/{sid}", f"/runs/{rid}", f"/sessions/{sid}/export"):
                assert client.get("/scholar-v66" + path).status_code == 404
            assert client.post(f"/scholar-v66/runs/{rid}/cancel").status_code == 404
            assert client.post(f"/scholar-v66/sessions/{sid}/documents", files={"file": ("private.txt", b"secret")}).status_code == 404
    finally:
        service.close()


def test_artifact_versions_restore_and_exact_export_api(tmp_path, monkeypatch):
    service = Service(Config(data_dir=tmp_path, web_enabled=False))
    monkeypatch.setattr(routes, "get_service", lambda: service)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_current_user] = lambda: SimpleNamespace(id=1)
    sid = service.create(1)["id"]
    tools = Tools(service.memory, service.config, sid)
    tools.execute("save_document", {"name": "Plan", "kind": "outline", "content": "1. Methods", "refs": []})
    tools.execute("prepare_writing", {"outline_name": "Plan", "sections": [{"name": "Methods", "source_ids": []}]})
    tools.execute("save_document", {"name": "Methods", "kind": "section", "content": "Original argument.", "refs": []})
    try:
        with TestClient(app) as client:
            prefix = f"/scholar-v66/sessions/{sid}"
            original = client.get(prefix + "/artifact").json()
            tools.execute("save_document", {"name": "Methods", "kind": "section", "content": "Revised argument.", "refs": []})
            assert "Original argument" in client.get(prefix + "/export", params={"version_id": original["id"]}).json()["content"]
            restored = client.post(prefix + "/artifact/restore", json={"version_id": original["id"]})
            assert restored.status_code == 200 and restored.json()["content"] == original["content"]
            assert restored.json()["number"] > original["number"]
            app.dependency_overrides[routes.get_current_user] = lambda: SimpleNamespace(id=2)
            assert client.get(prefix + "/artifact").status_code == 404
            assert client.post(prefix + "/artifact/restore", json={"version_id": original["id"]}).status_code == 404
    finally:
        service.close()


def test_super_admin_usage_lists_who_used_ennoscholar_when_and_the_cost_but_no_content(tmp_path, monkeypatch):
    model = SimpleNamespace(responses=SimpleNamespace(create=lambda **_: {
        "status": "completed", "usage": {"input_tokens": 100, "output_tokens": 20},
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "Réponse confidentielle."}]}]}))
    service = Service(Config(data_dir=tmp_path, web_enabled=False), client=model)
    monkeypatch.setattr(routes, "get_service", lambda: service)

    class Users:
        def query(self, *_):
            return self

        def filter(self, *_):
            return self

        def all(self):
            return [SimpleNamespace(id=1, full_name="Alice Martin", email="alice@example.test")]

    app = FastAPI()
    app.include_router(routes.router)
    role = {"value": "consultant"}
    app.dependency_overrides[routes.get_current_user] = lambda: SimpleNamespace(id=1, role=role["value"])
    app.dependency_overrides[routes.get_db] = lambda: Users()
    try:
        with TestClient(app) as client:
            sid = client.post("/scholar-v66/sessions", json={"context": {"topic": "test"}}).json()["id"]
            rid = client.post(f"/scholar-v66/sessions/{sid}/messages", json={"message": "Question secrète ?"}).json()["id"]
            for _ in range(300):
                if client.get(f"/scholar-v66/runs/{rid}").json()["status"] not in {"queued", "running"}:
                    break
                time.sleep(.05)
            assert client.get("/scholar-v66/admin/usage").status_code == 403
            role["value"] = "superadmin"
            data = client.get("/scholar-v66/admin/usage").json()
            assert data["agent"] == "ennoscholar"
            [conversation] = data["conversations"]
            assert conversation["user"]["full_name"] == "Alice Martin" and conversation["mode"] == "libre"
            [answer] = conversation["runs"]
            assert answer["status"] == "completed" and answer["cost_usd"] >= 0 and answer["at"] > 0
            assert "secrète" not in json.dumps(data) and "confidentielle" not in json.dumps(data)
    finally:
        service.close()
