"""Look up an explicit paper identifier in the ACL Anthology's public XML catalog."""

import re
from xml.etree import ElementTree


PAPER_ID = r"(?:[A-Za-z][0-9]{2}-[0-9]{4}|[0-9]{4}\.[a-z0-9]+-[a-z0-9-]+\.[0-9]+)"
LABELLED = re.compile(r"(?:https?://(?:www\.)?aclanthology\.org/|(?<![\w.])10\.18653/v1/|\bACL(?:\s+Anthology)?(?:\s+ID)?\s*:\s*)(" + PAPER_ID + r")(?=(?:\.pdf)?(?:[/#?\s,;)}\]]|[.。](?![\w])|$))", re.I)


def identifier(value):
    text = (value or "").strip()
    match = re.fullmatch(PAPER_ID, text, re.I) or LABELLED.search(text)
    if not match:
        return None
    value = match.group(match.lastindex or 0)
    return value.upper() if value[0].isalpha() else value.lower()


def _text(node):
    return " ".join("".join(node.itertext()).split()) if node is not None else ""


async def search(client, raw, title, doi):
    key = identifier(raw) or identifier(doi)
    if not key:
        return []
    collection, suffix = key.split("-", 1)
    if collection[0].isdigit():
        volume_id, paper_id = suffix.rsplit(".", 1)
    else:
        # Historical workshop collections use two digits for the volume and two for the paper.
        split = 2 if collection.startswith("W") or collection == "C69" or (collection == "D19" and suffix[0] >= "5") else 1
        volume_id, paper_id = str(int(suffix[:split])), str(int(suffix[split:]))
    url = f"https://raw.githubusercontent.com/acl-org/acl-anthology/master/data/xml/{collection}.xml"
    response = await client.get(url)
    if response.status_code == 404:
        return []
    response.raise_for_status()
    try:
        root = ElementTree.fromstring(response.content)
    except ElementTree.ParseError as exc:
        raise ValueError("Invalid ACL Anthology catalog") from exc
    if root.tag != "collection" or root.get("id") != collection:
        raise ValueError("Unexpected ACL collection")
    volume = root.find(f"volume[@id='{volume_id}']")
    paper = volume.find(f"paper[@id='{paper_id}']") if volume is not None else None
    if paper is None:
        return []
    from .sources import _candidate

    landing = f"https://aclanthology.org/{key}/"
    authors = [" ".join(filter(None, (_text(author.find('first')), _text(author.find('last'))))) for author in paper.findall('author')]
    year = volume.findtext('meta/year', '')
    abstract = _text(paper.find('abstract'))
    retracted = paper.find('retracted') is not None
    record = _candidate('acl', title=_text(paper.find('title')), authors=authors,
                        year=int(year) if year.isdigit() else None, venue=_text(volume.find('meta/booktitle')),
                        doi=paper.findtext('doi'), url=landing, abstract=abstract, publication_type='conference-paper',
                        is_retracted=True if retracted else None, source_links=[landing],
                        retraction_links=[landing] if retracted else [])
    record['acl_id'] = key
    return [record] if record['title'] else []
