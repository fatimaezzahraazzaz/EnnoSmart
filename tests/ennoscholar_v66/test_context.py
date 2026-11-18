"""Regressions for accumulated readings exceeding the per-request context budget."""
import json
from types import SimpleNamespace

import pytest

from agents.EnnoScholarV66.agent import Agent
from agents.EnnoScholarV66.budget import BudgetExceeded, input_tokens
from agents.EnnoScholarV66.config import Config
from agents.EnnoScholarV66.context import archive_result, fit_context
from agents.EnnoScholarV66.documents import Documents
from agents.EnnoScholarV66.memory import Memory
from agents.EnnoScholarV66.tools import Tools


def payload(items):
    return {"model": "gpt-6.1-sol", "instructions": "Use actual evidence.", "input": items}


def test_old_history_is_removed_before_current_readings():
    prefix = {"role": "developer", "content": "Active memory"}
    question = {"role": "user", "content": "Compare the methods, with pages."}
    call = {"type": "function_call", "call_id": "read", "name": "read_article", "arguments": "{}"}
    output = {"type": "function_call_output", "call_id": "read", "output": "Actual evidence page 8"}
    request = payload([prefix, {"role": "user", "content": "old question"},
                       {"role": "assistant", "content": "Outdated history. " * 2000}, question, call, output])
    limit = input_tokens(payload([prefix, question, call, output])) + 50
    fitted, changed = fit_context(request, limit, {})
    assert changed and input_tokens(fitted) <= limit
    assert fitted["input"] == [prefix, question, call, output]
    assert len(request["input"]) == 6  # Do not mutate previous request snapshots.


def test_compacted_results_remain_exact_and_retrievable_without_search(tmp_path):
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    result = {"evidence": [{"id": "E_1234567890abcdef", "page": 12, "text": "Verified method. " * 3000}]}
    call = {"type": "function_call", "name": "read_article", "call_id": "read", "arguments": "{}"}
    summary = archive_result(memory, sid, "run", call, result)
    request = payload([{"role": "developer", "content": "Active memory"},
                       {"role": "user", "content": "Compare"}, call,
                       {"type": "function_call_output", "call_id": "read", "output": json.dumps(result)}])
    fitted, changed = fit_context(request, 3500, {"read": summary})
    assert changed and input_tokens(fitted) <= 3500
    assert fitted["input"][-2] == call
    index = json.loads(fitted["input"][-1]["output"])
    assert index["context_compacted"] and "E_1234567890abcdef" in index["references"]
    recovered = Tools(memory, Config(data_dir=tmp_path), sid).execute("recall", {
        "kind": "tool_results", "query": index["tool_result_id"], "offset": 0, "limit": 1})
    # Oversized archives are indexed instead of flooding the next request. The
    # exact original remains intact, with IDs exposed for targeted retrieval.
    assert recovered["items"][0]["content_omitted"]
    assert "E_1234567890abcdef" in recovered["items"][0]["available_ids"]
    assert memory.get(sid, index["tool_result_id"])["result"] == result
    other = memory.create(2)["id"]
    assert Tools(memory, Config(data_dir=tmp_path), other).execute("recall", {
        "kind": "tool_results", "query": index["tool_result_id"], "offset": 0, "limit": 1})["items"] == []


def test_oversized_opaque_chain_restarts_without_orphaned_calls():
    question = {"role": "user", "content": "Continue the comparison."}
    output = {"type": "function_call_output", "call_id": "read", "output": '{"evidence": "exact latest passage"}'}
    request = payload([{"role": "developer", "content": "Active notes"}, question,
        {"type": "reasoning", "encrypted_content": "0123456789abcdef" * 10000},
        {"type": "function_call", "call_id": "read", "name": "read_article", "arguments": "{}"}, output])
    request["tool_choice"] = "none"
    summary = json.dumps({"tool": "read_article", "tool_result_id": "T_saved"})
    fitted, changed = fit_context(request, 4000, {"read": summary})
    assert changed and input_tokens(fitted) <= 4000
    assert question in fitted["input"]
    assert all(not item.get("type") for item in fitted["input"])
    assert "exact latest passage" in json.dumps(fitted)
    assert "T_saved" in json.dumps(fitted)
    assert fitted["tool_choice"] == "none"


def test_irreducible_request_stops_before_billable_call():
    request = payload([{"role": "developer", "content": "Active memory"},
                       {"role": "user", "content": "unique request " * 20000}])
    with pytest.raises(BudgetExceeded, match="limite de contexte configurée"):
        fit_context(request, 4000, {})


def test_agent_compacts_between_batched_reads_and_keeps_all_proofs(tmp_path):
    config = Config(data_dir=tmp_path, web_enabled=False, max_input_tokens=14000, max_steps=5)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    aid = "A_1234567890abcdef"
    memory.put(sid, aid, "article", {"title": "Methods and experiments", "pdf_urls": [], "abstract": ""})
    text = ("Method: a Delaunay refinement criterion controls radius-edge ratios. "
            "Experiment: 16 cases were measured; this does not establish universality.\n") * 2000
    Documents(memory, config).attach(sid, aid, text.encode(), "method.txt")
    for _ in range(6):
        memory.message(sid, "user", "Previous question")
        memory.message(sid, "assistant", "Previous answer with background. " * 500)
    requests = []

    def respond(**request):
        requests.append(request)
        assert input_tokens(request) <= config.max_input_tokens
        assert any(i.get("role") == "user" and i.get("content") == "Compare actual methods" for i in request["input"])
        step = len(requests)
        if step <= 2:
            output = [{"type": "function_call", "name": "read_article", "call_id": f"read_{step}_{i}",
                       "arguments": json.dumps({"article_id": aid, "url": "", "query": "", "offset": (step-1)*12+i*6, "limit": 6})}
                      for i in range(2)]
        else:
            output = [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": "The comparison is conditional on the documented protocol."}]}]
        return {"status": "completed", "output": output, "usage": {"input_tokens": 100, "output_tokens": 50}}

    run = memory.start_run(sid, "Compare actual methods", config.model, 660)
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], {})
    assert final["status"] == "completed"
    assert len(requests) == 3
    assert any("Réorganisation" in event["label"] for event in final["events"])
    assert len(memory.resources(sid, "tool_result")) == 4
    assert len(memory.resources(sid, "evidence")) == 24
    assert len(memory.messages(sid)) == 14
