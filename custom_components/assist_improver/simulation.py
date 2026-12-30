"""What Assist did in a conversation, and in a replay of it, told the same way: who made each change (told), and what a
replay compares itself with.

Replays themselves run in a sandboxed HA instance (sandbox.py, replay.py).
"""

from datetime import datetime, timedelta
import math
from types import SimpleNamespace

from homeassistant.core import async_get_hass_or_none

from . import happened, targets, touchpoints
from .cases import CaseError, calls_in
from .digest import _text, kept, machinery, request_of
from .happened import at_home
from .standin import MOVERS, TARGETS, UNDERWAY, attribute_of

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


def under(context, asked):
    """Whether a change's context is one of these requests' (asked: request_of each) or was set off by one (its
    parent: a sentence trigger, an automation): the tag Home Assistant links a change to its request with."""
    return bool(asked & ({context.get("id"), context.get("parent_id")} - {None}))


def named(turn):
    """The settings a turn's action calls named (their data, but whom it's for): what Assist set in it. None where its
    calls weren't recorded."""
    actions = turn.get("actions")
    return None if actions is None else {k for a in actions for k in a.get("data") or {} if k not in TARGETS}


def told(changes, turns, source):
    """Who made each change (its by): the one rule, for a conversation and a replay of it alike (DETAILS P9.12.2).
    changes: each an entry, as logged; one told before stays as told. turns: {number: each turn so far, as
    cases.recording_turns gives it}. source: the home, whose registry says which physical device an entity is on.

    Assist's is what its turn's request did (_who). One credited to it only indirectly is held to carrying through
    Assist's change to it earlier in that turn (_carries) when it comes after a more direct one (an automation Assist's
    change set off) or, named only by Assist's results, after the turn's reply: else it's someone's, putting it back.

    Its follow-on is what a device Assist called does with its own actions, under the same request (follow_ons: a
    template light's helper), and a change by no one signed in, within FOLLOW_ON seconds of Assist's, that only carries
    that through: on an entity Assist changed (ever before it), the state it set, reported again or settling (a blind
    opening, then open), with nothing it set set back; on another entity of the same physical device, one Assist never
    changed, the device's own reaction (a fan's climate turning off with it). Anything else is someone's, a correction
    above all."""
    since = lambda c, at: (datetime.fromisoformat(c["at"]) - datetime.fromisoformat(at)).total_seconds()  # noqa: E731
    said = {n: SimpleNamespace(
        request=request_of(t), inside=follow_ons(t), named=named(t),
        results=[_text(m.get("result")) for m in t["messages"] if m["role"] == "tool_result"],
        replied=max((m["created"] for m in t["messages"] if m["role"] == "assistant"), default=None))
        for n, t in turns.items()}
    before = SimpleNamespace(request=None, inside=(), results=())  # The first turn.
    assists, near = {}, []  # Assist's changes so far: {entity: [(change, how indirectly)]}, [(device, when)].
    for c in changes:
        device = ((source.get("entities") or {}).get(c["entity_id"]) or {}).get("device_id")
        own, how = assists.setdefault(c["entity_id"], []), 0
        if c["by"] is None:
            turn = said.get(c["during_turn"], before)
            c["by"], how = _who(c, turn)
            late = how == 2 and turn.replied and since(c, turn.replied) > 0
            carries = bool(own) and _carries([(a, said[a["during_turn"]].named) for a, _ in own], c)
            if c["by"] == BY_ASSISTANT and c["entity_id"] in turn.inside:
                c["by"] = BY_FOLLOW_ON
            elif how and not carries and any(a["during_turn"] == c["during_turn"] and (late or direct < how)
                                             for a, direct in own):
                c["by"] = NOBODY
            if c["by"] == NOBODY and (carries and since(c, own[-1][0]["at"]) <= FOLLOW_ON if own else any(
                    d == device and 0 <= since(c, at) <= FOLLOW_ON for d, at in near)):
                c["by"] = BY_FOLLOW_ON
        if c["by"] == BY_ASSISTANT:
            own.append((c, how))
            if device:
                near.append((device, c["at"]))
    return changes


def _who(change, turn):
    """(who made a change, how indirectly that's told): Assist, by the tag of its turn's request: 0, or 1 for what the
    request set off; or 2, where only the turn's results name the entity: Home Assistant's own set-temperature and
    to-do intents pass no context on, nor does a slow device, and a recording from before identity capture has none. A
    signed-in person, or nobody known. A reading that moved its state (a sensor's value) is never Assist's: nothing it
    calls sets one, so its results naming it say nothing."""
    context = change.pop("context")
    if change.get("reading") and change["old"] != change["new"]:
        return NOBODY, 0
    if under(context, {turn.request}):
        return BY_ASSISTANT, int(context.get("id") != turn.request)
    # A person's own action, in the app or panel; before identity capture Assist's own carried the person's too.
    if turn.request and context.get("user_id") and not context.get("parent_id"):
        return BY_PERSON, 0
    if any(change["entity_id"] in result for result in turn.results):
        return BY_ASSISTANT, 2
    return BY_PERSON if context.get("user_id") else NOBODY, 0


def _brightness(change):
    return ((change.get("attributes_changed") or {}).get("brightness_pct") or [None, None])[1]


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


def _carries(assists, later):
    """Whether a later change on an entity Assist changed only carries Assist's change through (assists: Assist's
    changes to it before, oldest first, each with what its turn's calls named): the state Assist's latest set, or
    settling from it, with a brightness Assist set near it and nothing else it set set back. What the device reports on
    its own and what Assist never set may move with it: what Assist set is what its calls in that turn named (named),
    or every attribute its change moved, where a turn's calls weren't recorded (None)."""
    assist = assists[-1][0]
    if later["new"] != assist["new"] and (assist["new"], later["new"]) not in SETTLES:
        return False
    set_to = next((b for a, _ in reversed(assists) if (b := _brightness(a)) is not None), None)
    now = _brightness(later)
    if not (set_to is None or now is None or abs(now - set_to) <= targets.TOLERANCE * 100):  # Points of its percentage.
        return False
    was, left = {}, {}  # Each attribute Assist set: as it was before, and as Assist last left it.
    for change, keys in assists:
        for k, (old, new) in (change.get("attributes_changed") or {}).items():
            if (keys is None or k in keys) and k not in ("brightness", "brightness_pct"):  # A brightness: above.
                was.setdefault(k, old)
                left[k] = new
    return not any(_set_back(was[k], left[k], now) for k, (_, now) in (later.get("attributes_changed") or {}).items()
                   if k in left)


def _request_changes(recording, turn):
    """The changes the assistant made during one recorded turn, attributes too: the real changes HA attributes to the
    turn's request (under), until as long after the reply as HA puts what a device reports down to a command it got
    (recent_context): a real device may report a little after the reply (a relay's press, its last step)."""
    hass = async_get_hass_or_none()  # None in a worker, which hands a break to the real instance to report.
    recent = touchpoints.get(hass, "recent_context") if hass else touchpoints.resolve("recent_context")
    start, end = turn["source"]["at"], (datetime.fromisoformat(turn["ended"]) + timedelta(seconds=recent)).isoformat()
    gears = machinery(recording)  # The voice assistant's own entities change with every turn; they aren't the home.
    return [c for c in recording.get("state_changes", []) if start <= c["at"] <= end and c.get("old") and c.get("new")
            and under(c["new"].get("context") or {}, {request_of(turn)}) and kept(c, machinery=gears) != "machinery"]


def recorded_transitions(recording, turn):
    """The state changes the assistant's request made during one recorded turn: the real changes HA attributes to the
    turn's request, a device's own follow-ons among them."""
    return [{"entity_id": c["entity_id"], "old": c["old"]["state"], "new": c["new"]["state"]}
            for c in _request_changes(recording, turn) if c["old"]["state"] != c["new"]["state"]]


def assist_transitions(recording, turn):
    """The state changes Assist made itself during one recorded turn, as a replay's are compared with them (DETAILS
    P6.6.1): recorded_transitions without a device's own follow-ons (follow_ons)."""
    follow = follow_ons(turn)
    return [t for t in recorded_transitions(recording, turn) if t["entity_id"] not in follow]


def moved_by_others(recording, turns, turn):
    """What others in the home moved between the recorded turn before this one and this one: each state and attribute
    this turn's snapshot shows otherwise than the turn before's left it, Assist's own changes on it: those under any
    recorded turn's request (a script it started may act turns later), and a device it set moving getting there (a
    door closed, past what Home Assistant puts down to the request). A replay applies them on top of what it did
    itself (sandbox.observe). {entity_id: {"state"?: new, "attributes": {name: new}, "removed": [name]}}"""
    before = turns[turn["number"] - 2]
    start, end = before["source"]["at"], turn["source"]["at"]
    asked = {request_of(t) for t in turns}
    left, moving = dict(before["source"]["states"]), {}  # moving: Assist's last state for each device, from the start.
    changes = (c for c in recording.get("state_changes", []) if c["at"] < end and c.get("old") and c.get("new"))
    for change in sorted(changes, key=lambda c: c["at"]):
        entity_id, old, new = change["entity_id"], change["old"]["state"], change["new"]["state"]
        own = under(change["new"].get("context") or {}, asked) or (
            moving.get(entity_id) == old and UNDERWAY.get(new) == old)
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
    it left it, at the conversation's end (its last recorded activity, else its last change)."""
    last = recording["turns"][-1]["source"]
    states, at = dict(last.get("states") or {}), last.get("at")
    for change in sorted((c for c in recording.get("state_changes", []) if c["at"] >= (at or "")),
                         key=lambda c: c["at"]):
        if change.get("new") is None:
            states.pop(change["entity_id"], None)
        else:
            states[change["entity_id"]] = {**change["new"], "entity_id": change["entity_id"]}
        at = max(at or "", change["at"])
    return {**last, "states": states, "at": recording.get("last_activity") or at}


# What exists to act on other entities: an action of one of these is the request's own, not a device's.
ACTS_ON_OTHERS = {"script", "scene", "automation", "homeassistant"}


def _targets(action):
    """The entities an action call names (its entity_id, one or a list)."""
    named = (action.get("data") or {}).get("entity_id") or []
    return {e.strip() for e in (named.split(",") if isinstance(named, str) else named) if isinstance(e, str)}


def recorded(recording, tools=()):
    """What a replay's sandbox answers as the recording did (sandbox.seed): the tools the assistant had beyond Home
    Assistant's Assist today (tools: today's names), as recorded; each tool call's result; each action that failed at
    home (happened.at_home: one Home Assistant refused as invalid, it refuses again itself), with its error, by the
    entities it named and the turn's moment (its at); and what each media search played, by the media players it
    played on."""
    turns, specs = recording.get("turns") or [], {}
    for turn in turns:
        for spec in (turn.get("prepared") or {}).get("tools") or []:
            if spec["name"] not in tools:
                specs.setdefault(spec["name"], spec)
    calls = calls_in((recording.get("chat_log") or {}).get("content") or [])
    actions = [a for turn in turns for a in turn.get("actions") or []]
    failed = [{"action": a["action"], "entity_ids": sorted(_targets(a)), "error": a["error"],
               "at": (turn.get("source") or {}).get("at")} for turn in turns for a in turn.get("actions") or []
              if at_home(a)]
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
    turn's recorded action calls, DETAILS P8.2.10): the entities called inside a call to a device (any domain but
    those that act on others: scripts, scenes, automations, homeassistant's), but those the request called itself.
    Home Assistant carries them out as it runs that device, so they're its follow-on, not changes Assist made itself;
    a replay's sandbox stands in for the device instead (P11.1)."""
    actions = turn.get("actions") or []

    def in_a_device(index):
        while (index := actions[index].get("under")) is not None:
            if actions[index]["action"].split(".", 1)[0] not in ACTS_ON_OTHERS:
                return True
        return False
    called = {e for a in actions if a.get("under") is None for e in _targets(a)}
    return {e for i, a in enumerate(actions) if in_a_device(i) for e in _targets(a)} - called


def assist_settings(recording, turn):
    """What the recorded Assist set on devices' settings in one turn, as a replay's are compared with it (DETAILS
    P6.6.1): {entity: {setting: value}}, each setting named as its device shows it (targets.target: a cover's position
    as current_position), as the turn's call log asked it (each call that didn't fail, on the entities it names but a
    device's own follow-ons, its fields that name a setting: targets.known), else, in a recording from before one was
    kept, each setting the request's own changes moved, as they left it. What a device reports beyond what it was
    asked (the track a playlist it was asked to play is on) isn't Assist's doing."""
    follow, out = follow_ons(turn), {}
    if turn.get("actions") is not None:
        for action in turn.get("actions") or []:
            data = action.get("data") or {}
            for entity in set() if action.get("error") else happened.named(action["action"], data, turn["source"]):
                domain = entity.split(".", 1)[0]
                if entity not in follow:
                    out.setdefault(entity, {}).update({attribute_of(domain, k): v for k, v in data.items()
                                                       if targets.known(domain, k)})
    else:
        for change in _request_changes(recording, turn):
            entity, old = change["entity_id"], change["old"].get("attributes") or {}
            settable = targets.settable(entity.split(".", 1)[0])
            if entity not in follow:
                out.setdefault(entity, {}).update({k: v for k, v in (change["new"].get("attributes") or {}).items()
                                                   if k in settable and v is not None and old.get(k) != v})
    return {e: settings for e, settings in out.items() if settings}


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
    a script started in the turn by its starting, not its getting done, which the devices it waits on put before the
    reply or after it (one waiting on a device slow to wake). A script stopped is compared."""
    started, out = set(), []
    for t in transitions:
        if t["entity_id"].startswith("script.") and t["new"] == "on":
            started.add(t["entity_id"])
        elif UNDERWAY.get(t["new"]) == t["old"] or (t["entity_id"] in started and t["new"] == "off"):
            continue
        out.append(t)
    return out


def same_effects(replay, recorded):
    """Whether a replayed turn's changes to a device are the recorded ones (per_entity's (old, new) pairs): neither
    changed it, or both did from the same state and it ends the turn where it did, the states the replay set coming in
    the recorded order. The recording may show more: a real device reports states of its own on its way (a climate
    device passing through another mode), which an emulated one doesn't."""
    if not replay or not recorded:
        return replay == recorded
    then = iter(new for _, new in recorded)
    return replay[0][0] == recorded[0][0] and replay[-1][1] == recorded[-1][1] and all(new in then for _, new in replay)


def per_entity(transitions):
    return {e: [(t["old"], t["new"]) for t in transitions if t["entity_id"] == e]
            for e in {t["entity_id"] for t in transitions}}
