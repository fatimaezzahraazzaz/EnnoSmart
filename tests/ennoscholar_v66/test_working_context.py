"""Long conversations, batched vision, durable progress and reserved completion."""
import copy
import json
from types import SimpleNamespace

import pymupdf
import pytest

from agents.EnnoScholarV66.agent import Agent
from agents.EnnoScholarV66.budget import input_tokens
from agents.EnnoScholarV66.config import Config
from agents.EnnoScholarV66.context import fit_context, deduplicate_results, MEMORY_PREFIX, visible_texts
from agents.EnnoScholarV66.documents import Documents
from agents.EnnoScholarV66.memory import Memory, NotFound
from agents.EnnoScholarV66.progress import Progress, candidates
from agents.EnnoScholarV66.tools import Tools


def call(name, arguments, cid):
    return {"type": "function_call", "name": name, "arguments": json.dumps(arguments), "call_id": cid}


def message(text):
    return {"type": "message", "content": [{"type": "output_text", "text": text}]}


def result(output, inp=100, out=30):
    return {"status": "completed", "usage": {"input_tokens": inp, "output_tokens": out}, "output": output}


def client(callback):
    return SimpleNamespace(responses=SimpleNamespace(create=callback))


@pytest.fixture
def workspace(tmp_path):
    config = Config(data_dir=tmp_path, web_enabled=False, ocr_enabled=False, max_steps=10)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    tools = Tools(memory, config, sid)
    aid = tools.retain([{"title": "Calibration study", "authors": ["A. Author"], "doi": "10.1234/calibration"}])[0]["id"]
    with pymupdf.open() as pdf:
        for n in range(2):
            page = pdf.new_page()
            page.insert_text((50, 70), ("Experiments: baseline error 12.5 and method error 8.0 with 100 samples.\n" * 5))
        Documents(memory, config).attach(sid, aid, pdf.tobytes(), "study.pdf")
    eid = tools.documents.read(sid, aid, limit=1)["evidence"][0]["id"]
    return config, memory, sid, aid, eid


def images_in(payload):
    return [part for item in payload["input"] if isinstance(item.get("content"), list)
            for part in item["content"] if part.get("type") == "input_image"]


def test_large_active_memory_is_selected_without_truncating_primary_passages():
    proof = {"id": "E_1234567890abcdef", "source_id": "A_1234567890abcdef", "page": 11,
             "text": "Measured error is 1.25, not 125, under a fixed protocol. " * 70}
    memo = {"notes": [{"id": f"N_{n:016x}", "title": "Long old analysis", "text": "old interpretation " * 5000} for n in range(20)],
        "scientific_memory": {"source_ids": [proof["source_id"]], "evidence": [proof], "notes": []},
        "current_plan": {"id": "D_plan", "name": "Old manuscript", "body": "Old plan. " * 30000},
        "articles": [{"id": proof["source_id"], "title": "Relevant study", "retrieval": {"status": "available", "attempts": ["old error" * 1000]}}]}
    original = copy.deepcopy(memo)
    request = {"model": "gpt-6.1-sol", "instructions": "Use exact evidence.", "input": [
        {"role": "developer", "content": json.dumps(memo)},
        {"role": "user", "content": [{"type": "input_text", "text": "Compare precisely"},
            {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
            {"type": "input_image", "image_url": "data:image/png;base64,BBBB"}]}]}
    report = {}
    fitted, changed = fit_context(request, 30000, {}, memory=memo, report=report)
    packed = json.loads(fitted["input"][0]["content"].split(" : ", 1)[1])
    assert changed and input_tokens(fitted) <= 30000
    assert packed["scientific_memory"]["evidence"][0] == proof
    assert len(images_in(fitted)) == 2
    assert "body" not in packed["current_plan"]
    assert report["omitted"]["notes"] > 0
    assert memo == original


def test_opaque_chain_and_large_memory_fit_together_with_recent_exact_evidence():
    memo = {"notes": [{"id": "N_old", "title": "Old notes", "text": "old " * 50000}],
            "scientific_memory": {"source_ids": [], "evidence": []}}
    request = {"instructions": "Use evidence", "input": [{"role": "developer", "content": json.dumps(memo)},
        {"role": "user", "content": "Write the requested section"},
        {"type": "reasoning", "encrypted_content": "abcdef123456" * 20000},
        {"type": "function_call", "name": "read_article", "call_id": "read", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "read", "output": "Exact measured value: 8.0 on page 2."}]}
    fitted, _ = fit_context(request, 5000, {"read": json.dumps({"tool": "read_article", "tool_result_id": "T_saved"})}, memory=memo)
    assert input_tokens(fitted) <= 5000
    assert "Exact measured value" in json.dumps(fitted)
    assert not any(i.get("type") in {"function_call", "function_call_output"} for i in fitted["input"])


def test_duplicate_removal_retains_exact_tool_proof_and_ignores_index_only_outputs():
    proof = {"id": "E_1234567890abcdef", "page": 4, "text": "Exact error 1.25 under matched conditions. " * 40}
    memory = {"scientific_memory": {"evidence": [proof], "notes": []}}
    request = {"input": [{"role": "developer", "content": MEMORY_PREFIX + json.dumps(memory)},
        {"role": "user", "content": "Compare"}, {"type": "function_call_output", "call_id": "r", "output": json.dumps({"evidence": [proof]})}]}
    reduced, count = deduplicate_results(request)
    assert count == 1 and input_tokens(reduced) < input_tokens(request)
    assert proof["text"] in json.loads(reduced["input"][-1]["output"])["evidence"][0]["text"]
    assert json.loads(reduced["input"][0]["content"][len(MEMORY_PREFIX):])["scientific_memory"]["also_in_recent_results"] == [proof["id"]]
    index = copy.deepcopy(request)
    index["input"][-1]["output"] = json.dumps({"references": [proof["id"]], "context_compacted": True})
    kept, count = deduplicate_results(index)
    assert count == 0 and proof["text"] in json.loads(kept["input"][0]["content"][len(MEMORY_PREFIX):])["scientific_memory"]["evidence"][0]["text"]


def test_two_visuals_are_delivered_in_separate_requests_without_losing_the_second(workspace):
    config, memory, sid, aid, _ = workspace
    config = config.model_copy(update={"max_input_tokens": 26000})
    requests = []
    def respond(**payload):
        requests.append(copy.deepcopy(payload))
        assert input_tokens(payload) <= config.max_input_tokens
        if len(requests) == 1:
            return result([call("inspect_page", {"source_id": aid, "page": n}, f"page{n}") for n in (1, 2)])
        assert len(images_in(payload)) == 1
        return result([message("The supplied page is read. The results depend on the documented protocol.")])
    run = memory.start_run(sid, "Explain both original pages", config.model, 660)
    final = Agent(memory, config, client(respond)).run(sid, run["id"], {})
    assert final["status"] == "completed" and len(requests) == 3
    assert sum(len(images_in(p)) for p in requests) == 2
    assert all(m["model_seen"] for m in memory.resources(sid, "media"))
    assert Progress(memory, sid, run["id"]).read()["pending_visuals"] == []
    assert "data:image" not in json.dumps(memory.resources(sid, "work_checkpoint"))


def test_budget_keeps_a_local_receipt_without_paying_for_a_summary(workspace):
    config, memory, sid, _, _ = workspace
    config = config.model_copy(update={"max_turn_usd": .23})
    requests = []
    def respond(**payload):
        requests.append(payload)
        if len(requests) == 1:
            return result([call("save_progress", {"phase": "comparison", "summary": "The methods have been located.",
                "remaining_steps": ["Verify experimental comparators"], "refs": []}, "checkpoint")], inp=10000, out=12000)
        pytest.fail("An interruption receipt must not make a paid LLM call")
    run = memory.start_run(sid, "Deepen and compare", config.model, 660)
    final = Agent(memory, config, client(respond)).run(sid, run["id"], {})
    assert final["status"] == "partial" and len(requests) == 1
    assert final["usage"]["estimated_cost_usd"] <= config.max_turn_usd
    assert final["progress"]["remaining_steps"] == ["Verify experimental comparators"]
    assert "Verify experimental comparators" in final["answer"]


def test_resume_after_restart_retains_unseen_visuals_and_task_identity(workspace):
    config, memory, sid, aid, _ = workspace
    short = config.model_copy(update={"max_steps": 2})
    first_calls = []
    def first(**payload):
        first_calls.append(payload)
        if len(first_calls) == 1:
            return result([call("inspect_page", {"source_id": aid, "page": n}, f"page{n}") for n in (1, 2)])
        return result([message("The figures are saved but remain to be examined.")])
    old = memory.start_run(sid, "Examine the two figures", config.model, 660)
    partial = Agent(memory, short, client(first)).run(sid, old["id"], {})
    assert partial["status"] == "partial" and len(partial["progress"]["pending_visuals"]) == 2
    restarted = Memory(config.data_dir)
    calls = []
    def resume(**payload):
        calls.append(payload)
        if len(calls) == 1:
            assert old["id"] in payload["input"][0]["content"]
            return result([call("resume_work", {"run_id": old["id"]}, "resume")])
        assert len(images_in(payload)) == 2
        return result([message("Both original figures are now examined, with their limitations.")])
    new = restarted.start_run(sid, "Continue the interrupted analysis", config.model, 660)
    final = Agent(restarted, config, client(resume)).run(sid, new["id"], {})
    assert final["status"] == "completed"
    assert final["task_id"] == old["id"]
    assert Progress(restarted, sid, new["id"]).task_spent() == partial["usage"]["estimated_cost_usd"]
    assert candidates(restarted, sid) == []


def test_resuming_does_not_reset_the_task_spending_limit(workspace):
    config, memory, sid, _, _ = workspace
    config = config.model_copy(update={"max_task_usd": .30})
    old = memory.start_run(sid, "Long research", config.model, 660)
    Progress(memory, sid, old["id"]).save(objective="Long research", status="partial", remaining_steps=["Finish comparison"])
    memory.update_run(old["id"], status="partial", usage={"estimated_cost_usd": .28})
    requests = []
    def respond(**payload):
        requests.append(payload)
        assert len(requests) == 1  # No further paid request after adopting this task budget.
        return result([call("resume_work", {"run_id": old["id"]}, "resume")], inp=100, out=20)
    new = memory.start_run(sid, "Resume the research", config.model, 660)
    final = Agent(memory, config, client(respond)).run(sid, new["id"], {})
    assert final["status"] == "partial" and final["task_id"] == old["id"]
    assert memory.session_cost(sid) <= config.max_task_usd
    assert "Finish comparison" in final["answer"]


def test_resume_cannot_cross_owner_session_boundaries(workspace):
    config, memory, sid, _, _ = workspace
    old = memory.start_run(sid, "Private research", config.model, 660)
    Progress(memory, sid, old["id"]).save(objective="Private research", status="partial")
    memory.update_run(old["id"], status="partial")
    other = memory.create(2)["id"]
    current = memory.start_run(other, "Resume", config.model, 660)
    with pytest.raises(NotFound):
        Progress(memory, other, current["id"]).resume(old["id"])


def test_repeated_resume_preserves_original_task_and_budget(workspace):
    config, memory, sid, _, _ = workspace
    original = memory.start_run(sid, "Research", config.model, 660)
    Progress(memory, sid, original["id"]).save(status="partial", remaining_steps=["Review"])
    memory.update_run(original["id"], status="partial", usage={"estimated_cost_usd": .2})
    previous = original
    for cost in (.1, .05):
        current = memory.start_run(sid, "Continue", config.model, 660)
        checkpoint = Progress(memory, sid, current["id"])
        assert checkpoint.resume(previous["id"])["task_id"] == original["id"]
        assert checkpoint.read()["resumed_from"] == previous["id"]
        checkpoint.save(status="partial")
        memory.update_run(current["id"], status="partial", usage={"estimated_cost_usd": cost})
        previous = current
    assert checkpoint.task_spent() == pytest.approx(.3)


def test_review_accepts_own_document_versions_and_keeps_external_limits_separate(workspace):
    config, memory, sid, aid, _ = workspace
    run = memory.start_run(sid, "Review", config.model, 660)
    tools = Tools(memory, config, sid, run_id=run["id"])
    tools.execute("save_document", {"name": "Section", "kind": "section", "content": "Method discussion", "refs": [aid]})
    did = memory.documents(sid)[0]["id"]
    args = {"phase": "review", "summary": "Reviewed the saved version.", "remaining_steps": [],
            "limitations": ["Project starting date unknown"], "refs": [did, aid]}
    saved = tools.execute("save_progress", args)["progress"]
    assert saved["reviewed_documents"] == [did] and saved["refs"] == [aid]
    assert saved["limitations"] and not saved["remaining_steps"]
    other = memory.create(2)["id"]
    foreign_run = memory.start_run(other, "Review", config.model, 660)
    with pytest.raises(NotFound):
        Tools(memory, config, other, run_id=foreign_run["id"]).execute("save_progress", args)


def test_resume_adopts_pending_writing_without_rewriting_saved_sections(workspace):
    config, memory, sid, aid, _ = workspace
    old = memory.start_run(sid, "Write", config.model, 660)
    tools = Tools(memory, config, sid, run_id=old["id"])
    tools.execute("save_document", {"name": "Plan", "kind": "outline", "content": "Methods then Results", "refs": [aid]})
    tools.execute("prepare_writing", {"outline_name": "Plan", "sections": [{"name": n, "source_ids": [aid]} for n in ["Methods", "Results"]]})
    tools.execute("save_document", {"name": "Methods", "kind": "section", "content": "Saved scientific argument.", "refs": [aid]})
    Progress(memory, sid, old["id"]).save(status="partial")
    memory.update_run(old["id"], status="partial")
    before = memory.documents(sid)
    current = memory.start_run(sid, "Continue", config.model, 660)
    saved = Progress(memory, sid, current["id"]).resume(old["id"])
    assert saved["writing"]["run_id"] == current["id"]
    assert saved["writing"]["pending"] == ["Results"]
    assert memory.documents(sid) == before


@pytest.mark.parametrize("name", ["read_document", "recall"])
def test_tool_errors_are_archived_and_available_after_restart(workspace, name):
    config, memory, sid, _, _ = workspace
    calls = []
    def respond(**payload):
        calls.append(payload)
        if len(calls) == 1:
            return result([{"type": "function_call", "name": name, "arguments": "{broken", "call_id": "bad"}])
        return result([message("The failed request is recorded; no document was modified.")])
    run = memory.start_run(sid, "Read", config.model, 660)
    Agent(memory, config, client(respond)).run(sid, run["id"], {})
    saved = Progress(Memory(config.data_dir), sid, run["id"]).read()["tool_results"][-1]
    assert saved["error"] == "JSONDecodeError" and saved["tool_result_id"]
    assert memory.get(sid, saved["tool_result_id"])["result"]["error"] == "JSONDecodeError"


def test_unfinished_analysis_cannot_be_declared_complete(workspace):
    config, memory, sid, _, _ = workspace
    calls = []
    def respond(**payload):
        calls.append(payload)
        if len(calls) == 1:
            return result([call("save_progress", {"phase": "comparison", "summary": "Methods located.",
                "remaining_steps": ["Read the experimental protocol"], "refs": []}, "progress")])
        return result([message("The work is complete.")])
    run = memory.start_run(sid, "Deepen the analysis", config.model, 660)
    final = Agent(memory, config, client(respond)).run(sid, run["id"], {})
    assert final["status"] == "partial"
    assert any("Read the experimental protocol" in warning for warning in final["warnings"])


def test_large_project_context_remains_retrievable_as_exact_ordered_fragments(workspace):
    config, memory, _, _, _ = workspace
    value = "Critical geometry constraint. " * 850
    sid = memory.create(1, context={"geometry": value})["id"]
    tools = Tools(memory, config, sid)
    found = tools.execute("recall", {"kind": "context", "query": "geometry", "offset": 0, "limit": 15})
    assert len(found["items"]) > 1
    joined = "".join(item["text"] for item in sorted(found["items"], key=lambda x: x["start"]))
    assert json.loads(joined) == value


def test_an_unfinished_old_manuscript_does_not_override_a_new_question(workspace):
    config, memory, sid, aid, _ = workspace
    old = memory.start_run(sid, "Old manuscript", config.model, 660)
    tools = Tools(memory, config, sid, run_id=old["id"])
    tools.execute("save_document", {"name": "Old plan", "kind": "outline", "content": "1. Old section", "refs": [aid]})
    tools.execute("prepare_writing", {"outline_name": "Old plan", "sections": [{"name": "Old section", "source_ids": [aid]}]})
    memory.update_run(old["id"], status="partial")
    other = tools.retain([{"title": "Unrelated spectroscopy", "doi": "10.1234/other"}])[0]["id"]
    current = memory.start_run(sid, "Explain unrelated spectroscopy", config.model, 660)
    memo = Agent(memory, config).context(sid, "Explain unrelated spectroscopy", run_id=current["id"])
    assert memo["writing_active"] is False
    assert memo["scientific_memory"]["source_ids"] == [other]


def test_long_writing_keeps_plan_continuity_exact_proofs_and_review_checkpoint(workspace):
    config, memory, sid, aid, eid = workspace
    for n in range(12):
        memory.put(sid, f"N_{n:016x}", "note", {"title": "Historical unrelated notes", "text": "Historical discussion. " * 6000, "refs": []})
        memory.message(sid, "assistant", "Old manuscript text. " * 1200)
    tools = Tools(memory, config, sid)
    names = ["Methods", "Robustness", "Quality"]
    tools.execute("save_document", {"name": "Plan", "kind": "outline", "content": "1. Methods\n2. Robustness\n3. Quality", "refs": [aid]})
    calls = []
    def respond(**payload):
        calls.append(copy.deepcopy(payload))
        assert input_tokens(payload) <= config.max_input_tokens
        step = len(calls)
        if step == 1:
            return result([call("prepare_writing", {"outline_name": "Plan", "sections": [{"name": n, "source_ids": [aid]} for n in names]}, "prepare")])
        memo = json.loads(payload["input"][0]["content"].split(" : ", 1)[1])
        if step <= 4:
            assert memo["writing"]["active_section"]["name"] == names[step - 2]
            assert "12.5" in visible_texts(payload)[eid]
            if step > 2:
                assert memo["completed_sections"][0]["name"] == names[0]
            return result([call("save_document", {"name": names[step - 2], "kind": "section", "content":
                f"The baseline error is 12.5 and the method error is 8.0 on 100 samples [{eid}]. Conditions limit the comparison.", "refs": []}, "save" + str(step))])
        if step == 5:
            assert memo["writing"]["complete"]
            return result([call("save_progress", {"phase": "review", "summary": "Sections use the same protocol; no conflicting numerical claim identified in this test.", "remaining_steps": [], "refs": [eid]}, "review")])
        return result([message("The sections are saved; the review and scientific limits are recorded.")])
    run = memory.start_run(sid, "Write the detailed state of the art from the saved plan", config.model, 660)
    final = Agent(memory, config, client(respond)).run(sid, run["id"], {})
    assert final["status"] == "completed" and final["writing"]["complete"]
    assert final["progress"]["phase"] == "review"
    assert len([d for d in memory.documents(sid) if d["kind"] == "section"]) == 3
    assert len(memory.resources(sid, "note")) == 12  # Scientific memory was not erased to fit.
