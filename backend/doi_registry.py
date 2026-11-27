"""Check an exact DOI name through the DOI Foundation's Handle REST API."""

import re
from urllib.parse import quote, urlsplit


DOI_NAME = re.compile(r"10\.[0-9]{4,9}/[^\s<>]+", re.I)
PROXY = "https://doi.org/"


def _web_target(value):
    if not isinstance(value, str):
        return False
    value = value.strip()  # Some registered URL records end in CR/LF.
    if any(char.isspace() or ord(char) < 32 for char in value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme in ("http", "https") and bool(url.hostname) and url.username is None
    except ValueError:
        return False


async def resolve(client, doi):
    """Return a DOI landing link for a matching registry record with a web target."""
    if not isinstance(doi, str) or not DOI_NAME.fullmatch(doi):
        return None
    if any(segment in {".", ".."} for segment in doi.split("/")):
        return None
    if any(ord(char) < 32 for char in doi):
        return None
    escaped = quote(doi, safe="/")
    response = await client.get(f"{PROXY}api/handles/{escaped}", params={"type": "URL"}, follow_redirects=False)
    if response.status_code not in (200, 404):
        response.raise_for_status()
    data = response.json()
    handle = data.get("handle") if isinstance(data, dict) else None
    if not isinstance(handle, str) or handle.casefold() != doi.casefold():
        raise ValueError("DOI registry returned a different Handle")
    code = data.get("responseCode")
    if type(code) is int and code == 100:
        return None
    response.raise_for_status()
    if type(code) is not int or code != 1 or not isinstance(data.get("values"), list):
        raise ValueError("Unexpected DOI registry response")
    for entry in data["values"]:
        if isinstance(entry, dict) and entry.get("type") == "URL":
            target = entry.get("data")
            if isinstance(target, dict) and target.get("format") == "string" and _web_target(target.get("value")):
                return f"{PROXY}{escaped}"
    return None
