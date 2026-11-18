"""Long writing, actual persistence, plan revisions, restart and honest completion."""
import json
from types import SimpleNamespace

import pytest

from agents.EnnoScholarV66.agent import Agent
from agents.EnnoScholarV66.config import Config
from agents.EnnoScholarV66.context import visible_texts
from agents.EnnoScholarV66.documents import Documents
from agents.EnnoScholarV66.memory import Memory, NotFound
from agents.EnnoScholarV66.service import Service
from agents.EnnoScholarV66.tools import Tools
from agents.EnnoScholarV66.writing import Writing


@pytest.fixture
def workspace(tmp_path):
    config = Config(data_dir=tmp_path, web_enabled=False, max_steps=10)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    tools = Tools(memory, config, sid)
    aid = tools.retain([{"title": "Conditional refinement", "doi": "10.1234/proof"}])[0]["id"]
    Documents(memory, config).attach(sid, aid, ("Method uses refinement. Experiments: 16 models, "
        "12 seconds on 8 threads. Limit: thin parts not evaluated. " * 10).encode(), "paper.txt")
    eid = tools.execute("read_article", {"article_id": aid, "url": "", "query": "", "offset": 0, "limit": 1})["evidence"][0]["id"]
    tools.execute("save_document", {"name": "Current plan", "kind": "outline", "content": "1. Robustness\n2. Quality\n3. Cost", "refs": [aid]})
    return config, memory, sid, tools, aid, eid


def prepare(tools, aid, names):
    return tools.execute("prepare_writing", {"outline_name": "Current plan", "sections": [{"name": name, "source_ids": [aid]} for name in names]})


def save(tools, name, eid, body="A verified comparison"):
    return tools.execute("save_document", {"name": name, "kind": "section", "content": f"{body} [{eid}].", "refs": []})


def result(output):
    return {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 40}, "output": output}


def call(name, arguments, cid):
    return {"type": "function_call", "name": name, "call_id": cid, "arguments": json.dumps(arguments)}


def text(value):
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": value}]}


def test_resume_uses_actual_saved_sections_after_restart(workspace):
    config, memory, sid, tools, aid, eid = workspace
    prepare(tools, aid, ["Robustness", "Quality", "Cost"])
    first = save(tools, "Robustness", eid)
    restarted = Tools(Memory(config.data_dir), config, sid, run_id="new-run")
    resumed = prepare(restarted, aid, ["Robustness", "Quality", "Cost"])["writing"]
    assert resumed["sections"][0]["saved_id"] == first["saved"]
    assert resumed["pending"] == ["Quality", "Cost"]
    assert resumed["active_section"]["name"] == "Quality"
    assert not resumed["complete"]
    subset = prepare(restarted, aid, ["Quality", "Cost"])["writing"]
    assert [s["name"] for s in subset["sections"]] == ["Robustness", "Quality", "Cost"]
    assert subset["sections"][0]["saved_id"] == first["saved"]


def test_identical_save_is_idempotent_but_revision_preserves_old_text(workspace):
    _, memory, sid, tools, aid, eid = workspace
    prepare(tools, aid, ["Robustness"])
    first = save(tools, "Robustness", eid)
    second = save(tools, "Robustness", eid)
    assert first["saved"] == second["saved"]
    third = save(tools, "Robustness", eid, "Revised comparison")
    assert third["saved"] != first["saved"]
    assert len([d for d in memory.documents(sid) if d["kind"] == "section"]) == 2
    assert Writing(memory, sid).state()["sections"][0]["saved_id"] == third["saved"]


def test_plan_revision_invalidates_old_completion_and_export(workspace):
    config, memory, sid, tools, aid, eid = workspace
    prepare(tools, aid, ["Robustness", "Quality"])
    save(tools, "Robustness", eid)
    save(tools, "Quality", eid)
    assert Writing(memory, sid).state()["complete"]
    tools.execute("save_document", {"name": "Current plan", "kind": "outline", "content": "1. Quality\n2. Robustness", "refs": [aid]})
    assert Writing(memory, sid).state()["outdated_plan"]
    service = Service(config)
    try:
        with pytest.raises(ValueError, match="plan a changé"):
            service.export(1, sid)
    finally:
        service.close()
    assert prepare(tools, aid, ["Quality", "Robustness"])["writing"]["pending"] == ["Quality", "Robustness"]


def test_export_follows_scope_order_and_labels_partial_work(workspace):
    config, memory, sid, tools, aid, eid = workspace
    save(tools, "Unrelated old draft", eid)
    prepare(tools, aid, ["Robustness", "Quality"])
    save(tools, "Quality", eid, "Quality content")
    service = Service(config)
    try:
        partial = service.export(1, sid)
        assert "Brouillon partiel" in partial and "Unrelated old draft" not in partial
        save(tools, "Robustness", eid, "Robustness content")
        full = service.export(1, sid)
        assert "Brouillon partiel" not in full
        assert full.index("# Robustness\n") < full.index("# Quality\n")
        assert "10.1234/proof" in full and eid in full
    finally:
        service.close()


def test_cross_session_scope_and_duplicate_names_are_rejected(workspace):
    config, memory, sid, tools, aid, _ = workspace
    other = memory.create(2)["id"]
    private = Tools(memory, config, other).retain([{"title": "Private study", "doi": "10.1234/private"}])[0]["id"]
    with pytest.raises(NotFound):
        prepare(tools, private, ["Private"])
    with pytest.raises(ValueError, match="distincts"):
        prepare(tools, aid, ["Duplicate", "Duplicate"])
    assert Writing(memory, sid).state() is None


def test_false_done_response_is_partial_when_sections_were_not_saved(workspace):
    config, memory, sid, _, aid, _ = workspace
    requests = []
    def respond(**payload):
        requests.append(payload)
        if len(requests) == 1:
            return result([call("prepare_writing", {"outline_name": "Current plan", "sections": [{"name": "Robustness", "source_ids": [aid]}]}, "prepare")])
        return result([text("Everything is finished and saved.")])
    run = memory.start_run(sid, "Write and save", config.model, 660)
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], {})
    assert final["status"] == "partial"
    assert final["writing"]["pending"] == ["Robustness"]
    assert any("restant à sauvegarder" in w for w in final["warnings"])


def test_five_sections_use_exact_proofs_and_save_progressively(workspace):
    config, memory, sid, _, aid, eid = workspace
    names = ["Representation", "Details", "Robustness", "Quality", "Cost"]
    requests = []
    def respond(**payload):
        requests.append(payload)
        step = len(requests)
        if step == 1:
            return result([call("prepare_writing", {"outline_name": "Current plan", "sections": [{"name": n, "source_ids": [aid]} for n in names]}, "prepare")])
        memo = json.loads(payload["input"][0]["content"].split(" : ", 1)[1])
        if step <= 6:
            section = names[step - 2]
            assert memo["writing"]["active_section"]["name"] == section
            assert "12 seconds on 8 threads" in visible_texts(payload)[eid]
            assert len([d for d in memory.documents(sid) if d["kind"] == "section"]) == step - 2
            return result([call("save_document", {"name": section, "kind": "section", "content":
                f"The measured runtime is 12 seconds on 8 threads for 16 models [{eid}]. Thin parts remain untested; "
                "this is not evidence of failure. Different protocols cannot establish general superiority.", "refs": []}, section)])
        assert memo["writing"]["complete"]
        return result([text("The five sections are saved. Scientific limits remain explicit.")])
    run = memory.start_run(sid, "Write five detailed sections and save each", config.model, 660)
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], {})
    assert final["status"] == "completed"
    assert final["writing"]["complete"]
    assert len(requests) == 7
    assert [d["name"] for d in memory.documents(sid) if d["kind"] == "section"] == names


def test_interruption_keeps_saved_section_and_next_run_resumes(workspace):
    config, memory, sid, tools, aid, eid = workspace
    run = memory.start_run(sid, "Write all sections", config.model, 660)
    tools.run_id = run["id"]
    prepare(tools, aid, ["Robustness", "Quality"])
    save(tools, "Robustness", eid)
    memory.update_run(run["id"], status="interrupted")
    next_run = memory.start_run(sid, "Resume missing sections", config.model, 660)
    requests = []
    def respond(**payload):
        requests.append(payload)
        if len(requests) == 1:
            return result([call("prepare_writing", {"outline_name": "Current plan", "sections": [{"name": n, "source_ids": [aid]} for n in ["Robustness", "Quality"]]}, "prepare")])
        if len(requests) == 2:
            return result([call("save_document", {"name": "Quality", "kind": "section", "content": f"Measured conditions [{eid}].", "refs": []}, "save")])
        return result([text("Resumed and saved.")])
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, next_run["id"], {})
    assert final["status"] == "completed" and final["writing"]["complete"]
    assert len([d for d in memory.documents(sid) if d["name"] == "Robustness"]) == 1


def test_direct_save_of_missing_section_adopts_existing_checkpoint(workspace):
    config, memory, sid, tools, aid, eid = workspace
    prepare(tools, aid, ["Robustness", "Quality"])
    save(tools, "Robustness", eid)
    run = memory.start_run(sid, "Resume the missing section", config.model, 660)
    calls = []
    def respond(**payload):
        calls.append(payload)
        if len(calls) == 1:
            return result([call("save_document", {"name": "Quality", "kind": "section", "content": f"Conditions [{eid}].", "refs": []}, "save")])
        return result([text("Saved.")])
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], {})
    assert final["status"] == "completed" and final["writing"]["complete"]
    assert final["writing"]["run_id"] == run["id"]
    assert any(item.get("role") == "user" and item.get("content") == "Resume the missing section" for item in calls[1]["input"])
    assert not any(item.get("type") in {"function_call", "function_call_output"} for item in calls[1]["input"])


def test_saved_work_is_not_reported_partial_on_last_receipt_call(workspace):
    config, memory, sid, _, aid, eid = workspace
    config = config.model_copy(update={"max_steps": 3})
    calls = []
    def respond(**payload):
        calls.append(payload)
        if len(calls) == 1:
            return result([call("prepare_writing", {"outline_name": "Current plan", "sections": [{"name": "Robustness", "source_ids": [aid]}]}, "prepare")])
        if len(calls) == 2:
            return result([call("save_document", {"name": "Robustness", "kind": "section", "content": f"Supported statement [{eid}].", "refs": []}, "save")])
        return result([text("The requested section is saved.")])
    run = memory.start_run(sid, "Write and save one part", config.model, 660)
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], {})
    assert final["status"] == "completed" and final["writing"]["complete"]
    assert final["warnings"] == []
