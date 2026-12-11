"""Angéline's dossier (270 paragraphs): after 5 searches the turn stopped with « Contexte trop volumineux ».
Now old results make room and the agent answers with what it has."""
from agents.EnnoAmeliorationV2.agent import TRIM_NOTE, compact, shrink_output
from agents.EnnoAmeliorationV2.budget import input_tokens
from tests.ennoamelioration_v2.doubles import ARTICLE, FakeModel, FakeScholar, call, message, reply, text_of, word_cir
from tests.ennoamelioration_v2.test_agent import setup
import json


class ManyArticles(FakeScholar):
    """Each search brings three new articles with long abstracts (about 6,000 tokens per search)."""
    def search(self, query):
        self.queries.append(query)
        n = len(self.queries)
        return [{**ARTICLE, "id": f"A_{n:02d}{k:014d}", "doi": f"10.1000/{n}.{k}", "title": f"Study {n}.{k}",
                 "abstract": f"Soil moisture sensor calibration study {n}.{k}. " * 160} for k in range(3)], []


def baseline(config):
    model = FakeModel(reply(message("Ok.")))
    store, sid, rid, agent = setup(config, model, document=word_cir())
    agent.run(sid, rid)
    return input_tokens(model.payloads[0])


def test_five_searches_no_longer_stop_the_answer(config):
    limit = baseline(config) + 16_000
    config = config.model_copy(update={"max_input_tokens": limit})
    model = FakeModel(*[reply(call("search_articles", {"query": f"soil moisture sensor {n}"}, f"c{n}")) for n in range(5)],
                      reply(message("Voici ma réponse avec les articles trouvés.")))
    store, sid, rid, agent = setup(config, model, document=word_cir())
    agent.scholar = ManyArticles()
    run = agent.run(sid, rid)

    assert run["status"] == "completed" and run["answer"] == "Voici ma réponse avec les articles trouvés."
    assert "Allègement du contexte" in [e["label"] for e in run["events"]]
    assert all(input_tokens(p) <= limit for p in model.payloads)
    last = model.payloads[-1]["input"]
    outputs = [json.loads(i["output"]) for i in last if i.get("type") == "function_call_output"]
    assert len(outputs) == 5
    # The oldest results keep what can be cited (id, title), not the abstracts; the latest stay whole.
    assert "abstract" not in outputs[0]["articles"][0] and outputs[0]["articles"][0]["id"] == "A_01" + "0" * 14
    assert "abstract" in outputs[-1]["articles"][0]
    assert sum(text_of(i) == TRIM_NOTE for i in last if i.get("role") == "developer") == 1
    # The CIR is never trimmed: same first item on every call, so it stays in the provider's cache.
    assert len({json.dumps(p["input"][0], ensure_ascii=False) for p in model.payloads}) == 1


def test_a_long_conversation_drops_its_oldest_messages_not_the_new_one(config):
    limit = baseline(config) + 12_000
    config = config.model_copy(update={"max_input_tokens": limit})
    model = FakeModel(reply(message("Réponse.")))
    store, sid, rid, agent = setup(config, model, document=word_cir(), text="Premier message. " + "x" * 20_000)
    for n in range(4):
        store.add_message(sid, "assistant", f"Réponse {n}. " + "y" * 3_900)
        store.add_message(sid, "user", f"Question {n}. " + "z" * 20_000)
    store.add_message(sid, "user", "Et maintenant, renforce P5.")
    run = agent.run(sid, rid)

    assert run["status"] == "completed"
    texts = [text_of(i) for i in model.payloads[0]["input"] if i.get("role") in ("user", "assistant")]
    assert texts[-1].startswith("Et maintenant, renforce P5.")
    assert not any(t.startswith("Premier message.") for t in texts)
    assert texts[-2].startswith("Question 3.") and texts[-3].startswith("Réponse 3.")


def test_when_the_documents_alone_are_too_long_the_consultant_is_told_what_to_do(config):
    config = config.model_copy(update={"max_input_tokens": 4000})
    store, sid, rid, agent = setup(config, FakeModel(reply(message("Jamais envoyé."))), document=word_cir())
    run = agent.run(sid, rid)
    assert run["status"] == "partial"
    assert run["warnings"][0].startswith("Le CIR et les documents de référence dépassent")


def test_shortened_results_keep_what_the_agent_can_still_use():
    search = json.dumps({"articles": [{**ARTICLE}], "notice": "x"})
    assert json.loads(shrink_output(search))["articles"] == [{"id": ARTICLE["id"], "title": ARTICLE["title"], "year": 2023}]
    reading = json.dumps({"article_id": ARTICLE["id"], "acces": "texte intégral", "passages": [{"text": "p" * 9000}]})
    assert "read_article" in json.loads(shrink_output(reading))["notice"]
    cir = json.dumps({"paragraphs": [{"id": "P4", "text": "t" * 5000}], "next_id": "P5"})
    assert json.loads(shrink_output(cir))["paragraph_ids"] == ["P4"]
    assert shrink_output('{"revision_id": "R_1"}') == '{"revision_id": "R_1"}'
    # Already small enough: nothing changes.
    items = [{"role": "user", "content": "Bonjour"}]
    assert compact(items, lambda _: True) == (items, False)
