"""Parse reference text, compare scholarly records and check abstract-level evidence."""

import re
import unicodedata
from difflib import SequenceMatcher
from urllib.parse import unquote

from .llm import assess_claim, llm_enabled, parse_candidate


DOI = re.compile(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.I)
URL = re.compile(r"https?://[^\s<>\[\]，。]+", re.I)
ARXIV = re.compile(
    r"(?:arxiv\s*:\s*|arxiv\.org/(?:abs|pdf)/|10\.48550/arxiv\.)"
    r"(\d{4}\.\d{4,5}|[a-z][a-z0-9.-]*/\d{7})(?:v\d+)?",
    re.I,
)
YEAR = re.compile(r"(?<!\d)(?:18|19|20)\d{2}(?!\d)")
TITLE_NEGATION = frozenset({"no", "non", "not", "without", "neither", "never", "lack", "absence"})
# These letters remain distinct characters after Unicode canonical decomposition.
NAME_TRANSLITERATION = str.maketrans({"ł": "l", "ø": "o", "đ": "d", "ð": "d", "ı": "i", "æ": "ae", "œ": "oe"})
APA_YEAR = re.compile(r"\(((?:18|19|20)\d{2})[a-z]?\)\s*[.．]?\s*", re.I)
APA_AUTHOR = re.compile(r"(?:^\s*&?\s*|,\s*&?\s*)([^,]+?),\s*((?:[A-Z]\.\s*(?:-\s*)?)+)")
GB_TYPE = re.compile(r"\[([JCDMRPNSGKOABZ])(?:/[A-Z]{2})?\]", re.I)
CJK = re.compile(r"[\u3400-\u9fff]")
MARKER_RANGE = r"\d{1,6}(?:\s*[-–—－]\s*\d{1,6})?"
MARKER_PATTERN = rf"\[\s*({MARKER_RANGE}(?:\s*[,，;；]\s*{MARKER_RANGE})*)\s*\]"
MARKERS = re.compile(MARKER_PATTERN)
SENTENCE_END = re.compile(
    r"(?:[。！？!?]|(?<!\bet al)(?<!\be\.g)(?<!\bi\.e)(?<!\b[A-Z])\."
    r"(?=$|\s|[\[”’\"')]))[”’\"')）]*"
    rf"(?:[^\S\r\n]*{MARKER_PATTERN}[。！？!?\.]?)*|\r?\n"
)


def _strip_url_tail(value):
    value = value.rstrip(".,;:!?\"'。；）")
    while value.endswith(")") and value.count(")") > value.count("("):
        value = value[:-1].rstrip(".,;:!?")
    return value


def normalize(value):
    if not value:
        return ""
    cleaned = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(re.sub(r"[^\w]+|_", " ", cleaned).split())


def _doi(value):
    match = DOI.search(unquote(value or ""))
    return _strip_url_tail(match.group()).casefold() if match else None


def _apa_authors(value):
    return [f"{match[1].strip()}, {match[2].strip()}" for match in APA_AUTHOR.finditer(value)]


def _listed_authors(value):
    value = re.sub(r"\s*(?:[,&，]\s*)?(?:et al\.?|等)\s*$", "", value, flags=re.I)
    return [part.strip(" .&") for part in re.split(r"[,，;；、]|\s+and\s+", value) if part.strip(" .&")]


def _venue(value):
    value = re.sub(r"^(?:in\s+)", "", value.strip(" .．,，"), flags=re.I)
    value = re.split(r"[,，]\s*(?:\d|vol\.|no\.|pp?\.)|\s*\(pp?\.\s*\d|https?://", value, maxsplit=1, flags=re.I)[0]
    value = re.split(r"[,，]\s*(?:doi|arxiv)\s*:", value, maxsplit=1, flags=re.I)[0]
    return value.strip(" .．,，") or None


def _title_and_venue(value):
    # A reference title ends at a period followed by whitespace, or Chinese punctuation.
    parts = re.split(r"(?<!\b[A-Z])[.!?](?:\s+|$)|[。！？．]", value, maxsplit=1)
    title = parts[0].strip(" .．,，\"“”") or None
    return title, _venue(parts[1]) if len(parts) > 1 else None


def _year(value):
    match = YEAR.search(value)
    return int(match.group()) if match else None


def parse_reference(raw):
    normalized = unicodedata.normalize("NFKC", raw).strip()
    url_match = URL.search(normalized)
    arxiv_match = ARXIV.search(normalized)
    doi = _doi(normalized)
    url = _strip_url_tail(url_match.group()) if url_match else None
    text = URL.sub("", normalized)
    text = DOI.sub("", text)
    text = re.sub(r"\b(?:doi\s*:|arxiv\s*:).*$", "", text, flags=re.I).strip(" .．,，")
    year = _year(text)
    title, venue, authors = None, None, []

    apa = APA_YEAR.search(text)
    gb = GB_TYPE.search(text)
    quoted = re.search(r'["“]([^"”]+)["”]', text)
    if gb:
        prefix = text[:gb.start()].strip()
        parts = re.split(r"(?<!\b[A-Z])\.(?:\s+|(?=[\u3400-\u9fff]))|[。．]", prefix, maxsplit=1)
        title = parts[-1].strip() or None
        authors = _listed_authors(parts[0]) if len(parts) > 1 else []
        publication = text[gb.end():]
        venue = _venue(publication)
        year = _year(publication)
    elif quoted and (not apa or quoted.start() < apa.start()):
        title = quoted.group(1).strip(" ,，") or None
        authors = _listed_authors(text[:quoted.start()].strip(" ,，"))
        publication = text[quoted.end():]
        venue = _venue(publication)
        year = _year(publication)
    elif apa:
        year = int(apa[1])
        prefix = text[:apa.start()].strip()
        suffix = text[apa.end():].strip()
        authors = _apa_authors(prefix)
        if not authors and re.search(r"\bet al\.?$", prefix, re.I):
            authors = _listed_authors(prefix)
        if authors or not prefix:
            title, venue = _title_and_venue(suffix)
        elif prefix.endswith(".") and len(prefix.split()) >= 3 and "," not in prefix:
            title, venue = prefix.rstrip("."), _venue(suffix)
        elif suffix and CJK.search(prefix) and not re.search(r"[.。．]", prefix):
            authors = _listed_authors(prefix)
            title, venue = _title_and_venue(suffix)
    elif text and not year and not text.casefold().startswith(("arxiv", "doi", "https")) and not url:
        title = text

    return {
        "title": title,
        "authors": authors,
        "year": year,
        "venue": venue,
        "doi": doi,
        "arxiv_id": arxiv_match[1].lower() if arxiv_match else None,
        "url": url if not url or not _doi(url) else None,
    }


async def parse_with_llm(client, raw):
    parsed = parse_reference(raw)
    if parsed["title"] or not llm_enabled() or normalize(raw) == normalize(parsed["doi"]):
        return parsed
    fields = await parse_candidate(client, raw)
    if not fields:
        return parsed
    explicit = normalize(raw)
    for key in ("title", "venue"):
        value = fields.get(key)
        if isinstance(value, str) and normalize(value) and normalize(value) in explicit:
            parsed[key] = value.strip()
    if isinstance(fields.get("authors"), list):
        parsed["authors"] = [
            value.strip() for value in fields["authors"][:30]
            if isinstance(value, str) and normalize(value) and normalize(value) in explicit
        ]
    year = fields.get("year")
    if type(year) is int and str(year) in YEAR.findall(raw):
        parsed["year"] = year
    return parsed


def _name_parts(value):
    transliterated = value.casefold().translate(NAME_TRANSLITERATION)
    plain = "".join(c for c in unicodedata.normalize("NFKD", transliterated) if not unicodedata.combining(c))
    if "," in plain:
        surname, given = plain.split(",", 1)
        return normalize(surname), tuple(normalize(given).split())
    parts = normalize(plain).split()
    if len(parts) > 1 and len(parts[-1]) == 1 and len(parts[0]) > 1:
        return parts[0], tuple(parts[1:])
    if parts:
        return parts[-1], tuple(parts[:-1])
    return "", ()


def _name_match(left, right):
    surname, given = left
    indexed_surname, indexed_given = right
    if not surname or surname != indexed_surname:
        return 0
    if not given or not indexed_given:
        return 2 if CJK.search(surname) and len(surname) > 1 else 1
    for a, b in zip(given, indexed_given):
        if a != b and not (a[0] == b[0] and min(len(a), len(b)) == 1):
            return 0
    return 2


def _authors(values):
    return [_name_parts(value) for value in values if value]


def _author_matches(claimed, indexed):
    available = list(indexed)
    strong, weak = 0, 0
    for strength in (2, 1):
        remaining = []
        for author in claimed:
            match = next((i for i, item in enumerate(available) if _name_match(author, item) == strength), None)
            if match is None:
                remaining.append(author)
            else:
                available.pop(match)
                if strength == 2:
                    strong += 1
                else:
                    weak += 1
        claimed = remaining
    return strong, weak


def _critical_title_conflict(left, right):
    left, right = left.split(), right.split()
    numbers = [token for token in left if any(c.isdecimal() for c in token)]
    indexed_numbers = [token for token in right if any(c.isdecimal() for c in token)]
    if numbers != indexed_numbers:
        return True
    return (set(left) & TITLE_NEGATION) != (set(right) & TITLE_NEGATION)


def _is_preprint(candidate):
    publication_type = normalize(candidate.get("publication_type"))
    venue = normalize(candidate.get("venue"))
    return publication_type in {"preprint", "posted content", "postedcontent"} or venue == "arxiv"


def _arxiv(candidate):
    if candidate.get("arxiv_id"):
        return re.sub(r"v\d+$", "", candidate["arxiv_id"].lower())
    match = ARXIV.search(candidate.get("doi") or "")
    return match[1].lower() if match else None


def _same_record(left, right):
    if left.get("doi") and right.get("doi"):
        return left["doi"] == right["doi"]
    if bool(left.get("is_retraction_notice")) != bool(right.get("is_retraction_notice")):
        return False
    if _arxiv(left) and _arxiv(left) == _arxiv(right):
        return True
    if not normalize(left.get("title")) or normalize(left["title"]) != normalize(right.get("title")):
        return False
    if not left.get("year") or left["year"] != right.get("year"):
        return False
    left_authors = _authors(left.get("authors") or [])
    right_authors = _authors(right.get("authors") or [])
    strong, _ = _author_matches(left_authors, right_authors)
    left_venue, right_venue = left.get("venue"), right.get("venue")
    if left_venue and right_venue and _different_venue(left_venue, right_venue):
        return False
    return bool(strong and _name_match(left_authors[0], right_authors[0]))


def _merge(left, right):
    for key in ("source", "source_links", "retraction_links"):
        left[key] = list(dict.fromkeys([*(left.get(key) or []), *(right.get(key) or [])]))
    statuses = (left.get("is_retracted"), right.get("is_retracted"))
    left["is_retraction_notice"] = bool(left.get("is_retraction_notice") or right.get("is_retraction_notice"))
    left["is_retracted"] = True if True in statuses else False if False in statuses else None
    if left["is_retraction_notice"]:
        left["is_retracted"] = False
    if _is_preprint(left) and not _is_preprint(right) and right.get("venue"):
        for key in ("venue", "year", "url", "publication_type"):
            if right.get(key):
                left[key] = right[key]
    for key in ("title", "doi", "arxiv_id", "year", "venue", "url", "publication_type"):
        if not left.get(key) and right.get(key):
            left[key] = right[key]
    if len(right.get("authors") or []) > len(left.get("authors") or []):
        left["authors"] = right["authors"]
    if right.get("abstract") and not left.get("abstract"):
        left["abstract"] = right["abstract"]
        left["abstract_source"] = right.get("abstract_source")


VENUE_STOP = {"a", "an", "advances", "conference", "international", "of", "on", "in", "proc", "proceedings", "the"}
VENUE_ALIASES = {
    "acl": {"association", "computational", "linguistics"},
    "hlt": {"human", "language", "technologies"},
    "naacl": {"north", "american", "chapter", "association", "computational", "linguistics"},
    "nips": {"neural", "information", "processing", "systems"},
    "neurips": {"neural", "information", "processing", "systems"},
}


def _venue_tokens(value):
    tokens = set(normalize(value).split()) - VENUE_STOP
    expanded = set()
    for token in tokens:
        if not token.isdigit():
            expanded.update(VENUE_ALIASES.get(token, {token}))
    return expanded


def _different_venue(left, right):
    tokens = _venue_tokens(left)
    indexed = _venue_tokens(right)
    if not tokens or not indexed or tokens <= indexed or indexed <= tokens:
        return False
    if re.fullmatch(r"(?:[A-Z][A-Z\s.\-]{1,14})", left) or re.fullmatch(r"(?:[A-Z][A-Z\s.\-]{1,14})", right):
        return False  # Abbreviated venue labels are often source-specific.
    return len(tokens & indexed) / min(len(tokens), len(indexed)) < 0.5


def _same_venue(left, right):
    tokens = _venue_tokens(left)
    indexed = _venue_tokens(right)
    return bool(tokens and indexed and (tokens <= indexed or indexed <= tokens))


def _metrics(parsed, candidate):
    claimed_title = normalize(parsed["title"])
    title_text = candidate.get("title") or ""
    if candidate.get("is_retracted") and not candidate.get("is_retraction_notice"):
        title_text = re.sub(r"^\s*retracted\s*[:—–-]\s*", "", title_text, flags=re.I)
        claimed_title = re.sub(r"^retracted\s+", "", claimed_title)
    indexed_title = normalize(title_text)
    title = SequenceMatcher(None, claimed_title, indexed_title).ratio() if claimed_title and indexed_title else 0.0
    claimed_authors = _authors(parsed["authors"])
    indexed_authors = _authors(candidate.get("authors") or [])
    overlap, weak_overlap = _author_matches(claimed_authors, indexed_authors)
    any_overlap = overlap + weak_overlap
    year_gap = abs(parsed["year"] - candidate["year"]) if parsed["year"] and candidate.get("year") else None
    doi_match = bool(parsed["doi"] and _doi(parsed["doi"]) == candidate.get("doi"))
    arxiv_match = bool(_arxiv(parsed) and _arxiv(parsed) == _arxiv(candidate))
    preprint = _is_preprint(candidate) and normalize(parsed["venue"]) != "arxiv"
    author_score = min(overlap + 0.5 * weak_overlap, 2) / 2 if claimed_authors and indexed_authors else 0.5
    year_score = float(year_gap <= 1) if year_gap is not None else 0.5
    score = 1.0 if doi_match or arxiv_match else 0.72 * title + 0.18 * author_score + 0.10 * year_score

    issues = []
    if parsed["doi"] and not doi_match:
        issues.append("引文中的 DOI 与匹配记录不一致。" if candidate.get("doi") else "匹配记录未收录引文中的 DOI。")
    if claimed_title and indexed_title and (title < 0.88 or _critical_title_conflict(claimed_title, indexed_title)):
        issues.append("题名与匹配记录有差异。")
    if claimed_authors and indexed_authors and not any_overlap:
        issues.append("作者与匹配记录有差异。")
    elif claimed_authors and indexed_authors and any_overlap and not _name_match(claimed_authors[0], indexed_authors[0]):
        issues.append("第一作者与匹配记录有差异。")
    elif len(claimed_authors) >= 2 and len(indexed_authors) >= len(claimed_authors) and any_overlap < len(claimed_authors):
        issues.append("部分作者与匹配记录有差异。")
    if year_gap and (not preprint or year_gap > 1):
        issues.append("年份与匹配记录有差异。")
    if parsed["venue"] and candidate.get("venue") and not preprint and _different_venue(parsed["venue"], candidate["venue"]):
        issues.append("发表刊物与匹配记录有差异。")
    return {
        "score": round(score, 4),
        "title_similarity": round(title, 4),
        "author_overlap": overlap,
        "year_match": year_gap is not None and year_gap <= 1,
        "exact_title": bool(claimed_title and claimed_title == indexed_title),
        "exact_year": year_gap == 0,
        "doi_match": doi_match,
        "arxiv_match": arxiv_match,
        "metadata_issues": issues,
    }


def rank_matches(parsed, candidates):
    grouped = []
    for candidate in sorted(candidates, key=lambda item: not bool(item.get("doi"))):
        current = {**candidate, "doi": _doi(candidate.get("doi"))}
        matches = [item for item in grouped if _same_record(item, current)]
        if len(matches) == 1:
            _merge(matches[0], current)
        else:
            grouped.append(current)
    for item in grouped:
        item.update(_metrics(parsed, item))
    return sorted(
        grouped,
        key=lambda item: (
            item["doi_match"], item["arxiv_match"], not item.get("is_retraction_notice"),
            item["score"] - 0.15 * bool(item["metadata_issues"]),
        ),
        reverse=True,
    )


def classify(parsed, ranked, raw=""):
    local_review = not parsed["doi"] and CJK.search(raw or parsed["title"] or parsed["venue"] or "")
    if not ranked:
        return "manual_review" if local_review else "not_found"

    best = ranked[0]
    identity = best["doi_match"] or best["arxiv_match"]
    title = best["title_similarity"]
    venue_match = _same_venue(parsed["venue"], best.get("venue"))
    corroborated = best["author_overlap"] or (best["year_match"] and venue_match)
    likely = title >= 0.88 or (title >= 0.75 and corroborated)
    if not (identity or likely):
        return "manual_review" if local_review else "not_found"
    if not identity and best.get("is_retraction_notice"):
        return "manual_review" if local_review else "not_found"

    safe_retraction_match = identity or (best["exact_title"] and best["exact_year"] and best["author_overlap"])
    if best.get("is_retracted") and not best.get("is_retraction_notice") and safe_retraction_match and not best["metadata_issues"]:
        return "retracted"
    if best["metadata_issues"]:
        return "metadata_mismatch"
    if best.get("is_retracted") and not best.get("is_retraction_notice"):
        return "manual_review"
    if local_review or not identity and (
        not corroborated or (parsed["authors"] and not best.get("authors")) or (parsed["year"] and not best.get("year"))
    ):
        return "manual_review"
    return "verified"


def suggest(candidate):
    authors = candidate.get("authors") or []
    lead = ", ".join(authors[:3])
    if len(authors) > 3:
        lead += ", et al."
    if candidate.get("year"):
        lead = f"{lead} ({candidate['year']})".strip()
    parts = [lead, candidate.get("title"), candidate.get("venue")]
    reference = " ".join(value if value.endswith((".", "?", "!", "。")) else f"{value}." for value in parts if value)
    links = candidate.get("source_links") or []
    url = candidate.get("url") or (links[0] if links else "")
    doi = candidate.get("doi")
    link = f"https://doi.org/{doi}" if doi and (not _arxiv(candidate) or not url or _is_preprint(candidate)) else url
    return f"{reference} {link}".strip()


def _cites(marker, index):
    for part in re.split(r"[,，;；]", marker):
        bounds = re.split(r"[\-–—－]", part)
        start = int(bounds[0])
        end = int(bounds[1]) if len(bounds) == 2 else start
        if start <= index <= end:
            return True
    return False


def extract_context_info(body, index):
    snippets = []
    count = 0
    start = 0
    for end in [*(match.end() for match in SENTENCE_END.finditer(body)), len(body)]:
        sentence = body[start:end].strip()
        if sentence and any(_cites(match[1], index) for match in MARKERS.finditer(sentence)):
            count += 1
            if len(snippets) < 2:
                snippets.append(sentence)
        start = end
    return "\n".join(snippets), count


def extract_context(body, index):
    return extract_context_info(body, index)[0]
