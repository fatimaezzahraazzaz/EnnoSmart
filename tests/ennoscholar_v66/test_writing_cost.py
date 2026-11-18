"""Cost regressions: preserve fresh readings, batch review and factual stop reports."""
import json
from types import SimpleNamespace

import httpx
import pytest
from openai import APITimeoutError

from agents.EnnoScholarV66.agent import Agent
from agents.EnnoScholarV66.budget import input_tokens
from agents.EnnoScholarV66.config import Config
from agents.EnnoScholarV66.context import archive_result, fit_context, visible_texts, working_limit, MEMORY_PREFIX, RESULT_PREFIX
from agents.EnnoScholarV66.memory import Memory
from agents.EnnoScholarV66.progress import Progress
from agents.EnnoScholarV66.tools import Tools, definitions


@pytest.mark.parametrize("finish_revision", [True, False])
def test_selected_section_and_two_numbered_sources_survive_compact_retry(tmp_path, monkeypatch, finish_revision):
    monkeypatch.setattr("agents.EnnoScholarV66.agent.time.sleep", lambda _: None)
    config = Config(data_dir=tmp_path, web_enabled=False)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    tools = Tools(memory, config, sid)
    articles = tools.retain([{"title": f"Study {i}", "doi": f"10.1234/section{i}"} for i in (1, 2, 3)])
    ids = [a["id"] for a in articles]
    for i, aid in enumerate(ids, 1):
        memory.put(sid, f"E_{i:016x}", "evidence", {"source_id": aid, "text": f"Exact paper {i} result under its own protocol."})
    project_quote = "E_1234567890123456"
    memory.put(sid, project_quote, "evidence", {"source_type": "project", "text": "Observed project metric 53/80 to 74/80."})
    old = tools.execute("save_document", {"name": "3. Préservation", "kind": "section",
        "content": "Exact original section body.", "refs": ids})["saved"]
    tools.execute("save_document", {"name": "2. Autre section", "kind": "section",
        "content": "Unrelated section content.", "refs": []})
    for _ in range(3):
        memory.message(sid, "assistant", "Earlier unrelated narrative. " * 170)
    memory.message(sid, "assistant", "\n".join(f"### {i}. Article [{aid}]" for i, aid in enumerate(ids, 1)))
    memory.message(sid, "assistant", "Le modèle a dépassé le délai de réponse.")
    question = "Je retiens les articles 1 et 3. Approfondis uniquement la section 3."
    if not finish_revision:
        question += " Après la sauvegarde, résume aussi ce qui reste à vérifier."
    run = memory.start_run(sid, question, config.model, 660)
    requests = []

    def respond(**payload):
        requests.append(payload)
        step = len(requests)
        if step <= 2:
            memo = json.loads(payload["input"][0]["content"].removeprefix(MEMORY_PREFIX))
            assert memo["focus_sources"] == [ids[0], ids[2]]
            texts = visible_texts(payload)
            assert texts[old] == "Exact original section body."
            assert texts[project_quote] == "Observed project metric 53/80 to 74/80."
            assert "Exact paper 1" in texts["E_0000000000000001"] and "Exact paper 3" in texts["E_0000000000000003"]
            assert "E_0000000000000002" not in texts
        if step == 1:
            assert input_tokens(payload) <= 20000
            raise APITimeoutError(request=httpx.Request("POST", "https://api.example.invalid/responses"))
        if step == 2:
            assert input_tokens(payload) <= input_tokens(requests[0])
            assert payload["max_output_tokens"] < requests[0]["max_output_tokens"]
            assert payload["reasoning"]["effort"] == "low"
            output = [{"type": "function_call", "name": "save_document", "call_id": "save",
                "arguments": json.dumps({"name": "3. Préservation", "kind": "section",
                    "content": "Révision scientifique ciblée.", "refs": [ids[0], ids[2], project_quote],
                    "finish_revision": finish_revision})}]
        else:
            output = [{"type": "message", "content": [{"type": "output_text", "text": "Il reste à vérifier le protocole."}]}]
        return {"status": "completed", "output": output, "usage": {"input_tokens": 100, "output_tokens": 50}}

    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], {})
    assert final["status"] == "completed" and final["retry_count"] == 1
    assert final["usage"]["unconfirmed_cost_reserve_usd"] > 0
    if finish_revision:
        assert len(requests) == 2 and final["progress"]["revision"]["previous_id"] == old
        assert "version précédente" in final["answer"]
    else:
        assert len(requests) == 3 and "vérifier le protocole" in final["answer"]
    docs = memory.documents(sid)
    assert [d["name"] for d in docs].count("2. Autre section") == 1
    assert [d["name"] for d in docs].count("3. Préservation") == 2


def test_free_analysis_has_one_retry_on_provider_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr("agents.EnnoScholarV66.agent.time.sleep", lambda _: None)
    config = Config(data_dir=tmp_path, web_enabled=False)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    run = memory.start_run(sid, "Explique les limites de cette méthode.", config.model, 660)
    requests = []

    def respond(**payload):
        requests.append(payload)
        raise APITimeoutError(request=httpx.Request("POST", "https://api.example.invalid/responses"))

    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], {})
    assert len(requests) == 2 and final["status"] == "failed"
    assert final["warnings"][0].startswith("Le modèle a dépassé le délai")
    assert memory.session_cost(sid) == 0
    assert memory.session_cost(sid, include_unconfirmed=True) == final["usage"]["unconfirmed_cost_reserve_usd"] > 0


@pytest.mark.parametrize("mode", ["express", "diag"])
def test_direct_writing_saves_plan_and_reserves_sections_after_duplicate_read(tmp_path, monkeypatch, mode):
    config = Config(data_dir=tmp_path, web_enabled=False, writing_research_steps=2)
    memory = Memory(tmp_path)
    context = {"mode": mode}
    sid = memory.create(1, context=context)["id"]
    eid = "E_1234567890123456"
    aid = Tools(memory, config, sid).retain([{"title": "Relevant study", "doi": "10.1234/relevant"}])[0]["id"]
    memory.put(sid, eid, "evidence", {"source_id": aid, "text": "Exact result 110/120 under documented conditions."})
    if mode == "diag":
        memory.put(sid, "E_2345678901234567", "evidence",
            {"source_type": "project", "source_role": "project_evidence", "text": "Separate Diag result with its provenance."})
    names = ["Robustesse", "Fidélité", "Comparaison", "Insuffisances"]
    question = "Rédige un état de l’art CIR pour les deux verrous, en quatre sections maximum, dont les insuffisances à la fin."
    requests, reads = [], []
    execute = Tools.execute

    def track(self, name, args):
        if name == "recall":
            reads.append(args)
        return execute(self, name, args)

    monkeypatch.setattr(Tools, "execute", track)

    def respond(**payload):
        requests.append(payload)
        step = len(requests)
        available = {t.get("name") for t in payload["tools"]}
        if step == 1:
            action = ("prepare_writing", {"outline_name": "Plan CIR", "resume": False,
                "outline_content": "\n".join(f"{i}. {name}" for i, name in enumerate(names, 1)),
                "sections": [{"name": name, "source_ids": []} for name in names]})
        elif step in {2, 3}:
            assert any(d["kind"] == "outline" for d in memory.documents(sid))
            if mode == "diag":
                assert "Separate Diag result with its provenance." in str(payload["input"])
            action = ("recall", {"kind": "evidence", "query": "", "ids": [eid], "limit": 1, "offset": 0})
        elif 4 <= step <= 8:
            name = names[max(0, step - 5)]
            if step in {4, 5}:
                assert available == {"save_document"} and payload["tool_choice"] == "required"
                assert "Exact result 110/120" in str(payload["input"])
                assert f"SECTION ACTIVE À RÉDIGER ET SAUVEGARDER : {name}" in payload["instructions"]
            else:
                assert "search_papers" in available
                assert "Exact result 110/120" in str(payload["input"])
            if step == 5:
                assert len(memory.documents(sid)) == 1
                assert "Corrige le rejet précédent" in payload["instructions"]
                assert "BROUILLON MÉLANGÉ" not in str(payload["input"])
            content = (f"## 1. {names[0]}\nBROUILLON MÉLANGÉ\n\n## 2. {names[1]}\nCorps."
                       if step == 4 else f"Résultat et limites [{eid}].")
            action = ("save_document", {"kind": "section", "name": name, "content": content, "refs": []})
        else:
            return {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 50}, "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "Quatre sections sauvegardées."}]}]}
        assert action[0] in available
        return {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 50}, "output": [
            {"type": "function_call", "name": action[0], "arguments": json.dumps(action[1]), "call_id": str(step)}]}

    run = memory.start_run(sid, question, config.model, 660)
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], context)
    assert len(reads) == 1
    assert final["status"] == "completed" and final["writing"]["complete"]
    assert [s["name"] for s in final["writing"]["sections"]] == names
    assert len(memory.documents(sid)) == 5


def test_soft_window_removes_opaque_history_before_fresh_exact_readings(tmp_path):
    config = Config(data_dir=tmp_path)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    body = "A precise comparison with the same protocol and measured error 1.25. " * 800
    call = {"type": "function_call", "name": "read_document", "call_id": "review", "arguments": '{}'}
    result = {"id": "D_12345678901234567890", "name": "Methods", "body": body}
    summary = archive_result(memory, sid, "run", call, result)
    payload = {"instructions": "Use exact texts", "input": [{"role": "developer", "content": "memory"},
        {"role": "user", "content": "Review this section"},
        {"type": "reasoning", "encrypted_content": "opaque123456789" * 18000}, call,
        {"type": "function_call_output", "call_id": "review", "output": json.dumps(result)}]}
    before = input_tokens(payload)
    report = {}
    fitted, _ = fit_context(payload, working_limit(payload, config), {"review": summary}, memory={}, report=report)
    assert before > config.working_input_tokens
    assert input_tokens(fitted) <= config.working_input_tokens
    assert report["chain_rebuilt"]
    assert body in str(fitted)
    assert not any(i.get("type") == "reasoning" for i in fitted["input"])


def test_grouped_section_review_returns_exact_versions_and_is_bounded(tmp_path):
    memory = Memory(tmp_path)
    config = Config(data_dir=tmp_path)
    sid = memory.create(1)["id"]
    tools = Tools(memory, config, sid)
    names = ["Methods", "Results", "Limits"]
    for n in names:
        tools.execute("save_document", {"name": n, "kind": "section", "content": n + " exact argument. " * 2000, "refs": []})
    read = tools.execute("read_document", {"name": "", "names": names})
    assert len(read["documents"]) == 2 and read["remaining_names"] == ["Limits"]
    assert all(d["body"].startswith(d["name"]) for d in read["documents"])
    rest = tools.execute("read_document", {"name": "", "names": read["remaining_names"]})
    assert rest["documents"][0]["name"] == "Limits" and not rest["remaining_names"]


def test_archive_directory_cannot_displace_a_fresh_reading():
    summaries = {str(i): json.dumps({"tool": "recall", "arguments": {"query": "old directory " * 350}, "references": []}) for i in range(8)}
    exact = "EXACT measured error 1.25 under the documented protocol. " * 350
    payload = {"instructions": "Use the evidence", "input": [{"role": "developer", "content": "memory"},
        {"role": "user", "content": "Compare"}, {"type": "reasoning", "encrypted_content": "opaque " * 20000},
        {"type": "function_call", "name": "recall", "arguments": "{}", "call_id": "new"},
        {"type": "function_call_output", "call_id": "new", "output": json.dumps({"evidence": exact})}]}
    fitted, _ = fit_context(payload, 12000, summaries, memory={"initial_context": {"project": "constraint " * 3000}})
    assert input_tokens(fitted) <= 12000
    assert exact in str(fitted)


def test_rebuilt_exact_readings_survive_the_next_context_rebuild():
    first = {"id": "E_1234567890123456", "text": "FIRST exact experiment. " * 900}
    second = {"id": "E_abcdef1234567890", "text": "SECOND exact experiment. " * 900}
    request = {"instructions": "Use the exact readings", "input": [
        {"role": "developer", "content": "memory"}, {"role": "user", "content": "Compare"},
        {"role": "developer", "content": RESULT_PREFIX + json.dumps(first)},
        {"type": "reasoning", "encrypted_content": "opaque " * 20000},
        {"type": "function_call_output", "call_id": "new", "output": json.dumps(second)}]}
    fitted, _ = fit_context(request, 12000, {}, memory={"initial_context": {"project": "constraint " * 5000}})
    assert first["text"] in str(fitted) and second["text"] in str(fitted)
    assert input_tokens(fitted) <= 12000


def test_local_budget_receipt_counts_only_current_saved_sections_and_uses_file_facts(tmp_path):
    import pymupdf
    config = Config(data_dir=tmp_path, web_enabled=False, max_turn_usd=.000001)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    tools = Tools(memory, config, sid)
    aid = tools.retain([{"title": "Study X", "doi": "10.1234/cost"}])[0]["id"]
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((50, 70), "Measured error 1.25 under a fixed protocol. " * 3)
        tools.documents.attach(sid, aid, pdf.tobytes(), "study.pdf")
    tools.documents.read(sid, aid, limit=1)
    tools.execute("save_document", {"name": "Plan", "kind": "outline", "content": "Methods; Cost", "refs": [aid]})
    tools.execute("save_document", {"name": "Cost", "kind": "section", "content": "Old draft", "refs": []})
    memory.put(sid, "N_12345678901234567890", "note", {"title": "Outdated", "text": "Résumé seulement", "refs": [aid]})
    old = memory.start_run(sid, "Write", config.model, 660)
    tools.run_id = old["id"]
    tools.execute("prepare_writing", {"outline_name": "Plan", "resume": False,
        "sections": [{"name": n, "source_ids": [aid]} for n in ["Methods", "Cost"]]})
    tools.execute("save_document", {"name": "Methods", "kind": "section", "content": "Current version", "refs": []})
    Progress(memory, sid, old["id"]).save(status="partial")
    memory.update_run(old["id"], status="partial")
    new = memory.start_run(sid, "Resume", config.model, 660)
    Progress(memory, sid, new["id"]).resume(old["id"])
    client = SimpleNamespace(responses=SimpleNamespace(create=lambda **kw: (_ for _ in ()).throw(AssertionError("No paid summary"))))
    final = Agent(memory, config, client).run(sid, new["id"], {})
    assert final["status"] == "partial" and final["usage"]["estimated_cost_usd"] == 0
    assert "1 section(s) sauvegardée(s)" in final["answer"]
    assert "Cost" in final["answer"] and "anciennes versions" in final["answer"]
    assert "Résumé seulement" not in final["answer"]
    assert "PDF locaux" in final["answer"] and "1/1 pages extraites" in final["answer"]


def test_resume_tool_only_offers_real_checkpoint_identifiers():
    tool = next(t for t in definitions(["real_run"]) if t["name"] == "resume_work")
    assert tool["parameters"]["properties"]["run_id"]["enum"] == ["real_run"]


def test_repeated_reads_trigger_synthesis_with_exact_text_still_visible(tmp_path):
    config = Config(data_dir=tmp_path, web_enabled=False)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    eid = "E_1234567890123456"
    memory.put(sid, eid, "evidence", {"text": "Exact error 1.25 under a matched protocol.", "page": 2})
    requests = []
    def respond(**payload):
        requests.append(payload)
        if len(requests) <= 3:
            return {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 40}, "output": [
                {"type": "function_call", "name": "recall", "call_id": str(len(requests)), "arguments": json.dumps({
                    "kind": "evidence", "query": "", "ids": [eid], "limit": 1, "offset": 0})}]}
        assert payload["tool_choice"] == "none" and not payload["tools"]
        assert "Exact error 1.25" in str(payload["input"])
        return {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 40}, "output": [
            {"type": "message", "content": [{"type": "output_text", "text": f"The measured error is 1.25 [{eid}]."}]}]}
    run = memory.start_run(sid, "Explain", config.model, 660)
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], {})
    assert final["status"] == "completed" and len(requests) == 4
    assert final["context_window"]["research_synthesis"]


def test_repeated_article_notices_trigger_synthesis_with_saved_project_evidence(tmp_path):
    config = Config(data_dir=tmp_path, max_input_tokens=32000, working_input_tokens=24000)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    articles = Tools(memory, config, sid).retain([
        {"title": f"Road segmentation study {i}", "doi": f"10.1234/road{i}",
         "abstract": f"Published technique {i} for separating road boundaries."}
        for i in (1, 2, 3)
    ])
    ids = [row["id"] for row in articles]
    eid = "E_1234567890123456"
    memory.put(sid, eid, "evidence", {"text": "Project challenge: preserve boundaries near intersections.",
                                   "page": 2, "source_type": "project", "diagnostic_origin": "express"})
    requests = []

    def respond(**payload):
        requests.append(payload)
        usage = {"input_tokens": 100, "output_tokens": 40}
        if len(requests) <= 3:
            assert payload["tool_choice"] == "auto"
            return {"status": "completed", "usage": usage, "output": [
                {"type": "reasoning", "encrypted_content": "opaque context " * 18000},
                {"type": "function_call", "name": "recall", "call_id": str(len(requests)),
                 "arguments": json.dumps({"kind": "articles", "ids": ids,
                                          "query": "", "offset": 0, "limit": 4 if len(requests) == 1 else 3})}]}
        assert len(requests) == 4
        assert payload["tool_choice"] == "none" and not payload["tools"]
        assert "preserve boundaries near intersections" in visible_texts(payload)[eid]
        notices = visible_texts(payload, include_notices=True)
        assert all("Published technique" in notices[aid] for aid in ids)
        text = f"Pour les limites aux intersections [{eid}], voir " + ", ".join(f"[{aid}]" for aid in ids)
        return {"status": "completed", "usage": usage, "output": [
            {"type": "message", "content": [{"type": "output_text", "text": text}]}]}

    run = memory.start_run(sid, "Trouve trois articles sur les verrous du diagnostic.", config.model, 660)
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], {})
    assert final["status"] == "completed" and len(requests) == 4
    assert final["context_window"]["research_synthesis"]
    assert final["context_window"]["chain_rebuilt"]
    assert {row["id"] for row in final["references"]} == {eid, *ids}


@pytest.mark.parametrize("from_diag", [False, True])
def test_alternating_research_repeats_stop_even_with_an_intermediate_save(tmp_path, from_diag):
    config = Config(data_dir=tmp_path, web_enabled=False)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    first, second = "E_0000000000000001", "E_0000000000000002"
    memory.put(sid, first, "evidence", {"text": "Published road-boundary error: 1.25 metres."})
    memory.put(sid, second, "evidence", {"text": "The project must preserve road edges at intersections.",
                                       "source_type": "project" if from_diag else "article"})
    requests = []
    actions = [
        ("recall", {"kind": "evidence", "query": "", "offset": 0, "limit": 3, "ids": [first]}),
        ("recall", {"kind": "evidence", "query": "", "offset": 0, "limit": 3, "ids": [second]}),
        ("recall", {"kind": "evidence", "query": "", "offset": 0, "limit": 5, "ids": [first]}),
        ("remember", {"title": "Comparaison", "text": "Comparaison prête.", "refs": [first, second]}),
        ("search_papers", {"query": "road boundaries at intersections", "limit": 3, "offset": 0}),
    ]
    sources = SimpleNamespace(search=lambda *_: ([], []))

    def respond(**payload):
        requests.append(payload)
        usage = {"input_tokens": 100, "output_tokens": 40}
        if len(requests) <= len(actions):
            name, args = actions[len(requests) - 1]
            assert payload["tool_choice"] == "auto"
            return {"status": "completed", "usage": usage, "output": [
                {"type": "function_call", "name": name, "call_id": str(len(requests)), "arguments": json.dumps(args)}]}
        assert len(requests) == len(actions) + 1
        assert payload["tool_choice"] == "none" and not payload["tools"]
        assert {first, second} <= visible_texts(payload).keys()
        return {"status": "completed", "usage": usage, "output": [
            {"type": "message", "content": [{"type": "output_text", "text": f"Comparaison [{first}] [{second}]."}]}]}

    question = ("Trouve des articles sur les verrous du diagnostic." if from_diag
                else "Mon verrou est de préserver les bords aux intersections. Trouve des articles.")
    run = memory.start_run(sid, question, config.model, 660)
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond)), sources).run(sid, run["id"], {})
    assert final["status"] == "completed" and final["context_window"]["research_synthesis"], final["warnings"]
    assert len(requests) == len(actions) + 1


@pytest.mark.parametrize("max_turn_usd, research_calls", [(0.24, 1), (2.0, 10)])
def test_productive_chat_research_reserves_a_final_answer(tmp_path, max_turn_usd, research_calls):
    config = Config(data_dir=tmp_path, web_enabled=False, max_turn_usd=max_turn_usd)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    ids = [f"E_{i:016x}" for i in range(10)]
    for i, eid in enumerate(ids):
        memory.put(sid, eid, "evidence", {"text": f"Distinct observation {i}."})
    requests = []

    def respond(**payload):
        requests.append(payload)
        count = len(requests)
        usage = {"input_tokens": 100, "output_tokens": 40}
        if count <= research_calls:
            assert payload["tool_choice"] == "auto"
            if max_turn_usd < 1:
                usage = {"input_tokens": 40000, "output_tokens": 6000}
            return {"status": "completed", "usage": usage, "output": [
                {"type": "function_call", "name": "recall", "call_id": str(count), "arguments": json.dumps(
                    {"kind": "evidence", "query": "", "offset": 0, "limit": 1, "ids": [ids[count - 1]]})}]}
        assert count == research_calls + 1 and payload["tool_choice"] == "none"
        assert ids[research_calls - 1] in visible_texts(payload)
        return {"status": "completed", "usage": usage, "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "Voici le bilan."}]}]}

    run = memory.start_run(sid, "Compare les observations.", config.model, 660)
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], {})
    assert final["status"] == "completed" and len(requests) == research_calls + 1, final["warnings"]
    assert final["context_window"]["research_synthesis"]
    assert final["usage"]["estimated_cost_usd"] <= max_turn_usd


def test_fast_saves_keep_manuscript_versions_in_save_order(tmp_path, monkeypatch):
    import agents.EnnoScholarV66.memory as module
    monkeypatch.setattr(module.time, "time", lambda: 1000.0)
    memory = Memory(tmp_path)
    config = Config(data_dir=tmp_path)
    sid = memory.create(1)["id"]
    tools = Tools(memory, config, sid)
    tools.execute("save_document", {"name": "Plan", "kind": "outline", "content": "Methods; Results", "refs": []})
    tools.execute("prepare_writing", {"outline_name": "Plan", "sections": [{"name": n, "source_ids": []} for n in ["Methods", "Results"]]})
    for n in ["Methods", "Results"]:
        tools.execute("save_document", {"name": n, "kind": "section", "content": n, "refs": []})
    versions = sorted(memory.resources(sid, "manuscript_version"), key=lambda v: v["created"])
    assert versions[0]["created"] < versions[1]["created"]
    assert sum(bool(s.get("saved_id")) for s in versions[-1]["sections"]) == 2


def test_partial_exact_recall_identifies_unreturned_and_unknown_ids(tmp_path):
    config = Config(data_dir=tmp_path)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    ids = [f"E_{i:016x}" for i in range(3)]
    for eid in ids:
        memory.put(sid, eid, "evidence", {"text": "Exact experiment " * 1000, "page": 1})
    absent = "E_ffffffffffffffff"
    tools = Tools(memory, config, sid)
    found = tools.execute("recall", {"kind": "evidence", "query": "", "ids": [*ids, absent], "offset": 0, "limit": 15})
    assert len(found["items"]) == 1
    assert found["remaining_ids"] == ids[1:] and found["not_found_ids"] == [absent]
    remaining = tools.execute("recall", {"kind": "evidence", "query": "", "ids": found["remaining_ids"], "offset": 0, "limit": 15})
    assert remaining["items"][0]["id"] == ids[1]


def test_resume_supplies_exact_section_proofs_and_finishes_without_rediscovery(tmp_path):
    from agents.EnnoScholarV66.context import visible_texts
    config = Config(data_dir=tmp_path, web_enabled=False)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    tools = Tools(memory, config, sid)
    aid = tools.retain([{"title": "Controlled experiment", "doi": "10.1234/warm"}])[0]["id"]
    eid = "E_1234567890123456"
    memory.put(sid, eid, "evidence", {"source_id": aid, "text": "12 seconds on 8 threads, 16 models.", "page": 2})
    tools.execute("save_document", {"name": "Plan", "kind": "outline", "content": "Methods then Cost", "refs": [aid]})
    old = memory.start_run(sid, "Write", config.model, 660)
    tools.run_id = old["id"]
    tools.execute("prepare_writing", {"outline_name": "Plan", "sections": [{"name": n, "source_ids": [aid]} for n in ["Methods", "Cost"]]})
    tools.execute("save_document", {"name": "Methods", "kind": "section", "content": "Saved mechanism.", "refs": []})
    kept = memory.documents(sid)[-1]
    Progress(memory, sid, old["id"]).save(status="partial", evidence_ids=[eid])
    memory.update_run(old["id"], status="partial")
    requests = []
    def respond(**payload):
        requests.append(payload)
        step = len(requests)
        actions = None
        if step == 1:
            actions = ("resume_work", {"run_id": old["id"]})
        elif step == 2:
            assert "12 seconds on 8 threads" in visible_texts(payload)[eid]
            actions = ("save_document", {"name": "Cost", "kind": "section", "content": f"The runtime is 12 seconds on 8 threads for 16 models [{eid}].", "refs": []})
        elif step == 3:
            actions = ("read_document", {"name": "", "names": ["Methods", "Cost"]})
        elif step == 4:
            dids = [d["id"] for d in memory.documents(sid) if d["kind"] == "section"]
            assert all(d in visible_texts(payload) for d in dids)
            actions = ("save_progress", {"phase": "review", "summary": "Reviewed the exact two section versions.", "refs": dids, "remaining_steps": []})
        if actions:
            output = [{"type": "function_call", "name": actions[0], "arguments": json.dumps(actions[1]), "call_id": str(step)}]
        else:
            output = [{"type": "message", "content": [{"type": "output_text", "text": "The writing and review are saved."}]}]
        return {"status": "completed", "output": output, "usage": {"input_tokens": 100, "output_tokens": 50}}
    new = memory.start_run(sid, "Resume and review", config.model, 660)
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, new["id"], {})
    assert final["status"] == "completed" and len(requests) == 4
    assert final["writing"]["complete"] and len(final["progress"]["reviewed_documents"]) == 2
    assert next(d for d in memory.documents(sid) if d["name"] == "Methods") == kept


def test_stalled_writing_requires_saved_progress_once_then_restores_readers(tmp_path):
    config = Config(data_dir=tmp_path, web_enabled=False)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    run = memory.start_run(sid, "Write Cost", config.model, 660)
    tools = Tools(memory, config, sid, run_id=run["id"])
    eid = "E_1234567890123456"
    memory.put(sid, eid, "evidence", {"text": "Measured runtime 12 seconds on 8 threads.", "page": 2})
    tools.execute("save_document", {"name": "Plan", "kind": "outline", "content": "Cost", "refs": []})
    tools.execute("prepare_writing", {"outline_name": "Plan", "sections": [{"name": "Cost", "source_ids": []}]})
    requests = []
    def respond(**payload):
        requests.append(payload)
        step = len(requests)
        if step <= 3:
            action = ("recall", {"kind": "evidence", "query": "", "ids": [eid], "offset": 0, "limit": 1})
        elif step == 4:
            assert {t.get("name") for t in payload["tools"]} == {"save_document", "remember", "save_progress"}
            assert "Measured runtime 12 seconds" in str(payload["input"])
            action = ("save_progress", {"phase": "reading", "summary": f"Runtime is 12 s on 8 threads [{eid}]. Check the sample size before a broader claim.", "remaining_steps": ["Check sample size"], "refs": [eid]})
        elif step == 5:
            assert "recall" in {t.get("name") for t in payload["tools"]}
            action = ("save_document", {"name": "Cost", "kind": "section", "content": f"Runtime 12 seconds on 8 threads [{eid}].", "refs": []})
        else:
            return {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 50}, "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "The section is saved."}]}]}
        return {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 50}, "output": [
            {"type": "function_call", "name": action[0], "arguments": json.dumps(action[1]), "call_id": str(step)}]}
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], {})
    assert final["status"] == "completed" and final["writing"]["complete"]
    assert "Check the sample size" in final["progress"]["summary"]


def test_completed_review_resumes_with_exact_versions_and_uses_a_free_final_receipt(tmp_path):
    from agents.EnnoScholarV66.context import visible_texts
    config = Config(data_dir=tmp_path, web_enabled=False, max_turn_usd=.23)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    old = memory.start_run(sid, "Write and review", config.model, 660)
    tools = Tools(memory, config, sid, run_id=old["id"])
    tools.execute("save_document", {"name": "Plan", "kind": "outline", "content": "Methods then Cost", "refs": []})
    tools.execute("prepare_writing", {"outline_name": "Plan", "sections": [{"name": n, "source_ids": []} for n in ["Methods", "Cost"]]})
    for name in ["Methods", "Cost"]:
        tools.execute("save_document", {"name": name, "kind": "section", "content": name + " exact saved text.", "refs": []})
    dids = [d["id"] for d in memory.documents(sid) if d["kind"] == "section"]
    Progress(memory, sid, old["id"]).save(status="partial", phase="review")
    memory.update_run(old["id"], status="partial")
    requests = []
    def respond(**payload):
        requests.append(payload)
        step = len(requests)
        if step == 1:
            action = ("resume_work", {"run_id": old["id"]})
        else:
            assert step == 2  # No billable closing message.
            assert all(d in visible_texts(payload) for d in dids)
            assert {t.get("name") for t in payload["tools"]} == {"save_document", "remember", "save_progress"}
            action = ("save_progress", {"phase": "review", "summary": "Exact section versions reviewed together; limitations remain explicit.", "refs": dids, "remaining_steps": []})
        return {"status": "completed", "usage": {"input_tokens": 100 if step == 1 else 40000, "output_tokens": 20 if step == 1 else 12000},
            "output": [{"type": "function_call", "name": action[0], "arguments": json.dumps(action[1]), "call_id": str(step)}]}
    run = memory.start_run(sid, "Finish the review", config.model, 660)
    final = Agent(memory, config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], {})
    assert final["status"] == "completed" and len(requests) == 2
    assert final["progress"]["reviewed_documents"] == dids
    assert "relecture des versions courantes est enregistrée" in final["answer"]
