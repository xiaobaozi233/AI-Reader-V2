"""Human-confirmed cloud review of encyclopedia entry classifications."""

import json
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, SecretStr

from src.api.routes.entity_overrides import _invalidate_views, _require_novel
from src.infra.anthropic_client import AnthropicClient
from src.infra.endpoint_url import is_anthropic_endpoint
from src.infra.llm_client import LLMError
from src.infra.model_catalog import PROVIDERS
from src.infra.openai_client import OpenAICompatibleClient
from src.infra.secret_store import load_api_key
from src.services import person_review

router = APIRouter(
    prefix="/api/novels/{novel_id}/person-reviews", tags=["encyclopedia"]
)


class ReviewConfig(BaseModel):
    provider: str
    model: str = Field(min_length=1)
    resume_id: int | None = Field(default=None, gt=0)
    api_key: SecretStr | None = None
    input_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    output_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class ConfirmSelection(BaseModel):
    names: list[str] = Field(min_length=1)
    targets: dict[
        str, Literal["person", "item", "org", "location", "concept", "species"]
    ] = Field(default_factory=dict)


async def review_client(config: ReviewConfig):
    from src.api.routes.settings import get_cloud_config

    saved = await get_cloud_config()
    if config.provider == "saved":
        url, provider = saved["base_url"], saved["provider"]
    else:
        preset = next((p for p in PROVIDERS if p["id"] == config.provider), None)
        url, provider = (preset["base_url"] if preset else ""), config.provider
    if not url.startswith("https://"):
        raise HTTPException(422, "请选择已配置 HTTPS 地址的云端供应商")
    key = config.api_key.get_secret_value().strip() if config.api_key else ""
    if not key and url.rstrip("/") == saved["base_url"].rstrip("/"):
        key = await load_api_key() or ""
    if not key:
        raise HTTPException(422, "请填写所选云端服务的 API Key")
    cls = (
        AnthropicClient
        if is_anthropic_endpoint(provider, url)
        else OpenAICompatibleClient
    )
    return provider, cls(base_url=url, api_key=key, model=config.model)


@router.post("")
async def scan(novel_id: str, body: ReviewConfig):
    await _require_novel(novel_id)
    provider, client = await review_client(body)
    try:
        return await person_review.scan(novel_id, provider, body.model, client)
    except (LLMError, httpx.HTTPError) as exc:
        raise HTTPException(502, "云端校对失败，请检查模型、密钥和连接后重试") from exc


@router.get("")
async def history(novel_id: str):
    return await person_review.history(novel_id)


@router.get("/plan")
async def plan(novel_id: str):
    sources, _, _ = await person_review.sources_for_review(novel_id)
    return {"total": len(sources), "batches": (len(sources) + 59) // 60}


@router.post("/jobs", status_code=202)
async def start(novel_id: str, body: ReviewConfig):
    await _require_novel(novel_id)
    provider, client = await review_client(body)
    if (body.input_price is None) != (body.output_price is None):
        raise HTTPException(422, "请同时填写输入和输出单价")
    rates = (
        (body.input_price, body.output_price) if body.input_price is not None else None
    )
    try:
        resume = None
        if body.resume_id:
            resume = await person_review.load_resume(
                novel_id, body.resume_id, provider, body.model
            )
            if (
                resume.get("endpoint_hash")
                and person_review.endpoint_fingerprint(client)
                != resume["endpoint_hash"]
            ):
                raise ValueError("续跑请使用原任务的云端地址")
        return person_review.start_job(
            novel_id, provider, body.model, client, rates, resume
        ).snapshot()
    except KeyError as exc:
        raise HTTPException(404, "校对记录不存在") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/jobs/current")
async def current(novel_id: str):
    job = person_review.jobs.get(novel_id)
    return job.snapshot() if job else None


@router.post("/jobs/{job_id}/stop")
async def stop(novel_id: str, job_id: str):
    job = person_review.jobs.get(novel_id)
    if not job or job.id != job_id:
        raise HTTPException(404, "校对任务不存在")
    return await person_review.stop_job(job)


@router.get("/{batch_id}")
async def detail(novel_id: str, batch_id: int):
    async with person_review.database() as conn:
        rows = await conn.execute_fetchall(
            "SELECT id,provider,model,status,applied_count,result FROM person_reviews WHERE novel_id=? AND id=?",
            (novel_id, batch_id),
        )
    if not rows:
        raise HTTPException(404, "校对记录不存在")
    row = dict(rows[0])
    result = json.loads(row.pop("result"))
    can_resume = person_review.resumable(result)
    result.pop("source_plan", None)
    result.pop("endpoint_hash", None)
    return {**result, **row, "can_resume": can_resume}


async def update(novel_id: str, batch_id: int, names=None, targets=None):
    try:
        count = await person_review.change(novel_id, batch_id, names, targets)
    except KeyError as exc:
        raise HTTPException(404, "校对记录不存在") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    await _invalidate_views(novel_id)
    return {"count": count}


@router.post("/{batch_id}/apply")
async def apply(novel_id: str, batch_id: int, body: ConfirmSelection):
    return await update(novel_id, batch_id, body.names, body.targets)


@router.post("/{batch_id}/undo")
async def undo(novel_id: str, batch_id: int):
    return await update(novel_id, batch_id)
