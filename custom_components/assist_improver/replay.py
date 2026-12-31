"""A replay's home: a sandbox set up as the household's Home Assistant is today, at the moment of the conversation,
where the household's assistant runs each turn (DETAILS P6.2.4).

Today's setup is read at replay time, the way the recorder reads a home (snapshot.py, setup_now), with the
conversation's assistant as it's set up now (today); only the moment comes from the recording: what was said, the
devices' states as it started (snapshot.at_moment) and others' changes between turns, and its time. The assistant loads
in the sandbox from its own config entry, by its provider's integration (sandbox.load_assistant); HA builds its prompt
and tools there, its model is asked from there, and each tool call runs there: HA's own intents, scripts and
automations act on the sandbox's copy of the home, and only the devices and calls beyond the home are stood in. The
sandbox runs in a replay worker of its own (worker.py); the real instance only drives which recorded turn is said
(simulate.Trial).
"""

from contextlib import suppress
from copy import deepcopy
from pathlib import Path

from homeassistant.components.assist_pipeline import async_get_pipelines
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, llm

from .cases import HOME_ASSISTANT, CaseError, asked, is_ai, user_of
from .changes import changed
from .const import DOMAIN
from .digest import machinery
from .household import render
from .reflective import role_marker
from .sandbox import seed_options, setup_of
from .serialization import plain
from .settings import own_models
from .simulation import UnsupportedSimulation, recorded, reports_movement
from .snapshot import at_moment, home, taken
from .targets import describe
from .touchpoints import Broken, get, guarded, relied_on, report
from .trace import span
from .worker import Refused, RemoteSandbox, WorkerError, context_data

SENTENCES = {"conversation", "intent_script"}  # What teaches Home Assistant's own commands more of them in YAML.
GONE = "The assistant this conversation used is no longer set up, so it can't be replayed."


class SandboxHome:
    """One replay's sandbox, started on first use: today's setup (today: replay.today's) at the recording's first turn
    (snapshot.at_moment), with a change on top (change: changes.setup_from_changes's, the home it makes seeded as
    changes.changed makes it, its household knowledge, instructions and LLM APIs); for a test that branches from its
    baseline, set to the baseline's home after the turn before the branch (start: how it differed from that moment
    then, sandbox.moved), at the branch turn's time (at: the first turn it says). watch: the entities whose attributes
    a turn is judged on (the devices the recorded Assist changed, for their settings: DETAILS P6.6.1)."""

    def __init__(self, hass, recording, turn, run_id, today, *, change=None, watch=(), start=None, at=None):
        self.hass, self.id, self.recording, self.first_turn, self.today = hass, run_id, recording, turn, today
        self.change = change or {}
        self.source = changed(as_moved(at_moment(today["home"], turn["source"]), start), self.change)  # Seeded as.
        if at is not None:  # Its clock starts there (sandbox.Sandbox.start).
            self.source["at"] = at
        self.sandbox = None
        self.watch = sorted(watch)

    def knowledge(self):
        """The household knowledge Assist reads in the sandbox: a change's, else today's while it's on; None for
        none."""
        if self.change.get("household") is not None:
            return self.change["household"]
        return self.source.get("household") if self.source.get("household_on") else None

    async def start(self):
        if self.sandbox is not None:
            return
        user_id = user_of(self.recording)
        source = self.source
        person = await _person(self.hass, user_id, source.get("states") or {})
        self.sandbox = await RemoteSandbox.start(self.hass, source.get("time_zone") or self.hass.config.time_zone,
                                                 source, setup_of(self.today), custom_providers(self.hass))
        try:
            async with span("sandbox.seed"):
                await self.sandbox.call(
                    "seed", person=person, options=seed_options(self.today, self.first_turn),
                    scripts=source.get("scripts") or {}, automations=source.get("automations") or [],
                    exposure_changes=self.change.get("exposure"), moving=reports_movement(self.recording),
                    machinery=sorted(machinery(self.recording)),
                    cut=sorted(own_models(self.hass)), recorded=recorded(self.recording, self.today["tools"]))
        except Exception as err:
            await self.stop()
            # Home Assistant changed, or the guard refused something: the machinery's fault, never the recording's.
            if isinstance(err, (Broken, Refused)):
                raise
            raise UnsupportedSimulation(f"The sandbox could not be set up as the household's home: {err}") from err
        if (knowledge := self.knowledge()) is not None:
            await self.sandbox.call("household", knowledge=knowledge)
            lines = render(knowledge, user_id)
            # Never a test without the lines its AI is meant to read: the sandbox's fault.
            if lines and lines not in ((await self.assist(self.first_turn))["api_prompt"] or ""):
                raise WorkerError("Assist didn't read the household knowledge in the sandbox")

    async def assist(self, turn):
        """Assist's system prompt, its own part (api_prompt) and its tools, as Home Assistant builds them in the sandbox
        for this recorded request, with the assistant's instructions now (or a change's)."""
        await self.start()
        template = self.change.get("prompt")
        if template is None:
            template = self.today["provider"].get("options", {}).get("prompt")
        return await self.sandbox.call("prompt", context=context_data(llm_context(turn)),
                                       api_id=llm.LLM_API_ASSIST, template=template)

    async def observe(self, source, moves):
        return await self.sandbox.call("observe", source=source, moves=moves)

    async def snapshot(self):
        """The sandbox's home now (sandbox.snapshot): its states, the replay's changes, commands and what it spoke."""
        return await self.sandbox.call("snapshot", **({"attributes": self.watch} if self.watch else {}))

    async def load_assistant(self):
        """The household's assistant in the sandbox, from its own config entry as it's set up now, a change's
        instructions in place of its own and only the LLM APIs it keeps: its entity id there. With no AI (today),
        Home Assistant's own agent."""
        from homeassistant.loader import IntegrationNotFound, async_get_integration
        await self.start()
        if self.today["assistant"] is None:
            return HOME_ASSISTANT
        found = deepcopy(self.today["assistant"])
        subentry = found["entry"]["subentries"][0]
        if self.change.get("prompt") is not None:
            subentry["data"] = {**subentry["data"], "prompt": self.change["prompt"]}
        if self.change.get("llm_hass_api") is not None:
            subentry["data"] = {**subentry["data"], "llm_hass_api": self.change["llm_hass_api"]}
        domain = found["entry"]["domain"]
        try:
            built_in = (await async_get_integration(self.hass, domain)).is_built_in
        except IntegrationNotFound:
            built_in = False
        if not built_in and domain not in custom_providers(self.hass):  # Not loaded at home: none to load here.
            raise CaseError(f"This assistant's provider ({domain}) isn't loaded, so it can't be replayed.")
        return (await self.sandbox.call("assistant", **found))["agent"]

    async def turn(self, turn, agent_id, conversation_id):
        """One recorded turn, said in the sandbox (as_said), its AI the one loaded here (agent_id)."""
        return await self.sandbox.call("turn", conversation_id=conversation_id, agent_id=agent_id, watch=self.watch,
                                       **as_said(self.recording, turn, self.today))

    async def carry(self, steps):
        """A test's turns before its branch, its baseline's steps, in the replay's chat log as its own history
        (sandbox.carry)."""
        await self.sandbox.call("carry", conversation_id=self.id, context=context_data(llm_context(self.first_turn)),
                                steps=[{"input": s["input"], "output": s["output"]} for s in steps])

    async def stop(self):
        if self.sandbox is not None:
            sandbox, self.sandbox = self.sandbox, None
            await sandbox.stop()


def as_said(recording, turn, today):
    """How a recorded turn's words are said again (sandbox.run_turn), as they were asked (cases.asked): to the voice
    assistant it ran through (voice_now), by the conversation's user (Home Assistant lets no other go on with it), the
    clock never past the next recorded moment (horizon)."""
    said = asked(turn)
    said["context"]["user_id"] = user_of(recording)
    return {**said, "text": turn["messages"][0]["content"], "voice": voice_now(today, turn),
            "until": horizon(recording, turn["number"])}


def llm_context(turn):
    """The context Home Assistant gives an AI a recorded turn's prompt and tools in: as recorded, where one was asked."""
    said = asked(turn)
    return llm.LLMContext(**{"platform": DOMAIN, "assistant": "conversation",
                             **((turn.get("prepared") or {}).get("context") or {}), "language": said["language"],
                             "device_id": said["device_id"], "context": Context(**said["context"])})


def horizon(recording, number):
    """The recorded moment after a turn (ISO), which a replay's clock never passes in it (sandbox.run_turn): the next
    turn's start, else the conversation's end (its last recorded activity: Home Assistant ending it); None: unknown."""
    later = [at for t in (recording.get("turns") or [])[number:] if (at := (t.get("source") or {}).get("at"))]
    return later[0] if later else recording.get("last_activity")


def as_moved(source, moved):
    """A snapshot (source) with its states as they differed from it later (moved: sandbox.moved's), so a sandbox is
    seeded as that home: before the household's automations load, which nothing seeded sets off."""
    if not moved:
        return source
    states = deepcopy(source.get("states") or {})
    for entity_id, move in moved.items():
        if move is None:
            states.pop(entity_id, None)
            continue
        was = states.get(entity_id) or {"entity_id": entity_id, "attributes": {}}
        kept = {k: v for k, v in (was.get("attributes") or {}).items() if k not in move["removed"]}
        states[entity_id] = {**was, "state": move["state"], "attributes": {**kept, **move["attributes"]}}
    return {**source, "states": states}


async def speaker(hass, recording):
    """The person who spoke in a recording, as their user record has them today (_person); None for none."""
    first = next(iter(recording.get("turns") or []), {})
    return await _person(hass, user_of(recording), (first.get("source") or {}).get("states") or {})


async def _person(hass, user_id, entities):
    """The person speaking, as their user record has them today: their name, whether they're an administrator, their
    groups, and which of these entities they may not control (sandbox._user). None: no one is signed in, or no such
    person is left."""
    if not user_id or not getattr(hass, "auth", None) or (user := await hass.auth.async_get_user(user_id)) is None:
        return None
    try:
        with relied_on("auth_user"):
            from homeassistant.auth.permissions.const import POLICY_CONTROL
            return {"name": user.name, "is_admin": user.is_admin, "group_ids": [group.id for group in user.groups],
                    "refused": [] if user.is_admin else sorted(
                        e for e in entities if not user.permissions.check_entity(e, POLICY_CONTROL))}
    except Broken as err:  # On the real instance: reported here.
        report(hass, err.name, err.reason)
        raise


def voice_of(pipeline):
    """What of a voice assistant's settings (Assist pipeline, as Home Assistant keeps it) says who answers what it
    hears, and in what language, as assist_pipeline.async_update_pipeline takes them: its AI (or Home Assistant's own
    agent), whether Home Assistant tries first, and its languages, its speech's what Home Assistant hears a request in
    when the conversation's is any ("*")."""
    return {**{k: pipeline[k] for k in ("conversation_engine", "language", "conversation_language",
                                        "prefer_local_intents")},
            "stt_language": pipeline["stt_language"] or pipeline["tts_language"] or pipeline["language"]}


def voice_now(today, turn):
    """The voice assistant a recorded turn ran through (voice_of), as it's set up today, or as recorded for one that's
    gone; None where no voice assistant heard it."""
    ran = turn.get("pipeline")
    return ran and ((today.get("voices") or {}).get(ran["id"]) or voice_of(ran))


def _sentences(folder):
    """The home's custom sentence files, as they are, by path: what's wrong with one Home Assistant says, in a sandbox
    as at home."""
    found = {}
    for path in sorted(folder.rglob("*.yaml")):
        with suppress(OSError):
            found[str(path.relative_to(folder))] = path.read_text(encoding="utf-8", errors="replace")
    return found


async def setup_now(hass):
    """Today's setup, as a replay and code's checks seed a sandbox with it (DETAILS P6.2.4): the household's Home
    Assistant as the recorder reads a home (snapshot.py); the tools Home Assistant's Assist has there, as the household's
    own conversations get them (an improver role's never file); the devices that run timers; its voice assistants; and
    what a sandbox sets up beyond the home (sandbox.setup_of): each config entry (its integration, title and whether
    it's disabled), each storage or YAML helper the home has (_helpers), its custom sentence files, and every action, by
    whether it answers."""
    from homeassistant.components.intent import async_device_supports_timers
    from homeassistant.helpers import device_registry as dr
    read = taken(hass)
    context = llm.LLMContext(platform=DOMAIN, context=Context(), language=hass.config.language,
                             assistant="conversation", device_id=None)
    try:
        with role_marker(None):
            tools = sorted(t.name for t in (await llm.async_get_api(hass, llm.LLM_API_ASSIST, context)).tools)
    except HomeAssistantError:  # No Assist at home: no tools.
        tools = []
    timers = sorted(d.id for d in dr.async_get(hass).devices if async_device_supports_timers(hass, d.id))
    entries = {e.entry_id: {"domain": e.domain, "title": e.title, "disabled_by": e.disabled_by}
               for e in hass.config_entries.async_entries()} if getattr(hass, "config_entries", None) else {}
    services = {domain: {service: hass.services.supports_response(domain, service).value for service in found}
                for domain, found in hass.services.async_services().items()}
    return {"home": await hass.async_add_executor_job(_home, read), "tools": tools, "timers": timers,
            "entries": plain(entries), "helpers": await _helpers(hass, read), "services": services,
            "sentences": await hass.async_add_executor_job(_sentences, Path(hass.config.path("custom_sentences"))),
            "voices": {p.id: voice_of(p.to_json()) for p in async_get_pipelines(hass)}
            if "assist_pipeline" in hass.config.components else {}}


def _home(read):
    """Today's home as a snapshot keeps it, with how Home Assistant describes its devices' services read
    (targets.describe): off the event loop."""
    found = home(read)
    describe(found)
    return found


async def _helpers(hass, read):
    """The home's storage and YAML helpers (setup_now): each integration of Home Assistant's helper type with no config
    flow it has (a toggle, a timer), and what its own commands are configured with, SENTENCES: {domain: {storage: its
    store as Home Assistant keeps it, yaml: its part of configuration.yaml, None where Home Assistant would refuse it
    now}}."""
    import json
    from homeassistant import config as conf_util
    from homeassistant.loader import async_get_loaded_integration
    used = {s.entity_id.split(".", 1)[0] for s in read["states"]} | {e.domain for e in read.get("entries") or ()}
    found, folder = {}, None
    with guarded(hass, "storage_folder"):  # Without it, helpers are set up with no store: none of their items.
        folder = get(hass, "storage_folder")
    for domain in sorted((used | SENTENCES) & hass.config.components):
        integration = async_get_loaded_integration(hass, domain)
        if domain in SENTENCES or integration.integration_type == "helper" and not integration.config_flow:
            path = Path(hass.config.path(folder, domain)) if folder else None
            found[domain] = {"storage": await hass.async_add_executor_job(
                lambda p=path: json.loads(p.read_text()) if p and p.is_file() else None)}
    if found:
        try:
            yaml = await conf_util.async_hass_config_yaml(hass)
        except (HomeAssistantError, OSError):  # No configuration.yaml to read: none.
            yaml = {}
        for domain, helper in found.items():
            valid = yaml.get(domain) is not None and (await conf_util.async_process_component_config(
                hass, yaml, async_get_loaded_integration(hass, domain))).config
            helper["yaml"] = plain({domain: yaml[domain]}) if valid else None
    return found


def said_to(today, turns):
    """The agent a conversation (its turns: cases.recording_turns) is said to again: the AI that answered it, else the
    first its voice assistants have now, which a change may have answer, else Home Assistant's own."""
    voices = [voice_now(today, t) for t in turns]
    return next(filter(is_ai, [*(t["answered_by"] for t in turns), *(v["conversation_engine"] for v in voices if v)]),
                HOME_ASSISTANT)


async def today(hass, turns):
    """Today's setup for replaying a conversation (setup_now; turns: cases.recording_turns), with the AI it's said to
    (said_to) as it's set up now (assistant: assistant_of's) and as a plan keeps it (provider): neither where there's
    none. CaseError when it's no longer set up."""
    found = await setup_now(hass)
    if not is_ai(agent_id := said_to(found, turns)):
        return {**found, "assistant": None, "provider": {}}
    assistant = assistant_of(hass, agent_id)
    subentry = assistant["entry"]["subentries"][0]
    provider = {"domain": assistant["entry"]["domain"], "config_entry_id": assistant["entry"]["entry_id"],
                "subentry_id": subentry["subentry_id"], "title": subentry.get("title"),
                "options": plain(subentry["data"])}  # Every setting (DETAILS P8.2.3); the credentials are entry.data's.
    return {**found, "assistant": assistant, "provider": provider}


def custom_providers(hass):
    """The household's conversation agents' providers that are custom integrations, as loaded at home: {domain: its
    folder}. A sandbox loads such a provider as the household's assistant's own integration (DETAILS P6.2.3), and no
    other custom integration (worker._folder)."""
    from homeassistant.loader import IntegrationNotLoaded, async_get_loaded_integration
    found = {}
    if getattr(hass, "config_entries", None) is None:
        return found  # Nothing set up yet: no assistant.
    for entity in er.async_get(hass).entities.values():
        if entity.domain != "conversation" or (entry := hass.config_entries.async_get_entry(
                entity.config_entry_id or "")) is None or entry.domain not in hass.config.components:
            continue  # Not an assistant, or its provider isn't set up at home.
        try:
            integration = async_get_loaded_integration(hass, entry.domain)
        except IntegrationNotLoaded:
            continue
        if not integration.is_built_in:
            found[entry.domain] = str(integration.file_path)
    return found


def assistant_of(hass, agent_id):
    """A conversation agent's assistant as it's set up now, for a sandbox (sandbox.load_assistant): its provider's
    config entry in HA's storage form, with only the agent's subentry, and the agent's registry identity. CaseError
    when it's no longer set up."""
    if (getattr(hass, "config_entries", None) is None or (agent := er.async_get(hass).async_get(agent_id or "")) is None
            or (entry := hass.config_entries.async_get_entry(agent.config_entry_id or "")) is None):
        raise CaseError(GONE)
    if agent.config_subentry_id is None:
        raise CaseError("This assistant keeps no settings of its own to replay it with.")
    # HA's storage form as it is, the provider's key in it, unread here: it goes only to the sandbox's worker
    # (sandbox.load_assistant). How HA found the entry is no part of the assistant.
    stored = {**entry.as_dict(), "discovery_keys": {}}
    stored["subentries"] = [s for s in stored["subentries"] if s["subentry_id"] == agent.config_subentry_id]
    return {"entry": stored, "agent": {"entity_id": agent.entity_id, "unique_id": agent.unique_id,
                                       "platform": agent.platform, "config_subentry_id": agent.config_subentry_id}}
