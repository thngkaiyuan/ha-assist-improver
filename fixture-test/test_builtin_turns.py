"""What a turn keeps whoever answers it (DETAILS P8.2.3, P8.2.4, P8.2.10), its voice assistant Home Assistant's own: a
command the built-in agent handles, a script it runs, a sentence an automation listens for, and an AI's turn between
them. Everything is Home Assistant's (its pipeline, its agent, its sentence trigger, its lights' actions); only the AI
behind the assistant and the lamps themselves are stood in."""

import asyncio
from dataclasses import replace
import json
from pathlib import Path

import pytest
from homeassistant.components import assist_pipeline
from homeassistant.components.assist_pipeline.pipeline import KEY_ASSIST_PIPELINE
from homeassistant.components.intent import TimerEventType, async_register_timer_handler
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Context, callback
from homeassistant.helpers import device_registry as dr

from test_touchpoints import _gone
from voice_home import home, log, without_ai  # noqa: F401 - home and without_ai are fixtures.
from custom_components.assist_improver import recorder, replay, touchpoints, triage
from custom_components.assist_improver.cases import failed_calls, transcript
from custom_components.assist_improver.digest import requests_of
from custom_components.assist_improver.exploration import SessionView
from custom_components.assist_improver.hypotheses import ReadAssistantInstructions, Sessions
from custom_components.assist_improver.hypotheses.goals import capabilities, scenario
from custom_components.assist_improver.hypotheses.prompts import GENERATOR_INSTRUCTIONS, REVIEWER_INSTRUCTIONS


def requests(turn):
    """The contexts a turn's calls were made under, in order: its requests, as every reader tells them."""
    found = list(dict.fromkeys(a["context"]["id"] for a in turn["actions"]))
    assert requests_of(turn) == dict.fromkeys(found, turn["source"]["at"])
    return found


def turning(on, lamp):
    """The calls Home Assistant's own command makes to turn a lamp on or off."""
    return [(f"homeassistant.turn_{on}", lamp, None), (f"light.turn_{on}", lamp, 0)]


@pytest.mark.asyncio
async def test_a_built_in_command_keeps_what_heard_it_its_request_and_its_calls(home):
    """Said to a speaker, a turn keeps its device, satellite and language, and the calls made for it (on its own
    room's lamp), under the request that asked; the next, said to another, its own. No AI was given anything."""
    asked = [await home.said("turn on the lights", at=room) for room in ("Study", "Hall")]
    turns = await home.turns()
    assert [t["heard_by"] for t in turns] == [home.heard_by("Study"), home.heard_by("Hall")]
    assert [log(t)[-1][:2] for t in turns] == [("light.turn_on", f"light.{lamp}_lamp") for lamp in ("desk", "hall")]
    assert [requests(t) for t in turns] == [[c.id] for c in asked]
    assert not any("prepared" in t for t in turns)


@pytest.mark.asyncio
async def test_a_turn_after_one_cut_off_keeps_what_heard_it_itself(home):
    """A speaker woken again drops the command it was on, whose run never says it was answered: the next turn, said to
    another, is that one's."""
    begun, answers = asyncio.Event(), asyncio.Event()

    async def slow():
        begun.set()
        await answers.wait()
    await home.said("turn on the hall lamp", at="Study")
    home.lamps["Desk lamp"].before = slow
    cut_off = asyncio.create_task(home.said("turn on the desk lamp", at="Study"))
    await asyncio.wait_for(begun.wait(), 10)
    cut_off.cancel()
    await asyncio.gather(cut_off, return_exceptions=True)
    await home.said("turn off the hall lamp", at="Hall")
    answers.set()  # The lamp itself was never told to stop.
    turns = await home.turns()
    assert [t["heard_by"] for t in turns] == [home.heard_by(at) for at in ("Study", "Study", "Hall")]
    assert log(turns[-1]) == turning("off", "light.hall_lamp")


@pytest.mark.asyncio
async def test_a_command_home_assistant_couldnt_carry_out_is_a_failed_step(without_ai):
    """As an AI's failed call is, in the words Home Assistant answered with."""
    without_ai.jam("Hall lamp")
    await without_ai.said("turn on the hall lamp", at="Study")
    record = await without_ai.over()
    assert failed_calls(record) == 1 and transcript(record) == [{
        "you": "turn on the hall lamp", "assist": "An unexpected error occurred",
        "failed": [{"step": "Turn on · Hall lamp", "error": "An unexpected error occurred"}]}]


@pytest.mark.asyncio
async def test_a_command_from_the_app_says_no_device_heard_it(home):
    """The app names no device: kept as none, which isn't the same as not known (an action's turn, below)."""
    asked = await home.said("turn off the desk lamp")
    turn, = await home.turns()
    assert turn["heard_by"] == home.heard_by() == {"device_id": None, "satellite_id": None, "language": "en"}
    assert log(turn) == turning("off", "light.desk_lamp")
    assert turn["actions"][0]["context"] == {"id": asked.id, "parent_id": None, "user_id": "alex"}


@pytest.mark.asyncio
async def test_a_turn_that_called_nothing_keeps_no_request(home):
    await home.said("what time is it")
    turn, = await home.turns()
    assert turn["actions"] == [] and turn["heard_by"] == home.heard_by()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["pipeline_debug", "pipeline_events"])
async def test_each_turn_keeps_the_voice_assistant_it_ran_through(home, monkeypatch, changed):
    """A conversation picked up through another voice assistant keeps each turn's own, whole. With Home Assistant's log
    of its runs changed, a turn keeps none, it's reported, and all else is kept."""
    runs, first = home.hass.data[KEY_ASSIST_PIPELINE], assist_pipeline.async_get_pipeline(home.hass)
    second = await runs.pipeline_store.async_create_item(
        {**{k: v for k, v in first.to_json().items() if k != "id"}, "name": "Second"})
    await home.said("turn on the desk lamp")
    await home.said("turn off the desk lamp", pipeline_id=second.id)
    turns = await home.turns()
    assert [t["pipeline"] for t in turns] == [first.to_json(), second.to_json()]
    _gone(monkeypatch, changed)
    await home.said("turn on the hall lamp")
    turn = (await home.turns())[-1]
    assert "heard_by" not in turn and "pipeline" not in turn and log(turn) == turning("on", "light.hall_lamp")
    assert set(home.hass.data[touchpoints.BROKEN]) == {changed}


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["conversation_id", "device_id", "satellite_id", "language"])
async def test_a_key_home_assistant_renamed_in_its_log_of_runs_is_reported_as_its_read(home, monkeypatch, key):
    """The check of the touchpoints can't tell: the first turn that needs the key reports it, and keeps all else."""
    logged = assist_pipeline.PipelineRun.process_event
    monkeypatch.setattr(assist_pipeline.PipelineRun, "process_event", lambda run, event: logged(run, replace(
        event, data={f"new_{k}" if k == key else k: v for k, v in (event.data or {}).items()})))
    await home.said("turn on the hall lamp", at="Study")
    turn, = await home.turns()
    assert "heard_by" not in turn and "pipeline" not in turn and log(turn) == turning("on", "light.hall_lamp")
    assert home.hass.data[touchpoints.BROKEN] == {"pipeline_debug": "reading it failed with KeyError"}


@pytest.mark.asyncio
async def test_an_actions_turn_keeps_its_request_and_that_no_voice_assistant_heard_it(home, monkeypatch):
    """Words an automation sends Assist (a chat bot's message, an event) run under the automation's own context, whose
    parent is the event's: the calls made for them are kept, though their request has a parent, and nothing is said to
    have heard them."""
    await home.has("automation", [{"id": "bot", "alias": "Chat bot", "triggers": [
        {"trigger": "event", "event_type": "message"}], "actions": [
            {"action": "conversation.process", "data": {"text": "turn on the desk lamp", "conversation_id": "bot"}}]}])
    message, looked, heard = Context(), [], recorder._heard
    monkeypatch.setattr(recorder, "_heard", lambda hass, conversation: looked.append(conversation) or heard(
        hass, conversation))
    home.hass.bus.async_fire("message", {}, context=message)
    turn, = await home.turns("bot")
    assert log(turn) == turning("on", "light.desk_lamp") and "heard_by" not in turn and "pipeline" not in turn
    assert looked == ["bot"]  # Once, as its words came.
    assert {a["context"]["parent_id"] for a in turn["actions"]} == {message.id} and len(requests(turn)) == 1


@pytest.mark.asyncio
async def test_a_script_a_built_in_command_runs_is_kept_step_by_step(home):
    await home.has("script", {"story": {"alias": "Story time", "sequence": [
        {"action": "light.turn_on", "target": {"entity_id": "light.hall_lamp"}},
        {"action": "light.turn_off", "target": {"entity_id": "light.desk_lamp"}}]}})
    asked = await home.said("run story time")
    turn, = await home.turns()
    assert log(turn) == [("homeassistant.turn_on", "script.story", None), ("script.turn_on", "script.story", 0),
                         ("light.turn_on", "light.hall_lamp", 1), ("light.turn_off", "light.desk_lamp", 1)]
    assert requests(turn) == [asked.id]


def night(**more):
    return {"id": more["alias"], "triggers": [{"trigger": "conversation", "command": ["good night"]}], **more}


@pytest.mark.asyncio
async def test_a_sentence_automations_steps_are_its_turns_the_one_after_a_delay_too(home):
    """An automation a sentence sets off runs under a context of its own, which is the turn's request: the step it
    takes after its delay is that turn's too."""
    await home.has("automation", [night(alias="Night", actions=[
        {"action": "light.turn_off", "target": {"entity_id": "light.desk_lamp"}},
        {"set_conversation_response": "Good night"}, {"delay": {"milliseconds": 20}},
        {"action": "light.turn_off", "target": {"entity_id": "light.hall_lamp"}}])])
    asked = await home.said("good night", at="Study")
    turn, = await home.turns()
    assert log(turn) == [("light.turn_off", "light.desk_lamp", None), ("light.turn_off", "light.hall_lamp", None)]
    assert len(requests(turn)) == 1 and requests(turn) != [asked.id]
    assert turn["actions"][0]["context"]["parent_id"] is None and turn["heard_by"] == home.heard_by("Study")


@pytest.mark.asyncio
async def test_two_automations_on_one_sentence_are_both_the_turns(home):
    """Each runs under its own context, and both are the turn's, whichever finishes first."""
    await home.has("automation", [night(alias=f"Night {lamp}", actions=[
        {"action": "light.turn_off", "target": {"entity_id": f"light.{lamp}_lamp"}}, {"delay": {"milliseconds": 20}},
        {"action": "light.turn_on", "target": {"entity_id": f"light.{lamp}_lamp"}}]) for lamp in ("desk", "hall")])
    await home.said("good night")
    turn, = await home.turns()
    assert len(requests(turn)) == 2
    each = [[(a["action"], *a["data"]["entity_id"]) for a in turn["actions"] if a["context"]["id"] == request]
            for request in requests(turn)]
    assert sorted(each) == [[("light.turn_off", f"light.{lamp}_lamp"), ("light.turn_on", f"light.{lamp}_lamp")]
                            for lamp in ("desk", "hall")]


@pytest.mark.asyncio
async def test_a_built_in_command_that_fails_marks_the_call_that_failed(home):
    """A lamp that doesn't answer: Home Assistant says only that something went wrong, and the call that failed keeps
    its own error, as an AI's does. What worked is left as it was: the turn before, and a command said at once with
    one that failed (which Home Assistant takes where it's the whole assistant, with no AI behind it), one it refused
    before calling anything too (a timer, where nothing can ring)."""
    home.jam("Porch lamp")
    await assist_pipeline.async_update_pipeline(home.hass, assist_pipeline.async_get_pipeline(home.hass),
                                                conversation_engine="conversation.home_assistant")
    for words in ("turn on the desk lamp", "turn on the porch lamp",
                  "turn off the desk lamp and turn on the porch lamp",
                  "turn on the desk lamp and set a timer for 5 minutes"):
        await home.said(words)
    turns, wrong = await home.turns(), ("The lamp didn't answer", "HomeAssistantError")
    assert [[(a["action"], a.get("error"), a.get("error_type")) for a in t["actions"]] for t in turns] == [
        [("homeassistant.turn_on", None, None), ("light.turn_on", None, None)],
        [("homeassistant.turn_on", None, None), ("light.turn_on", *wrong)],
        [("homeassistant.turn_off", None, None), ("light.turn_off", None, None),
         ("homeassistant.turn_on", None, None), ("light.turn_on", *wrong)],
        [("homeassistant.turn_on", None, None), ("light.turn_on", None, None)]]
    session = home.recorder.sessions[home.recorder.keys[home.conversation_id]]
    said = [e["data"]["content"] for e in session["events"] if e["type"] == "content_added"]
    assert [c["result"]["data"]["response_type"] for c in said if c["role"] == "tool_result"][-2:] == [
        "action_done", "error"]


@pytest.mark.asyncio
async def test_a_mixed_conversation_keeps_every_turn_the_same_way(home):
    """A built-in command, the AI's turn, then a built-in command again: each keeps what heard it, its own request and
    its own calls; the AI's, what it was given too, which says the same request and device, and what the request told it
    besides."""
    asked = [await home.said("turn on the desk lamp", at="Study")]
    home.ai.calls = [("intent__HassTurnOn", {"name": "Hall lamp"}), ("intent__HassTurnOff", {"name": "Desk lamp"})]
    asked.append(await home.said("I'm off to the hall", at="Study", told="The speaker asked where they're off to."))
    asked.append(await home.said("turn off the hall lamp", at="Hall"))
    turns = await home.turns()
    assert [log(t) for t in turns] == [
        turning("on", "light.desk_lamp"),
        [*turning("on", "light.hall_lamp"), ("homeassistant.turn_off", "light.desk_lamp", None),
         ("light.turn_off", "light.desk_lamp", 2)],
        turning("off", "light.hall_lamp")]
    assert [requests(t) for t in turns] == [[c.id] for c in asked]
    assert [t["heard_by"] for t in turns] == [home.heard_by(at) for at in ("Study", "Study", "Hall")]
    assert ["prepared" in t for t in turns] == [False, True, False]
    given = turns[1]["prepared"]["context"]
    assert (given["context"]["id"], given["device_id"]) == (asked[1].id, home.speakers["Study"])
    assert turns[1]["prepared"]["extra_system_prompt"] == "The speaker asked where they're off to."


@pytest.mark.asyncio
async def test_a_call_an_earlier_turn_set_off_is_that_turns_though_it_lands_during_the_next(home):
    """A script's second step waits until the next turn's own command is under way: it's the first turn's, and the
    next turn keeps only its own."""
    going, landed = asyncio.Event(), asyncio.Event()

    async def wait(call):
        await going.wait()

    async def meanwhile():
        going.set()
        await landed.wait()

    async def lands():
        if going.is_set():
            landed.set()
    home.hass.services.async_register("fixture", "wait", wait)
    home.lamps["Desk lamp"].before, home.lamps["Hall lamp"].before = meanwhile, lands
    await home.has("script", {"story": {"alias": "Story time", "sequence": [
        {"action": "light.turn_on", "target": {"entity_id": "light.hall_lamp"}}, {"action": "fixture.wait"},
        {"action": "light.turn_off", "target": {"entity_id": "light.hall_lamp"}}]}})
    asked = [await home.said("run story time"), await asyncio.wait_for(home.said("turn on the desk lamp"), 10)]
    story, desk = await home.turns()
    assert [a for a, *_ in log(story)][2:] == ["light.turn_on", "fixture.wait", "light.turn_off"]
    assert log(desk) == turning("on", "light.desk_lamp")
    assert [requests(t) for t in (story, desk)] == [[c.id] for c in asked]
    assert story["actions"][-1]["at"] > desk["actions"][-1]["at"]  # It did land during the next turn.


@pytest.mark.asyncio
async def test_conversations_at_the_same_time_keep_their_own(home):
    """Two rooms ask at once, each lamp waiting for the other's: each conversation keeps its own device and calls."""
    both = asyncio.Barrier(2)
    home.lamps["Desk lamp"].before = home.lamps["Hall lamp"].before = both.wait
    asked = await asyncio.wait_for(asyncio.gather(*(home.said("turn on the lights", at=room, conversation_id=room)
                                                    for room in ("Study", "Hall"))), 10)
    for room, lamp, context in zip(("Study", "Hall"), ("desk", "hall"), asked):
        turn, = await home.turns(room)
        assert turn["heard_by"] == home.heard_by(room) and requests(turn) == [context.id]
        assert log(turn)[-1][:2] == ("light.turn_on", f"light.{lamp}_lamp")


@pytest.mark.asyncio
async def test_a_call_of_the_homes_own_is_never_taken_for_a_turns(home):
    """What the home does by itself, under contexts of its own, isn't what a turn asked for: a call a lamp makes
    while it's turned on, one made when a timer the turn set runs out, during a later turn or after it, and an
    automation's that runs as the AI wakes to answer."""
    hass, rang = home.hass, asyncio.Event()

    async def noted(call):
        pass
    hass.services.async_register("fixture", "note", noted)

    async def notes():
        await hass.services.async_call("fixture", "note", {}, blocking=True, context=Context())

    @callback
    def timer(event, info):
        if event == TimerEventType.FINISHED:
            hass.async_create_task(hass.services.async_call("fixture", "note", {}, context=Context()))
            rang.set()
    async_register_timer_handler(hass, home.speakers["Study"], timer)
    heard = []
    hass.bus.async_listen(EVENT_CALL_SERVICE, callback(
        lambda event: heard.append(event) if event.data["service"] == "note" else None))
    home.lamps["Desk lamp"].before = notes
    await home.has("automation", [{"alias": "Thinking", "triggers": [
        {"trigger": "state", "entity_id": home.ai.entity_id}], "actions": [{"action": "fixture.note"}]}])
    for words in ("set a timer for 1 second", "turn on the desk lamp", "tell me a joke"):
        await home.said(words, at="Study")
    await asyncio.wait_for(rang.wait(), 10)
    timed, lit, told = await home.turns()
    assert len(heard) == 3 and log(lit) == turning("on", "light.desk_lamp")
    assert [timed["actions"], told["actions"]] == [[], []]


@pytest.mark.asyncio
async def test_todays_setup_has_what_the_home_taught_home_assistants_own_commands(home):
    """Every custom sentence file it can read, as it is, and the sentences and intents of configuration.yaml."""
    folder, quiet = Path(home.hass.config.config_dir), {"Quiet": {"speech": {"text": "Hushed."}}}
    (folder / "custom_sentences" / "en").mkdir(parents=True)
    (folder / "custom_sentences" / "en" / "odd.yaml").write_bytes(b"intents: [\xff")
    (folder / "custom_sentences" / "en" / "gone.yaml").symlink_to(folder / "moved.yaml")
    (folder / "configuration.yaml").write_text(
        "conversation:\n  intents:\n    Quiet: [hush now]\n"
        "intent_script:\n  Quiet:\n    speech:\n      text: Hushed.\n")
    await home.has("intent_script", quiet)
    found = await replay.setup_now(home.hass)
    assert found["sentences"] == {"en/odd.yaml": "intents: [\ufffd"}
    assert [found["helpers"][k]["yaml"] for k in ("conversation", "intent_script")] == [
        {"conversation": {"intents": {"Quiet": ["hush now"]}}}, {"intent_script": quiet}]


@pytest.mark.asyncio
async def test_a_part_of_configuration_yaml_home_assistant_would_refuse_now_has_nothing_in_it(home):
    """Broken since Home Assistant last started, which goes on with what it read then: each part a sandbox sets up, by
    its integration's own schema, and the others stand."""
    await home.has("intent_script", {})
    await home.has("input_boolean", {"guests": None})
    good = {"conversation": {"intents": {"Quiet": ["hush now"]}}, "input_boolean": {"guests": {"name": "Guests"}},
            "intent_script": {"Quiet": {"speech": {"text": "Hushed."}}}}
    broken = {"conversation": {"intents": 5}, "input_boolean": {"guests": "yes"}, "intent_script": {"Quiet": 5}}
    for parts in (good, *(good | {k: v} for k, v in broken.items()), broken):
        (Path(home.hass.config.config_dir) / "configuration.yaml").write_text(json.dumps(parts))
        helpers = (await replay.setup_now(home.hass))["helpers"]
        assert {k: helpers[k]["yaml"] for k in good} == {
            k: {k: v if parts[k] is good[k] else {}} for k, v in good.items()}


@pytest.mark.asyncio
async def test_todays_setup_has_who_answers_each_voice_assistant_and_in_what_language(home):
    """One that hears any language does so in its speech's, by Home Assistant's own rule: with none set for hearing, the
    one it speaks, else the voice assistant's."""
    ours = assist_pipeline.async_get_pipeline(home.hass)
    for hears, speaks, language in (("nl-BE", "de", "nl-BE"), (None, "de", "de"), (None, None, "en")):
        await assist_pipeline.async_update_pipeline(home.hass, ours, conversation_language="*", stt_language=hears,
                                                    tts_language=speaks)
        assert (await replay.setup_now(home.hass))["voices"] == {ours.id: {
            "conversation_engine": home.ai.entity_id, "language": "en", "conversation_language": "*",
            "stt_language": language, "prefer_local_intents": True}}


@pytest.mark.asyncio
async def test_each_role_reads_who_answered_each_turn_and_what_failed_at_home_in_it(home):
    """The quick check, the analyzer and the proposer: Home Assistant's own commands, an automation's sentence or the
    AI, the only one that had instructions to read. A call Home Assistant's own commands made is no provider's. The
    automation and a script the AI ran called a dead lamp, which neither answer says."""
    home.jam("Porch lamp")
    porch = {"action": "light.turn_on", "target": {"entity_id": "light.porch_lamp"}, "continue_on_error": True}
    await home.has("script", {"story": {"alias": "Story time", "sequence": [porch]}})
    await home.has("automation", [{"alias": "Night", "triggers": [{"trigger": "conversation", "command": "good night"}],
                                   "actions": [porch, {"set_conversation_response": "Sleep well."}]}])
    home.ai.calls = [("script__story", {})]
    for words in ("turn on the desk lamp", "good night", "make it cosy"):
        await home.said(words, at="Study")
    view = SessionView(recording := await home.over())
    quick = triage.payload(view)["turns"]
    who = ["Home Assistant itself, not the AI", "an automation's sentence trigger, not the AI", "the AI"]
    failed = [{"action": "light.turn_on", "data": {"entity_id": ["light.porch_lamp"]},
               "error": "The lamp didn't answer"}]
    for read in (quick, view.conversation(), view.read_turns([1, 2, 3])["turns"],
                 scenario({"recording_id": "kept", "goals": []}, view)["turns"]):
        assert [(t["answered_by"], t.get("failed_at_home")) for t in read] == list(zip(who, (None, failed, failed)))
    assert ["assist_instructions" in t for t in quick] == [False, False, True]
    assert "provider_hosted" not in json.dumps(view.digest) and "hosted_tools_called" not in view.assistant_setup()
    for message in recording["chat_log"]["content"]:  # Had the provider run the AI's call.
        for call in message.get("tool_calls") or []:
            call["external"] = True
    assert SessionView(recording).assistant_setup()["hosted_tools_called"] == ["script__story"]


@pytest.mark.asyncio
async def test_each_role_reads_what_heard_each_request_and_the_room_its_in_or_that_its_in_none(home):
    """The quick check, the analyzer and the proposer, the overview and a turn in full. The room is the one Home
    Assistant goes by: a satellite's own before its device's."""
    dr.async_get(home.hass).async_update_device(home.speakers["Hall"], area_id=None)
    for at in ("Study", "Hall"):
        await home.said("what time is it", at=at)
    view = SessionView(recording := await home.over())
    for read in (triage.payload(view)["turns"], view.overview()["conversation"], view.read_turns([1, 2])["turns"],
                 scenario({"recording_id": "kept", "goals": []}, view)["turns"]):
        assert [t["heard_by"] for t in read] == ["Study speaker, in Study", "Hall speaker, in no room"]
    recording["turns"][0]["source"]["entities"]["assist_satellite.study"] = {"area_id": "porch"}
    recording["turns"][1]["heard_by"] = {"device_id": None, "satellite_id": None, "language": "en"}  # The app's.
    assert [t.get("heard_by") for t in SessionView(recording).conversation()] == ["Study speaker, in Porch", None]


@pytest.mark.asyncio
async def test_the_roles_are_pointed_to_what_fixes_a_request_home_assistant_answered(home):
    """No assistant's instructions or household line reaches it: its names, areas and exposure do, and the room of what
    heard it. What its voice assistant is set to hear shows a language no name fixes in a spoken request. A lamp Assist
    can't see is first one to expose."""
    async_expose_entity(home.hass, "conversation", "light.porch_lamp", False)
    await home.said("turn on the desk lamp", at="Study")
    view = SessionView(record := await home.over())
    sessions = Sessions([{"recording_id": record["id"], "extra_turns": [], "goals": []}], [view])
    assert ReadAssistantInstructions(sessions).run(session=record["id"]) == {
        "note": f"Session {record['id']} shows no assistant's instructions: no AI answered it, or its recording doesn't "
                "say which.", "as_recorded": {"pipeline": record["turns"][0]["pipeline"]}}
    for told in ("A request that names no room is taken to be in the room of the device that heard it",
                 "No name or sentence fixes a spoken request in a language its voice assistant isn't set to hear"):
        assert told in GENERATOR_INSTRUCTIONS and told in REVIEWER_INSTRUCTIONS
    assert capabilities(view, "light.porch_lamp", {"light.porch_lamp": {"exposed": False}})["assist_can"] == (
        "nothing: it isn't exposed (expose it, or have a script control it)")
    order = GENERATOR_INSTRUCTIONS.split("in this order (")[1].split("):")[0]
    assert order == "from registry on where Home Assistant itself answered: the lines of the first two never reach it"
