"""Conversations as a real Home Assistant had them and the recorder kept them, whoever answered each turn, then replayed:
the same answers, by the same, doing the same."""

from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.components import assist_pipeline
from homeassistant.components.assist_pipeline.pipeline import KEY_ASSIST_PIPELINE
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.components.intent import async_register_timer_handler
from homeassistant.core import Context
from homeassistant.helpers import device_registry as dr, entity_registry as er

from recordings import moves
from test_milestone1 import fake_entry
from voice_home import home, without_ai  # noqa: F401 - fixtures.
from custom_components.assist_improver import evidence, measures, replay, simulate
from custom_components.assist_improver.cases import NOT_AI, failed_calls, recording_turns, user_of
from custom_components.assist_improver.changes import setup_from_changes
from custom_components.assist_improver.exploration import SessionView
from custom_components.assist_improver.hypotheses import Sessions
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
# Its automations; its turns: (words, heard where (OURS: said to it by an action), who answers, the answer (None:
# whichever), the lamps it moves).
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
        if where != OURS:
            await home.said(words, at=where)
            continue
        said = await home.hass.services.async_call(  # By an action, to Home Assistant's own agent.
            "conversation", "process", {"text": words, "agent_id": OURS, **(
                {"conversation_id": home.conversation_id} if home.conversation_id else {})},
            blocking=True, return_response=True, context=Context(user_id="alex"))
        home.conversation_id = said["conversation_id"]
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
@pytest.mark.parametrize("file", [
    None, "homeassistant:\n", "conversation: [\n", "intent_script: {Quiet: 5}\nconversation: {intents: 5}\n",
    "homeassistant: {packages: {one: {conversation: {intents: {Quiet: [hush now]}}}}}\nconversation: {intents: 5}\n"],
    ids=["gone", "without it", "not YAML", "refused", "refused, with a package that has the same"])
async def test_a_home_whose_configuration_yaml_broke_since_it_started_replays(without_ai, provider, file):  # noqa: F811
    """Its own intents (intent_script) are set up with none in them, as Home Assistant would start with that file."""
    await without_ai.has("intent_script", {"Quiet": {"speech": {"text": "Hushed."}}})
    record = await had(without_ai, provider, ([NIGHT], NO_AI))
    path = Path(without_ai.hass.config.path("configuration.yaml"))
    path.unlink(missing_ok=True) if file is None else path.write_text(file)
    await replays(without_ai, record, NO_AI)


@pytest.mark.asyncio
async def test_words_said_by_an_action_replay_to_home_assistants_own_agent(without_ai):  # noqa: F811
    """An automation's conversation.process, or a script's, says who it's asked by, and no voice assistant hears it."""
    turns = [("good night", OURS, SENTENCE, "Sleep well.", ["desk", "hall"]),  # Its automation waits, then goes on.
             ("turn off the desk lamp", OURS, OURS, "Turned off the light", ["desk"]),
             ("turn on the anglepoise", OURS, OURS, "Sorry, I am not aware of any device called anglepoise", [])]
    record = await had(without_ai, None, ([LATER], turns))
    assert [t["heard_by"] for t in recording_turns(record)] == [None] * 3 and user_of(record) == "alex"
    await replays(without_ai, record, turns)


@pytest.mark.asyncio
async def test_a_timer_set_at_a_speaker_that_runs_them_is_set_again(without_ai):  # noqa: F811
    async_register_timer_handler(without_ai.hass, without_ai.speakers["Study"], lambda *event: None)
    turns = [("set a timer for 5 minutes", "Study", OURS, "Timer set for 5 minutes", [])]
    await replays(without_ai, await had(without_ai, None, ([], turns)), turns)


@pytest.mark.asyncio
async def test_codes_checks_run_where_no_ai_answered(without_ai):  # noqa: F811
    """What a device can do, what an assistant's instructions render as, and a request said again."""
    record = await had(without_ai, None, ([], [("turn on the lights", "Study", OURS, None, ["desk"])]))
    today = await replay.setup_now(without_ai.hass)
    able = await evidence.capabilities(record, ["light.desk_lamp"], today)
    assert any(able["light.desk_lamp"].values())
    [rendered] = await evidence.render_instructions(
        record, today, ["Asked at {{ device_attr(llm_context.device_id, 'name') if llm_context.device_id }}."])
    assert "Asked at Study speaker." in str(rendered)
    assert await evidence.replay_calls(record, today) == [[1, {"said": "turn on the lights"}, {
        "answered_by": NOT_AI[OURS], "acted_on": ["light.desk_lamp"], "says": "Turned on the lights"}]]


@pytest.mark.asyncio
async def test_a_command_of_home_assistants_own_that_failed_fails_again(without_ai):  # noqa: F811
    turns = [("turn on the hall lamp", "Study", OURS, "An unexpected error occurred", [])]
    without_ai.jam("Hall lamp")
    await replays(without_ai, await had(without_ai, None, ([], turns)), turns)


@pytest.mark.asyncio
async def test_an_error_home_assistant_ends_a_turn_in_before_its_ai_is_asked_is_its_answer(home, provider):  # noqa: F811
    """There's no Shopping List here, so its command has nothing to run; Home Assistant logs the error as its AI's."""
    await home.with_a_provider(provider)
    record = await had(home, provider, ([], [MILK, COSY]))
    del provider.blocks[0]  # What the AI would say to the first: it's never asked.
    plan, today = await simulate.planned(home.hass, record)
    found = await simulate.Trial(home.hass, plan, record, today).run()
    assert found["status"] == "reproduced", found["error"]
    assert [(s["answered_by"], s["reply"]) for s in found["steps"]] == [(OURS, MILK[3]), (AI, "Done.")]
    assert not provider.blocks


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
async def test_a_conversation_two_voice_assistants_heard_is_tested_and_checked_with_the_same_ai(
        home, provider):  # noqa: F811
    """Begun at one with no AI and gone on with at one with an AI, Home Assistant answering both: what a change leaves
    it unable to do goes to that AI, in a test and in code's check alike."""
    await home.with_a_provider(provider)
    alone = await home.hass.data[KEY_ASSIST_PIPELINE].pipeline_store.async_create_item({
        **{k: v for k, v in assist_pipeline.async_get_pipeline(home.hass).to_json().items() if k != "id"},
        "name": "Alone", "conversation_engine": OURS})
    await home.said("turn on the hall lamp", at="Study", pipeline_id=alone.id)
    await home.said(DESK[0], at="Study")
    record = await home.over()
    plan, today = await simulate.planned(home.hass, record)
    unseen = setup_from_changes([of("desk", expose=False)], source=today["home"], prompt=None, scripts={})
    provider.blocks = [[{"type": "text", "text": "I can't see it."}]]
    found = await simulate.Trial(home.hass, plan, record, today, setup=unseen).run()
    assert [s["answered_by"] for s in found["steps"]] == [OURS, AI], found["error"]
    checked = await evidence.replay_calls(record, today, unseen)
    assert [came["answered_by"] for _, what, came in checked if "said" in what] == [NOT_AI[OURS], "the AI"]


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


def of(which, /, **fields):
    return {"kind": "registry", "entity_id": f"light.{which}_lamp", **fields}


def sentence(config):
    return {"kind": "automation", "id": config["id"], "config": config}


async def twins(home):
    """The porch has a lamp of the hall lamp's name, which Assist can't see."""
    er.async_get(home.hass).async_update_entity("light.porch_lamp", name="Hall lamp")
    async_expose_entity(home.hass, "conversation", "light.porch_lamp", False)


async def no_room(home):
    """The hall's speaker is in no room."""
    dr.async_get(home.hass).async_update_device(home.speakers["Hall"], area_id=None)


async def ai_only(home):
    await assist_pipeline.async_update_pipeline(
        home.hass, assist_pipeline.async_get_pipeline(home.hass), prefer_local_intents=False)


@dataclass
class Check:
    """What was said (CONVERSATIONS' turns), a change since, and each thing that comes out differently with it: (turn,
    the words or the AI's tool, what came of it, what comes of it now): who answers, or not, and the lamps acted on, the AI's at home."""
    turns: list
    change: list
    signals: list = field(default_factory=list)
    automations: tuple = ()
    home: object = None  # What's special about it: a function above.
    checked: int = 1


ANGLEPOISE = ("turn on the anglepoise", "Study", AI, "Done.", ["hall"])
COSY = ("make it cosy", "Study", AI, "Done.", ["hall"])
DESK = ("turn on the desk lamp", "Study", OURS, None, ["desk"])
LIGHTS = ("turn on the lights", "Study", OURS, None, ["desk"])
MILK = ("add milk to the shopping list", "Study", AI, "Error: Unknown intent HassShoppingListAddItem", [])
CALL = "intent__HassTurnOn"
CHECKS = {
    "a request Home Assistant ends in an error": Check(
        [MILK], [sentence(listens("List", "add {item} to the shopping list", lamp("on", "porch"), says("Added.")))],
        [(1, MILK[0], [OURS], [SENTENCE, "porch"])]),
    "an alias takes what the AI did": Check(
        [ANGLEPOISE], [of("desk", aliases=["anglepoise"])], [(1, ANGLEPOISE[0], [AI, "hall"], [OURS, "desk"])]),
    "the calls of an AI no longer asked aren't made": Check(
        [ANGLEPOISE], [of("desk", aliases=["anglepoise"]), of("hall", expose=False)],
        [(1, ANGLEPOISE[0], [AI, "hall"], [OURS, "desk"])]),
    "a name moves to another lamp": Check(
        [("turn off the hall lamp", "Study", OURS, None, [])],
        [of("hall", name="Landing lamp"), of("desk", name="Hall lamp")],
        [(1, "turn off the hall lamp", [OURS, "hall"], [OURS, "desk"])]),
    "a lamp Assist sees makes a name two lamps'": Check(
        [("turn on the hall lamp", None, OURS, None, ["hall"])], [of("porch", expose=True)],
        [(1, "turn on the hall lamp", [OURS, "hall"], [AI])], home=twins),
    "a lamp put in a room": Check(
        [LIGHTS], [of("porch", area_id="study")], [(1, LIGHTS[0], [OURS, "desk"], [OURS, "desk", "porch"])]),
    "a room given to the speaker that heard it": Check(
        [("turn on the lights", "Hall", AI, "Which ones?", [])],
        [{"kind": "registry", "device_id": "Hall", "area_id": "hall"}],
        [(1, "turn on the lights", [AI], [OURS, "hall"])], home=no_room),
    "a sentence takes another request, whatever it names": Check(
        [DESK, COSY], [sentence(listens("Mood", "make it {mood}", lamp("on", "porch"), says("So be it.")))],
        [(2, COSY[0], [AI, "hall"], [SENTENCE, "porch"])]),
    "a sentence no longer listened for": Check(
        [("where am I", "Study", SENTENCE, "At home.", [])], [{"kind": "automation", "id": "Finder", "on": False}],
        [(1, "where am I", [SENTENCE], [AI])], automations=({
            "id": "Finder", "alias": "Finder", "action": [says("At home.")],  # As before 2024.10.
            "trigger": {"triggers": [{"platform": "conversation", "command": "where am I"}]}},)),
    "a lamp's name in a request that comes out the same": Check(
        [DESK, COSY], [of("desk", aliases=["big lamp"]), of("hall", aliases=["small lamp"])]),
    "a question the AI is left": Check(
        [("is the desk lamp on", "Study", AI, "It's off.", [])], [of("desk", expose=False)]),
    "an answer to what the AI asked": Check(
        [("make it cosy", "Study", AI, "Which lamp?", []), ANGLEPOISE], [of("desk", aliases=["anglepoise"])]),
    "an automation no words start": Check(
        [DESK, COSY], [sentence({"id": "Dusk", "alias": "Dusk", "triggers": [{"trigger": "time", "at": "18:00:00"}],
                                 "actions": [lamp("on", "porch"), {"event": "conversation"}]})], checked=0),
    "a voice assistant that asks only its AI": Check(
        [ANGLEPOISE, COSY], [of("desk", aliases=["anglepoise"]), of("hall", expose=False)],
        [(1, CALL, ["hall"], ["failed"]), (2, CALL, ["hall"], ["failed"])], home=ai_only),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("check", CHECKS.values(), ids=CHECKS)
async def test_a_changes_check_says_the_households_other_requests_again(home, provider, check):  # noqa: F811
    """Before an idea is proposed, no model asked: what someone else would now answer, or answer otherwise."""
    if check.home:
        await check.home(home)
    record = await had(home, provider, (list(check.automations), check.turns))
    assert [t["answered_by"] for t in recording_turns(record)] == [who for _, _, who, *_ in check.turns]
    sessions = Sessions([{"recording_id": record["id"], "extra_turns": [], "goals": []}], [SessionView(record)])
    sessions.today = await replay.setup_now(home.hass)
    changes = [{**c, "device_id": home.speakers[c["device_id"]]} if "device_id" in c else c for c in check.change]
    found = (await evidence.Evidence(sessions, sessions.today).check({"changes": changes}))["resolution_signals"]
    answerer = {"the AI": AI, **{name: who for who, name in NOT_AI.items()}}

    def short(came):
        lamps = [e.removeprefix("light.").removesuffix("_lamp") for e in came.get("acted_on") or []]
        return ([answerer[came["answered_by"]]] if "answered_by" in came else []) + lamps or ["failed"]
    assert [(s["turn"], s.get("said") or s["tool"], short(s["before"]), short(s["after"]))
            for s in found["resolving_differently"]] == check.signals
    assert (found["sessions_checked"], found["skipped"], provider.asked) == (check.checked, [], [])


@pytest.mark.asyncio
async def test_a_draft_with_only_its_variables_put_in_order_is_checked_anew(home, provider):  # noqa: F811
    """Home Assistant sets an automation's variables one after another, so one that uses a later one finds nothing."""
    record = await had(home, provider, ([], [COSY]))
    sessions = Sessions([{"recording_id": record["id"], "extra_turns": [], "goals": []}], [SessionView(record)])
    sessions.today = await replay.setup_now(home.hass)
    facts, answers = evidence.Evidence(sessions, sessions.today), []
    room, line = ("room", "The study"), ("line", "{{ room }} is cosy.")
    for variables in ([line, room], [room, line]):
        mood = {**listens("Mood", COSY[0], says("{{ line }}")), "variables": dict(variables)}
        [differs] = (await facts.check({"changes": [sentence(mood)]}))["resolution_signals"]["resolving_differently"]
        answers.append(differs["after"]["says"])
    assert answers == ["is cosy.", "The study is cosy."]
