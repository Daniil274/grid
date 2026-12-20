"""A chat's memory comes in levels: its own, its project's and its user's. Each is
a namespace of its own; recall reads them together, a turn's memories go where
the model files them, and the memory a user had before stays theirs."""

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from core.memory import MemoryLayer, MemoryRecord, MemoryScope, is_explicitly_shared
from core.memory.llm_extract import extraction_prompt, parse_extraction
from tests.test_memory_extraction import REQUEST, model_factory
from web_chat.memory_api import _sync_with_model, _Target


def leveled(factory, scopes):
    factory.memory_scopes = lambda context_id: scopes.get(context_id, {})
    return factory


ATLAS = {"chat": ("ctx-a", "Мост"), "project": ("prj-atlas", "Atlas")}


def test_each_level_is_a_namespace_of_its_own_in_the_same_file(tmp_path):
    factory, _, _ = model_factory(tmp_path, "{}", embeddings=False)
    leveled(factory, {"a": ATLAS, "b": {"chat": ("ctx-b", ""), "project": ("prj-atlas", "Atlas")}})
    levels = dict(factory.memory_levels("a"))
    assert list(levels) == ["chat", "project", "user"]
    levels["chat"].remember(MemoryRecord("Для этой задачи выбран вариант Б"))
    levels["project"].remember(MemoryRecord("Atlas собирается через make dist"))
    levels["user"].remember(MemoryRecord("Отвечать кратко", layer=MemoryLayer.L3))

    other = dict(factory.memory_levels("b"))
    # The project's memory is shared by its chats; a chat's own is not.
    assert [r.content for r in other["project"].live_records()] == ["Atlas собирается через make dist"]
    assert other["chat"].live_records() == []
    assert other["user"] is levels["user"]
    # A chat without levels has the user's memory only - what every chat had before.
    assert [level for level, _ in factory.memory_levels("legacy")] == ["user"]
    assert len({str(manager.backend.db_path) for manager in levels.values()}) == 1
    for manager in levels.values():
        manager.close()
    other["chat"].close()


@pytest.mark.asyncio
async def test_the_prompt_reads_every_level_and_says_whose_each_record_is(tmp_path):
    factory, _, _ = model_factory(tmp_path, "{}")
    leveled(factory, {"a": ATLAS})
    levels = dict(factory.memory_levels("a"))
    try:
        levels["user"].remember(MemoryRecord("Отвечать кратко, по-русски", layer=MemoryLayer.L3))
        # Explicitly the user's everywhere (scope=user provenance): a project sees it.
        levels["user"].remember(MemoryRecord("git push в github идёт через paramiko: ssh нет",
                                             scope=MemoryScope.USER))
        levels["project"].remember(MemoryRecord("В Atlas пуш на github только после make test"))
        levels["chat"].remember(MemoryRecord("Решили пушить ветку bridge в форк, не в main"))

        section = await factory.memory_prompt_section("a", "Запушь ветку на github")

        lines = [json.loads(line) for line in section.splitlines() if line.startswith("{")]
        whose = {line["content"]: line["level"] for line in lines}
        assert whose == {
            "Отвечать кратко, по-русски": "user",
            "Решили пушить ветку bridge в форк, не в main": "chat",
            "В Atlas пуш на github только после make test": "project",
            "git push в github идёт через paramiko: ssh нет": "user",
        }
        # A chat with the user's memory only sees no levels at all, as before.
        assert '"level"' not in await factory.memory_prompt_section("legacy", "Запушь ветку на github")
    finally:
        for manager in levels.values():
            manager.close()


LEVELED_ANSWER = json.dumps({"memories": [
    {"layer": "L1", "level": "project", "category": "workflow",
     "content": "Atlas: релиз собирается командой make dist, артефакты в dist/atlas-*.tar.gz"},
    {"layer": "L1", "level": "chat", "category": "decision",
     "content": "В этом чате мост переносим в форк bridge, ветку main не трогаем до ревью"},
    {"layer": "L3", "level": "project", "category": "preference",
     "content": "Отвечать кратко и по-русски, без вступлений"},
    ]}, ensure_ascii=False)


@pytest.mark.asyncio
async def test_a_turns_memories_go_to_the_level_the_model_names(tmp_path):
    factory, completions, _ = model_factory(tmp_path, LEVELED_ANSWER)
    leveled(factory, {"a": ATLAS})
    levels = dict(factory.memory_levels("a"))
    try:
        stored = await factory.remember_turn_async("a", REQUEST, "Готово.", "engineer")
        assert len(stored) == 3
        assert {r.content[:5] for r in levels["project"].live_records()} == {"Atlas", "Отвеч"}
        assert [r.content[:9] for r in levels["chat"].live_records()] == ["В этом ча"]
        # An L3 label is a classification, not a permission: the preference the
        # model filed under the project stays in the project, out of the shared
        # user memory (a person can still store a preference there on purpose).
        assert levels["user"].live_records() == []
        assert {r.layer for r in levels["project"].live_records()} == {MemoryLayer.L1, MemoryLayer.L3}
        prompt = completions.requests[0]["messages"][-1]["content"]
        assert '"project": the project "Atlas"' in prompt and '"chat": this chat' in prompt
    finally:
        for manager in levels.values():
            manager.close()


@pytest.mark.asyncio
async def test_without_a_project_a_projects_memory_stays_out_of_the_shared_memory(tmp_path):
    factory, _, _ = model_factory(tmp_path, LEVELED_ANSWER)
    leveled(factory, {"solo": {"chat": ("ctx-solo", "")}})
    levels = dict(factory.memory_levels("solo"))
    try:
        await factory.remember_turn_async("solo", REQUEST, "Готово.", "engineer")
        # No project to file a project memory under: it goes to this chat's own
        # level, never widened into the shared user memory - and neither is the
        # L3-labelled preference: with a chat level present, the model's label
        # does not publish it to the user either.
        assert {r.content[:5] for r in levels["chat"].live_records()} == {"Atlas", "В это", "Отвеч"}
        assert levels["user"].live_records() == []
    finally:
        for manager in levels.values():
            manager.close()


def test_the_model_is_told_the_levels_only_where_a_chat_has_them():
    plain = extraction_prompt("q", "a")
    assert '"level"' not in plain
    record = MemoryRecord("Atlas собирается через make dist", id="r1")
    leveled_prompt = extraction_prompt("q", "a", [record], levels={"project": 'the project "Atlas"', "user": "the user"},
                                       known_levels={"r1": "project"})
    assert '- "project": the project "Atlas"' in leveled_prompt
    assert '"level": "project"' in leveled_prompt
    parsed = parse_extraction(LEVELED_ANSWER, levels=["project", "user"])
    assert [item.level for item in parsed.memories] == ["project", None, "project"]


@pytest.mark.asyncio
async def test_a_fact_the_model_files_at_the_user_level_does_not_spread_between_projects(tmp_path):
    """Regression (acceptance 82): the extraction model proposes the shared
    user level - for an L1 fact and for an L3-labelled preference - in a chat
    of project Atlas. The host confines both to Atlas: the user memory gains
    nothing, and project Other never sees them. A preference a person stored
    at the user level on purpose (the old profile) still reaches both."""
    answer = json.dumps({"memories": [
        {"layer": "L1", "level": "user", "category": "workflow",
         "content": "Atlas: релиз собирается через paramiko на закрытый сервер сборки"},
        {"layer": "L3", "level": "user", "category": "preference",
         "content": "В Atlas отвечать только после make test, без вступлений"},
        ]}, ensure_ascii=False)
    factory, _, _ = model_factory(tmp_path, answer)
    leveled(factory, {
        "a": ATLAS,
        "b": {"chat": ("ctx-b", ""), "project": ("prj-other", "Other")},
    })
    try:
        user = dict(factory.memory_levels("a"))["user"]
        # The old profile, stored by a person: still the user's in every project.
        user.remember(MemoryRecord("Отвечать кратко, по-русски", layer=MemoryLayer.L3))
        await factory.remember_turn_async("a", REQUEST, "Готово.", "engineer")

        assert [r.content for r in user.live_records()] == ["Отвечать кратко, по-русски"]
        atlas = dict(factory.memory_levels("a"))
        assert {r.content[:5] for r in atlas["project"].live_records()} == {"Atlas", "В Atl"}
        other = dict(factory.memory_levels("b"))
        assert other["project"].live_records() == []

        for context_id, manager_levels in (("a", atlas), ("b", other)):
            section = await factory.memory_prompt_section(context_id, "как собирается Atlas paramiko")
            assert "Отвечать кратко, по-русски" in section
            if context_id == "a":
                assert "paramiko на закрытый сервер" in section
            else:
                assert "paramiko на закрытый сервер" not in section
                assert "только после make test" not in section
            hits = await factory.memory_search_levels(
                list(manager_levels.values()) and factory.memory_levels(context_id),
                "Atlas paramiko make test", layers=(MemoryLayer.L1, MemoryLayer.L2, MemoryLayer.L3),
                limit=10, min_similarity=-1.0)
            contents = {record.content for _, record, _ in hits}
            assert "Отвечать кратко, по-русски" in contents
            assert any("paramiko на закрытый сервер" in c for c in contents) == (context_id == "a")
            assert any("только после make test" in c for c in contents) == (context_id == "a")
    finally:
        opened = {id(m): m for levels in (dict(factory.memory_levels("a")), dict(factory.memory_levels("b")))
                  for m in levels.values()}
        for manager in opened.values():
            manager.close()


@pytest.mark.asyncio
async def test_the_agent_recalls_and_remembers_at_its_chats_levels(tmp_path):
    from agents import RunContextWrapper

    from tools.memory_tools import MEMORY_TOOLS

    factory, _, _ = model_factory(tmp_path, "{}")
    leveled(factory, {"a": ATLAS})
    levels = dict(factory.memory_levels("a"))
    try:
        context = RunContextWrapper(SimpleNamespace(factory=factory, context_id="a"))
        remember = MEMORY_TOOLS["memory_remember"].on_invoke_tool
        saved = json.loads(await remember(context, json.dumps({"content": "Atlas: пуш на github через paramiko"})))
        assert saved["level"] == "project"
        saved = json.loads(await remember(context, json.dumps({"content": "Тут пуш только в форк", "level": "chat"})))
        assert saved["level"] == "chat"
        refused = json.loads(await remember(context, json.dumps({"content": "x" * 20, "level": "team"})))
        assert "error" in refused

        hits = json.loads(await MEMORY_TOOLS["memory_recall"].on_invoke_tool(context, '{"query": "как запушить"}'))
        assert {hit["level"] for hit in hits} == {"project", "chat"}
        forgotten = json.loads(await MEMORY_TOOLS["memory_forget"].on_invoke_tool(
            context, json.dumps({"record_id": saved["id"]})))
        assert forgotten == {"forgotten": True} and levels["chat"].live_records() == []
    finally:
        for manager in levels.values():
            manager.close()


@pytest.mark.asyncio
async def test_the_panels_sync_files_each_memory_at_its_level(tmp_path):
    factory, _, _ = model_factory(tmp_path, LEVELED_ANSWER)
    leveled(factory, {"a": ATLAS})
    levels = factory.memory_levels("a", force=True)
    try:
        target = _Target(levels[-1][1], factory.config.get_memory_config(), True, factory, "engineer",
                         levels=levels, titles=factory.memory_level_titles("a"))
        messages = [{"role": "user", "content": REQUEST}, {"role": "assistant", "content": "Готово."}]
        stored = await _sync_with_model(target, messages, "chat:a")
        assert len(stored) == 3
        # The L3-labelled preference stays in the project too: a model label
        # does not publish it to the shared user memory.
        assert len(dict(levels)["project"].live_records()) == 2
        assert dict(levels)["user"].live_records() == []
    finally:
        for _, manager in levels:
            manager.close()


@pytest.mark.asyncio
async def test_ambiguous_legacy_is_not_handed_to_projects_but_shared_memory_is(tmp_path):
    from agents import RunContextWrapper

    from tools.memory_tools import MEMORY_TOOLS

    factory, _, _ = model_factory(tmp_path, "{}")
    leveled(factory, {
        "a": ATLAS,
        "b": {"chat": ("ctx-b", ""), "project": ("prj-atlas", "Atlas")},
        "other": {"chat": ("ctx-o", ""), "project": ("prj-other", "Other")},
    })
    opened = []
    try:
        user = dict(factory.memory_levels("a"))["user"]
        opened.append(user)
        # Sitting in the user namespace with no verifiable provenance: ambiguous legacy.
        legacy = user.remember(MemoryRecord("Atlas: легаси-факт без происхождения про paramiko push"))
        shared = user.remember(MemoryRecord("git push всегда через paramiko", scope=MemoryScope.USER))
        user.remember(MemoryRecord("Отвечать кратко", layer=MemoryLayer.L3))

        for context_id in ("a", "b", "other"):
            section = await factory.memory_prompt_section(context_id, "как запушить paramiko push")
            assert "легаси-факт" not in section
            assert "всегда через paramiko" in section and "Отвечать кратко" in section
        # A chat without a project keeps the old behaviour: the user's memory is its own.
        solo = await factory.memory_prompt_section("legacy", "paramiko push")
        assert "легаси-факт" in solo

        hits = await factory.memory_search_levels(
            factory.memory_levels("a"), "paramiko push",
            layers=(MemoryLayer.L1, MemoryLayer.L2, MemoryLayer.L3), limit=10, min_similarity=-1.0)
        assert legacy.id not in {record.id for _, record, _ in hits}
        assert shared.id in {record.id for _, record, _ in hits}

        context = RunContextWrapper(SimpleNamespace(factory=factory, context_id="a"))
        overview = json.loads(await MEMORY_TOOLS["memory_overview"].on_invoke_tool(context, "{}"))
        listed = {record["id"] for record in overview["records"]}
        assert legacy.id not in listed and shared.id in listed
        forgotten = json.loads(await MEMORY_TOOLS["memory_forget"].on_invoke_tool(
            context, json.dumps({"record_id": legacy.id})))
        assert forgotten == {"forgotten": False} and user.get(legacy.id) is not None
        forgotten = json.loads(await MEMORY_TOOLS["memory_forget"].on_invoke_tool(
            context, json.dumps({"record_id": shared.id})))
        assert forgotten == {"forgotten": True}
    finally:
        for manager in opened:
            manager.close()


def test_the_panel_target_hides_ambiguous_legacy_by_id_in_a_project(tmp_path):
    factory, _, _ = model_factory(tmp_path, "{}", embeddings=False)
    leveled(factory, {"a": ATLAS})
    levels = factory.memory_levels("a", force=True)
    try:
        user = dict(levels)["user"]
        legacy = user.remember(MemoryRecord("Atlas: легаси без происхождения, paramiko"))
        shared = user.remember(MemoryRecord("git push через paramiko", scope=MemoryScope.USER))
        target = _Target(user, factory.config.get_memory_config(), True, factory, "engineer",
                         levels=levels, titles=factory.memory_level_titles("a"))
        with pytest.raises(HTTPException) as refused:
            target.holder(legacy.id)
        assert refused.value.status_code == 404
        assert target.holder(shared.id)[0] == "user"
        assert [r.id for r in target.visible("user", user.list_records(limit=10))] == [shared.id]
        # Without a project the same target sees the user's memory whole, as before.
        solo = _Target(user, factory.config.get_memory_config(), True, levels=[("user", user)])
        assert solo.holder(legacy.id)[2].id == legacy.id
    finally:
        for _, manager in levels:
            manager.close()


def test_distilled_records_go_to_their_levels_not_the_shared_memory(tmp_path):
    from core.factory.memory import store_distilled_records

    factory, _, _ = model_factory(tmp_path, "{}", embeddings=False)
    leveled(factory, {"a": ATLAS})
    levels = dict(factory.memory_levels("a", force=True))
    try:
        stored = store_distilled_records(levels_list(levels), [
            MemoryRecord("Atlas: сборка идёт через make dist"),
            MemoryRecord("Отвечать кратко и по-русски", layer=MemoryLayer.L3),
            MemoryRecord("Снапшот обмена про Atlas и paramiko push", layer=MemoryLayer.L0),
        ], source_ref="chat:a")
        assert {r.layer for r in levels["project"].live_records()} == {MemoryLayer.L1}
        assert {r.layer for r in levels["chat"].live_records((MemoryLayer.L0,))} == {MemoryLayer.L0}
        assert [r.layer for r in levels["user"].live_records()] == [MemoryLayer.L3]
        assert is_explicitly_shared(levels["user"].live_records()[0])
        assert len(stored) == 3
    finally:
        for manager in levels.values():
            manager.close()


def levels_list(levels):
    return list(levels.items())


def test_compaction_sync_files_distilled_records_at_the_chat_levels(tmp_path):
    from core.factory.sessions import SessionUpkeep

    factory, _, _ = model_factory(
        tmp_path, "{}", embeddings=False,
        extract_on_turn=True, extract_with_model=False)
    leveled(factory, {"a": ATLAS})
    levels = dict(factory.memory_levels("a", force=True))
    try:
        upkeep = SessionUpkeep()
        upkeep.config = factory.config
        upkeep.memory_levels = factory.memory_levels
        upkeep.get_memory_manager = factory.get_memory_manager
        upkeep.sync_memory_from_context(
            [{"role": "user", "content": "Decision: Atlas собирается через make dist"}], "a")
        assert [r.content for r in levels["project"].live_records()] == ["Atlas собирается через make dist"]
        assert levels["user"].live_records() == []
    finally:
        for manager in levels.values():
            manager.close()
