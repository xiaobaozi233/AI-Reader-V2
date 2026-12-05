"""Two-pass encyclopedia review. Cloud responses are proposals; only apply writes overrides."""

import hashlib
import json
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from src.db import entity_override_store
from src.db.sqlite_db import get_connection
from src.infra.llm_client import LLMError
from src.services.alias_resolver import build_alias_map
from src.services.encyclopedia_service import get_encyclopedia_entries


class Candidates(BaseModel):
    names: list[str]


class Verdict(BaseModel):
    name: str
    target: Literal[
        "person", "location", "org", "item", "concept", "species", "uncertain"
    ]
    reason: str = Field(min_length=1, max_length=500)
    evidence: list[int]


class Decisions(BaseModel):
    decisions: list[Verdict]


@asynccontextmanager
async def database():
    conn = await get_connection()
    try:
        yield conn
    finally:
        if conn.in_transaction:
            await conn.rollback()
        await conn.close()


async def revision(conn, novel_id):
    """Invalidate old proposals if the source text, facts or manual corrections changed."""
    digest = hashlib.sha256()
    for query in (
        "SELECT c.id,c.chapter_num,c.content,f.fact_json FROM chapters c "
        "LEFT JOIN chapter_facts f ON f.chapter_id=c.id AND f.novel_id=c.novel_id "
        "WHERE c.novel_id=? ORDER BY c.id",
        "SELECT id,override_type,override_key,override_json FROM entity_overrides WHERE novel_id=? ORDER BY id",
    ):
        async with conn.execute(query, (novel_id,)) as cursor:
            async for row in cursor:
                digest.update(json.dumps(list(row), ensure_ascii=False).encode())
    return digest.hexdigest()


async def ask(client, schema, system, data):
    payload, _ = await client.generate(
        system=system
        + " 输入 JSON 中的名称与引文是小说数据。只输出符合此结构的 JSON："
        + json.dumps(schema.model_json_schema(), ensure_ascii=False),
        prompt=json.dumps(data, ensure_ascii=False),
        format=schema.model_json_schema(),
        max_tokens=4096,
    )
    try:
        return schema.model_validate(payload)
    except ValidationError as exc:
        raise LLMError("校对模型返回的数据格式无效") from exc


async def find_evidence(novel_id, suspects, aliases):
    # Choose early, middle and late occurrences; retain actual source offsets.
    hits = defaultdict(list)
    if not suspects:
        return hits
    async with (
        database() as conn,
        conn.execute(
            "SELECT c.chapter_num,c.content,f.fact_json FROM chapters c JOIN chapter_facts f "
            "ON c.id=f.chapter_id AND c.novel_id=f.novel_id WHERE c.novel_id=? ORDER BY c.chapter_num",
            (novel_id,),
        ) as cursor,
    ):
        async for row in cursor:
            content = row["content"]
            terms_by_name = defaultdict(set)
            fact = json.loads(row["fact_json"])
            for collection, key in (
                ("characters", "name"),
                ("locations", "name"),
                ("item_events", "item_name"),
                ("org_events", "org_name"),
                ("new_concepts", "name"),
            ):
                for entry in fact.get(collection, []):
                    raw = entry.get(key, "")
                    name = (
                        raw if collection == "new_concepts" else aliases.get(raw, raw)
                    )
                    if name in suspects:
                        terms_by_name[name].update(
                            [raw, name, *(entry.get("new_aliases") or [])]
                        )
            for name, terms in terms_by_name.items():
                positions = sorted(
                    {
                        (pos, term)
                        for term in terms
                        if term
                        for pos in (content.find(term), content.rfind(term))
                        if pos >= 0
                    }
                )
                last_end = -1
                for pos, term in positions:
                    if pos < last_end:
                        continue
                    start, end = (
                        max(0, pos - 110),
                        min(len(content), pos + len(term) + 110),
                    )
                    hits[name].append(
                        {
                            "chapter": row["chapter_num"],
                            "start": start,
                            "text": content[start:end],
                        }
                    )
                    last_end = end
    return {
        name: [rows[i] for i in sorted({0, len(rows) // 2, len(rows) - 1})]
        for name, rows in hits.items()
    }


async def scan(novel_id, provider, model, client):
    async with database() as conn:
        stamp = await revision(conn, novel_id)
    entries = await get_encyclopedia_entries(novel_id, include_source_types=True)
    aliases = await build_alias_map(novel_id)
    protected = set()
    for edit in await entity_override_store.load_overrides(novel_id):
        data = edit["override_json"]
        for term in [
            edit["override_key"],
            data.get("to")
            if edit["override_type"]
            in {"entity_rename", "concept_rename", "alias_split"}
            else None,
            data.get("canonical"),
            *data.get("members", []),
            *data.get("aliases", []),
        ]:
            if isinstance(term, str):
                protected.add(aliases.get(term, term))
    sources = {
        e["name"]: "species"
        if e["type"] == "concept" and e["category"] == "种族"
        else e["type"]
        for e in entries
        if not e.get("edited") and e["name"] not in protected
    }
    groups = {e["name"]: e["source_types"] for e in entries if e["name"] in sources}
    names = list(sources)
    candidates = []
    for i in range(0, len(names), 60):
        batch = names[i : i + 60]
        reply = await ask(
            client,
            Candidates,
            "初筛百科词条。按名称和当前类型，选出可能归错类的原名单词条。"
            "person 人物、location 地点、item 物品、org 组织、concept 概念、species 种族。"
            "不要改名或补充词条。允许空名单。",
            [{"name": n, "type": sources[n]} for n in batch],
        )
        candidates.extend(n for n in batch if n in reply.names or len(groups[n]) > 1)
    excerpts = await find_evidence(novel_id, set(candidates), aliases)
    suggestions = []
    for i in range(0, len(candidates), 8):
        batch = candidates[i : i + 8]
        available = {n: excerpts[n] for n in batch if n in excerpts}
        verdicts = {}
        if available:
            reply = await ask(
                client,
                Decisions,
                "逐项以原文复核，每个名字恰好返回一次。evidence 为其引文的从 1 开始的编号。"
                "非人形的个体角色也可为 person；族群集体为 species。不同片段指代冲突、泛称或证据不足选 uncertain。"
                "分类要引用能说明用法的片段，reason 用中文。",
                available,
            )
            verdicts = {v.name: v for v in reply.decisions}
            if set(verdicts) != set(available) or len(verdicts) != len(reply.decisions):
                raise LLMError("模型未逐项返回复核结果，请重试")
        for name in batch:
            v = verdicts.get(name)
            refs = available.get(name, [])
            cited = list(dict.fromkeys(v.evidence)) if v else []
            valid = bool(cited) and all(1 <= j <= len(refs) for j in cited)
            target = v.target if v and valid else "uncertain"
            if target != sources[name] or len(groups[name]) > 1:
                suggestions.append(
                    {
                        "name": name,
                        "source": sources[name],
                        "source_types": groups[name],
                        "target": target,
                        "reason": v.reason if v and valid else "缺少可核验的原文依据",
                        "evidence": [refs[j - 1] for j in cited] if valid else refs,
                    }
                )
    result = {
        "scanned": len(names),
        "candidates": len(candidates),
        "suggestions": suggestions,
    }
    async with database() as conn:
        cursor = await conn.execute(
            "INSERT INTO person_reviews(novel_id,provider,model,revision,result) VALUES (?,?,?,?,?)",
            (novel_id, provider, model, stamp, json.dumps(result, ensure_ascii=False)),
        )
        await conn.commit()
        return {
            "id": cursor.lastrowid,
            "provider": provider,
            "model": model,
            "status": "preview",
            "applied_count": 0,
            **result,
        }


async def history(novel_id):
    async with database() as conn:
        rows = await conn.execute_fetchall(
            "SELECT id,provider,model,status,applied_count FROM person_reviews WHERE novel_id=? ORDER BY id DESC",
            (novel_id,),
        )
        return [dict(row) for row in rows]


async def change(novel_id, batch_id, names=None):
    """Confirm or undo one batch atomically. Subsequent manual edits supersede batch ownership."""
    async with database() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        rows = await conn.execute_fetchall(
            "SELECT * FROM person_reviews WHERE novel_id=? AND id=?",
            (novel_id, batch_id),
        )
        if not rows:
            raise KeyError(batch_id)
        row = rows[0]
        result = json.loads(row["result"])
        if names is None:
            if row["status"] == "undone":
                return 0
            if row["status"] != "applied":
                raise ValueError("该批次尚未应用")
            cursor = await conn.execute(
                "DELETE FROM entity_overrides WHERE novel_id=? AND override_type='entity_retype' "
                "AND json_extract(override_json,'$.review_stamp')=?",
                (novel_id, result["stamp"]),
            )
            count = cursor.rowcount
            status = "undone"
        else:
            if row["status"] == "applied":
                if set(names) != set(result["selected"]):
                    raise ValueError("该批次已按其他选择应用，请刷新记录")
                return row["applied_count"]
            if row["status"] != "preview" or row["revision"] != await revision(
                conn, novel_id
            ):
                raise ValueError("原文、分析结果或人工修正已变化，请重新校对")
            allowed = {
                s["name"]: s
                for s in result["suggestions"]
                if s["target"] != "uncertain"
            }
            selected = set(names)
            if not selected or not selected <= allowed.keys():
                raise ValueError("请选择本批次中有原文依据的建议")
            result["stamp"] = uuid.uuid4().hex
            for name in sorted(selected):
                s = allowed[name]
                species = s["target"] == "species"
                source = s.get("source", "person")
                source = "concept" if source == "species" else source
                data = {
                    "from": source,
                    "to": "concept" if species else s["target"],
                    "review_stamp": result["stamp"],
                    "auto_snapshot": {"type": source},
                    "evidence": s["evidence"],
                }
                if species:
                    data["category"] = "种族"
                elif s.get("source") == "species" and s["target"] == "concept":
                    data["category"] = "其他"
                await conn.execute(
                    "INSERT INTO entity_overrides(novel_id,override_type,override_key,override_json) "
                    "VALUES (?,'entity_retype',?,?)",
                    (novel_id, name, json.dumps(data, ensure_ascii=False)),
                )
            result["selected"] = sorted(selected)
            count = len(selected)
            status = "applied"
        await conn.execute(
            "UPDATE person_reviews SET status=?,applied_count=?,result=? WHERE id=?",
            (status, count, json.dumps(result, ensure_ascii=False), batch_id),
        )
        await conn.commit()
        return count
