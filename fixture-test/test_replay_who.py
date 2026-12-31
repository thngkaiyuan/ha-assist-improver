"""Who made each change (simulation.told; DETAILS P9.12.2): the one rule a conversation and its replay are read by. A
home moves by itself too: the sun's times roll over, a schedule turns on, an automation runs at its time. What a
replay finds never depends on the time it runs at, nor on what a wait jumps over."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import time

import pytest

from recordings import TARGET, before, heard, replay
from test_clock import START, at, call, conversation, moved, relay_off, replayed
from test_spec_what_counts_as_trouble import FRIDGE, NO_ONE, RELAY, home, with_device
from test_simulate import KITCHEN, PORCH, hass, kitchen, pressed, recording, run, setup  # noqa: F401 - hass: a fixture.
from custom_components.assist_improver import happened, measures, simulate
from custom_components.assist_improver.analyzer import reached, side_effects_left
from custom_components.assist_improver.cases import calls_in, recording_turns
from custom_components.assist_improver.exploration import SessionView
from custom_components.assist_improver.replay import SandboxHome
from custom_components.assist_improver.simulation import (BY_ASSISTANT, BY_FOLLOW_ON, BY_PERSON, NOBODY,
                                                          assist_settings, moved_by_others, told, underway)

HOME = {"latitude": 52.37, "longitude": 4.9, "elevation": 2}
DAY = datetime(2026, 1, 15, tzinfo=UTC)
TOGGLE = {"id": "nightly", "alias": "Nightly", "triggers": [{"trigger": "time", "at": ["00:00:00", "03:00:00"]}],
          "actions": [{"action": "switch.toggle", "target": {"entity_id": PORCH}}]}


SAID = ("Switch off the relay.", [("Off", "Fixture relay", [RELAY])], "Done.")  # Done 4 seconds in, replied at 6.
FAN, POWER = "switch.fixture_fan", "sensor.fixture_power"
ITSELF = {"id": "itself", "parent_id": None, "user_id": None}


def by(record, *entities):
    return [c["by"] for e in entities for c in SessionView(record).changes[e]]


def test_what_a_request_set_off_is_assists_in_any_later_turn_and_down_any_chain():
    """In turn 2 a script turn 1 started takes another step, an automation follows that, and another follows it: all
    Assist's, never the person's whose words turn 1 were; so is an automation Assist itself turned off. What someone
    else's change set off isn't, nor what came under the request's context before its words."""
    record = home("chain001", [SAID, ("Thanks.", [], "Sure.")])  # Turn 2 begins 7 seconds in.
    first = record["turns"][0]["prepared"]["context"]["context"]
    with_device(record, "automation.nightly", "on", (4.2, "off", "assistant"))
    with_device(record, "switch.first", "off", (0.5, "on", "assistant"))
    assert by(record, "automation.nightly", "switch.first", RELAY) == [BY_ASSISTANT, BY_PERSON, BY_ASSISTANT]
    for name, context in (
            ("step", first), ("one", {"id": "one", "parent_id": first["id"]}),
            ("two", {"id": "two", "parent_id": "one"}), ("elsewhere", {"id": "three", "parent_id": "else"}),
            ("after_that", {"id": "four", "parent_id": "three"})):
        with_device(record, f"switch.{name}", "off", (9, "on", context))
    assert by(record, "switch.step", "switch.one", "switch.two") == [BY_ASSISTANT] * 3
    assert by(record, "switch.elsewhere", "switch.after_that") == [NOBODY] * 2


ACTED, ASKED, FAILED = "action_done", "query_answer", "error"


@pytest.mark.parametrize("kind, acted, failed, context, who", [
    (ACTED, [RELAY, FAN], [], NO_ONE, BY_ASSISTANT),  # An intent that passes no context on.
    (ACTED, [RELAY], [FAN], NO_ONE, NOBODY),
    (FAILED, [RELAY, FAN], [], NO_ONE, NOBODY),
    (ASKED, [FAN], [], NO_ONE, NOBODY),  # "Is the fan on?"
    (ACTED, [RELAY, f"{FAN}_2"], [], NO_ONE, NOBODY),
    (ACTED, [RELAY, FAN], [], {"id": "run", "parent_id": "else", "user_id": None}, NOBODY),  # Something set it off.
    (ACTED, [RELAY, FAN], [], {"id": "nightly", "parent_id": None, "user_id": None}, NOBODY),  # Set off by its time.
    (ACTED, [RELAY, FAN], [], {"id": "app", "parent_id": None, "user_id": "alex"}, BY_PERSON),
], ids=["acted on", "failed on", "a failed call's", "asked about", "another's name begins the same", "something else's",
        "an automation's", "a person's"])
def test_a_result_credits_assist_only_with_what_it_says_it_acted_on_and_nothing_else_explains(kind, acted, failed,
                                                                                               context, who):
    record = home("result01", [SAID])
    result = record["chat_log"]["content"][3]["result"]
    result["error"] = kind == FAILED
    result["data"].update(response_type=kind, data={
        k: [{"name": e, "type": "entity", "id": e} for e in es] for k, es in (("success", acted), ("failed", failed))})
    with_device(record, "automation.nightly", "on", (4.4, "on", {"id": "nightly", "parent_id": None, "user_id": None}))
    with_device(record, FAN, "off", (4.5, "on", context))
    assert by(record, FAN) == [who]
    if who == BY_PERSON:  # A recording from before a request's identity was kept: Assist's changes carried a person's.
        record["turns"][0]["prepared"]["context"]["context"] = {"omitted_type": "Context"}
        assert by(record, FAN) == [BY_ASSISTANT]


def test_a_change_only_assists_results_name_is_assists_until_it_replied_and_someones_putting_it_back_after():
    record = with_device(home("late0001", [SAID]), FAN, "off", *(
        (at, state, NO_ONE) for at, state in ((4.5, "on"), (5.5, "off"), (7, "on"))))
    record["chat_log"]["content"][3]["result"]["data"]["data"]["success"].append({"name": "Fan", "id": FAN})
    assert by(record, FAN) == [BY_ASSISTANT, BY_ASSISTANT, NOBODY]


def test_a_sensors_value_is_never_assists_by_a_result_alone():
    record = with_device(home("reading1", [SAID]), POWER, "12", (4.5, "0", NO_ONE), (5, "9", "assistant"))
    for change in record["state_changes"][1:]:
        change["new"]["attributes"] = {"unit_of_measurement": "W"}
    record["chat_log"]["content"][3]["result"]["data"]["data"]["success"].append({"name": "Power", "id": POWER})
    assert by(record, POWER) == [NOBODY, BY_ASSISTANT]


def test_a_follow_on_comes_within_ten_seconds_of_assists_own_change():
    """The relay's own light goes off with it: a follow-on nine seconds on, not eleven. A follow-on doesn't extend that:
    what comes within ten seconds of it (a blind that got there reporting so again) is too late for Assist's own. A
    person's change is theirs, however soon."""
    blind, light, alex = "cover.blind", "switch.relay_light", {"id": "app", "parent_id": None, "user_id": "alex"}
    for seconds, who in ((9, BY_FOLLOW_ON), (11, NOBODY)):
        record = with_device(home("follow01", [SAID]), blind, "closed", (4, "opening", "assistant"),
                             (4 + seconds, "open", ITSELF), (4 + seconds + 5, "open", ITSELF))
        with_device(record, light, "on", (5, "on", alex), (4 + seconds, "off", ITSELF), (4 + seconds + 5, "on", ITSELF))
        for entity in (RELAY, light):
            record["turns"][0]["source"]["entities"][entity]["device_id"] = "relay-device"
        assert by(record, blind, light) == [BY_ASSISTANT, BY_FOLLOW_ON, NOBODY, BY_PERSON, who, NOBODY]


def test_a_move_assist_started_is_its_own_to_the_end_however_long_it_takes_and_one_someone_else_started_isnt():
    """A blind Assist set opening reports where it is on its way, and a minute later that it's open: Assist opened it.
    The relay's own shade, which set off with the relay, gets there too. Someone then closes the blind at the wall, and
    opens it again: theirs, all the way."""
    blind, shade = "cover.blind", "cover.relay_shade"
    slow = [(4, "opening", "assistant"), (30, "opening", ITSELF), (64, "open", ITSELF)]
    record = with_device(home("slow0001", [SAID]), blind, "closed", *slow)
    with_device(record, shade, "closed", (5, "opening", ITSELF), (70, "open", ITSELF))
    for entity in (RELAY, shade):
        record["turns"][0]["source"]["entities"][entity]["device_id"] = "relay-device"
    assert by(record, blind, shade) == [BY_ASSISTANT, NOBODY, BY_FOLLOW_ON, BY_FOLLOW_ON, BY_FOLLOW_ON]
    view = SessionView(record)
    assert reached(view, {"turn": 1, "kind": "state", "entity_id": blind, "state": "open"})
    assert {"entity_id": blind, "start": "closed", "end": "open", "turn": 1} in side_effects_left(view, [])
    record = with_device(home("slow0002", [SAID]), blind, "closed", *slow, *(
        (at, state, NO_ONE) for at, state in ((100, "closing"), (160, "closed"), (200, "opening"), (260, "open"))))
    assert by(record, blind)[3:] == [NOBODY] * 4


def test_what_comes_of_assists_change_less_directly_is_assists_only_carrying_it_through_in_its_turn():
    """Assist closes the blind itself; an automation that sets off reports it closed again, still Assist's, and a second
    one, which opens it, puts it back: someone's. In the next turn Assist opens it with an intent that passes no context
    on, and the blind, slow, reports it open 40 seconds after the reply: both Assist's."""
    blind = "cover.blind"
    record = home("indirect", [SAID, ("Open the blind.", [("On", "Fixture relay", [RELAY])], "Done.")])
    first = record["turns"][0]["prepared"]["context"]["context"]
    run = lambda name: {"id": name, "parent_id": first["id"], "user_id": None}  # noqa: E731
    with_device(record, blind, "open", (4, "closed", "assistant"), (4.2, "closed", run("again")),
                (4.4, "open", run("back")), (4.5, "closed", NO_ONE), (10, "opening", NO_ONE), (52, "open", NO_ONE))
    record["chat_log"]["content"][-2]["result"]["data"]["data"]["success"] = [{"name": "Blind", "id": blind}]
    assert by(record, blind) == [BY_ASSISTANT, BY_ASSISTANT, NOBODY, BY_FOLLOW_ON, BY_ASSISTANT, BY_ASSISTANT]


def test_a_setting_set_twice_is_carried_through_from_where_assist_first_found_it_to_where_it_last_left_it():
    """Assist sets 21 degrees, then 19, on a thermostat at 18: its reports of 20.4, then 19.4 are follow-ons."""
    study, record = "climate.study", home("twice001", [SAID])
    with_device(record, study, "heat", (4.1, "heat", "assistant"), (4.2, "heat", "assistant"), (5, "heat", ITSELF),
                (6, "heat", ITSELF))
    for change, (old, new) in zip([c for c in record["state_changes"] if c["entity_id"] == study],
                                  ((18, 21), (21, 19), (19, 20.4), (20.4, 19.4))):
        change["old"]["attributes"], change["new"]["attributes"] = {"temperature": old}, {"temperature": new}
    assert by(record, study) == [BY_ASSISTANT, BY_ASSISTANT, BY_FOLLOW_ON, BY_FOLLOW_ON]


def test_the_brightness_assist_set_is_carried_through_until_it_turns_the_light_off():
    """Assist sets half and then a colour: a fifth, a second later, is someone's. It turns the light off and on again,
    and the light then reports the fifth it came on at: a follow-on."""
    record, looks = home("bright01", [SAID]), [
        {"brightness": None}, {"brightness": 128}, {"brightness": 128, "hs_color": [30, 90]},
        {"brightness": 51, "hs_color": [30, 90]}, {"brightness": None}, {"brightness": None}, {"brightness": 51}]
    with_device(record, KITCHEN, "off", (4.1, "on", "assistant"), (4.2, "on", "assistant"), (5.2, "on", ITSELF),
                (5.3, "off", "assistant"), (5.4, "on", "assistant"), (6, "on", ITSELF))
    for change, old, new in zip([c for c in record["state_changes"] if c["entity_id"] == KITCHEN], looks, looks[1:]):
        change["old"]["attributes"], change["new"]["attributes"] = old, new
    assert by(record, KITCHEN) == [BY_ASSISTANT, BY_ASSISTANT, NOBODY, BY_ASSISTANT, BY_ASSISTANT, BY_FOLLOW_ON]


def test_a_replay_is_held_to_a_setting_its_request_moved_not_to_one_only_a_result_names():
    """In a recording from before the call log: Assist set the kitchen light to half, and someone dimmed the hall's. An
    automation's run dimmed the porch's before it asked Assist: under the same context, but not the request's doing."""
    hall, porch, record = "light.hall", "light.porch", home("setting1", [SAID])
    record["chat_log"]["content"][3]["result"]["data"]["data"]["success"].append({"name": "Hall", "id": hall})
    for light, seconds, by_whom in ((KITCHEN, 5, "assistant"), (hall, 5, ITSELF), (porch, 1, "assistant")):
        with_device(record, light, "on", (seconds, "on", by_whom))
        [change] = [c for c in record["state_changes"] if c["entity_id"] == light]
        change["old"]["attributes"], change["new"]["attributes"] = {"brightness": 255}, {"brightness": 128}
    view = SessionView(record)
    assert by(record, KITCHEN, hall) == [BY_ASSISTANT] * 2
    assert assist_settings(view, view.turns[0]) == {KITCHEN: [{"brightness": 128}]}


def test_only_what_no_request_caused_is_done_between_a_replays_turns():
    """An automation Assist's change set off put the fridge back: the replay does that itself. The home it comes to has
    these still to move: the relay, which reported Assist's change without its request (only its results name it: it may
    have been someone else); the relay's own light, which went off with it, as a stand-in doesn't; the fan someone
    turned back on; and the plug whose integration started again and found it off. None is moved again before the turn
    after."""
    light, plug = "switch.relay_light", "switch.plug"
    record = home("between1", [SAID, ("Thanks.", [], "Sure."), ("Bye.", [], "Bye.")])
    first = record["turns"][0]["prepared"]["context"]["context"]
    record["state_changes"][0]["new"]["context"] = ITSELF
    with_device(record, FRIDGE, "on", (4.2, "off", "assistant"), (4.4, "on", {"id": "back", "parent_id": first["id"]}))
    with_device(record, light, "on", (4.5, "off", ITSELF))
    with_device(record, FAN, "on", (4.6, "off", "assistant"), (6.5, "on", NO_ONE))
    with_device(record, plug, "on", (6.6, None, NO_ONE), (6.7, "off", NO_ONE))
    gone, back = record["state_changes"][-2:]
    gone["new"] = back["old"] = None
    for turn in record["turns"]:
        for entity in (RELAY, light):
            turn["source"]["entities"][entity]["device_id"] = "relay-device"
    for turn in record["turns"][1:]:
        turn["source"]["states"][light]["state"] = turn["source"]["states"][plug]["state"] = "off"
    view, turns = SessionView(record), recording_turns(record)
    assert by(record, RELAY, FRIDGE, light) == [BY_ASSISTANT, BY_ASSISTANT, NOBODY, BY_FOLLOW_ON]
    moves = {e: {"state": s, "attributes": {}, "removed": []} for e, s in (
        (RELAY, "off"), (light, "off"), (FAN, "on"), (plug, "off"))}
    assert [moved_by_others(view, turns, turn) for turn in turns[1:]] == [moves, {}]
    read = simulate._recorded_turn(view, 1)[-1]["home_did"]["changed"]  # What the judge reads that Assist did.
    assert read == [f"{e}: on → off" for e in (RELAY, FRIDGE, FAN)]


def test_a_change_says_how_long_after_the_reply_it_came_past_half_a_minute():
    record = with_device(home("after001", [SAID]), FAN, "off", (36, "on", NO_ONE), (37, "off", NO_ONE))
    assert [c.get("seconds_after_assistant_reply") for c in SessionView(record).changes[FAN]] == [None, 31]


def test_an_hour_of_a_light_changed_each_second_is_told_at_once():
    """The cost grows with the changes, never their square: Trial tells a replay's turn on HA's event loop."""
    record = with_device(home("hour0001", [SAID]), KITCHEN, "off", *(
        (4 + n, "off" if n % 2 else "on", "assistant") for n in range(1, 3601)))
    view = SessionView(record)
    changes = [{**made, "entity_id": change["entity_id"], "by": None, "context": change["new"]["context"]}
               for change, made in view.log]
    began = time.thread_time()  # Of the processor, however busy the host.
    told(changes, {1: view.turns[0]}, view.source, view.caused)
    assert time.thread_time() - began < 0.4 and {c["by"] for c in changes} == {BY_ASSISTANT}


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
    recorded = simulate._recorded_turn(SessionView(record), 1)
    replayed = simulate._replayed_turn(found["steps"][0], recording_turns(record))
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
    """Assist runs a script that switches the relay off ten minutes on and answers whether the sun is up, which rises
    meanwhile: the replay goes as the conversation went, the relay Assist's, with no side effect left; the judge reads
    only what Assist did."""
    record = exposed(conversation(timedelta(minutes=20)), "script.slow")
    moved(record, sun("sunrise") - timedelta(minutes=5) - START)
    for turn in record["turns"]:
        turn["source"]["config"] = HOME
    found, _ = await replayed(hass, monkeypatch, record, [[call("script__slow")], [{"type": "text", "text": "Done."}]],
                              through=1, scripts=slowly(
                                  act("switch.turn_off", TARGET), {"variables": {"found": {
                                      "id": "sun.sun", "sun": "{{ states('sun.sun') }}"}}},
                                  {"stop": "Done", "response_variable": "found"}))
    assert found["status"] == "reproduced", found["steps"]
    assert "above_horizon" in str(found["steps"][0]["output"][1])
    turns, view = recording_turns(record), SessionView(record)
    home = measures.replay_view(turns, view, found["steps"])
    assert {c["by"] for e in ("sun.sun", "sensor.sun_next_rising") for c in home.changes[e]} == {NOBODY}
    goal = {"turn": 1, "summary": "Relay off", "kind": "state", "entity_id": TARGET, "state": "off"}
    judged = measures.judge(measures.goals_of({"turns": 1, "goals": [goal]}), home, [1], {})
    assert judged["goals"] == {"1:0": "met"} and judged["side_effects_left"] == []
    read = str(simulate._replayed_turn(found["steps"][0], turns)[-1])
    assert TARGET in read and "sun" not in read and effect_guards == []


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


@pytest.fixture
def logged(monkeypatch):
    """Each replayed turn's changes and calls, as its sandbox logs them: as the recorder keeps the home's."""
    found, ran = [], SandboxHome.turn

    async def turn(self, *args, **kwargs):
        result = await ran(self, *args, **kwargs)
        found.append(deepcopy((result["changes"], result["actions"])))
        return result
    monkeypatch.setattr(SandboxHome, "turn", turn)
    return found


def as_recorded(record, steps, logged):
    """A replay's turns as the recorder would have kept them, had they been the conversation."""
    went = deepcopy({**record, "turns": record["turns"][:len(steps)]})
    went["state_changes"] = [c for changes, _ in logged for c in changes]
    went["chat_log"]["content"] = [went["chat_log"]["content"][0], *(
        m for turn, step in zip(went["turns"], steps) for m in (turn["user"], *step["output"]))]
    for turn, step, (_, actions), later in zip(went["turns"], steps, logged, [*went["turns"][1:], None]):
        turn["actions"] = actions
        for entity_id, state in (later or {"source": {"states": {}}})["source"]["states"].items():
            now = step["home"].get(entity_id) or {"attributes": {}, "removed": []}
            state.update(state=now.get("state", state["state"]), attributes={k: v for k, v in {
                **state["attributes"], **now["attributes"]}.items() if k not in now["removed"]})
    return went


def turns_on(switch, *triggers, more=()):
    """An automation that turns a switch on."""
    return {"id": switch, "alias": switch, "triggers": list(triggers),
            "actions": [act("switch.turn_on", f"switch.{switch}"), *more]}


@pytest.mark.asyncio
@pytest.mark.parametrize("spoken", [False, True])  # To its AI (an action's turn); to the voice assistant.
async def test_a_conversation_and_its_replay_with_the_same_events_tell_the_same_who(hass, monkeypatch, effect_guards,
                                                                                    logged, spoken):
    """Every kind of change in one turn: Assist switches a relay (which one automation follows, another that one, and a
    third in the next turn), opens a blind, turns a scene on, runs a script that waits ten minutes, and sets a
    temperature and adds to a list, whose intents may pass no context on; the thermostat's own device turns its fan on,
    and an automation puts back the temperature the script set. Meanwhile the sun rises, a schedule turns on and an
    automation runs at its time and starts a timer, which ends. The replay tells who made each, and the same events
    recorded as a conversation are told the same."""
    record = conversation(timedelta(minutes=20), timedelta(minutes=40))
    if spoken:
        heard(record)
    for turn in record["turns"]:
        turn["prepared"]["context"]["context"]["user_id"] = None  # Said to a speaker: no one signed in.
        turn["actions"] = []  # It went another way at home.
    heating = {"hvac_modes": ["off", "heat"], "min_temp": 7, "max_temp": 35, "temperature": 18, "supported_features": 1}
    device(record, "climate.hallway", "heat", on="hallway-unit", **heating)
    device(record, "climate.study", "heat", **heating)
    device(record, "switch.hallway_fan", "off", on="hallway-unit")
    device(record, "todo.shopping", "0", supported_features=1)
    device(record, "cover.blind", "closed", current_position=0, supported_features=3)
    record["turns"][2]["source"]["states"]["cover.blind"]["state"] = "opening"  # It reports its movement.
    who = {(BY_ASSISTANT,): {TARGET, "switch.after_the_relay", "switch.after_that", "cover.blind",
                             "switch.in_the_scene", "input_boolean.guests", "switch.in_the_script", "climate.hallway",
                             "todo.shopping"},
           (BY_FOLLOW_ON,): {"switch.hallway_fan"}, (BY_ASSISTANT, NOBODY): {"climate.study"},
           (NOBODY,): {"sun.sun", "sensor.sun_next_rising", "schedule.mornings", "switch.on_schedule",
                       "switch.at_its_time", "timer.tea", "switch.after_the_timer"}}
    for switch in ("after_the_relay", "after_that", "in_the_scene", "in_the_script", "on_schedule",
                   "at_its_time", "after_the_timer", "later"):
        device(record, f"switch.{switch}", "off")
    after = lambda entity_id, **more: {"trigger": "state", "entity_id": entity_id, **more}  # noqa: E731
    automations = [
        turns_on("after_the_relay", after(TARGET)), turns_on("after_that", after("switch.after_the_relay")),
        turns_on("on_schedule", after("schedule.mornings")),
        turns_on("hallway_fan", at(START + timedelta(seconds=8))),  # By itself, soon after its thermostat is set.
        turns_on("at_its_time", at(START + timedelta(minutes=3)),
                 more=[act("timer.start", "timer.tea")]),
        turns_on("after_the_timer", {"trigger": "event", "event_type": "timer.finished"}),
        {"id": "back", "alias": "Back", "triggers": [after("switch.in_the_script")],
         "actions": [act("climate.set_temperature", "climate.study", temperature=19)]},
        turns_on("later", after("switch.after_that", to="on", **{"for": "00:25:00"}))]  # In turn 2.
    helpers = {"timer": {"tea": {"duration": "00:01:00"}}, "input_boolean": {"guests": {}},
               "schedule": {"mornings": {"name": "Mornings", "sunday": [{"from": "06:05:00", "to": "06:30:00"}]}}}
    tools = ["climate__HassClimateSetTemperature", "todo__HassListAddItem"]
    for turn in exposed(record, "script.slow", "scene.evening")["turns"]:
        turn["source"]["scenes"] = [{"id": "evening", "name": "Evening", "entities": {
            "switch.in_the_scene": "on", "input_boolean.guests": "on"}}]
    offered(record, *tools)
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
    assert [c["new"] for c in replay_told["cover.blind"]] == ["opening", "open"]
    assert [(c["during_turn"], c["by"]) for c in replay_told["switch.later"]] == [(2, BY_ASSISTANT)]
    assert SessionView(as_recorded(record, found["steps"], logged)).changes == replay_told
    assert effect_guards == []


@pytest.mark.asyncio
async def test_a_conversation_replays_as_it_went_whichever_way_assist_did_it(hass, monkeypatch, effect_guards, logged):
    """Assist adds to a list and sets a temperature by intents that pass no context on, then by a script, in the
    conversation and in its replay alike: the replay goes as it went (DETAILS P6.6.1), and the judge reads the same of
    both. One that also turns the heating off doesn't. The call an intent makes so is its turn's (P8.2.10)."""
    record = conversation(timedelta(minutes=20), timedelta(minutes=40))
    device(record, "todo.shopping", "0", supported_features=1)
    device(record, "climate.study", "heat", hvac_modes=["off", "heat"], min_temp=7, max_temp=35, temperature=18,
           supported_features=1)
    exposed(record, "script.evening")
    offered(record, "climate__HassClimateSetTemperature", "todo__HassListAddItem")
    record["state_changes"] = []
    for turn in record["turns"]:
        turn["source"]["states"][TARGET]["state"] = "on"
    says = [[call("todo__HassListAddItem", name="Shopping", item="Milk"),
             call("climate__HassClimateSetTemperature", name="Study", temperature=21)],
            [{"type": "text", "text": "Done."}], [call("script__evening")], [{"type": "text", "text": "Ok."}]]
    scripts = {"evening": {"alias": "Evening", "sequence": [
        act("todo.add_item", "todo.shopping", item="Eggs"),
        act("climate.set_temperature", "climate.study", temperature=19)]}}
    first, _ = await replayed(hass, monkeypatch, record, deepcopy(says), through=2, scripts=scripts)
    went = as_recorded(record, first["steps"], logged)
    view, turns = SessionView(went), recording_turns(went)
    assert [c["by"] for e in ("todo.shopping", "climate.study") for c in view.changes[e]] == [BY_ASSISTANT] * 4
    found, _ = await replayed(hass, monkeypatch, went, deepcopy(says), through=2, scripts=scripts)
    assert found["status"] == "reproduced", found["steps"]
    assert [a["action"] for a in found["steps"][0]["actions"]] == ["climate.set_temperature"]
    for number, step in enumerate(found["steps"], 1):
        did = simulate._recorded_turn(view, number)[-1]["home_did"]["changed"]
        assert did == simulate._replayed_turn(step, turns)[-1]["home_did"]["changed"] and len(did) >= 2
    scripts["evening"]["sequence"].append(act("climate.set_hvac_mode", "climate.study", hvac_mode="off"))
    found, _ = await replayed(hass, monkeypatch, went, says, through=2, scripts=scripts)
    assert found["status"] == "not_reproducible" and effect_guards == []


def test_something_is_underway_while_what_was_set_off_before_has_more_to_do_whoever_set_it_off():
    """Someone's move at 1 sets off an automation, whose wait is over at 3 and which acts again at 5; at 6 the sensor
    moves by itself. What a voice satellite's listening set off at 7 is done with when the request it heard acts at 8. A
    recording from before contexts were kept (None) tells nothing."""
    run, log = {"id": "run", "parent_id": "move"}, []
    for second, context in ((0, None), (1, {"id": "move", "parent_id": None}), (3, run), (5, run),
                            (6, {"id": "itself", "parent_id": None}), (7, {"id": "listening", "parent_id": "words"}),
                            (8, {"id": "words", "parent_id": None}), (9, None)):
        log.append(({"at": f"2026-03-01T06:00:0{second}+00:00", "new": {"context": context}}, {}))
    began = [{"at": f"2026-03-01T06:00:0{second}+00:00", "states": {}} for second in range(10)]
    assert [n for n, source in enumerate(began) if underway(log, source)] == [2, 3, 4, 5]


OFF, MOTION = {"trigger": "state", "entity_id": TARGET, "to": "off"}, "binary_sensor.motion"
PUMP, LAMP, EVENING = "switch.pump", "light.lamp", "scene.evening"  # The scene turns the fan on.
TV, SATELLITE = "media_player.tv", "assist_satellite.kitchen"
A_MINUTE = {**OFF, "for": "00:01:00"}


def automated(*actions, trigger=A_MINUTE):
    """The household's automations: one, set off by the relay (off for a minute), that takes these actions."""
    return [{"id": "a", "alias": "A", "triggers": [trigger], "actions": list(actions)}]


def at_home(record, *changes, call_log=True):
    """record's first two turns, with these changes after the relay's at home: each (seconds in, entity, its new state,
    or None for one that didn't answer; what caused it: turn 1's request (""), an automation it set off ("a"), one that
    set off ("ab"), turn 2's request ("2"), an automation that set off ("2a"), one automation's run that asked both
    turns ("run"), an automation someone else set off ("else"), or None; the attributes it set). call_log: whether it
    keeps the calls, from each turn's words on."""
    record["turns"], first, second = record["turns"][:2], *record["turns"][:2]
    said = (datetime.fromisoformat(second["source"]["at"]) + timedelta(seconds=10)).isoformat()
    record["chat_log"]["content"] = [m for m in record["chat_log"]["content"] if m.get("created", "") < (
        second["source"]["at"])] + [{"role": "assistant", "agent_id": "conversation.fixture", "content": "Ok.",
                                     "created": said}]
    states, (request, later) = deepcopy(first["source"]["states"]), (
        t["prepared"]["context"]["context"] for t in record["turns"])
    if "run" in {by for _, _, _, by, *_ in changes}:
        later.update(request)
    record.update(state_changes=[], last_activity=said)  # What comes later is recorded still.
    for turn in record["turns"]:
        turn["actions"] = [] if call_log else None
    for seconds, entity_id, state, by, *attributes in ((2, TARGET, "off", ""), *changes):
        when = (START + timedelta(seconds=seconds)).isoformat()
        context = {"": request, "2": later, "run": later, "else": {**ITSELF, "id": "else"}}.get(by) or {
            "id": by or f"itself-{seconds}", "user_id": None,
            "parent_id": by and {"": request["id"], "2": later["id"]}.get(by[:-1], by[:-1])}
        turn = second if by in ("2", "2a", "run") else first
        if by not in (None, "else") and call_log and when > turn["source"]["at"]:
            turn["actions"].append({
                "action": f"{entity_id.split('.')[0]}.turn_{state or 'on'}", "at": when, "context": context,
                "data": {"entity_id": [entity_id], **(attributes or [{}])[0]},
                **({} if state else {"error": "It didn't answer", "error_type": "HomeAssistantError"})})
        if state is None:
            continue
        old = states[entity_id]
        states[entity_id] = {**old, "state": state, "attributes": {**old["attributes"], **(attributes or [{}])[0]}}
        record["state_changes"].append({"entity_id": entity_id, "at": when, "old": old,
                                        "new": {**states[entity_id], "context": context}})
        if when < second["source"]["at"]:
            second["source"]["states"][entity_id] = states[entity_id]
    return record


@pytest.mark.parametrize("gap, automations, steps, changes, said", [
    (300, automated(act("switch.turn_on", FAN), {"delay": 5}, act("switch.turn_off", FAN)), None,
     [(62, FAN, "on", "a"), (67, FAN, "off", "a")], [1]),
    (300, automated(act("script.turn_on", "script.slow")), [{"delay": 1}],
     [(62, "script.slow", "on", "a"), (63, "script.slow", "off", "a")], [1]),
    (300, [*automated(act("switch.turn_on", FAN), trigger=OFF),
           {**automated(act("switch.turn_on", PUMP), trigger={**A_MINUTE, "entity_id": FAN, "to": "on"})[0], "id": "b"}],
     None, [(2.1, FAN, "on", "a"), (62, PUMP, "on", "ab")], [1, 2]),
    (30, automated(act("switch.turn_on", FAN)), None, [(62, FAN, "on", "a")], [1]),
    (30, automated({"delay": 60}, act("switch.turn_on", FAN), trigger=OFF), None, [(62, FAN, "on", "a")], [1]),
    (30, [], [{"delay": 60}, act("switch.turn_on", FAN)],
     [(2.1, "script.slow", "on", ""), (62, FAN, "on", ""), (62.1, "script.slow", "off", None)], [1]),
    (56, [], [{"delay": 60}, act("switch.turn_on", FAN)],  # The next words come 62 seconds in.
     [(2.1, "script.slow", "on", ""), (63, FAN, "on", ""), (63.1, "script.slow", "off", None)], [1, 2]),
    (30, automated({"delay": 40}, act("switch.turn_on", FAN), trigger=OFF), [{"delay": 60}],  # Turn 2's script waits.
     [(37, "script.slow", "on", "2"), (42, FAN, "on", "a"), (97, "script.slow", "off", None)], [1]),
    (300, automated(act("light.turn_on", LAMP, brightness=50)), None, [(62, LAMP, "on", "a", {"brightness": 50})], [1]),
    (300, [], [act("light.turn_on", LAMP, brightness=90), {"delay": 60}, act("light.turn_on", LAMP, brightness=50)],
     [(2.1, "script.slow", "on", ""), (2.2, LAMP, "on", "", {"brightness": 90}), (62, LAMP, "on", "", {"brightness": 50}),
      (62.1, "script.slow", "off", None)], [1]),
    (300, automated({"wait_for_trigger": [{"trigger": "state", "entity_id": MOTION, "to": "off"}]},
                    act("switch.turn_on", FAN), trigger=OFF), None,
     [(180, MOTION, "off", None), (180.1, FAN, "on", "a")], [1, 2]),
    (300, automated(act("switch.turn_on", PUMP)), None, [(62, PUMP, None, "a")], [1]),
    (0, [], [{"delay": 6.5}, act("switch.turn_on", FAN)],  # The next words come 6 seconds in.
     [(2.1, "script.slow", "on", ""), (8.6, FAN, "on", ""), (8.7, "script.slow", "off", None)], [1]),
    (30, [], [{"delay": 40}, act("switch.turn_off", TARGET)],
     [(2.1, "script.slow", "on", ""), (37, TARGET, "on", "2"), (42.2, TARGET, "off", ""),
      (42.3, "script.slow", "off", None)], [1]),
    (300, [], None, [(2.1, EVENING, "2026-03-01T06:00:12+00:00", ""), (2.2, FAN, "on", "")], [1, 2]),
    (300, [], None, [(2.1, TARGET, "on", "a")], None),
], ids=["there and back, for a minute", "a script run, for a minute", "for a minute, after what it set off",
        "for a minute, past the next words", "a wait, past the next words", "a script's wait, past the next words",
        "a script's wait, as the next words come", "a wait, over as the next turn's goes on", "a setting, for a minute",
        "a setting, set again after a wait", "waits for motion", "one that fails, for a minute",
        "a short wait, past the next words", "a wait, over after the next request did the opposite",
        "a scene", "put back by an automation gone since"])
@pytest.mark.parametrize("call_log, sentence", [(True, False), (False, False), (True, True)],
                         ids=["", "no call log", "by a sentence's automation"])
@pytest.mark.asyncio
async def test_what_a_request_does_late_is_its_own_whenever_it_comes(
        hass, monkeypatch, effect_guards, provider, gap, automations, steps, changes, said, call_log, sentence):
    """Assist switches the relay off, after running the household's script or scene in some, and that does more later:
    before the next words, after them, or after the last reply. The replay does the same, as that request's doing
    (DETAILS P6.6.1), and ends as the conversation did. So does a test of a change, which says turn 2, where the person
    wants the fan off again, only if it's on by then (said: its turns). A home that has since put back what the request
    did at once (None) isn't reproduced. All the same where an automation of today's home listens for turn 1's words,
    and does what Assist did (sentence)."""
    record = conversation(timedelta(seconds=gap))
    for entity_id, state in ((FAN, "off"), (PUMP, "off"), (MOTION, "on"), ("script.slow", "off")):
        device(record, entity_id, state)
    device(record, LAMP, "on", brightness=255, supported_color_modes=["brightness"], color_mode="brightness")
    device(record, EVENING, "unknown")
    for turn in record["turns"]:
        turn["source"]["scenes"] = [{"id": "evening", "name": "Evening", "entities": {FAN: "on"}}]
        turn["source"]["entities"][EVENING] |= {"platform": "homeassistant", "unique_id": "evening"}
    at_home(record, *changes, call_log=call_log or None in (state for _, _, state, *_ in changes))
    names = {"script.slow": "Slow", EVENING: "Evening", TARGET: "Fixture relay"}
    asks = {by: e for _, e, state, by, *_ in changes if by == "2" or state and by == "" and e in names and e != TARGET}
    on = {by: [call("intent__HassTurnOn", name=names[e])] for by, e in asks.items()}
    says = [*relay_off(*on.get("", [])), *([on["2"]] if "2" in on else []), [{"type": "text", "text": "Ok."}]]
    if sentence:
        heard(record)
        automations, says = [*automations, {"id": "said", "alias": "Said", "triggers": [
            {"trigger": "conversation", "command": ["toggle the fixture relay"]}], "actions": [
            *[act(f"{e.split('.')[0]}.turn_on", e) for by, e in asks.items() if not by],
            act("switch.turn_off", TARGET)]}], says[2:]
    found, _ = await replayed(hass, monkeypatch, record, deepcopy(says), through=2, automations=automations,
                              scripts=steps and {"slow": {"alias": "Slow", "sequence": steps}})
    assert found["status"] == ("reproduced" if said else "not_reproducible"), found.get("error")
    if said:
        plan, today = await simulate.planned(hass, record)
        goals = measures.goals_of({"turns": 2, "goals": [
            {"turn": n, "summary": f"{e} off", "kind": "state", "entity_id": e, "state": "off", "serves": serves}
            for n, e, serves in ((1, TARGET, None), (2, FAN, 1))]})
        provider.blocks = says
        test = await simulate.Trial(hass, simulate.after_plan(plan, {}, goals), record, today, goals=goals).run()
        assert (test["status"], test["said"]) == ("done", said), test.get("error")
        if any(e == FAN and seconds > gap + 10 for seconds, e, *_ in changes):  # In turn 2, though it isn't said.
            assert {c["during_turn"] for c in test["steps"][0]["changes"] if c["entity_id"] == FAN} == {2}
        last = {e: (state, by) for _, e, state, by, *_ in changes}
        ends = {e: [(state, BY_ASSISTANT)] if state else [] for e, (state, by) in last.items()
                if by is not None and e != EVENING}  # Its state is when it was used.
        for did in (found["steps"], test["steps"]):
            home = measures.replay_view(recording_turns(record), SessionView(record), did)
            assert {e: [(c["new"], c["by"]) for c in home.changes.get(e, [])[-1:]] for e in ends} == ends
    assert effect_guards == []


@pytest.mark.parametrize("gap, automations, steps, changes, asked, met", [
    (100, automated({"delay": 60}, act("switch.turn_off", FAN), trigger={**OFF, "entity_id": MOTION}), None,
     [(90, MOTION, "off", None), (90.1, "automation.a", "on", "else", {"last_triggered": "2026-03-01T06:01:40+00:00"}),
      (107, FAN, "on", "2"), (150.1, FAN, "off", "else")], (FAN, "on"), "unmet"),
    (300, [], None, [(50, TARGET, "on", None), (307, TARGET, "off", "2")], (TARGET, "off"), "met"),
    (300, [], [{"delay": 60}, act("text.set_value", "text.sign", value="{{ now().isoformat() }}")],
     [(2.1, "script.slow", "on", ""), (62, "text.sign", "2026-03-01T06:01:12+00:00", ""),
      (62.1, "script.slow", "off", None), (307, FAN, "on", "2")], (FAN, "on"), "met"),
    (300, automated(act("switch.turn_on", PUMP)), None, [(62, FAN, "on", "a")], (FAN, "on"), None),
    (100, automated({"delay": 120}, act("switch.turn_off", FAN), trigger=OFF), None,
     [(2.1, "automation.a", "on", "a", {"current": 1}), (107, FAN, "on", "2"),
      (122, "automation.a", "on", None, {"current": 0}), (130, FAN, "off", None)], (FAN, "on"), "unmet"),
    (300, automated(act("media_player.media_pause", TV), trigger={**OFF, "entity_id": SATELLITE, "to": "listening"}),
     None, [(304, TV, "paused", "2a"), (307, FAN, "on", "2")], (FAN, "on"), "met"),
    (300, [], None, [(304, PUMP, "on", "2"), (307, FAN, "on", "2")], (FAN, "on"), "met"),
    (300, [], None, [(307, TARGET, None, "run")], (TARGET, "on"), "unmet"),
    (100, automated({"delay": 120}, act("switch.turn_on", PUMP), trigger=OFF), None,
     [(107, TARGET, "on", "run"), (122, PUMP, "on", "a")], (TARGET, "on"), "met"),
], ids=["someone's automation, waiting as the next words come", "undone by someone, and asked again",
        "a late step that writes the time", "a late step gone since",
        "an automation, waiting as the next words come, and a fan slow to say it's off",
        "the TV paused as a satellite listens", "an automation's run that acts, then asks",
        "one automation's run that asks both, the second failing",
        "one automation's run that asks both, what the first set off waiting"])
@pytest.mark.asyncio
async def test_a_change_that_does_nothing_is_never_better(hass, monkeypatch, effect_guards, gap, automations, steps,
                                                          changes, asked, met):
    """Assist switches the relay off, and in turn 2 is asked for something more (asked), met by the conversation's end
    or not. With an unrelated switch exposed it goes as it does without, whoever set off what goes on meanwhile
    (DETAILS P6.2), and whatever came of turn 2's request before its words (P6.6.1). A home that no longer comes to it
    (None) isn't tested."""
    record = conversation(timedelta(seconds=gap))
    for entity_id, state in ((FAN, "off"), (PUMP, "off"), (MOTION, "on"), ("script.slow", "off"),
                             ("automation.a", "on"), ("text.sign", "-"), (PORCH, "off"), (TV, "playing")):
        device(record, entity_id, state)
    for turn in at_home(record, *changes)["turns"]:
        turn["source"]["exposure"][PORCH] = False
        turn["source"].update(automations=deepcopy(automations), scripts={
            "slow": {"alias": "Slow", "sequence": deepcopy(steps)}} if steps else {})
    record["last_activity"] = (START + timedelta(seconds=gap + 300)).isoformat()
    _, client, runtime = await setup(hass, monkeypatch, record)
    entity_id, state = asked
    again = call(f"intent__HassTurn{state.capitalize()}", name="Fixture fan" if entity_id == FAN else "Fixture relay")
    says = {record["turns"][0]["user"]["content"]: relay_off(
                *[call("intent__HassTurnOn", name="Slow")] if steps else [])[0],
            record["turns"][1]["user"]["content"]: [again]}

    async def reply(body):  # As at home, whichever turns are said.
        return says.get(str(body["messages"][-1]["content"])) or [{"type": "text", "text": "Done."}]
    client.reply = reply
    goals = measures.goals_of({"turns": 2, "goals": [
        {"turn": 1, "summary": "Relay off", "kind": "state", "entity_id": TARGET, "state": "off"},
        {"turn": 2, "summary": "And this", "kind": "state", "entity_id": entity_id, "state": state,
         "serves": 1 if asked == (TARGET, "off") else None}]})
    nothing = {"title": "Nothing", "changes": [{"kind": "registry", "entity_id": PORCH, "expose": True}]}
    if met is None:
        with pytest.raises(simulate.Untestable, match="Tried 3 times without the change"):
            await run(hass, runtime, goals, nothing)
    else:
        test = await run(hass, runtime, goals, nothing)
        assert not test["validated"] and test["after"]["goals"]["2:1"] == met
        without, with_it = ((*(test[k][same] for same in ("goals", "turns_per_root_goal")),
                             [s["entity_id"] for s in test[k]["side_effects_left"]]) for k in ("before", "after"))
        assert with_it == without
    assert effect_guards == []


@pytest.mark.asyncio
async def test_a_replay_goes_as_it_went_though_devices_only_assists_results_name_moved_by_themselves(
        hass, monkeypatch, effect_guards):
    """Assist turns the relay off, and its results name four more devices as done, which then move by themselves: a
    sensor's power drops, a TV goes offline 4 seconds later, a motion sensor sees someone after 20, and 40 seconds after
    the reply someone presses the wall switch of a fan that was on. Asked again, Assist turns the fan on."""
    tv, motion, record = "media_player.tv", "binary_sensor.motion", conversation(timedelta(minutes=20))
    success = record["chat_log"]["content"][3]["result"]["data"]["data"]["success"]

    def moves(entity_id, seconds, old, new, context):
        kept = record["turns"][0]["source"]["states"][entity_id]
        record["state_changes"].append({
            "entity_id": entity_id, "at": (START + timedelta(seconds=seconds)).isoformat(),
            "old": {**kept, "state": old}, "new": {**kept, "state": new, "context": context}})
    for entity_id, seconds, old, new, more in (
            (POWER, 2.5, "12", "0", {"unit_of_measurement": "W"}), (tv, 6, "idle", "unavailable", {}),
            (motion, 22, "off", "on", {}), (FAN, 44, "on", "off", {})):
        device(record, entity_id, old, **more)
        success.append({"name": entity_id, "type": "entity", "id": entity_id})
        moves(entity_id, seconds, old, new, ITSELF)
        for turn in record["turns"][1:]:
            turn["source"]["states"][entity_id]["state"] = new
    moves(FAN, 20 * 60 + 7, "off", "on", record["turns"][1]["prepared"]["context"]["context"])
    record["state_changes"].sort(key=lambda c: c["at"])
    fan_on = call("intent__HassTurnOn", name="Fixture fan", domain=["switch"])
    found, _ = await replayed(hass, monkeypatch, record, [
        *relay_off(fan_on), [fan_on], [{"type": "text", "text": "Ok."}]], through=2)
    assert [[(t["entity_id"], t["new"]) for t in s["recorded_transitions"]] for s in found["steps"]] == [
        [(TARGET, "off")], [(FAN, "on")]]
    assert found["status"] == "reproduced" and effect_guards == []
    assert by(record, POWER, tv, motion, FAN) == [NOBODY, *[BY_ASSISTANT] * 4]  # As the roles read it.


@pytest.mark.asyncio
async def test_an_automation_that_runs_by_itself_is_never_assists_on_a_device_assist_found_as_asked(
        hass, monkeypatch, effect_guards):
    """Assist turns on the fan, which is on already, and runs a script that waits; the household's automation turns the
    fan off at its time meanwhile."""
    record = exposed(conversation(timedelta(minutes=20)), "script.slow")
    device(record, FAN, "on")
    nightly = {"id": "nightly", "alias": "Nightly", "triggers": [at(START + timedelta(minutes=2))],
               "actions": [act("switch.turn_off", FAN)]}
    found, _ = await replayed(hass, monkeypatch, record, [
        [call("intent__HassTurnOn", name="Fixture fan", domain=["switch"]), call("script__slow")],
        [{"type": "text", "text": "It's on."}]], through=1, scripts=slowly(), automations=[nightly])
    [step] = found["steps"]
    assert FAN in happened.succeeded(calls_in(step["output"])[0])
    assert [(c["new"], c["by"]) for c in step["changes"] if c["entity_id"] == FAN] == [("off", NOBODY)]
    assert effect_guards == []


@pytest.mark.asyncio
async def test_a_replays_follow_on_may_come_a_turn_later(hass, monkeypatch, effect_guards):
    """Assist turns the relay off, and 8 seconds in, during turn 2, the relay's own light goes off by itself."""
    record = exposed(conversation(), "script.moment")  # Its turns are 6 seconds apart.
    light = "switch.relay_light"
    device(record, light, "on", on="relay-device")
    for turn in record["turns"]:
        turn["source"]["entities"][TARGET]["device_id"] = "relay-device"
    itself = {"id": "itself", "alias": "Itself", "triggers": [at(START + timedelta(seconds=8))],
              "actions": [act("switch.turn_off", light)]}
    found, _ = await replayed(hass, monkeypatch, record, [
        *relay_off(), [call("script__moment")], [{"type": "text", "text": "Ok."}]], through=2, automations=[itself],
        scripts={"moment": {"alias": "Moment", "sequence": [{"delay": "00:00:04"}]}})
    assert [(s["turn"], c["by"]) for s in found["steps"] for c in s["changes"] if c["entity_id"] == light] == [
        (2, BY_FOLLOW_ON)]
    assert effect_guards == []


@pytest.mark.asyncio
async def test_a_volume_turned_up_is_assists_where_home_assistants_result_says_so(hass, monkeypatch, effect_guards):
    """Home Assistant's relative volume intent passes no context on. Up to 2026.11 its result names no player either,
    and who turned it up can't be told; since 2026.12 it does (home-assistant/core#193344)."""
    player, record = "media_player.study", conversation(timedelta(minutes=20))
    device(record, player, "playing", volume_level=0.3, supported_features=4)
    offered(record, "media_player__HassSetVolumeRelative")
    found, _ = await replayed(hass, monkeypatch, record, [
        [*relay_off()[0], call("media_player__HassSetVolumeRelative", name="Study", volume_step="up")],
        [{"type": "text", "text": "Done."}]], through=1)
    [step] = found["steps"]
    listed = player in set().union(*(happened.succeeded(c) for c in calls_in(step["output"])))
    [change] = [c for c in step["changes"] if c["entity_id"] == player]
    assert change["attributes_changed"]["volume_level"] == [0.3, 0.4]
    assert change["by"] == (BY_ASSISTANT if listed else NOBODY) and effect_guards == []
