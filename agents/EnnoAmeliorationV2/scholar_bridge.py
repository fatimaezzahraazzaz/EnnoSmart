"""The only door between EnnoAmélioration V2 and EnnoScholar V66.

V2 reuses the V66 scholarly API adapters as they are (OpenAlex, Semantic Scholar,
Crossref, arXiv), and its open-access discovery and public-only downloads for full texts. No other V2 module imports EnnoScholar: a change on that side is
handled here, and tests/ennoamelioration_v2/test_scholar_bridge.py catches it offline.
"""
from __future__ import annotations

import re
import time

from agents.EnnoScholarV66.evidence import canonical_url
from agents.EnnoScholarV66.recall import words
from agents.EnnoScholarV66.retrieval import Versions, identity, pdf_links
from agents.EnnoScholarV66.sources import Sources, article_id
from agents.EnnoScholarV66.transfer import DownloadError, download

from .article_reading import is_full_text, is_html, pages_from

PROVIDERS = ("openalex", "semantic_scholar", "crossref", "arxiv")
MAX_RESULTS = 12
FULL_TEXT_BYTES = 40 * 1024 * 1024
FULL_TEXT_SECONDS = 45
MAX_ATTEMPTS = 6
PDF_LIKE = re.compile(r"\.pdf(?:$|[?#])|/pdf(?:/|$)|arxiv\.org/", re.I)


class ScholarBridge:
    def __init__(self, sources=None, fetch=download):
        self.sources = sources or Sources()
        self.versions = Versions(self.sources)
        self.fetch = fetch

    def search(self, query, per_provider=5):
        rows, errors = self.sources.search(query, PROVIDERS, limit=per_provider)
        return unique([card(r) for r in rows if r.get("title")])[:MAX_RESULTS], errors

    def lookup(self, doi):
        return card(self.sources.lookup(doi))

    def full_text(self, article, seconds=FULL_TEXT_SECONDS):
        """The free full text of a published article, found with EnnoScholar V66 (OpenAlex, Semantic Scholar,
        HAL, Unpaywall, publisher page). Only the article's DOI, title and authors leave: nothing from the dossier.

        Returns {"status": "full_text", "url", "version", "license", "pages"} or {"status": "unavailable", "attempts"}.
        """
        started = time.monotonic()

        def check():
            if time.monotonic() - started > seconds:
                raise DownloadError("timeout", "Temps de recherche du texte intégral atteint.")

        attempts, locations = [], []
        try:
            found = self.versions.find(article, check=check)
            locations = found["locations"]
            attempts += [{"source": e["provider"], "error": e["error"]} for e in found["provider_errors"]]
        except Exception as exc:  # a provider outage leaves the notice's own link to try
            attempts.append({"source": "recherche des copies", "error": getattr(exc, "code", type(exc).__name__)})
        if article.get("url"):
            locations.append({"url": article["url"], "version": "unknown"})
        queue = sorted(locations, key=lambda location: not PDF_LIKE.search(location.get("url") or ""))
        tried = set()
        while queue and len(tried) < MAX_ATTEMPTS:
            location = queue.pop(0)
            url = canonical_url(location.get("url") or "")
            if not url or url in tried:
                continue
            tried.add(url)
            try:
                check()
                remaining = max(5, seconds - (time.monotonic() - started))
                data, final, content_type = self.fetch(url, FULL_TEXT_BYTES, check, seconds=remaining, retries=1)
                if is_html(data, content_type):
                    # A publisher page often only links to the PDF (citation_pdf_url).
                    queue[0:0] = [{**location, "url": link} for link in pdf_links(data, final) if canonical_url(link) not in tried]
                pages = pages_from(data, content_type)
                if not is_full_text(pages):
                    attempts.append({"source": url, "error": "résumé ou page d'accès"})
                    continue
                if not same_paper(article, pages):
                    attempts.append({"source": url, "error": "identité non vérifiable"})
                    continue
                return {"status": "full_text", "url": final, "version": location.get("version") or "unknown",
                        "license": location.get("license") or "", "pages": pages}
            except DownloadError as exc:
                attempts.append({"source": url, "error": exc.code})
            except Exception as exc:  # unreadable file, another paper, network: try the next copy
                attempts.append({"source": url, "error": str(exc)[:160] if isinstance(exc, ValueError) else type(exc).__name__})
        return {"status": "unavailable", "attempts": attempts[-8:]}


def same_paper(article, pages):
    """EnnoScholar's identity check, plus names printed with an affiliation mark (« Gaoa », « Xiongb »)."""
    try:
        return identity(article, {"pages": pages})["status"] == "matched"
    except ValueError as exc:
        if "DOI" in str(exc):  # the first page prints another paper's DOI
            return False
    text = words(" ".join(p["text"] for p in pages[:2])[:7000])
    title = words(article.get("title", ""))
    surnames = {w for name in article.get("authors", []) if name.split() for w in words(name.split()[-1])}
    marked = any(token.startswith(name) and len(token) - len(name) <= 2 for name in surnames for token in text)
    return len(title) >= 4 and len(title & text) / len(title) >= .9 and marked


def card(row):
    """The fields a CIR argument needs, small enough for the model context."""
    return {"id": article_id(row), "title": " ".join(str(row.get("title") or "").split()),
            "authors": [a for a in row.get("authors") or [] if a][:6], "year": row.get("year"),
            "doi": row.get("doi") or "", "venue": row.get("venue") or "",
            "abstract": " ".join(str(row.get("abstract") or "").split())[:1500],
            "url": row.get("url") or "", "provider": row.get("provider", "")}


def unique(cards):
    """One card per work, keeping the copy that has an abstract; abstracts first."""
    kept = {}
    for item in cards:
        key = item["doi"] or re.sub(r"\W+", " ", item["title"].casefold()).strip()
        if key not in kept or (item["abstract"] and not kept[key]["abstract"]):
            kept[key] = item
    return sorted(kept.values(), key=lambda c: not c["abstract"])
