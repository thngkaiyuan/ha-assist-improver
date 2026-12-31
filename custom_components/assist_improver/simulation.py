"""What Assist did in a conversation, and in a replay of it, told the same way: who made each change (told), and what a
replay compares itself with.

Replays themselves run in a sandboxed HA instance (sandbox.py, replay.py).
"""

from datetime import datetime
import math
from types import SimpleNamespace

from . import happened, targets
from .cases import CaseError, calls_in
from .digest import requests_of
from .happened import at_home, for_others
from .standin import MOVERS, TARGETS, UNDERWAY, attribute_of, trigger_only

FOLLOW_ON = 10  # Seconds within which a same-device change counts as a follow-on of an assistant change.
SETTLES = {(moving, end) for end, moving in UNDERWAY.items()}  # A mover on its way to an end, then there.
# Who made a change (its "by"): Assist; its follow-on; a person signed in (told); someone else between a replay's
# turns (measures.replay_view); anyone else.
BY_ASSISTANT = "assistant"
BY_FOLLOW_ON = "follow-on of an assistant change on the same physical device"
BY_PERSON = "a person (signed in to Home Assistant)"
ASSISTANT = (BY_ASSISTANT, BY_FOLLOW_ON)
BETWEEN_TURNS = "someone else, between turns"
NOBODY = "not the assistant (a person at the device or app, an automation, or the device itself)"


class UnsupportedSimulation(CaseError):
    pass


def entry(change, turn, label="change"):
    """A logged change (recorder.change_record) as the views read it: its turn, old and new state, who made it (by: None
    until told, its context with it till then), whether it's a reading (label: digest.kept's), and each attribute it
    changed, a light's brightness as a percentage too (brightness_pct)."""
    old, new = change.get("old") or {}, change.get("new") or {}
    before, after = old.get("attributes") or {}, new.get("attributes") or {}
    moved = {k: [before.get(k), after.get(k)] for k in sorted(set(before) | set(after))
             if before.get(k) != after.get(k) and k != "friendly_name"}
    if change["entity_id"].startswith("light.") and "brightness" in moved:
        moved["brightness_pct"] = [None if v is None else round(int(v) * 100 / 255) for v in moved["brightness"]]
    return {"entity_id": change["entity_id"], "at": change["at"], "during_turn": turn, "old": old.get("state"),
            "new": new.get("state"), "by": None, **({"reading": True} if label == "reading" else {}),
            **({"attributes_changed": moved} if moved else {}), "context": new.get("context") or {}}


def causes(log, requests):
    """{context ID: (how directly these requests caused the changes that carry it, from when on)}, for each context a
    log of changes explains: 0, their own; 1, set off by them, down any chain; None, something else's. requests:
    {context ID: when its words came}, as nothing before them is its doing: a voice satellite listening for them has
    its context already. Home Assistant ties what a change sets off to it by its parent; an automation with none ran by
    itself (at its time), and changes under the context of what it does. A context that isn't here is explained by
    nothing."""
    out = {i: (0, at) for i, at in requests.items()}
    for change in log:
        context = (change.get("new") or {}).get("context") or {}
        parent = context.get("parent_id")
        if context.get("id") and (parent or change["entity_id"].startswith("automation.")):
            how, since = out.get(parent, (None, ""))
            out.setdefault(context["id"], (None if how is None or change["at"] < since else 1, ""))
    return out


def named(turn):
    """The settings a turn's action calls named (their data, but whom it's for): what Assist set in it. None where its
    calls weren't recorded."""
    actions = turn.get("actions")
    return None if actions is None else {k for a in actions for k in a.get("data") or {} if k not in TARGETS}


def told(changes, turns, source, caused):
    """Who made each change (its by): the one rule, for a conversation and a replay of it alike (DETAILS P9.12.2).
    changes: each an entry, as logged; one told before stays as told. turns: {number: each turn so far, as
    cases.recording_turns gives it}. source: the home, whose registry says which physical device an entity is on.
    caused: what the whole log says caused them (causes).

    Assist's is what its requests did (_who). One credited to it only indirectly is held to carrying through Assist's
    change to it earlier in that turn (_Assisted.carries) when it comes after a more direct one (an automation Assist's
    change set off) or, named only by Assist's results, after the turn's reply: else it's someone's, putting it back.

    Its follow-on is what a device Assist called does with its own actions, under the same request (follow_ons: a
    template light's helper); a change by no one signed in that ends a move Assist or its follow-on started (a blind
    opening, then open), however long it took; and one, within FOLLOW_ON seconds of Assist's last on the same physical
    device, that only carries that through: on an entity Assist changed (ever before it), the state it set, reported
    again or settling, with nothing it set set back; on another, the device's own reaction (a fan's climate turning off
    with it). Anything else is someone's, a correction above all."""
    since = lambda c, at: (datetime.fromisoformat(c["at"]) - datetime.fromisoformat(at)).total_seconds()  # noqa: E731
    # Whether the log names its requests: not a recording from before identity capture.
    known = any(how == 0 for how, _ in caused.values())
    said = {n: SimpleNamespace(
        inside=follow_ons(t), named=named(t),
        acted=set().union(*(happened.succeeded(c) for c in calls_in(t["messages"]))),
        replied=max((m["created"] for m in t["messages"] if m["role"] == "assistant"), default=None))
        for n, t in turns.items()}
    before = SimpleNamespace(inside=(), named=None, acted=())  # The first turn.
    assisted, last = {}, {}  # What Assist changed so far: {entity: _Assisted}, {physical device, or entity: when last}.
    mover = {}  # {entity: who last changed its state}; its own reports on its way (its position) leave it moving.
    for c in changes:
        entity, turn = c["entity_id"], said.get(c["during_turn"], before)
        device = ((source.get("entities") or {}).get(entity) or {}).get("device_id") or entity
        own, how = assisted.get(entity), 0
        if c["by"] is None:
            c["by"], how = _who(c, turn, caused, known)
            direct = own.how.get(c["during_turn"]) if own else None  # How directly Assist changed it this turn.
            if c["by"] == BY_ASSISTANT and entity in turn.inside:
                c["by"] = BY_FOLLOW_ON
            elif how and direct is not None and (
                    direct < how or how == 2 and turn.replied and since(c, turn.replied) > 0) and not own.carries(c):
                c["by"] = NOBODY
            if c["by"] == NOBODY and ((c["old"], c["new"]) in SETTLES and mover.get(entity) in ASSISTANT or (
                    at := last.get(device)) and since(c, at) <= FOLLOW_ON and (not own or own.carries(c))):
                c["by"] = BY_FOLLOW_ON
        if c["by"] == BY_ASSISTANT:
            assisted.setdefault(entity, _Assisted()).add(c, how, turn.named)
            last[device] = c["at"]
        if c["old"] != c["new"]:
            mover[entity] = c["by"]
    return changes


def _who(change, turn, caused, known):
    """(who made a change, how indirectly that's told): Assist, whose request caused it (causes: 0 or 1); or 2, where
    nothing explains it but the turn's action saying it acted on the entity: Home Assistant's own set-temperature and
    to-do intents pass no context on, nor does a slow device, and a recording from before identity capture has none. A
    signed-in person, or nobody known."""
    context = change.pop("context")
    (how, since), person = caused.get(context.get("id"), (2, "")), context.get("user_id")
    how = None if change["at"] < since else how
    # Before identity capture (not known), what Assist did carried the person's too. Nothing Assist calls sets a reading.
    if how in (0, 1) or how == 2 and change["entity_id"] in turn.acted and not (
            person and known or change.get("reading") and change["old"] != change["new"]):
        return BY_ASSISTANT, how
    return BY_PERSON if person else NOBODY, 0


def _point(value):
    """A number, or a list of numbers (a colour), as coordinates; None for anything else."""
    values = list(value) if isinstance(value, (list, tuple)) else [value]
    return values if values and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values) else None


def _set_back(was, left, now):
    """Whether an attribute Assist changed from was to left now reads as set back, rather than as left where Assist
    put it: a number or a colour nearer where it was than where Assist left it (a device rounding a setpoint or a
    colour temperature, a blind on its way, stays Assist's); anything else, whatever isn't Assist's value. With
    nothing there before, nothing can be set back."""
    if was is None or now == left:
        return False
    points = [_point(v) for v in (was, left, now)]
    if all(points) and len({len(p) for p in points}) == 1:
        return math.dist(points[2], points[0]) < math.dist(points[2], points[1])
    return True


class _Assisted:
    """What Assist did to one entity so far (told)."""

    def __init__(self):
        self.how = {}  # {turn: how directly it changed it then, at best (_who)}
        self.state = self.brightness = None  # The state it last set, and the brightness.
        self.was, self.left = {}, {}  # Each other attribute it set: as it was before, and as Assist last left it.

    def add(self, change, how, named):
        """Another change Assist made. What it set is what its calls in that turn named (named), or every attribute its
        change moved, where a turn's calls weren't recorded (None)."""
        turn, moved = change["during_turn"], change.get("attributes_changed") or {}
        self.how[turn] = min(how, self.how.get(turn, how))
        self.state, self.brightness = change["new"], moved.get("brightness_pct", (None, self.brightness))[1]
        for k, (old, new) in moved.items():
            if (named is None or k in named) and k not in targets.BRIGHTNESS:
                self.was.setdefault(k, old)
                self.left[k] = new

    def carries(self, later):
        """Whether a later change only carries Assist's through: the state Assist's latest set, or settling from it,
        with a brightness Assist set near it and nothing else it set set back. What the device reports on its own and
        what Assist never set may move with it."""
        moved = later.get("attributes_changed") or {}
        now = moved.get("brightness_pct", (None, None))[1]
        return (later["new"] == self.state or (self.state, later["new"]) in SETTLES) and (
            self.brightness is None or now is None
            or abs(now - self.brightness) <= targets.TOLERANCE * 100  # Points of its percentage.
        ) and not any(_set_back(self.was[k], self.left[k], now) for k, (_, now) in moved.items() if k in self.left)


def its_own(change, caused):
    """Whether a request caused a logged change, by its context (causes): all that a replay is held to, since a device
    only Assist's results name may have moved by itself (someone at its switch, a TV losing its connection)."""
    how, since = caused.get(((change["new"] or {}).get("context") or {}).get("id"), (None, ""))
    return how is not None and change["at"] >= since


def assist_changes(log, caused):
    """The changes of a log ([(change, as told)]) that a replay's turn is compared with its recording's by (DETAILS
    P6.6.1): all that the turn's request did, whenever it came (caused: what it caused, causes), an automation it set
    off that put a device back among them, but not a device's own follow-on."""
    return [made for change, made in log if made["by"] != BY_FOLLOW_ON and its_own(change, caused)]


def assist_transitions(log, caused):
    """The state changes among them (assist_changes)."""
    return [{k: c[k] for k in ("entity_id", "old", "new")} for c in assist_changes(log, caused) if c["old"] != c["new"]]


def underway(log, source):
    """Whether something was underway in the home as a turn began (source: its snapshot), whoever set it off: an
    automation or a script was running (Home Assistant's count of its runs, current), or a change of the conversation's
    log ([(change, as told)]) from then on carries a context, or a parent, that one before it had as its own (a trigger
    that holds for a while)."""
    contexts = [(c["at"] < source["at"], (c["new"] or {}).get("context") or {}) for c, _ in log]
    before = {c.get("id") for early, c in contexts if early} - {None}
    return any(before & {c.get("id"), c.get("parent_id")} for early, c in contexts if not early) or any(
        s["attributes"].get("current") for e, s in source["states"].items() if e.startswith(("automation.", "script.")))


def moved_by_others(view, turns, turn):
    """What others in the home moved between the recorded turn before this one and this one: each state and attribute
    this turn's snapshot shows otherwise than the turn before's left it, Assist's own changes on it: its_own, and a
    device it set moving getting there (a door closed, past what Home Assistant puts down to the request). A replay
    applies them on top of what it did itself (sandbox.observe); it doesn't do a device's own reaction, so that's
    among them, as is what only Assist's results name. view: the conversation's (exploration.SessionView). {entity_id:
    {"state"?: new, "attributes": {name: new}, "removed": [name]}}"""
    before = turns[turn["number"] - 2]
    start, end = before["source"]["at"], turn["source"]["at"]
    left, moving = dict(before["source"]["states"]), {}  # moving: Assist's last state for each device, from the start.
    for change, made in view.log:
        if change["at"] >= end:
            continue
        entity_id, old, new = change["entity_id"], made["old"], made["new"]
        own = its_own(change, view.caused) or moving.get(entity_id) == old and (old, new) in SETTLES
        if own or new != old:  # A door's own reports on its way (its position) leave it moving.
            moving[entity_id] = new if own else None
        if own and change["at"] >= start:
            left[entity_id] = change["new"]
    out = {}
    for entity_id, now in turn["source"]["states"].items():
        if (was := left.get(entity_id)) is None:
            continue  # New since: the replay's home never had it.
        old, new = was.get("attributes") or {}, now.get("attributes") or {}
        move = {"attributes": {k: v for k, v in new.items() if k not in old or old[k] != v},
                "removed": sorted(set(old) - set(new)), **({"state": now["state"]} if now["state"] != was["state"] else {})}
        if "state" in move or move["attributes"] or move["removed"]:
            out[entity_id] = move
    return out


def ended(recording):
    """The home as a recording's conversation ended: its last turn's snapshot, each state as the recorded changes after
    it left it, at the recording's end (its last recorded activity or change, whichever is later)."""
    last = recording["turns"][-1]["source"]
    states, at = dict(last.get("states") or {}), last.get("at")
    for change in sorted((c for c in recording.get("state_changes", []) if c["at"] >= (at or "")),
                         key=lambda c: c["at"]):
        if change.get("new") is None:
            states.pop(change["entity_id"], None)
        else:
            states[change["entity_id"]] = {**change["new"], "entity_id": change["entity_id"]}
        at = max(at or "", change["at"])
    return {**last, "states": states, "at": max(recording.get("last_activity") or "", at or "")}


def _targets(action):
    """The entities an action call names (its entity_id, one or a list)."""
    named = (action.get("data") or {}).get("entity_id") or []
    return {e.strip() for e in (named.split(",") if isinstance(named, str) else named) if isinstance(e, str)}


def recorded(recording, tools=()):
    """What a replay's sandbox answers as the recording did (sandbox.seed): the tools the assistant had beyond Home
    Assistant's Assist today (tools: today's names), as recorded; each tool call's result; each device that failed in
    a turn (failed_on), with its errors and the turn's moment (its at); and what each media search played, by the
    media players it played on."""
    turns, specs = recording.get("turns") or [], {}
    for turn in turns:
        for spec in (turn.get("prepared") or {}).get("tools") or []:
            if spec["name"] not in tools:
                specs.setdefault(spec["name"], spec)
    calls = calls_in((recording.get("chat_log") or {}).get("content") or [])
    actions = [a for turn in turns for a in turn.get("actions") or []]
    failed = [{"entity_id": e, "errors": errors, "at": turn["source"]["at"]} for turn in turns
              for e, errors in failed_on(turn, recording.get("state_changes", [])).items()]
    played = [a for a in actions if a["action"] == "media_player.play_media"]
    media = [found for c in calls if isinstance(c["result"], dict) and isinstance(
        found := ((c["result"].get("data") or {}).get("speech_slots") or {}).get("media"), dict)]
    return {"tools": list(specs.values()),
            "results": [{"tool_name": c["tool"], "tool_args": c["args"], "result": c["result"]} for c in calls],
            "failed": failed,
            "media": [{"entity_ids": sorted({e for a in played if (a.get("data") or {}).get("media_content_id")
                                             == m.get("media_content_id") for e in _targets(a)}), "media": m}
                      for m in media]}


def follow_ons(turn):
    """What a device one turn's request called did with its own actions (a template light switching its helper; the
    turn's recorded action calls, DETAILS P8.2.10): the entities called inside a call to a device (any but one for
    others: happened.for_others), but those the request called itself. Home Assistant carries them out as it runs that
    device, so they're its follow-on, not changes Assist made itself; a replay's sandbox stands in for the device
    instead (P11.1)."""
    actions = turn.get("actions") or []

    def in_a_device(index):
        while (index := actions[index].get("under")) is not None:
            if not for_others(actions[index]):
                return True
        return False
    called = {e for a in actions if a.get("under") is None for e in _targets(a)}
    return {e for i, a in enumerate(actions) if in_a_device(i) for e in _targets(a)} - called


def failed_on(turn, changes):
    """The devices one turn's request asked something of that failed (happened.at_home: what Home Assistant refused as
    invalid, it refuses again itself) and that it left as they were, each with the actions that failed on it and
    their errors ({action: error}): a replay is held to them failing again. Not one the request changed all the same
    (tried again, one lamp of several, its answer lost), nor one another device called (follow_ons). turn, changes:
    the recording's, or a replay's own actions and changes in it."""
    if not (failed := [a for a in turn.get("actions") or [] if at_home(a)]):
        return {}
    caused = causes(changes, requests_of(turn))
    spared = follow_ons(turn) | {c["entity_id"] for c in changes if its_own(c, caused)}
    out = {}
    for a in failed:
        for e in happened.named(a["action"], a.get("data") or {}, turn["source"]) - spared:
            out.setdefault(e, {})[a["action"]] = a["error"]
    return out


def assist_settings(view, turn):
    """What the recorded Assist set on devices' settings in one turn, as a replay's are compared with it (DETAILS
    P6.6.1): {entity: [{setting: value}]}, as they stood by its reply, then after each later call, each setting named
    as its device shows it (targets.target: a cover's position as current_position), as the turn's call log asked it
    (each call that didn't fail, on the entities it names but a device's own follow-ons, its fields that name a
    setting: targets.known), else, in a recording from before one was kept, each setting its own changes moved, as they
    left it. What a device reports beyond what it was asked (the track a playlist it was asked to play is on) isn't
    Assist's doing."""
    out = {}

    def set_to(entity, at, settings):
        if settings:
            stood = out.setdefault(entity, [{}])
            if at > turn["ended"]:
                stood.append(dict(stood[-1]))
            stood[-1].update(settings)
    if turn["actions"] is not None:
        follow = follow_ons(turn)
        for action in (a for a in turn["actions"] if not a.get("error")):
            data = action.get("data") or {}
            for entity in happened.named(action["action"], data, turn["source"]) - follow:
                domain = entity.split(".", 1)[0]
                set_to(entity, action.get("at", ""), {attribute_of(domain, k): v for k, v in data.items()
                                                      if targets.known(domain, k)})
    else:
        caused = causes((c for c, _ in view.log), requests_of(turn))
        for change in assist_changes(view.log, caused):
            settable = targets.settable(change["entity_id"].split(".", 1)[0])
            set_to(change["entity_id"], change["at"], {k: new for k, (_, new) in (
                change.get("attributes_changed") or {}).items() if k in settable and new is not None})
    return out


def same_settings(domain, asked, attributes, found):
    """Whether a replayed device holds the settings the recorded Assist set on it (assist_settings), as targets.holds
    reads them, each where the replay shows that setting (a light switched on with none named comes on at the level
    it remembers, which only the real light knew)."""
    return targets.holds(domain, {k: v for k, v in asked.items() if any(
        attributes.get(a) is not None for a in targets.representing(domain, k))}, attributes, found)


def reports_movement(recording):
    """The devices the recording shows reporting their movement (a garage door "closing", a lock "locking"): their
    stand-ins in a replay report it the same way (standin.StandIn.hold)."""
    moving = set(UNDERWAY.values())
    seen = [(c["entity_id"], (c.get(side) or {}).get("state")) for c in recording.get("state_changes", [])
            for side in ("old", "new")]
    seen += [(e, (s or {}).get("state")) for t in recording.get("turns", [])
             for e, s in ((t.get("source") or {}).get("states") or {}).items()]
    return sorted({e for e, state in seen if state in moving and e.split(".", 1)[0] in MOVERS})


def setting_off(transitions):
    """Transitions as a reproduction compares them: a device that reports its movement by where it set off for (a
    garage door closing), not by its getting there (closed), which its travel time puts before the reply or after it;
    what only shows when it was used (standin.trigger_only: a scene, a button, a script) by its being used, never when,
    nor when a script got done. A script stopped is compared."""
    used, out = set(), []
    for t in transitions:
        entity = t["entity_id"]
        if t["new"] != "off" and trigger_only(entity.split(".", 1)[0]):
            if entity not in used:
                out.append({"entity_id": entity, "old": None, "new": "used"})
            used.add(entity)
        elif (t["old"], t["new"]) not in SETTLES and entity not in used:
            out.append(t)
    return out


def same_effects(replay, recorded, least=0):
    """Whether a replayed turn's changes to a device are the recorded ones (per_entity's (old, new) pairs) up to one of
    them, at least the first few (least: what a request does late may come after the replay's turn). Up to it, neither
    changed the device, or both did from the same state and it ends where it did, the states the replay set coming in
    the recorded order. The recording may show more: a real device reports states of its own on its way (a climate
    device passing through another mode), which an emulated one doesn't."""
    def same(done):
        if not replay or not done:
            return replay == done
        then = iter(new for _, new in done)
        return replay[0][0] == done[0][0] and replay[-1][1] == done[-1][1] and all(new in then for _, new in replay)
    return any(same(recorded[:n]) for n in range(least, len(recorded) + 1))


def per_entity(transitions):
    return {e: [(t["old"], t["new"]) for t in transitions if t["entity_id"] == e]
            for e in {t["entity_id"] for t in transitions}}
