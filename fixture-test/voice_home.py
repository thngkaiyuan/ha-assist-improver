"""A home where Home Assistant's own voice pipeline, built-in agent, sentence triggers, chat log, tools and light actions
run for real, offline, with the recorder listening: only the AI behind the voice assistant and the lamps themselves are
stood in."""

import asyncio
from datetime import datetime, timedelta
import itertools
import math

import attr
import pytest_asyncio
from homeassistant.components import assist_pipeline, conversation, light
from homeassistant.components.conversation.const import DATA_COMPONENT as AGENTS
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import Context, ServiceRegistry
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (area_registry as ar, condition, device_registry as dr, entity_registry as er, llm,
                                   trigger)
from homeassistant.helpers.chat_session import DATA_CHAT_SESSION, async_get_chat_session
from homeassistant.setup import async_setup_component

from conftest import load_registries
from recordings import PROFILE, provider_entry
from test_changeset import _original_async_call
from custom_components.assist_improver.recorder import Recorder

LAMPS = {"Desk lamp": "Study", "Hall lamp": "Hall", "Porch lamp": "Porch"}


class Lamp(light.LightEntity):
    """A lamp that does as it's told, or what a test gives it to do first (before)."""
    _attr_should_poll = False
    _attr_supported_color_modes = {light.ColorMode.ONOFF}
    _attr_color_mode = light.ColorMode.ONOFF
    before = None

    def __init__(self, name, on=False):
        self._attr_name = name
        self._attr_unique_id, self._attr_is_on = f"{name} {id(self)}", on

    async def _turned(self, on):
        if self.before is not None:
            await self.before()
        self._attr_is_on = on
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs):
        await self._turned(True)

    async def async_turn_off(self, **kwargs):
        await self._turned(False)


class AI(conversation.ConversationEntity):
    """The AI behind the voice assistant: calls the tools a test gives it, a round at a time ((name, args), or several
    at once), then answers. Its answer streams as a provider's does: more of it comes after a tool's call has, by when
    Home Assistant has run the tool."""
    _attr_name = _attr_unique_id = "stand in"
    _attr_supported_features = conversation.ConversationEntityFeature.CONTROL
    supported_languages = "*"
    calls, says = (), "Done."

    async def _async_handle_message(self, user_input, chat_log):
        await chat_log.async_provide_llm_data(user_input.as_llm_context("test"), "assist", None,
                                              user_input.extra_system_prompt)

        async def saying(*deltas):
            for delta in ({"role": "assistant"}, *deltas):
                yield delta
                await stream_goes_on()
        for calls in self.calls:
            together = [calls] if isinstance(calls, tuple) else calls
            async for _ in chat_log.async_add_delta_content_stream(self.entity_id, saying(
                    *({"tool_calls": [llm.ToolInput(name, args)]} for name, args in together))):
                pass
        async for _ in chat_log.async_add_delta_content_stream(self.entity_id, saying({"content": self.says})):
            pass
        return conversation.async_get_result_from_chat_log(user_input, chat_log)


async def stream_goes_on():
    """While more of an answer is on its way, everything else ready to run does."""
    for _ in range(100):
        await asyncio.sleep(0)


class NoHttp:
    """Home Assistant's web server, which these integrations only register pages with."""
    app = {}

    def __getattr__(self, name):
        async def nothing(*args, **kwargs):
            return None
        return nothing if name.startswith("async_") else lambda *args, **kwargs: None


class Home:
    """A home with a lamp in each of three rooms, a speaker in the study and one in the hall, and a voice assistant that
    handles commands itself first, else asks its AI. Or another's things ({entity: its area, or None}), speakers ({name:
    its area, or None}) and language; with no AI, Home Assistant's own commands are its whole voice assistant."""

    def __init__(self, hass, things=None, speakers=None, language="en", ai=True):
        self.hass, self.language = hass, language
        self.lamps = {name: Lamp(name) for name in LAMPS}
        self.things = things or {lamp: LAMPS[name] for name, lamp in self.lamps.items()}
        self.rooms = speakers or {"Study": "Study", "Hall": "Hall"}
        self.ai = AI() if ai else None
        self.conversation_id = None

    async def set_up(self):
        hass = self.hass
        await load_registries(hass)
        for helper in (condition, trigger):
            await helper.async_setup(hass)
        hass.http = NoHttp()
        hass.config.components.add("http")
        hass.config.skip_pip, hass.config.language = True, self.language
        kinds = {}
        for thing in self.things:  # homeassistant.components.light's LightEntity: a light.
            kinds.setdefault(type(thing).__base__.__module__.split(".")[2], []).append(thing)
        for domain in ("homeassistant", "intent", "llm", "conversation", "assist_pipeline", *kinds):
            assert await async_setup_component(hass, domain, {}), domain
        for domain, things in kinds.items():
            await hass.data[domain].async_add_entities(things)
        if self.ai:
            await hass.data[AGENTS].async_add_entities([self.ai])
        for thing, room in self.things.items():
            area = room and ar.async_get(hass).async_get_or_create(room).id
            er.async_get(hass).async_update_entity(thing.entity_id, area_id=area)
            async_expose_entity(hass, "conversation", thing.entity_id, True)
        entry = ConfigEntry(domain="fixture", title="Speakers", data={}, source="user", version=1, minor_version=1,
                            options={}, unique_id=None, discovery_keys={}, state=ConfigEntryState.LOADED,
                            subentries_data=[])
        hass.config_entries._entries[entry.entry_id] = entry  # As HA's own test helpers add one.
        self.speakers = {}
        for name, room in self.rooms.items():
            made = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, name=f"{name} speaker",
                                                          identifiers={("fixture", name)})
            dr.async_get(hass).async_update_device(
                made.id, area_id=room and ar.async_get(hass).async_get_or_create(room).id)
            self.speakers[name] = made.id
        await assist_pipeline.async_update_pipeline(
            hass, assist_pipeline.async_get_pipeline(hass), prefer_local_intents=self.ai is not None,
            conversation_engine=self.ai.entity_id if self.ai else conversation.HOME_ASSISTANT_AGENT,
            conversation_language=self.language, language=self.language)
        await hass.async_start()
        await hass.async_block_till_done()
        self.recorder = Recorder(hass)
        await self.recorder.start()

    async def with_a_provider(self, client):
        """Its AI is a model provider's, as the household has one, so a replay runs it: on this scripted client."""
        entry = await provider_entry(self.hass, "anthropic", {
            "config_entry_id": "fixture-entry", "subentry_id": "fixture-ai"}, PROFILE)
        entities = er.async_get(self.hass).entities
        entities[self.ai.entity_id] = attr.evolve(
            entities[self.ai.entity_id], platform="anthropic", unique_id="fixture-ai", config_entry_id=entry.entry_id,
            config_subentry_id="fixture-ai")
        client.models, client.loop = [PROFILE["chat_model"]], asyncio.get_running_loop()

    def jam(self, name, error=None, times=math.inf):
        """This lamp fails the next times it's asked, with an error, or by not answering."""
        tries = itertools.count(1)

        async def jammed():
            if next(tries) <= times:
                raise error or HomeAssistantError("The lamp didn't answer")
        self.lamps[name].before = jammed

    async def has(self, domain, configured):
        """An integration as the household configured it: its scripts, say."""
        assert await async_setup_component(self.hass, domain, {domain: configured})
        await self.hass.async_block_till_done()
        for entity_id in self.hass.states.async_entity_ids(("script", "light")):
            async_expose_entity(self.hass, "conversation", entity_id, True)

    async def said(self, words, *, at=None, conversation_id=None, pipeline_id=None, told=None):
        """Words said to a voice assistant, in the app or to a room's speaker (at), as Home Assistant runs each: the
        app's as its user, a speaker's as no one; told: what the request tells the AI besides. The request's context. In
        the conversation going, or a named one."""
        context = Context(user_id=None if at else "alex")
        with async_get_chat_session(self.hass, conversation_id or self.conversation_id, context=None) as session:
            run = assist_pipeline.PipelineRun(
                self.hass, context=context, pipeline=assist_pipeline.async_get_pipeline(self.hass, pipeline_id),
                start_stage=assist_pipeline.PipelineStage.INTENT, end_stage=assist_pipeline.PipelineStage.INTENT,
                event_callback=lambda event: None)
            await assist_pipeline.PipelineInput(
                run=run, session=session, intent_input=words, device_id=self.speakers.get(at),
                satellite_id=at and f"assist_satellite.{at.lower()}",
                conversation_extra_system_prompt=told).execute(validate=True)
        if conversation_id is None:
            self.conversation_id = session.conversation_id
        return context

    def heard_by(self, at=None):
        return {"device_id": self.speakers.get(at), "satellite_id": at and f"assist_satellite.{at.lower()}",
                "language": self.language}

    async def recording(self, conversation_id=None):
        await self.hass.async_block_till_done()
        assert self.recorder.last_error is None
        return await self.recorder.export(self.recorder.keys[conversation_id or self.conversation_id])

    async def over(self):
        """The conversation as the recorder keeps it once Home Assistant has ended it, five minutes after its last words,
        and the recorder stopped, so what a replay does is no one's conversation."""
        self.hass.data[DATA_CHAT_SESSION][self.conversation_id].async_cleanup()
        record = await self.recording()
        await self.recorder.stop()
        ended = datetime.fromisoformat(record["last_activity"]) + timedelta(minutes=5)
        return {**record, "last_activity": ended.isoformat()}

    async def turns(self, conversation_id=None):
        return (await self.recording(conversation_id))["turns"]


@pytest_asyncio.fixture
async def home(hass, monkeypatch):
    monkeypatch.setattr(ServiceRegistry, "async_call", _original_async_call())  # The actions run: on stand-ins.
    home = Home(hass)
    await home.set_up()
    yield home
    await home.recorder.stop()


@pytest_asyncio.fixture
async def without_ai(hass, monkeypatch):
    """The home with Home Assistant's own commands as its whole voice assistant."""
    monkeypatch.setattr(ServiceRegistry, "async_call", _original_async_call())
    home = Home(hass, ai=False)
    await home.set_up()
    yield home
    await home.recorder.stop()


def log(turn):
    """A turn's call log: each action, what it was on, and the call it was made inside."""
    def on(data):
        found = data.get("entity_id")
        return found[0] if isinstance(found, list) and len(found) == 1 else found
    return [(a["action"], on(a["data"]), a.get("under")) for a in turn["actions"]]
