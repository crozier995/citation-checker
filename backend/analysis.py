"""Parse reference text, compare scholarly records and check abstract-level evidence."""

import json
import re
import unicodedata
from difflib import SequenceMatcher
from urllib.parse import unquote

import rispy

from .acl_catalog import identifier as acl_identifier
from .llm import assess_claim, llm_enabled, parse_candidate


DOI = re.compile(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.I)
URL = re.compile(r"https?://[^\s<>\[\]，。]+", re.I)
ARXIV = re.compile(
    r"(?:\barxiv\s*:\s*|\b(?:www\.|export\.)?arxiv\.org/(?:abs|pdf|html)/|10\.48550/arxiv\.)"
    r"(\d{2}(?:0[1-9]|1[0-2])\.\d{4,5}|[a-z][a-z0-9.-]*/\d{7})(?:v\d+)?(?!\d)",
    re.I,
)
PMID = re.compile(r"(?:\bPMID\s*:?\s*|https?://(?:pubmed\.ncbi\.nlm\.nih\.gov/|(?:www\.)?ncbi\.nlm\.nih\.gov/pubmed/))([1-9]\d{0,8})(?!\w)", re.I)
PMCID = re.compile(r"(?:\bPMCID\s*:?\s*|\bPMC(?:\s+CID)?\s*:\s*|https?://(?:(?:www\.)?ncbi\.nlm\.nih\.gov/pmc/|pmc\.ncbi\.nlm\.nih\.gov/)articles/)(PMC[1-9]\d{0,9})(?!\w)", re.I)
BARE_PMCID = re.compile(r"PMC[1-9]\d{0,9}", re.I)
YEAR = re.compile(r"(?<!\d)(?:18|19|20)\d{2}(?!\d)")
TITLE_NEGATION = frozenset({"no", "non", "not", "without", "neither", "never", "lack", "absence"})
# These letters remain distinct characters after Unicode canonical decomposition.
NAME_TRANSLITERATION = str.maketrans({"ł": "l", "ø": "o", "đ": "d", "ð": "d", "ı": "i", "æ": "ae", "œ": "oe"})
APA_YEAR = re.compile(r"\(((?:18|19|20)\d{2})[a-z]?\)\s*[.．]?\s*", re.I)
APA_AUTHOR = re.compile(r"(?:^\s*&?\s*|,\s*&?\s*)([^,]+?),\s*((?:[A-Z]\.\s*(?:-\s*)?)+)")
GB_TYPE = re.compile(r"\[(J|C|D|M|R|P|N|S|G|K|O|A|B|Z|DS|CP|EB|DB|CM)(?:/[A-Z]{2})?\]", re.I)
GB_CONFERENCE_YEAR = re.compile(r"[,;，；.。．]\s*((?:18|19|20)\d{2})[a-z]?(?=\s*(?:[:：,，;；.。．(\[]|$))", re.I)
CJK = re.compile(r"[\u3400-\u9fff]")
REFERENCE_PREFIX = re.compile(r"^(?:[\[［【]\s*(\d{1,6})\s*[\]］】]|[(（]\s*(\d{1,6})\s*[)）]|(\d{1,6})[.．、)）](?!\d))\s*")
REFERENCE_HEADING = re.compile(r"^(?:参考文献|参考资料|references|bibliography|works cited)\s*[:：]?\s*$", re.I)
BIB_ENTRY = re.compile(r"@([a-z]+)[ \t\r\n]*([{(])", re.I)
BIB_LINE = re.compile(r"^[ \t]*@[a-z]+[ \t]*[{(]", re.I | re.M)
BIB_FIELD = re.compile(r"\s*([a-z][a-z0-9_-]*)\s*=\s*", re.I)
BIB_TOKEN = re.compile(r'\\.|[{}()"]')
RIS_START = re.compile(r"^TY\s{1,4}-\s*\S")
RIS_END = re.compile(r"^ER\s{1,4}-\s*$")
NBIB_START = re.compile(r"^PMID[ \t]*-[ \t]+[1-9]\d{0,8}\s*$")
NBIB_TAG = re.compile(r"^([A-Z]{2,4})[ \t]*-[ \t]+(.*)$")
NBIB_METADATA = {"PMID", "TI", "FAU", "AU", "CN", "DP", "JT", "TA", "AID", "LID", "PMC"}
IDENTIFIER_LINE = re.compile(r"^(?:doi|arxiv|pmid|pmcid|acl(?:\s+anthology)?(?:\s+id)?)\s*:", re.I)
FIELD_SEPARATOR = re.compile(r"(?<!\b[A-Z])[.!?](?:\s+|$)|[。！？．]|(?<=[\u3400-\u9fff])\.(?=\S)")
NAMES_LAST_FIRST = re.compile(r"^([^\W\d_][\w’'.-]*(?:\s+[^\W\d_][\w’'.-]*)*?)\s+([A-Z](?: ?[A-Z]){0,2})$")
VENUE_DATE = re.compile(r"\s*[,;.]?\s+(?:18|19|20)\d{2}[a-z]?(?=[\s,;:.()]|$)", re.I)
BIB_ACCENTS = {"'": "\u0301", "\x60": "\u0300", '"': "\u0308", "~": "\u0303", "^": "\u0302", "c": "\u0327", "v": "\u030c", "=": "\u0304"}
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


def _bib_group(text, start, stop=None):
    """Read one braced, parenthesized or quoted BibTeX value, including nested braces."""
    pairs = {"{": "}", "(": ")", '"': '"'}
    closing = [pairs[text[start]]]
    for match in BIB_TOKEN.finditer(text, start + 1, len(text) if stop is None else stop):
        char = match.group()
        if char == closing[-1]:
            closing.pop()
            if not closing:
                return match.end()
        elif char == "{" or (char == '"' and closing == [")"]):
            closing.append(pairs[char])
    return None


def _csl_records(raw):
    if not raw.startswith(("{", "[")):
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    records = value if isinstance(value, list) else [value]
    if records and all(isinstance(item, dict) and isinstance(item.get("type"), str) and
                       isinstance(item.get("title"), str) and item["title"].strip() for item in records):
        return records
    return None


def is_structured_reference(raw):
    raw = raw.lstrip()
    return bool(BIB_ENTRY.match(raw) or RIS_START.match(raw) or
                NBIB_START.fullmatch(raw.split("\n", 1)[0]) or _csl_records(raw))


def split_references(text):
    text = re.sub(r"\r\n?|\v|\f|\x1c|\x1d|\x1e|\x85|\u2028|\u2029", "\n", text).lstrip("\ufeff")
    records = _csl_records(text.strip())
    if records is not None:
        entries = [json.dumps(item, ensure_ascii=False) for item in records]
        return [(index, raw, raw) for index, raw in enumerate(entries, 1)]
    rows = []
    pending = []
    index = None
    parser_first = ""
    numbered = False
    record_format = None
    indentation = 0

    def flush():
        if pending:
            raw = "\n".join(pending)
            reference = "\n".join([parser_first, *pending[1:]]).strip()
            if reference:
                rows.append((index if index is not None else len(rows) + 1, raw, reference))
            pending.clear()

    position = 0
    while position < len(text):
        endline = text.find("\n", position)
        endline = len(text) if endline < 0 else endline
        line = text[position:endline]
        compact = line.strip().lstrip("\ufeff")
        start = position + len(line) - len(line.lstrip())
        position = endline + 1

        ris_start, nbib_start = RIS_START.match(compact), NBIB_START.fullmatch(compact)
        if record_format == "ris" and not (ris_start or nbib_start):
            pending.append(compact)
            if RIS_END.fullmatch(compact):
                flush()
                record_format = None
            continue
        if record_format == "nbib" and compact and not (ris_start or nbib_start):
            pending.append(line.rstrip())
            continue
        if ris_start or nbib_start:
            flush()
            pending.append(compact)
            index, parser_first, numbered = None, compact, False
            record_format = "ris" if ris_start else "nbib"
            continue
        if bib := BIB_ENTRY.match(text, start):
            flush()
            following = BIB_LINE.search(text, position)
            stop = following.start() if following else len(text)
            end = _bib_group(text, bib.end() - 1, stop) or stop
            if bib[1].casefold() not in {"comment", "preamble", "string"}:
                raw = text[start:end]
                rows.append((len(rows) + 1, raw.rstrip(), raw.rstrip()))
            position = end
            continue
        if not compact or REFERENCE_HEADING.fullmatch(compact) or re.fullmatch(r"\x60{3}(?:bibtex|ris|json)?", compact, re.I):
            flush()
            numbered = False
            record_format = None
            continue
        marker = REFERENCE_PREFIX.match(compact)
        unnumbered = compact[marker.end():].strip() if marker else compact
        if not marker and pending and (
                numbered or len(line) - len(line.lstrip()) > indentation
                or (IDENTIFIER_LINE.search(compact) and not IDENTIFIER_LINE.search(parser_first) and len(parser_first.split()) > 2)):
            pending.append(compact)
            continue
        flush()
        index = int(next(n for n in marker.groups() if n is not None)) if marker else None
        parser_first, numbered = unnumbered, bool(marker)
        indentation = len(line) - len(line.lstrip())
        pending.append(compact)
    flush()
    return rows


def _apa_authors(value):
    return [f"{match[1].strip()}, {match[2].strip()}" for match in APA_AUTHOR.finditer(value)]


def _listed_authors(value):
    value = re.sub(r"\s*(?:[,&，、]\s*)?(?:\bet\s+al\.?|等)\s*$", "", value, flags=re.I)
    authors = []
    for part in re.split(r"[,，;；、&]|\s+and\s+", value):
        part = part.strip(" .")
        if part:
            vancouver = NAMES_LAST_FIRST.fullmatch(part)
            authors.append(f"{vancouver[1]}, {' '.join(vancouver[2].replace(' ', ''))}" if vancouver else part)
    return authors


def _formatted_authors(value):
    if re.match(r"^[A-Z]\.\s*\w", value):
        return _listed_authors(value)  # IEEE usually puts given initials before surnames.
    if names := _apa_authors(value):
        return names
    # MLA and Chicago put the first author's surname before a comma and a complete given name.
    parts = re.split(r",?\s+(?:and|&)\s+", value, maxsplit=1, flags=re.I)
    first = re.fullmatch(r"([^\W\d_][\w’'. -]+),\s*([^\W\d_][\w’'. -]+)\.?", parts[0].strip())
    if first and not CJK.search(parts[0]) and not NAMES_LAST_FIRST.fullmatch(first[2]):
        return [f"{first[1]}, {first[2].rstrip('.')}", *(_listed_authors(parts[1]) if len(parts) > 1 else [])]
    return _listed_authors(value)


def _venue(value):
    value = re.sub(r"^(?:in\s+)", "", value.strip(" .．,，:：;；"), flags=re.I)
    value = re.split(r"[,，]\s*(?:\d|vol\.|no\.|pp?\.)|\s*\(pp?\.\s*\d|https?://", value, maxsplit=1, flags=re.I)[0]
    value = re.split(r"[,，]?\s+(?:doi|arxiv|pmid|pmcid)\s*:|[,，]\s*(?:doi|arxiv|pmid|pmcid)\s*:", value, maxsplit=1, flags=re.I)[0]
    value = VENUE_DATE.split(value, maxsplit=1)[0]
    return value.strip(" .．,，:：;；《》") or None


def _title_and_venue(value):
    # A reference title ends at a period followed by whitespace, or Chinese punctuation.
    parts = FIELD_SEPARATOR.split(value, maxsplit=1)
    title = parts[0].strip(" .．,，\"“”") or None
    return title, _venue(parts[1]) if len(parts) > 1 else None


def _year(value):
    match = YEAR.search(value or "")
    return int(match.group()) if match else None


def _bib_text(value):
    value = re.sub(r"\\([&_#$%])", r"\1", value)
    value = re.sub(r"""\\(['"\x60~^cv=])\s*(?:\{([a-z])\}|([a-z]))""",
                   lambda match: (match[2] or match[3]) + BIB_ACCENTS[match[1].lower()], value, flags=re.I)
    return unicodedata.normalize("NFC", " ".join(value.replace("{", "").replace("}", "").split()))


def _bib_metadata(text):
    entry = BIB_ENTRY.match(text)
    if not entry:
        return None
    if _bib_group(text, entry.end() - 1) != len(text):
        return {}
    first_comma = text.find(",", entry.end())
    if first_comma < 0:
        return {}
    fields = {}
    position, stop = first_comma + 1, len(text) - 1
    while position < stop:
        field = BIB_FIELD.match(text, position)
        if not field:
            break
        start = field.end()
        fragments = []
        literal = True
        while start < stop:
            wrapped = text[start] in '{"'
            if wrapped:
                end = _bib_group(text, start)
                if end is None:
                    return fields
                fragments.append(text[start + 1:end - 1])
            else:
                atom = re.match(r"[^,#\s})]+", text[start:stop])
                if not atom:
                    return fields
                end = start + atom.end()
                # A bare word is a database macro. Only literal numeric values are self-contained.
                if atom[0].isdigit():
                    fragments.append(atom[0])
                else:
                    literal = False
            separator = re.match(r"\s*(,|#|$)\s*", text[end:stop])
            if not separator:
                return fields
            start = end + separator.end()
            if separator[1] != "#":
                break
        if literal:
            fields[field[1].casefold()] = "".join(fragments)
        position = start
    return fields


def _structured_fields(title=None, authors=(), year=None, venue=None, doi=None, url=None,
                       arxiv=None, pmid=None, pmcid=None, acl=None):
    url_match = URL.search(url or "")
    url = _strip_url_tail(url_match.group()) if url_match else None
    if bare_pmcid := BARE_PMCID.fullmatch(pmcid or ""):
        pmcid = f"PMCID: {bare_pmcid.group()}"
    return {"title": title or None, "authors": list(authors), "year": year, "venue": venue or None,
            **_parse_identifiers(" ".join(value for value in (doi, url, arxiv, pmid, pmcid, acl) if value)),
            "url": url if not _doi(url) else None}


def _first_text(value):
    if isinstance(value, list):
        return next((item for item in value if isinstance(item, str) and item.strip()), "")
    return value if isinstance(value, str) else ""


def _pubmed_fields(raw):
    values = {}
    active = None
    for line in raw.splitlines():
        if match := NBIB_TAG.match(line):
            active = match[1] if match[1] in NBIB_METADATA else None
            if active:
                values.setdefault(active, []).append(match[2].strip())
        elif active and line[:1].isspace() and line.strip():
            values[active][-1] += " " + line.strip()
    authors = values.get("FAU") or [name for author in values.get("AU", []) for name in _listed_authors(author)]
    authors += values.get("CN", [])
    doi = next((value for value in [*values.get("AID", []), *values.get("LID", [])] if value.endswith("[doi]")), None)
    return _structured_fields(
        _first_text(values.get("TI")), authors, _year(_first_text(values.get("DP"))),
        _first_text(values.get("JT") or values.get("TA")), doi,
        pmid=f"PMID: {_first_text(values.get('PMID'))}", pmcid=_first_text(values.get("PMC")),
    )


def _structured_reference(raw):
    if (items := _csl_records(raw)) and len(items) == 1:
        item = items[0]
        authors = []
        names = item.get("author")
        if isinstance(names, list):
            for name in names:
                if not isinstance(name, dict):
                    continue
                family = " ".join(filter(None, [_first_text(name.get("non-dropping-particle")), _first_text(name.get("family"))]))
                author = _first_text(name.get("literal")) or ", ".join(filter(None, [family, _first_text(name.get("given"))]))
                if author:
                    authors.append(author)
        date = item.get("issued")
        parts = date.get("date-parts") if isinstance(date, dict) else None
        year = parts[0][0] if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0] else None
        return _structured_fields(
            item["title"], authors, _year(str(year)), _first_text(item.get("container-title")),
            _first_text(item.get("DOI")), _first_text(item.get("URL")),
            pmid=f"PMID: {item['PMID']}" if isinstance(item.get("PMID"), (str, int)) else None,
            pmcid=_first_text(item.get("PMCID")),
            acl=f"ACL: {item['ACL']}" if isinstance(item.get("ACL"), str) else None,
        )
    if RIS_START.match(raw):
        standardized = re.sub(r"^([A-Z][A-Z0-9]) {1,4}-[ \t]*", r"\1  - ", raw.replace("\r\n", "\n"), flags=re.M)
        if not RIS_END.fullmatch(standardized.splitlines()[-1]):
            standardized += "\nER  - "
        entries = rispy.loads(standardized, skip_unknown_tags=True)
        if not entries:
            return _structured_fields()
        entry = entries[0]
        accession = str(entry.get("accession_number") or "")
        if accession.isdigit() and "pubmed" in str(entry.get("name_of_database") or "").lower():
            accession = f"PMID: {accession}"
        return _structured_fields(
            entry.get("title") or entry.get("primary_title"),
            entry.get("authors") or entry.get("first_authors") or (),
            _year(entry.get("year") or entry.get("publication_year") or entry.get("date")),
            entry.get("journal_name") or entry.get("alternate_title3") or entry.get("secondary_title") or entry.get("alternate_title1"),
            entry.get("doi"), _first_text(entry.get("urls")), pmid=accession,
        )
    if NBIB_START.fullmatch(raw.split("\n", 1)[0].rstrip("\r")):
        return _pubmed_fields(raw)
    if (fields := _bib_metadata(raw)) is not None:
        authors = [_bib_text(name) for name in re.split(r"\s+and\s+(?![^{}]*\})", fields.get("author", ""), flags=re.I)]
        eprint = _bib_text(fields.get("eprint", ""))
        archive = fields.get("archiveprefix") or fields.get("eprinttype") or ""
        return _structured_fields(
            _bib_text(fields.get("title", "")), [name for name in authors if name and name.casefold() != "others"],
            _year(fields.get("year") or fields.get("date")),
            _bib_text(fields.get("journal") or fields.get("journaltitle") or fields.get("booktitle") or ""),
            _bib_text(fields.get("doi", "")), _bib_text(fields.get("url", "")),
            arxiv=f"arXiv:{eprint}" if eprint and archive.casefold() == "arxiv" else None,
            pmid=f"PMID: {_bib_text(fields['pmid'])}" if fields.get("pmid") else None,
            pmcid=_bib_text(fields.get("pmcid", "")),
            acl=f"ACL: {_bib_text(fields['acl'])}" if fields.get("acl") else None,
        )
    return None


def _parse_identifiers(value):
    arxiv_match = ARXIV.search(value)
    pmid_match = PMID.search(value)
    pmcid_match = PMCID.search(value)
    pmcid = pmcid_match[1] if pmcid_match else value if BARE_PMCID.fullmatch(value) else None
    return {"doi": _doi(value), "arxiv_id": arxiv_match[1].lower() if arxiv_match else None,
            "pmid": pmid_match[1] if pmid_match else None, "pmcid": pmcid.upper() if pmcid else None,
            "acl_id": acl_identifier(value)}


def _unquoted_fields(text):
    # For Vancouver/AMA and author-year variants, consume recognizable names before the title.
    for boundary in FIELD_SEPARATOR.finditer(text):
        author_text = text[:boundary.start()].strip()
        names = _listed_authors(author_text)
        if apa_names := _apa_authors(author_text + "."):
            names = apa_names
        elif not names or not all(
            (CJK.search(name) and re.fullmatch(r"[\u3400-\u9fff·]{2,12}", name)) or
            re.fullmatch(r"[^\W\d_][\w ’'.-]*, (?:[A-Z] ?){1,3}", name) for name in names
        ):
            if re.search(r"\bet\s+al\s*$|等$", author_text, re.I) and names:
                pass
            else:
                continue
        publication = text[boundary.end():]
        dates = re.match(r"((?:18|19|20)\d{2})[a-z]?(?:[.。]\s*|\s+)", publication, re.I)
        if dates:
            title, venue = _title_and_venue(publication[dates.end():])
            return title, names, int(dates[1]), venue
        title, venue = _title_and_venue(publication)
        separator = FIELD_SEPARATOR.search(publication)
        return title, names, _year(publication[separator.end():]) if separator else None, venue
    return None


def parse_reference(raw):
    raw = raw.strip().lstrip("\ufeff")
    if (structured := _structured_reference(raw)) is not None:
        return structured
    normalized = " ".join(unicodedata.normalize("NFKC", raw).split())
    url_match = URL.search(normalized)
    identifiers = _parse_identifiers(normalized)
    url = _strip_url_tail(url_match.group()) if url_match else None
    text = URL.sub("", normalized)
    text = PMID.sub("", text)
    text = PMCID.sub("", text)
    if BARE_PMCID.fullmatch(text):
        text = ""
    text = DOI.sub("", text)
    text = ARXIV.sub("", text)
    text = re.sub(r"\b(?:doi|arxiv|pmid|pmcid)\s*:\s*[().,;]*\s*$", "", text, flags=re.I).strip(" .．,，:;")
    if acl_identifier(text):
        text = re.sub(r"(?:^|\s)\bACL(?:\s+Anthology)?(?:\s+ID)?\s*:\s*\S+[.\s]*$", "", text, flags=re.I).strip(" ,;.")
        if text.casefold() == (identifiers["acl_id"] or "").casefold():
            text = ""
    year = None
    title, venue, authors = None, None, []

    apa = APA_YEAR.search(text)
    gb = GB_TYPE.search(text)
    quoted = re.search(r'["“「《]([^"”」》]+)["”」》]', text)
    if gb:
        prefix = text[:gb.start()].strip()
        parts = FIELD_SEPARATOR.split(prefix, maxsplit=1)
        # In GB/T, undotted initials may sit immediately before the author-list period.
        first_period = re.match(r"([^.!?。！？．]*\b[A-Z])\.\s+(?![A-Z]\.)", prefix)
        if first_period and all(NAMES_LAST_FIRST.fullmatch(name.strip()) for name in first_period[1].split(",")):
            parts = [first_period[1], prefix[first_period.end():]]
        title = parts[-1].strip() or None
        authors = _formatted_authors(parts[0]) if len(parts) > 1 else []
        publication = text[gb.end():].lstrip()
        if gb[1].upper() == "C" and publication.startswith("//"):
            conference = publication[2:]
            date = next(reversed(list(GB_CONFERENCE_YEAR.finditer(conference))), None)
            venue = conference[:date.start() if date else None].strip(" .．。,:：;；") or None
            year = int(date[1]) if date else None
        else:
            venue = _venue(publication)
            year = _year(publication)
    elif quoted and (not apa or quoted.start() < apa.start()):
        title = quoted.group(1).strip(" .．,，") or None
        prefix = text[:quoted.start()].strip(" ,，")
        authors = _formatted_authors(prefix)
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
        elif prefix.endswith(".") and "," not in prefix:
            title, venue = prefix.rstrip("."), _venue(suffix)
        elif suffix and CJK.search(prefix) and re.fullmatch(r"[\u3400-\u9fff ,、·]{2,75}", prefix):
            authors = _listed_authors(prefix)
            title, venue = _title_and_venue(suffix)
        elif not suffix and prefix:
            title = prefix
    if not title and (plain := _unquoted_fields(text)):
        title, authors, year, venue = plain
    if not title and text and not text.casefold().startswith(("arxiv:", "doi:", "https:")):
        if not _year(text):
            title = text
        else:
            separator = FIELD_SEPARATOR.search(text)
            if separator and _year(text[separator.end():]) and not _year(text[:separator.start()]):
                title, venue = _title_and_venue(text)
                year = _year(text[separator.end():])
            elif not CJK.search(text) or not re.search(r"(?:^|\s)(?:18|19|20)\d{2}[,;:.\s]*$", text):
                title = text

    return {
        "title": title,
        "authors": authors,
        "year": year,
        "venue": venue,
        **identifiers,
        "url": url if not url or not _doi(url) else None,
    }


async def parse_with_llm(client, raw):
    parsed = parse_reference(raw)
    if parsed["title"] or not llm_enabled() or is_structured_reference(raw) or any(
        parsed[key] for key in ("doi", "arxiv_id", "pmid", "pmcid", "acl_id")
    ):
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


def _title_key(value):
    # Preserve numbers and mathematical operators while normalizing typography.
    text = unicodedata.normalize("NFKC", value or "")
    for symbol, marker in {"+": " plus ", "−": " minus ", "=": " equals ", "<": " less than ", ">": " greater than "}.items():
        text = text.replace(symbol, marker)
    normalized = normalize(text.replace("’", "").replace("'", ""))
    return re.sub(r"(?<=[\u3400-\u9fff]) (?=[\u3400-\u9fff])", "", normalized)


def _is_preprint(candidate):
    publication_type = normalize(candidate.get("publication_type"))
    venue = normalize(candidate.get("venue"))
    return publication_type in {"preprint", "posted content", "postedcontent"} or venue == "arxiv"


def _arxiv(candidate):
    if candidate.get("arxiv_id"):
        return re.sub(r"v\d+$", "", candidate["arxiv_id"].lower())
    match = ARXIV.search(candidate.get("doi") or "")
    return match[1].lower() if match else None


def _record_identifiers(record):
    acl = record.get("acl_id") or acl_identifier(record.get("doi"))
    return {
        "doi": _doi(record.get("doi")),
        "arxiv": _arxiv(record),
        "pmid": str(record.get("pmid") or "") or None,
        "pmcid": str(record.get("pmcid") or "").upper() or None,
        "acl": acl.casefold() if acl else None,
    }


def _same_record(left, right):
    left_ids, right_ids = _record_identifiers(left), _record_identifiers(right)
    shared_ids = [key for key in left_ids if left_ids[key] and right_ids[key]]
    if shared_ids:
        return all(left_ids[key] == right_ids[key] for key in shared_ids)
    if bool(left.get("is_retraction_notice")) != bool(right.get("is_retraction_notice")):
        return False
    title = _title_key(left.get("title"))
    if not title or title != _title_key(right.get("title")):
        return False
    if not left.get("year") or left["year"] != right.get("year"):
        return False
    left_authors = _authors(left.get("authors") or [])
    right_authors = _authors(right.get("authors") or [])
    left_venue, right_venue = left.get("venue"), right.get("venue")
    if left_venue and right_venue and _different_venue(left_venue, right_venue):
        return False
    if not left_authors or not right_authors or _name_match(left_authors[0], right_authors[0]) != 2:
        return False
    strong, weak = _author_matches(left_authors, right_authors)
    return strong + weak == min(len(left_authors), len(right_authors))


def _extend_authors(left, right):
    if not left:
        return right
    if len(right) <= len(left):
        return left
    indexed, supplemental = _authors(left), _authors(right)
    if _name_match(indexed[0], supplemental[0]) != 2:
        return left
    strong, weak = _author_matches(indexed, supplemental)
    return right if strong + weak == len(indexed) else left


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
    for key in ("title", "doi", "arxiv_id", "pmid", "pmcid", "acl_id", "year", "venue", "url", "publication_type"):
        if not left.get(key) and right.get(key):
            left[key] = right[key]
    left["authors"] = _extend_authors(left.get("authors") or [], right.get("authors") or [])
    if right.get("abstract") and not left.get("abstract"):
        left["abstract"] = right["abstract"]
        left["abstract_source"] = right.get("abstract_source")


VENUE_STOP = {"a", "an", "conference", "international", "of", "on", "in", "proc", "proceedings", "the"}
VENUE_ALIASES = {
    "acl": {"association", "computational", "linguistics"},
    "hlt": {"human", "language", "technologies"},
    "naacl": {"north", "american", "chapter", "association", "computational", "linguistics"},
    "nips": {"neural", "information", "processing", "systems"},
    "neurips": {"neural", "information", "processing", "systems"},
}
NEURIPS = VENUE_ALIASES["neurips"]
VENUE_CONFLICT = "发表刊物与匹配记录有差异。"


def _venue_tokens(value):
    tokens = tuple(token for token in normalize(value).split() if token not in VENUE_STOP and not token.isdigit())
    if NEURIPS.issubset(tokens):
        tokens = tuple(token for token in tokens if token != "advances")
    return tokens


def _venue_acronym(value):
    return "".join(value.lower().split()).replace(".", "").replace("-", "")


def _same_venue(left, right):
    left_tokens, right_tokens = _venue_tokens(left), _venue_tokens(right)
    if not left_tokens or not right_tokens:
        return False
    if left_tokens == right_tokens:
        return True
    workshop_words = {"workshop", "workshops"}
    if bool(workshop_words.intersection(left_tokens)) != bool(workshop_words.intersection(right_tokens)):
        return False
    for raw, abbreviated, full_name, expanded in (
        (left, left_tokens, right, right_tokens), (right, right_tokens, left, left_tokens)
    ):
        if len(abbreviated) == 1 and abbreviated[0] in VENUE_ALIASES:
            target = VENUE_ALIASES[abbreviated[0]]
            return target.issubset(expanded) or any(target == VENUE_ALIASES.get(token) for token in expanded)
        if len(abbreviated) > 1 and all(token in VENUE_ALIASES for token in abbreviated):
            # A proceedings volume label is separate from the event and its tracks.
            event = re.sub(r",?\s+volume\s+\d+(?:\s*\((?:long and short|long|short) papers\))?\s*$",
                           "", full_name, flags=re.I)
            event_tokens = [token for token in _venue_tokens(event) if token != "for"]
            offset = 0
            for alias in abbreviated:
                words = VENUE_ALIASES[alias]
                end = offset + len(words)
                if words != set(event_tokens[offset:end]):
                    break
                offset = end
            else:
                if offset == len(event_tokens):
                    return True
        if len(expanded) >= 3 and raw.isupper() and _venue_acronym(raw) == "".join(token[0] for token in expanded):
            return True
        if len(abbreviated) >= 3 and len(abbreviated) == len(expanded) and all(
            a == b or (a.isascii() and b.startswith(a)) for a, b in zip(abbreviated, expanded)
        ):
            return True
    return False


def _different_venue(left, right):
    tokens, indexed = set(_venue_tokens(left)), set(_venue_tokens(right))
    if not tokens or not indexed or _same_venue(left, right):
        return False
    if any(re.fullmatch(r"[A-Z][A-Z\s.\-]{1,14}", value) for value in (left, right)):
        return False  # A venue acronym without a known expansion is inconclusive.
    return min(len(tokens), len(indexed)) == 1 or len(tokens & indexed) / min(len(tokens), len(indexed)) < 0.75


def _cross_script_venues(left, right):
    for han_title, latin_title in ((left, right), (right, left)):
        if CJK.search(han_title) and not CJK.search(latin_title):
            return not re.search(r"[a-z]", normalize(han_title)) and bool(re.search(r"[a-z]", normalize(latin_title)))
    return False


def _metrics(parsed, candidate):
    claimed_title = _title_key(parsed["title"])
    title_text = candidate.get("title") or ""
    if candidate.get("is_retracted") and not candidate.get("is_retraction_notice"):
        title_text = re.sub(r"^\s*retracted\s*[:—–-]\s*", "", title_text, flags=re.I)
        claimed_title = re.sub(r"^retracted\s+", "", claimed_title)
    indexed_title = _title_key(title_text)
    title = SequenceMatcher(None, claimed_title, indexed_title).ratio() if claimed_title and indexed_title else 0.0
    claimed_authors = _authors(parsed["authors"])
    indexed_authors = _authors(candidate.get("authors") or [])
    overlap, weak_overlap = _author_matches(claimed_authors, indexed_authors)
    any_overlap = overlap + weak_overlap
    year_gap = abs(parsed["year"] - candidate["year"]) if parsed["year"] and candidate.get("year") else None
    claimed_ids, indexed_ids = _record_identifiers(parsed), _record_identifiers(candidate)
    matching_ids = {key for key, value in claimed_ids.items() if value and value == indexed_ids[key]}
    conflicts = [key for key, value in claimed_ids.items() if value and indexed_ids[key] and value != indexed_ids[key]]
    first_author_match = _name_match(claimed_authors[0], indexed_authors[0]) if claimed_authors and indexed_authors else 0
    venue_match = _same_venue(parsed["venue"], candidate.get("venue"))
    author_score = min(overlap + 0.5 * weak_overlap, 2) / 2 if claimed_authors and indexed_authors else 0.5
    year_score = float(year_gap <= 1) if year_gap is not None else 0.5
    score = 1.0 if matching_ids else 0.72 * title + 0.18 * author_score + 0.10 * year_score

    issues = []
    labels = {"doi": "DOI", "arxiv": "arXiv ID", "pmid": "PMID", "pmcid": "PMCID", "acl": "ACL Anthology ID"}
    issues.extend(f"引文中的 {labels[key]} 与匹配记录不一致。" for key in conflicts)
    if claimed_title and indexed_title and (
        title < 0.88 or _critical_title_conflict(claimed_title, indexed_title)
        or (matching_ids and claimed_title != indexed_title)
    ):
        issues.append("题名与匹配记录有差异。")
    if claimed_authors and indexed_authors and not any_overlap:
        issues.append("作者与匹配记录有差异。")
    elif claimed_authors and indexed_authors and not first_author_match:
        issues.append("第一作者与匹配记录有差异。")
    elif len(claimed_authors) >= 2 and len(indexed_authors) >= len(claimed_authors) and any_overlap < len(claimed_authors):
        issues.append("部分作者与匹配记录有差异。")
    if year_gap:
        issues.append("年份与匹配记录有差异。")
    claimed_venue, indexed_venue = parsed["venue"], candidate.get("venue")
    if (claimed_venue and indexed_venue and not _cross_script_venues(claimed_venue, indexed_venue)
            and _different_venue(claimed_venue, indexed_venue)):
        issues.append(VENUE_CONFLICT)
    return {
        "score": round(score, 4),
        "title_similarity": round(title, 4),
        "author_overlap": overlap,
        "year_match": year_gap == 0,
        "exact_title": bool(claimed_title and claimed_title == indexed_title),
        "exact_year": year_gap == 0,
        "doi_match": "doi" in matching_ids,
        "arxiv_match": "arxiv" in matching_ids,
        "pmid_match": "pmid" in matching_ids,
        "pmcid_match": "pmcid" in matching_ids,
        "matched_identifiers": sorted(matching_ids),
        "first_author_match": first_author_match,
        "venue_match": venue_match,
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
            len(item["matched_identifiers"]), item["doi_match"], not item.get("is_retraction_notice"),
            not item["metadata_issues"] and _title_evidence(parsed, item),
            item["score"] - 0.15 * bool(item["metadata_issues"]),
        ),
        reverse=True,
    )


def _title_evidence(parsed, candidate):
    if not candidate["exact_title"] or candidate.get("is_retraction_notice"):
        return False
    title = normalize(parsed["title"])
    # Very short titles also appear as editorials, chapters, or unrelated articles.
    short_title = len(CJK.findall(title)) < 6 if CJK.search(title) else len(set(title.split()) - VENUE_STOP) <= 2
    author = candidate["first_author_match"]
    year, venue = candidate["exact_year"], candidate["venue_match"]
    if parsed["year"] and not candidate.get("year"):
        return False
    if short_title:
        return author == 2 and year and venue
    if parsed["authors"]:
        return bool((author == 2 and (year or venue)) or (author and year and venue))
    return year and venue


def preprint_needs_publication_record(candidate):
    return (not candidate["matched_identifiers"] and _is_preprint(candidate)
            and candidate["exact_title"] and candidate["first_author_match"] == 2
            and candidate["metadata_issues"] == [VENUE_CONFLICT])


def classify(parsed, ranked, raw=""):
    claimed_ids = {key for key, value in _record_identifiers(parsed).items() if value}
    local_review = not claimed_ids and CJK.search(parsed["title"] or raw or parsed["venue"] or "")
    fallback = "manual_review" if local_review else "not_found"
    if not ranked:
        return fallback

    best = ranked[0]
    identity = best["matched_identifiers"]
    title = best["title_similarity"]
    corroborated = best["first_author_match"] or (best["exact_year"] and best["venue_match"])
    plausible = not best.get("is_retraction_notice") and (title >= 0.88 or (title >= 0.75 and corroborated))
    if not (identity or plausible):
        return fallback
    if preprint_needs_publication_record(best):
        return "manual_review"
    supported = _title_evidence(parsed, best)
    if not identity and supported and any(
        not candidate["metadata_issues"] and _title_evidence(parsed, candidate) for candidate in ranked[1:]
    ):
        return "manual_review"
    if best["metadata_issues"] and (identity or (best["exact_title"] and corroborated)
                                   or (title >= 0.88 and best["exact_year"] and corroborated)):
        return "metadata_mismatch"
    if best["metadata_issues"]:
        return "manual_review"
    if identity:
        if claimed_ids.difference(identity) or any(candidate["matched_identifiers"] for candidate in ranked[1:]):
            return "manual_review"
    elif not supported or claimed_ids:
        return "manual_review"
    if best.get("is_retracted") and not best.get("is_retraction_notice"):
        return "retracted" if identity or (best["exact_year"] and best["first_author_match"] == 2) else "manual_review"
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
