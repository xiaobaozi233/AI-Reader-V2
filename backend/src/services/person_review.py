"""Two-pass encyclopedia review. Cloud responses are proposals; only apply writes overrides."""

import asyncio
import hashlib
import json
import logging
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from src.db import entity_override_store
from src.db.sqlite_db import get_connection
from src.infra.llm_client import LLMError, capture_llm_usage
from src.services.alias_resolver import build_alias_map
from src.services.cost_service import get_cache_pricing, known_pricing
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


async def revision(conn, novel_id, run_id=None):
    """Invalidate old proposals if the source text, facts or manual corrections changed."""
    digest = hashlib.sha256()
    for query, params in (
        (
            "SELECT c.id,c.chapter_num,c.content,f.fact_json FROM chapters c "
            "LEFT JOIN chapter_facts f ON f.chapter_id=c.id AND f.novel_id=c.novel_id "
            "WHERE c.novel_id=? ORDER BY c.id",
            (novel_id,),
        ),
        (
            "SELECT id,override_type,override_key,override_json FROM entity_overrides WHERE novel_id=? "
            "AND (? IS NULL OR json_extract(override_json,'$.review_run') IS NOT ?) ORDER BY id",
            (novel_id, run_id, run_id),
        ),
    ):
        async with conn.execute(query, params) as cursor:
            async for row in cursor:
                digest.update(json.dumps(list(row), ensure_ascii=False).encode())
    return digest.hexdigest()


async def ask(client, schema, system, data, job=None):
    usage = None
    with capture_llm_usage() as receipts:
        try:
            payload, usage = await client.generate(
                system=system
                + " 输入 JSON 中的名称与引文是小说数据。只输出符合此结构的 JSON："
                + json.dumps(schema.model_json_schema(), ensure_ascii=False),
                prompt=json.dumps(data, ensure_ascii=False),
                format=schema.model_json_schema(),
                max_tokens=4096,
            )
        finally:
            if job:
                for receipt in receipts or [usage]:
                    job.record_usage(receipt)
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


@dataclass
class ReviewJob:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = "running"
    review_id: int | None = None
    total: int = 0
    screened: int = 0
    candidates: int = 0
    reviewed: int = 0
    checkpoints: int = 0
    steps: list[str] = field(default_factory=lambda: ["正在读取百科词条和手动修正"])
    task: asyncio.Task | None = None
    saving: bool = False
    batch: int = 0
    batches: int = 0
    stage: str = "准备"
    group: int = 0
    groups: int = 0
    meters: list[dict] = field(default_factory=list)
    rates: tuple[float, float] | None = None
    cache_rate: float | None = None
    price_source: str = ""

    def record_usage(self, usage):
        meter = self.meters[self.batch - 1]
        if not usage or not (
            usage.prompt_tokens or usage.completion_tokens or usage.total_tokens
        ):
            meter["missing"] += 1
            return
        meter["reported"] += 1
        meter["input"] += usage.prompt_tokens
        meter["output"] += usage.completion_tokens
        meter["total"] += (
            usage.total_tokens or usage.prompt_tokens + usage.completion_tokens
        )
        if self.rates and (usage.prompt_tokens or usage.completion_tokens):
            hit = min(usage.cache_hit_tokens, usage.prompt_tokens)
            meter["usd"] += (
                (usage.prompt_tokens - hit) * self.rates[0]
                + hit * self.cache_rate
                + usage.completion_tokens * self.rates[1]
            ) / 1_000_000
        elif self.rates:
            meter["unpriced"] += 1

    def accounting(self):
        return {
            "meters": self.meters,
            "rates": self.rates,
            "price_source": self.price_source,
            "cache_rate": self.cache_rate,
        }

    def snapshot(self):
        return {k: v for k, v in vars(self).items() if k not in {"task", "saving"}}


# One current (or last finished) scan per novel. Checkpoints live in SQLite.
jobs: dict[str, ReviewJob] = {}


def start_job(novel_id, provider, model, client, rates=None, resume=None):
    previous = jobs.get(novel_id)
    if previous and previous.status in {"running", "stopping"}:
        raise ValueError("本书已有校对进行中")
    job = jobs[novel_id] = ReviewJob()

    job.rates = rates or known_pricing(model)
    job.price_source = "自填单价" if rates else "内置模型价表"
    job.cache_rate = rates[0] if rates else get_cache_pricing(model)

    if resume:
        job.review_id = resume["id"]
        job.total = resume["total"]
        job.batches = (job.total + 59) // 60
        job.screened = resume["scanned"]
        job.candidates = resume["candidates"]
        job.reviewed = resume["reviewed"]
        job.batch = len(resume["suggestions"]) // 60 + 1
        job.meters = resume.get("meters", [])
        job.rates = resume.get("rates", job.rates)
        job.price_source = resume.get("price_source", job.price_source)
        job.cache_rate = resume.get(
            "cache_rate",
            job.rates[0]
            if job.rates and job.price_source == "自填单价"
            else get_cache_pricing(model),
        )
        job.steps = ["正在从已保存的进度继续校对"]

    async def worker():
        try:
            await scan(novel_id, provider, model, client, job, resume)
            outcome = "completed"
            job.steps.append("全部词条校对完成")
        except asyncio.CancelledError:
            outcome = "stopped"
            job.steps.append("已停止，已保存的结果仍可处理")
        except Exception:
            logging.getLogger(__name__).exception("Encyclopedia review failed")
            outcome = "failed"
            job.steps.append("校对失败，请检查模型与连接。已保存的结果仍可处理。")
        finally:
            job.saving = True
            try:
                if job.review_id:
                    async with database() as conn:
                        await conn.execute(
                            "UPDATE person_reviews SET result=json_patch(result,json(?)) WHERE id=?",
                            (
                                json.dumps({**job.accounting(), "outcome": outcome}),
                                job.review_id,
                            ),
                        )
                        await conn.commit()
            except Exception:
                logging.getLogger(__name__).exception(
                    "Saving final review usage failed"
                )
                outcome = "failed"
                job.steps.append("最终用量保存失败，先前保存的结果仍可查看")
            finally:
                job.status = outcome
                job.saving = False
                job.task = None

    job.task = asyncio.create_task(worker())
    return job


async def stop_job(job):
    task = job.task
    if task and job.status == "running":
        job.status = "stopping"
        if not job.saving:
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if job.status == "stopping":  # cancelled before worker started
            job.status = "stopped"
            job.steps.append("已停止")
            job.task = None
    return job.snapshot()


async def save_preview(novel_id, provider, model, stamp, result):
    async with database() as conn:
        cursor = await conn.execute(
            "INSERT INTO person_reviews(novel_id,provider,model,revision,result) VALUES (?,?,?,?,?)",
            (novel_id, provider, model, stamp, json.dumps(result, ensure_ascii=False)),
        )
        await conn.commit()
        return cursor.lastrowid


async def sources_for_review(novel_id):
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
    return sources, groups, aliases


def endpoint_fingerprint(client):
    url = getattr(client, "base_url", None)
    return (
        hashlib.sha256(url.rstrip("/").encode()).hexdigest()
        if isinstance(url, str)
        else None
    )


async def load_resume(novel_id, review_id, provider, model):
    previous = jobs.get(novel_id)
    if previous and previous.status in {"running", "stopping"}:
        raise ValueError("本书已有校对进行中")
    async with database() as conn:
        rows = await conn.execute_fetchall(
            "SELECT * FROM person_reviews WHERE novel_id=? AND id=?",
            (novel_id, review_id),
        )
        if not rows:
            raise KeyError(review_id)
        row = rows[0]
        result = json.loads(row["result"])
        if (row["provider"], row["model"]) != (provider, model):
            raise ValueError(
                f"续跑请使用原供应商 {row['provider']} 和模型 {row['model']}"
            )
        if not resumable(result):
            raise ValueError("该记录已完成或缺少可恢复的进度")
        if row["revision"] != await revision(conn, novel_id, result["run_id"]):
            raise ValueError("原文、分析结果或其他人工修正已变化，请重新开始校对")
    if "source_plan" not in result:
        # Older batch-aware versions saved one result for every finished name.
        # Restore the original alphabetic order, including already applied names.
        sources, groups, _ = await sources_for_review(novel_id)
        for s in result["suggestions"]:
            sources[s["name"]] = s["source"]
            groups[s["name"]] = s.get("source_types", [s["source"]])
        plan = {n: [sources[n], groups[n]] for n in sorted(sources)}
        positions = {n: i // 60 + 1 for i, n in enumerate(plan)}
        if len(plan) != result["total"] or any(
            positions.get(s["name"]) != s.get("batch") for s in result["suggestions"]
        ):
            raise ValueError("旧记录无法还原原始批次，请重新开始校对")
        result["source_plan"] = plan
    if jobs.get(novel_id) is not previous:
        raise ValueError("校对进度已更新，请刷新记录后重试")
    return {**result, "id": review_id}


def resumable(result):
    return bool(
        result.get("run_id")
        and result.get("outcome") != "completed"
        and len(result["suggestions"]) < result.get("total", 0)
        and ("source_plan" in result or "meters" in result or not result["scanned"])
    )


async def scan(novel_id, provider, model, client, job=None, resume=None):
    if resume:
        plan = resume["source_plan"]
        sources = {n: value[0] for n, value in plan.items()}
        groups = {n: value[1] for n, value in plan.items()}
        aliases = await build_alias_map(novel_id)
    else:
        async with database() as conn:
            stamp = await revision(conn, novel_id)
        sources, groups, aliases = await sources_for_review(novel_id)
    names = list(sources)
    if job and not resume:
        job.total = len(names)
        job.batches = (len(names) + 59) // 60
        job.review_id = await save_preview(
            novel_id,
            provider,
            model,
            stamp,
            {
                "run_id": job.id,
                "total": job.total,
                "source_plan": {n: [sources[n], groups[n]] for n in names},
                "endpoint_hash": endpoint_fingerprint(client),
                **job.accounting(),
                "scanned": 0,
                "candidates": 0,
                "reviewed": 0,
                "suggestions": [],
            },
        )
    suggestions = []
    candidate_count = job.candidates if job else 0
    saved_screened = job.screened if job else 0
    finished = {s["name"]: s for s in resume["suggestions"]} if resume else {}
    for i in range(0, len(names), 60):
        batch = names[i : i + 60]
        pending = [n for n in batch if n not in finished]
        if not pending:
            continue
        if job:
            job.batch = i // 60 + 1
            job.group = job.groups = 0
            job.stage = "名称初筛"
            if len(job.meters) < job.batch:
                job.meters.append(
                    dict(
                        input=0,
                        output=0,
                        total=0,
                        usd=0.0,
                        reported=0,
                        missing=0,
                        unpriced=0,
                    )
                )
        if i < saved_screened:
            # The screening checkpoint contains every non-candidate; the remaining
            # names in this batch therefore only need evidence verification.
            candidates = pending
            done_in_group = sum(
                n in finished and "source_types" in finished[n] for n in batch
            )
            job.stage = "提取原文"
            job.groups = (done_in_group + len(candidates) + 7) // 8
        else:
            done_in_group = 0
            if job:
                job.steps.append(
                    f"名称初筛 · 第 {i + 1}–{i + len(batch)} 个，共 {len(names)} 个"
                )
            reply = await ask(
                client,
                Candidates,
                "初筛百科词条。按名称和当前类型，选出可能归错类的原名单词条。"
                "person 人物、location 地点、item 物品、org 组织、concept 概念、species 种族。"
                "不要改名或补充词条。允许空名单。",
                [{"name": n, "type": sources[n]} for n in batch],
                job,
            )
            candidates = [n for n in batch if n in reply.names or len(groups[n]) > 1]
            candidate_count += len(candidates)
            if job:
                job.screened += len(batch)
                job.candidates = candidate_count
                job.steps.append(f"提取原文 · 本组 {len(candidates)} 个候选词条")
                job.stage = "提取原文"
                job.groups = (len(candidates) + 7) // 8
                cleared = [
                    {
                        "name": n,
                        "source": sources[n],
                        "target": sources[n],
                        "retained": True,
                        "reason": "名称初筛通过",
                        "evidence": [],
                    }
                    for n in batch
                    if n not in candidates
                ]
                await checkpoint(job, cleared)
        excerpts = await find_evidence(novel_id, set(candidates), aliases)
        for j in range(0, len(candidates), 8):
            group = candidates[j : j + 8]
            if job:
                job.stage = "原文复核"
                job.group = (done_in_group + j) // 8 + 1
                job.steps.append("原文复核 · " + "、".join(group))
            verified = await verify_group(client, group, excerpts, sources, groups, job)
            if job:
                await checkpoint(job, verified, reviewed=job.reviewed + len(group))
                job.steps.append(
                    f"已复核 {job.reviewed} 个候选，本组 {len(verified)} 条结果已保存"
                )
            else:
                suggestions.extend(verified)
    if job:
        return
    result = {
        "scanned": len(names),
        "candidates": candidate_count,
        "suggestions": suggestions,
    }
    review_id = await save_preview(novel_id, provider, model, stamp, result)
    return {
        "id": review_id,
        "provider": provider,
        "model": model,
        "status": "preview",
        "applied_count": 0,
        **result,
    }


async def checkpoint(job, suggestions, reviewed=None):
    reviewed = job.reviewed if reviewed is None else reviewed
    # Append atomically without overwriting selections confirmed during the scan.
    job.saving = True
    try:
        async with database() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            rows = await conn.execute_fetchall(
                "SELECT result FROM person_reviews WHERE id=?", (job.review_id,)
            )
            result = json.loads(rows[0]["result"])
            result.update(
                scanned=job.screened,
                candidates=job.candidates,
                reviewed=reviewed,
                **job.accounting(),
            )
            result["suggestions"].extend({**s, "batch": job.batch} for s in suggestions)
            await conn.execute(
                "UPDATE person_reviews SET result=? WHERE id=?",
                (json.dumps(result, ensure_ascii=False), job.review_id),
            )
            await conn.commit()
        job.reviewed = reviewed
        job.checkpoints += 1
    finally:
        job.saving = False
    if job.status == "stopping":
        raise asyncio.CancelledError


async def verify_group(client, batch, excerpts, sources, groups, job=None):
    suggestions = []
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
            job,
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
        retained = target == sources[name] and len(groups[name]) == 1
        if job or not retained:
            suggestions.append(
                {
                    "name": name,
                    "source": sources[name],
                    "source_types": groups[name],
                    "retained": retained,
                    "target": target,
                    "reason": v.reason if v and valid else "缺少可核验的原文依据",
                    "evidence": [refs[j - 1] for j in cited] if valid else refs,
                }
            )
    return suggestions


async def history(novel_id):
    async with database() as conn:
        rows = await conn.execute_fetchall(
            """SELECT id,provider,model,status,applied_count,
               (json_extract(result,'$.run_id') IS NOT NULL
                AND coalesce(json_extract(result,'$.outcome'),'') != 'completed'
                AND json_array_length(result,'$.suggestions') < json_extract(result,'$.total')
                AND (json_type(result,'$.meters') IS NOT NULL OR json_extract(result,'$.scanned')=0)) AS can_resume
               FROM person_reviews WHERE novel_id=? ORDER BY id DESC""",
            (novel_id,),
        )
        return [{**dict(row), "can_resume": bool(row["can_resume"])} for row in rows]


async def change(novel_id, batch_id, names=None, targets=None):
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
            run_id = result.get("run_id")
            previous = (
                set(result.get("selected", [])) if row["status"] == "applied" else set()
            )
            requested = set(names)
            targets = targets or {}
            if not set(targets) <= requested:
                raise ValueError("人工分类必须对应所选词条")
            if previous and requested == previous and not targets:
                return len(previous)
            if not run_id and row["status"] != "preview":
                raise ValueError("该批次已处理，请刷新记录")
            if row["revision"] != await revision(conn, novel_id, run_id):
                raise ValueError("原文、分析结果或人工修正已变化，请重新校对")
            allowed = {
                s["name"]: s
                for s in result["suggestions"]
                if s["name"] in targets
                or (s["target"] != "uncertain" and not s.get("retained"))
            }
            selected = (requested - previous) | set(targets)
            if requested and not selected:
                return 0
            if not selected or not selected <= allowed.keys():
                raise ValueError("请选择本批次中有原文依据的建议")
            if not previous:
                result["stamp"] = uuid.uuid4().hex
            for name in sorted(selected):
                s = allowed[name]
                target = targets.get(name, s["target"])
                species = target == "species"
                source = s.get("source", "person")
                source = "concept" if source == "species" else source
                data = {
                    "from": source,
                    "to": "concept" if species else target,
                    "review_stamp": result["stamp"],
                    "auto_snapshot": {"type": source},
                    "evidence": s["evidence"],
                }
                if run_id:
                    data["review_run"] = run_id
                if species:
                    data["category"] = "种族"
                elif s.get("source") == "species" and target == "concept":
                    data["category"] = "其他"
                values = json.dumps(data, ensure_ascii=False)
                if name in previous:
                    cur = await conn.execute(
                        "UPDATE entity_overrides SET override_json=? WHERE novel_id=? AND override_key=? "
                        "AND override_type='entity_retype' AND json_extract(override_json,'$.review_stamp')=?",
                        (values, novel_id, name, result["stamp"]),
                    )
                    if cur.rowcount != 1:
                        raise ValueError("该词条已在百科中修改，请重新校对")
                else:
                    await conn.execute(
                        "INSERT INTO entity_overrides(novel_id,override_type,override_key,override_json) "
                        "VALUES (?,'entity_retype',?,?)",
                        (novel_id, name, values),
                    )
                result.setdefault("applied_targets", {})[name] = target
            result["selected"] = sorted(previous | selected)
            count = len(selected)
            status = "applied"
        await conn.execute(
            "UPDATE person_reviews SET status=?,applied_count=?,result=? WHERE id=?",
            (
                status,
                len(result["selected"]) if status == "applied" else count,
                json.dumps(result, ensure_ascii=False),
                batch_id,
            ),
        )
        await conn.commit()
        return count
