"""Consultant feedback of 2026-12-10: two conversations at once, and a CIR read with the administration's letter."""
import threading

from agents.EnnoAmeliorationV2.service import Service
from tests.ennoamelioration_v2.doubles import FakeModel, FakeScholar, message, reply, text_of, word_cir
from tests.ennoamelioration_v2.test_api import client, routes, wait

LETTER = ("Décision de l'administration : le projet est rejeté, l'état de l'art ne cite aucune publication.\n\n"
          "Contact du service : jean.dupont@impots.example").encode()


def texts(payload):
    return [text_of(item) for item in payload["input"] if item.get("role") in ("user", "assistant", "developer")]


def setup(config, monkeypatch, model):
    service = Service(config, model, FakeScholar())
    monkeypatch.setattr(routes, "get_service", lambda: service)
    return service, client(service)


class GatedModel:
    """Every answer waits for the test to open the gate, so two runs overlap for sure."""
    def __init__(self):
        self.gate, self.responses = threading.Event(), self

    def create(self, **payload):
        assert self.gate.wait(5)
        return reply(message("Vu."))


def test_two_conversations_answer_at_the_same_time(config, monkeypatch):
    model = GatedModel()
    _, http = setup(config, monkeypatch, model)
    first, second = (http.post("/amelioration-v2/sessions", json={}).json()["id"] for _ in range(2))
    run_a = http.post(f"/amelioration-v2/sessions/{first}/messages", json={"message": "Dossier A"})
    run_b = http.post(f"/amelioration-v2/sessions/{second}/messages", json={"message": "Dossier B"})
    assert run_a.status_code == run_b.status_code == 202
    assert {s["id"]: s["running"] for s in http.get("/amelioration-v2/sessions").json()} == {first: True, second: True}
    model.gate.set()
    assert wait(http, run_a.json()["id"])["status"] == wait(http, run_b.json()["id"])["status"] == "completed"
    assert not any(s["running"] for s in http.get("/amelioration-v2/sessions").json())


def test_a_reference_document_is_read_with_the_cir_and_never_replaces_it(config, monkeypatch):
    model = FakeModel(reply(message("CIR reçu.")), reply(message("Le rejet porte sur l'état de l'art.")))
    service, http = setup(config, monkeypatch, model)
    sid = http.post("/amelioration-v2/sessions", json={}).json()["id"]
    first = http.post(f"/amelioration-v2/sessions/{sid}/messages/attachment", data={"message": "Voici le dossier"},
                      files={"file": ("Dossier CIR.docx", word_cir())})
    wait(http, first.json()["id"])
    second = http.post(f"/amelioration-v2/sessions/{sid}/messages/attachment", data={"message": "Voici le retour"},
                       files={"references": ("Rejet administration.txt", LETTER)})
    assert second.status_code == 202 and wait(http, second.json()["id"])["status"] == "completed"

    session = http.get(f"/amelioration-v2/sessions/{sid}").json()
    assert session["document"]["name"] == "Dossier CIR.docx" and session["document"]["paragraph_count"] == 7
    assert session["references"] == [{"number": 1, "name": "Rejet administration.txt", "kind": "text", "paragraph_count": 2}]
    assert session["messages"][2]["extra"]["reference_files"] == [{"number": 1, "name": "Rejet administration.txt",
                                                                   "paragraphs": 2}]
    sent = "\n".join(texts(model.payloads[1]))
    assert "Notre produit révolutionnaire" in sent  # the CIR is still in the context
    assert "l'état de l'art ne cite aucune publication" in sent and "Documents de référence" in sent
    assert "jean.dupont@impots.example" not in sent and "[EMAIL_1]" in sent  # masked like the CIR
    assert "Rejet administration" not in sent  # file names are never sent
    assert texts(model.payloads[1])[-1].endswith("[Pièces jointes à ce message : document de référence n°1 (2 paragraphes).]")
    assert "celui qui est dans le contexte" in sent
    assert http.get(f"/amelioration-v2/sessions/{sid}/document").json()["name"] == "Dossier CIR.docx"
    assert service.store.references(sid)[0]["paragraphs"][0]["text"].startswith("Décision")


def test_cir_and_references_in_one_message_and_a_replaced_cir_is_flagged(config, monkeypatch):
    model = FakeModel(reply(message("Lu.")), reply(message("Nouveau CIR lu.")))
    _, http = setup(config, monkeypatch, model)
    sid = http.post("/amelioration-v2/sessions", json={}).json()["id"]
    both = http.post(f"/amelioration-v2/sessions/{sid}/messages/attachment", data={"message": "Dossier et rejet"},
                     files=[("file", ("cir.docx", word_cir())), ("references", ("rejet.txt", LETTER))])
    wait(http, both.json()["id"])
    again = http.post(f"/amelioration-v2/sessions/{sid}/messages/attachment", data={"message": "Version corrigée"},
                      files={"file": ("cir v2.txt", "1. Contexte\n\nNouvelle version du dossier.".encode())})
    wait(http, again.json()["id"])
    history = texts(model.payloads[1])
    old = next(t for t in history if t.startswith("Dossier et rejet"))
    assert "remplacé depuis par un autre CIR" in old and "document de référence n°1" in old
    assert "celui qui est dans le contexte" in history[-1]
    assert "Nouvelle version du dossier." in "\n".join(history)
    assert len(http.get(f"/amelioration-v2/sessions/{sid}").json()["references"]) == 1  # kept across CIR versions


def test_reference_limits_removal_and_numbers(config, monkeypatch):
    model = FakeModel(*[reply(message("Vu."))] * 3)
    service, http = setup(config, monkeypatch, model)
    sid = http.post("/amelioration-v2/sessions", json={}).json()["id"]
    url = f"/amelioration-v2/sessions/{sid}/messages/attachment"
    assert http.post(url, data={"message": "rien"}).status_code == 422
    four = [("references", (f"r{i}.txt", LETTER)) for i in range(4)]
    refused = http.post(url, data={"message": "trop"}, files=four)
    assert refused.status_code == 422 and "3 documents de référence au maximum" in refused.json()["detail"]
    huge = http.post(url, data={"message": "long"}, files={"references": ("long.txt", ("mot " * 20_000).encode())})
    assert huge.status_code == 422 and "trop longs" in huge.json()["detail"]
    assert http.get(f"/amelioration-v2/sessions/{sid}").json()["messages"] == []  # refused uploads change nothing

    wait(http, http.post(url, data={"message": "un"}, files={"references": ("a.txt", LETTER)}).json()["id"])
    assert http.delete(f"/amelioration-v2/sessions/{sid}/references/1").json() == []
    assert http.delete(f"/amelioration-v2/sessions/{sid}/references/1").status_code == 404
    wait(http, http.post(url, data={"message": "deux"}, files={"references": ("b.txt", LETTER)}).json()["id"])
    assert [r["number"] for r in http.get(f"/amelioration-v2/sessions/{sid}").json()["references"]] == [2]
    service.store.start_run(sid)
    assert http.delete(f"/amelioration-v2/sessions/{sid}/references/2").status_code == 409
    assert http.get("/amelioration-v2/config").json()["max_references"] == 3
