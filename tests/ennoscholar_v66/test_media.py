"""Original PDF images, multimodal calls, provenance and private portable exports."""
import copy
import hashlib
import io
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agents.EnnoScholarV66.agent import Agent
from agents.EnnoScholarV66.budget import input_tokens
from agents.EnnoScholarV66.config import Config
from agents.EnnoScholarV66.documents import Documents
from agents.EnnoScholarV66.media import Media, media_ids
from agents.EnnoScholarV66.memory import NotFound
from agents.EnnoScholarV66.service import Service
from agents.EnnoScholarV66.tools import Tools


def pdf_fixture(scanned=False):
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=600, height=800)
        page.draw_rect((60, 150, 540, 400), color=(0, 0, 0))
        page.draw_line((60, 380), (500, 180), color=(0, 0, 1), width=2)
        if not scanned:
            page.insert_text((60, 100), "Figure 1. Calibration error versus sample count.")
            page.insert_text((60, 450), "Table 1. Results under matched conditions.")
            page.insert_text((60, 480), "Method    Error    Samples\nBaseline     12       100\nProposed      8       100")
            second = pdf.new_page()
            second.insert_text((50, 60), "Experiments: protocol calibration on fixed instruments. " * 2)
        return pdf.tobytes()


@pytest.fixture
def setup(tmp_path):
    service = Service(Config(data_dir=tmp_path, web_enabled=False, max_steps=8))
    sid = service.create(1)["id"]
    tools = Tools(service.memory, service.config, sid)
    aid = tools.retain([{"title": "Calibration experiment", "doi": "10.1234/visual",
        "authors": ["A. Author"], "year": 2020, "url": "https://example.org/paper", "pdf_urls": []}])[0]["id"]
    data = pdf_fixture()
    did = Documents(service.memory, service.config).attach(sid, aid, data, "paper.pdf", "https://example.org/paper.pdf")
    yield service, sid, tools, aid, did, data
    service.close()


def capture(tools, aid):
    return tools.execute("capture_visual", {"source_id": aid, "page": 1,
        "region": [.08, .10, .92, .52], "kind": "figure", "label": "Figure 1"})


def test_original_crop_is_immutable_scoped_and_requires_visual_input_before_save(setup):
    service, sid, tools, aid, did, original = setup
    visual = capture(tools, aid)
    mid = visual["visual_ids"][0]
    row = visual["media"]
    assert row["document_id"] == did and row["document_sha256"] == hashlib.sha256(original).hexdigest()
    assert row["page"] == 1 and row["region"] == [.08, .1, .92, .52]
    assert row["width"] <= 1536 and row["height"] <= 1536
    image = tools.media.path(sid, mid).read_bytes()
    assert image.startswith(b"\x89PNG")
    assert Path(service.memory.get(sid, did)["file"]).read_bytes() == original
    assert capture(tools, aid)["visual_ids"] == [mid]
    assert tools.media.path(sid, mid).read_bytes() == image
    args = {"name": "Methods", "kind": "section", "content": visual["markdown"], "refs": []}
    with pytest.raises(ValueError, match="non encore fourni"):
        tools.execute("save_document", args)
    parts = tools.media.input_parts(sid, [mid])
    assert parts[1]["type"] == "input_image" and parts[1]["image_url"].startswith("data:image/png;base64,")
    tools.media.seen(sid, [mid])
    tools.execute("save_document", args)
    assert service.memory.documents(sid)[0]["refs"] == [mid]
    other = service.create(2)["id"]
    with pytest.raises(NotFound):
        tools.media.path(other, mid)
    with pytest.raises(NotFound):
        service.media_file(2, sid, mid)
    with pytest.raises(NotFound):
        tools.media.path(sid, "../../private")


@pytest.mark.parametrize("region", [[0, 0, 2, 1], [.6, 0, .5, 1], [0, 0, .001, .5], [0, 0, float("nan"), 1]])
def test_invalid_crop_is_rejected(setup, region):
    _, sid, tools, aid, _, _ = setup
    with pytest.raises(ValueError, match="Région invalide"):
        tools.media.render(sid, aid, 1, region)
    with pytest.raises(ValueError, match="hors limites"):
        tools.media.render(sid, aid, 300)


def test_scanned_page_can_be_seen_without_claiming_full_ocr(setup):
    service, sid, tools, aid, _, _ = setup
    Documents(service.memory, service.config).attach(sid, aid, pdf_fixture(scanned=True), "scan.pdf")
    reading = tools.execute("read_article", {"article_id": aid, "url": "", "query": "", "offset": 0, "limit": 2})
    assert reading["evidence"] == []
    assert any("sans couche textuelle" in warning for warning in reading["warnings"])
    assert tools.execute("inspect_page", {"source_id": aid, "page": 1})["media"]["width"] > 0


def test_caption_index_and_text_queries_retrieve_meaningful_words(setup):
    service, sid, _, aid, _, _ = setup
    result = Documents(service.memory, service.config).read(sid, aid, query="the experiments")
    assert result["evidence"][0]["page"] == 2
    assert {item["label"].split(".")[0] for item in result["visual_catalog"]} == {"Figure 1", "Table 1"}
    assert Documents(service.memory, service.config).read(sid, aid, query="the nonexistent") ["evidence"] == []


def tool_call(name, args, cid):
    return {"type": "function_call", "name": name, "arguments": json.dumps(args), "call_id": cid, "id": "fc_" + cid}


def response(output):
    return {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 30}, "output": output}


def test_same_model_receives_pixels_once_and_chat_keeps_only_durable_references(setup):
    service, sid, tools, aid, _, _ = setup
    requests = []
    def respond(**payload):
        requests.append(copy.deepcopy(payload))
        if len(requests) == 1:
            return response([tool_call("capture_visual", {"source_id": aid, "page": 1,
                "region": [.08, .10, .92, .52], "kind": "figure", "label": "Figure 1"}, "crop")])
        mid = service.memory.resources(sid, "media")[0]["id"]
        if len(requests) == 2:
            assert any(part.get("type") == "input_image" for item in payload["input"]
                if isinstance(item.get("content"), list) for part in item["content"])
            assert not service.memory.get(sid, mid)["model_seen"]
            return response([tool_call("remember", {"title": "Figure interpretation",
                "text": "The plotted error declines; exact values require the table.", "refs": [mid]}, "note")])
        assert not any(isinstance(item.get("content"), list) and any(part.get("type") == "input_image" for part in item["content"]) for item in payload["input"])
        return response([{"type": "message", "content": [{"type": "output_text",
            "text": f"Voici la Figure 1, page 1.\n\n![Figure 1](media:{mid})\n\nL'erreur diminue ; le protocole reste à vérifier."}]}])
    run = service.memory.start_run(sid, "Montre et explique la figure", service.config.model, 660)
    final = Agent(service.memory, service.config, SimpleNamespace(responses=SimpleNamespace(create=respond))).run(sid, run["id"], {})
    assert final["status"] == "completed"
    assert final["references"][0]["id"].startswith("M_")
    assert all(request["model"] == "gpt-6.1-sol" for request in requests)
    assert "data:image" not in json.dumps(service.memory.messages(sid))
    assert "data:image" not in json.dumps(service.memory.resources(sid, "tool_result"))


def test_unseen_or_invented_image_cannot_be_published(setup):
    service, sid, tools, aid, _, _ = setup
    visual = capture(tools, aid)
    text = visual["markdown"] + "\n![Fake](media:M_0000000000000000)"
    clean, rejected = tools.media.verified_text(sid, text)
    assert len(rejected) == 2 and "media:" not in clean
    tools.media.seen(sid, visual["visual_ids"])
    clean, rejected = tools.media.verified_text(sid, text)
    assert media_ids(clean) == visual["visual_ids"] and len(rejected) == 1


def test_image_token_reservation_counts_pixels_without_tokenizing_base64():
    def payload(size):
        return {"input": [{"role": "user", "content": [{"type": "input_image", "image_url": "data:image/png;base64," + "a" * size}]}]}
    assert input_tokens(payload(100)) == input_tokens(payload(1_000_000))
    assert input_tokens(payload(100)) > input_tokens({"input": "question"}) + 8000


def test_versions_restore_and_zip_preserve_original_visual_and_provenance(setup):
    service, sid, tools, aid, _, _ = setup
    visual = capture(tools, aid)
    mid = visual["visual_ids"][0]
    tools.media.seen(sid, [mid])
    tools.execute("save_document", {"name": "Plan", "kind": "outline", "content": "1. Methods", "refs": [aid]})
    tools.execute("prepare_writing", {"outline_name": "Plan", "sections": [{"name": "Methods", "source_ids": [aid]}]})
    tools.execute("save_document", {"name": "Methods", "kind": "section", "content": "Original explanation.\n\n" + visual["markdown"], "refs": []})
    version = service.artifact(1, sid)
    assert version["media"][mid]["page"] == 1 and aid in version["sources"]
    tools.execute("save_document", {"name": "Methods", "kind": "section", "content": "Revised text without illustration.", "refs": []})
    assert service.artifact(1, sid)["media"] == {}
    restored = service.restore_artifact(1, sid, version["id"])
    assert restored["content"] == version["content"]
    exported = service.export_bundle(1, sid, version["id"])
    with zipfile.ZipFile(io.BytesIO(exported)) as bundle:
        text = bundle.read("etat-de-l-art.md").decode()
        assert f"media/{mid}.png" in text and "Source : Calibration experiment" in text
        assert "Revised text" not in text
        assert bundle.read(f"media/{mid}.png") == tools.media.path(sid, mid).read_bytes()
        provenance = json.loads(bundle.read("provenance.json"))
        assert provenance["version"] == version["number"]
        assert provenance["visuals"][0]["document_sha256"]


def test_media_and_bundle_endpoints_require_owner_authentication(setup, monkeypatch):
    sys.path.insert(0, str(Path(__file__).parents[2] / "backend_api"))
    from routers import scholar_v66 as routes
    service, sid, tools, aid, _, _ = setup
    visual = capture(tools, aid)
    mid = visual["visual_ids"][0]
    tools.media.seen(sid, [mid])
    tools.execute("save_document", {"name": "Plan", "kind": "outline", "content": "Methods", "refs": []})
    tools.execute("prepare_writing", {"outline_name": "Plan", "sections": [{"name": "Methods", "source_ids": [aid]}]})
    tools.execute("save_document", {"name": "Methods", "kind": "section", "content": visual["markdown"], "refs": []})
    monkeypatch.setattr(routes, "get_service", lambda: service)
    app = FastAPI()
    app.include_router(routes.router)
    with TestClient(app) as client:
        prefix = f"/scholar-v66/sessions/{sid}"
        assert client.get(prefix + f"/media/{mid}").status_code in {401, 403}
        app.dependency_overrides[routes.get_current_user] = lambda: SimpleNamespace(id=1)
        image = client.get(prefix + f"/media/{mid}")
        assert image.status_code == 200 and image.headers["content-type"] == "image/png"
        assert client.get(prefix + "/bundle").content.startswith(b"PK")
        app.dependency_overrides[routes.get_current_user] = lambda: SimpleNamespace(id=2)
        assert client.get(prefix + f"/media/{mid}").status_code == 404
        assert client.get(prefix + "/bundle").status_code == 404
