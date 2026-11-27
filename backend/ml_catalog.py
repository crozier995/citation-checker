"""Read one NeurIPS venue-year file from the public ML Anthology catalog."""

import asyncio
import gzip
import io
import json
import re
from datetime import date
from time import monotonic
from weakref import WeakKeyDictionary

from .analysis import _same_venue, _title_key


_CATALOG = "https://raw.githubusercontent.com/rbnyng/mlanthology/main/data/papers"
_VENUE = "Advances in Neural Information Processing Systems"
_COMPRESSED_LIMIT = 5 * 1024 * 1024
_UNCOMPRESSED_LIMIT = 24 * 1024 * 1024
_PROCEEDINGS = r"https://proceedings\.neurips\.cc/(?:paper_files/)?paper/{year}/hash/[a-f0-9]{{32}}-Abstract\.html"
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)+")
_locks = WeakKeyDictionary()
_cached = (None, 0, None)


def eligible_year(parsed):
    year = parsed.get("year")
    venue = parsed.get("venue")
    if (type(year) is int and 1987 <= year <= date.today().year and isinstance(venue, str)
            and _same_venue(venue, _VENUE)):
        return year
    return None


def proceedings_url(url, year):
    return isinstance(url, str) and bool(re.fullmatch(_PROCEEDINGS.format(year=year), url))


async def _download(client, year):
    async with client.stream("GET", f"{_CATALOG}/neurips-{year}.json.gz") as response:
        if response.status_code == 404:
            return None
        response.raise_for_status()
        compressed = bytearray()
        async for chunk in response.aiter_bytes():
            if len(compressed) + len(chunk) > _COMPRESSED_LIMIT:
                raise ValueError("ML Anthology venue-year file is too large")
            compressed.extend(chunk)
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as archive:
            contents = archive.read(_UNCOMPRESSED_LIMIT + 1)
    except (EOFError, OSError) as error:
        raise ValueError("Invalid ML Anthology archive") from error
    if len(contents) > _UNCOMPRESSED_LIMIT:
        raise ValueError("ML Anthology archive expands beyond the size limit")
    return _index(contents, year)


def _index(contents, year):
    catalog = json.loads(contents)
    if (not isinstance(catalog, dict) or catalog.get("venue") != "neurips"
            or catalog.get("year") != str(year) or not isinstance(catalog.get("papers"), list)):
        raise ValueError("Unexpected ML Anthology catalog")
    papers_by_title = {}
    for paper in catalog["papers"]:
        if not isinstance(paper, dict) or paper.get("year") != str(year) or paper.get("venue") != "neurips":
            continue
        title, slug, url = paper.get("title"), paper.get("bibtex_key"), paper.get("venue_url")
        if not (isinstance(title, str) and isinstance(slug, str) and _SLUG.fullmatch(slug) and proceedings_url(url, year)):
            continue
        authors = [" ".join(part for field in ("given", "family") if isinstance(part := author.get(field), str) and part)
                   for author in paper.get("authors") or [] if isinstance(author, dict)]
        key = _title_key(title)
        if key and any(authors):
            # Keep the exact-title index compact by dropping unrelated archive fields.
            papers_by_title.setdefault(key, []).append((title, authors, url, paper.get("doi"), slug))
    return papers_by_title


async def search(client, _raw, title, _doi, *, year):
    global _cached
    if client not in _locks:
        _locks[client] = asyncio.Lock()
    async with _locks[client]:
        if _cached[0] != year or monotonic() >= _cached[1]:
            _cached = (year, monotonic() + 3600, await _download(client, year))
        index = _cached[2]
    if index is None:
        return []
    from .sources import ROWS, _candidate

    return [_candidate(
        "ml_anthology", title=paper_title, authors=authors, year=year, venue=_VENUE,
        doi=paper_doi, url=url, publication_type="conference-paper",
        source_links=[url, f"https://mlanthology.org/neurips/{year}/{slug}/"],
    ) for paper_title, authors, url, paper_doi, slug in index.get(_title_key(title), [])[:ROWS]]
