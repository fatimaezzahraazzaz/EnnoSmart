"""A manuscript must be readable, versioned, private and reversibly restorable."""
import pytest

from agents.EnnoScholarV66.config import Config
from agents.EnnoScholarV66.memory import Busy, NotFound
from agents.EnnoScholarV66.service import Service
from agents.EnnoScholarV66.tools import Tools


@pytest.fixture
def drafts(tmp_path):
    service = Service(Config(data_dir=tmp_path, web_enabled=False))
    sid = service.create(1)["id"]
    tools = Tools(service.memory, service.config, sid)
    aid = tools.retain([{"title": "A documented method", "doi": "10.1234/version"}])[0]["id"]
    tools.execute("save_document", {"name": "Plan", "kind": "outline", "content": "1. Methods\n2. Results", "refs": [aid]})
    tools.execute("prepare_writing", {"outline_name": "Plan", "sections": [{"name": n, "source_ids": [aid]} for n in ["Methods", "Results"]]})
    tools.execute("save_document", {"name": "Methods", "kind": "section", "content": f"Original mechanism [{aid}].", "refs": []})
    tools.execute("save_document", {"name": "Results", "kind": "section", "content": f"Conditional experiments [{aid}].", "refs": []})
    try:
        yield service, sid, tools, aid
    finally:
        service.close()


def test_whole_text_and_previous_version_export_are_exact(drafts):
    service, sid, tools, aid = drafts
    first = service.artifact(1, sid)
    assert first["complete"] and len(first["sections"]) == 2
    assert "Original mechanism" in first["content"] and "Conditional experiments" in first["content"]
    assert aid in first["sources"]
    tools.execute("save_document", {"name": "Methods", "kind": "section", "content": f"Revised mechanism [{aid}].", "refs": []})
    latest = service.artifact(1, sid)
    assert latest["id"] != first["id"] and latest["number"] > first["number"]
    assert "Revised mechanism" in latest["content"]
    assert "Original mechanism" in service.artifact(1, sid, first["id"])["content"]
    old_export = service.export(1, sid, first["id"])
    assert "Original mechanism" in old_export and "Revised mechanism" not in old_export


def test_restore_creates_new_version_and_keeps_newer_draft(drafts):
    service, sid, tools, aid = drafts
    first = service.artifact(1, sid)
    tools.execute("save_document", {"name": "Methods", "kind": "section", "content": f"Newer mechanism [{aid}].", "refs": []})
    newer = service.artifact(1, sid)
    restored = service.restore_artifact(1, sid, first["id"])
    assert restored["id"] not in {first["id"], newer["id"]}
    assert restored["number"] > newer["number"]
    assert restored["content"] == first["content"]
    assert service.artifact(1, sid, newer["id"])["content"] == newer["content"]
    assert service.export(1, sid, restored["id"]) == service.export(1, sid, first["id"])
    assert len(service.artifact(1, sid)["versions"]) == len(restored["versions"])


def test_no_duplicate_versions_for_reads_or_identical_save(drafts):
    service, sid, tools, aid = drafts
    before = service.artifact(1, sid)
    tools.execute("save_document", {"name": "Methods", "kind": "section", "content": f"Original mechanism [{aid}].", "refs": []})
    assert service.artifact(1, sid)["versions"] == before["versions"]
    assert service.artifact(1, sid)["versions"] == before["versions"]


def test_artifact_versions_and_restore_are_owner_scoped(drafts):
    service, sid, _, _ = drafts
    version = service.artifact(1, sid)["id"]
    for action in [lambda: service.artifact(2, sid), lambda: service.artifact(2, sid, version),
                   lambda: service.restore_artifact(2, sid, version), lambda: service.export(2, sid, version)]:
        with pytest.raises(NotFound):
            action()
    other = service.create(1)["id"]
    with pytest.raises(NotFound):
        service.restore_artifact(1, other, version)


def test_restore_is_blocked_during_writing_without_partial_mutation(drafts):
    service, sid, _, _ = drafts
    version = service.artifact(1, sid)["id"]
    before = service.memory.documents(sid)
    service.memory.start_run(sid, "Writing in progress", service.config.model, 660)
    with pytest.raises(Busy):
        service.restore_artifact(1, sid, version)
    assert service.memory.documents(sid) == before


def test_existing_writing_is_available_without_regeneration(drafts):
    service, sid, _, _ = drafts
    state = service.read(1, sid)["writing"]
    service.memory.message(sid, "assistant", "Saved summary", {"writing": state})
    # Simulate a database created by the earlier POC, before artifact snapshots.
    with service.memory.connect() as db:
        db.execute("DELETE FROM resources WHERE session=? AND kind='manuscript_version'", (sid,))
    docs = service.memory.documents(sid)
    restored_view = service.artifact(1, sid)
    assert restored_view["complete"] and len(restored_view["sections"]) == 2
    assert service.memory.documents(sid) == docs
