import json
from unittest.mock import AsyncMock

import pytest

from src.api.routes import person_reviews
from src.infra import config
from src.services import encyclopedia_service

BASE = "/api/novels/review-book/person-reviews"


@pytest.fixture
def cloud(monkeypatch):
    client = AsyncMock()

    async def generate(**kw):
        data = json.loads(kw["prompt"])
        if isinstance(data, list):
            assert all(row["type"] == "person" for row in data)
            data = [row["name"] for row in data]
            assert set(data) == {"青石印", "羽族", "石猴", "秋水"}
            return {"names": [*data, "编造的名称"]}, None
        assert set(data) == {"青石印", "羽族", "石猴"}
        assert all(ev["chapter"] == 30 for excerpts in data.values() for ev in excerpts)
        targets = {"青石印": "item", "羽族": "species", "石猴": "person"}
        return {
            "decisions": [
                {
                    "name": name,
                    "target": targets[name],
                    "reason": "根据原文用法判断",
                    "evidence": [1],
                }
                for name in data
            ]
        }, None

    client.generate.side_effect = generate
    monkeypatch.setattr(
        person_reviews, "review_client", AsyncMock(return_value=("test", client))
    )
    return client


async def seed(db):
    await db.execute("INSERT INTO novels(id,title) VALUES('review-book','小说')")
    cur = await db.execute(
        "INSERT INTO chapters(novel_id,chapter_num,title,content) VALUES(?,?,?,?)",
        ("review-book", 30, "相遇", "石猴把青石印放在案头。羽族世代居于此地。"),
    )
    fact = {"characters": [{"name": n} for n in ["青石印", "羽族", "石猴", "秋水"]]}
    await db.execute(
        "INSERT INTO chapter_facts(novel_id,chapter_id,fact_json) VALUES(?,?,?)",
        ("review-book", cur.lastrowid, json.dumps(fact, ensure_ascii=False)),
    )
    await db.commit()


@pytest.mark.asyncio
async def test_review_confirm_and_undo(api_client, cloud):
    client, db = api_client
    await seed(db)
    original_mode = config.LLM_PROVIDER
    response = await client.post(
        BASE, json={"provider": "test", "model": "review-model"}
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert cloud.generate.await_count == 2
    assert original_mode == config.LLM_PROVIDER
    actions = {s["name"]: s["target"] for s in result["suggestions"]}
    assert actions == {"青石印": "item", "羽族": "species", "秋水": "uncertain"}
    path = BASE + "/" + str(result["id"])
    assert not await db.execute_fetchall("SELECT id FROM entity_overrides")
    assert (
        await client.post(path + "/apply", json={"names": ["秋水"]})
    ).status_code == 409
    selected = {"names": ["羽族", "青石印"]}
    assert (await client.post(path + "/apply", json=selected)).json() == {"count": 2}
    assert (await client.post(path + "/apply", json=selected)).json() == {"count": 2}
    assert (await client.get(path)).json()["selected"] == sorted(selected["names"])
    stats = await encyclopedia_service.get_category_stats("review-book")
    assert stats["concept_categories"]["种族"] == 1
    assert stats["item"] == 1
    entries = await encyclopedia_service.get_encyclopedia_entries("review-book", "种族")
    assert [e["name"] for e in entries] == ["羽族"]
    detail = await encyclopedia_service.get_concept_detail("review-book", "羽族")
    assert detail["first_chapter"] == 30

    # A later manual correction owns this row; undo must leave it alone.
    await db.execute(
        "UPDATE entity_overrides SET override_json=? WHERE override_key='青石印'",
        (json.dumps({"from": "person", "to": "org"}),),
    )
    await db.commit()
    assert (await client.post(path + "/undo")).json() == {"count": 1}
    assert (await client.post(path + "/undo")).json() == {"count": 0}
    assert (await client.get(BASE)).json()[0]["status"] == "undone"
    assert [
        r[0]
        for r in await db.execute_fetchall("SELECT override_key FROM entity_overrides")
    ] == ["青石印"]


@pytest.mark.asyncio
async def test_changed_source_invalidates_preview(api_client, cloud):
    client, db = api_client
    await seed(db)
    preview = (
        await client.post(BASE, json={"provider": "test", "model": "review-model"})
    ).json()
    await db.execute(
        "UPDATE chapters SET content='改写后的正文' WHERE novel_id='review-book'"
    )
    await db.commit()
    response = await client.post(
        f"{BASE}/{preview['id']}/apply", json={"names": ["羽族"]}
    )
    assert response.status_code == 409
    assert not await db.execute_fetchall("SELECT id FROM entity_overrides")


@pytest.mark.asyncio
async def test_review_key_is_bound_to_saved_endpoint(monkeypatch):
    from fastapi import HTTPException

    from src.api.routes import settings

    monkeypatch.setattr(
        settings,
        "get_cloud_config",
        AsyncMock(
            return_value={
                "provider": "anthropic",
                "base_url": "https://api.anthropic.com",
            }
        ),
    )
    monkeypatch.setattr(
        person_reviews, "load_api_key", AsyncMock(return_value="saved-key")
    )
    saved = person_reviews.ReviewConfig(provider="saved", model="my-model")
    _, client = await person_reviews.review_client(saved)
    assert client.model == "my-model" and client.api_key == "saved-key"
    with pytest.raises(HTTPException):
        await person_reviews.review_client(
            person_reviews.ReviewConfig(provider="openai", model="my-model")
        )


@pytest.mark.asyncio
async def test_review_all_groups_with_original_evidence(api_client, monkeypatch):
    client, db = api_client
    await seed(db)
    facts = {
        "characters": [{"name": "青石印"}],
        "locations": [{"name": "落星剑"}],
        "org_events": [{"org_name": "青石镇"}],
        "item_events": [{"item_name": "云中客"}, {"item_name": "青石印"}],
        "new_concepts": [{"name": "南山派", "category": "其他"}],
    }
    sources = {
        "青石印": "person",
        "落星剑": "location",
        "青石镇": "org",
        "云中客": "item",
        "南山派": "concept",
    }
    targets = {
        "青石印": "item",
        "落星剑": "item",
        "青石镇": "location",
        "云中客": "person",
        "南山派": "org",
    }
    await db.execute("UPDATE chapter_facts SET fact_json=?", (json.dumps(facts),))
    await db.execute(
        "UPDATE chapters SET content=?",
        ("云中客在青石镇拜入南山派，得落星剑与青石印。",),
    )
    await db.commit()

    async def generate(**kw):
        data = json.loads(kw["prompt"])
        if isinstance(data, list):
            assert {e["name"]: e["type"] for e in data} == sources
            return {"names": [n for n in sources if n != "青石印"]}, None
        assert all(n in data[n][0]["text"] for n in sources)
        return {
            "decisions": [
                {"name": n, "target": t, "reason": "原文可核验", "evidence": [1]}
                for n, t in targets.items()
            ]
        }, None

    cloud = AsyncMock()
    cloud.generate.side_effect = generate
    monkeypatch.setattr(
        person_reviews, "review_client", AsyncMock(return_value=("test", cloud))
    )
    result = (
        await client.post(BASE, json={"provider": "test", "model": "model"})
    ).json()
    assert result["scanned"] == 5
    mixed = next(s for s in result["suggestions"] if s["name"] == "青石印")
    assert mixed["source_types"] == ["item", "person"]
    assert {s["name"]: s["source"] for s in result["suggestions"]} == sources
    path = f"{BASE}/{result['id']}"
    assert (
        await client.post(path + "/apply", json={"names": list(targets)})
    ).json() == {"count": 5}

    async def types():
        return {
            e["name"]: e["type"]
            for e in await encyclopedia_service.get_encyclopedia_entries("review-book")
        }

    assert await types() == targets
    # Confirmed classifications stay protected even when the chapters conflict.
    checked = (
        await client.post(BASE, json={"provider": "test", "model": "model"})
    ).json()
    assert checked["scanned"] == checked["candidates"] == 0
    assert cloud.generate.await_count == 2
    assert (await client.post(path + "/undo")).json() == {"count": 5}
    assert await types() == sources


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["stop", "fail", "finish"])
async def test_live_progress_keeps_confirmable_results(
    api_client, monkeypatch, interrupt
):
    import asyncio

    from src.services import person_review

    client, db = api_client
    await seed(db)
    names = [f"玉石{i:02}" for i in range(10)]
    await db.execute(
        "UPDATE chapter_facts SET fact_json=?",
        (json.dumps({"characters": [{"name": n} for n in names]}),),
    )
    await db.execute("UPDATE chapters SET content=?", ("、".join(names),))
    await db.commit()
    waiting, resume = asyncio.Event(), asyncio.Event()
    calls = []

    async def generate(**kw):
        data = json.loads(kw["prompt"])
        calls.append(data)
        if isinstance(data, list):
            return {"names": names}, None
        if len(calls) == 3:
            waiting.set()
            await resume.wait()
            if interrupt == "fail":
                raise RuntimeError("test upstream failure")
        return {
            "decisions": [
                {"name": n, "target": "item", "reason": "有原文依据", "evidence": [1]}
                for n in data
            ]
        }, None

    cloud = AsyncMock()
    cloud.generate.side_effect = generate
    monkeypatch.setattr(
        person_reviews, "review_client", AsyncMock(return_value=("test", cloud))
    )
    body = {"provider": "test", "model": "model"}
    start = await client.post(BASE + "/jobs", json=body)
    assert start.status_code == 202
    await asyncio.wait_for(waiting.wait(), 5)
    job = (await client.get(BASE + "/jobs/current")).json()
    assert job["reviewed"] == 8 and job["candidates"] == job["screened"] == 10
    assert job["status"] == "running"
    assert (await client.post(BASE + "/jobs", json=body)).status_code == 409
    path = f"{BASE}/{job['review_id']}"
    assert (await client.post(path + "/apply", json={"names": names[:2]})).json() == {
        "count": 2
    }
    if interrupt == "stop":
        stopped = (await client.post(f"{BASE}/jobs/{job['id']}/stop")).json()
        assert stopped["status"] == "stopped"
    else:
        task = person_review.jobs["review-book"].task
        resume.set()
        await asyncio.wait_for(task, 5)
        assert (await client.get(BASE + "/jobs/current")).json()["status"] == (
            "failed" if interrupt == "fail" else "completed"
        )
    result = (await client.get(path)).json()
    assert (
        result["reviewed"]
        == len(result["suggestions"])
        == (10 if interrupt == "finish" else 8)
    )
    assert result["selected"] == names[:2]
    assert (await client.post(path + "/apply", json={"names": names[2:4]})).json() == {
        "count": 2
    }
    assert (await client.get(path)).json()["applied_count"] == 4
    await db.execute("UPDATE chapters SET content='新内容'")
    await db.commit()
    assert (
        await client.post(path + "/apply", json={"names": names[4:5]})
    ).status_code == 409
    assert (await client.post(path + "/undo")).json() == {"count": 4}
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_batch_plan_usage_and_live_manual_classification(api_client, monkeypatch):
    import asyncio

    from src.infra.llm_client import LlmUsage, record_llm_usage
    from src.services import person_review

    client, db = api_client
    await seed(db)
    names = [f"宝物{i:02}" for i in range(61)]
    await db.execute(
        "UPDATE chapter_facts SET fact_json=?",
        (json.dumps({"characters": [{"name": n} for n in names]}),),
    )
    await db.execute("UPDATE chapters SET content=?", ("，".join(names),))
    await db.commit()
    assert (await client.get(BASE + "/plan")).json() == {"total": 61, "batches": 2}
    waiting, release = asyncio.Event(), asyncio.Event()

    async def generate(**kwargs):
        data = json.loads(kwargs["prompt"])
        usage = LlmUsage(
            prompt_tokens=100,
            completion_tokens=20,
            total_tokens=120,
            cache_hit_tokens=10,
        )
        if isinstance(data, list):
            if len(data) == 1:
                waiting.set()
                await release.wait()
                # Upstream supplied token counts but its model output was invalid.
                record_llm_usage("custom", usage)
                raise ValueError("invalid JSON")
            return {"names": [names[0]]}, usage
        return {
            "decisions": [
                {
                    "name": names[0],
                    "target": "uncertain",
                    "reason": "歧义",
                    "evidence": [1],
                }
            ]
        }, usage

    cloud = AsyncMock()
    cloud.generate.side_effect = generate
    monkeypatch.setattr(
        person_reviews, "review_client", AsyncMock(return_value=("test", cloud))
    )
    config = {
        "provider": "test",
        "model": "custom",
        "input_price": 1.0,
        "output_price": 2.0,
    }
    assert (await client.post(BASE + "/jobs", json=config)).status_code == 202
    await asyncio.wait_for(waiting.wait(), 5)
    job = (await client.get(BASE + "/jobs/current")).json()
    assert (job["batch"], job["batches"], job["stage"]) == (2, 2, "名称初筛")
    path = f"{BASE}/{job['review_id']}"
    record = (await client.get(path)).json()
    assert {s["batch"] for s in record["suggestions"]} == {1}
    assert len(record["suggestions"]) == 60
    assert record["meters"][0]["total"] == 240
    for name, target in [(names[0], "species"), (names[0], "item"), (names[1], "org")]:
        response = await client.post(
            path + "/apply", json={"names": [name], "targets": {name: target}}
        )
        assert response.is_success, response.text
    assert (
        await client.post(
            path + "/apply", json={"names": [names[-1]], "targets": {names[-1]: "item"}}
        )
    ).status_code == 409
    worker = person_review.jobs["review-book"].task
    release.set()
    await asyncio.wait_for(worker, 5)
    record = (await client.get(path)).json()
    assert record["applied_count"] == 2
    assert record["applied_targets"] == {names[0]: "item", names[1]: "org"}
    assert [m["total"] for m in record["meters"]] == [240, 120]
    assert sum(m["usd"] for m in record["meters"]) == pytest.approx(0.00042)
    assert (await client.post(path + "/undo")).json() == {"count": 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["stop", "failure", "legacy"])
async def test_continue_remaining_groups_after_restart(
    api_client, monkeypatch, interruption
):
    import asyncio

    from src.infra.llm_client import LlmUsage
    from src.services import person_review

    client, db = api_client
    await seed(db)
    names = [f"玉石{i:02}" for i in range(69)]
    await db.execute(
        "UPDATE chapter_facts SET fact_json=?",
        (json.dumps({"characters": [{"name": n} for n in names]}),),
    )
    await db.execute("UPDATE chapters SET content=?", ("、".join(names),))
    await db.commit()
    waiting, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def generate(**kw):
        data = json.loads(kw["prompt"])
        if isinstance(data, list):
            sent = [e["name"] for e in data]
            calls.append(("screen", sent))
            return {"names": [n for n in sent if n in names[:10]]}, LlmUsage(
                100, 20, 120
            )
        calls.append(("verify", list(data)))
        if len(calls) == 3:
            waiting.set()
            await release.wait()
            raise RuntimeError("cloud failure")
        return {
            "decisions": [
                {"name": n, "target": "item", "reason": "原文依据", "evidence": [1]}
                for n in data
            ]
        }, LlmUsage(100, 20, 120)

    cloud = AsyncMock()
    cloud.generate.side_effect = generate
    monkeypatch.setattr(
        person_reviews, "review_client", AsyncMock(return_value=("test", cloud))
    )
    body = {"provider": "test", "model": "model", "input_price": 1, "output_price": 2}
    assert (await client.post(BASE + "/jobs", json=body)).status_code == 202
    await asyncio.wait_for(waiting.wait(), 5)
    job = person_review.jobs["review-book"]
    path = f"{BASE}/{job.review_id}"
    assert (await client.post(path + "/apply", json={"names": [names[0]]})).is_success
    if interruption == "failure":
        task = job.task
        release.set()
        await asyncio.wait_for(task, 5)
    else:
        assert (await client.post(f"{BASE}/jobs/{job.id}/stop")).is_success
    del person_review.jobs["review-book"]  # software restart
    if interruption == "legacy":
        await db.execute(
            "UPDATE person_reviews SET result=json_remove(result,'$.source_plan','$.endpoint_hash')"
        )
    else:
        # An abrupt process exit need not have recorded a terminal status.
        await db.execute(
            "UPDATE person_reviews SET result=json_remove(result,'$.outcome')"
        )
    await db.commit()
    assert (await client.get(BASE)).json()[0]["can_resume"]
    saved = (await client.get(path)).json()
    assert len(saved["suggestions"]) == 58 and saved["can_resume"]
    resume = {**body, "resume_id": saved["id"], "input_price": 99}
    assert (
        await client.post(BASE + "/jobs", json={**resume, "model": "wrong"})
    ).status_code == 409
    original_text = (await db.execute_fetchall("SELECT content FROM chapters"))[0][0]
    await db.execute("UPDATE chapters SET content='新章节'")
    await db.commit()
    assert (await client.post(BASE + "/jobs", json=resume)).status_code == 409
    assert len(calls) == 3
    await db.execute("UPDATE chapters SET content=?", (original_text,))
    await db.commit()
    response = await client.post(BASE + "/jobs", json=resume)
    assert response.status_code == 202, response.text
    assert response.json()["review_id"] == saved["id"]
    await asyncio.wait_for(person_review.jobs["review-book"].task, 5)
    assert calls[3:] == [("verify", names[8:10]), ("screen", names[60:])]
    final = (await client.get(path)).json()
    assert (final["scanned"], final["candidates"], final["reviewed"]) == (69, 10, 10)
    assert final["rates"] == [1, 2]
    assert [m["total"] for m in final["meters"]] == [360, 120]
    assert final["selected"] == [names[0]] and final["applied_count"] == 1
    assert sorted(s["name"] for s in final["suggestions"]) == names
    assert not final["can_resume"] and final["outcome"] == "completed"
    assert len((await client.get(BASE)).json()) == 1
    assert (await client.post(BASE + "/jobs", json=resume)).status_code == 409
    assert (await client.post(path + "/undo")).json() == {"count": 1}
