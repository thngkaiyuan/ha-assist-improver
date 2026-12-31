"""The sessions a role works over (sessions.py), and what the generator and the reviewer get upfront."""

from copy import deepcopy
import json

from .. import changes, changes as reading, evidence
from ..cases import CaseError, digest
from ..digest import _text
from ..exploration import related_improvements
from ..failures import contained
from ..sessions import SessionSet, device_names, footprint
from ..snapshot import renamed
from .assistants import Assistants
from .goals import (FRICTION_KINDS, capabilities, friction, friction_by_goal, goal_devices, goal_summary,
                    scenario, short)

# The open friction the generator gets as full scripts upfront (newest first), in characters and sessions; the
# rest of the open goals come one line each, and read_session reads any session.
SCENARIO_BUDGET, SCENARIOS_SHOWN = 24000, 12
DECIDED_CHARS = 1500  # A decided change's longer values upfront (a script's steps, say); read_improvement reads all.
CHOICES_SHOWN = 40  # Known choices (what the user picked when a setting was left open) the reviewer gets, newest.


class Sessions(Assistants, SessionSet):
    """The sessions a role works over (sessions.py: briefs at hand, full recordings loaded when opened), the
    assistants they used (assistants.py), and what the generator and the reviewer get upfront."""

    def __init__(self, analyses, views=(), **lazy):
        super().__init__(analyses, views, **lazy)
        self.evidence, self.capability_facts = None, None
        self.today = None  # Today's setup (replay.setup_now's), which the household view and the checks look up.
        self.feedback = []  # The household's decisions on earlier improvements.
        self.sent_back = None  # What the household sent back for this round: a revision or a conflict (flow.py).
        self.answered = []  # The household's answers to the proposer's questions this round: [{question, answer}].
        self.so_far = {}  # The round's tests and reviews, for a proposer picking it up (stamps.so_far).
        self.existing = []  # Improvements waiting for review or applied (Improvements.catalog), for list_improvements.
        self._upfront = None  # The open friction the generator gets in full (prepare).
        self._renames = {}  # {session: {an entity ID it names: that entity's ID today}}, for each renamed since.
        self.hass = None  # The household's Home Assistant: its validators check changes, and its readers read them.
        self.checked = {}  # {a change's digest: what changes.check found}, as check_changes left it.

    def home(self):
        """Today's home (snapshot.py's), which changes are checked and read against."""
        return self.today["home"] if self.today else self.household.source

    async def check_changes(self, hass, hypotheses):
        """Each change of these hypotheses checked by Home Assistant's own validators and the safety rules
        (changes.check), once per change, for the checks to read (checked_of)."""
        todo = {digest(c): c for h in hypotheses or [] if isinstance(h, dict)
                for c in self.with_targets(h.get("changes")) if isinstance(c, dict)}
        todo = {k: c for k, c in todo.items() if k not in self.checked}
        if todo and hass is not None:
            found = await changes.check(hass, list(todo.values()), self.home())
            self.checked.update(zip(todo, found))

    def checked_of(self, change):
        """What check_changes found in a change (None: it never checked it)."""
        return self.checked.get(digest(self.with_targets([change])[0]))

    def devices_of(self, changes):
        """The entities changes touch, as Home Assistant reads them (changes.referenced)."""
        return reading.referenced(self.hass, self.with_targets(changes), self.home())["entities"]

    async def load_evidence(self):
        """Facts from HA's own engine, on today's setup: what Assist can do with each device in open friction, and an
        Evidence for checking drafts. Facts the household's conversation can't give are left out (each device's are
        unknown; a problem of the run's unless the sandbox said it can't); the rest goes on. An analysis names devices
        by their IDs then: a session naming one today's home doesn't have is read for those renamed since."""
        self.evidence, self.capability_facts = evidence.Evidence(self, self.today), {}
        known = set(self.household._entities())
        for session, _ in self.open_friction():
            if self._named_in(session) - known and (view := await self.load(session)) is not None:
                self._renames[session] = renamed(view.recording, self.today["home"])
        session = short(self.household.recording["id"])
        async with contained("propose", session, step=PROBE, expected=(CaseError,)):  # CaseError: it can't.
            self.capability_facts = await evidence.capabilities(self.household.recording, self._entities_in_friction(),
                                                                self.today)

    def open_friction(self):
        """[(session, its goal turns with friction)], newest first: what the generator has to place, each goal in a
        hypothesis, already_addressed or not_fixed."""
        out = []
        for session in sorted(self.analyses, key=lambda s: (self.briefs.get(s) or {}).get("started") or "", reverse=True):
            turns = sorted(friction_by_goal(self.analyses[session]))
            if turns:
                out.append((session, turns))
        return out

    async def prepare(self):
        """Load the sessions the generator gets in full: the newest open friction, within SCENARIO_BUDGET."""
        self._upfront = self._select(await self._views_of([s for s, _ in self.open_friction()[:SCENARIOS_SHOWN]]))

    async def _views_of(self, sessions):
        return {s: v for s in sessions if (v := await self.load(s)) is not None}

    def _select(self, views):
        chosen, used = [], 0
        for session, _ in self.open_friction():
            if session not in views or len(chosen) >= SCENARIOS_SHOWN:
                continue
            script = scenario_of(self.analyses[session], views[session])
            if script is None:  # Its analysis and recording don't read together: one line in more_friction instead.
                continue
            if assistant := self.assistant_of(session):  # Which assistant's instructions it ran with.
                script["assistant"] = assistant["name"]
            size = len(json.dumps(script, ensure_ascii=False))
            if chosen and used + size > SCENARIO_BUDGET:
                break
            chosen.append(script)
            used += size
        return chosen

    def _goal_line(self, session, turn):
        analysis = self.analyses[session]
        items = friction_by_goal(analysis).get(turn, [])
        return {"turn": turn, "summary": goal_summary(analysis, turn), "friction": sorted({f["kind"] for f in items}),
                **({"unmet": unmet} if (unmet := [{k: f[k] for k in ("summary", "home_couldnt") if k in f}
                                                  for f in items if f["kind"] == "unmet"]) else {})}

    def overview(self):
        """Background; the newest open friction as scripts (within a budget) and the rest of it one line per goal;
        what the household decided, sent back and answered; the round's tests and reviews so far, with what's left;
        counts, and how to reach every other session."""
        upfront = self._upfront if self._upfront is not None else self._select(
            {s: v for s, _ in self.open_friction() if (v := self.views.get(s)) is not None})
        shown = {u["session"] for u in upfront}
        more = [{"session": s, "started": ((self.briefs.get(s) or {}).get("started") or "")[:16],
                 "goals_with_friction": [self._goal_line(s, t) for t in turns]}
                for s, turns in self.open_friction() if s not in shown]
        counts = self.counts()
        return {"home": self.household.digest["home"], "time_zone": self.household.digest["time_zone"],
                **self.household.areas(), "assist_tools": self.assist_tools(),
                **({"assistants": rows} if (rows := self.assistant_rows()) else {}),
                "devices_in_friction": self.devices_in_friction(),
                "friction_scenarios": upfront,
                **({"more_friction": more} if more else {}),
                "other_sessions": (f"{counts.get('without_friction', 0)} sessions without friction, "
                                   f"{counts.get('not_analysed', 0)} not analysed: list_sessions finds them"),
                **({"household_decisions": decisions(self.feedback)} if self.feedback else {}),
                **({"sent_back": deepcopy(self.sent_back)} if self.sent_back else {}),
                **({"answered": deepcopy(self.answered)} if self.answered else {}), **deepcopy(self.so_far),
                **({"related_improvements": related} if (related := self.related(
                    [(s, t) for s, turns in self.open_friction() for t in turns])) else {})}

    def related(self, goals, devices=()):
        """Existing improvements (waiting for review, or applied) that touch the same devices as these goals
        ([(session, goal turn)]) or the given devices: found by code, for the roles to judge whether one already
        addresses them. Each lists the goals it may address and the devices they share."""
        wanted = {f"{s}:{t}": goal_devices(self.analyses[s], t) for s, t in goals if s in self.analyses}
        return related_improvements(self.existing, set().union(*wanted.values(), devices) if wanted else set(devices),
                                    wanted)

    def listing(self, **filters):
        """One page of sessions (list_sessions), newest first."""
        return self.page(names=self._names(), **filters)

    def _names(self):
        return {e: device_names(self.household, e) for e in self.household._entities()}

    def assist_tools(self):
        """Assist's tools, from the newest session that recorded them (a locally handled one has none)."""
        for b in sorted(self.briefs.values(), key=lambda b: b["started"] or "", reverse=True):
            if b["assist_tools"]:
                return b["assist_tools"]
        return []

    def _named_in(self, session):
        """The devices a session in open friction names: those its goals name, and those its calls touched."""
        named = set((self.briefs.get(session) or {}).get("entities", []))
        for goal in self.analyses[session].get("goals", []):
            named.update([goal["entity_id"]] if goal.get("entity_id") else goal.get("entity_ids") or [])
        return named

    def _entities_in_friction(self):
        """The devices in open friction (_named_in), each under its entity ID today (load_evidence)."""
        entities = set()
        for session, _ in self.open_friction():
            renames = self._renames.get(session) or {}
            entities.update(renames.get(e, e) for e in self._named_in(session))
        return sorted(entities & set(self.household._entities()))

    def devices_in_friction(self):
        """What Assist can and can't do with each device in open friction, so causes are checkable."""
        return [capabilities(self.household, e, self.capability_facts) for e in self._entities_in_friction()]

    def goal_friction(self, hypothesis):
        """The friction of each goal a draft names, by kind (FRICTION_KINDS says what each means), for the reviewer
        to check the draft removes all of it."""
        out = []
        for ref in hypothesis.get("goals") or []:
            analysis = self.analyses.get(str(ref.get("session"))[:8])
            if analysis is not None:
                items = friction_by_goal(analysis).get(ref.get("goal_turn"), [])
                out.append({"session": ref["session"], "goal_turn": ref["goal_turn"],
                            "summary": goal_summary(analysis, ref["goal_turn"]), "friction": items})
        kinds = {f["kind"] for g in out for f in g["friction"]}
        return {"goals": out, "kinds": {k: v for k, v in FRICTION_KINDS.items() if k in kinds}}

    def where_it_applies_to(self, hypothesis):
        """The sessions a draft's changes would apply to, besides its own goals' (sessions.where_it_applies)."""
        mine = {g["session"][:8] for g in hypothesis.get("goals") or []}
        changes = self.with_targets(hypothesis.get("changes"))
        rows, total = self.where_it_applies(footprint(changes, self.household, self.devices_of(changes)),
                                            exclude=mine)
        out = {"sessions": rows, "count": total}
        if total > len(rows):
            out["more"] = f"{total - len(rows)} more: list_sessions filtered by a device or area finds them"
        return out

    def summary(self):
        """For the reviewer: the home, how many sessions there are by state, the user's known choices (newest
        first), the household's decisions, what they sent back for this round and their answers, as the generator gets
        them. Each draft brings the sessions where it would apply."""
        chosen = [{"session": s, "started": ((self.briefs.get(s) or {}).get("started") or "")[:16],
                   **{k: f[k] for k in ("summary", "user_chose")}}
                  for s, a in self.analyses.items() for f in friction(a) if f["kind"] == "ask"]
        chosen.sort(key=lambda c: c["started"], reverse=True)
        return {"home": self.household.digest["home"], "sessions": self.counts(),
                **({"assistants": rows} if (rows := self.assistant_rows()) else {}),
                "known_choices": chosen[:CHOICES_SHOWN],
                **({"more_known_choices": len(chosen) - CHOICES_SHOWN} if len(chosen) > CHOICES_SHOWN else {}),
                **({"household_decisions": decisions(self.feedback)} if self.feedback else {}),
                **({"sent_back": deepcopy(self.sent_back)} if self.sent_back else {}),
                **({"answered": deepcopy(self.answered)} if self.answered else {})}


PROBE = "capability probe"  # What load_evidence tries on the household's conversation (failures.contained's step).


def scenario_of(analysis, view):
    """A session as a script (goals.scenario), or None when its analysis and recording don't read together: a
    problem of the run's, and the generator gets the session one line per goal instead."""
    with contained("propose", short(analysis.get("recording_id") or ""), step="scenario"):
        return scenario(analysis, view)
    return None


def decisions(feedback):
    """The household's decisions, as the roles need them to respect them: what was decided on which improvement and
    change (each change whole, any value longer than DECIDED_CHARS cut, saying read_improvement reads it whole), with
    the note and reason; the improvement sent back for this round comes in full (sent_back)."""
    out = []
    for item in feedback:
        changes = [{key: value if len(text := _text(value)) <= DECIDED_CHARS else (
                        f"{text[:DECIDED_CHARS]} …[{len(text) - DECIDED_CHARS} more characters: read_improvement "
                        "reads it whole]")
                    for key, value in change.items() if value not in (None, "", [], {})}
                   for change in item.get("changes") or []]
        out.append({**({"improvement": item["improvement"]} if item.get("improvement") else {}),
                    "title": item.get("title"), "decision": item.get("decision"), "status": item.get("status"),
                    **{key: item[key] for key in ("note", "reason") if item.get(key)}, "changes": changes})
    return out
