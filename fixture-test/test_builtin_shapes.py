"""The ways a request goes wrong where Home Assistant's own commands answer, and what a change the improver can make
does about each: said to a real Home Assistant with no AI, kept by the recorder, then tested as a proposal is
(simulate.test): the conversation again without the change, then with it."""

from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.components.media_player import (MediaPlayerEntity, MediaPlayerEntityFeature as Can,
                                                   MediaPlayerState)
from homeassistant.components.switch import SwitchEntity
from homeassistant.core import ServiceRegistry

from test_changeset import _original_async_call
from test_milestone1 import fake_entry
from voice_home import Home, Lamp
from custom_components.assist_improver import measures, replay, simulate
from custom_components.assist_improver.cases import recording_turns


class Switch(SwitchEntity):
    _attr_should_poll = False

    def __init__(self, name):
        self._attr_name = self._attr_unique_id = name
        self._attr_is_on = True

    async def async_turn_off(self, **kwargs):
        self._attr_is_on = False
        self.async_write_ha_state()


class Player(MediaPlayerEntity):
    _attr_should_poll = False
    _attr_supported_features = Can.PLAY | Can.PAUSE

    def __init__(self, name, state=MediaPlayerState.PLAYING):
        self._attr_name = self._attr_unique_id = name
        self._attr_state = state

    async def async_media_pause(self):
        self._attr_state = MediaPlayerState.PAUSED
        self.async_write_ha_state()


class Shape(NamedTuple):
    """words, said in a room (heard; None: to a speaker in no room) of a home (things: (entity, its room), with those
    Assist can't see and its scripts); what the person wanted ({entity: state}); what Home Assistant said (before),
    and with the change (fix: the home to change records), what it says then (after). No fix: none is needed, or no
    change can."""
    words: str
    heard: str | None
    things: tuple
    wanted: dict
    before: str
    fix: object = None
    after: str | None = None
    unseen: tuple = ()
    scripts: dict = {}
    language: str = "en"


def entity(entity_id, **fields):
    return {"kind": "registry", "entity_id": entity_id, **fields}


def sentence(words, reply, *actions):
    """A new automation that answers a sentence."""
    return {"kind": "automation", "id": "said", "config": {
        "alias": "Said", "triggers": [{"trigger": "conversation", "command": words}],
        "actions": [*actions, {"set_conversation_response": reply}]}}


def does(action, *entities):
    return {"action": action, "target": {"entity_id": list(entities)}}


def on(name):
    return Lamp(name, on=True)


def kitchen(one):
    return ((on(one), "Kitchen"), (on("Counter strip"), "Kitchen"), (on("Hood lamp"), "Kitchen"),
            (on("Lounge lamp"), "Lounge"))


def lit(state, *lamps):
    return {f"light.{lamp}": state for lamp in lamps}


IN_KITCHEN = lambda home: [{"kind": "registry", "device_id": home.speakers["here"], "area_id": "kitchen"}]  # noqa: E731
PAUSE = does("media_player.media_pause", "media_player.kitchen_radio")
SHAPES = {
    "two rooms' lights by one name, heard in no room": Shape(
        "turn off the lights", None, ((on("Lights"), "Kitchen"), (on("Lights"), "Lounge")),
        lit("off", "lights") | lit("on", "lights_2"),
        "Sorry, there are multiple devices called Lights", IN_KITCHEN, "Turned off the light"),
    "the same, heard in the kitchen": Shape(  # Nothing to fix.
        "turn off the lights", "Kitchen", ((on("Lights"), "Kitchen"), (on("Lights"), "Lounge")),
        lit("off", "lights") | lit("on", "lights_2"), "Turned off the light"),
    "one light named as its room's are, the room meant: renamed": Shape(
        "turn off the kitchen lights", "Lounge", kitchen("Kitchen lights"),
        lit("off", "kitchen_lights", "counter_strip", "hood_lamp"), "Turned off the light",
        lambda home: [entity("light.kitchen_lights", name="Ceiling spots")], "Turned off the lights"),
    "one light named as its room's are, the room meant: a sentence": Shape(
        "turn off the kitchen lights", "Lounge", kitchen("Kitchen lights"),
        lit("off", "kitchen_lights", "counter_strip", "hood_lamp"), "Turned off the light",
        lambda home: [sentence("turn off [the] kitchen lights", "All off.", does(
            "light.turn_off", "light.kitchen_lights", "light.counter_strip", "light.hood_lamp"))], "All off."),
    "the one meant is named almost so": Shape(
        "turn off the kitchen lights", "Kitchen", kitchen("Kitchen light"),
        lit("off", "kitchen_light") | lit("on", "counter_strip", "hood_lamp"), "Turned off the lights",
        lambda home: [entity("light.kitchen_light", aliases=["kitchen lights"])], "Turned off the light"),
    "the one meant isn't seen": Shape(
        "turn off the kitchen lights", "Kitchen", kitchen("Kitchen lights"),
        lit("off", "kitchen_lights") | lit("on", "counter_strip", "hood_lamp"), "Turned off the lights",
        lambda home: [entity("light.kitchen_lights", expose=True)], "Turned off the light",
        unseen=("light.kitchen_lights",)),
    "a word it isn't named by, taken for the room's": Shape(
        "turn on the reading lamp", "Study", ((Lamp("Desk lamp"), "Study"), (Lamp("Wall light"), "Study")),
        lit("on", "desk_lamp"), "Turned on the lights",
        lambda home: [entity("light.desk_lamp", aliases=["reading lamp"])], "Turned on the light"),
    "a word it isn't named by": Shape(
        "turn on the anglepoise", "Study", ((Lamp("Desk lamp"), "Study"), (Lamp("Wall light"), "Study")),
        lit("on", "desk_lamp"), "Sorry, I am not aware of any device called anglepoise",
        lambda home: [entity("light.desk_lamp", aliases=["anglepoise"])], "Turned on the light"),
    "one Assist can't see": Shape(
        "turn off the porch light", "Kitchen", ((on("Porch light"), None), (on("Counter light"), "Kitchen")),
        lit("off", "porch_light"), "Sorry, Porch light is not exposed",
        lambda home: [entity("light.porch_light", expose=True)], "Turned off the light",
        unseen=("light.porch_light",)),
    "one in no room": Shape(
        "turn off the lights in the study", "Study", ((on("Desk lamp"), None), (on("Counter light"), "Kitchen")),
        lit("off", "desk_lamp"), "Sorry, I am not aware of any light in the Study area",
        lambda home: [entity("light.desk_lamp", area_id="study")], "Turned off the lights"),
    "words Home Assistant has no command for": Shape(
        "I'm off to bed", "Kitchen", ((on("Counter light"), "Kitchen"), (on("Hood light"), "Kitchen")),
        lit("off", "counter_light", "hood_light"), "Sorry, I am not aware of any device called I'm off",
        lambda home: [sentence("[I'm] off to bed", "Good night.", does(
            "light.turn_off", "light.counter_light", "light.hood_light"))], "Good night."),
    "the same, a wait in the answer": Shape(
        "I'm off to bed", "Kitchen", ((on("Counter light"), "Kitchen"), (on("Hood light"), "Kitchen")),
        lit("off", "counter_light", "hood_light"), "Sorry, I am not aware of any device called I'm off",
        lambda home: [sentence("[I'm] off to bed", "Good night.", does("light.turn_off", "light.counter_light"),
                               {"delay": "00:00:08"}, does("light.turn_off", "light.hood_light"))], "Good night."),
    "a script Assist can't see, asked for by name": Shape(
        "run movie night", "Lounge", ((on("Ceiling light"), "Lounge"), (Lamp("Floor lamp"), "Lounge")),
        lit("off", "ceiling_light") | lit("on", "floor_lamp"), "Sorry, Movie night is not exposed",
        lambda home: [entity("script.movie_night", expose=True)], "Started", unseen=("script.movie_night",),
        scripts={"movie_night": {"alias": "Movie night", "sequence": [
            does("light.turn_off", "light.ceiling_light"), {"delay": "00:00:02"},
            does("light.turn_on", "light.floor_lamp")]}}),
    "a word it isn't named by, in a German home": Shape(
        "schalte die Leselampe ein", "Wohnzimmer", (
            (Lamp("Schreibtischlampe"), "Wohnzimmer"), (Lamp("Deckenlicht"), "Wohnzimmer")),
        lit("on", "schreibtischlampe"), "Leselampe existiert nicht",
        lambda home: [entity("light.schreibtischlampe", aliases=["Leselampe"])], "Licht eingeschaltet", language="de"),
    "German to a voice assistant that hears English": Shape(  # No change sets a voice assistant's language.
        "schalte das Licht in der Küche aus", "Küche", ((on("Deckenlicht"), "Küche"),),
        lit("off", "deckenlicht"), "Sorry, I am not aware of any area called der Küche aus"),
    "stop the music, heard in no room": Shape(
        "stop the music", None, ((Player("Kitchen radio"), "Kitchen"), (on("Counter light"), "Kitchen")),
        {"media_player.kitchen_radio": "paused"}, "Sorry, I couldn't understand that", IN_KITCHEN, "Paused"),
    "stop the music, playing in another room": Shape(
        "stop the music", "Lounge", (
            (Player("Kitchen radio"), "Kitchen"), (Player("Lounge speaker", MediaPlayerState.IDLE), "Lounge")),
        {"media_player.kitchen_radio": "paused"}, "Sorry, I am not aware of any media player in the Lounge area",
        lambda home: [sentence("stop [the] music", "Paused.", PAUSE)], "Paused."),
    "turn off the music, a switch named Music": Shape(
        "turn off the music", "Kitchen", ((Player("Kitchen radio"), "Kitchen"), (Switch("Music"), "Kitchen")),
        {"media_player.kitchen_radio": "paused", "switch.music": "on"}, "Turned off the switch",
        lambda home: [sentence("(stop | turn off) [the] music", "Paused.", PAUSE)], "Paused."),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", SHAPES.values(), ids=SHAPES)
async def test_a_change_puts_right_what_home_assistants_own_commands_got_wrong(hass, monkeypatch, shape):
    """The replay without the change answers word for word as Home Assistant did, and the one with it does what was
    wanted, and nothing else."""
    monkeypatch.setattr(ServiceRegistry, "async_call", _original_async_call())  # The actions run: on stand-ins.
    home = Home(hass, dict(shape.things), {"here": shape.heard}, shape.language, ai=False)
    await home.set_up()
    if shape.scripts:
        await home.has("script", shape.scripts)
    for entity_id in shape.unseen:
        async_expose_entity(hass, "conversation", entity_id, False)
    await home.said(shape.words, at="here")
    record = await home.over()
    first, *rest = ({"turn": 1, "summary": f"{e} {state}", "kind": "state", "entity_id": e, "state": state}
                    for e, state in shape.wanted.items())
    goals = measures.goals_of({"turns": 1, "goals": [first, *({**g, "serves": 1} for g in rest)]})
    runtime = SimpleNamespace(recorder=SimpleNamespace(export=AsyncMock(return_value=record)),
                              replays=simulate.Replays(hass))
    entry = fake_entry({"ai_task_entity_id": "ai_task.fixture"})
    if shape.fix is None:
        went = await simulate.baseline(hass, entry, runtime, record["id"], goals)
        assert [s["reply"] for s in went["without"]["steps"]] == [shape.before]
        return
    test = await simulate.test(hass, entry, runtime, record["id"], goals, {"title": "Fix", "changes": shape.fix(home)})
    before, after = (test[k]["replies"][0]["assistant"] for k in ("before", "after"))
    assert (before, after) == (shape.before, shape.after) and test["before"]["status"] == "reproduced"
    assert test["validated"] and set(test["after"]["goals"].values()) == {"met"}
    assert test["after"]["side_effects_left"] == [] and test["provider"]["subentry_id"] is None


@pytest.mark.asyncio
async def test_a_household_line_isnt_tested_where_no_ai_would_read_it(hass, monkeypatch):
    """Even beside a change that puts it right: accepting it would find no assistant to give the line to."""
    monkeypatch.setattr(ServiceRegistry, "async_call", _original_async_call())
    home = Home(hass, {Lamp("Desk lamp"): "Study"}, {"here": "Study"}, ai=False)
    await home.set_up()
    await home.said("turn on the anglepoise", at="here")
    record = await home.over()
    line = {"kind": "preference", "for": "everyone", "text": "The anglepoise is the desk lamp."}
    with pytest.raises(simulate.CaseError, match="No AI answers this conversation"):
        simulate.setup_for({"changes": [entity("light.desk_lamp", aliases=["anglepoise"]), line]}, record,
                           await replay.today(hass, recording_turns(record)), hass)
