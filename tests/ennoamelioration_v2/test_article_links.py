"""Consultant feedback of 2026-12-10: a cited article must touch work described in the dossier."""
from agents.EnnoAmeliorationV2.store import Store
from agents.EnnoAmeliorationV2.tools import definitions
from tests.ennoamelioration_v2.doubles import ARTICLE_ID, FakeModel, call, message, reply, word_cir
from tests.ennoamelioration_v2.test_agent import PROPOSAL, setup

LINK = PROPOSAL["article_links"][0]


def test_an_article_without_a_link_to_the_dossier_cannot_be_cited(config):
    bad = [
        ("c1", {**PROPOSAL, "article_links": []}),
        ("c2", {**PROPOSAL, "article_links": [{**LINK, "dossier_ids": []}]}),
        ("c3", {**PROPOSAL, "article_links": [{**LINK, "dossier_ids": ["P99"]}]}),
        ("c4", {**PROPOSAL, "reference_ids": []}),
    ]
    model = FakeModel(reply(call("search_articles", {"query": "MEMS gyroscope thermal drift"})),
                      reply(*[call("propose_revision", args, cid) for cid, args in bad]),
                      reply(call("propose_revision", PROPOSAL, "c5")),
                      reply(message("Proposition liée au dossier.")))
    store, sid, rid, agent = setup(config, model, document=word_cir())
    agent.run(sid, rid)

    errors = [output["error"] for output in model.tool_outputs(2) if "error" in output]  # after the search result
    assert errors[0].startswith(f"Article(s) sans lien avec les travaux du dossier : {ARTICLE_ID}")
    assert "retire-le du texte" in errors[0]
    assert errors[1].startswith(f"{ARTICLE_ID} : indique les paragraphes du dossier")
    assert errors[2] == f"{ARTICLE_ID} : paragraphes inconnus dans le dossier : P99"
    assert errors[3].startswith("Liens pour des articles absents de reference_ids")
    [revision] = store.revisions(sid)
    assert revision["links"] == [{"article_id": ARTICLE_ID, "dossier_ids": ["P2"], "relation": LINK["relation"]}]


def test_the_rules_and_the_required_field_reach_the_model(config):
    model = FakeModel(reply(message("Vu.")))
    store, sid, rid, agent = setup(config, model, document=word_cir())
    agent.run(sid, rid)
    instructions = model.payloads[0]["instructions"]
    assert "Un article ne sert que s'il touche un travail décrit dans le dossier" in instructions
    assert "FIDÉLITÉ AU DOSSIER" in instructions and "article_links" in instructions
    [tool] = definitions(["propose_revision"])
    assert "article_links" in tool["parameters"]["required"]
    link = tool["parameters"]["$defs"]["ArticleLink"]
    assert link["required"] == ["article_id", "dossier_ids", "relation"]


def test_proposals_saved_before_the_links_existed_still_load(config):
    store = Store(config.data_dir)
    sid = store.create(1, "Ancienne conversation")["id"]
    store.add_revision(sid, "T_1", ["P2"], "a", "b", "c", [])
    with store.connect() as db:
        for column in ("links", "removed", "missing"):
            db.execute(f"ALTER TABLE revisions DROP COLUMN {column}")
    [revision] = Store(config.data_dir).revisions(sid)
    assert revision["links"] == revision["removed"] == revision["missing"] == [] and revision["proposed"] == "b"
