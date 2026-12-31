"""Facts from HA's own engine about a hypothesis: implementation, regressions, capabilities."""

import asyncio

import pytest

from recordings import SCRIPT, TARGET, make_recording, recorded_today, relay_renamed
from custom_components.assist_improver.evidence import Evidence, capabilities, goal_targets, replay_calls
from custom_components.assist_improver.exploration import SessionView
from custom_components.assist_improver.hypotheses import Sessions

# Today's setup: the home as the conversation found it, with the household's press script.
TODAY = recorded_today(make_recording(), scripts={"fixture_press": {"alias": "Fixture press", "sequence": [
    {"action": "switch.turn_off", "target": {"entity_id": TARGET}}, {"action": "switch.turn_on", "target": {"entity_id": TARGET}}]}},
    automations=[])


def sessions():
    record = make_recording()
    analysis = {"recording_id": record["id"], "extra_turns": [2, 3], "goals": [
        {"turn": 1, "summary": "Press the relay", "kind": "sequence", "entity_id": TARGET, "states": ["off", "on"]}]}
    return Sessions([analysis], [SessionView(record)]), record


def hypothesis(*changes):
    return {"title": "t", "cause": "c", "expected": "e", "support": [], "conflicts": [],
            "goals": [{"session": "synthetic-recording", "goal_turn": 1}], "changes": list(changes)}


def script(object_id, *sequence, alias=None):
    """A new script, in Home Assistant's own format."""
    return {"kind": "script", "id": object_id, "config": {"alias": alias or object_id, "sequence": list(sequence)}}


def act(service, entity_id=TARGET):
    return {"action": service, "target": {"entity_id": entity_id}}


PRESS = script("press_the_relay", act("switch.turn_off"), act("switch.turn_on"), {"stop": "Pressed."},
               alias="Press the relay")


@pytest.mark.asyncio
async def test_a_script_is_run_from_the_goals_starting_state(hass, effect_guards):
    found, _ = sessions()
    facts = await Evidence(found, TODAY).implementation(hypothesis(PRESS), Evidence(found, TODAY).setup(hypothesis(PRESS)))
    alone = facts[0]["each_script_alone"][0]
    assert facts[0]["reaches_goal"] and facts[0]["reached_by"] == ["script.press_the_relay"]
    assert alone["loads"] and alone["goal_devices"][0]["went_through"] == ["off", "on"] and alone["runs"][0]["devices_changed"]
    wrong = script("press_the_relay", act("switch.turn_on"))  # Only "on": not a press.
    facts = await Evidence(found, TODAY).implementation(hypothesis(wrong), Evidence(found, TODAY).setup(hypothesis(wrong)))
    assert facts[0]["each_script_alone"][0]["runs"] and facts[0]["reaches_goal"] is False and effect_guards == []


@pytest.mark.asyncio
async def test_what_the_home_does_by_itself_while_a_script_runs_is_never_the_scripts(hass, effect_guards):
    """The household's automation turns the relay off each second, on its own: a script that only waits meanwhile
    changed nothing, and doesn't reach the goal of having it off."""
    record = make_recording()
    itself = {"id": "each_second", "alias": "Each second", "actions": [act("switch.turn_off")],
              "triggers": [{"trigger": "time_pattern", "seconds": "/1"}]}
    analysis = {"recording_id": record["id"], "extra_turns": [2, 3], "goals": [
        {"turn": 1, "summary": "Relay off", "kind": "state", "entity_id": TARGET, "state": "off"}]}
    evidence = Evidence(Sessions([analysis], [SessionView(record)]),
                        recorded_today(record, scripts={}, automations=[itself]))
    waits = hypothesis(script("waits", {"delay": {"milliseconds": 1500}}))
    [fact] = await evidence.implementation(waits, evidence.setup(waits))
    [alone] = fact["each_script_alone"]
    assert alone["goal_devices"][0]["now"] == "off"  # The automation ran.
    assert fact["reaches_goal"] is False and effect_guards == []
    assert alone["runs"] == [{"script": "script.waits", "devices_changed": ["script.waits: off→on",
                                                                            "script.waits: on→off"]}]


@pytest.mark.asyncio
async def test_a_script_that_sets_the_home_going_for_ever_is_stopped_and_said_so(hass, effect_guards, monkeypatch):
    """An automation toggles the relay whenever it changes, so a script turning it off never stops acting."""
    from custom_components.assist_improver import evidence as module
    monkeypatch.setattr(module, "GAP_SECONDS", 3)  # Real seconds it gets.
    record = make_recording()
    again = {"id": "again", "alias": "Again", "mode": "queued", "actions": [act("switch.toggle")],
             "triggers": [{"trigger": "state", "entity_id": TARGET}]}
    evidence = Evidence(sessions()[0], recorded_today(record, scripts={}, automations=[again]))
    off = hypothesis(script("a_off", act("switch.turn_off")))
    async with asyncio.timeout(60):
        [fact] = await evidence.implementation(off, evidence.setup(off))
    [run] = fact["each_script_alone"][0]["runs"]
    assert "3 s of running it here" in run["error"] and f"{TARGET}: on→off" in run["devices_changed"]
    assert effect_guards == []


@pytest.mark.asyncio
async def test_a_script_reaches_a_goal_through_the_automations_it_sets_off(hass, effect_guards):
    """The script turns the relay off, one automation then turns the lamp on, and another, on that, rings the bell: all
    the script's. Two scripts checked together each say what they did and said themselves."""
    record, speaker = with_lamp_and_bell(), "media_player.fixture_speaker"
    for turn in record["turns"]:
        turn["source"]["states"][speaker] = {
            "entity_id": speaker, "state": "idle", "attributes": {"supported_features": 512}}  # It plays media.
    says = lambda words: {**act("media_player.play_media", speaker), "data": {  # noqa: E731
        "media_content_type": "music", "media_content_id": f"media-source://tts/fixture?message={words}"}}
    follow = lambda name, entity_id, to, *actions: {  # noqa: E731
        "id": name, "alias": name, "actions": list(actions),
        "triggers": [{"trigger": "state", "entity_id": entity_id, "to": to}]}
    today = recorded_today(record, scripts={}, automations=[
        follow("one", TARGET, "off", act("light.turn_on", LAMP)), follow("two", LAMP, "on", act("button.press", BELL))])
    lamp = {"turn": 1, "summary": "Lamp on", "kind": "state", "entity_id": LAMP, "state": "on"}
    ring = {"turn": 1, "summary": "Ring", "kind": "action", "outcome": "command", "entity_ids": [BELL]}
    relay = {"turn": 1, "summary": "Press", "kind": "sequence", "entity_id": TARGET, "states": ["off", "on"]}

    async def fact(goals, *scripts):
        analysis = {"recording_id": record["id"], "extra_turns": [], "goals": goals}
        evidence = Evidence(Sessions([analysis], [SessionView(record)]), today)
        [found] = await evidence.implementation(hypothesis(*scripts), evidence.setup(hypothesis(*scripts)))
        return found
    off = script("a_off", act("switch.turn_off"), says("Off"))
    on = script("b_on", act("switch.turn_on"), says("On"))
    found = await fact([lamp, ring], off)
    changed = found["each_script_alone"][0]["runs"][0]["devices_changed"]
    assert found["reaches_goal"] and f"{LAMP}: off→on" in changed and any(c.startswith(BELL) for c in changed)
    together = (await fact([relay], off, on))["together"]
    assert together["reaches_goal"] and [
        (r["script"], [c for c in r["devices_changed"] if c.startswith(TARGET)], r["spoken"])
        for r in together["runs"]] == [("script.a_off", [f"{TARGET}: on→off"], [f"'Off' on {speaker}"]),
                                       ("script.b_on", [f"{TARGET}: off→on"], [f"'On' on {speaker}"])]
    assert effect_guards == []


@pytest.mark.asyncio
async def test_a_goals_device_whose_entity_id_changed_since_is_checked_under_its_new_one(hass, effect_guards):
    """Code's checks look devices up in today's setup (DETAILS P6.9): the relay's entity ID was changed since the
    conversation, so a script pressing it under its new one reaches the goal, which named the old one (P6.2.4)."""
    workshop = "switch.workshop_relay"
    record, home = relay_renamed(make_recording(), workshop)
    today = recorded_today(record, **home, scripts={}, automations=[])
    analysis = {"recording_id": record["id"], "extra_turns": [2, 3], "goals": [
        {"turn": 1, "summary": "Press the relay", "kind": "sequence", "entity_id": TARGET, "states": ["off", "on"]}]}
    found = Sessions([analysis], [SessionView(record)])
    press = script("press_the_relay", act("switch.turn_off", workshop), act("switch.turn_on", workshop))
    evidence = Evidence(found, today)
    facts = await evidence.implementation(hypothesis(press), evidence.setup(hypothesis(press)))
    assert facts[0]["reaches_goal"] and facts[0]["goal_devices_wanted"] == [
        {"kind": "sequence", "entity_id": workshop, "states": ["off", "on"]}] and effect_guards == []


LAMP, BELL = "light.fixture_lamp", "button.fixture_bell"


def with_lamp_and_bell():
    """make_recording with a colour lamp (off) and a button in every turn's home."""
    record = make_recording()
    for turn in record["turns"]:
        source = turn["source"]
        source["states"] |= {
            LAMP: {"entity_id": LAMP, "state": "off", "attributes": {
                "friendly_name": "Fixture lamp", "supported_color_modes": ["hs"], "color_mode": None}},
            BELL: {"entity_id": BELL, "state": "unknown", "attributes": {"friendly_name": "Fixture bell"}}}
        source["entities"] |= {LAMP: {"name": "Fixture lamp", "aliases": [None], "area_id": "fixture_area"},
                               BELL: {"name": "Fixture bell", "aliases": [None], "area_id": "fixture_area"}}
        source["exposure"] |= {LAMP: True, BELL: True}
    return record


@pytest.mark.asyncio
async def test_the_implementation_check_compares_a_goals_whole_target_and_an_action(hass, effect_guards):
    """Each goal the check can compare, read as the analysis reads it: a state goal's settings (a colour asked
    as rgb, met as the lamp shows it in hue and saturation; a brightness as a percentage) and a button press, met by a
    call that reached it."""
    record = with_lamp_and_bell()
    today = recorded_today(record, scripts={}, automations=[])
    analysis = {"recording_id": record["id"], "extra_turns": [], "goals": [
        {"turn": 1, "summary": "Lamp red at half", "kind": "state", "entity_id": LAMP, "state": "on",
         "attributes": {"rgb_color": [255, 0, 0], "brightness_pct": 50}},
        {"turn": 1, "summary": "Ring the bell", "kind": "action", "outcome": "command", "entity_ids": [BELL]}]}
    found = Sessions([analysis], [SessionView(record)])
    red = {"action": "light.turn_on", "target": {"entity_id": LAMP}, "data": {"hs_color": [0, 100], "brightness": 128}}
    ring = act("button.press", BELL)
    evidence = Evidence(found, today)
    right = hypothesis(script("lamp_and_bell", red, ring))
    facts = await evidence.implementation(right, evidence.setup(right))
    lamp, bell = facts[0]["goal_devices_wanted"]
    assert lamp == {"kind": "state", "entity_id": LAMP, "state": "on",
                    "attributes": {"rgb_color": [255, 0, 0], "brightness_pct": 50}}
    assert bell == {"kind": "action", "outcome": "command", "entity_ids": [BELL]}
    checked = facts[0]["each_script_alone"][0]["goal_devices"]
    assert facts[0]["reaches_goal"] and [c["reached"] for c in checked] == [True, True]
    assert checked[0]["now"] == "on" and checked[0]["settings_now"]["brightness"] == 128
    plain = {"action": "light.turn_on", "target": {"entity_id": LAMP}}  # On, but not red; and the bell not rung.
    wrong = hypothesis(script("lamp_and_bell", plain))
    facts = await evidence.implementation(wrong, evidence.setup(wrong))
    assert [c["reached"] for c in facts[0]["each_script_alone"][0]["goal_devices"]] == [False, False]
    assert facts[0]["reaches_goal"] is False and effect_guards == []


def test_the_implementation_check_compares_the_whole_goal_its_parts_and_a_repair_too():
    """A script is checked for reaching the goal (DETAILS P6.9): every world-state goal at the goal's turn, its parts
    too (a car's cabin warmed, with its defrost on as part of it), and at a turn that repairs an earlier one's side
    effect, the repair; never what only reacts to a goal (asking again, an objection)."""
    analysis = {"goals": [
        {"turn": 1, "summary": "Warm the car", "kind": "state", "entity_id": "climate.car_cabin", "state": "heat"},
        {"turn": 1, "summary": "Defrost on", "kind": "state", "entity_id": "switch.car_defrost", "state": "on",
         "serves": 1},
        {"turn": 2, "summary": "Asked again", "kind": "step", "serves": 1},
        {"turn": 3, "summary": "Seat heater back off", "kind": "state", "entity_id": "switch.car_seat_heater",
         "state": "off", "serves": 1},
        {"turn": 3, "summary": "Don't touch the seats", "kind": "conduct", "about": 1, "quote": "Not the seats.",
         "serves": 1}]}
    assert [(g["entity_id"], g["state"]) for g in goal_targets(analysis, 1)] == [
        ("climate.car_cabin", "heat"), ("switch.car_defrost", "on")]
    assert goal_targets(analysis, 2) == []
    assert [(g["entity_id"], g["state"]) for g in goal_targets(analysis, 3)] == [("switch.car_seat_heater", "off")]


@pytest.mark.asyncio
async def test_the_capability_probe_gets_a_device_renamed_since_under_its_entity_id_today(monkeypatch):
    """What Assist can do with each device in open friction is tried in today's setup (DETAILS P6.9): the analysis
    names the relay by its entity ID then, changed since, so the probe tries it under its new one (P6.2.4)."""
    from custom_components.assist_improver import evidence
    from custom_components.assist_improver.proposal import as_today
    workshop = "switch.workshop_relay"
    record, home = relay_renamed(make_recording(), workshop)
    today = recorded_today(record, **home, scripts={}, automations=[])
    analysis = {"recording_id": record["id"], "extra_turns": [2, 3], "goals": [
        {"turn": 1, "summary": "Press the relay", "kind": "sequence", "entity_id": TARGET, "states": ["off", "on"]}]}
    found = Sessions([analysis], [SessionView(record)])
    found.household, found.today = SessionView(as_today(record, today["home"])), today  # As proposal.window has it.
    probed = []

    async def capabilities(recording, entity_ids, today):
        probed.append(entity_ids)
        return {}
    monkeypatch.setattr(evidence, "capabilities", capabilities)
    await found.load_evidence()
    assert probed == [[workshop]]
    assert [d["entity_id"] for d in found.devices_in_friction()] == [workshop]


@pytest.mark.asyncio
async def test_a_new_alias_is_matched_by_has_own_name_matching(hass, effect_guards):
    found, _ = sessions()
    evidence = Evidence(found, TODAY)
    alias = {"kind": "registry", "entity_id": TARGET, "aliases": ["Garage door"]}
    facts = await evidence.implementation(hypothesis(alias), evidence.setup(hypothesis(alias)))
    assert facts == [{"alias_for": TARGET, "matches": {"Garage door": [TARGET]}, "ambiguous": []}]


@pytest.mark.asyncio
async def test_recorded_calls_replay_and_changed_resolutions_are_signals(hass, effect_guards):
    found, record = sessions()
    calls = await replay_calls(record, TODAY)
    said = lambda n, *on: {"answered_by": "the AI", "acted_on": [*on],  # noqa: E731 - no model is asked: as at home.
                           "says": f"Recorded response {n}."}
    assert [what.get("tool") or came for _, what, came in calls] == [
        said(1, TARGET), "intent__HassTurnOff", said(2), said(3, TARGET), "intent__HassTurnOn", said(4, TARGET),
        "intent__HassTurnOff", "intent__HassTurnOn"]
    assert calls[1][2]["acted_on"] == [TARGET]
    evidence = Evidence(found, TODAY)
    hiding = hypothesis({"kind": "registry", "entity_id": TARGET, "expose": False})  # Hiding the relay breaks them.
    report = await evidence.check(hiding)
    changed = report["resolution_signals"]["resolving_differently"]
    assert len(changed) == 4 and changed[0]["before"]["acted_on"] == [TARGET] and "error" in changed[0]["after"]
    same = await evidence.check(hypothesis({"kind": "preference", "text": "Be brief.", "for": "everyone"}))
    assert "note" in same["resolution_signals"] and effect_guards == []


@pytest.mark.asyncio
async def test_a_drafts_check_shows_every_signal_every_changed_line_and_what_assist_reads_whole(hass, monkeypatch):
    """No check cuts what it shows: a result too large to send whole is browsed (DETAILS P7.6.13.1)."""
    from custom_components.assist_improver import evidence as module
    found, _ = sessions()
    checking = Evidence(found, TODAY)
    lines = [f"- line {n}" for n in range(40)]

    async def replaying(recording, today, setup=None):
        said = "\n".join(f"{line}{' now' if setup else ''}" for line in lines)
        return [(turn, {"tool": "homeassistant__GetLiveContext", "args": {}}, {"result": said}) for turn in range(1, 21)]
    monkeypatch.setattr(module, "replay_calls", replaying)
    signals = await checking.resolution_signals({"changed": True}, dict.fromkeys(found.briefs, 1))
    changed = signals["resolving_differently"]
    assert len(changed) == signals["count"] == 20 and "more" not in signals
    assert all(len(c["result_lines_changed"]) == 80 for c in changed)
    long = "You are the household's assistant. " * 200
    monkeypatch.setattr(found, "with_targets", lambda changes: changes, raising=False)
    monkeypatch.setattr(found, "assistants", lambda: {"plain": {"name": "Plain", "replayable": "abc"}}, raising=False)
    monkeypatch.setattr(found, "edited", lambda target, changes: (long, []), raising=False)

    async def render(hass, target, template):
        return {"rendered": template}
    monkeypatch.setattr(found, "render", render, raising=False)
    [fact] = await checking.instructions(hypothesis({"kind": "assistant", "target": "plain", "text": "Be brief."}))
    assert len(long) > 2000 and fact["assist_reads"] == long


@pytest.mark.asyncio
async def test_capabilities_come_from_what_ha_carries_out(hass, effect_guards):
    _, record = sessions()
    found = await capabilities(record, [TARGET, SCRIPT], TODAY)
    tools = {c["tool"] for c in found[TARGET]["assist_can"]}
    assert {"intent__HassTurnOn", "intent__HassTurnOff"} <= tools and found[TARGET]["exposed"]
    assert found[SCRIPT] == {"exposed": False, "assist_can": []} and effect_guards == []


@pytest.mark.asyncio
async def test_alternative_scripts_are_judged_alone_so_order_never_decides(hass, effect_guards):
    found, _ = sessions()
    on_only = script("a_relay_on", act("switch.turn_on"))
    evidence = Evidence(found, TODAY)
    both = hypothesis(PRESS, on_only)  # "A relay on" sorts first; alone, PRESS still reaches the goal.
    facts = await evidence.implementation(both, evidence.setup(both))
    assert facts[0]["reaches_goal"] and facts[0]["reached_by"] == ["script.press_the_relay"] and "together" not in facts[0]

