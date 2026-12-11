"""The open-access full text of a cited article: its useful passages, not the whole paper.

An abstract rarely gives the conditions, hypotheses and limits of a study, which a CIR state of
the art needs to show what the client's work had to find out. The passages kept first are the
methods (conditions, material, sample), the results, the discussion and the stated limits.
"""
from __future__ import annotations

import re
import unicodedata

MAX_PAGES = 60
MAX_CHARS = 400_000
CHUNK_CHARS = 1500
SECTION = re.compile(
    r"^\s*(?:([ivx]+)\.|(\d+(?:\.\d+)*)\.?)?\s*(abstract|introduction|background|related works?|literature review|"
    r"materials?(?: and methods?)?|methods?|methodology|experimental(?: setup| design| section| procedure)?|experiments?|"
    r"study (?:area|site)s?|results?(?: and discussion)?|discussion|limitations?(?: of the study)?|"
    r"conclusions?(?: and (?:future work|perspectives))?|future work|references|bibliography|acknowledge?ments?)\s*:?\s*$",
    re.I)
# A numbered heading (« 4 RESULTS », « 3.2 Threats to validity », « IV. EVALUATION ») starts a section.
NUMBERED = re.compile(r"^\s*([IVX]{1,4}|\d{1,2}(?:\.\d{1,2}){0,3}|[A-H])[.)]?\s+([A-Z][^.!?;]{1,68}?)\s*:?$")
OPEN_END = {"the", "of", "and", "to", "in", "on", "for", "with", "using", "was", "were", "is", "are", "a", "an", "by",
            "from", "at", "as", "that", "which", "de", "la", "le", "des", "du", "et", "en", "les", "un", "une"}
KIND = (("abstract", "abstract"), ("introduction", "introduction"), ("reference", "end"), ("bibliograph", "end"),
        ("acknowledg", "end"), ("threat", "limitations"), ("validity", "limitations"), ("limitation", "limitations"),
        ("conclusion", "conclusion"), ("future", "conclusion"), ("results and discussion", "discussion"),
        ("discussion", "discussion"), ("result", "results"), ("finding", "results"), ("evaluation", "results"),
        ("performance", "results"), ("rq", "results"), ("background", "related"), ("related", "related"),
        ("literature", "related"), ("state of the art", "related"), ("material", "methods"), ("method", "methods"),
        ("experiment", "methods"), ("setup", "methods"), ("design", "methods"), ("procedure", "methods"),
        ("protocol", "methods"), ("dataset", "methods"), ("data", "methods"), ("benchmark", "methods"),
        ("study", "methods"), ("site", "methods"), ("analys", "methods"), ("implementation", "methods"),
        ("approach", "methods"))
WEIGHT = {"front": 0.1, "methods": 3.0, "results": 2.5, "discussion": 3.0, "limitations": 4.0, "conclusion": 2.0,
          "body": 1.0, "introduction": 0.5, "related": 0.5, "abstract": 0.2}
LIMIT_CUES = re.compile(r"\blimitation|\bfuture (?:work|research|stud)|\bwas not\b|\bwere not\b|\bonly\b|\bhowever\b|"
                        r"\brestricted to\b|\bnot (?:tested|studied|considered|evaluated)\b|\blower\b|\bworse\b|"
                        r"\bless (?:accurate|precise|reliable)\b|\bcompared (?:with|to)\b|\bworst[- ]case\b", re.I)
# Back matter printed as « Author Contributions: Conceptualization, … » on the line itself.
BACK_MATTER = re.compile(r"^(?:author contributions?|funding|conflicts? of interest|data availability(?: statement)?|"
                         r"institutional review board|informed consent|acknowledge?ments?)\b\s*(?:statement)?\s*:", re.I)
# Measured performance (accuracy, error, coverage…) with figures: what a state of the art compares with the
# dossier's own targets (« moins de 2 % d'erreur »).
PERFORMANCE = re.compile(r"\b(?:accura(?:cy|te)|errors?|rmse|mae|mape|precision|recall|bias|r2|r²|f1|pass@\d+|"
                         r"coverage|sensitivity|uncertaint(?:y|ies)|deviation|repeatability|reproducibility)\b", re.I)
# Test conditions (site, material, sample, duration): what Angéline needs to compare a study with the dossier.
CONDITIONS = re.compile(r"\b(?:site|located|field|orchard|greenhouse|laborator(?:y|ies)|soils?|climate|depth|installed|"
                        r"conducted|duration|during|weeks?|months?|participants?|samples?|datasets?|projects?|subjects?|"
                        r"plots?|cultivars?|variet(?:y|ies)|species|temperatures?|replicat(?:e|es|ions?)|repetitions?)\b",
                        re.I)
FIGURE = re.compile(r"±\s?\d|\d\s?%|\b0[.,]\d{2,}\b")
STOP = {"the", "and", "for", "with", "from", "that", "this", "are", "was", "were", "les", "des", "une", "dans", "pour",
        "sur", "par", "avec", "qui", "que", "est", "sont", "aux", "ses", "leur", "leurs"}


def words(text):
    folded = unicodedata.normalize("NFKD", (text or "").casefold())
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    return set(re.findall(r"[a-z0-9]{3,}", folded)) - STOP


def is_html(data, content_type=""):
    return "html" in (content_type or "") or data.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html"))


def pages_from(data, content_type=""):
    """Text pages of a downloaded PDF or HTML article; figures and table layouts are not read."""
    if data.startswith(b"%PDF"):
        import pymupdf
        pages, size = [], 0
        with pymupdf.open(stream=data, filetype="pdf") as pdf:
            for number in range(min(len(pdf), MAX_PAGES)):
                text = pdf[number].get_text()
                pages.append({"page": number + 1, "text": text})
                size += len(text)
                if size > MAX_CHARS:
                    break
        return pages
    if is_html(data, content_type):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(data, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "noscript", "aside", "form"]):
            tag.decompose()
        main = soup.find("article") or soup.find("main") or soup.body or soup
        return [{"page": None, "text": main.get_text("\n", strip=True)[:MAX_CHARS]}]
    raise ValueError("Format non lisible (ni PDF ni page Web).")


def _kind(heading):
    found = words(heading) | {w for w in re.findall(r"[a-z]+", heading.lower())}
    lowered = " " + " ".join(re.findall(r"[a-z0-9]+", heading.lower())) + " "
    return next((kind for key, kind in KIND if f" {key}" in lowered or key in found), "body")


def heading(line):
    """(title, number) of a section heading, or None for a line of text. Number is "" when unnumbered."""
    if len(line) >= 90:
        return None
    if match := SECTION.match(line):
        return match.group(3), (match.group(1) or match.group(2) or "").upper()
    match = NUMBERED.match(line)
    if match and len(match.group(2).split()) <= 8 and match.group(2).split()[-1].lower() not in OPEN_END:
        return match.group(2), match.group(1)
    # « RQ1 RESULTS », « THREATS TO VALIDITY »: a short line in capitals naming a known section.
    if (line.isupper() and len(line) < 60 and 1 <= len(line.split()) <= 6
            and line.split()[-1].lower() not in OPEN_END and _kind(line) != "body"):
        return line, ""
    return None


def chunks(pages):
    """Passages of about CHUNK_CHARS characters, each with its section; the reference list is left out."""
    # Before the first heading: title, authors, journal header.
    output, lines, section, page, size = [], [], "front", None, 0
    parents = {}  # « 2 » → kind of « 2. Materials and methods », for « 2.1.1. Oscillation circuit »
    top_kind = None  # kind of the last top-level heading, for « A. Calibration » under « III. RESULTS »

    def flush():
        nonlocal lines, size
        text = "\n".join(lines).strip()
        if len(text) > 80:
            output.append({"section": section, "page": page, "text": text})
        lines, size = [], 0

    for current in pages:
        for line in current["text"].splitlines():
            line = line.strip()
            if not line:
                continue
            if BACK_MATTER.match(line) and output:
                flush()
                return [c for c in output if c["section"] != "end"]
            found = heading(line)
            if found:
                flush()
                title, number = found
                kind = _kind(title)
                if not number or re.fullmatch(r"\d{1,2}|[IVX]{1,4}", number):
                    if number:
                        parents[number] = kind
                    top_kind = kind
                else:
                    # A subsection belongs to its section: « 3.1 Sensor Variability Study » under « 3. Results and
                    # Discussion » is a result, not a method. Only stated limits and the end keep their own kind.
                    parent = parents.get(number.split(".")[0]) if "." in number or number.isdigit() else top_kind
                    if parent not in (None, "body", "front") and kind not in ("limitations", "end"):
                        kind = parent
                    elif kind == "body":
                        kind = section
                section, page = kind, current["page"]
                if section == "end" and output:
                    return output
                continue
            if not lines:
                page = current["page"]
            lines.append(line)
            size += len(line) + 1
            if size >= CHUNK_CHARS:
                flush()
    flush()
    return [c for c in output if c["section"] != "end"]


def is_full_text(pages):
    """More than an abstract or a landing page: enough text and at least two body sections."""
    found = {c["section"] for c in chunks(pages)}
    text = sum(len(p["text"]) for p in pages)
    return text >= 6000 and len(found & {"introduction", "methods", "results", "discussion", "conclusion", "limitations"}) >= 2


def passages(pages, focus="", budget=10_000):
    """The best passages within budget, in reading order: methods, results, discussion, limits, focus."""
    wanted = words(focus)
    found = chunks(pages)
    # Title and journal header are worth nothing once the body sections are known.
    found = [c for c in found if c["section"] != "front"] or found
    scores = []
    for chunk in found:
        text = chunk["text"]
        score = WEIGHT.get(chunk["section"], 1.0)
        score += min(4, len(wanted & words(text))) if wanted else 0
        score += 1 if LIMIT_CUES.search(text) else 0
        if chunk["section"] == "methods":
            score += min(1.5, 0.25 * len({m.lower().rstrip("s") for m in CONDITIONS.findall(text)}))
        if chunk["section"] not in ("introduction", "related", "abstract", "front") and FIGURE.search(text):
            measured = {m.lower() for m in PERFORMANCE.findall(text)}
            score += min(2.0, 0.5 * len(measured)) + (1 if measured and "±" in text else 0)
        scores.append(score)
    # Greedy choice: each passage already taken from a section lowers the others of that section, so that the
    # conditions, the measured results, the discussion and the limits are all read, not eight method passages.
    chosen, taken, size = set(), {}, 0
    while True:
        best = max(((scores[i] - 0.75 * taken.get(c["section"], 0), -i) for i, c in enumerate(found)
                    if i not in chosen and size + len(c["text"]) <= budget), default=None)
        if best is None:
            break
        position = -best[1]
        chosen.add(position)
        taken[found[position]["section"]] = taken.get(found[position]["section"], 0) + 1
        size += len(found[position]["text"])
    return [found[position] for position in sorted(chosen)]
