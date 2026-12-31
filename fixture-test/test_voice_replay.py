"""A replayed turn is said to the household's voice assistant, whole, and Home Assistant decides who answers: a sentence
an automation listens for, its own commands where the voice assistant tries them first, or the AI (DETAILS P6.2.15)."""

import asyncio
import json
import time
from copy import deepcopy
from types import SimpleNamespace

import pytest
from homeassistant.components import assist_pipeline, conversation
from homeassistant.components.conversation.const import DATA_COMPONENT as AGENTS
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.chat_session import async_get_chat_session

from recordings import PROFILE, TARGET, at_home, before, bind_agent, heard, kept_home, moves, recorded_today
from test_simulate import LATE, hass, recording, run, setup  # noqa: F401 - hass is a fixture.
from test_worker import provider_process, real_worker  # noqa: F401 - fixtures.
from voice_home import AI
from custom_components.assist_improver import replay, sandbox as sandbox_module, simulate
from custom_components.assist_improver.cases import CaseError, recording_turns
from custom_components.assist_improver.sandbox import Sandbox, home_now, run_turn, seed

DESK, HALL, SPEAKER, SATELLITE = "light.desk", "light.hall", "speaker", "assist_satellite.speaker"
VOICE = {"language": "en", "conversation_language": "en", "stt_language": "en", "prefer_local_intents": True}
ALEX = {"name": "Alex", "is_admin": True, "group_ids": [], "refused": []}
GOOD_NIGHT = {"id": "night", "alias": "Night", "triggers": [{"trigger": "conversation", "command": ["good night"]}],
              "actions": [{"action": "light.turn_off", "target": {"entity_id": DESK}},
                          {"delay": {"minutes": 30}}, {"action": "light.turn_on", "target": {"entity_id": HALL}},
                          {"set_conversation_response": "Sleep well from {{ trigger.satellite_id }}."}]}


def rooms():
    """A desk lamp in the study and one in the hall; a speaker in the study whose satellite is set to the hall."""
    lamp = lambda name, on: {"state": on, "attributes": {"friendly_name": name,  # noqa: E731
                                                         "supported_color_modes": ["onoff"], "color_mode": "onoff"}}
    return kept_home({
        "states": {DESK: lamp("Desk lamp", "on"), HALL: lamp("Hall lamp", "off"),
                   SATELLITE: {"state": "idle", "attributes": {"friendly_name": "Speaker"}}},
        "entities": {DESK: {"area_id": "study"}, HALL: {"area_id": "hall"},
                     SATELLITE: {"area_id": "hall", "device_id": SPEAKER}},
        "areas": {"study": {"name": "Study"}, "hall": {"name": "Hall"}}, "exposure": {DESK: True, HALL: True},
        "devices": {SPEAKER: {"name": "Speaker", "area_id": "study"}}, "automations": [GOOD_NIGHT]})


class Listening(AI):
    """An AI that keeps what it was asked, and does as asked: asks back, runs the night script, takes its time, or has its
    provider time out."""

    def __init__(self):
        self.asked = []

    async def _async_handle_message(self, user_input, chat_log):
        self.asked.append((user_input.text, user_input.device_id, user_input.satellite_id, user_input.language,
                           user_input.extra_system_prompt, user_input.context.user_id))
        if "time out" in user_input.text:
            raise TimeoutError("The provider's own")
        if "night script" in user_input.text:
            self.calls = [("script__night", {})]
            result = await super()._async_handle_message(user_input, chat_log)
        else:
            chat_log.async_add_assistant_content_without_tools(conversation.AssistantContent(
                agent_id=self.entity_id, content="Which one?" if "ask me" in user_input.text else "The AI's answer."))
            result = conversation.async_get_result_from_chat_log(user_input, chat_log)
        if "take your time" in user_input.text:
            await asyncio.sleep(1.5)
        return result


async def talk(turns, *, typed=False, voice=VOICE, home=None, setup=None, until=None):
    """These words said one after another in a sandbox to its voice assistant (run_turn; until: when the turn after
    came; voice None: to its AI alone), or typed to it, as Home Assistant's own text entry says them: who answered each
    and what, how the lamps are after, what the AI was asked, and each turn as run_turn gives it."""
    seeded, ai, found = home or rooms(), Listening(), []
    sandbox = await Sandbox.start("UTC", seeded, setup)

    async def add(h):
        await h.data[AGENTS].async_add_entities([ai])

    async def text(h, words, number, device=None, satellite=None, told=None):
        ran, ours = {}, assist_pipeline.async_get_pipeline(h)
        await assist_pipeline.async_update_pipeline(h, ours, conversation_engine=ai.entity_id, **voice)
        with async_get_chat_session(h, "typed", context=None) as session:
            await h.loop.settle(until=assist_pipeline.PipelineInput(
                run=assist_pipeline.PipelineRun(
                    h, context=Context(id=f"turn-{number}", user_id="alex"),
                    pipeline=assist_pipeline.async_get_pipeline(h), start_stage=assist_pipeline.PipelineStage.INTENT,
                    end_stage=assist_pipeline.PipelineStage.INTENT,
                    event_callback=lambda e: ran.update({e.type: e.data})),
                session=session, intent_input=words, device_id=device, satellite_id=satellite,
                conversation_extra_system_prompt=told).execute(validate=True))  # The night's half hour, at once.
            await h.async_block_till_done()
            await h.loop.settle(until=h.async_block_till_done())
            with conversation.async_get_chat_log(h, session) as log:
                return {"by": log.content[-1].agent_id,
                        "reply": ran[assist_pipeline.PipelineEventType.INTENT_END]["intent_output"]["response"]}

    async def said(h, words, number, device=None, satellite=None, told=None):
        turn = await run_turn(h, words, "said", {"id": f"turn-{number}", "user_id": "alex", "parent_id": None}, "en",
                              ai.entity_id, device, satellite, told, voice, until=until)
        return {**turn, "by": turn["content"][-1]["agent_id"]}

    async def lamps(h):
        return h.states.get(DESK).state, h.states.get(HALL).state
    try:
        # Assist can file, as in every home the improver is in.
        await sandbox.run(lambda h: seed(h, person=ALEX, automations=seeded["automations"],
                                         scripts=seeded.get("scripts"), filing=True))
        await sandbox.run(add)
        for number, (words, *asked) in enumerate(turns):
            turn = await sandbox.run(text if typed else said, words, number, *asked)
            speech = turn["reply"].get("speech", {}).get("plain", {}).get("speech")
            found.append(SimpleNamespace(by=turn["by"], says=speech, lamps=await sandbox.run(lamps), turn=turn,
                                         asked_its_ai=sandbox.consulted,
                                         response={k: turn["reply"].get(k) for k in ("response_type", "data")}))
        return found, ai.asked, sandbox
    finally:
        await sandbox.stop()


SAID = [("turn on the hall lamp",), ("tell me a joke",), ("turn off the lights", SPEAKER),
        ("good night", SPEAKER, SATELLITE), ("turn on the lights", SPEAKER, SATELLITE),
        ("ask me something", SPEAKER, SATELLITE, "Be brief."), ("good night",), ("turn on the desk lamp",),
        ("open the garage door",)]


@pytest.mark.asyncio
@pytest.mark.parametrize("prefer_local", [True, False])
async def test_words_said_to_the_voice_assistant_get_what_home_assistants_own_text_entry_gives_them(
        hass, effect_guards, prefer_local):  # noqa: F811
    """Who answers, the words, what the lamps do and what the AI is asked (the device, the satellite, the language, what
    it's told besides, whose request it is): all as Home Assistant's own text entry has them, whether the voice
    assistant tries Home Assistant's commands first or not. After an AI's question, the next words go to the AI. Said
    to the AI alone, it's asked them the same."""
    voice = {**VOICE, "prefer_local_intents": prefer_local}
    said, asked, sandbox = await talk(SAID, voice=voice)
    typed, theirs, _ = await talk(SAID, typed=True, voice=voice)
    assert [(t.by, t.says, t.response, t.lamps) for t in said] == [(t.by, t.says, t.response, t.lamps) for t in typed]
    assert asked == theirs and sandbox.unsimulated == [] and effect_guards == []
    own = conversation.HOME_ASSISTANT_AGENT if prefer_local else "conversation.stand_in"
    assert [t.by for t in said] == [own, "conversation.stand_in", own, "sentence_trigger", own, "conversation.stand_in",
                                    "conversation.stand_in", own, "conversation.stand_in"]
    assert [t.asked_its_ai for t in said] == [t.by == "conversation.stand_in" for t in said]
    if prefer_local:  # The device's room, the study; then its satellite's own, the hall.
        assert said[1].lamps == ("on", "on") and said[2].lamps == ("off", "on") and said[4].lamps == ("off", "on")
    assert said[3].says == f"Sleep well from {SATELLITE}."
    assert ("ask me something", SPEAKER, SATELLITE, "en", "Be brief.", "alex") in asked
    _, told, _ = await talk([SAID[5]], voice=None)
    assert told == [("ask me something", SPEAKER, SATELLITE, "en", "Be brief.", "alex")]


@pytest.mark.asyncio
async def test_a_sentences_automation_is_its_turns_doing_steps_after_a_delay_among_them(
        hass, effect_guards):  # noqa: F811
    """An automation a sentence sets off runs under a context of its own: its calls are in the turn's call log and what
    they changed is the turn's request's doing (caused)."""
    [night], _, _ = await talk([("good night",)])
    turn = night.turn
    assert [a["action"] for a in turn["actions"]] == ["light.turn_off", "light.turn_on"]
    assert {c["entity_id"]: turn["caused"].get(c["new"]["context"]["id"], [None])[0] for c in turn["changes"]
            if c["entity_id"].startswith("light.")} == {DESK: 0, HALL: 0}
    assert effect_guards == []


@pytest.mark.asyncio
async def test_what_another_automation_on_the_sentence_first_does_after_the_answer_isnt_the_turns(
        hass, effect_guards):  # noqa: F811
    """As in a recording (DETAILS P8.2.10): one answers, and what the other does a minute on is its own doing."""
    late = {**GOOD_NIGHT, "id": "late", "actions": GOOD_NIGHT["actions"][1:3]}
    answers = {**GOOD_NIGHT, "id": "answers", "actions": [{"set_conversation_response": "Sleep well."}]}
    [night], _, _ = await talk([("good night",)], home={**rooms(), "automations": [answers, late]})
    [lamp] = [c for c in night.turn["changes"] if c["entity_id"] == HALL]
    assert night.says == "Sleep well." and night.lamps == ("on", "on") and night.turn["actions"] == []
    assert night.turn["caused"][lamp["new"]["context"]["id"]][0] is None and effect_guards == []


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["good night", "i am off to bed, night script please"])
async def test_a_turn_still_waiting_when_the_next_one_came_isnt_finished(
        hass, effect_guards, monkeypatch, words):  # noqa: F811
    """A half-hour wait, a sentence's automation's or in a script the AI runs as a tool, isn't over by the next recorded
    turn, 20 s later: the turn gets GAP_SECONDS real seconds more, never the half hour, then it's one that wasn't
    finished (DETAILS P6.2.9). With no turn after, the wait passes at once."""
    monkeypatch.setattr(sandbox_module, "GAP_SECONDS", 0.5)
    home = rooms()
    home |= {"at": "2026-03-01T06:00:00+00:00", "exposure": {**home["exposure"], "script.night": True}, "scripts": {
        "night": {"alias": "Night", "sequence": GOOD_NIGHT["actions"][:3]}}}
    [done], _, _ = await talk([(words,)], home=home)
    assert done.lamps == ("off", "on") and [a["action"] for a in done.turn["actions"]][-1] == "light.turn_on"
    began = time.monotonic()
    with pytest.raises(CaseError, match="The assistant didn't finish this turn"):
        await talk([(words,)], home=home, until="2026-03-01T06:00:20+00:00")
    assert 0.5 <= time.monotonic() - began < 15 and effect_guards == []


@pytest.mark.asyncio
async def test_the_ai_takes_the_time_it_takes(hass, effect_guards, monkeypatch):  # noqa: F811
    """A provider's own waits are real ones, and the time a turn that still waits gets (GAP_SECONDS) isn't the AI's: a
    slow answer comes, after a tool that got some of it too. A provider that times out is its own failure, not a turn
    that wasn't finished."""
    monkeypatch.setattr(sandbox_module, "GAP_SECONDS", 1)
    home = rooms()
    home |= {"at": "2026-03-01T06:00:00+00:00", "exposure": {**home["exposure"], "script.night": True}, "scripts": {
        "night": {"alias": "Night", "sequence": [{"delay": 0.1}]}}}
    began = time.monotonic()
    slow, _, _ = await talk([("take your time to think",), ("take your time, night script please",)], home=home,
                            until=home["at"])
    assert [t.says for t in slow] == ["The AI's answer.", "Done."] and time.monotonic() - began >= 3
    with pytest.raises(TimeoutError, match="The provider's own"):
        await talk([("time out",)], voice=None)
    assert effect_guards == []


@pytest.mark.asyncio
async def test_what_the_voice_assistant_hears_by_is_nowhere_in_the_home(hass, effect_guards):  # noqa: F811
    """The speech engine that hears the words has no state, registry entry or device: never a change, in the home, or
    there for Assist."""
    from homeassistant.components import stt
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from custom_components.assist_improver.standin import EAR
    sandbox = await Sandbox.start("UTC", rooms())

    async def after(h):
        await h.data[AGENTS].async_add_entities([ai := Listening()])
        changed = []
        h.bus.async_listen("state_changed", lambda e: changed.append(e.data["entity_id"]))
        was = home_now(h)
        await run_turn(h, "tell me a joke", "said", {"id": "turn", "user_id": None, "parent_id": None}, "en",
                       ai.entity_id, voice=VOICE)
        await h.async_block_till_done()
        assert stt.async_get_speech_to_text_entity(h, EAR) is not None
        return ({e for e in home_now(h)} ^ {*was}, h.states.async_entity_ids("stt"), changed,
                {e.entity_id for e in er.async_get(h).entities.values()}, {d.name for d in dr.async_get(h).devices})
    try:
        await sandbox.run(seed)
        moved, engines, changed, registered, devices = await sandbox.run(after)
    finally:
        await sandbox.stop()
    assert moved == set() and engines == [] and devices == {"Speaker", "Sun"} and EAR not in {*changed, *registered}
    assert effect_guards == []


@pytest.mark.asyncio
async def test_a_run_that_ends_in_an_error_says_why(hass, effect_guards, monkeypatch):  # noqa: F811
    """A run its AI broke is the machinery's fault, with its reason."""
    async def broken(self, user_input, chat_log):
        raise ValueError("The provider's integration broke")
    monkeypatch.setattr(Listening, "_async_handle_message", broken)
    with pytest.raises(HomeAssistantError, match="The provider's integration broke"):
        await talk([("tell me a joke",)])


@pytest.mark.asyncio
async def test_what_a_home_taught_home_assistants_commands_works_in_the_sandbox_beside_what_it_got_wrong(
        hass, effect_guards):  # noqa: F811
    """Its custom sentence files, and the sentences and intents of its configuration.yaml. A file that holds no
    sentences is left out, as at home. One that stops all its commands there does here too: words no automation listens
    for get what Home Assistant says of it, and never reach the AI."""
    helpers = {"conversation": {"yaml": {"conversation": {"intents": {"HassTurnOn": ["ignite [the] {name}"],
                                                                      "Quiet": ["hush now"]}}}},
               "intent_script": {"yaml": {"intent_script": {"Quiet": {"speech": {"text": "Hushed."}, "action": [
                   {"action": "light.turn_off", "target": {"entity_id": HALL}}]}}}}}
    setup = {"helpers": helpers, "sentences": {
        "en/deep/kill.yaml": "language: en\nintents:\n  HassTurnOff:\n    data:\n      - sentences: ['kill {name}']\n",
        "en/list.yaml": "- not\n- sentences\n"}}
    found, asked, sandbox = await talk([("kill desk lamp",), ("ignite the hall lamp",), ("hush now",)], setup=setup)
    assert [t.lamps for t in found] == [("off", "off"), ("off", "on"), ("off", "off")] and asked == []
    assert found[2].says == "Hushed."
    for file, heard_in, why in (("intents: [\n  - {", "en", "custom_sentences/en/broken.yaml"),  # No YAML.
                                ("language: en\nintents:\n", "*", "NoneType")):  # No intents.
        broken = {"setup": {"sentences": {"en/broken.yaml": file}}, "voice": {
            **VOICE, "conversation_language": heard_in}}
        [night], _, _ = await talk([("good night",)], **broken)
        assert night.by == "sentence_trigger"
        [failed], asked, _ = await talk([("turn on the hall lamp",)], **broken)
        assert failed.by == conversation.HOME_ASSISTANT_AGENT and why in failed.turn["content"][-1]["content"]
        assert failed.lamps == ("on", "off") and asked == []
    assert effect_guards == []


PRESS = {"id": "press", "alias": "Press", "actions": [
    {"action": "switch.turn_off", "target": {"entity_id": TARGET}},
    {"action": "switch.turn_on", "target": {"entity_id": TARGET}}, {"set_conversation_response": "Pressed."}],
    "triggers": [{"trigger": "conversation", "command": ["toggle the fixture relay", "again off then on"]}]}


@pytest.mark.asyncio
async def test_a_sentences_automation_a_change_adds_answers_in_the_ais_place(
        hass, monkeypatch, effect_guards):  # noqa: F811
    """Said to the voice assistant that heard them, the words go to the new automation, whatever its AI would do: the
    test with the change says them with no model call, and its goals are met by what the automation did."""
    record = heard(recording())
    _, client, runtime = await setup(hass, monkeypatch, record)
    client.blocks = before(record)
    test = await run(hass, runtime, hypothesis={"title": "Press by a sentence", "changes": [
        {"kind": "automation", "id": "press", "config": PRESS}]})
    assert not client.blocks and test["validated"] and effect_guards == []
    with_change = runtime.replays.items[test["after"]["plan"]]
    assert with_change["said"] == [1, 4] and [r["assistant"] for r in test["after"]["replies"]] == ["Pressed."] * 2
    for step in with_change["steps"]:
        assert step["output"][-1]["agent_id"] == "sentence_trigger" and step["external_calls"] == []
        assert [(m["old"], m["new"]) for m in moves(step["changes"])] == [("on", "off"), ("off", "on")]
        assert {(c["by"], c.get("reading")) for c in step["changes"]} == {("assistant", None)}
    # One that answers an hour later, when the next turn has come, can't be tested, and it's said at once.
    monkeypatch.setattr(sandbox_module, "GAP_SECONDS", 0.2)
    late = {**PRESS, "actions": [*PRESS["actions"][:2], {"delay": {"hours": 1}}, PRESS["actions"][2]]}
    with pytest.raises(simulate.Untestable, match="The assistant didn't finish this turn") as raised:
        await run(hass, runtime, hypothesis={"title": "Press late", "changes": [
            {"kind": "automation", "id": "press", "config": late}]})
    assert not raised.value.conversation


def said_at(record, turn, words):
    """The recording with these words said at a turn in place of its own."""
    was = record["turns"][turn - 1]["user"]["content"]
    for message in [*record["chat_log"]["content"], *(m for t in record["turns"] for m in (
            t["user"], *(m for p in t["preparations"] for m in p["content"])))]:
        if message.get("content") == was:
            message["content"] = words


WORKSHOP = {"title": "Call it the workshop relay", "changes": [
    {"kind": "registry", "entity_id": TARGET, "aliases": ["Workshop relay"]}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("prefer_local, asks, by_ai", [(True, "", False), (False, "", True), (True, "?", True)])
async def test_an_alias_lets_home_assistant_answer_where_it_tries_first_unless_the_ai_just_asked(
        hass, monkeypatch, effect_guards, prefer_local, asks, by_ai):  # noqa: F811
    """A test branches at turn 3, whose words name the relay by the alias the change gives it, as turn 4's do: Home
    Assistant's own commands answer where the voice assistant tries those first, and the AI where it doesn't, and where
    its last reply asked something: the baseline's (carry), then its own."""
    record = heard(recording(), prefer_local_intents=prefer_local)
    said_at(record, 3, "Turn off the workshop relay")
    said_at(record, 4, "Turn on the workshop relay")
    _, client, runtime = await setup(hass, monkeypatch, record)
    went, off = before(record), [[{"type": "tool_use", "id": "off", "name": "intent__HassTurnOff", "input": {
        "name": "Workshop relay", "domain": ["switch"]}}], [{"type": "text", "text": f"Off.{asks}"}]]
    went[2] = [{"type": "text", "text": f"Generated response 2.{asks}"}]
    client.blocks = went + (off + before(record)[-2:]) * by_ai
    test = await run(hass, runtime, LATE, WORKSHOP)
    after = runtime.replays.items[test["after"]["plan"]]
    assert after["plan"]["branch"] == 3 and not client.blocks and effect_guards == []
    assert [s["output"][-1]["agent_id"] for s in after["steps"][2:]] == [
        "conversation.fixture" if by_ai else conversation.HOME_ASSISTANT_AGENT] * 2
    assert test["after"]["goals"]["3:2"] == "met"


@pytest.mark.asyncio
@pytest.mark.parametrize("answered, running, branch", [(1, False, 1), (2, False, 2), (2, True, 1)])
async def test_a_test_starts_no_later_than_the_first_turn_home_assistant_answered(
        hass, monkeypatch, effect_guards, answered, running, branch):  # noqa: F811
    """Today the voice assistant tries Home Assistant's own commands first, so one answers a turn before the branch (3),
    as the AI did in the conversation. What "it" is to those isn't in the history a branch is given: the test starts at
    that turn, or before it where an automation was running as it began. The turns before it are the baseline's: the AI
    isn't asked for them again."""
    record = heard(recording())
    said_at(record, answered, "Turn off the fixture relay")  # At turn 2, off already.
    record["turns"][answered - 1]["source"]["states"]["automation.a"] = {
        "entity_id": "automation.a", "state": "on", "attributes": {"current": int(running)}}
    _, client, runtime = await setup(hass, monkeypatch, record)
    setup_now = replay.setup_now

    async def today(hass):
        found = await setup_now(hass)
        return {**found, "voices": {"voice": {**found["voices"]["voice"], "prefer_local_intents": True}}}
    monkeypatch.setattr(replay, "setup_now", today)
    says = {turn: [] if turn == answered else blocks for turn, blocks in zip((1, 2, 3, 4), (
        before(record)[:2], before(record)[2:3], before(record)[3:5], before(record)[5:]))}
    client.blocks = [b for start in (1, branch) for turn in says if turn >= start for b in says[turn]]
    test = await run(hass, runtime, LATE, WORKSHOP)
    without, with_change = (runtime.replays.items[test[k]["plan"]] for k in ("before", "after"))
    step = without["steps"][answered - 1]
    assert step["matched"] and step["output"][-1]["agent_id"] == conversation.HOME_ASSISTANT_AGENT
    assert with_change["plan"]["branch"] == branch and not client.blocks and effect_guards == []


@pytest.mark.asyncio
async def test_a_worker_says_each_turn_where_the_recording_says_it_was_said(
        hass, provider_process, monkeypatch):  # noqa: F811
    """Through the replay worker's process: the AI's turn; one a sentence's automation of the home answers, which knows
    the device and the satellite that heard it; one no voice assistant heard, which goes to its AI, in the language it
    was asked in, whatever an automation listens for; and one the home taught Home Assistant's own commands in a file.
    The voice assistant is gone since: it answers as it was recorded."""
    record = heard(recording(), prefer_local_intents=True)
    for turn in record["turns"]:
        turn["heard_by"]["satellite_id"] = SATELLITE
        turn["prepared"]["extra_system_prompt"] = "The speaker asked first."
    del record["turns"][2]["pipeline"], record["turns"][2]["heard_by"]
    record["turns"][2]["prepared"]["context"].update(language="de", device_id=None)  # An action's.
    agent, client = await bind_agent(hass, record, {**PROFILE, "prompt": "Asked in {{ llm_context.language }}."})
    at_home(monkeypatch, record, automations=[{
        "id": "said", "alias": "Said", "triggers": [{"trigger": "conversation", "command": [
            "use the press script", "turn it back on"]}],
        "actions": [{"set_conversation_response": "{{ trigger.device_id }}, {{ trigger.satellite_id }}"}]}])
    client.blocks = [[{"type": "text", "text": "Hello."}], [{"type": "text", "text": "It's on."}]]
    turns = recording_turns(record)
    today = {**await replay.today(hass, agent.entity_id), "voices": {}, "sentences": {"en/press.yaml": (
        "language: en\nintents:\n  HassTurnOff:\n    data:\n      - sentences: [again off then on]\n"
        "        slots: {name: Fixture relay}\n")}}
    at = replay.SandboxHome(hass, record, turns[0], "fixture-voice", today)
    try:
        ai = await at.load_assistant()
        found = [await at.turn(turn, ai, at.id) for turn in turns]
    finally:
        await at.stop()
    assert [(t["content"][-1]["agent_id"], t["content"][-1]["content"]) for t in found] == [
        (ai, "Hello."), ("sentence_trigger", f"fixture-phone, {SATELLITE}"), (ai, "It's on."),
        (conversation.HOME_ASSISTANT_AGENT, "Turned off the switch")]
    assert [["The speaker asked first." in told, f"Asked in {language}." in told] for language, told in zip(
        ("en", "de"), (json.dumps(r["system"]) for r in client.requests), strict=True)] == [[True, True]] * 2


def test_a_kept_baseline_is_made_again_when_what_home_assistant_answers_by_changes():
    """The setup a plan names (DETAILS P6.7.1) has the home's voice assistants, its custom sentences, and the sentences
    and intents of its configuration.yaml."""
    today = recorded_today(heard(recording()))
    plan = simulate.setup_digest(today)
    changed = [{"voices": {"voice": {**today["voices"]["voice"], "prefer_local_intents": True}}},
               {"voices": {}}, {"sentences": {"en/kill.yaml": "language: en"}},
               {"helpers": {"conversation": {"yaml": {"conversation": {"intents": {"Quiet": ["hush now"]}}}}}}]
    assert len({plan, *(simulate.setup_digest({**deepcopy(today), **c}) for c in changed)}) == 5
