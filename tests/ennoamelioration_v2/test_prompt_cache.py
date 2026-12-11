"""The CIR is paid for once per conversation: later messages read it from the provider's cache."""
from agents.EnnoAmeliorationV2 import cir_document
from agents.EnnoAmeliorationV2.agent import Agent
from agents.EnnoAmeliorationV2.budget import Budget
from tests.ennoamelioration_v2.doubles import FakeModel, FakeScholar, message, reply, text_of, word_cir
from tests.ennoamelioration_v2.test_agent import setup

BREAKPOINT = {"mode": "explicit"}


def ask(store, sid, agent, text):
    store.add_message(sid, "user", text)
    return agent.run(sid, store.start_run(sid)["id"])


def test_the_cir_is_a_cache_entry_identical_on_every_message(config):
    model = FakeModel(reply(message("Vu.")), reply(message("Résumé.")))
    store, sid, rid, agent = setup(config, model, document=word_cir(), text="Que vaut ce dossier ?")
    store.add_privacy_terms(sid, [("entreprise", "révolutionnaire")], "consultant")
    agent.run(sid, rid)
    ask(store, sid, agent, "Résume les verrous.")

    first, second = model.payloads
    [part] = first["input"][0]["content"]
    assert part["type"] == "input_text" and part["prompt_cache_breakpoint"] == BREAKPOINT
    assert part["text"].startswith("CIR déposé") and "Notre produit" in part["text"]
    assert "révolutionnaire" not in part["text"] and "[ENTREPRISE_1]" in part["text"]  # masked before marking
    # Same instructions, tools and documents: the second message starts with the cached prefix.
    assert second["input"][0] == first["input"][0]
    assert second["instructions"] == first["instructions"] and second["tools"] == first["tools"]
    # Only the documents carry the breakpoint; history, state and the new message stay plain text.
    assert all(isinstance(item["content"], str) for item in second["input"][1:])
    assert second["input"][-1]["content"] == "Résume les verrous."


def test_with_reference_documents_the_breakpoint_follows_them(config):
    model = FakeModel(reply(message("Vu.")))
    store, sid, rid, agent = setup(config, model, document=word_cir())
    letter = cir_document.read("Rejet : l'état de l'art est insuffisant.\n\nMotif 2 : verrou non démontré.".encode(), "r.txt")
    store.add_reference(sid, "r.txt", letter["kind"], letter["paragraphs"])
    agent.run(sid, rid)
    cir, references = model.payloads[0]["input"][:2]
    assert isinstance(cir["content"], str) and cir["content"].startswith("CIR déposé")
    [part] = references["content"]
    assert part["prompt_cache_breakpoint"] == BREAKPOINT and "Motif 2" in part["text"]


def test_no_document_no_breakpoint_and_it_can_be_switched_off(config):
    model = FakeModel(reply(message("Vu.")))
    store, sid, rid, agent = setup(config, model, text="Réécris : « Notre produit est innovant. »")
    agent.run(sid, rid)
    assert all(isinstance(item["content"], str) for item in model.payloads[0]["input"])

    model = FakeModel(reply(message("Vu.")))
    store, sid, rid, _ = setup(config, model, document=word_cir())
    Agent(store, config.model_copy(update={"cache_breakpoint": False}), model, FakeScholar()).run(sid, rid)
    assert isinstance(model.payloads[0]["input"][0]["content"], str)


def test_cache_writes_and_reads_are_priced(config):
    budget = Budget(config, 10)
    budget.record({"input_tokens": 21_000, "output_tokens": 300,
                   "input_tokens_details": {"cached_tokens": 20_000, "cache_write_tokens": 800}})
    # 200 plain input × 2 $ + 800 written × 2.5 $ + 20 000 read × 0.1 $ + 300 output × 10 $ (per million).
    assert budget.usage["estimated_cost_usd"] == 0.0074
    assert budget.usage["cache_write_tokens"] == 800 and budget.usage["cached_tokens"] == 20_000
    budget.record({"input_tokens": 1000, "output_tokens": 0})  # a provider that reports no cache details
    assert budget.usage["estimated_cost_usd"] == 0.0094
