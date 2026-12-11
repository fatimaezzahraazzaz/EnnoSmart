"""Angéline, 2026-12-08: « je n'aurai pas les caractéristiques et hypothèses des publis […] et donc pas les limites ».
The agent now reads the free full text of the articles it cites."""
import pytest

from agents.EnnoAmeliorationV2.article_reading import chunks, is_full_text, pages_from, passages
from agents.EnnoAmeliorationV2.scholar_bridge import ScholarBridge
from agents.EnnoAmeliorationV2.tools import MODE_TOOLS
from agents.EnnoScholarV66.transfer import DownloadError
from tests.ennoamelioration_v2.doubles import (ARTICLE, ARTICLE_ID, FakeModel, FakeScholar, article_pdf, call, message,
                                               reply)
from tests.ennoamelioration_v2.test_agent import setup

LANDING = (b'<html><head><meta name="citation_pdf_url" content="https://publisher.example/paper.pdf"></head>'
           b'<body><article><h1>Thermal drift compensation in MEMS gyroscopes</h1><p>Abstract only.</p></article></body></html>')


def test_the_useful_passages_come_first_and_the_references_are_left_out():
    pages = pages_from(article_pdf())
    assert is_full_text(pages)
    assert [c["section"] for c in chunks(pages)] == ["front", "introduction", "methods", "results", "discussion", "limitations"]
    kept = passages(pages, "vibration field", budget=4000)
    assert [p["section"] for p in kept] == ["methods", "discussion", "limitations"]  # in reading order
    assert "climatic chamber from -20 to 60 C" in kept[0]["text"] and kept[0]["page"] == 1
    assert not any("unrelated reference" in p["text"] for p in passages(pages, "", budget=50_000))


def test_a_landing_page_is_not_a_full_text():
    assert not is_full_text(pages_from(LANDING, "text/html"))
    with pytest.raises(ValueError):
        pages_from(b"PK\x03\x04 word file", "application/zip")


class Versions:
    def __init__(self, *locations):
        self.locations, self.asked = list(locations), []

    def find(self, article, check=lambda: None):
        self.asked.append(article)
        return {"locations": self.locations, "provider_errors": [{"provider": "hal", "error": "ConnectTimeout"}]}


def bridge(files, *locations):
    def fetch(url, byte_limit, check, seconds, retries):
        if url not in files:
            raise DownloadError("access_denied", "Le serveur a répondu HTTP 403.", 403)
        return files[url], url, "text/html" if files[url].startswith(b"<html") else "application/pdf"
    scholar = ScholarBridge(fetch=fetch)
    scholar.versions = Versions(*locations)
    return scholar


def test_the_bridge_follows_the_publisher_page_to_the_pdf_and_checks_it_is_the_same_paper():
    page = {"url": "https://publisher.example/article", "version": "publishedVersion", "license": "cc-by"}
    scholar = bridge({page["url"]: LANDING, "https://publisher.example/paper.pdf": article_pdf()}, page)
    found = scholar.full_text(ARTICLE)
    assert found["status"] == "full_text" and found["url"] == "https://publisher.example/paper.pdf"
    assert found["version"] == "publishedVersion" and found["license"] == "cc-by"
    assert "climatic chamber" in found["pages"][0]["text"]
    # Only the article's public notice is used to look for copies.
    assert scholar.versions.asked == [ARTICLE]


def test_another_paper_or_a_paywall_gives_the_abstract_only():
    other = article_pdf(title="Calibration of capacitive soil moisture sensors in sandy soils", authors="John Smith")
    scholar = bridge({"https://repository.example/other.pdf": other}, {"url": "https://repository.example/other.pdf"})
    found = scholar.full_text(ARTICLE)
    assert found["status"] == "unavailable"
    assert {a["source"] for a in found["attempts"]} == {"hal", "https://repository.example/other.pdf", ARTICLE["url"]}
    assert any(a["error"] == "access_denied" for a in found["attempts"])  # the DOI page asked for a login


FULL = {"status": "full_text", "url": "https://publisher.example/paper.pdf", "version": "publishedVersion",
        "license": "cc-by", "pages": pages_from(article_pdf())}


def test_the_agent_reads_an_article_once_and_never_sends_the_dossier(config):
    scholar = FakeScholar(full_text=FULL)
    model = FakeModel(reply(call("search_articles", {"query": "MEMS gyroscope thermal drift"})),
                      reply(call("read_article", {"article_id": ARTICLE_ID, "focus": "NOVATEC chamber conditions"}, "c1"),
                            call("read_article", {"article_id": ARTICLE_ID, "focus": "field vibration limits"}, "c2")),
                      reply(message("Lu.")))
    store, sid, rid, agent = setup(config, model)
    agent.scholar = scholar
    store.add_privacy_terms(sid, [("entreprise", "NOVATEC")], "consultant")
    agent.run(sid, rid)

    _, first, second = model.tool_outputs(2)  # after the search result
    assert first["acces"] == second["acces"] == "texte intégral" and first["licence"] == "cc-by"
    assert {p["section"] for p in first["passages"]} >= {"methods", "results", "discussion", "limitations"}
    notice = {k: v for k, v in store.articles(sid)[0].items() if k != "read"}
    assert scholar.read == [notice]  # downloaded once, then read from the saved text
    assert "NOVATEC" not in str(scholar.read)  # the focus is used here only
    assert store.article_text(ARTICLE_ID)["status"] == "full_text"


def test_without_free_full_text_the_agent_is_told_to_keep_to_the_abstract(config):
    model = FakeModel(reply(call("read_article", {"article_id": ARTICLE_ID, "focus": ""})), reply(message("Résumé seul.")))
    store, sid, rid, agent = setup(config, model)
    store.put_articles(sid, [ARTICLE])
    agent.run(sid, rid)
    [output] = model.tool_outputs(1)
    assert output["acces"] == "résumé seulement" and output["abstract"] == ARTICLE["abstract"]
    assert "document de référence" in output["notice"]


def test_unknown_articles_and_the_download_limit(config):
    other = {**ARTICLE, "id": "A_fedcba9876543210", "doi": "10.1000/other", "title": "Another paper"}
    model = FakeModel(reply(call("read_article", {"article_id": "A_ffffffffffffffff", "focus": ""}, "c1"),
                            call("read_article", {"article_id": ARTICLE_ID, "focus": ""}, "c2"),
                            call("read_article", {"article_id": other["id"], "focus": ""}, "c3")),
                      reply(message("Fini.")))
    store, sid, rid, agent = setup(config.model_copy(update={"max_article_reads": 1}), model)
    store.put_articles(sid, [ARTICLE, other])
    agent.scholar = FakeScholar(full_text=FULL)
    agent.run(sid, rid)
    unknown, read, refused = model.tool_outputs(1)
    assert unknown["error"].startswith("Article inconnu")
    assert read["acces"] == "texte intégral"
    assert refused["error"].startswith("Limite de lectures d'articles atteinte")


def test_the_next_message_knows_which_articles_were_read_and_the_rule_is_given(config):
    model = FakeModel(reply(call("read_article", {"article_id": ARTICLE_ID, "focus": ""})), reply(message("Lu.")),
                      reply(message("Suite.")))
    store, sid, rid, agent = setup(config, model)
    store.put_articles(sid, [ARTICLE])
    agent.scholar = FakeScholar(full_text=FULL)
    agent.run(sid, rid)
    store.add_message(sid, "user", "Et ensuite ?")
    agent.run(sid, store.start_run(sid)["id"])
    state = next(i["content"] for i in model.payloads[2]["input"] if "État de la conversation" in str(i.get("content")))
    # OVH test 2026-12-10: told only « disponible », the agent said it could not vouch for the figures it had read.
    assert '"lecture": "texte intégral lu dans cette conversation (passages : ' in state
    assert "ce que tes réponses en disent vient de ces passages" in state
    instructions = model.payloads[0]["instructions"]
    assert "lis ses passages utiles avec read_article" in instructions
    assert "Ne dis pas que\n  tu ne peux pas le garantir" in instructions
    # Same test: the agent dropped « ils ne sont pas assez précis » although the article it read supports it.
    assert "ne renonce pas à la comparaison" in instructions
    assert "se renforce, elle ne se supprime pas" in instructions
    assert "proposed ne parle jamais du texte d'origine" in instructions
    assert all("read_article" in tools for tools in MODE_TOOLS.values())


def test_subsections_and_capital_headings_keep_or_name_their_section():
    body = "The sensors were buried at 20 cm in loam soil and read every hour during the irrigation season. " * 3
    lines = ["2. Materials and Methods", "2.1. Oscillation Circuit", body, "2.2.1 Soil Sample Preparation", body,
             "RQ1 RESULTS", body, "AVERAGE NUMBER OF PAIRS PER PROMPT", body, "THREATS TO VALIDITY", body,
             "1 public class LargestDivisorTest {", "REFERENCES", "[1] A reference."]
    found = chunks([{"page": 3, "text": "\n".join(lines)}])
    assert [c["section"] for c in found] == ["methods", "methods", "results", "limitations"]
    assert "AVERAGE NUMBER OF PAIRS" in found[2]["text"]  # a table caption is text of its section


TEXT = "The sensors were read every hour during the irrigation season and the values were logged. " * 3


def test_a_subsection_belongs_to_its_section_and_the_back_matter_is_left_out():
    """NOVATEC test, 2026-12-10: « 3.1. Sensor Variability Study » was read as a method, so the measured accuracy
    of González-Teruel et al. (±5 to ±6.4 % VWC) never reached the agent."""
    lines = ["2. Materials and Methods", TEXT, "2.3.2. Experimental Plot Evaluation", TEXT,
             "3. Results and Discussion", "3.1. Sensor Variability Study", TEXT, "3.2. Sensor Calibration", TEXT,
             "3.3. Threats to Validity", TEXT, "III. RESULTS AND DATA", "A. Calibration Method", TEXT,
             "4. Conclusions", TEXT, "Author Contributions: Conceptualization, A.B.; Funding acquisition, C.D.", TEXT]
    found = chunks([{"page": 2, "text": "\n".join(lines)}])
    assert [c["section"] for c in found] == ["methods", "methods", "discussion", "discussion", "limitations", "results",
                                             "conclusion"]
    assert "Conceptualization" not in str(found)


def test_the_measured_accuracy_and_the_test_conditions_are_read_first():
    filler = "The electronic board uses a microcontroller and an oscillator whose output frequency is counted. " * 15
    conditions = ("The sensor was installed in a three year old orchard at 25 cm depth during one month; "
                  "the site soil is a homogeneous clay loam and data were logged every 10 minutes. ") * 8
    accuracy = ("The accuracy of the sensor was found to be ±6.43, ±5.13 and ±5.62 %VWC for the three soils. "
                "Compared to commercial sensors offering ±1-2 % with specific calibration, the accuracy is lower. ") * 7
    variability = "Figure 4 shows the two sensors for every soil and every moisture level tested in the lab. " * 15
    lines = ["2. Materials and Methods", "2.1. Electronic Design", filler, filler, "2.2. Field Experiment", conditions,
             "3. Results and Discussion", "3.1. Sensor Variability Study", variability, variability,
             "3.2. Sensor Calibration", accuracy, "4. Conclusions", "The sensor detects irrigation events. " * 30]
    kept = passages([{"page": 1, "text": "\n".join(lines)}], focus="", budget=5000)
    text = " ".join(p["text"] for p in kept)
    assert "±6.43" in text and "orchard at 25 cm depth" in text
    assert {p["section"] for p in kept} >= {"methods", "discussion", "conclusion"}


def test_a_full_text_read_in_another_conversation_is_only_available_here_and_a_new_search_keeps_the_note(config):
    model = FakeModel(reply(call("read_article", {"article_id": ARTICLE_ID, "focus": ""})), reply(message("Lu.")))
    store, sid, rid, agent = setup(config, model)
    store.put_articles(sid, [ARTICLE])
    agent.scholar = FakeScholar(full_text=FULL)
    agent.run(sid, rid)
    sections = next(a for a in store.articles(sid) if a["id"] == ARTICLE_ID)["read"]["sections"]
    assert sections
    # Found again by a later search: the card is replaced but still says it was read here.
    store.put_articles(sid, [dict(ARTICLE)])
    assert next(a for a in store.articles(sid) if a["id"] == ARTICLE_ID)["read"]["sections"] == sections
    # Another conversation: the text is already downloaded (shared), but this conversation has not read it.
    other = store.create(1, "Autre")["id"]
    store.put_articles(other, [ARTICLE])
    from agents.EnnoAmeliorationV2.agent import reading
    card = next(a for a in store.articles(other) if a["id"] == ARTICLE_ID)
    assert reading(card, "full_text") == "texte intégral disponible, pas encore lu dans cette conversation (read_article)"
    assert reading(card, "unavailable") == "résumé seulement"
