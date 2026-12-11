"""Test of 2026-12-10 on a real dossier: asked to « renforcer », the agent dropped content without saying so."""
from agents.EnnoAmeliorationV2.tools import definitions, dropped, key_terms
from tests.ennoamelioration_v2.doubles import FakeModel, call, message, reply
from tests.ennoamelioration_v2.test_agent import setup

ORIGINAL = ("Manque de robustesse des approches profondes (ATHENATEST, A3Test), voir l'Annexe 1.6.1.1.\n"
            "Wang et al. obtiennent 8 000 tokens et un R² de 0,967 avec le Chain-of-Thought et les LLMs.\n"
            "LIMITES DES MÉTHODES DE RÉFÉRENCE ACTUELLES")
PASTED = {"paragraph_ids": [], "original": ORIGINAL, "explanation": "Synthèse recentrée.", "reference_ids": [],
          "article_links": []}


def test_the_key_terms_of_a_passage():
    assert key_terms(ORIGINAL) == ["ATHENATEST", "A3Test", "Annexe 1.6.1.1", "Chain-of-Thought", "LLMs", "Wang",
                                   "8000", "0,967"]  # the heading in capitals is skipped


def test_rewording_is_not_a_removal():
    rewritten = ("Les approches ATHENATEST et A3Test (annexe 1.6.1.1) restent peu robustes. Selon Wang et al., "
                 "le CoT atteint 8000 tokens et 0,967 avec un LLM.")
    assert dropped(ORIGINAL, rewritten, []) == []
    assert dropped(ORIGINAL, "Les approches profondes restent peu robustes.", ["ATHENATEST et A3Test : hors sujet"]) == [
        "Annexe 1.6.1.1", "Chain-of-Thought", "LLMs", "Wang", "8000", "0,967"]


def test_what_disappears_is_shown_under_the_card_and_told_to_the_agent(config):
    silent = {**PASTED, "proposed": "Les approches profondes restent peu robustes (Wang et al., 8 000 tokens, 0,967).",
              "removed": ["Chain-of-Thought et LLMs : hors du périmètre des travaux"]}
    complete = {**PASTED, "proposed": ORIGINAL.replace("Manque", "Absence"), "removed": []}
    model = FakeModel(reply(call("propose_revision", silent, "c1"), call("propose_revision", complete, "c2")),
                      reply(message("Deux propositions.")))
    store, sid, rid, agent = setup(config, model, text="Renforce ce passage : " + ORIGINAL)
    agent.run(sid, rid)

    first, second = model.tool_outputs(1)
    assert first["absent_sans_etre_dans_removed"] == ["ATHENATEST", "A3Test", "Annexe 1.6.1.1"]
    assert "Dis-le dans ta réponse" in first["notice"]
    assert "absent_sans_etre_dans_removed" not in second and "error" not in second
    one, two = store.revisions(sid)
    assert one["removed"] == ["Chain-of-Thought et LLMs : hors du périmètre des travaux"]
    assert one["missing"] == ["ATHENATEST", "A3Test", "Annexe 1.6.1.1"]
    assert two["removed"] == two["missing"] == []


def test_the_rule_and_the_field_reach_the_model(config):
    model = FakeModel(reply(message("Vu.")))
    store, sid, rid, agent = setup(config, model)
    agent.run(sid, rid)
    assert "tu gardes tout ce qu'il contient" in model.payloads[0]["instructions"]
    [tool] = definitions(["propose_revision"])
    assert "removed" in tool["parameters"]["required"]
