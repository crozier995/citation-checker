"""Shared verification pipeline for the website and its optional API service."""
import asyncio
import time
from collections import Counter
from datetime import datetime, timezone

import httpx

from . import analysis, doi_registry, sources


def split_references(text):
    return analysis.split_references(text)


def unchecked(reason):
    return {"status": "not_checked", "confidence": None, "context": "", "evidence_quote": "",
            "reason": reason, "missing": ""}


def base_item(index, raw):
    return {"index": index, "raw": raw, "parsed": {"title": None, "authors": [], "year": None,
            "venue": None, "doi": None, "arxiv_id": None, "pmid": None, "pmcid": None, "acl_id": None, "url": None},
            "verification_status": "error",
            "claim": unchecked("未完成书目核验。"), "best_match": None, "candidates": [],
            "suggested_reference": "", "source_links": [], "doi_registry_url": None,
            "source_warnings": [], "note": ""}


def _catalog_query(parsed):
    acl_id = parsed.get("acl_id")
    return " ".join(str(value) for value in (
        parsed["title"], *parsed["authors"], parsed["year"], parsed["venue"], parsed["doi"],
        parsed.get("arxiv_id"), parsed.get("pmid"), parsed.get("pmcid"), f"ACL: {acl_id}" if acl_id else None,
    ) if value)


async def verify_one(client, slots, data, row, duplicate):
    index, raw, reference = row
    item = base_item(index, raw)
    try:
        async with slots:
            structured = analysis.is_structured_reference(reference)
            if (len(reference) > 5000 and not structured) or any(ord(c) < 32 and c not in "\n\t" for c in reference):
                item["note"] = "本条含控制字符或超过 5000 字符，请检查粘贴内容。"
                return item
            parsed = analysis.parse_reference(reference) if structured else await analysis.parse_with_llm(client, reference)
            item["parsed"] = parsed
            query = _catalog_query(parsed) if structured else reference
            if not query:
                item.update(verification_status="manual_review", note="请检查导出条目的格式或补充题名、作者或文献标识符。")
                return item
            hits, warnings, successes = await sources.search(client, query, parsed)
            item["source_warnings"] = warnings
            ranked = analysis.rank_matches(parsed, hits)
            status = analysis.classify(parsed, ranked, reference)
            if parsed.get("doi") and not any(candidate["doi_match"] for candidate in ranked):
                try:
                    item["doi_registry_url"] = await doi_registry.resolve(client, parsed["doi"])
                except (httpx.HTTPError, ValueError):
                    warnings.append("DOI 注册记录暂时无法查询。")
            if item["doi_registry_url"]:
                status = "metadata_mismatch" if status == "metadata_mismatch" else "manual_review"
                item["note"] = "DOI 已登记，尚需到出版方核对题名和作者。"
            elif not successes:
                item["note"] = "本轮学术来源均未完成检索，请稍后重试。"
                return item
            elif status == "not_found" and warnings:
                status = "manual_review"
                item["note"] = "部分检索未完成，已返回的记录中没有可靠匹配。"
            elif status == "manual_review":
                if ranked and analysis.preprint_needs_publication_record(ranked[0]):
                    item["note"] = "找到题名与第一作者相符的预印本，所引期刊或会议仍需正式出版记录佐证。"
                else:
                    item["note"] = (
                        "候选记录需要更多题名、作者、年份或标识符证据才能确认。"
                        if ranked else "已完成的检索未返回可核实的记录，可用 DOI 或补充书目信息后重试。"
                    )
            item["verification_status"] = status
            item["candidates"] = ranked[:data.max_candidates]
            if status not in ("verified", "metadata_mismatch", "retracted"):
                item["claim"] = unchecked("需要先确定引用对应的文献。")
                return item
            best = ranked[0]
            item.update(best_match=best, suggested_reference=analysis.suggest(best),
                        source_links=best.get("source_links", []))
            if not data.check_claim:
                item["claim"] = unchecked("本次已关闭原句检查。")
            elif duplicate:
                item["claim"] = unchecked("参考文献编号重复，无法唯一定位原句。")
            elif status == "metadata_mismatch":
                item["claim"] = unchecked("请先确认候选文献与引用指向同一作品。")
            else:
                context, count = analysis.extract_context_info(data.body_text, index)
                if count > 2:
                    item["note"] = f"正文共有 {count} 处引用此文献。摘要核验仅覆盖下列前两处原句。"
                if context:
                    item["claim"] = await analysis.assess_claim(client, context, best)
                else:
                    item["claim"] = unchecked("正文中没有找到此编号对应的原句。")
    except Exception as exc:
        item.update(verification_status="error", note=f"该条核验未完成（{type(exc).__name__}）。")
    return item


async def run_verification(client, slots, data):
    started = time.monotonic()
    rows = split_references(data.references_text)
    if not rows:
        raise ValueError("请至少提供一条参考文献")
    input_count = len(rows)
    numbers = Counter(row[0] for row in rows)
    note = f"输入共 {input_count} 条，本次仅核验前 20 条。" if input_count > 20 else ""
    rows = rows[:20]
    tasks = [asyncio.create_task(verify_one(client, slots, data, row, numbers[row[0]] > 1)) for row in rows]
    try:
        done, _ = await asyncio.wait(tasks, timeout=78)
        items = []
        for row, task in zip(rows, tasks):
            if task in done:
                items.append(task.result())
            else:
                item = base_item(*row[:2])
                item["note"] = "本轮核验超时，可将此条单独重试。"
                items.append(item)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    counts = Counter(i["verification_status"] for i in items)
    summary = {s: counts[s] for s in ("verified", "not_found", "metadata_mismatch", "retracted", "manual_review", "error")}
    summary.update(total=len(items), claim_issues=sum(i["claim"]["status"] in
                   ("not_supported", "partially_supported") for i in items))
    return {"summary": summary, "items": items, "input_count": input_count,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
            "llm_enabled": analysis.llm_enabled(), "checked_at": datetime.now(timezone.utc).isoformat(), "note": note}
