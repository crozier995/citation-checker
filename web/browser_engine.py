"""Adapt browser fetch to the shared verification engine."""

import asyncio
import json
from types import SimpleNamespace

import httpx
from js import AbortController
from pyodide.ffi import JsException
from pyodide.http import pyfetch

from backend.verify import run_verification


class BrowserTransport(httpx.AsyncBaseTransport):
    hosts = {"api.crossref.org", "api.openalex.org", "api.datacite.org"}

    async def handle_async_request(self, request):
        url = request.url
        if (
            request.method != "GET"
            or url.scheme != "https"
            or url.host not in self.hosts
            or url.port not in (None, 443)
            or url.userinfo
        ):
            raise httpx.UnsupportedProtocol("Unsupported catalog request", request=request)

        controller = AbortController.new()
        try:
            async with asyncio.timeout(12):
                response = await pyfetch(
                    str(url),
                    signal=controller.signal,
                    headers={"Accept": "application/json"},
                    credentials="omit",
                    referrerPolicy="no-referrer",
                    redirect="error",
                )
                content = await response.bytes()
        except asyncio.CancelledError:
            controller.abort()
            raise
        except TimeoutError as error:
            controller.abort()
            raise httpx.ReadTimeout("Catalog request timed out", request=request) from error
        except (JsException, OSError) as error:
            raise httpx.ConnectError("Catalog request failed", request=request) from error

        # Fetch has already decoded the body and exposes only CORS-safe headers.
        headers = {
            name: value
            for name, value in response.headers.items()
            if name.lower() in {"content-type", "retry-after"}
        }
        return httpx.Response(response.status, headers=headers, content=content, request=request)


async def verify_json(serialized):
    data = json.loads(serialized)
    try:
        references = data.get("references_text", "")
        body = data.get("body_text", "")
        check_claim = data.get("check_claim", True)
        max_candidates = data.get("max_candidates", 3)
        if not isinstance(references, str) or not isinstance(body, str):
            raise ValueError("参考文献和正文必须是文本。")
        if len(references) > 100_000 or len(body) > 200_000:
            raise ValueError("参考文献最多 10 万字符，正文最多 20 万字符。")
        if type(check_claim) is not bool or type(max_candidates) is not int or not 1 <= max_candidates <= 5:
            raise ValueError("核验选项无效。")
        options = SimpleNamespace(
            references_text=references,
            body_text=body,
            check_claim=check_claim,
            max_candidates=max_candidates,
        )
        async with httpx.AsyncClient(transport=BrowserTransport(), trust_env=False) as client:
            result = await run_verification(client, asyncio.Semaphore(4), options)
    except ValueError as error:
        return json.dumps({"error": str(error)}, ensure_ascii=False)
    return json.dumps({"result": result}, ensure_ascii=False)
