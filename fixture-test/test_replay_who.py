"""Who made each change in a replay (simulation.told; DETAILS P9.12.2): the one rule a conversation is read by. A home
moves by itself too: the sun's times roll over, a schedule turns on, an automation runs at its time. What a replay
finds never depends on the time it runs at, nor on what a wait jumps over."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from recordings import TARGET, before, replay
from test_clock import START, at, call, conversation, moved, replayed
from test_simulate import KITCHEN, PORCH, hass, kitchen, pressed, recording, run, setup  # noqa: F401 - hass: a fixture.
from custom_components.assist_improver import measures, simulate
from custom_components.assist_improver.cases import recording_turns
from custom_components.assist_improver.digest import request_of
from custom_components.assist_improver.exploration import SessionView
from custom_components.assist_improver.replay import SandboxHome
from custom_components.assist_improver.simulation import BY_ASSISTANT, BY_FOLLOW_ON, NOBODY, under

HOME = {"latitude": 52.37, "longitude": 4.9, "elevation": 2}
DAY = datetime(2026, 1, 15, tzinfo=UTC)
TOGGLE = {"id": "nightly", "alias": "Nightly", "triggers": [{"trigger": "time", "at": ["00:00:00", "03:00:00"]}],
          "actions": [{"action": "switch.toggle", "target": {"entity_id": PORCH}}]}


def sun(event):
    import astral.sun
    return getattr(astral.sun, event)(astral.Observer(*HOME.values()), DAY.date())


def slow(client, moment, *requests):
    """The model takes until just past a moment to answer these of its requests (numbered as they come)."""
    answer = client.answer

    async def answered(request):
        if not request.url.path.endswith("/models") and len(client.requests) + 1 in requests:
            asyncio.get_running_loop().clock.move_to((moment + timedelta(seconds=5)).timestamp())  # The sandbox's.
        return await answer(request)
    client.answer = answered


@pytest.mark.parametrize("moment, moves, replays", [
    (lambda: DAY + timedelta(hours=21), None, (1, 2)),  # Nothing happens then.
    *((lambda event=event: sun(event), f"sensor.sun_next_{name}", (1, 2)) for event, name in (
        ("dawn", "dawn"), ("sunrise", "rising"), ("noon", "noon"), ("sunset", "setting"), ("dusk", "dusk"),
        ("midnight", "midnight"))),
    (lambda: sun("dawn"), "sensor.sun_next_dawn", (2,)),  # Only the replay with the change is slow.
    (lambda: DAY - timedelta(hours=1), PORCH, (1, 2)),  # Midnight there.
    (lambda: datetime(2026, 3, 29, 1, tzinfo=UTC), PORCH, (1, 2)),  # Its clocks go from 02:00 to 03:00.
], ids=["quiet", "dawn", "sunrise", "noon", "sunset", "dusk", "solar midnight", "dawn, the change's only", "midnight",
        "clock change"])
@pytest.mark.asyncio
async def test_a_tests_result_never_depends_on_the_time_it_runs_at(hass, monkeypatch, effect_guards, moment, moves,
                                                                   replays):
    """One conversation, its first turn crossing a moment the home moves by itself: the replay without the change goes
    as the conversation went, and the change that helps is validated, with no side effect left, as at a quiet time."""
    record, moment = recording(), moment()
    moved(record, moment - timedelta(minutes=5) - datetime.fromisoformat(record["turns"][0]["source"]["at"]))
    moved(record, timedelta(minutes=10), record["turns"][1]["user"]["created"])
    for turn in record["turns"]:
        turn["source"].update(time_zone="Europe/Amsterdam", config=HOME, automations=[TOGGLE])
    _, client, runtime = await setup(hass, monkeypatch, record)
    client.blocks = before(record) + pressed(1, 4)
    slow(client, moment, *(1 if r == 1 else 1 + len(before(record)) for r in replays))  # Each one's first turn.
    test = await run(hass, runtime)
    assert test["validated"] and test["before"]["side_effects_left"] == test["after"]["side_effects_left"] == []
    assert test["gains"] == ["goals met", "turns per root goal"] and not client.blocks
    for number, found in enumerate(runtime.replays.items.values(), 1):  # The home did move by itself meanwhile.
        alone = {c["entity_id"] for c in found["steps"][0]["changes"] if c["by"] == NOBODY}
        assert (moves in alone) if moves and number in replays else not alone
    assert effect_guards == []


@pytest.mark.parametrize("action", [{"action": "light.turn_off"},
                                    {"action": "light.turn_on", "data": {"brightness": 20}}], ids=["off", "dimmed"])
@pytest.mark.asyncio
async def test_a_replay_goes_as_it_went_though_an_automation_moves_the_device_after_assist_did(
        hass, monkeypatch, effect_guards, action):
    """Assist sets the light to half, as in the conversation, and before the turn is over the household's automation
    runs at its time and turns it off, or down: what Assist did is what's compared (DETAILS P6.6.1)."""
    from test_openrouter_replay import bind_openrouter, call, reply
    record = kitchen(128)
    moved(record, timedelta(minutes=10), record["turns"][1]["source"]["at"])
    moment = datetime.fromisoformat(record["turns"][0]["source"]["at"]) + timedelta(minutes=5)
    for turn in record["turns"]:
        turn["source"].update(time_zone="UTC", automations=[{
            "id": "winds_down", "alias": "Winds down", "actions": [{**action, "target": {"entity_id": KITCHEN}}],
            "triggers": [{"trigger": "time", "at": moment.strftime("%H:%M:%S")}]}])
    _, client = await bind_openrouter(hass, record, [
        call("light__HassLightSet", {"name": "Kitchen light", "brightness": 50}, "c1"), reply("Done.")])
    slow(client, moment, 2)  # The light is set by then.
    found = await (await replay(hass, monkeypatch, record, through=1)).run()
    assert found["status"] == "reproduced", found["steps"]
    assert [c["by"] for c in found["steps"][0]["changes"] if c["entity_id"] == KITCHEN] == [BY_ASSISTANT, NOBODY]
    assert effect_guards == []


@pytest.mark.parametrize("action, left", [({"action": "light.turn_off"}, "off"),
                                          ({"action": "light.turn_on", "data": {"brightness_pct": 20}}, "on")],
                         ids=["off", "dimmed"])
@pytest.mark.asyncio
async def test_a_replay_goes_as_it_went_where_what_assist_did_set_off_an_automation_on_the_same_device(
        hass, monkeypatch, effect_guards, action, left):
    """Each time the light comes on, the household's automation turns it off again, or down: in the conversation and in
    its replay alike, so the replay goes as it went (DETAILS P6.6.1), and the judge reads the same of both."""
    from test_openrouter_replay import bind_openrouter, call, reply
    record = kitchen(128)
    [lit], first = record["state_changes"], record["turns"][0]
    request = first["prepared"]["context"]["context"]
    set_off = {"id": "set-off", "parent_id": request["id"], "user_id": None}
    record["state_changes"].append({**lit, "old": lit["new"], "new": {
        **lit["new"], "state": left, "context": set_off, "attributes": {
            **lit["new"]["attributes"], "brightness": 51 if left == "on" else None}}})
    first["actions"] = [
        {"action": "light.turn_on", "data": {"entity_id": KITCHEN, "brightness_pct": 50}, "context": request},
        {"action": action["action"], "data": {"entity_id": KITCHEN, **action.get("data", {})}, "context": set_off}]
    for turn in record["turns"]:
        turn["source"].update(automations=[{
            "id": "down", "alias": "Down", "triggers": [{"trigger": "state", "entity_id": KITCHEN, "to": "on"}],
            "actions": [{**action, "target": {"entity_id": KITCHEN}}]}])
    await bind_openrouter(hass, record, [
        call("light__HassLightSet", {"name": "Kitchen light", "brightness": 50}, "c1"), reply("Done.")])
    found = await (await replay(hass, monkeypatch, record, through=1)).run()
    assert found["status"] == "reproduced", found["steps"]
    turns = recording_turns(record)
    recorded, replayed = simulate._recorded_turn(record, turns, 1), simulate._replayed_turn(found["steps"][0], turns)
    assert recorded[-1]["home_did"]["changed"] == replayed[-1]["home_did"]["changed"] == [
        f"{KITCHEN}: off → on, brightness None → 128"]
    assert effect_guards == []


def slowly(*steps):
    """The household's script Slow: it waits ten minutes, then takes these steps."""
    return {"slow": {"alias": "Slow", "sequence": [{"delay": "00:10:00"}, *steps]}}


def act(action, entity_id, **data):
    return {"action": action, "target": {"entity_id": entity_id}, "data": data}


def exposed(record, *entity_ids):
    for turn in record["turns"]:
        turn["source"]["exposure"] |= dict.fromkeys(entity_ids, True)
    return record


@pytest.mark.asyncio
async def test_what_a_scripts_wait_jumps_over_is_not_assists(hass, monkeypatch, effect_guards):
    """Assist runs a script that switches the relay off ten minutes on, and the sun rises meanwhile: the replay goes as
    the conversation went, the relay Assist's, with no side effect left; the judge reads only what Assist did."""
    record = exposed(conversation(timedelta(minutes=20)), "script.slow")
    moved(record, sun("sunrise") - timedelta(minutes=5) - START)
    for turn in record["turns"]:
        turn["source"]["config"] = HOME
    found, _ = await replayed(hass, monkeypatch, record, [[call("script__slow")], [{"type": "text", "text": "Done."}]],
                              through=1, scripts=slowly(act("switch.turn_off", TARGET)))
    assert found["status"] == "reproduced", found["steps"]
    turns, view = recording_turns(record), SessionView(record)
    home = measures.replay_view(turns, view, found["steps"])
    assert {c["by"] for c in home.changes["sensor.sun_next_rising"]} == {NOBODY}
    goal = {"turn": 1, "summary": "Relay off", "kind": "state", "entity_id": TARGET, "state": "off"}
    judged = measures.judge(measures.goals_of({"turns": 1, "goals": [goal]}), home, [1], {})
    assert judged["goals"] == {"1:0": "met"} and judged["side_effects_left"] == []
    told = str(simulate._replayed_turn(found["steps"][0], turns))
    assert TARGET in told and "sun" not in told and effect_guards == []


def test_a_request_whose_context_wasnt_kept_is_tied_to_no_change():
    """A recording from before identity capture: a change with no parent isn't its request's for having none either."""
    turn = {"prepared": {"context": {"context": {"omitted_type": "Context"}}}}
    assert request_of(turn) is None and not under({"id": "anyones", "parent_id": None}, {request_of(turn)})


def device(record, entity_id, state, on=None, **attributes):
    """A device Assist is shown, in every turn's home. on: the physical device it's an entity of."""
    name = entity_id.split(".", 1)[1].replace("_", " ").capitalize()
    for turn in record["turns"]:
        source = turn["source"]
        source["states"][entity_id] = {"entity_id": entity_id, "state": state,
                                       "attributes": {"friendly_name": name, **attributes}}
        source["entities"][entity_id] = {"name": name, "aliases": [None], "area_id": "fixture_area",
                                         **({"device_id": on} if on else {})}
        if on:
            source["devices"][on] = {"name": on}
    exposed(record, entity_id)


def offered(record, *tools):
    for turn in record["turns"]:
        turn["prepared"]["tools"] += [{"name": t, "description": t, "integration": t.split("__")[0],
                                       "parameters": {"type": "object"}} for t in tools]


@pytest.mark.asyncio
async def test_a_replay_goes_as_it_went_though_assist_does_it_by_an_intent_that_passes_no_context_on(
        hass, monkeypatch, effect_guards):
    """At home Assist added to the list with an action, which Home Assistant ties to its request; in the replay, with
    its own intent, which passes no context on: the same effect, however the model words its calls (P6.6.1)."""
    record = conversation(timedelta(minutes=20))
    device(record, "todo.shopping", "0", supported_features=1)
    offered(record, "todo__HassListAddItem")
    [relay] = [c for c in record["state_changes"] if c["at"] < record["turns"][1]["source"]["at"]]
    record["state_changes"].insert(1, {**relay, "entity_id": "todo.shopping", "old": {"state": "0", "attributes": {}},
                                       "new": {**relay["new"], "state": "1", "attributes": {}}})
    found, _ = await replayed(hass, monkeypatch, record, [
        [call("intent__HassTurnOff", name="Fixture relay", domain=["switch"]),
         call("todo__HassListAddItem", name="Shopping", item="Milk")], [{"type": "text", "text": "Done."}]], through=1)
    assert found["status"] == "reproduced", found["steps"]
    assert found["steps"][0]["recorded_transitions"][1]["entity_id"] == "todo.shopping" and effect_guards == []


def turns_on(switch, *triggers, more=()):
    """An automation that turns a switch on."""
    return {"id": switch, "alias": switch, "triggers": list(triggers),
            "actions": [act("switch.turn_on", f"switch.{switch}"), *more]}


@pytest.mark.asyncio
async def test_a_conversation_and_its_replay_with_the_same_events_tell_the_same_who(hass, monkeypatch, effect_guards):
    """Every kind of change in one turn: Assist switches a relay (which an automation follows), opens a blind, turns a
    scene on, runs a script that waits ten minutes, and sets a temperature and adds to a list, whose intents pass no
    context on; the thermostat's own device turns its fan on, and an automation puts back the temperature the script
    set. Meanwhile the sun rises, a schedule turns on and an automation runs at its time and starts a timer, which ends.
    The replay tells who made each, and the same events recorded as a conversation are told the same."""
    record = conversation(timedelta(minutes=20), timedelta(minutes=40))
    heating = {"hvac_modes": ["off", "heat"], "min_temp": 7, "max_temp": 35, "temperature": 18, "supported_features": 1}
    device(record, "climate.hallway", "heat", on="hallway-unit", **heating)
    device(record, "climate.study", "heat", **heating)
    device(record, "switch.hallway_fan", "off", on="hallway-unit")
    device(record, "todo.shopping", "0", supported_features=1)
    device(record, "cover.blind", "closed", current_position=0, supported_features=3)
    record["turns"][2]["source"]["states"]["cover.blind"]["state"] = "opening"  # It reports its movement.
    who = {(BY_ASSISTANT,): {TARGET, "switch.after_the_relay", "cover.blind", "switch.in_the_scene",
                             "input_boolean.guests", "switch.in_the_script", "climate.hallway", "todo.shopping"},
           (BY_FOLLOW_ON,): {"switch.hallway_fan"}, (BY_ASSISTANT, NOBODY): {"climate.study"},
           (NOBODY,): {"sun.sun", "sensor.sun_next_rising", "schedule.mornings", "switch.on_schedule",
                       "switch.at_its_time", "timer.tea", "switch.after_the_timer"}}
    for switch in ("after_the_relay", "in_the_scene", "in_the_script", "on_schedule", "at_its_time", "after_the_timer",
                   "later"):
        device(record, f"switch.{switch}", "off")
    after = lambda entity_id, **more: {"trigger": "state", "entity_id": entity_id, **more}  # noqa: E731
    automations = [
        turns_on("after_the_relay", after(TARGET)), turns_on("on_schedule", after("schedule.mornings")),
        turns_on("hallway_fan", after("climate.hallway", attribute="temperature")),
        turns_on("at_its_time", at(START + timedelta(minutes=3)),
                 more=[act("timer.start", "timer.tea")]),
        turns_on("after_the_timer", {"trigger": "event", "event_type": "timer.finished"}),
        {"id": "back", "alias": "Back", "triggers": [after("switch.in_the_script")],
         "actions": [act("climate.set_temperature", "climate.study", temperature=19)]},
        turns_on("later", after(TARGET, to="off", **{"for": "00:25:00"}))]  # In turn 2.
    helpers = {"timer": {"tea": {"duration": "00:01:00"}}, "input_boolean": {"guests": {}},
               "schedule": {"mornings": {"name": "Mornings", "sunday": [{"from": "06:05:00", "to": "06:30:00"}]}}}
    tools = ["climate__HassClimateSetTemperature", "todo__HassListAddItem"]
    for turn in exposed(record, "script.slow", "scene.evening")["turns"]:
        turn["source"]["scenes"] = [{"id": "evening", "name": "Evening", "entities": {
            "switch.in_the_scene": "on", "input_boolean.guests": "on"}}]
    offered(record, *tools)
    logged, turn_ran = [], SandboxHome.turn

    async def kept(self, *args, **kwargs):  # The sandbox's log, as the recorder keeps the home's.
        found = await turn_ran(self, *args, **kwargs)
        logged.extend(deepcopy(found["changes"]))
        return found
    monkeypatch.setattr(SandboxHome, "turn", kept)
    found, _ = await replayed(hass, monkeypatch, record, [
        [call("intent__HassTurnOff", name="Fixture relay", domain=["switch"]),
         call(tools[0], name="Hallway", temperature=21), call(tools[1], name="Shopping", item="Milk"),
         call("intent__HassTurnOn", name="Evening"), {**call("intent__HassTurnOn", name="Blind"), "id": "blind"},
         call("script__slow")], [{"type": "text", "text": "Done."}],
        [call("script__slow")], [{"type": "text", "text": "Ok."}]], through=2, automations=automations, helpers=helpers,
        scripts=slowly(act("climate.set_temperature", "climate.study", temperature=23),
                       act("switch.turn_on", "switch.in_the_script")))
    assert found["status"] == "reproduced", found.get("error")
    replay_told = {}
    for change in (c for step in found["steps"] for c in step["changes"]):
        assert "context" not in change  # Its ids are new each run: a kept replay has none.
        replay_told.setdefault(change.pop("entity_id"), []).append(change)
    made = {e: tuple(dict.fromkeys(c["by"] for c in cs if c["during_turn"] == 1)) for e, cs in replay_told.items()
            if e.split(".", 1)[0] not in ("automation", "scene", "script")}
    assert {e: by for e, by in made.items() if by} == {e: by for by, entities in who.items() for e in entities}
    assert [c["new"] for c in replay_told["cover.blind"]] == ["opening", "open"] and "switch.later" in replay_told

    went = {**record, "turns": record["turns"][:2], "state_changes": logged, "chat_log": {"content": [
        record["chat_log"]["content"][0], *(m for turn, step in zip(record["turns"], found["steps"])
                                            for m in (turn["user"], *step["output"]))]}}
    for turn, step in zip(went["turns"], found["steps"]):
        turn["actions"] = step["actions"]
    assert SessionView(went).changes == replay_told
    assert effect_guards == []
