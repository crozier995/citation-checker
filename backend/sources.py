"""Public scholarly indexes. Failures are returned alongside the usable records."""

import asyncio
import hashlib
import html
import os
import re
import unicodedata
from collections import OrderedDict
from copy import deepcopy
from difflib import SequenceMatcher
from time import monotonic
from urllib.parse import quote, unquote, urlsplit
from weakref import WeakKeyDictionary

import httpx

CROSSREF = "https://api.crossref.org/works"
OPENALEX = "https://api.openalex.org/works"
DATACITE = "https://api.datacite.org/dois"
SEMANTIC_SCHOLAR = "https://api.semanticscholar.org/graph/v1/paper"
SOURCE_NAMES = {
    "crossref": "Crossref",
    "openalex": "OpenAlex",
    "datacite": "DataCite",
    "semantic_scholar": "Semantic Scholar",
}
ROWS = 5
OPENALEX_FIELDS = (
    "id,doi,title,authorships,primary_location,publication_year,"
    "type,is_retracted,abstract_inverted_index,pull_notice_works"
)
SEMANTIC_FIELDS = "title,authors,year,venue,externalIds,abstract,url,publicationTypes"
ARXIV_ID = r"(?:\d{4}\.\d{4,5}|[a-z][a-z.\-]*/\d{7})"
DOI_PATTERN = re.compile(r"10\.\d{4,9}/[^\s\"<>]+", re.I)
_cache = OrderedDict()
_crossref_gates = WeakKeyDictionary()


def enabled_sources() -> list[str]:
    sources = ["crossref", "openalex", "datacite"]
    if os.getenv("ENABLE_SEMANTIC_SCHOLAR", "").lower() in {"true", "1", "yes"}:
        sources.append("semantic_scholar")
    return sources


def clear_cache() -> None:
    _cache.clear()


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clean_markup(value) -> str:
    value = _text(value)
    value = re.sub(r"</?(?:[\w-]+:)?(?:p|sec|title|br)\b[^>]*>", " ", value, flags=re.I)
    return " ".join(html.unescape(re.sub(r"</?[A-Za-z][^>]*>", "", value)).split())


def _doi(value) -> str | None:
    value = unquote(_text(value))
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value, flags=re.I)
    return value.casefold() if DOI_PATTERN.fullmatch(value) else None


def _doi_url(value) -> str | None:
    doi = _doi(value)
    return f"https://doi.org/{quote(doi, safe='/()')}" if doi else None


def _arxiv(value) -> str | None:
    value = _text(value)
    value = re.sub(
        r"^(?:arxiv:\s*|10\.48550/arxiv\.|https?://(?:www\.)?arxiv\.org/(?:abs|pdf)/)",
        "", value, flags=re.I,
    )
    return value.casefold() if re.fullmatch(ARXIV_ID + r"(?:v\d+)?", value, re.I) else None


def _safe_link(value) -> str | None:
    value = _text(value)
    try:
        url = urlsplit(value)
        if url.scheme in {"http", "https"} and url.hostname and url.username is None:
            return value
    except ValueError:
        pass
    return None


def _links(*values) -> list[str]:
    return list(dict.fromkeys(link for value in values if (link := _safe_link(value))))


def _first(values) -> str:
    return next((_text(value) for value in values or [] if _text(value)), "")


def _candidate(source, *, title, authors, year, venue, doi=None, url=None,
               abstract=None, is_retracted=None, is_retraction_notice=False,
               source_links=(), retraction_links=(), arxiv_id=None, publication_type=None):
    abstract = _text(abstract)
    return {
        "source": [source],
        "title": _text(title),
        "authors": [name for value in authors if (name := _text(value))],
        "year": year if type(year) is int else None,
        "venue": _text(venue) or None,
        "doi": _doi(doi),
        "arxiv_id": _arxiv(arxiv_id) or _arxiv(_doi(doi)),
        "publication_type": _text(publication_type) or None,
        "url": _safe_link(url) or _doi_url(doi),
        "abstract": abstract or None,
        "abstract_source": source if abstract else None,
        "is_retracted": is_retracted,
        "is_retraction_notice": is_retraction_notice,
        "source_links": _links(*source_links, _doi_url(doi)),
        "retraction_links": _links(*retraction_links),
    }


def _crossref_records(works: list[dict]) -> list[dict]:
    # update-to points from a notice to the original. In some records only
    # this direction is present, so use it when both works are in the results.
    notices = {}
    for work in works:
        for update in work.get("update-to") or []:
            if _text(update.get("type")).casefold() == "retraction" and (target := _doi(update.get("DOI"))):
                notices.setdefault(target, []).append(_doi_url(work.get("DOI")))

    candidates = []
    for work in works:
        title = _first(work.get("title"))
        if not title:
            continue
        doi = _doi(work.get("DOI"))
        relations = (work.get("relation") or {}).get("is-retracted-by") or []
        updates = [
            update for update in work.get("updated-by") or []
            if _text(update.get("type")).casefold() == "retraction"
        ]
        outgoing = work.get("update-to") or []
        retractions = [_doi_url(update.get("DOI")) for update in updates]
        retractions.extend(
            _doi_url(relation.get("id")) or _safe_link(relation.get("id")) for relation in relations
        )
        retractions.extend(notices.get(doi, []))
        date_parts = (work.get("issued") or {}).get("date-parts") or []
        year = date_parts[0][0] if date_parts and date_parts[0] else None
        authors = [
            _text(author.get("name")) or " ".join(
                part for field in ("given", "family") if (part := _text(author.get(field)))
            )
            for author in work.get("author") or []
        ]
        candidates.append(_candidate(
            "crossref", title=title, authors=authors, year=year,
            venue=_first(work.get("container-title")), doi=doi, url=work.get("URL"),
            abstract=_clean_markup(work.get("abstract")),
            is_retracted=bool(relations or updates or doi in notices),
            is_retraction_notice=any(_text(update.get("type")).casefold() == "retraction" for update in outgoing),
            source_links=[work.get("URL")], retraction_links=retractions,
            publication_type=work.get("type"),
        ))
    return candidates


def _openalex_record(work: dict) -> dict:
    words = work.get("abstract_inverted_index") or {}
    abstract = " ".join(word for _, word in sorted(
        (position, word) for word, positions in words.items() for position in positions
    ))
    location = work.get("primary_location") or {}
    landing = _safe_link(location.get("landing_page_url"))
    is_notice = _text(work.get("type")).casefold() == "retraction"
    retracted = False if is_notice else work.get("is_retracted")
    return _candidate(
        "openalex", title=work.get("title"), authors=[
            (entry.get("author") or {}).get("display_name") for entry in work.get("authorships") or []
        ],
        year=work.get("publication_year"),
        venue=(location.get("source") or {}).get("display_name"), doi=work.get("doi"),
        url=landing or work.get("id"), abstract=abstract,
        is_retracted=retracted if isinstance(retracted, bool) else None,
        is_retraction_notice=is_notice, source_links=[work.get("id"), landing],
        retraction_links=[
            notice.get("id") for notice in work.get("pull_notice_works") or []
            if notice.get("link_type") == "retraction"
        ],
        arxiv_id=_arxiv(landing), publication_type=work.get("type"),
    )


def _datacite_record(record: dict) -> dict:
    work = record["attributes"]
    abstract = next((
        item.get("description") for item in work.get("descriptions") or []
        if item.get("descriptionType") == "Abstract"
    ), None)
    publisher = work.get("publisher")
    if isinstance(publisher, dict):
        publisher = publisher.get("name")
    return _candidate(
        "datacite", title=next((item.get("title") for item in work.get("titles") or []), None),
        authors=[item.get("name") for item in work.get("creators") or []],
        year=work.get("publicationYear"), venue=publisher,
        doi=work.get("doi") or record.get("id"), url=work.get("url"),
        abstract=_clean_markup(abstract),
        source_links=[work.get("url")],
        arxiv_id=_arxiv(work.get("url")),
        publication_type=(work.get("types") or {}).get("resourceTypeGeneral"),
    )


def _semantic_record(work: dict) -> dict:
    identifiers = work.get("externalIds") or {}
    return _candidate(
        "semantic_scholar", title=work.get("title"),
        authors=[author.get("name") for author in work.get("authors") or []],
        year=work.get("year"), venue=work.get("venue"), doi=identifiers.get("DOI"),
        url=work.get("url"), abstract=work.get("abstract"),
        source_links=[work.get("url")], arxiv_id=identifiers.get("ArXiv"),
        publication_type=_first(work.get("publicationTypes")),
    )


async def _json(client, url, *, allow_missing=False, **options):
    response = await client.get(url, **options)
    if allow_missing and response.status_code == 404:
        return None
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object")
    return payload


def _records(value) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(record, dict) for record in value):
        raise ValueError("Expected a list of work records")
    return value


class _CrossrefGate:
    """Use Crossref's public rate or the polite rate when a contact is configured."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.next_request = 0.0

    async def fetch(self, client, url, *, contact, lookup=False, params=None):
        params = dict(params or {})
        user_agent = "CitationChecker/0.1"
        if contact:
            params["mailto"] = contact
            user_agent += f" (mailto:{contact})"
        async with self.lock:
            await asyncio.sleep(max(0, self.next_request - monotonic()))
            for attempt in range(2):
                try:
                    return await _json(
                        client, url, params=params, allow_missing=lookup,
                        headers={"User-Agent": user_agent},
                    )
                except httpx.HTTPStatusError as error:
                    if error.response.status_code != 429 or attempt:
                        raise
                    try:
                        delay = max(1.0, float(error.response.headers.get("Retry-After", "1")))
                    except ValueError:
                        raise error from None
                    if delay > 2:
                        raise
                    await asyncio.sleep(delay)
                finally:
                    rate = (10 if contact else 5) if lookup else (3 if contact else 1)
                    self.next_request = monotonic() + 1 / rate


async def _crossref_search(client, raw, title, doi):
    if client not in _crossref_gates:
        _crossref_gates[client] = _CrossrefGate()
    gate = _crossref_gates[client]
    contact = os.getenv("CONTACT_EMAIL", "").strip()
    if contact.casefold().endswith("@example.com"):
        contact = ""
    if doi:
        response = await gate.fetch(
            client, f"{CROSSREF}/{quote(doi, safe='/()')}", contact=contact, lookup=True,
        )
        if response is not None:
            return _crossref_records([response["message"]])
    response = await gate.fetch(
        client, CROSSREF, contact=contact, params={"query.bibliographic": raw, "rows": ROWS},
    )
    return _crossref_records(_records(response["message"]["items"]))


async def _openalex_search(client, raw, title, doi):
    key = os.getenv("OPENALEX_API_KEY", "").strip()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    if doi:
        response = await _json(
            client, f"{OPENALEX}/https://doi.org/{quote(doi, safe='/()')}",
            params={"select": OPENALEX_FIELDS}, headers=headers, allow_missing=True,
        )
        if response is not None:
            return [_openalex_record(response)]
    response = await _json(client, OPENALEX, headers=headers, params={
        "search": title or raw, "per_page": ROWS, "select": OPENALEX_FIELDS, "include_pulled": "true",
    })
    return [_openalex_record(work) for work in _records(response["results"])]


async def _datacite_search(client, raw, title, doi):
    if doi:
        response = await _json(client, f"{DATACITE}/{quote(doi, safe='/()')}", allow_missing=True)
        if response is not None:
            return [_datacite_record(response["data"])]
    if not title:
        return []
    phrase = title.replace("\\", "\\\\").replace('"', '\\"')
    response = await _json(client, DATACITE, params={
        "query": f'titles.title:"{phrase}"',
        "page[size]": ROWS,
        "resource-type-id": "preprint,journal-article,conference-paper,dissertation,book,book-chapter",
        "sort": "relevance",
    })
    return [_datacite_record(record) for record in _records(response["data"])]


async def _semantic_search(client, raw, title, doi):
    key = os.getenv("SEMANTIC_SCHOLAR_API_KEY", "").strip()
    headers = {"x-api-key": key} if key else {}
    if doi:
        response = await _json(
            client, f"{SEMANTIC_SCHOLAR}/DOI:{quote(doi, safe='/()')}",
            headers=headers, params={"fields": SEMANTIC_FIELDS}, allow_missing=True,
        )
        if response is not None:
            return [_semantic_record(response)]
    response = await _json(client, f"{SEMANTIC_SCHOLAR}/search", headers=headers, params={
        "query": title or raw, "limit": ROWS, "fields": SEMANTIC_FIELDS,
    })
    return [_semantic_record(work) for work in _records(response["data"])]


async def _from_source(name, searcher, client, raw, title, doi):
    key = name, hashlib.sha256("\0".join((raw, title, doi or "")).encode()).hexdigest()
    if (cached := _cache.get(key)) and cached[0] > monotonic():
        _cache.move_to_end(key)
        return deepcopy(cached[1]), None
    try:
        records = [record for record in await searcher(client, raw, title, doi) if record["title"]]
    except httpx.TimeoutException:
        return [], f"{SOURCE_NAMES[name]} 请求超时。"
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        if status == 429:
            return [], f"{SOURCE_NAMES[name]} 请求受限（HTTP 429）。"
        return [], f"{SOURCE_NAMES[name]} 返回 HTTP {status}。"
    except httpx.RequestError:
        return [], f"{SOURCE_NAMES[name]} 暂时无法连接。"
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return [], f"{SOURCE_NAMES[name]} 返回了无法读取的数据。"

    _cache[key] = monotonic() + (86_400 if records else 300), deepcopy(records)
    _cache.move_to_end(key)
    if len(_cache) > 256:
        _cache.popitem(last=False)
    return records, None


def _title_key(title):
    return "".join(char for char in unicodedata.normalize("NFKC", title).casefold() if char.isalnum())


def _needs_datacite(records, title, doi, year):
    if doi:
        return not any(record["doi"] == doi for record in records)
    if not title:
        return False
    title = _title_key(title)
    return not any(
        (not year or not record["year"] or abs(record["year"] - year) <= 1)
        and SequenceMatcher(None, title, _title_key(record["title"])).ratio() >= .92
        for record in records
    )


async def search(client: httpx.AsyncClient, raw: str, parsed: dict) -> tuple[list[dict], list[str], int]:
    """Return candidates, source warnings, and the number of successful lookups."""
    raw = " ".join(raw.split())[:600]
    title = " ".join(_text(parsed.get("title")).split())[:350]
    doi = _doi(parsed.get("doi"))
    if not doi and (arxiv_id := _arxiv(parsed.get("arxiv_id"))):
        doi = "10.48550/arxiv." + re.sub(r"v\d+$", "", arxiv_id)

    source_searches = [("crossref", _crossref_search), ("openalex", _openalex_search)]
    if "semantic_scholar" in enabled_sources():
        source_searches.append(("semantic_scholar", _semantic_search))
    results = await asyncio.gather(*(
        _from_source(name, searcher, client, raw, title, doi) for name, searcher in source_searches
    ))
    candidates = [candidate for records, _ in results for candidate in records]
    year = parsed.get("year")
    if _needs_datacite(candidates, title, doi, year if type(year) is int else None):
        result = await _from_source("datacite", _datacite_search, client, raw, title, doi)
        candidates.extend(result[0])
        results.append(result)
    warnings = [warning for _, warning in results if warning]
    return candidates, warnings, len(results) - len(warnings)
