"""MVP recovery, identity, partial extraction, local OCR and durable evidence."""
import hashlib
import json
from pathlib import Path

import httpx
import pymupdf
import pytest

from agents.EnnoScholarV66.config import Config
from agents.EnnoScholarV66.documents import Documents, extract
from agents.EnnoScholarV66.memory import Memory
from agents.EnnoScholarV66.ocr import page_text, status
from agents.EnnoScholarV66.retrieval import Versions, identity, same_work
from agents.EnnoScholarV66.sources import Sources
from agents.EnnoScholarV66.tools import Tools
from agents.EnnoScholarV66.recall import source_packet
from agents.EnnoScholarV66.transfer import DownloadError, download

PAPER = {"title": "Calibration under controlled experimental conditions", "doi": "10.1234/experiment",
         "authors": ["Ada Researcher"], "year": 2020, "url": "https://publisher.example/paper", "pdf_urls": []}


def pdf_data(text=None, scanned=False, pages=1):
    with pymupdf.open() as pdf:
        for number in range(pages):
            page = pdf.new_page(width=600, height=800)
            page.insert_text((50, 65), text or (PAPER["title"] + "\nAda Researcher\n10.1234/experiment\n"
                f"{number+1}. Experiments\nBaseline error 12.5; proposed method 8.0 with 100 samples."), fontsize=12)
        if not scanned:
            return pdf.tobytes()
        with pymupdf.open() as image_pdf:
            for page in pdf:
                image = page.get_pixmap(dpi=150).tobytes("png")
                target = image_pdf.new_page(width=600, height=800)
                target.insert_image(target.rect, stream=image)
            return image_pdf.tobytes()


@pytest.fixture
def lab(tmp_path):
    config = Config(data_dir=tmp_path, ocr_enabled=False, web_enabled=False)
    memory = Memory(tmp_path)
    sid = memory.create(1)["id"]
    tools = Tools(memory, config, sid)
    aid = tools.retain([PAPER])[0]["id"]
    return config, memory, sid, aid


@pytest.fixture
def public_dns(monkeypatch):
    monkeypatch.setattr("agents.EnnoScholarV66.transfer.socket.getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("8.8.8.8", 443))])


def test_stream_failure_resumes_only_the_same_representation(tmp_path, public_dns):
    body = b"a" * 65536 + b"b" * 512
    requests = []
    class Interrupted(httpx.SyncByteStream):
        def __iter__(self):
            yield body[:65536]
            raise httpx.ReadError("disconnected")
    def respond(request):
        requests.append(request)
        assert request.headers["host"] == "papers.example"
        assert request.extensions["sni_hostname"] == "papers.example"
        if len(requests) == 1:
            return httpx.Response(200, headers={"ETag": '"v1"', "Content-Length": str(len(body))}, stream=Interrupted())
        assert request.headers["range"] == "bytes=65536-" and request.headers["if-range"] == '"v1"'
        return httpx.Response(206, headers={"ETag": '"v1"', "Content-Range": f"bytes 65536-{len(body)-1}/{len(body)}"}, content=body[65536:])
    data, url, _ = download("https://papers.example/study.pdf", 100000, cache_dir=tmp_path,
                            transport=httpx.MockTransport(respond))
    assert data == body and url == "https://papers.example/study.pdf"
    assert not list(tmp_path.glob("*.part")) and not list(tmp_path.glob("*.json"))


def test_partial_download_survives_process_boundary_and_ignored_range_restarts(tmp_path, public_dns):
    class Interrupted(httpx.SyncByteStream):
        def __iter__(self):
            yield b"a" * 65536
            raise httpx.ReadError("connection lost")
    with pytest.raises(DownloadError):
        download("https://papers.example/a", 100000, cache_dir=tmp_path, retries=0,
                 transport=httpx.MockTransport(lambda r: httpx.Response(200, headers={"ETag": '"old"'}, stream=Interrupted())))
    assert next(tmp_path.glob("*.part")).stat().st_size == 65536
    def respond(request):
        assert request.headers["range"] == "bytes=65536-"
        return httpx.Response(200, headers={"ETag": '"new"'}, content=b"new representation")
    data, _, _ = download("https://papers.example/a", 100000, cache_dir=tmp_path, transport=httpx.MockTransport(respond))
    assert data == b"new representation"


def test_size_preflight_no_retry_for_access_denied_and_safe_redirect(tmp_path, public_dns, monkeypatch):
    calls = []
    def denied(request):
        calls.append(request)
        return httpx.Response(403)
    with pytest.raises(DownloadError, match="403") as failure:
        download("https://papers.example/a", 100000, cache_dir=tmp_path, transport=httpx.MockTransport(denied))
    assert failure.value.code == "access_denied" and len(calls) == 1
    with pytest.raises(DownloadError) as failure:
        download("https://papers.example/a", 100000, cache_dir=tmp_path,
                 transport=httpx.MockTransport(lambda r: httpx.Response(200, headers={"Content-Length": "100001"})))
    assert failure.value.code == "too_large" and not list(tmp_path.glob("*.part"))
    monkeypatch.setattr("agents.EnnoScholarV66.transfer.socket.getaddrinfo", lambda host, *a, **kw:
        [(2, 1, 6, "", (("127.0.0.1" if host == "internal.example" else "8.8.8.8"), 443))])
    with pytest.raises(DownloadError) as failure:
        download("https://papers.example/a", 100000, cache_dir=tmp_path,
                 transport=httpx.MockTransport(lambda r: httpx.Response(302, headers={"Location": "https://internal.example/private"})))
    assert failure.value.code == "unsafe_url"


def test_invalid_resumed_range_cannot_append_foreign_bytes(tmp_path, public_dns):
    key = hashlib.sha256(b"https://papers.example/a").hexdigest()
    (tmp_path / (key + ".part")).write_bytes(b"old")
    (tmp_path / (key + ".json")).write_text(json.dumps({"url": "https://papers.example/a", "etag": '"v1"'}))
    def respond(request):
        if "range" in request.headers:
            return httpx.Response(206, headers={"ETag": '"v2"', "Content-Range": "bytes 3-5/6"}, content=b"bad")
        return httpx.Response(200, content=b"correct")
    data, _, _ = download("https://papers.example/a", 100000, cache_dir=tmp_path, transport=httpx.MockTransport(respond))
    assert data == b"correct"


def test_versions_use_doi_identity_preserve_version_and_continue_provider_failure():
    def respond(request):
        if request.url.host == "api.openalex.org":
            return httpx.Response(200, json={"title": PAPER["title"], "doi": PAPER["doi"], "locations": [
                {"pdf_url": "https://repo.example/paper.pdf", "is_oa": True, "version": "acceptedVersion", "license": "cc-by"}]})
        if request.url.host == "api.semanticscholar.org":
            return httpx.Response(429)
        return httpx.Response(200, json={"response": {"docs": []}})
    found = Versions(Sources(httpx.MockTransport(respond))).find(PAPER)
    assert found["locations"][0]["version"] == "acceptedVersion"
    assert found["locations"][0]["matched_by"] == "doi"
    assert any(e["provider"] == "semantic_scholar" and e["status"] == 429 for e in found["provider_errors"])
    assert not same_work(PAPER, {**PAPER, "doi": "10.1234/other"})


def test_failed_publisher_automatically_uses_repository_and_saves_provenance(lab, monkeypatch):
    config, memory, sid, aid = lab
    reader = Documents(memory, config)
    reader.versions.find = lambda *a: {"locations": [{"url": "https://repo.example/paper.pdf", "version": "acceptedVersion", "provider": "hal"}], "provider_errors": []}
    calls = []
    def fetch(url, *args, **kwargs):
        calls.append(url)
        if "publisher" in url:
            raise DownloadError("access_denied", "Le serveur a répondu HTTP 403.", 403)
        return pdf_data(), url, "application/pdf"
    monkeypatch.setattr("agents.EnnoScholarV66.documents.download", fetch)
    result = reader.read(sid, aid)
    assert calls == [PAPER["url"], "https://repo.example/paper.pdf"]
    assert result["reading"]["identity"]["status"] == "matched"
    assert result["reading"]["version"] == "acceptedVersion"
    access = memory.get(sid, aid)["retrieval"]
    assert access["status"] == "available" and access["attempts"][0]["code"] == "access_denied"
    assert result["evidence"][0]["source_url"] == calls[-1]
    monkeypatch.setattr("agents.EnnoScholarV66.documents.download", lambda *a, **kw: pytest.fail("Cached PDF was downloaded again"))
    assert reader.read(sid, aid)["evidence"][0]["id"] == result["evidence"][0]["id"]


def test_wrong_paper_rejected_instead_of_being_bound_to_requested_article(lab, monkeypatch):
    config, memory, sid, aid = lab
    reader = Documents(memory, config)
    reader.versions.find = lambda *a: {"locations": [], "provider_errors": []}
    monkeypatch.setattr("agents.EnnoScholarV66.documents.download", lambda u, *a, **kw:
        (pdf_data("Unrelated geometry reconstruction study\nOther Author\nDOI 10.1234/other"), u, "application/pdf"))
    result = reader.read(sid, aid)
    assert result["access"] == "unavailable" and not memory.resources(sid, "document")
    assert result["errors"][0]["code"] == "document_rejected"


def test_related_paper_with_shared_authors_but_different_doi_is_rejected():
    expected = {"title": "Tetrahedral meshing in the wild", "authors": ["Yixin Hu"], "doi": "10.1145/3197517.3201353"}
    other = extract(pdf_data("Fast tetrahedral meshing in the wild\nYixin Hu\nDOI 10.1145/3386569.3392385\n" + "Method and experiments. " * 4), "paper.pdf")
    with pytest.raises(ValueError, match="autre DOI"):
        identity(expected, other)
    assert not same_work(expected, {'title': 'Fast tetrahedral meshing in the wild', 'authors': ['Yixin Hu']})


def test_supplement_links_are_exposed_without_claiming_their_contents_read():
    html = ('<html><main><h1>Scientific article</h1>' + '<p>Scientific text. </p>' * 10
        + '<a href="/appendix.pdf">Supplementary experiments</a></main></html>').encode()
    doc = extract(html, "https://example.org/paper", "text/html")
    assert doc["linked_materials"] == [{"url": "https://example.org/appendix.pdf", "label": "Supplementary experiments", "page": None}]


def test_long_abstract_page_with_many_navigation_headings_is_not_fulltext():
    html = ('<html><main><h1>' + PAPER["title"] + '</h1><h2>Submission history</h2><h2>Access Paper</h2>'
        '<h2>References and Citations</h2><h2>Code and Data</h2><p>' + 'Abstract and bibliographic details. ' * 130 + '</p></main></html>').encode()
    doc = extract(html, "https://arxiv.org/abs/1234.5678", "text/html")
    assert Documents.content_scope(doc, "A_0000000000000000") == "landing_or_abstract"


@pytest.mark.parametrize('placeholder', ['xxxxxxx.xxxxxxx', 'nnnnnnn.nnnnnnn'])
def test_preprint_with_placeholder_publisher_doi_can_match_title_and_authors(placeholder):
    doc = extract(pdf_data(PAPER['title'] + '\nAda Researcher\nDOI 10.1145/' + placeholder + '\n' + 'Methods and experiments. ' * 4), 'preprint.pdf')
    assert identity(PAPER, doc)['status'] == 'matched'


def test_landing_page_is_not_fulltext_and_pdf_link_is_followed(lab, monkeypatch):
    config, memory, sid, aid = lab
    reader = Documents(memory, config)
    calls = []
    landing = ('<html><head><title>' + PAPER["title"] + '</title><meta name="citation_pdf_url" content="/paper.pdf"></head><body>'
        + PAPER["title"] + ' Ada Researcher Abstract: ' + 'Calibration is studied. ' * 10 + '</body></html>').encode()
    def fetch(url, *args, **kwargs):
        calls.append(url)
        return (pdf_data(), url, "application/pdf") if url.endswith(".pdf") else (landing, url, "text/html")
    monkeypatch.setattr("agents.EnnoScholarV66.documents.download", fetch)
    result = reader.read(sid, aid)
    assert len(calls) == 2 and result["reading"]["format"] == "pdf"
    assert result["reading"]["content_scope"] == "pdf_unassessed"


def test_extraction_limits_are_reported_and_sections_help_target_experiments(lab):
    config, memory, sid, aid = lab
    config = config.model_copy(update={"max_document_pages": 2})
    reader = Documents(memory, config)
    reader.attach(sid, aid, pdf_data(pages=3), "paper.pdf")
    result = reader.read(sid, aid, limit=6)
    assert result["reading"]["total_pages"] == 3
    assert result["reading"]["available_pages"] == 2
    assert result["reading"]["extraction_complete"] is False
    assert result["reading"]["whole_document_text_consulted"] is False
    assert any("Experiments" in s["heading"] for s in result["reading"]["section_index"])


def test_incremental_ocr_preserves_pdf_and_old_evidence_and_can_resume(lab, monkeypatch):
    config, memory, sid, aid = lab
    config = config.model_copy(update={"ocr_enabled": True, "ocr_batch_pages": 1})
    reader = Documents(memory, config)
    monkeypatch.setattr("agents.EnnoScholarV66.documents.ocr_status", lambda c: {"ready": False})
    data = pdf_data(scanned=True, pages=2)
    first_doc = reader.attach(sid, aid, data, "scan.pdf")
    monkeypatch.setattr("agents.EnnoScholarV66.documents.ocr_status", lambda c: {"ready": True, "engine": "test"})
    monkeypatch.setattr("agents.EnnoScholarV66.documents.page_text", lambda page, c: PAPER["title"] + "\nAda Researcher\nExperiments: error 12.5 to 8.0.")
    first = reader.ocr(sid, aid)
    proof = reader.read(sid, aid, limit=1)["evidence"][0]
    assert first["reading"]["pending_ocr_pages"] == [2] and proof["basis"] == "ocr"
    second = reader.ocr(sid, aid)
    assert second["document_id"] != first_doc and second["reading"]["pending_ocr_pages"] == []
    assert memory.get(sid, first_doc)["pages"][0]["text"] == ""
    assert memory.get(sid, proof["id"]) == proof
    assert reader.read(sid, aid, limit=1)["evidence"][0] == proof
    assert reader.read(sid, aid, only_unread=True)["evidence"][0]["page"] == 2
    assert Path(memory.get(sid, second["document_id"])["file"]).read_bytes() == data
    assert reader.ocr(sid, aid)["processed_pages"] == 0


def test_ocr_results_before_cancellation_remain_saved(lab, monkeypatch):
    config, memory, sid, aid = lab
    reader = Documents(memory, config)
    reader.attach(sid, aid, pdf_data(scanned=True, pages=2), "scan.pdf")
    monkeypatch.setattr("agents.EnnoScholarV66.documents.ocr_status", lambda c: {"ready": True, "engine": "test"})
    monkeypatch.setattr("agents.EnnoScholarV66.documents.page_text", lambda page, c: "Recognized experiment text.")
    checks = []
    def cancel():
        checks.append(1)
        if len(checks) > 1:
            raise RuntimeError("cancelled")
    with pytest.raises(RuntimeError, match="cancelled"):
        reader.ocr(sid, aid, check=cancel)
    latest = memory.get(sid, memory.get(sid, aid)["document_ids"][-1])
    assert latest["pages"][0]["method"] == "ocr" and latest["pages"][1]["text"] == ""


def test_corrected_ocr_marks_old_analysis_for_recheck_without_erasing_it(lab, monkeypatch):
    config, memory, sid, aid = lab
    reader = Documents(memory, config)
    reader.attach(sid, aid, pdf_data(scanned=True), "scan.pdf")
    monkeypatch.setattr("agents.EnnoScholarV66.documents.ocr_status", lambda c: {"ready": True, "engine": "test"})
    monkeypatch.setattr("agents.EnnoScholarV66.documents.page_text", lambda page, c: "Results: measured error is 125.")
    reader.ocr(sid, aid)
    old = reader.read(sid, aid)["evidence"][0]
    tools = Tools(memory, config, sid)
    note = tools.execute("remember", {"title": "First reading", "text": "Measured error 125.", "refs": [old["id"]]})
    monkeypatch.setattr("agents.EnnoScholarV66.documents.page_text", lambda page, c: "Results: measured error is 12.5.")
    reader.ocr(sid, aid, force=True)
    current = reader.read(sid, aid)["evidence"][0]
    packet = source_packet(memory, sid, [aid])
    assert [e["id"] for e in packet["evidence"]] == [current["id"]]
    assert packet["notes"][0]["requires_recheck"] is True
    archived = tools.execute("recall", {"query": "", "kind": "evidence", "offset": 0, "limit": 2, "ids": [old["id"]]})
    assert archived["items"][0]["requires_recheck"] is True
    assert memory.get(sid, old["id"])["text"] == old["text"]


def test_real_local_ocr_reads_numeric_results_when_language_data_installed(tmp_path):
    data = Path(__file__).parents[2] / ".ennosmart-local/scholar-v66/tessdata"
    config = Config(data_dir=tmp_path, ocr_data_dir=data)
    if not status(config)["ready"]:
        pytest.skip("Install OCR language data for the optional real-engine test")
    with pymupdf.open(stream=pdf_data(scanned=True), filetype="pdf") as pdf:
        assert pdf[0].get_text() == ""
        recognized = page_text(pdf[0], config)
    assert "12.5" in recognized and "8.0" in recognized and "100" in recognized
