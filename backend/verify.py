"""Shared verification pipeline for the website and its optional API service."""
import asyncio
import re
import time
from collections import Counter
from datetime import datetime, timezone

from . import analysis, sources


PREFIX = re.compile(r"^\s*(?:\[(\d{1,6})\]|\((\d{1,6})\)|（(\d{1,6})）|(\d{1,6})[.、](?!\d))\s*")


def split_references(text):
    rows = []
    for line in text.splitlines():
        raw = line.strip()
        marker = PREFIX.match(raw)
        reference = raw[marker.end():].strip() if marker else raw
        if not reference:
            continue
        index = int(next(n for n in marker.groups() if n)) if marker else len(rows) + 1
        rows.append((index, raw, reference))
    return rows


def unchecked(reason):
    return {"status": "not_checked", "confidence": None, "context": "", "evidence_quote": "",
            "reason": reason, "missing": ""}


def base_item(index, raw):
    return {"index": index, "raw": raw, "parsed": {"title": None, "authors": [], "year": None,
            "venue": None, "doi": None, "arxiv_id": None, "url": None}, "verification_status": "error",
            "claim": unchecked("未完成书目核验。"), "best_match": None, "candidates": [],
            "suggested_reference": "", "source_links": [], "source_warnings": [], "note": ""}


async def verify_one(client, slots, data, row, duplicate):
    index, raw, reference = row
    item = base_item(index, raw)
    try:
        async with slots:
            if len(reference) > 5000 or any(ord(c) < 32 and c != "\t" for c in reference):
                item["note"] = "本条含控制字符或超过 5000 字符，请检查粘贴内容。"
                return item
            parsed = await analysis.parse_with_llm(client, reference)
            item["parsed"] = parsed
            if analysis.classify(parsed, [], reference) == "manual_review":
                item.update(verification_status="manual_review", note="中文文献缺少 DOI，请在期刊或图书馆目录中核对。")
                return item
            hits, warnings, successes = await sources.search(client, reference, parsed)
            item["source_warnings"] = warnings
            if not successes:
                item["note"] = "本轮学术来源均未完成检索，请稍后重试。"
                return item
            ranked = analysis.rank_matches(parsed, hits)
            status = analysis.classify(parsed, ranked, reference)
            if status == "not_found" and warnings:
                status = "manual_review"
                item["note"] = "部分检索未完成，已返回的记录中没有可靠匹配。"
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
    numbers = Counter(row[0] for row in rows)
    note = f"输入共 {len(rows)} 条，本次仅核验前 20 条。" if len(rows) > 20 else ""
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
    return {"summary": summary, "items": items, "elapsed_ms": round((time.monotonic() - started) * 1000),
            "llm_enabled": analysis.llm_enabled(), "checked_at": datetime.now(timezone.utc).isoformat(), "note": note}
