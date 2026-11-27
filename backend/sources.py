"""Public scholarly indexes. Failures are returned alongside the usable records."""

import asyncio
import hashlib
import html
import os
import re
import unicodedata
from collections import OrderedDict
from copy import deepcopy
from functools import partial
from time import monotonic
from urllib.parse import quote, unquote, urlsplit
from weakref import WeakKeyDictionary

import httpx

from .analysis import CJK, classify, is_structured_reference, rank_matches

CROSSREF = "https://api.crossref.org/works"
OPENALEX = "https://api.openalex.org/works"
DATACITE = "https://api.datacite.org/dois"
EUROPE_PMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
OPENAIRE = "https://api.openaire.eu/graph/v4/research-products"
DOAJ = "https://doaj.org/api/search/articles"
SEMANTIC_SCHOLAR = "https://api.semanticscholar.org/graph/v1/paper"
BROWSER_HOSTS = frozenset({
    *(urlsplit(url).hostname for url in (CROSSREF, OPENALEX, DATACITE, EUROPE_PMC, OPENAIRE, DOAJ)),
    "raw.githubusercontent.com", "doi.org",
})
SOURCE_NAMES = {
    "crossref": "Crossref",
    "openalex": "OpenAlex",
    "datacite": "DataCite",
    "europe_pmc": "Europe PMC",
    "openaire": "OpenAIRE",
    "doaj": "DOAJ",
    "acl": "ACL Anthology",
    "ml_anthology": "ML Anthology",
    "semantic_scholar": "Semantic Scholar",
}
ROWS = 5
OPENALEX_FIELDS = (
    "id,doi,title,authorships,primary_location,publication_year,"
    "type,is_retracted,abstract_inverted_index,pull_notice_works,ids"
)
SEMANTIC_FIELDS = "title,authors,year,venue,externalIds,abstract,url,publicationTypes"
ARXIV_ID = r"(?:\d{2}(?:0[1-9]|1[0-2])\.\d{4,5}|[a-z][a-z0-9.\-]*/\d{7})"
DOI_PATTERN = re.compile(r"10\.\d{4,9}/[^\s\"<>]+", re.I)
_cache = OrderedDict()
_crossref_gates = WeakKeyDictionary()


def enabled_sources() -> list[str]:
    sources = ["crossref", "openalex", "datacite", "europe_pmc", "openaire", "doaj", "acl", "ml_anthology"]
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
        r"^(?:arxiv:\s*|10\.48550/arxiv\.|https?://(?:(?:www|export)\.)?arxiv\.org/(?:abs|pdf|html)/)",
        "", value, flags=re.I,
    )
    value = re.sub(r"\.pdf$", "", value, flags=re.I)
    return value.casefold() if re.fullmatch(ARXIV_ID + r"(?:v\d+)?", value, re.I) else None


def _pmid(value) -> str | None:
    value = _text(value).rstrip("/").rsplit("/", 1)[-1]
    return value if re.fullmatch(r"[1-9][0-9]{0,8}", value) else None


def _pmcid(value) -> str | None:
    value = _text(value).rstrip("/").upper()
    if value.startswith(("HTTPS://", "HTTP://")):
        value = "PMC" + value.rsplit("/", 1)[-1].removeprefix("PMC")
    return value if re.fullmatch(r"PMC[1-9][0-9]{0,9}", value) else None


def _publication_year(value) -> int | None:
    match = re.match(r"^(\d{4})(?:\D|$)", str(value))
    return int(match[1]) if match else None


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
               source_links=(), retraction_links=(), arxiv_id=None, publication_type=None,
               pmid=None, pmcid=None):
    abstract = _text(abstract)
    return {
        "source": [source],
        "title": _text(title),
        "authors": [name for value in authors if (name := _text(value))],
        "year": year if type(year) is int else None,
        "venue": _text(venue) or None,
        "doi": _doi(doi),
        "arxiv_id": _arxiv(arxiv_id) or _arxiv(_doi(doi)),
        "pmid": _pmid(pmid),
        "pmcid": _pmcid(pmcid),
        "publication_type": _text(publication_type) or None,
        "url": _safe_link(url) or _doi_url(doi),
        "abstract": abstract or None,
        "abstract_source": source if abstract else None,
        "is_retracted": is_retracted,
        "is_retraction_notice": is_retraction_notice,
        "source_links": _links(*source_links, _doi_url(doi)),
        "retraction_links": _links(*retraction_links),
    }


def _crossref_author(author):
    name = _text(author.get("name"))
    if name:
        return name
    given, family = (_text(author.get(field)) for field in ("given", "family"))
    if given and family and all(CJK.fullmatch(char) for char in given + family):
        return family + given
    return " ".join(filter(None, (given, family)))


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
        authors = [_crossref_author(author) for author in work.get("author") or []]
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
    identifiers = work.get("ids") or {}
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
        pmid=identifiers.get("pmid"), pmcid=identifiers.get("pmcid"),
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


def _europe_pmc_record(work: dict) -> dict:
    source = _text(work.get("source"))
    record_id = _text(work.get("id"))
    landing = f"https://europepmc.org/article/{quote(source, safe='')}/{quote(record_id, safe='')}" if source and record_id else None
    journal = (work.get("journalInfo") or {}).get("journal") or {}
    authors = [
        " ".join(part for key in ("firstName", "lastName") if (part := _text(author.get(key))))
        or author.get("fullName") or author.get("collectiveName")
        for author in (work.get("authorList") or {}).get("author") or []
    ]
    publication_types = {
        _text(value).casefold() for value in (work.get("pubTypeList") or {}).get("pubType") or []
    }
    corrections = (work.get("commentCorrectionList") or {}).get("commentCorrection") or []
    retractions = [entry for entry in corrections if _text(entry.get("type")).casefold() == "retraction in"]
    is_notice = bool({"retraction of publication", "retraction notice"} & publication_types) or any(
        _text(entry.get("type")).casefold() == "retraction of" for entry in corrections
    )
    return _candidate(
        "europe_pmc", title=_clean_markup(work.get("title")), authors=authors,
        year=_publication_year(work.get("pubYear")),
        venue=journal.get("title") or (work.get("bookOrReportDetails") or {}).get("publisher"),
        doi=work.get("doi"), url=landing, abstract=_clean_markup(work.get("abstractText")),
        pmid=work.get("pmid"), pmcid=work.get("pmcid"), source_links=[landing],
        publication_type="preprint" if source == "PPR" or "preprint" in publication_types else "journal-article",
        is_retracted=bool(retractions or "retracted publication" in publication_types), is_retraction_notice=is_notice,
        retraction_links=[
            f"https://europepmc.org/article/MED/{pmid}" for entry in retractions
            if entry.get("source") == "MED" and (pmid := _pmid(entry.get("id")))
        ],
    )


def _openaire_record(work: dict, requested_doi=None) -> dict:
    pids = work.get("pids") or []
    dois = [_doi(entry.get("value")) for entry in pids if entry.get("scheme") == "doi"]
    doi = requested_doi if requested_doi and requested_doi in dois else _first(dois)
    landing = f"https://explore.openaire.eu/search/result?id={quote(work['id'], safe='')}" if work.get("id") else None
    instances = work.get("instances") or []
    labels = [_text(instance.get("type")) for instance in instances]
    links = _links(*(url for instance in instances for url in instance.get("urls") or []))
    title = _clean_markup(work.get("mainTitle"))
    subtitle = _clean_markup(work.get("subTitle"))
    if subtitle and _title_key(subtitle) not in _title_key(title):
        title = f"{title}: {subtitle}"
    return _candidate(
        "openaire", title=title,
        authors=[author.get("fullName") for author in work.get("authors") or []],
        year=_publication_year(work.get("publicationDate")), venue=(work.get("container") or {}).get("name"),
        doi=doi, url=_doi_url(doi) or _first(links) or landing,
        abstract=_clean_markup(_first(work.get("descriptions"))),
        pmid=next((entry.get("value") for entry in pids if entry.get("scheme") == "pmid"), None),
        pmcid=next((entry.get("value") for entry in pids if entry.get("scheme") in {"pmc", "pmcid"}), None),
        source_links=[landing], arxiv_id=next((arxiv for link in links if (arxiv := _arxiv(link))), None),
        publication_type=_first(labels),
    )


def _doaj_record(record: dict) -> dict:
    work = record["bibjson"]
    landing = f"https://doaj.org/article/{quote(record['id'], safe='')}" if record.get("id") else None
    doi = next((item.get("id") for item in work.get("identifier") or [] if item.get("type") == "doi"), None)
    fulltext = _first([entry.get("url") for entry in work.get("link") or [] if entry.get("type") == "fulltext"])
    authors = []
    for author in work.get("author") or []:
        name = _text(author.get("name"))
        # Some journals encode several Chinese authors in one DOAJ name field.
        names = re.split(r"[,，、]", name)
        if len(names) > 1 and all(re.fullmatch(r"\s*[\u3400-\u9fff·]+\s*", item) for item in names):
            authors.extend(names)
        else:
            authors.append(name)
    return _candidate(
        "doaj", title=_clean_markup(work.get("title")), authors=authors, year=_publication_year(work.get("year")),
        venue=(work.get("journal") or {}).get("title"), doi=doi, url=fulltext or landing,
        abstract=_clean_markup(work.get("abstract")), source_links=[landing, fulltext], publication_type="journal-article",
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
    if not raw:
        return []
    response = await gate.fetch(
        client, CROSSREF, contact=contact, params={"query.bibliographic": raw, "rows": ROWS},
    )
    return _crossref_records(_records(response["message"]["items"]))


async def _openalex_search(client, raw, title, doi, *, pmid=None, pmcid=None):
    key = os.getenv("OPENALEX_API_KEY", "").strip()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    external_id = f"https://doi.org/{quote(doi, safe='/()')}" if doi else (
        f"pmid:{pmid}" if pmid else f"pmcid:{pmcid}" if pmcid else None
    )
    if external_id:
        response = await _json(
            client, f"{OPENALEX}/{external_id}",
            params={"select": OPENALEX_FIELDS, "corpus": "all"}, headers=headers, allow_missing=True,
        )
        if response is not None:
            return [_openalex_record(response)]
    if not (title or raw):
        return []
    term = {"search.title": title} if title else {"search": raw}
    response = await _json(client, OPENALEX, headers=headers, params={
        **term, "per_page": ROWS, "select": OPENALEX_FIELDS, "corpus": "all", "include_pulled": "true",
    })
    return [_openalex_record(work) for work in _records(response["results"])]


async def _datacite_search(client, raw, title, doi):
    if doi:
        response = await _json(client, f"{DATACITE}/{quote(doi, safe='/()')}", allow_missing=True)
        if response is not None:
            return [_datacite_record(response["data"])]
    if not title:
        return []
    phrase = _quoted(title)
    response = await _json(client, DATACITE, params={
        "query": f"titles.title:{phrase}",
        "page[size]": ROWS,
        "resource-type-id": "preprint,journal-article,conference-paper,dissertation,book,book-chapter",
        "sort": "relevance",
    })
    return [_datacite_record(record) for record in _records(response["data"])]


def _quoted(value):
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


async def _europe_pmc_search(client, raw, title, doi, *, pmid=None, pmcid=None):
    if pmid:
        query = f"EXT_ID:{pmid} AND SRC:MED"
    elif pmcid:
        query = f"PMCID:{pmcid}"
    elif doi:
        query = f"DOI:{_quoted(doi)}"
    elif title:
        query = f"TITLE:{_quoted(title)}"
    else:
        return []
    response = await _json(client, EUROPE_PMC, params={
        "query": query, "format": "json", "resultType": "core", "pageSize": ROWS,
    })
    return [_europe_pmc_record(work) for work in _records(response["resultList"]["result"])]


async def _openaire_search(client, raw, title, doi, *, pmid=None, pmcid=None):
    params = {"filter": "type:publication", "page_size": ROWS}
    if doi and not any(char in doi for char in ",|"):
        params["filter"] += f",ids.doi:{doi}"
    elif pmid:
        params["filter"] += f",ids.pmid:{pmid}"
    elif pmcid:
        params["filter"] += f",ids.pmcid:{pmcid}"
    elif title:
        params["search"] = title
    else:
        return []
    response = await _json(client, OPENAIRE, params=params)
    return [_openaire_record(work, doi) for work in _records(response["results"])]


async def _doaj_search(client, raw, title, doi):
    if doi:
        query = f"index.doi.exact:{_quoted(doi)}"
    elif title:
        query = f"bibjson.title:{_quoted(title)}"
    else:
        return []
    response = await _json(client, f"{DOAJ}/{quote(query, safe='')}", params={"pageSize": ROWS})
    return [_doaj_record(record) for record in _records(response["results"])]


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


async def _from_source(name, searcher, client, raw, title, doi, *, identifier=""):
    key = name, hashlib.sha256("\0".join((raw, title, doi or "", identifier)).encode()).hexdigest()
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


def _has_confirmed_record(records, parsed):
    return bool(records) and classify(parsed, rank_matches(parsed, records)) in {"verified", "retracted"}


async def search(client: httpx.AsyncClient, raw: str, parsed: dict) -> tuple[list[dict], list[str], int]:
    """Return candidates, source warnings, and the number of successful lookups."""
    from . import acl_catalog, ml_catalog

    title = " ".join(_text(parsed.get("title")).split())[:350]
    doi = _doi(parsed.get("doi"))
    arxiv_id = _arxiv(parsed.get("arxiv_id"))
    pmid, pmcid = _pmid(parsed.get("pmid")), _pmcid(parsed.get("pmcid"))
    structured = is_structured_reference(raw)
    acl_id = acl_catalog.identifier(_text(parsed.get("acl_id")))
    if not acl_id and not structured:
        acl_id = acl_catalog.identifier(raw)
    if not doi and arxiv_id:
        doi = "10.48550/arxiv." + re.sub(r"v\d+$", "", arxiv_id)
    if title:
        author = _first(parsed.get("authors"))
        year = str(parsed["year"]) if type(parsed.get("year")) is int else ""
        query = " ".join((title, author, year)).strip()[:600]
    elif not (doi or pmid or pmcid or acl_id or structured):
        query = " ".join(raw.split())[:600]
    else:
        query = ""

    source_searches = []
    if doi or query:
        source_searches.append(("crossref", _crossref_search))
    if doi or query or pmid or pmcid:
        source_searches.append(("openalex", partial(_openalex_search, pmid=pmid, pmcid=pmcid)))
    if pmid or pmcid:
        source_searches.append(("europe_pmc", partial(_europe_pmc_search, pmid=pmid, pmcid=pmcid)))
    if acl_id:
        async def search_acl(catalog_client, _query, catalog_title, catalog_doi):
            return await acl_catalog.search(catalog_client, acl_id, catalog_title, catalog_doi)

        source_searches.append(("acl", search_acl))
    if "semantic_scholar" in enabled_sources() and (doi or query):
        source_searches.append(("semantic_scholar", _semantic_search))

    async def lookup(searches):
        return await asyncio.gather(*(
            _from_source(name, searcher, client, query, title, doi,
                         identifier=f"{pmid or ''}/{pmcid or ''}/{acl_id or ''}")
            for name, searcher in searches
        ))

    results = await lookup(source_searches)
    candidates = [candidate for records, _ in results for candidate in records]
    evidence = {"title": title, "authors": [], "year": None, "venue": None, **parsed,
                "pmid": pmid, "pmcid": pmcid, "acl_id": acl_id}
    confirmed = _has_confirmed_record(candidates, evidence)
    if (doi or title) and not confirmed:
        results.extend(await lookup([("datacite", _datacite_search)]))
        candidates = [candidate for records, _ in results for candidate in records]
        confirmed = _has_confirmed_record(candidates, evidence)
    extra = []
    if not confirmed:
        if title or doi:
            extra.append(("doaj", _doaj_search))
            if not (pmid or pmcid):
                extra.append(("europe_pmc", _europe_pmc_search))
        if title or (doi and not any(char in doi for char in ",|")) or pmid or pmcid:
            extra.append(("openaire", partial(_openaire_search, pmid=pmid, pmcid=pmcid)))
    if title and (year := ml_catalog.eligible_year(parsed)) and not any(
        ml_catalog.proceedings_url(record.get("url"), year) and _title_key(record["title"]) == _title_key(title)
        for record in candidates
    ):
        extra.append(("ml_anthology", partial(ml_catalog.search, year=year)))
    results.extend(await lookup(extra))
    candidates = [candidate for records, _ in results for candidate in records]
    warnings = [warning for _, warning in results if warning]
    return candidates, warnings, len(results) - len(warnings)
