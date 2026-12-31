"""Each call of a turn's log keeps the error it ended in itself (DETAILS P8.2.10), recorded through Home Assistant's
real chat log, tools and actions while the AI's answer streams (voice_home): Home Assistant runs a tool as soon as its
call comes, before its chat log says a tool was called, several at once, and answers for some before they're done."""

import asyncio
import gc
import math

import pytest
from homeassistant.components.climate import (DATA_COMPONENT as THERMOSTATS, ClimateEntity, ClimateEntityFeature,
                                               HVACMode)
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.components.humidifier import DATA_COMPONENT, HumidifierEntity
from homeassistant.components.vacuum import DATA_COMPONENT as VACUUMS, StateVacuumEntity, VacuumEntityFeature
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from recordings import bind_agent, before, prepared_recording, replay
from voice_home import home  # noqa: F401 - home is a fixture.
from custom_components.assist_improver.digest import requests_of

ASKED = "tell me a joke"  # Nothing Home Assistant answers itself: the AI's.
DESK, HALL, PORCH = (("intent__HassTurnOn", {"name": f"{room} lamp"}) for room in ("Desk", "Hall", "Porch"))
ALL = ("intent__HassTurnOn", {"name": "all", "domain": ["light"]})
NO_SUCH = ("intent__HassTurnOn", {"name": "Moon lamp"})
STORY = ("script__story", {})
SILENT = ("light.turn_on", "light.porch_lamp", "The lamp didn't answer", "HomeAssistantError")


def failed(turn):
    """The calls of a turn's log that keep an error: (action, on what, its words, its type)."""
    return [(a["action"], *a["data"].get("entity_id", ()), a["error"], a["error_type"]) for a in turn["actions"]
            if "error" in a]


async def answered(home, *calls):
    """The turn the AI answers with these rounds of tool calls."""
    home.ai.calls = calls
    await home.said(ASKED)
    return (await home.recording())["turns"][-1]


async def story(home, *steps):
    """The household's script, of these steps: a lamp's name turns it on."""
    await home.has("script", {"story": {"alias": "Story time", "sequence": [turn_on(s) for s in steps]}})


def turn_on(step, **more):
    return {"action": "light.turn_on", "target": {"entity_id": f"light.{step}_lamp"}, **more} if isinstance(
        step, str) else step


@pytest.mark.asyncio
async def test_a_call_that_fails_while_the_answer_is_still_coming_keeps_its_error(home):
    """In a turn like the last too, which Home Assistant tells the recorder of only at its first answer."""
    home.jam("Porch lamp")
    assert [failed(await answered(home, PORCH)) for _ in range(2)] == [[SILENT]] * 2


@pytest.mark.asyncio
async def test_calls_made_at_once_each_keep_their_own_error(home):
    """A script's step the hall lamp refuses as invalid, a lamp that doesn't answer and one that comes on: each has its
    own words and type, so a replay fails the one the home failed (happened.at_home), and only that."""
    await story(home, "hall")
    home.jam("Hall lamp", ServiceValidationError("Not that bright"))
    home.jam("Porch lamp")
    assert failed(await answered(home, [STORY, PORCH, DESK])) == [
        ("light.turn_on", "light.hall_lamp", "Not that bright", "ServiceValidationError"), SILENT]


@pytest.mark.asyncio
async def test_a_tool_that_failed_with_nothing_called_is_no_calls_error(home):
    """One lamp of several doesn't answer, which Home Assistant tells the AI as done; then a name that matches
    nothing, beside a lamp that comes on: the porch lamp keeps its own error, and no lamp the name's."""
    home.jam("Porch lamp")
    assert failed(await answered(home, ALL, [DESK, NO_SUCH])) == [SILENT]


@pytest.mark.asyncio
async def test_a_call_that_fails_after_its_tool_was_told_done_keeps_its_error_and_home_assistant_logs_it(home):
    """Home Assistant waits a moment for a lamp, then tells the AI it's on. The lamp gives up only after its turn, and
    its call keeps the error. Home Assistant's log says it too, as it does without the recorder, and at once."""
    logged, gives_up = [], asyncio.Event()
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: logged.append(str(context["exception"])))

    async def slowly():
        await gives_up.wait()
        raise HomeAssistantError("The lamp didn't answer")
    home.lamps["Porch lamp"].before = slowly
    home.ai.calls = [PORCH]
    await home.said(ASKED)
    gc.disable()  # Which would let go of a call's task the recorder held on to.
    try:
        gives_up.set()
        await answered(home, [DESK, NO_SUCH])
        assert logged == ["The lamp didn't answer"]
    finally:
        gc.enable()
    assert [failed(t) for t in (await home.recording())["turns"]] == [[SILENT], []]


@pytest.mark.parametrize("steps", [
    [{"parallel": [turn_on("porch"), turn_on("hall")]}],  # At once, the one that worked last.
    [turn_on("porch", continue_on_error=True), "hall"]])  # Allowed to fail: the script goes on, and says nothing.
@pytest.mark.asyncio
async def test_a_scripts_failing_step_keeps_its_error_not_the_step_after_it_nor_the_script(home, steps):
    await story(home, *steps)
    home.jam("Porch lamp")
    assert failed(await answered(home, STORY)) == [SILENT]


@pytest.mark.asyncio
async def test_a_tool_that_makes_its_calls_itself_gives_the_one_that_failed_its_own_error(home):
    """Home Assistant's humidifier tool turns it on, then sets it, in the tool's own task, and tells the AI in words of
    its own what went wrong."""
    class Den(HumidifierEntity):
        _attr_name, _attr_should_poll, _attr_is_on = "Den humidifier", False, False

        async def async_turn_on(self, **kwargs):
            pass

        async def async_set_humidity(self, humidity):
            raise ServiceValidationError("Not that humid")
    await home.has("humidifier", [])
    await home.hass.data[DATA_COMPONENT].async_add_entities([Den()])
    async_expose_entity(home.hass, "conversation", "humidifier.den_humidifier", True)
    turn = await answered(home, ("humidifier__HassHumidifierSetpoint", {"name": "Den humidifier", "humidity": 60}))
    assert [(a["action"], a.get("error"), a.get("error_type")) for a in turn["actions"]] == [
        ("humidifier.turn_on", None, None),
        ("humidifier.set_humidity", "Not that humid", "ServiceValidationError")]


@pytest.mark.asyncio
async def test_a_call_a_tool_passes_no_context_on_to_is_its_turns_with_its_error(home):
    """Home Assistant's tool that sets a temperature: up to 2026.12 the call has a context of its own, which is the
    turn's too. From 2027.1 the tool passes the turn's on."""
    class Hall(ClimateEntity):
        _attr_name, _attr_should_poll, _attr_temperature_unit = "Hallway", False, "°C"
        _attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE
        _attr_hvac_mode, _attr_hvac_modes = HVACMode.HEAT, [HVACMode.HEAT]

        async def async_set_temperature(self, **kwargs):
            raise HomeAssistantError("It didn't answer")
    await home.has("climate", [])
    await home.hass.data[THERMOSTATS].async_add_entities([Hall()])
    async_expose_entity(home.hass, "conversation", "climate.hallway", True)
    turn = await answered(home, ("climate__HassClimateSetTemperature", {"name": "Hallway", "temperature": 21}), DESK)
    assert [(a["action"], a["error"]) for a in turn["actions"] if "error" in a] == [
        ("climate.set_temperature", "It didn't answer")]
    given, own = turn["prepared"]["context"]["context"]["id"], turn["actions"][0]["context"]["id"]
    assert requests_of(turn).keys() == {given, own}


@pytest.mark.asyncio
async def test_a_call_keeps_its_own_error_where_its_tool_says_another_went_wrong(home):
    """Home Assistant's vacuum tool drops the error its call ended in for one of its own that names no cause."""
    class Robot(StateVacuumEntity):
        _attr_name = _attr_unique_id = "Robot"
        _attr_should_poll, _attr_supported_features = False, VacuumEntityFeature.CLEAN_AREA
    await home.has("vacuum", [])
    await home.hass.data[VACUUMS].async_add_entities([Robot()])
    async_expose_entity(home.hass, "conversation", "vacuum.robot", True)
    turn = await answered(home, ("vacuum__HassVacuumCleanArea", {"area": "Study"}))
    call, = turn["actions"]
    assert call["action"] == "vacuum.clean_area" and call["error_type"] == "ServiceValidationError"
    assert call["error"].startswith("Area mapping is not configured")


@pytest.mark.asyncio
async def test_a_failing_step_of_a_script_another_ran_is_neither_scripts_error(home):
    """Nor has the error words, only a type."""
    await home.has("script", {"story": {"alias": "Story time", "sequence": [{"action": "script.lights"}]},
                              "lights": {"sequence": [turn_on("porch")]}})
    home.jam("Porch lamp", TimeoutError())
    turn = await answered(home, STORY)
    assert [a["action"] for a in turn["actions"]] == ["script.story", "script.lights", "light.turn_on"]
    assert failed(turn) == [("light.turn_on", "light.porch_lamp", "TimeoutError", "TimeoutError")]


BROKEN = {"variables": {"x": "{{ 1 / 0 }}"}}
WENT_WRONG = ("script.story", "ZeroDivisionError: division by zero", "TemplateError")


@pytest.mark.parametrize("steps, marked", [
    (["hall", BROKEN], [WENT_WRONG]),
    ([turn_on("porch", continue_on_error=True), BROKEN], [WENT_WRONG, SILENT]),
    (["hall", turn_on("desk", data={"brightness": "dim"})], [])])  # Data its schema refuses: never announced.
@pytest.mark.asyncio
async def test_what_goes_wrong_between_a_scripts_calls_is_no_steps_error(home, steps, marked):
    await story(home, *steps)
    home.jam("Porch lamp")
    turn = await answered(home, STORY)
    assert [a["action"] for a in turn["actions"]] == ["script.story", "light.turn_on"] and failed(turn) == marked


@pytest.mark.asyncio
async def test_a_turn_that_breaks_off_is_no_calls_error(home):
    """An agent that turns the lamp on in the turn's own task, then loses its provider: the lamp worked."""
    async def runs_it_itself(user_input, chat_log):
        await chat_log.async_provide_llm_data(user_input.as_llm_context("test"), "assist", None, None)
        await home.hass.services.async_call("light", "turn_on", {"entity_id": ["light.desk_lamp"]}, blocking=True,
                                            context=user_input.context)
        raise ConnectionError("The provider dropped")
    home.ai._async_handle_message = runs_it_itself
    with pytest.raises(ConnectionError):
        await asyncio.create_task(home.hass.services.async_call("conversation", "process", {
            "text": ASKED, "agent_id": home.ai.entity_id, "conversation_id": "asked"}, blocking=True))
    home.conversation_id = "asked"
    turn, = (await home.recording())["turns"]
    assert [a["action"] for a in turn["actions"]] == ["light.turn_on"] and failed(turn) == []


def script(*steps):
    return {"script": {"story": {"alias": "Story time", "sequence": list(steps)}}}


EVERY = [f"light.{room}_lamp" for room in ("desk", "hall", "porch")]
MOOD = {"template": [{"light": [{"name": "Mood light", "unique_id": "mood", "turn_on": [turn_on("porch")],
                                 "turn_off": [], "state": "{{ is_state('light.porch_lamp', 'on') }}"}]}]}


@pytest.mark.parametrize("has, calls, times, at_home, again", [
    ({}, [ALL], math.inf, [SILENT], [SILENT]),
    ({}, [PORCH, PORCH], 1, [SILENT], []),  # It came on as Assist asked again.
    (script(turn_on("porch", continue_on_error=True), turn_on("porch")), [STORY], 1, [SILENT], []),
    (script({"action": "light.turn_on", "target": {"entity_id": EVERY}}), [STORY], math.inf,
     [("light.turn_on", *EVERY, *SILENT[2:])], [("light.turn_on", *EVERY, *SILENT[2:])]),  # The others came on.
    (script({"action": "light.turn_on", "target": {"area_id": "porch"}}), [STORY], math.inf,
     [("light.turn_on", *SILENT[2:])], [("light.turn_on", *SILENT[2:])]),
    # An action of another integration's own, which a replay doesn't simulate.
    (script({"action": "acme.effect", "target": {"entity_id": "light.porch_lamp"}}), [STORY], math.inf,
     [("acme.effect", "light.porch_lamp", *SILENT[2:])], [("acme.effect", "light.porch_lamp", *SILENT[2:])]),
    # One that worked, before Home Assistant's own on the same lamp failed.
    (script({"action": "acme.greet", "target": {"entity_id": "light.porch_lamp"}}, turn_on("desk"), turn_on("porch")),
     [STORY], math.inf, [SILENT], [SILENT]),
    # A replay stands in for the light itself, which never calls its lamp.
    (MOOD, [("intent__HassTurnOn", {"name": "Mood light"})], math.inf,
     [("light.turn_on", "light.mood_light", *SILENT[2:]), SILENT],
     [("light.turn_on", "light.mood_light", *SILENT[2:])]),
])
@pytest.mark.asyncio
async def test_what_failed_at_home_fails_again_in_its_replay_and_what_came_on_comes_on(home, monkeypatch, has, calls,
                                                                                      times, at_home, again):
    """The porch lamp doesn't answer (times) while the AI's answer streams, and someone works its switch afterwards,
    which is none of the request's doing: replayed from its recording, the conversation goes as it went. What the
    request left as it was, since it failed, fails again; a lamp it turned on all the same comes on."""
    for domain, configured in has.items():
        await home.has(domain, configured)
    home.jam("Porch lamp", times=times)
    porch = home.lamps["Porch lamp"]

    async def effect(call):
        await porch.before()
    home.hass.services.async_register("acme", "effect", effect)
    home.hass.services.async_register("acme", "greet", lambda call: None)
    assert failed(await answered(home, *calls)) == at_home
    porch.async_set_context(Context())
    porch._attr_is_on = not porch.is_on
    porch.async_write_ha_state()
    record, agent = {**await home.recording(), "status": "session_expired"}, home.ai.entity_id
    turn, = record["turns"]  # Its AI, stood in at home, is a provider's assistant in the replay (ScriptedProvider).
    turn["source"]["entities"][agent]["platform"] = "anthropic"
    turn["prepared"]["provider_config"] = prepared_recording()["turns"][0]["prepared"]["provider_config"]
    er.async_get(home.hass).async_remove(agent)
    _, client = await bind_agent(home.hass, record)
    client.blocks, client.slow = before(record), True
    found = await (await replay(home.hass, monkeypatch, record, {"acme": {"effect": "none", "greet": "none"}})).run()
    step, = found["steps"]
    assert found["status"] == "reproduced" and step["differences_elsewhere"] == {} and failed(step) == again
    came_on = lambda changes: {(c["entity_id"], c["new"]) for c in changes  # noqa: E731
                               if c["entity_id"].startswith("light.")}
    assert came_on(step["changes"]) == came_on(step["recorded_transitions"])
