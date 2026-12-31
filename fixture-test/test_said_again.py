"""Conversations as a real Home Assistant had them and the recorder kept them, whoever answered each turn, then replayed:
the same answers, by the same, doing the same."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.intent import async_register_timer_handler
from homeassistant.core import Context

from recordings import moves
from test_milestone1 import fake_entry
from voice_home import home, without_ai  # noqa: F401 - fixtures.
from custom_components.assist_improver import evidence, measures, replay, simulate
from custom_components.assist_improver.cases import failed_calls, recording_turns, user_of
from custom_components.assist_improver.changes import setup_from_changes
from custom_components.assist_improver.exploration import SessionView
from custom_components.assist_improver.simulation import BY_ASSISTANT

OURS, AI, SENTENCE = "conversation.home_assistant", "conversation.stand_in", "sentence_trigger"


def listens(alias, words, *actions):
    return {"id": alias, "alias": alias, "triggers": [{"trigger": "conversation", "command": words}],
            "actions": list(actions)}


def lamp(on, name):
    return {"action": f"light.turn_{on}", "target": {"entity_id": f"light.{name}_lamp"}}


def says(words):
    return {"set_conversation_response": words}


NIGHT = listens("Night", "good night", lamp("on", "desk"), says("Sleep well."))
LATER = listens("Later", "good night", lamp("on", "desk"), {"delay": "00:00:05"}, lamp("on", "hall"),
                says("Sleep well."))
SILENT = listens("Silent", "good night", lamp("on", "desk"), says(""))
ALSO = listens("Also", "good night", lamp("on", "hall"), says("Sleep well."))
WHERE = listens("Where", "where am I", says("{{ trigger.satellite_id }}"))
# Its automations; its turns: (words, heard where, who answers, the answer (None: whichever), the lamps it moves).
CONVERSATIONS = {
    "Home Assistant's alone": ([], [
        ("turn on the lights", "Study", OURS, "Turned on the lights", ["desk"]),
        ("turn on the lights", "Hall", OURS, "Turned on the lights", ["hall"]),  # The room is where it's heard.
        ("what time is it", "Hall", OURS, None, []),
        ("turn off the desk lamp", "Hall", OURS, "Turned off the light", ["desk"])]),
    "in the app, a question that calls nothing first": ([], [
        ("what time is it", None, OURS, None, []),
        ("turn on the desk lamp", None, OURS, "Turned on the light", ["desk"]),
        ("make it cosy", None, AI, "Done.", ["hall"])]),
    "Home Assistant's, then the AI's": ([], [
        ("turn on the desk lamp", "Study", OURS, "Turned on the light", ["desk"]),
        ("make it cosy", "Study", AI, "Done.", ["hall"])]),
    "the AI's, then Home Assistant's": ([], [
        ("make it cosy", "Study", AI, "Done.", ["hall"]),
        ("turn on the desk lamp", "Study", OURS, "Turned on the light", ["desk"])]),
    "the AI asks back": ([], [
        ("make it cosy", "Study", AI, "Which lamp?", []),
        ("turn on the hall lamp", "Study", AI, "Done.", ["hall"])]),
    "an automation's sentence": ([NIGHT], [("good night", "Study", SENTENCE, "Sleep well.", ["desk"])]),
    "an automation's sentence, a wait in it": ([LATER], [
        ("good night", "Study", SENTENCE, "Sleep well.", ["desk", "hall"])]),
    "an automation that answers nothing": ([SILENT], [
        ("good night", "Study", SENTENCE, "", ["desk"]), ("make it cosy", "Study", AI, "Done.", ["hall"])]),
    "two automations on one sentence": ([SILENT, ALSO], [("good night", "Study", SENTENCE, None, ["desk", "hall"])]),
    "an automation that answers where it's heard": ([WHERE], [
        ("where am I", "Study", SENTENCE, "assist_satellite.study", []),
        ("where am I", "Hall", SENTENCE, "assist_satellite.hall", [])]),
}


async def had(home, provider, conversation):
    """The conversation, had in the home; what its AI will answer in a replay is what it answered here."""
    automations, turns = conversation
    if automations:
        await home.has("automation", automations)
    for words, where, who, answer, _ in turns:
        if who == AI:
            home.ai.says = answer
            home.ai.calls = [("intent__HassTurnOn", {"name": "Hall lamp"})] if answer == "Done." else ()
            provider.blocks += [[{"type": "tool_use", "id": f"call-{len(provider.blocks)}", "name": n, "input": a}]
                                for n, a in home.ai.calls] + [[{"type": "text", "text": answer}]]
        await home.said(words, at=where)
    return await home.over()


@pytest.mark.asyncio
@pytest.mark.parametrize("conversation", CONVERSATIONS.values(), ids=CONVERSATIONS)
async def test_a_conversation_replays_as_it_went_whoever_answered(home, provider, conversation):  # noqa: F811
    """A voice assistant with an AI behind it, Home Assistant's commands and automations' sentences first."""
    await home.with_a_provider(provider)
    await replays(home, await had(home, provider, conversation), conversation[1])
    assert not provider.blocks


async def replays(home, record, turns):
    """The conversation as recorded, and its replay on the home's setup today: each turn as it's written here. What it
    moved is Assist's in both: a turn's snapshot was taken before Home Assistant did anything about its words."""
    plan, today = await simulate.planned(home.hass, record)
    found = await simulate.Trial(home.hass, plan, record, today).run()
    went = [(t["answered_by"], t["messages"][-1]["content"]) for t in recording_turns(record)]
    view = SessionView(record)
    assert found["status"] == "reproduced", found["error"]
    for (words, _, who, answer, lamps), was, step in zip(turns, went, found["steps"], strict=True):
        again = step["answered_by"], step["reply"]
        assert again[0] == was[0] == who and (answer is None or again[1] == was[1] == answer), words
        assert {m["entity_id"] for m in moves(step["changes"])} == {f"light.{lamp}_lamp" for lamp in lamps} == {
            e for e, changes in view.changes.items() for c in changes
            if c["old"] != c["new"] and (c["by"], c["during_turn"]) == (BY_ASSISTANT, step["turn"])}, words


NO_AI = [("turn on the anglepoise", "Study", OURS, "Sorry, I am not aware of any device called anglepoise", []),
         ("is the hall lamp on", "Study", OURS, "No, off", []),
         ("good night", "Study", SENTENCE, "Sleep well.", ["desk"]),  # Whose reply names Home Assistant's own agent.
         ("turn on the lights", "Hall", OURS, "Turned on the lights", ["hall"])]


@pytest.mark.asyncio
async def test_a_home_with_no_ai_replays_with_none(without_ai, provider):  # noqa: F811
    """A refusal, a question, an automation's sentence and a command: no assistant is loaded, and no model asked."""
    record = await had(without_ai, provider, ([NIGHT], NO_AI))
    await replays(without_ai, record, NO_AI)
    plan, today = await simulate.planned(without_ai.hass, record)
    assert today["assistant"] is None and plan["notes"] == []
    assert provider.asked == [] and failed_calls(record) == 0


@pytest.mark.asyncio
async def test_words_said_by_an_action_replay_to_home_assistants_own_agent(without_ai):  # noqa: F811
    """An automation's conversation.process, or a script's, says who it's asked by, and no voice assistant hears it."""
    turns = [("good night", None, SENTENCE, "Sleep well.", ["desk", "hall"]),  # Its automation waits, then goes on.
             ("turn off the desk lamp", None, OURS, "Turned off the light", ["desk"]),
             ("turn on the anglepoise", None, OURS, "Sorry, I am not aware of any device called anglepoise", [])]
    await without_ai.has("automation", [LATER])
    for words, *_ in turns:
        answer = await without_ai.hass.services.async_call(
            "conversation", "process", {"text": words, "agent_id": OURS, **(
                {"conversation_id": without_ai.conversation_id} if without_ai.conversation_id else {})},
            blocking=True, return_response=True, context=Context(user_id="alex"))
        without_ai.conversation_id = answer["conversation_id"]
    record = await without_ai.over()
    assert [t["heard_by"] for t in recording_turns(record)] == [None] * 3 and user_of(record) == "alex"
    await replays(without_ai, record, turns)


@pytest.mark.asyncio
async def test_a_timer_set_at_a_speaker_that_runs_them_is_set_again(without_ai):  # noqa: F811
    async_register_timer_handler(without_ai.hass, without_ai.speakers["Study"], lambda *event: None)
    turns = [("set a timer for 5 minutes", "Study", OURS, "Timer set for 5 minutes", [])]
    await replays(without_ai, await had(without_ai, None, ([], turns)), turns)


@pytest.mark.asyncio
async def test_codes_checks_run_where_no_ai_answered(without_ai):  # noqa: F811
    """What a device can do, what an assistant's instructions render as, and a call resolved again: the first two ask
    nothing of who answered, and there's no AI's call to resolve."""
    record = await had(without_ai, None, ([], [("turn on the lights", "Study", OURS, None, ["desk"])]))
    today = await replay.setup_now(without_ai.hass)
    able = await evidence.capabilities(record, ["light.desk_lamp"], today)
    assert any(able["light.desk_lamp"].values())
    [rendered] = await evidence.render_instructions(
        record, today, ["Asked at {{ device_attr(llm_context.device_id, 'name') if llm_context.device_id }}."])
    assert "Asked at Study speaker." in str(rendered)
    assert await evidence.replay_calls(record, today) is None


@pytest.mark.asyncio
async def test_a_command_of_home_assistants_own_that_failed_fails_again(without_ai):  # noqa: F811
    turns = [("turn on the hall lamp", "Study", OURS, "An unexpected error occurred", [])]
    without_ai.jam("Hall lamp")
    await replays(without_ai, await had(without_ai, None, ([], turns)), turns)


@pytest.mark.asyncio
async def test_with_a_change_the_voice_assistants_ai_answers_what_home_assistant_did(home, provider):  # noqa: F811
    """No AI answered the conversation, so its replays have the one its voice assistant has today: nothing asks it
    without the change, and it answers once the automation that got in its way is off."""
    await home.with_a_provider(provider)
    cosy = listens("Cosy", "make it cosy", lamp("on", "desk"), says("Cosy."))
    record = await had(home, provider, ([cosy], [("make it cosy", "Study", SENTENCE, "Cosy.", ["desk"])]))
    provider.blocks = [[{"type": "tool_use", "id": "on", "name": "intent__HassTurnOn", "input": {"name": "Hall lamp"}}],
                       [{"type": "text", "text": "Done."}]]
    goals = measures.goals_of({"turns": 1, "goals": [{
        "turn": 1, "summary": "Hall lamp on", "kind": "state", "entity_id": "light.hall_lamp", "state": "on"}]})
    runtime = SimpleNamespace(recorder=SimpleNamespace(export=AsyncMock(return_value=record)),
                              replays=simulate.Replays(home.hass))
    test = await simulate.test(home.hass, fake_entry({"ai_task_entity_id": "ai_task.fixture"}), runtime, record["id"],
                               goals, {"title": "Let the AI answer", "changes": [
                                   {"kind": "automation", "id": "Cosy", "on": False}]})
    assert test["validated"] and not provider.blocks and test["provider"]["subentry_id"] == "fixture-ai"
    assert [runtime.replays.items[test[k]["plan"]]["steps"][0]["answered_by"] for k in ("before", "after")] == [
        SENTENCE, AI]


@pytest.mark.asyncio
async def test_a_conversation_two_ais_answered_cant_be_replayed(home, provider):  # noqa: F811
    record = await had(home, provider, ([], [("make it cosy", "Study", AI, "Done.", ["hall"])] * 2))
    record["chat_log"]["content"][-1]["agent_id"] = "conversation.another"
    with pytest.raises(simulate.Untestable, match="More than one AI answered this conversation") as raised:
        await simulate.planned(home.hass, record)
    assert raised.value.conversation


@pytest.mark.asyncio
async def test_an_automation_gets_its_week_in_a_home_with_no_ai(without_ai):  # noqa: F811
    """What an improvement's review shows of an automation asks nothing of who answered the conversation it's from."""
    record = await had(without_ai, None, ([], [("good night", "Study", OURS, None, [])]))
    changes = [{"kind": "automation", "id": "Night", "config": NIGHT}]
    source = recording_turns(record)[0]["source"]
    [found] = (await evidence.improvement_week(
        without_ai.hass, SimpleNamespace(export=AsyncMock(return_value=record)), {
            "conversation": record["id"], "changes": changes,
            "setup": setup_from_changes(changes, source=source, prompt=None, scripts={})}))["automations"]
    assert found["new"] and found["week"]["days"] == evidence.WEEK_DAYS
