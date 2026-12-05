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
    checked = (await client.post(BASE, json={"provider": "test", "model": "model"})).json()
    assert checked["scanned"] == checked["candidates"] == 0
    assert cloud.generate.await_count == 2
    assert (await client.post(path + "/undo")).json() == {"count": 5}
    assert await types() == sources
