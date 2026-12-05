"""Encyclopedia service: category stats, concept details, entity list with definitions."""


from collections import Counter, defaultdict

from src.db import chapter_fact_store
from src.services.entity_aggregator import primary_type
from src.services.name_authority import is_generic_person as _is_generic_person


async def _load_concept_overrides(
    novel_id: str,
) -> tuple[dict[str, str], dict[str, str], set[str]]:
    """User concept edits, all keyed by the ORIGINAL extracted concept name.

    Returns (renames {old: new}, recategory {name: new_cat}, deleted {names}).
    Concepts bypass alias_map, so these overrides are applied directly at the
    encyclopedia read sites.
    """
    from src.db import entity_override_store

    overrides = await entity_override_store.load_overrides(novel_id)
    renames: dict[str, str] = {}
    recategory: dict[str, str] = {}
    deleted: set[str] = set()
    for ov in overrides:
        t = ov["override_type"]
        key = ov["override_key"]
        j = ov.get("override_json") or {}
        if t == "entity_retype" and j.get("to") == "concept" and j.get("category"):
            recategory.setdefault(key, j["category"])
        if t == "concept_rename" and j.get("to"):
            renames[key] = j["to"]
        elif t == "concept_recategory" and j.get("to"):
            recategory[key] = j["to"]
        elif t == "concept_delete":
            deleted.add(key)
    return renames, recategory, deleted


async def get_category_stats(novel_id: str) -> dict:
    entries = await _collect_entries(novel_id)
    counts = Counter(e["type"] for e in entries.values())
    categories = Counter(
        e["category"] for e in entries.values() if e["type"] == "concept"
    )
    return {
        "total": len(entries),
        **{t: counts[t] for t in ("person", "location", "item", "org", "concept")},
        "concept_categories": dict(sorted(categories.items())),
    }


def _observations(fact):
    for ch in fact.get("characters", []):
        parts = [ch["appearance"][:50]] if ch.get("appearance") else []
        for ab in (ch.get("abilities_gained") or [])[:2]:
            parts.append(f"{ab.get('dimension', '')}: {ab.get('name', '')}")
        yield ch.get("name"), "person", "person", " | ".join(parts), None
    for loc in fact.get("locations", []):
        yield (
            loc.get("name"),
            "location",
            "location",
            loc.get("description") or loc.get("type", ""),
            loc.get("parent"),
        )
    for item in fact.get("item_events", []):
        definition = (
            f"{item.get('item_type') or ''} - {(item.get('description') or '')[:50]}"
        )
        yield item.get("item_name"), "item", "item", definition, None
    for org in fact.get("org_events", []):
        yield org.get("org_name"), "org", "org", org.get("org_type") or "", None
    for concept in fact.get("new_concepts", []):
        yield (
            concept.get("name"),
            "concept",
            concept.get("category") or "其他",
            (concept.get("definition") or "")[:100],
            None,
        )


async def _collect_entries(
    novel_id: str,
    *,
    include_source_types: bool = False,
    facts=None,
    only_name: str | None = None,
) -> dict[str, dict]:
    from src.services.alias_resolver import build_alias_map
    from src.services.entity_visibility import (
        expand_hidden,
        expand_retype,
        get_visibility_overrides,
    )

    if facts is None:
        facts = await chapter_fact_store.get_all_chapter_facts(novel_id)
    aliases = await build_alias_map(novel_id)
    renames, recategories, deleted = await _load_concept_overrides(novel_id)
    hidden, retyped = await get_visibility_overrides(novel_id)
    hidden = expand_hidden(aliases, hidden)
    retyped = expand_retype(aliases, retyped)
    votes = defaultdict(lambda: defaultdict(set))
    concept_votes = defaultdict(lambda: defaultdict(set))
    descriptions = {}
    edited_concepts = set()
    manual_categories = {
        renames.get(raw, raw): cat for raw, cat in recategories.items()
    }
    for row in facts:
        fact = row["fact"]
        chapter = row.get("chapter_num") or fact.get("chapter_id", 0)
        for raw, kind, category, definition, parent in _observations(fact):
            if not raw:
                continue
            if kind == "concept":
                if raw in deleted:
                    continue
                name = renames.get(raw, raw)
                category = recategories.get(raw, category)
                if raw in renames or raw in recategories:
                    edited_concepts.add(name)
            else:
                name = aliases.get(raw, raw)
            if only_name is not None and name != only_name:
                continue
            if name in hidden or (
                kind == "person" and name not in retyped and _is_generic_person(name)
            ):
                continue
            votes[name][kind].add(chapter)
            if kind == "concept":
                concept_votes[name][category].add(chapter)
            key = (name, kind, category)
            if key not in descriptions or (not descriptions[key][0] and definition):
                descriptions[key] = (definition, parent)

    entries = {}
    for name, types in votes.items():
        automatic = primary_type(types)
        kind = retyped.get(name, "concept" if name in manual_categories else automatic)
        category = kind
        if kind == "concept":
            cats = concept_votes[name]
            category = manual_categories.get(name) or (
                min(cats, key=lambda c: (-len(cats[c]), c)) if cats else "其他"
            )
        chapters = set.union(*types.values())
        definition, parent = descriptions.get((name, kind, category), ("", None))
        entry = {
            "name": name,
            "type": kind,
            "category": category,
            "definition": definition,
            "first_chapter": min(chapters),
            "chapter_count": len(chapters),
        }
        if kind == "location":
            entry["parent"] = parent
        if kind == "concept" or name in retyped or name in edited_concepts:
            entry["edited"] = name in retyped or name in edited_concepts
        if include_source_types:
            groups = set(types) - {"concept"}
            groups.update(
                "species" if c == "种族" else "concept"
                for c in concept_votes.get(name, {})
            )
            entry["source_types"] = sorted(groups)
        entries[name] = entry
    return entries


async def get_primary_entry(novel_id: str, name: str) -> dict | None:
    return (await _collect_entries(novel_id, only_name=name)).get(name)


async def get_encyclopedia_entries(
    novel_id: str,
    category: str | None = None,
    sort_by: str = "name",
    *,
    include_source_types: bool = False,
) -> list[dict]:
    entries = await _collect_entries(
        novel_id, include_source_types=include_source_types
    )
    result = [e for e in entries.values() if category is None or category in (e["type"], e["category"])]
    from src.extraction.fact_validator import get_name_variant_hint
    for entry in result:
        hint = get_name_variant_hint(entry["name"])
        if hint:
            entry["variant_hint"] = hint

    # Load WorldStructure for tier/icon enrichment and hierarchy sort
    from src.db import world_structure_store
    ws = await world_structure_store.load(novel_id)

    # Enrich location entries with tier and icon
    if ws:
        tiers = ws.location_tiers or {}
        icons = ws.location_icons or {}
        for entry in result:
            if entry.get("type") == "location":
                entry["tier"] = tiers.get(entry["name"], "")
                entry["icon"] = icons.get(entry["name"], "")

    if sort_by == "hierarchy" and (category is None or category == "location"):
        # Override parents with authoritative WorldStructure data
        if ws and ws.location_parents:
            for entry in result:
                if entry.get("type") == "location":
                    auth_parent = ws.location_parents.get(entry["name"])
                    if auth_parent:
                        entry["parent"] = auth_parent
            # Inject virtual parent nodes from location_parents so
            # the tree structure matches WorldStructureEditor
            from src.services.alias_resolver import build_alias_map
            from src.services.entity_visibility import expand_hidden, get_visibility_overrides
            alias_map = await build_alias_map(novel_id)
            hidden, retyped = await get_visibility_overrides(novel_id)
            hidden_r = expand_hidden(alias_map, hidden)
            existing_names = set(entries) | hidden_r
            parent_names = set(ws.location_parents.values()) - hidden_r
            for vp in parent_names - existing_names:
                if alias_map.get(vp, vp) in existing_names or vp in retyped:
                    continue
                auth_parent = ws.location_parents.get(vp)
                tier = (ws.location_tiers or {}).get(vp, "")
                icon = (ws.location_icons or {}).get(vp, "")
                result.append({
                    "name": vp,
                    "type": "location",
                    "category": "location",
                    "definition": "",
                    "first_chapter": 0,
                    "chapter_count": 0,
                    "parent": auth_parent or "",
                    "tier": tier,
                    "icon": icon,
                    "virtual": True,
                })
        result = _sort_by_hierarchy(result)
    elif sort_by == "mentions":
        result.sort(key=lambda e: -e["chapter_count"])
    elif sort_by == "chapter":
        result.sort(key=lambda e: e["first_chapter"])
    else:
        result.sort(key=lambda e: e["name"])

    return result


def _sort_by_hierarchy(entries: list[dict]) -> list[dict]:
    """Sort entries by DFS tree order. Location entries get depth; others appended at end."""
    locations = [e for e in entries if e.get("type") == "location"]
    others = [e for e in entries if e.get("type") != "location"]

    # Build parent→children map
    name_set = {e["name"] for e in locations}
    children_map: dict[str, list[str]] = {}
    for e in locations:
        parent = e.get("parent")
        if parent and parent in name_set:
            children_map.setdefault(parent, []).append(e["name"])

    entry_map = {e["name"]: e for e in locations}

    # Identify roots: locations with no parent or parent not in the list
    roots = [
        e["name"] for e in locations
        if not e.get("parent") or e["parent"] not in name_set
    ]
    roots.sort(key=lambda n: entry_map[n]["name"])

    # DFS traversal
    result: list[dict] = []
    visited: set[str] = set()

    def dfs(name: str, depth: int) -> None:
        if name in visited:
            return
        visited.add(name)
        entry = entry_map[name].copy()
        entry["depth"] = depth
        result.append(entry)
        for child in sorted(children_map.get(name, []), key=lambda n: entry_map[n]["name"]):
            dfs(child, depth + 1)

    for root in roots:
        dfs(root, 0)

    # Add any locations not visited (disconnected from tree)
    for e in locations:
        if e["name"] not in visited:
            entry = e.copy()
            entry["depth"] = 0
            result.append(entry)

    # Append non-location entries at the end
    result.extend(others)
    return result


async def get_concept_detail(novel_id: str, name: str) -> dict | None:
    """Get full detail for a concept entry. `name` may be a user-renamed name."""
    facts = await chapter_fact_store.get_all_chapter_facts(novel_id)
    entries = await _collect_entries(novel_id, facts=facts)
    c_renames, _, c_deleted = await _load_concept_overrides(novel_id)
    # `name` is the display name; resolve back to the original extracted name to
    # match against the facts (which store the original).
    reverse = {new: old for old, new in c_renames.items()}
    orig = reverse.get(name, name)
    if orig in c_deleted:
        return None
    display_name = c_renames.get(orig, orig)

    entry = entries.get(display_name)
    if not entry or entry["type"] != "concept":
        return None
    concept_info = dict(entry)
    excerpts: list[dict] = []
    related_concepts: set[str] = set()

    for fact_row in facts:
        fact = fact_row["fact"]
        chapter_id = fact_row.get("chapter_num") or fact.get("chapter_id", 0)

        for nc in fact.get("new_concepts", []):
            if nc.get("name") == orig:
                # Keep the full definition from the chosen subcategory.
                definition = nc.get("definition", "")
                if definition and definition[:100] == entry["definition"]:
                    concept_info["definition"] = definition
                # Collect related concepts
                for rel in nc.get("related", []):
                    if rel and rel != orig:
                        related_concepts.add(rel)
                # Each chapter mention is an excerpt
                if nc.get("definition"):
                    excerpts.append({
                        "chapter": chapter_id,
                        "text": nc["definition"],
                    })

    if not excerpts and entry.get("edited"):
        # A corrected person has no original new_concepts row. Show its verified source.
        from src.db.entity_override_store import load_overrides
        edits = await load_overrides(novel_id)
        correction = next((e["override_json"] for e in edits if e["override_type"] == "entity_retype"
                           and e["override_key"] == orig), {})
        excerpts = [{"chapter": e["chapter"], "text": e["text"]} for e in correction.get("evidence", [])]
    concept_info["excerpts"] = excerpts[:5]
    concept_info["related_concepts"] = sorted(related_concepts)

    # Find related entities (who/where mentions this concept)
    related_entities: list[dict] = []
    for fact_row in facts:
        fact = fact_row["fact"]
        chapter_id = fact_row.get("chapter_num") or fact.get("chapter_id", 0)
        for evt in fact.get("events", []):
            summary = evt.get("summary", "")
            if orig in summary:
                for p in evt.get("participants", []):
                    related_entities.append({"name": p, "type": entries.get(p, {}).get("type", "person"), "chapter": chapter_id})

    # Deduplicate
    seen: set[str] = set()
    unique_entities: list[dict] = []
    for e in related_entities:
        if e["name"] not in seen:
            seen.add(e["name"])
            unique_entities.append(e)
    concept_info["related_entities"] = unique_entities[:10]

    return concept_info


async def get_location_spatial_summary(novel_id: str, name: str) -> list[dict]:
    """Get spatial relationships involving a location, aggregated across chapters."""
    facts = await chapter_fact_store.get_all_chapter_facts(novel_id)

    # (source, target, relation_type, value) → set of chapter_ids
    agg: dict[tuple[str, str, str, str], set[int]] = {}

    for fact_row in facts:
        fact = fact_row["fact"]
        chapter_id = fact.get("chapter_id", 0)
        for sr in fact.get("spatial_relationships", []):
            source = sr.get("source", "")
            target = sr.get("target", "")
            if name not in (source, target):
                continue
            key = (source, target, sr.get("relation_type", ""), sr.get("value", ""))
            agg.setdefault(key, set()).add(chapter_id)

    result = []
    for (source, target, relation_type, value), chapters in agg.items():
        result.append({
            "source": source,
            "target": target,
            "relation_type": relation_type,
            "value": value,
            "chapters": sorted(chapters),
        })
    result.sort(key=lambda r: -len(r["chapters"]))
    return result


async def get_entity_scenes(novel_id: str, entity_name: str) -> list[dict]:
    """Get scenes involving an entity, capped at 30."""
    scenes = await chapter_fact_store.get_all_scenes(novel_id)

    result: list[dict] = []
    for scene in scenes:
        # Check if entity appears in characters, location, or summary
        characters = scene.get("characters", [])
        char_names = [c if isinstance(c, str) else c.get("name", "") for c in characters]
        location = scene.get("location", "")
        summary = scene.get("summary", "") or scene.get("description", "")

        if entity_name in char_names or entity_name == location or entity_name in summary:
            # Determine the entity's role in this scene
            role = "提及"
            if entity_name == location:
                role = "场所"
            elif entity_name in char_names:
                # Check character_roles for richer info
                for cr in scene.get("character_roles", []):
                    if cr.get("name") == entity_name:
                        role = cr.get("role", "配")
                        break
                else:
                    role = "出场"

            result.append({
                "chapter": scene.get("chapter", 0),
                "index": scene.get("index", 0),
                "title": scene.get("title", "") or scene.get("heading", ""),
                "location": location,
                "emotional_tone": scene.get("emotional_tone", ""),
                "summary": (summary or "")[:80],
                "role": role,
            })
            if len(result) >= 30:
                break

    return result


async def get_location_conflicts_summary(novel_id: str) -> dict[str, list[dict]]:
    """Get location conflicts grouped by location name."""
    from src.services.conflict_detector import _detect_location_conflicts
    facts = await chapter_fact_store.get_all_chapter_facts(novel_id)

    parsed: list[tuple[int, dict]] = []
    for fact_row in facts:
        chapter_id = fact_row["fact"].get("chapter_id", 0)
        parsed.append((chapter_id, fact_row["fact"]))

    conflicts = _detect_location_conflicts(parsed)

    result: dict[str, list[dict]] = {}
    for c in conflicts:
        entity = c.entity
        result.setdefault(entity, []).append({
            "type": c.type,
            "severity": c.severity,
            "description": c.description,
            "chapters": c.chapters,
        })

    return result
