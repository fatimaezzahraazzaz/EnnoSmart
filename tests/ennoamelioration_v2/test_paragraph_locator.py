"""Consultant feedback 2026-12-11: « P185 » means nothing in Word; give the part and the first words."""
import pytest

from tests.ennoamelioration_v2.doubles import FakeModel, message, reply, word_cir
from tests.ennoamelioration_v2.test_agent import setup


@pytest.mark.parametrize("mode", ["amelioration", "expert"])
def test_both_modes_tell_the_agent_to_locate_paragraphs_by_part_and_first_words(config, mode):
    model = FakeModel(reply(message("Vu.")))
    store, sid, rid, agent = setup(config, model, document=word_cir(), mode=mode)
    agent.run(sid, rid)
    instructions = model.payloads[0]["instructions"]
    assert "RENVOYER À UN PARAGRAPHE DU CIR" in instructions
    assert "**2.3 Démarche expérimentale** — « Les mesures réalisées en juillet sur les » [P185]" in instructions
    assert "recherche de Word" in instructions and "Jamais d'identifiant seul" in instructions
    # The agent gets what it needs to do it: each part of the plan with its paragraph range, and the texts.
    context = str(model.payloads[0]["input"])
    assert '"outline"' in context and '"from": "P' in context
