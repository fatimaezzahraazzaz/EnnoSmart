"""The tools the model can call, each checked against the conversation's real data."""
from __future__ import annotations

import re
import time
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .article_reading import passages
from .privacy import Privacy
from .store import NotFound

READ_CHARS = 24_000
ARTICLE = r"A_[a-f0-9]{16}"
CITATION_GROUP = re.compile(rf"\[({ARTICLE}(?:\s*[,;]\s*{ARTICLE})*)\]")
# What a rewrite must not drop silently: names and acronyms (LEVER, A3Test, Chain-of-Thought, SF110),
# authors before « et al. », and numbers of two digits or more (8000, 0,967, 2019, annexe 1.6.1.1).
WORD = re.compile(r"[^\W_]+(?:(?:-|(?<=\d)\.(?=\d))[^\W_]+)*")
AUTHOR = re.compile(r"([^\W\d_][^\W\d_]+)\s+et\s+al\b")
NUMBER = re.compile(r"(?<![\w.,])\d+(?:[.,]\d+)*(?!\w|[.,]\d)")
DIGIT_GROUP = re.compile(r"(?<=\d)[ \u00a0\u202f](?=\d{3}(?!\d))")
CONTEXT_WORDS = {"cir", "cii", "jei", "pme", "eti"}
REFERENCE_WORDS = {"annexe", "tableau", "figure", "section", "partie", "chapitre", "paragraphe"}


def _flat(text):
    """Lower case, no accents, no punctuation, « 8 000 » = « 8000 »: a term is searched between spaces."""
    text = unicodedata.normalize("NFKD", DIGIT_GROUP.sub("", text))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return " " + " ".join(re.sub(r"[\W_]+", " ", text).split()) + " "


def _contains(flat_text, term):
    flat = _flat(term).strip()
    forms = {flat, flat + "s"} | ({flat[:-1]} if flat.endswith("s") and len(flat) > 3 else set())
    return any(f" {form} " in flat_text for form in forms)


def key_terms(text):
    """The names, authors and figures of a passage, as written; headings in capitals are skipped."""
    terms = []
    for line in text.splitlines():
        letters = [c for c in line if c.isalpha()]
        if len(line.split()) >= 3 and letters and sum(c.isupper() for c in letters) > 0.6 * len(letters):
            continue
        line = DIGIT_GROUP.sub("", line)
        for word in WORD.findall(line):
            upper, digit = sum(c.isupper() for c in word), any(c.isdigit() for c in word)
            if (len(word) >= 3 and (upper >= 2 or (digit and upper)) and _flat(word).strip() not in CONTEXT_WORDS):
                terms.append(word)
        terms += AUTHOR.findall(line)
        for match in NUMBER.finditer(line):
            number = match.group()
            if len(number) >= 2:
                before = re.search(r"([^\W\d_]+)\s+$", line[:match.start()])
                label = before and before.group(1).lower() in REFERENCE_WORDS
                terms.append(f"{before.group(1)} {number}" if label else number)
    return list(dict.fromkeys(terms))


def _initials(text):
    """« Chain-of-Thought » → « cot »: a long form and its acronym count as the same term."""
    return {"".join(part[0] for part in word.split("-")).lower() for word in WORD.findall(text) if "-" in word}


def dropped(original, proposed, removed):
    """Terms of the original that the new text no longer contains and that removed does not mention."""
    declared_text = " | ".join(removed)
    kept, declared = _flat(proposed), _flat(declared_text)
    acronyms = _initials(proposed) | _initials(declared_text)
    missing = []
    for term in key_terms(original):
        core = term.split()[-1] if NUMBER.fullmatch(term.split()[-1]) else term
        short = "".join(part[0] for part in core.split("-")) if core.count("-") >= 2 else ""
        if not (_contains(kept, core) or _contains(declared, core) or _flat(core).strip() in acronyms
                or (short and (_contains(kept, short) or _contains(declared, short)))):
            missing.append(term)
    return missing


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReadCir(Arguments):
    first_id: str = Field(min_length=2, max_length=12, description="Premier paragraphe à lire, par exemple P1.")
    count: int = Field(ge=1, le=80, description="Nombre de paragraphes à lire.")


class SearchArticles(Arguments):
    query: str = Field(min_length=3, max_length=300,
                       description="Concepts scientifiques ; jamais le nom du client ni une information confidentielle.")


class GetArticle(Arguments):
    doi: str = Field(min_length=6, max_length=300)


class ReadArticle(Arguments):
    article_id: str = Field(min_length=18, max_length=18, description="Identifiant A_ d'un article trouvé par search_articles ou get_article.")
    focus: str = Field(max_length=300, description=(
        "Ce que tu cherches, dans la langue de l'article : conditions d'essai, matériel, échantillon, hypothèses, "
        "résultats chiffrés, limites. Vide : méthode, résultats, discussion et limites."))


class ArticleLink(Arguments):
    article_id: str = Field(min_length=18, max_length=18, description="Identifiant A_ d'un article de reference_ids.")
    dossier_ids: list[str] = Field(max_length=10, description=(
        "Paragraphes du CIR déposé (P…) qui décrivent les travaux du client concernés par cet article ; "
        "liste vide seulement pour un passage collé dans le chat."))
    relation: str = Field(min_length=10, max_length=400, description=(
        "En une phrase : ce que l'article établit sur ces travaux et sa limite pour le projet."))


class ProposeRevision(Arguments):
    paragraph_ids: list[str] = Field(max_length=30, description=(
        "Paragraphes consécutifs du CIR déposé que la proposition remplace ; liste vide pour un passage collé dans le chat."))
    original: str = Field(max_length=20_000, description="Passage d'origine collé dans le chat ; vide pour un CIR déposé.")
    proposed: str = Field(min_length=1, max_length=20_000, description=(
        "Texte final du dossier, affirmatif, sans Markdown, un paragraphe par ligne ; "
        "si un titre est remplacé, la première ligne est ce titre."))
    explanation: str = Field(min_length=1, max_length=2000, description="Ce qui a changé et pourquoi.")
    reference_ids: list[str] = Field(max_length=20, description="Identifiants A_ des articles cités dans proposed.")
    article_links: list[ArticleLink] = Field(max_length=20, description=(
        "Un lien par article de reference_ids : les travaux du dossier qu'il concerne. "
        "Un article qui ne concerne aucun travail du dossier ne se cite pas."))
    removed: list[str] = Field(max_length=30, description=(
        "Éléments du texte d'origine que proposed ne reprend plus (travaux, méthodes, sigles, auteurs, chiffres, "
        "renvois aux annexes), un par entrée avec la raison en quelques mots ; liste vide si tout est gardé."))


class DecideRevisions(Arguments):
    revision_ids: list[str] = Field(min_length=1, max_length=30)
    decision: Literal["accepted", "rejected"]


Risk = Literal["faible", "moyen", "élevé"]


class SectionRisk(Arguments):
    title: str = Field(min_length=1, max_length=200, description="Partie évaluée, par exemple « Verrou 1 ».")
    first_id: str = Field(max_length=12, description="Premier paragraphe évalué (P…) ; vide pour un passage collé.")
    last_id: str = Field(max_length=12, description="Dernier paragraphe évalué (P…) ; vide pour un passage collé.")
    risk: Risk
    findings: str = Field(min_length=1, max_length=1500, description="Ce que l'expert contesterait, et pourquoi.")
    expert_questions: list[str] = Field(max_length=6, description="Questions que l'expert poserait.")
    to_prepare: list[str] = Field(max_length=6, description="Preuves ou précisions que le consultant doit préparer.")


class RecordAssessment(Arguments):
    overall_risk: Risk
    summary: str = Field(min_length=1, max_length=1500, description="Verdict global en quelques phrases.")
    sections: list[SectionRisk] = Field(min_length=1, max_length=20)


SCHEMAS = {
    "read_cir": (ReadCir, "Lire le texte exact de paragraphes consécutifs du CIR déposé, avec leurs identifiants et leur section."),
    "search_articles": (SearchArticles, "Chercher des publications scientifiques (OpenAlex, Semantic Scholar, Crossref, arXiv) "
                        "pour étayer l'état de l'art ou un verrou. Renvoie des notices et des résumés."),
    "get_article": (GetArticle, "Vérifier une publication à partir de son DOI et l'ajouter aux articles citables."),
    "read_article": (ReadArticle, "Lire les passages utiles du texte intégral gratuit d'un article trouvé : méthode, "
                     "conditions, résultats, discussion et limites. Renvoie le résumé seul si l'article n'est pas en libre accès."),
    "propose_revision": (ProposeRevision, "Enregistrer une proposition de réécriture, affichée au consultant pour acceptation."),
    "decide_revisions": (DecideRevisions, "Accepter ou refuser des propositions, uniquement à la demande explicite du consultant."),
    "record_assessment": (RecordAssessment, "Enregistrer la pré-expertise : niveau de risque, griefs, questions de l'expert "
                          "et preuves à préparer pour chaque partie évaluée. Affichée comme un tableau des risques."),
}
LABELS = {"read_cir": "Lecture du CIR", "search_articles": "Recherche d'articles scientifiques",
          "get_article": "Vérification d'une référence", "read_article": "Lecture d'un article",
          "propose_revision": "Rédaction d'une proposition",
          "decide_revisions": "Mise à jour des propositions", "record_assessment": "Évaluation des risques"}
# The expert judges; only the improvement mode rewrites the dossier.
MODE_TOOLS = {
    "amelioration": ("read_cir", "search_articles", "get_article", "read_article", "propose_revision", "decide_revisions"),
    "expert": ("read_cir", "search_articles", "get_article", "read_article", "record_assessment"),
}


def _strict(schema):
    """Strict function calling: every property required, no defaults, nested models included."""
    for part in [schema, *schema.get("$defs", {}).values()]:
        part["required"] = list(part["properties"])
        for value in part["properties"].values():
            value.pop("default", None)
    return schema


def definitions(names=None):
    return [{"type": "function", "name": name, "description": description,
             "parameters": _strict(model.model_json_schema()), "strict": True}
            for name, (model, description) in SCHEMAS.items() if names is None or name in names]


def normalize_citations(text):
    """[A_x; A_y] becomes [A_x] [A_y] so each reference is checked and linked."""
    return CITATION_GROUP.sub(lambda m: " ".join(f"[{ref.strip()}]" for ref in re.split(r"[,;]", m[1])), text)


def cited_ids(text):
    return list(dict.fromkeys(re.findall(rf"\[({ARTICLE})\]", normalize_citations(text))))


class Tools:
    def __init__(self, store, sid, run_id, scholar, config, allowed=tuple(SCHEMAS), privacy=None):
        self.store, self.sid, self.run_id = store, sid, run_id
        self.scholar, self.config, self.allowed = scholar, config, allowed
        self.privacy = privacy or Privacy([])
        self.searches = self.downloads = 0
        self.created, self.assessed = [], []

    def execute(self, name, arguments):
        if name not in self.allowed:
            raise ValueError("Outil indisponible dans ce mode de travail.")
        model = SCHEMAS[name][0]
        return getattr(self, name)(model.model_validate(arguments))

    def _paragraphs(self):
        document = self.store.document(self.sid)
        if not document:
            raise ValueError("Aucun CIR n'est déposé dans cette conversation.")
        return document["paragraphs"]

    def read_cir(self, args):
        paragraphs = self._paragraphs()
        positions = {p["id"]: i for i, p in enumerate(paragraphs)}
        if args.first_id not in positions:
            raise ValueError(f"Paragraphe inconnu. Le document va de P1 à P{len(paragraphs)}.")
        selected, size = [], 0
        for p in paragraphs[positions[args.first_id]:positions[args.first_id] + args.count]:
            if selected and size + len(p["text"]) > READ_CHARS:
                break
            size += len(p["text"])
            selected.append({"id": p["id"], "section": p["section"], "heading": bool(p["level"]),
                             "editable": p["editable"], "text": p["text"]})
        end = positions[selected[-1]["id"]] + 1
        return {"paragraphs": selected, "next_id": paragraphs[end]["id"] if end < len(paragraphs) else None,
                "total": len(paragraphs)}

    def search_articles(self, args):
        if self.privacy.secret_in(args.query):
            # Outside databases never receive the client's identity, not even as a token.
            raise ValueError("Recherche refusée : la requête contient une information confidentielle du client. "
                             "Utilise uniquement des concepts scientifiques et techniques.")
        if self.searches >= self.config.max_searches:
            raise ValueError("Limite de recherches atteinte pour cette réponse ; utilise les articles déjà trouvés.")
        self.searches += 1
        cards, errors = self.scholar.search(args.query)
        self.store.put_articles(self.sid, cards)
        return {"articles": cards, "unavailable_sources": [e["provider"] for e in errors],
                "notice": "Notices et résumés seulement. Avant d'écrire les conditions, résultats ou limites d'un "
                          "article que tu cites, lis-le avec read_article."}

    def get_article(self, args):
        card = self.scholar.lookup(args.doi)
        self.store.put_articles(self.sid, [card])
        return card

    def read_article(self, args):
        article = next((a for a in self.store.articles(self.sid) if a["id"] == args.article_id), None)
        if article is None:
            raise ValueError("Article inconnu : trouve-le d'abord avec search_articles ou get_article.")
        saved = self.store.article_text(article["id"])
        # A copy may appear later (new repository deposit): a failed search is retried after a day.
        if saved is None or (saved["status"] != "full_text" and saved["created"] < time.time() - 86_400):
            if self.downloads >= self.config.max_article_reads:
                raise ValueError("Limite de lectures d'articles atteinte pour cette réponse : appuie-toi sur les "
                                 "textes déjà lus et sur les résumés.")
            self.downloads += 1
            # Only the article's own notice leaves; focus stays here (it may describe the client's work).
            notice = {k: v for k, v in article.items() if k != "read"}
            saved = self.store.put_article_text(article["id"], self.scholar.full_text(notice))
        if saved["status"] != "full_text":
            return {"article_id": article["id"], "acces": "résumé seulement", "abstract": article.get("abstract", ""),
                    "notice": "Texte intégral gratuit introuvable (article payant ou accès bloqué). N'écris que ce que dit "
                              "le résumé et dis-le au consultant ; il peut déposer le PDF de l'article comme document "
                              "de référence."}
        data = saved["data"]
        found = passages(data["pages"], args.focus, self.config.article_read_chars)
        self.store.mark_article_read(self.sid, article["id"], [p["section"] for p in found])
        return {"article_id": article["id"], "acces": "texte intégral", "source": data.get("url", ""),
                "version": data.get("version", ""), "licence": data.get("license", ""),
                "passages": [{"section": p["section"], "page": p["page"], "text": p["text"]} for p in found],
                "notice": "Passages choisis du texte intégral (méthode, résultats, discussion, limites, ta recherche), "
                          "pas l'article entier. Attribue à l'article seulement ce qu'ils disent ; relis avec un autre "
                          "focus si une information manque. Figures et tableaux ne sont pas lus."}

    def propose_revision(self, args):
        ids = list(dict.fromkeys(args.paragraph_ids))
        if ids:
            paragraphs = self._paragraphs()
            positions = {p["id"]: i for i, p in enumerate(paragraphs)}
            if unknown := [i for i in ids if i not in positions]:
                raise ValueError("Paragraphes inconnus : " + ", ".join(unknown))
            indexes = [positions[i] for i in ids]
            if indexes != list(range(indexes[0], indexes[0] + len(indexes))):
                raise ValueError("Les paragraphes remplacés doivent être consécutifs et dans l'ordre du document.")
            if any(not paragraphs[i]["editable"] for i in indexes):
                raise ValueError("Un tableau ne se réécrit pas ici : propose un texte pour les paragraphes voisins.")
            original = "\n".join(paragraphs[i]["text"] for i in indexes)
        else:
            original = args.original.strip()
            if not original:
                raise ValueError("Indique les paragraphes du CIR déposé, ou recopie le passage d'origine collé dans le chat.")
        refs = list(dict.fromkeys(args.reference_ids))
        known = {a["id"] for a in self.store.articles(self.sid)}
        if unknown := [ref for ref in refs if ref not in known]:
            raise ValueError("Références inconnues : " + ", ".join(unknown)
                             + ". Cite seulement des articles trouvés avec search_articles ou get_article.")
        links = self._links(args.article_links, refs)
        removed = list(dict.fromkeys(item.strip() for item in args.removed if item.strip()))
        # Shown under the card whatever the model says: nothing leaves the dossier unseen.
        missing = dropped(original, args.proposed, removed)[:40]
        revision = self.store.add_revision(self.sid, self.run_id, ids, original, args.proposed.strip(),
                                           args.explanation.strip(), refs, links, removed, missing)
        self.created.append(revision["id"])
        result = {"revision_id": revision["id"], "number": revision["number"], "status": "proposed",
                  "notice": "La proposition est affichée au consultant, qui l'accepte ou la refuse."}
        if missing:
            result["absent_sans_etre_dans_removed"] = missing
            result["notice"] += (" Ces éléments du texte d'origine n'y sont plus et ne sont pas dans removed : le consultant "
                                 "les voit sous la carte. Dis-le dans ta réponse ; si la demande était de renforcer ou "
                                 "de compléter, propose de les remettre.")
        return result

    def _links(self, article_links, refs):
        """Every cited article must touch work described in the dossier: no link, no citation."""
        links = {link.article_id: link for link in article_links}
        if extra := [ref for ref in links if ref not in refs]:
            raise ValueError("Liens pour des articles absents de reference_ids : " + ", ".join(extra))
        if missing := [ref for ref in refs if ref not in links]:
            raise ValueError("Article(s) sans lien avec les travaux du dossier : " + ", ".join(missing) + ". Indique dans "
                             "article_links les paragraphes qui décrivent les travaux concernés ; si l'article ne "
                             "concerne aucun travail du dossier, retire-le du texte et de reference_ids.")
        document = self.store.document(self.sid)
        positions = {p["id"] for p in document["paragraphs"]} if document else set()
        for ref in refs:
            ids = list(dict.fromkeys(links[ref].dossier_ids))
            if document and not ids:
                raise ValueError(f"{ref} : indique les paragraphes du dossier (P…) qui décrivent les travaux concernés.")
            if unknown := [i for i in ids if i not in positions]:
                raise ValueError(f"{ref} : paragraphes inconnus dans le dossier : " + ", ".join(unknown))
        return [{"article_id": ref, "dossier_ids": list(dict.fromkeys(links[ref].dossier_ids)),
                 "relation": links[ref].relation.strip()} for ref in refs]

    def decide_revisions(self, args):
        decided = []
        for rev in dict.fromkeys(args.revision_ids):
            try:
                revision = self.store.decide(self.sid, rev, args.decision)
            except NotFound:
                raise ValueError(f"Proposition inconnue : {rev}") from None
            decided.append({"id": revision["id"], "number": revision["number"], "status": revision["status"]})
        return {"revisions": decided}

    def record_assessment(self, args):
        ranges = [(s.first_id, s.last_id) for s in args.sections if s.first_id or s.last_id]
        if ranges:
            positions = {p["id"]: i for i, p in enumerate(self._paragraphs())}
            for first, last in ranges:
                if first not in positions or last not in positions or positions[first] > positions[last]:
                    raise ValueError(f"Plage de paragraphes invalide : {first}–{last}. Indique le premier puis le dernier paragraphe évalué.")
        assessment = self.store.add_assessment(self.sid, self.run_id, args.model_dump())
        self.assessed.append(assessment["id"])
        return {"assessment_id": assessment["id"], "notice": "Le tableau des risques est affiché au consultant."}
