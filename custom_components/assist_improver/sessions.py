"""The sessions the proposer and reviewer work over: a short brief of each, always at hand, and its full recording,
loaded only when a tool or a check opens it.

Why each piece is there (what it helps the roles do):
- A brief (when, the user's requests and what heard them, the devices, names and areas its calls touched, whether it
  can be replayed) lets code list, filter and search sessions, and find the ones a change would apply to, without
  loading them. Briefs are kept between runs (BriefCache), so a recording is read in full once to make its brief.
- A full recording (about 9 MB in memory) is what read_session, read_session_turn, device_details and the
  sandboxes need. At most LOADED stay loaded; the household (today's setup at the newest replayable session's
  moment) and the assistant's configuration stay for the whole run.
- where_it_applies: the sessions one of a change's devices heard, those whose recorded calls or requests touch its
  devices, their names or areas, and every session on an assistant whose own instructions it edits. Sessions without
  friction come first: they're where a rule could misfire on requests that already work. The resolution signals
  (evidence.py) use the same test (without the assistants: an instruction edit doesn't change how Home Assistant
  resolves a call; a sentence trigger's change could affect any), so a session no change could affect isn't replayed.
"""

from collections import Counter, OrderedDict
import re

from homeassistant.helpers.storage import Store

from .cases import CaseError, asked, replayable_turns
from .const import DOMAIN, STORAGE_VERSION
from .digest import _naming
from .exploration import session_view
from .failures import contained
from .instructions import is_edit, ran_with

LOADED = 12  # Full recordings loaded at once, besides the household's and the assistant's.
PAGE = 20  # Sessions per list_sessions page.
APPLIES_SHOWN = 12  # Sessions where a change applies, listed with a draft; the count covers the rest.
STATES = ("open_friction", "without_friction", "not_analysed")
# A brief made by an earlier format is made again (2: which assistant the session used; 3: the devices a session
# touched read the one record of what happened, 0.40.34; 4: one Home Assistant answered can be replayed, and what
# heard it).
BRIEF_FORMAT = 4


def short(recording_id):
    return recording_id[:8]


def brief(view, recording_id):
    """What code needs to list, search and match a session, from its full recording."""
    turns = view.digest["turns"]
    calls = [s for t in turns for s in t["assistant"] if s.get("calls")]
    words, entities, domains, called = set(), set(), set(), set()
    for call in calls:
        for key, value in (call.get("args") or {}).items():
            for item in value if isinstance(value, list) else [value]:
                if not isinstance(item, str):
                    continue
                if key == "domain":
                    domains.add(item.casefold())
                elif "." in item and " " not in item:
                    entities.add(item)
                else:
                    words.add(item.casefold())
    try:
        called = view.devices_called()
        entities |= view.devices_touched()
    except (KeyError, IndexError, TypeError):
        pass
    used = ran_with(view.recording) or {}
    return {"recording_id": recording_id, "session": short(recording_id), "started": view.digest["started"],
            "turns": len(turns), "requests": [(t.get("user_says") or "").strip()[:300] for t in turns],
            # The devices, and their satellites' entities, that heard it.
            "heard_by": sorted({said[k] for said in map(asked, view.turns) for k in ("device_id", "satellite_id")
                                if said[k]}),
            "words": sorted(words), "entities": sorted(entities), "domains": sorted(domains), "called": sorted(called),
            "live_context": any(str(c["calls"]).endswith("GetLiveContext") for c in calls),
            "replayable": bool(replayable_turns(view.recording)), "assistant": view.assistant is not None,
            # Which assistant it used (its config subentry), and its name then.
            "assistant_target": used.get("target"), "assistant_title": used.get("title"),
            "assist_tools": [t["name"] for t in view.digest.get("capabilities", {}).get("assist_tools", [])]}


class BriefCache:
    """Briefs kept between runs, by recording; one is made again when its recording changes (its index entry)."""

    def __init__(self, hass):
        self.store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.session_briefs", private=True, atomic_writes=True)
        self.briefs, self.loaded = {}, False

    async def _load(self):
        if not self.loaded:
            self.briefs = ((await self.store.async_load()) or {}).get("briefs", {})
            self.loaded = True

    async def get(self, recorder, recording_id):
        await self._load()
        stamp = _stamp(recorder.index.get(recording_id, {}))
        kept = self.briefs.get(recording_id)
        if kept and kept.get("stamp") == stamp:
            return kept["brief"], None
        view = await session_view(recorder.hass, await recorder.export(recording_id))
        made = await recorder.hass.async_add_executor_job(brief, view, recording_id)  # Reads it all: off the loop.
        self.briefs[recording_id] = {"stamp": stamp, "brief": made}
        return made, view

    async def save(self, recorder):
        self.briefs = {k: v for k, v in self.briefs.items() if k in recorder.index}
        await self.store.async_save({"briefs": self.briefs})

    async def drop(self, recorder, *recording_ids):
        """Deleted recordings' briefs go from the store too, loaded first if no proposal has read it yet."""
        await self._load()
        for recording_id in recording_ids:
            self.briefs.pop(recording_id, None)
        await self.save(recorder)


def _stamp(summary):
    return [summary.get("status"), summary.get("user_turns"), summary.get("stored", "full"), summary.get("updated"),
            BRIEF_FORMAT]


async def catalog(cache, recorder, recording_ids):
    """(briefs, the household's view, the assistant's view) for these recordings, reading in full only those with
    no brief yet (one at a time) and the two views the whole run needs."""
    # The newest so far that could be the household's view (replayable, else any) or the assistant's, each with its
    # view if this run read it in full: no other view is held (each is megabytes), and an earlier one wins a tie.
    briefs, best = [], {}
    for recording_id in recording_ids:
        # Still being recorded, or not a conversation the tools can read (expected): left out. Anything else is a
        # problem of the run's, and the others go on.
        async with contained("propose", short(recording_id), expected=(CaseError, ValueError, KeyError)) as one:
            made, view = await cache.get(recorder, recording_id)
        if one.failed:
            continue
        briefs.append(made)
        for role, fits in (("replayable", made["replayable"]), ("any", "replayable" not in best),
                           ("assistant", made["assistant"])):
            if fits and (role not in best or (made["started"] or "") > (best[role][0]["started"] or "")):
                best[role] = (made, view)
        if "replayable" in best:
            best.pop("any", None)
        del view  # Not held while the next is read.
    await cache.save(recorder)
    kept = {made["recording_id"]: view for made, view in best.values() if view is not None}
    household_id = next((best[r][0]["recording_id"] for r in ("replayable", "any") if r in best), None)
    assistant_id = best["assistant"][0]["recording_id"] if "assistant" in best else None

    async def view_of(recording_id):
        if recording_id is None:
            return None
        return kept.get(recording_id) or await session_view(recorder.hass, await recorder.export(recording_id))
    household = await view_of(household_id)
    assistant = household if assistant_id == household_id else await view_of(assistant_id)
    return briefs, household, assistant


class _Views:
    """sessions.views: the loaded sessions' views by session (all of them when built from views)."""

    def __init__(self, sessions):
        self._sessions = sessions

    def get(self, session, default=None):
        return self._sessions._view(session) or default

    def __getitem__(self, session):
        view = self._sessions._view(session)
        if view is None:
            raise KeyError(session)
        return view

    def __contains__(self, session):
        return session in self._sessions.briefs

    def __iter__(self):
        return iter(sorted(self._sessions.briefs))

    def __len__(self):
        return len(self._sessions.briefs)

    def items(self):
        return [(s, v) for s in sorted(self._sessions.briefs) if (v := self._sessions._view(s)) is not None]

    def values(self):
        return [v for _, v in self.items()]


class SessionSet:
    """Analyses and briefs of every session, with full views loaded on demand. Built from views (offline tests and
    one-off checks: every view stays loaded) or from briefs with a loader (a run)."""

    def __init__(self, analyses, views=(), *, briefs=None, loader=None, household=None, assistant=None):
        self.analyses = {short(a["recording_id"]): a for a in analyses}
        self._loaded, self._loader = OrderedDict(), loader
        if views:
            self._loaded.update({short(a["recording_id"]): v for a, v in zip(analyses, views)})
            self.briefs = {short(a["recording_id"]): brief(v, a["recording_id"]) for a, v in zip(analyses, views)}
            household = max(views, key=lambda v: (bool(replayable_turns(v.recording)), v.digest["started"]))
            assistant = next((v for v in sorted(views, key=lambda v: v.digest["started"], reverse=True)
                              if v.assistant), None)
        else:
            self.briefs = {b["session"]: b for b in briefs or [] if b["session"] in self.analyses}
        self.household, self.assistant_view = household, assistant
        # The household is today's setup, never a session as it went: only the assistant's view stands for one.
        self._pinned = {short(assistant.recording["id"]): assistant} if assistant is not None else {}
        self.views = _Views(self)

    def _view(self, session):
        if session in self._loaded:
            self._loaded.move_to_end(session)
            return self._loaded[session]
        return self._pinned.get(session)

    async def load(self, session):
        """A session's full view, loaded if need be; None if there's no such session or it can't be read."""
        session = (session or "")[:8]
        if (view := self._view(session)) is not None:
            return view
        if session not in self.briefs or self._loader is None:
            return None
        # One that can't be read is None (expected); one that fails otherwise is a problem of the run's too.
        async with contained("propose", session, expected=(CaseError, ValueError)) as one:
            view = await self._loader(self.briefs[session]["recording_id"])
        if one.failed:
            return None
        self._loaded[session] = view
        while len(self._loaded) > LOADED:
            self._loaded.popitem(last=False)
        return view

    def state(self, session):
        """open_friction, without_friction or not_analysed."""
        from .hypotheses import friction_by_goal
        analysis = self.analyses.get(session) or {}
        if friction_by_goal(analysis):
            return "open_friction"
        return "not_analysed" if analysis.get("not_analysed") else "without_friction"

    def counts(self):
        return dict(Counter(self.state(s) for s in self.briefs))

    def page(self, *, page=1, state=None, device=None, area=None, words=None, names=None):
        """One page of sessions, newest first, filtered: by state, a device (its entity_id, or a name: names maps
        entity ids to their names and aliases), an area, or words in the user's requests."""
        wanted = []
        needle = (words or "").casefold().strip()
        device_ids = _matching_devices(device, names) if device else None
        place = (area or "").casefold().strip()
        for session, b in sorted(self.briefs.items(), key=lambda kv: kv[1]["started"] or "", reverse=True):
            if state and state != "all" and self.state(session) != state:
                continue
            if device_ids is not None and not (device_ids & set(b["entities"]) or any(
                    n in w for n in _names_of(device_ids, names) for w in b["words"])):
                continue
            if place and not any(place in w for w in b["words"]) and not any(place in r.casefold() for r in b["requests"]):
                continue
            if needle and not any(needle in r.casefold() for r in b["requests"]):
                continue
            wanted.append(session)
        pages = max(1, -(-len(wanted) // PAGE))
        page = min(max(1, page), pages)
        rows = [self.row(s) for s in wanted[(page - 1) * PAGE:page * PAGE]]
        return {"sessions": rows, "page": page, "pages": pages, "total": len(wanted),
                **({"next": f"list_sessions with page {page + 1} (same filters)"} if page < pages else {})}

    def row(self, session):
        b = self.briefs[session]
        requests = b["requests"]
        return {"session": session, "started": (b["started"] or "")[:16], "turns": b["turns"],
                "first_request": requests[0][:160] if requests else "",
                **({"more_requests": len(requests) - 1} if len(requests) > 1 else {}),
                "state": self.state(session)}

    def where_it_applies(self, footprint, exclude=()):
        """The sessions a change would apply to, without friction first, then newest: (rows, how many in all)."""
        found = []
        for session, b in self.briefs.items():
            if session in exclude:
                continue
            why = applies(b, footprint)
            if why:
                found.append((self.state(session) == "open_friction", b["started"] or "", session, why))
        found.sort(key=lambda f: f[1], reverse=True)  # Newest first...
        found.sort(key=lambda f: f[0])  # ...within: sessions without open friction, then those with it.
        rows = [{**self.row(s), "touches": why} for _, _, s, why in found[:APPLIES_SHOWN]]
        return rows, len(found)


def _matching_devices(device, names):
    device = device.strip()
    if "." in device and " " not in device:
        return {device}
    wanted = device.casefold()
    return {e for e, known in (names or {}).items() if any(wanted == n or wanted in n for n in known)}


def _names_of(entity_ids, names):
    return {n for e in entity_ids for n in (names or {}).get(e, ()) if len(n) >= 3}


def footprint(changes, household, touched):
    """What a set of changes touches, for matching sessions: devices (touched: what Home Assistant reads in them,
    changes.referenced; a device with each of its entities), their names and aliases (and the names they give), their
    areas and those the changes name (one put in a room is in what's asked of the room, and of its floor), their
    domains, whether it changes what Assist can see, and the assistants whose own instructions it edits."""
    source = household.source
    entities = touched["entities"] | {e for e, entry in source.get("entities", {}).items()
                                      if entry.get("device_id") in touched["devices"]}
    names, areas = set(), set()
    for change in changes:
        config = change.get("config") if isinstance(change.get("config"), dict) else {}
        for name in (change.get("name"), change.get("name_by_user"), *(change.get("aliases") or []),
                     config.get("alias"), config.get("name")):
            if isinstance(name, str) and name.strip():
                names.add(name.casefold().strip().replace("_", " "))
    for entity_id in entities:
        names |= device_names(household, entity_id)
        areas.add(_naming(source, entity_id)[1])
    for area_id in touched["areas"]:
        area = source.get("areas", {}).get(area_id) or {}
        areas |= {area.get("name"), (source.get("floors", {}).get(area.get("floor_id")) or {}).get("name")}
    return {"devices": entities | touched["devices"], "names": {n for n in names if len(n) >= 3},
            "areas": {a.casefold() for a in areas if a},
            "domains": {e.split(".", 1)[0] for e in entities},
            "exposure": any(c.get("kind") == "registry" and "expose" in c
                            or c.get("kind") in ("script", "scene") and c.get("expose") is not False for c in changes),
            "assistants": {c["target"] for c in changes if is_edit(c) and c.get("target")}}


def device_names(household, entity_id):
    """A device's name and aliases, casefolded."""
    name, _, aliases = _naming(household.source, entity_id)
    return {n.casefold() for n in (name, *aliases)}


def alike(briefs):
    """Sessions that went the same way, as one, the newest standing for them: {session: how many it stands for}. They're
    those with the same requests, heard by the same device, whose calls say the same and were at the same devices."""
    same = {}
    for b in sorted(briefs, key=lambda b: b["started"] or ""):
        went = str([b[k] for k in ("requests", "heard_by", "words", "domains", "called")])
        same.setdefault(went, []).append(b["session"])
    return {sessions[-1]: len(sessions) for sessions in same.values()}


def applies(b, fp):
    """Why a change could apply to a session (what of it the session's calls or requests touch, or heard it), or
    None."""
    if fp["devices"] & {*b["entities"], *b["heard_by"]}:
        return "its devices"
    text = "\n".join([*b["words"], *(r.casefold() for r in b["requests"])])
    for kind in ("names", "areas"):  # Where a word starts, which only a Latin letter right before one rules out: "den"
        # isn't in "garden", "küche" is in "küchenlicht", and one in a script without spaces is found.
        if fp[kind] and re.search(f"(?<![a-zà-öø-ɏḁ-ỿ])({'|'.join(map(re.escape, fp[kind]))})", text):
            return f"their {kind}"
    if b.get("assistant_target") and b["assistant_target"] in fp.get("assistants", ()):
        return "its assistant's instructions"
    if fp["exposure"] and (b["live_context"] or fp["domains"] & set(b["domains"])):
        return "what Assist can see"
    return None
