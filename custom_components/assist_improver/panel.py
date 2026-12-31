"""The review panel: improvements as a code-review page, where the user reviews and decides.

A sidebar panel (admins only) served from this integration: a web component in
www/panel.js (the modules it loads are in www/panel/, under the same ?v=VERSION)
that talks to Home Assistant over websocket commands (improvements and
decisions, runs, household knowledge, settings, Uninstall). Each review has its own
address, so the notification links straight to it; settings are at
/assist-improver?view=settings. The panel also saves the scripts, automations and scenes
a change writes, through Home Assistant's own editors (EditorChannel).
"""

import asyncio
import difflib
import json
from pathlib import Path
import uuid

import probatio
import yaml
from homeassistant.components import websocket_api
from homeassistant.core import CoreState, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.hass_dict import HassKey

from . import ai_setup, conversations
from .cases import CaseError
from .changes import kind_of
from .changeset import BUSY, NoPanel, _registry_name, plan_steps
from .const import DOMAIN, VERSION
from .devview import COMMANDS as DEVELOPER_COMMANDS
from .household import API_ID, API_NAME, KEY, SHOWN, as_text, normalized, pipelines, plain, user_names
from .improvements import (DECISIONS, KINDS, PENDING, choices, display_title, gains, moves, reasons, reply_words,
                           row, sentence, stuck_text)
from .instructions import is_edit
from .runtime import loaded
from .settings import GATES, ROLES, SettingsError, provider_models, recommended_options, updated, view
from .weeks import reviewed

URL_PATH = "assist-improver"  # The panel's address: /assist-improver?id=<improvement>.
STATIC = f"/{DOMAIN}_static"
CONTEXT = 2  # Unchanged lines shown around each change.
# hass.data, not runtime_data, for what outlives an entry's reload: the frontend's panel, the static path (set once per
# run) and the panels' open connections with their saves.
PANEL_KEY: HassKey[bool] = HassKey(f"{DOMAIN}_panel")  # Set while the panel is registered.
STATIC_KEY: HassKey[bool] = HassKey(f"{DOMAIN}_static")  # Set once the static path is registered.
# What an accept that met a conflict asks the household before its conversation goes back in at Propose (P0.7).
RESOLVE = {"value": "resolve", "label": "Send it back to resolve"}
REVISING = "Thanks. The improver is revising it now."  # After a revision, or a conflict sent back to resolve.
# {id of a websocket connection: its panel's EditorChannel}
CHANNELS: HassKey[dict[int, "EditorChannel"]] = HassKey(f"{DOMAIN}_editor_channels")
# {key of a save asked for: (id of its connection, the panel's answer to come)}
ANSWERS: HassKey[dict[str, tuple[int, asyncio.Future]]] = HassKey(f"{DOMAIN}_editor_answers")


class EditorChannel:
    """The panel's saver on one websocket connection (assist_improver/editors). The improver never writes a
    configuration file itself: asked here, the panel saves a script, automation or scene, or deletes one (None),
    through Home Assistant's own editor for it (POST or DELETE /api/config/<kind>/config/<id>, with the signed-in
    admin's session), where HA validates, writes and reloads it, then answers how it went
    (assist_improver/editors/saved)."""

    TIMEOUT = 60  # Seconds the panel may take to answer: past it, the panel counts as gone.

    def __init__(self, hass, connection, msg_id):
        self.hass, self.connection, self.msg_id = hass, connection, msg_id
        self.asked = set()  # The keys of saves waiting for its answer.
        self.late = set()  # Those it didn't answer in time: one may still land, so no change is finished meanwhile.

    async def save(self, kind, item_id, config):
        """Has the panel save the item (or delete it: None) through HA's editor for its kind (script, automation or
        scene). HomeAssistantError with HA's reason if it wasn't; NoPanel if the panel went away or didn't answer."""
        key, answer = uuid.uuid4().hex, asyncio.get_running_loop().create_future()
        self.hass.data.setdefault(ANSWERS, {})[key] = (id(self.connection), answer)
        self.asked.add(key)
        try:
            self.connection.send_message(websocket_api.event_message(
                self.msg_id, {"key": key, "kind": kind, "id": item_id, "config": config}))
            async with asyncio.timeout(self.TIMEOUT):
                error = await answer
        except TimeoutError:
            self.late.add(key)
            raise NoPanel from None
        finally:
            self.asked.discard(key)
            self.hass.data[ANSWERS].pop(key, None)
        if error:
            raise HomeAssistantError(error)

    def close(self):
        """The panel's subscription ended (it unsubscribed, or its connection closed): what it was asked gets no
        answer."""
        channels = self.hass.data.get(CHANNELS, {})
        if channels.get(id(self.connection)) is self:
            del channels[id(self.connection)]
        for key in list(self.asked):
            _, answer = self.hass.data.get(ANSWERS, {}).get(key, (None, None))
            if answer is not None and not answer.done():
                answer.set_exception(NoPanel())


def saver(hass, connection):
    """The panel's saver on this connection (EditorChannel.save), or None if it has none."""
    channel = hass.data.get(CHANNELS, {}).get(id(connection))
    return channel.save if channel else None


def late(hass):
    """A save some panel didn't answer in time may still land: until it answers, or goes, no change is finished."""
    return any(channel.late for channel in hass.data.get(CHANNELS, {}).values())


def review_url(improvement_id):
    return f"/{URL_PATH}?id={improvement_id}"


def numbered_diff(old, new):
    """[{sign, old, new, text}] with each line's number before and after, as a diff viewer shows them; a gap
    between hunks is {sign: "gap"}."""
    rows = []
    matcher = difflib.SequenceMatcher(a=old, b=new, autojunk=False)
    for group in matcher.get_grouped_opcodes(CONTEXT):
        if rows:
            rows.append({"sign": "gap"})
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                rows += [{"sign": " ", "old": i + 1, "new": j + 1, "text": old[i]}
                         for i, j in zip(range(i1, i2), range(j1, j2))]
                continue
            rows += [{"sign": "-", "old": i + 1, "new": None, "text": old[i]} for i in range(i1, i2)]
            rows += [{"sign": "+", "old": None, "new": j + 1, "text": new[j]} for j in range(j1, j2)]
    return rows


def _yaml(config):
    # As homeassistant.util.yaml.dump, but each value on one line (it folds lines at 80 characters): a diff reads best.
    return yaml.dump(config, default_flow_style=False, allow_unicode=True, sort_keys=False, width=10**6,
                     Dumper=getattr(yaml, "CSafeDumper", yaml.SafeDumper)).replace(": null\n", ":\n").splitlines()


def change_rows(step, names=None):
    kind, before, after = step["kind"], step["before"], step["after"]
    if kind == "household":
        return numbered_diff(as_text(before, names).splitlines(), as_text(after, names).splitlines())
    if kind == "assistant_api":
        label = lambda a: API_NAME if a == API_ID else "Assist" if a == "assist" else a
        return ([{"sign": "-", "old": None, "new": None, "text": label(a)} for a in before or [] if a not in after]
                + [{"sign": "+", "old": None, "new": None, "text": label(a)} for a in after if a not in (before or [])])
    if kind == "exposure":
        return [{"sign": "+" if after else "-", "old": None, "new": None, "text": "exposed to Assist"}]
    if kind == "alias":
        name = lambda a: a if a is not None else "(its own name)"
        return ([{"sign": "-", "old": None, "new": None, "text": name(a)} for a in before or [] if a not in after]
                + [{"sign": "+", "old": None, "new": None, "text": name(a)} for a in after if a not in (before or [])])
    if kind == "automation_on":
        return [{"sign": "+" if after else "-", "old": None, "new": None, "text": "on"}]
    if isinstance(after, dict):  # An editor item or a registry entry, as Home Assistant's YAML.
        return numbered_diff(_yaml(before) if before else [], _yaml(after))
    return numbered_diff((before or "").splitlines(), (after or "").splitlines())


def change_file(step, names=None):
    """One planned step as the panel shows a change: a file in a code review, with its diff and counts."""
    rows = change_rows(step, names)
    return {"name": step["what"], "kind": KINDS[step["kind"]], "rows": rows,
            "added": sum(r["sign"] == "+" for r in rows), "removed": sum(r["sign"] == "-" for r in rows)}


def test_result(test):
    """A test's outcome in a few words, one chip each, from its row (improvements.row): the goal now met, fewer turns, a
    side effect gone, your feedback followed (as many as it showed), or just improved."""
    if not test["improved"]:
        return ["not improved"]
    shown = []
    if test["newly_met"]:
        shown.append("goal now met")
    before, after = test["turns_before"], test["turns_after"]
    if not shown and after < before:
        shown.append(f"{before} \u2192 {after} turns")
    if gone := test["side_effects_gone"]:
        shown.append("side effect gone" if len(gone) == 1 else "side effects gone")
    if test["feedback"]:
        shown.append("follows your feedback")
    return shown or ["improved"]


def couldnt_reach(names, because):
    """Why the home couldn't reach devices, by name: "{device} failed" (its command failed at home), else "{device}
    was unavailable"."""
    if because == "failed":
        return f"{' and '.join(names)} failed"
    return f"{' and '.join(names)} {'was' if len(names) == 1 else 'were'} unavailable"


def device_name(hass, entity_id):
    """A device as Home Assistant names it now, else its entity ID."""
    state = hass.states.get(entity_id) if hass else None
    return (state.attributes.get("friendly_name") if state is not None else None) or entity_id


def tested_on(test, hass=None):
    """What a test's row says it tested: each goal it helped, and of one the home couldn't do either way, why."""
    return "; ".join(f"{g['goal']}: the home couldn't do it "
                     f"({couldnt_reach([device_name(hass, e) for e in g['home_couldnt']], g.get('because'))})"
                     if g.get("home_couldnt") else g["goal"] for g in test["goals"])


def still_open(test):
    """What the household pointed out that a test doesn't show fixed, in their words, each once: each that a reply
    with the change still did (that reply's place among them, the judge's reason), then each it couldn't tell (set
    aside)."""
    out = {}
    for item in ([{"quote": f"\u201c{o['quote']}\u201d", "reply": o["reply"], "why": o["why"]} for o in test["open"]]
                 + [{"quote": f"\u201c{q}\u201d", "set_aside": True} for q in test["set_aside"]]):
        out.setdefault(item["quote"], item)
    return list(out.values())


def more_words(test):
    """{more_words: Assist's words a reply, before and with the change} when the change made it noticeably wordier."""
    found = reply_words(test)
    return {"more_words": {"before": found["before"], "after": found["after"]}} if found and found["wordier"] else {}


def said(test):
    """A test's conversation as it went and its replay with the change, turn by turn, from its row
    (improvements.row), as the home page reads a conversation: what was said, Assist's reply, and the steps that failed
    in between."""
    shown = {}
    for side in ("before", "after"):
        failed = test["failed_steps"][side]
        shown[side] = [{"you": t["you"] or "", "assist": t["assistant"] or "",
                        **({"failed": failed[n]} if n < len(failed) and failed[n] else {})}
                       for n, t in enumerate(test[side])]
    return shown


def safety(steps):
    """Why it's safe, stated by code from its test and the changeset (never written by a model). An automation the
    change saves or turns on runs when it's triggered, its save included (what that sets off is in its week), so
    nothing running as it's accepted isn't claimed then; enabling a device reloads its integration: said too."""
    facts = ["Tested on your own conversations, replayed in a sandboxed copy of your home: nothing in your home "
             "moved."]
    counts = {}
    for step in steps:
        kind = step["kind"]
        if kind in ("script", "automation", "scene"):
            key = f"new {kind}" if step["before"] is None else f"{kind} updated"
        elif kind == "automation_on":
            key = "automation turned on" if step["after"] else "automation turned off"
        elif kind in ("entity", "device", "area"):
            key = f"{kind if kind != 'entity' else 'device'} setting changed"
        elif kind == "exposure":  # By what it is: a script, a scene, or a device.
            what = domain if (domain := step["target"].split(".", 1)[0]) in ("script", "scene") else "device"
            key = f"{what} made visible to Assist" if step["after"] else f"{what} hidden from Assist"
        elif kind == "alias":
            key = "name added"
        elif kind == "household":
            key = "household line"
        elif kind == "assistant_api":  # Only ever fewer now; one applied up to 0.37 switched to household knowledge.
            key = ("assistant's LLM APIs narrowed" if set(step["after"] or []) < set(step["before"] or [])
                   else "assistant's LLM APIs changed")
        else:
            key = "instruction change"
        counts[key] = counts.get(key, 0) + 1
    if counts:
        plural = lambda n, w: f"{n} {w}" if n == 1 else f"{n} " + {
            **{f"{k} {seen} Assist": f"{k}s {seen} Assist" for k in ("device", "script", "scene")
               for seen in ("made visible to", "hidden from")}, "name added": "names added",
            "household line": "household lines", "assistant's LLM APIs narrowed": "assistants' LLM APIs narrowed",
            "assistant's LLM APIs changed": "assistants' LLM APIs changed",
            "instruction change": "instruction changes", "automation turned on": "automations turned on",
            "automation turned off": "automations turned off", "device setting changed": "device settings changed",
            "area setting changed": "area settings changed",
            **{f"new {k}": f"new {k}s" for k in ("script", "automation", "scene")},
            **{f"{k} updated": f"{k}s updated" for k in ("script", "automation", "scene")}}[w]
        said = ", ".join(plural(n, w) for w, n in counts.items())
        live = sum(1 for s in steps if s["kind"] == "automation" and s["after"] is not None
                   or s["kind"] == "automation_on" and s["after"])
        enabled = [s["what"] for s in steps if s["kind"] == "entity" and (s["before"] or {}).get("disabled_by")
                   and not s["after"].get("disabled_by")]
        line = (f"Changes: {said}. " + ("The automation runs when it's triggered" if live == 1
                                        else "The automations run when they're triggered") if live
                else f"Only settings change: {said}. Nothing runs when you accept")
        if enabled:
            line += f"; enabling {' and '.join(enabled)} reloads " + (
                "its integration" if len(enabled) == 1 else "their integrations")
        facts.append(line + ".")
    facts.append("Checked against your Home Assistant first, applied all or nothing, and one click to undo.")
    return facts


def review(item, planned=None, names=None, hass=None, revising=False, resolvable=False):
    """Everything the panel shows for one improvement, built by code. names: {user id: name} for household lines.
    hass: Home Assistant now, for a cover's device class (improvements.moves) and the names an automation's review
    says (weeks.reviewed). revising: its revision's round runs (improvements.choices). resolvable: its accept met a
    conflict, and the household is asked to send it back (flow.Flow.resolvable). One whose accept met a conflict shows
    what that accept met."""
    shown = row(item["test"])
    still = still_open(shown)
    steps, already, conflicts = planned or ((item.get("application") or {}).get("steps") or [], [],
                                            item.get("conflicts") or [] if item["status"] == "conflict" else [])
    assistant = item["provider"].get("title") or "Assist"
    changes = [change_file(step, names) for step in steps]
    changes += [{"name": a["what"], "kind": KINDS[a["kind"]], "rows": [], "added": 0, "removed": 0,
                 "already": True} for a in already]
    if not changes:  # Decided already and nothing applied: the changes as proposed (a recommendation's own below).
        changes = [{"name": _change_text(c, assistant, hass), "kind": _change_kind(c), "rows": [],
                    "added": 0, "removed": 0, "proposed": True} for c in item["changes"] if not _only_recommends(c)]
    # A better setting for an assistant: named for the household to change by hand, never applied or tested.
    changes += [{"name": _recommended_text(c, assistant), "kind": "assistant", "rows": [], "added": 0, "removed": 0,
                 "recommended": True} for c in item["changes"] if c.get("kind") == "assistant" and c.get("recommend")]
    recent, recent_ok = None, False
    if last := item.get("last_outcome"):
        # A decision changes the sidebar count, and Home Assistant then rebuilds the panel: the outcome comes back
        # with the review for a couple of minutes, so the rebuilt panel still shows it.
        from homeassistant.util.dt import parse_datetime, utcnow
        if (at := parse_datetime(last.get("at") or "")) and (utcnow() - at).total_seconds() < 120:
            recent = outcome_text({**item, "outcome": last})
            recent_ok = last.get("status") in ("done", "recorded")
    copy = item.get("copy") or {}
    return {"id": item["id"], "title": display_title(item), "benefit": copy.get("benefit"),
            "safety": safety(steps), "status": item["status"],
            "recent_outcome": recent, "recent_outcome_ok": recent_ok, "revises": item.get("revises"),
            "unrevised": item.get("unrevised"),
            # While its revision's round runs, the note it's being revised for: the panel offers no decision meanwhile.
            "revising": {"note": next((d.get("note") or "" for d in reversed(item.get("decisions") or [])
                                       if d.get("decision") == "revise"), "")} if revising else None,
            "conflicts": conflicts, "changes": changes, "cause": item["cause"],
            # What it gets the household, counted (the line under its headline, as the list has it), and what the
            # household pointed out that it doesn't show fixed.
            **gains(item), "still_open": still,
            # Motion isn't simulated: said where the improvement involves a door, valve, lock or alarm (the devices
            # its changes touch and its goals want, by domain and device class) or helped a sequence goal.
            "physical": moves(hass, item),
            # Each automation it changes: when it runs, and its simulated week (weeks.py).
            "automations": reviewed(hass, item),
            "tests": [{"summary": tested_on(shown, hass), "improved": shown["improved"], "result": test_result(shown),
                       # What the household pointed out that it doesn't show fixed, and how many a reply still did.
                       **({"open": len(still), "happened": sum(not o.get("set_aside") for o in still)}
                          if still else {}),
                       **said(shown), **more_words(shown)}],
            "wordier": 1 if more_words(shown) else 0,
            # Each decision open now, with the reasons it can be given with (Decline: not an issue); asked to send
            # it back (resolvable), that one choice.
            "choices": [dict(RESOLVE)] if resolvable else [
                {"value": d, "label": DECISIONS[d], **({"reasons": r} if (r := reasons(d)) else {})}
                for d in choices(item, revising)]}


def outcome_text(item):
    """What a decision did, in a sentence or two."""
    outcome = item["outcome"]
    status = outcome["status"]
    if status == "recorded":
        decision = (item.get("decisions") or [{}])[-1].get("decision")
        if decision == "revise":
            return REVISING
        if decision == "decline":
            return "Thanks. Declined, and its conversation is archived."
        return "Thanks, your decision is recorded."
    if status == "done":
        changes = item.get("changes") or []
        live = any(c.get("kind") == "automation" and ("config" in c or c.get("on")) for c in changes)
        script = any(c.get("kind") == "script" for c in changes)
        applied = ("Applied. The automation runs when it's triggered." if live
                   else "Applied. Assist uses it from your next request; no script was run." if script
                   else "Applied. Assist uses it from your next request.")
        changed = [l for l in outcome.get("left") or [] if not l.get("used_by")]
        kept = [l for l in outcome.get("left") or [] if l.get("used_by")]  # Another applied improvement adds it too.
        return (applied if item["status"] == "applied" else "Undone: what was there before is back.") + (
            " Left as you changed it: " + "; ".join(l["what"] for l in changed) if changed else "") + (
            " Kept, as another improvement uses it: " + "; ".join(f"“{l['kept']}” ({l['used_by']})" for l in kept)
            if kept else "")
    if status == "conflict":
        return "Nothing was changed: " + "; ".join(f"{c['what']}: {c['why']}" for c in outcome["conflicts"])
    if status == "rolled_back":
        return (f"Nothing was changed. {outcome['failure']['what']} failed: {sentence(outcome['failure']['error'])} "
                "The steps already done were undone, so you can try again.")
    if status == "needs_attention":
        return f"Some changes couldn't be undone after a failure. {stuck_text(outcome['stuck'])}"
    return outcome.get("error") or status


def _entry_name(hass, kind, item_id):
    """A device or room (area) as the household names it in Home Assistant's registries now, else its ID."""
    name = _registry_name(hass, kind, item_id) if hass else item_id
    return item_id if name == item_id else f"“{name}”"


def _change_text(change, assistant, hass=None):
    """A change as proposed, in a line: what the review lists once nothing of it is planned or applied. hass: Home
    Assistant now, for an automation's, a device's and a room's name."""
    kind = change.get("kind")
    if is_edit(change):  # One assistant's own instructions: lines added, replaced or removed there.
        name = change.get("assistant") or assistant
        replaced = ", ".join(f"“{r}”" for r in change.get("replaces") or [])
        if not (change.get("text") or "").strip():
            return f"Remove from {name}'s instructions: {replaced}"
        text = f"Add to {name}'s instructions: “{change['text'].strip()}”"
        return text + (f", replacing {replaced}" if replaced else "")
    if kind == "preference":  # The household knowledge, which the assistant reads.
        who = "for you" if change.get("for") == "this_user" else "for everyone"
        text = f"Add to {assistant}'s instructions ({who}): “{change.get('text', '').strip()}”"
        if change.get("replaces"):
            text += ", replacing " + ", ".join(f"“{r}”" for r in change["replaces"])
        return text
    if kind == "assistant" and "llm_hass_api" in change:
        return f"{change.get('assistant') or assistant} keeps only: {', '.join(change['llm_hass_api']) or 'no LLM API'}"
    if kind == "assistant":
        return _recommended_text(change, assistant)
    if kind == "automation" and "on" in change:
        state = next((s for s in hass.states.async_all("automation")
                      if str(s.attributes.get("id")) == str(change.get("id"))), None) if hass else None
        name = (state.attributes.get("friendly_name") if state else None) or change.get("id")
        return f"Turn {'on' if change['on'] else 'off'} automation “{name}”"
    if kind in ("script", "automation", "scene"):
        config = change.get("config") or {}
        return f"{kind.capitalize()} “{config.get('alias') or config.get('name') or change.get('id')}”"
    if kind == "registry":
        target = change.get("entity_id") or _entry_name(hass, kind_of(change), change.get("device_id")
                                                        or change.get("area_id"))
        said = [f"{'Expose' if change['expose'] else 'Hide'} {target} {'to' if change['expose'] else 'from'} Assist"
                ] if "expose" in change else []
        said += [f"Rename {target} to “{change[k]}”" for k in ("name", "name_by_user") if change.get(k)]
        if "aliases" in change:
            said.append(f"Give {target} the alias{'es' if len(change['aliases']) > 1 else ''} "
                        + ", ".join(f"“{a}”" for a in change["aliases"]))
        if (change.get("entity_id") or change.get("device_id")) and "area_id" in change:
            to = _entry_name(hass, "area", change["area_id"]) if change["area_id"] else "no area"
            said.append(f"Move {target} to {to}")
        if "hidden_by" in change:
            said.append(f"{'Hide' if change['hidden_by'] else 'Unhide'} {target}")
        if "disabled_by" in change:
            said.append(f"Enable {target}")
        return "; ".join(said) or str(target)
    return kind or "change"


def _only_recommends(change):
    """Whether a change is only a recommendation: an assistant change that sets neither its instructions nor its LLM
    APIs."""
    return change.get("kind") == "assistant" and not is_edit(change) and "llm_hass_api" not in change


def _recommended_text(change, assistant):
    """An assistant change's recommendation, in a line: the options it names for the household to change by hand."""
    return f"For {change.get('assistant') or assistant}, consider: " + ", ".join(
        f"{k}: {v if isinstance(v, str) else json.dumps(v)}" for k, v in (change.get("recommend") or {}).items())


def _change_kind(change):
    """A change as proposed, labelled as the review labels its steps (improvements.KINDS)."""
    kind = change.get("kind")
    if kind == "preference" or is_edit(change):
        return "instructions"
    if kind == "registry":
        return ("exposure" if "expose" in change else "aliases" if "aliases" in change
                else "device" if change.get("entity_id") or change.get("device_id") else "area")
    return kind


def _runtime(hass, connection, msg):
    """The loaded improver, or None after answering that it isn't loaded, as devview.py does: the panel can stay open
    after the integration unloads."""
    if (runtime := loaded(hass)) is None:
        connection.send_error(msg["id"], "not_loaded", "Assist Improver isn't loaded.")
        return None
    return runtime


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/improvements"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_list(hass, connection, msg):
    """The improvements, and the questions waiting for the household beside them (conversations.questions)."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    items = runtime.improvements.listed()
    connection.send_result(msg["id"], {"improvements": [
        {"id": i["id"], "title": display_title(i), "status": i["status"], "pending": i["status"] in PENDING,
         **gains(i), "revision": bool(i.get("revises")),  # What it gets the household, counted.
         # Up for review but being revised: it waits on the improver, not the household.
         **({"revising": True} if i["status"] in PENDING and runtime.flow.revising(i["id"]) else {})}
        for i in items], "questions": await conversations.questions(runtime)})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/improvement",
                                  probatio.Required("improvement_id"): str})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_get(hass, connection, msg):
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    improvements = runtime.improvements  # Kept: the integration may unload while this waits.
    try:
        item = improvements.get(msg["improvement_id"])
    except CaseError as err:
        connection.send_error(msg["id"], "not_found", str(err))
        return
    planned = await plan_steps(hass, item) if "accept" in choices(item) else None  # Checked against HA now.
    names = {}
    for step in (planned or ((item.get("application") or {}).get("steps") or [], [], []))[0]:
        if step["kind"] == "household":
            for user_id in {*step["before"]["people"], *step["after"]["people"]}:
                user = await hass.auth.async_get_user(user_id) if getattr(hass, "auth", None) else None
                names[user_id] = getattr(user, "name", None) or user_id
    result = review(item, planned, names, hass, runtime.flow.revising(item["id"]), runtime.flow.resolvable(item))
    # The next one waiting on the household, one click away after a decision (not this one, none being revised).
    nxt = next((i for i in improvements.listed() if i["status"] in PENDING and i["id"] != item["id"]
                and not runtime.flow.revising(i["id"])), None)
    result["next_pending"] = {"id": nxt["id"], "title": display_title(nxt)} if nxt else None
    # A question waiting for the household too: not all caught up.
    result["questions"] = len(await conversations.questions(runtime))
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/decide",
                                  probatio.Required("improvement_id"): str, probatio.Required("decision"): str,
                                  probatio.Optional("note", default=""): str, probatio.Optional("reason"): str})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_decide(hass, connection, msg):
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    try:
        item = await runtime.improvements.decide(msg["improvement_id"], msg["decision"], note=msg["note"],
                                                  user_id=connection.user.id, reason=msg.get("reason"),
                                                  revising=runtime.flow.revising(msg["improvement_id"]),
                                                  editors=saver(hass, connection))
    except CaseError as err:
        connection.send_error(msg["id"], "decision", str(err))
        return
    except NoPanel:  # The panel stopped answering mid-change: it's finished from where it stands (changeset/finish).
        connection.send_error(msg["id"], "interrupted", "It was interrupted before it finished.")
        return
    # Where its conversation goes (flow.py); a revision goes straight back in at Propose, on a run of its own.
    _send_back(runtime, await runtime.flow.decided(item, msg["decision"], msg["note"]), "revision")
    conflict = item["outcome"]["status"] == "conflict"  # It says so, and asks before going back in (P0.7).
    connection.send_result(msg["id"], {"result": outcome_text(item), "status": item["status"],
                                       "ok": item["outcome"]["status"] in ("done", "recorded"),
                                       **({"asks": {"about": "conflict", "improvement_id": item["id"],
                                                    "conflicts": item["outcome"].get("conflicts") or []}}
                                          if conflict else {})})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/editors"})
@websocket_api.require_admin
@callback
def ws_editors(hass, connection, msg):
    """The panel saves scripts, automations and scenes for the improver on this connection (EditorChannel), while
    it's subscribed."""
    channel = hass.data.setdefault(CHANNELS, {})[id(connection)] = EditorChannel(hass, connection, msg["id"])
    connection.subscriptions[msg["id"]] = channel.close
    connection.send_result(msg["id"])


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/editors/saved", probatio.Required("key"): str,
                                  probatio.Optional("error"): str})
@websocket_api.require_admin
@callback
def ws_editors_saved(hass, connection, msg):
    """The panel's answer to a save it was asked for (EditorChannel.save): done, or HA's reason it wasn't."""
    asked, answer = hass.data.get(ANSWERS, {}).get(msg["key"], (None, None))
    if asked == id(connection) and not answer.done():
        answer.set_result(msg.get("error") or None)
    elif channel := hass.data.get(CHANNELS, {}).get(id(connection)):
        channel.late.discard(msg["key"])  # Too late to wait for, but it's landed (or HA refused it).
    connection.send_result(msg["id"])


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/changeset/finish"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_changeset_finish(hass, connection, msg):
    """Before anything else, the panel finishes a change left open (HA stopped in the middle of it, or a panel went
    away) from where it stands, saving its editor items: {result: what it did, for the improvement's own review} once
    it's final, {} if there's none to finish now (none open; HA hasn't started yet, when its start undoes what the
    improver writes itself first; or a save a panel didn't answer in time may still land)."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    editors = saver(hass, connection)
    outcome = (await runtime.improvements.recover(editors, lambda: late(hass))
               if editors and hass.state is CoreState.running else None)
    connection.send_result(msg["id"], {"result": outcome["brief"]} if outcome and "brief" in outcome else {})


def _send_back(runtime, rids, trigger):
    """A run of its own for each conversation sent back (to Propose for a revision, or a conflict the household
    agreed to resolve; to the stage that asked, with its answer): now, or right after the run in progress."""
    for rid in rids:
        runtime.pipeline.send_back(rid, trigger)


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/conversation/test",
                                  probatio.Required("recording_id"): str})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_conversation_test(hass, connection, msg):
    """The household marks a conversation as only a test: it ends in Your household as marked as a test; not while an
    improvement of it waits for the household (flow.Flow.waits). Whether it was marked."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    if not conversations.kept(runtime, msg["recording_id"]):
        connection.send_error(msg["id"], "not_found", "That conversation isn't kept.")
        return
    connection.send_result(msg["id"], {"marked": await runtime.flow.mark_test(msg["recording_id"])})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/conflict/resolve",
                                  probatio.Required("improvement_id"): str})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_conflict_resolve(hass, connection, msg):
    """The household agrees to send an improvement whose accept met a conflict back in at Propose, to resolve it."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    try:
        item = runtime.improvements.get(msg["improvement_id"])
    except CaseError as err:
        connection.send_error(msg["id"], "not_found", str(err))
        return
    if item["status"] != "conflict":
        connection.send_error(msg["id"], "decision", "That improvement didn't meet a conflict.")
        return
    _send_back(runtime, await runtime.flow.resolve(item), "conflict")
    connection.send_result(msg["id"], {"sent_back": True, "result": REVISING})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/answer",
                                  probatio.Required("recording_id"): str,
                                  probatio.Required("answer"): probatio.All(str, probatio.Length(min=1, max=500))})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_answer(hass, connection, msg):
    """The household answers the question a conversation waits at Your review with: it goes straight back to the
    stage that asked, in the same round, on a run of its own (flow.Flow.answered, P0.7)."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    if not await runtime.flow.answered(msg["recording_id"], msg["answer"]):
        connection.send_error(msg["id"], "not_asking", "That conversation has no question waiting.")
        return
    _send_back(runtime, [msg["recording_id"]], "answer")
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/household"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_household(hass, connection, msg):
    """The household knowledge (everyone's lines, then each person's; and as one plain text, which the settings'
    Uninstall shows to save), and Home Assistant's assistants."""
    knowledge = normalized(getattr(hass.data.get(KEY), "knowledge", None))
    lines = len(knowledge["everyone"]) + sum(len(v) for v in knowledge["people"].values())
    names = await user_names(hass, knowledge["people"])
    people = [{"user_id": user_id, "name": names.get(user_id) or "Someone", "lines": list(mine)}
              for user_id, mine in sorted(knowledge["people"].items())]
    me = connection.user
    connection.send_result(msg["id"], {"lines": lines, "everyone": list(knowledge["everyone"]), "people": people,
                                       "text": plain(knowledge, names),
                                       "me": {"user_id": me.id, "name": getattr(me, "name", None) or "You"},
                                       "pipelines": pipelines(hass)})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/household/edit",
                                  probatio.Required("scope"): str, probatio.Required("action"): probatio.In(("add", "update", "delete")),
                                  probatio.Optional("index"): int, probatio.Optional("old"): str, probatio.Optional("text"): str})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_household_edit(hass, connection, msg):
    """Add, change or remove one household knowledge line: everyone's (scope "everyone") or one person's (their user
    ID). A line being changed or removed must still read as it did (old), so two edits never cross."""
    household = hass.data.get(KEY)
    if household is None:
        connection.send_error(msg["id"], "not_ready", "Household knowledge isn't loaded yet.")
        return
    knowledge = normalized(household.knowledge)
    # A new line needs a person HA knows; lines of someone since removed can still be changed or deleted.
    if msg["scope"] != "everyone" and msg["scope"] not in knowledge["people"] \
            and await hass.auth.async_get_user(msg["scope"]) is None:
        connection.send_error(msg["id"], "unknown_person", "That person isn't set up in Home Assistant.")
        return
    lines = knowledge["everyone"] if msg["scope"] == "everyone" else knowledge["people"].setdefault(msg["scope"], [])
    text, index = (msg.get("text") or "").strip(), msg.get("index")
    if msg["action"] in ("update", "delete") and not (isinstance(index, int) and 0 <= index < len(lines)
                                                      and lines[index] == msg.get("old")):
        connection.send_error(msg["id"], "changed", "That line has changed since you opened it. Close and open it again.")
        return
    if msg["action"] in ("add", "update") and not text:
        connection.send_error(msg["id"], "empty", "Write the line first.")
        return
    if msg["action"] == "add":
        lines.append(text)
    elif msg["action"] == "update":
        lines[index] = text
    else:
        del lines[index]
    await household.save(knowledge)
    connection.send_result(msg["id"], {"lines": sum(len(v) for v in [knowledge["everyone"], *knowledge["people"].values()])})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/run"})
@websocket_api.require_admin
@callback
def ws_run_status(hass, connection, msg):
    """The run in progress (or the last one), and what Run now would do."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    connection.send_result(msg["id"], runtime.pipeline.status())


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/run/start",
                                  probatio.Required("confirmed"): True,
                                  probatio.Optional("only"): probatio.In(GATES),
                                  probatio.Optional("conversations"): probatio.All([str], probatio.Length(max=1000))})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_run_start(hass, connection, msg):
    """Start a run; the panel asks the user to confirm what it will spend first. only: Run one step. conversations
    (the home page's Run with some picked): a picked run, which admits only those it can take (conversations.row:
    runnable); one picked from Your household is sent in first (flow.Flow.sent_in), for a new round.
    Neither: a manual full run."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    picked = msg.get("conversations")  # None: not a picked run.
    if runtime.pipeline.running:
        connection.send_error(msg["id"], "busy", "A run is already in progress")
        return
    if reason := runtime.pipeline.refusal(msg.get("only")):  # Before anything is sent in.
        connection.send_error(msg["id"], "busy", reason)
        return
    if missing := [rid for rid in picked or [] if not conversations.kept(runtime, rid)]:
        connection.send_error(msg["id"], "not_found", f"{len(missing)} of those conversations aren't kept.")
        return
    for rid in picked or []:
        if runtime.flow.place(rid)["stage"] == "Your household" and conversations.row(runtime, rid)["runnable"]:
            await runtime.flow.sent_in(rid, by=connection.user.id)
    try:
        run = runtime.pipeline.start(trigger="manual", only=msg.get("only"), picked=picked)
    except CaseError as err:
        connection.send_error(msg["id"], "busy", str(err))
        return
    connection.send_result(msg["id"], {"run": run})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/run/cancel"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_run_cancel(hass, connection, msg):
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    await runtime.pipeline.cancel()
    connection.send_result(msg["id"], {"cancelled": True})


def _entry(hass, connection, msg):
    """The improver's config entry, or None after answering that it isn't loaded."""
    runtime = _runtime(hass, connection, msg)
    return runtime.pipeline.entry if runtime else None


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/settings"})
@websocket_api.require_admin
@callback
def ws_settings(hass, connection, msg):
    """The settings view: each AI role's model, the AI Tasks to choose from, and the other settings."""
    if (entry := _entry(hass, connection, msg)) is None:
        return
    connection.send_result(msg["id"], view(hass, entry))


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/settings/set",
                                  probatio.Optional("role"): str, probatio.Optional("entity_id"): probatio.Any(str, None),
                                  probatio.Optional("tests_per_goal"): int, probatio.Optional("schedule"): str,
                                  probatio.Optional("stage"): str, probatio.Optional("pause"): bool,
                                  probatio.Optional("developer_services"): bool})
@websocket_api.require_admin
@callback
def ws_settings_set(hass, connection, msg):
    """Change one setting; it applies right away, even during a run."""
    if (entry := _entry(hass, connection, msg)) is None:
        return
    try:
        options = updated(hass, entry, role=msg.get("role"), entity_id=msg.get("entity_id"),
                          tests_per_goal=msg.get("tests_per_goal"), schedule=msg.get("schedule"),
                          stage=msg.get("stage"), pause=msg.get("pause"),
                          developer_services=msg.get("developer_services"))
    except SettingsError as err:
        connection.send_error(msg["id"], "invalid", str(err))
        return
    hass.config_entries.async_update_entry(entry, options=options)
    connection.send_result(msg["id"], view(hass, entry))


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/settings/models",
                                  probatio.Required("entry_id"): str})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_settings_models(hass, connection, msg):
    """The models a provider offers for a new AI Task, from its own add-AI-Task flow."""
    try:
        connection.send_result(msg["id"], await provider_models(hass, msg["entry_id"]))
    except Exception as err:  # noqa: BLE001 - a provider's flow may refuse with anything: said, not raised.
        connection.send_error(msg["id"], "provider", f"The provider couldn't list its models ({err}).")


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/settings/create",
                                  probatio.Required("entry_id"): str, probatio.Required("model"): str,
                                  probatio.Optional("name"): str, probatio.Required("role"): str})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_settings_create(hass, connection, msg):
    """Add an AI Task through the provider's own flow, with the chosen model, and use it for one role."""
    if (entry := _entry(hass, connection, msg)) is None:  # Before adding anything at the provider.
        return
    if msg["role"] not in ROLES:  # Checked first, so nothing is added at the provider for nothing.
        connection.send_error(msg["id"], "invalid", f"Unknown role {msg['role']}")
        return
    entity_id, reason = await ai_setup.create_ai_task(hass, msg["entry_id"], "chosen", model=msg["model"],
                                                      name=msg.get("name"))
    if entity_id is None:
        connection.send_error(msg["id"], "create_failed", reason)
        return
    try:
        hass.config_entries.async_update_entry(entry, options=updated(hass, entry, role=msg["role"],
                                                                      entity_id=entity_id))
    except SettingsError as err:
        connection.send_error(msg["id"], "invalid", str(err))
        return
    connection.send_result(msg["id"], view(hass, entry))


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/settings/recommended"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_settings_recommended(hass, connection, msg):
    """The recommended setup for every step: AI Tasks that fit are reused, the rest added through the provider's own
    flow. The view comes back with notes on anything that couldn't be done."""
    if (entry := _entry(hass, connection, msg)) is None:
        return
    try:
        options, notes = await recommended_options(hass, entry)
    except SettingsError as err:
        connection.send_error(msg["id"], "invalid", str(err))
        return
    hass.config_entries.async_update_entry(entry, options=options)
    connection.send_result(msg["id"], {**view(hass, entry), "notes": notes})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/log"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_log(hass, connection, msg):
    """What the improver did, newest first: runs (by trigger; picked: a manual run on picked conversations),
    improvements going up for review, and decisions on them."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    names = {}

    async def name(user_id):
        if user_id not in names:
            user = await hass.auth.async_get_user(user_id) if user_id and getattr(hass, "auth", None) else None
            names[user_id] = getattr(user, "name", None)
        return names[user_id]
    events = []
    for run in getattr(runtime.role_runs, "runs", []):
        if run.get("kind") == "pipeline" and run.get("status") != "running":
            events.append({"at": run.get("finished") or run.get("started"), "kind": "run", "status": run.get("status"),
                           "trigger": run.get("trigger"), "only": run.get("only"), "progress": run.get("progress") or {},
                           "error": run.get("error"),
                           **({"picked": True} if run.get("trigger") == "manual" and "picked" in run else {})})
    for item in runtime.improvements.items.values():
        title = display_title(item)
        if item.get("copy"):
            events.append({"at": item.get("created"), "kind": "posted", "id": item["id"], "title": title})
        for decision in item.get("decisions", []):
            events.append({"at": decision.get("at"), "kind": "decision", "id": item["id"], "title": title,
                           "decision": decision["decision"], "reason": decision.get("reason"),
                           "outcome": decision.get("outcome"), "by": await name(decision.get("by"))})
    events.sort(key=lambda e: e.get("at") or "", reverse=True)
    connection.send_result(msg["id"], {"events": events[:100]})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/conversations",
                                  probatio.Optional("query"): str,
                                  probatio.Optional("days"): probatio.Any(None, probatio.All(int, probatio.Range(min=1))),
                                  probatio.Optional("order"): probatio.In(["newest", "oldest", "effort"]),
                                  probatio.Optional("offset", default=0): probatio.All(int, probatio.Range(min=0)),
                                  probatio.Optional("archived", default=False): bool,
                                  probatio.Optional("statuses"): [str],
                                  probatio.Optional("ids"): probatio.All([str], probatio.Length(max=5000))})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_conversations(hass, connection, msg):
    """A page of the kept conversations, found by what was said and when (conversations.listed); the archived ones
    instead if asked for, only those standing as asked (statuses), and where each of ids stands, whatever the
    filters."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    kept = await runtime.transcripts.all()
    connection.send_result(msg["id"], conversations.listed(
        runtime, kept, msg.get("query"), msg.get("days"), msg.get("order"), msg.get("offset", 0),
        archived=msg.get("archived", False), statuses=msg.get("statuses"), ids=msg.get("ids", ())))


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/conversation",
                                  probatio.Required("recording_id"): str})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_conversation(hass, connection, msg):
    """One conversation to read: what was said, turn by turn, and where it stands."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    if not conversations.kept(runtime, msg["recording_id"]):
        connection.send_error(msg["id"], "not_found", "That conversation isn't kept.")
        return
    shown = conversations.shown(runtime, await runtime.transcripts.all(), msg["recording_id"])
    connection.send_result(msg["id"], shown)


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/conversation/send",
                                  probatio.Required("recording_id"): str,
                                  probatio.Optional("note", default=""): probatio.All(str, probatio.Length(max=500))})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_conversation_send(hass, connection, msg):
    """Send a conversation in (flow.Flow.sent_in), as Assist's file_improvement tool does, so the pipeline takes it in
    (right away once it ends: the fast lane), past the quick check with a note, or sent in again
    after an earlier round looked at it (analysis.deliberate). One in the pipeline already isn't sent in again. One in
    Your household goes in again: it gets one fresh full analysis that reads the note as feedback, and a new round
    with fresh tests. It answers where it stands now (status), and whether the list leaves it out (hidden)."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    rid = msg["recording_id"]
    if not conversations.kept(runtime, rid):
        connection.send_error(msg["id"], "not_found", "That conversation isn't kept.")
        return
    if not conversations.row(runtime, rid)["sendable"]:  # In the pipeline already (Your household, or new, can go in).
        connection.send_error(msg["id"], "already_in", "The improver already has that conversation.")
        return
    await runtime.flow.sent_in(rid, msg.get("note", ""), by=connection.user.id)
    if runtime.recorder.index[rid].get("status") != "active":  # Ended: it gets its run now.
        runtime.pipeline.request(rid)
    now = conversations.row(runtime, rid)
    connection.send_result(msg["id"], {"status": now["status"], "hidden": now["hidden"]})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/conversation/hide",
                                  probatio.Required("recording_id"): str,
                                  probatio.Optional("hidden", default=True): bool})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_conversation_hide(hass, connection, msg):
    """Archive a conversation, out of the pipeline and the list, or (hidden: false) unarchive it: back in the list,
    and kept there while it stands where it does (flow.Flow.archive). It's kept, to check later changes against. One
    an improvement of which waits for the household isn't archived (flow.Flow.waits). Whether the list leaves it out
    now (hidden)."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    if not conversations.kept(runtime, msg["recording_id"]):
        connection.send_error(msg["id"], "not_found", "That conversation isn't kept.")
        return
    await runtime.flow.archive(msg["recording_id"], archived=msg.get("hidden", True))
    connection.send_result(msg["id"], {"hidden": conversations.row(runtime, msg["recording_id"])["hidden"]})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/conversation/delete",
                                  probatio.Required("recording_id"): str})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_conversation_delete(hass, connection, msg):
    """Delete a conversation for good (Recorder.forget): its recording and what the improver derived from it. During
    a run it's queued (Recorder.forget_later): gone from view at once, and deleted when the run ends."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    if not conversations.kept(runtime, msg["recording_id"]):
        connection.send_error(msg["id"], "not_found", "That conversation isn't kept.")
        return
    queued = runtime.pipeline.running
    await (runtime.recorder.forget_later if queued else runtime.recorder.forget)(msg["recording_id"])
    # Queued, a question it waited with goes from the count and the notification at once (deleted now, it goes
    # through Recorder.on_forgotten).
    if queued:
        runtime.improvements.refresh()
    connection.send_result(msg["id"], {"deleted": msg["recording_id"], **({"queued": True} if queued else {})})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/conversations/hide",
                                  probatio.Required("recording_ids"): probatio.All([str], probatio.Length(max=5000)),
                                  probatio.Optional("hidden", default=True): bool})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_conversations_hide(hass, connection, msg):
    """Archive many conversations at once (the home page's selection), or (hidden: false) unarchive them; those no
    longer kept are left out, and so are those an improvement of which waits for the household, from an archive
    (flow.Flow.waits). How many changed."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    keys = [rid for rid in dict.fromkeys(msg["recording_ids"]) if conversations.kept(runtime, rid)]
    changed = await runtime.flow.archive(*keys, archived=msg.get("hidden", True)) if keys else []
    connection.send_result(msg["id"], {"changed": len(changed)})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/conversations/delete",
                                  probatio.Required("recording_ids"): probatio.All([str], probatio.Length(max=5000))})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_conversations_delete(hass, connection, msg):
    """Delete many conversations at once (the home page's selection), as conversation/delete does one: during a run
    they're queued. Those no longer kept are left out."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    keys = [rid for rid in dict.fromkeys(msg["recording_ids"]) if conversations.kept(runtime, rid)]
    queued = runtime.pipeline.running
    if keys:
        await (runtime.recorder.forget_later if queued else runtime.recorder.forget)(*keys)
        if queued:  # As conversation/delete.
            runtime.improvements.refresh()
    connection.send_result(msg["id"], {"deleted": keys, **({"queued": True} if queued else {})})


@websocket_api.websocket_command({probatio.Required("type"): f"{DOMAIN}/uninstall"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_uninstall(hass, connection, msg):
    """Uninstall, from the settings: the improver's config entry is removed, as Home Assistant's own page removes it,
    with no notification of the household's lines, as its step showed them."""
    if (runtime := _runtime(hass, connection, msg)) is None:
        return
    entry = runtime.pipeline.entry  # Kept: the integration unloads as it's removed.
    if runtime.improvements.changesets.busy:  # Removing it would lose a change left open.
        connection.send_error(msg["id"], "busy", BUSY)
        return
    hass.data[SHOWN] = True
    try:
        await hass.config_entries.async_remove(entry.entry_id)
    finally:
        hass.data.pop(SHOWN, None)
    connection.send_result(msg["id"], {"removed": True})


def register_commands(hass):
    for handler in (ws_list, ws_get, ws_decide, ws_editors, ws_editors_saved, ws_changeset_finish, ws_household,
                    ws_run_status, ws_run_start, ws_run_cancel, ws_settings, ws_settings_set, ws_settings_models,
                    ws_settings_create, ws_settings_recommended, ws_log,
                    ws_household_edit, ws_conversations, ws_conversation, ws_conversation_send, ws_conversation_hide,
                    ws_conversation_delete, ws_conversations_hide, ws_conversations_delete, ws_conflict_resolve,
                    ws_answer, ws_conversation_test, ws_uninstall):
        websocket_api.async_register_command(hass, handler)
    for handler in DEVELOPER_COMMANDS:  # The developer view's: they answer only in developer mode.
        websocket_api.async_register_command(hass, handler)


async def async_setup_panel(hass, count=0):
    """The sidebar panel and its script, where Home Assistant's frontend runs (not in offline tests)."""
    if "frontend" not in hass.config.components or getattr(hass, "http", None) is None:
        return False
    from homeassistant.components.http import StaticPathConfig
    if not hass.data.get(STATIC_KEY):  # Static paths can't be removed, so only once per run.
        await hass.http.async_register_static_paths([StaticPathConfig(
            STATIC, str(Path(__file__).parent / "www"), cache_headers=False)])
        hass.data[STATIC_KEY] = True
    hass.data[PANEL_KEY] = True
    await _register(hass, count)
    return True


def set_count(hass, count):
    """The panel's sidebar title, with how many questions and improvements wait on the household: HA's sidebar has
    no badges for integrations' panels, but a panel's title can change."""
    if hass.data.get(PANEL_KEY):
        hass.async_create_task(_register(hass, count))


async def _register(hass, count):
    """The panel, as panel_custom registers one; one already there is replaced in the same step, so the sidebar never
    misses it."""
    from homeassistant.components import frontend, panel_custom
    if not hass.data.get(PANEL_KEY):  # Removed since.
        return
    frontend.async_remove_panel(hass, URL_PATH, warn_if_unknown=False)
    await panel_custom.async_register_panel(
        hass, URL_PATH, "assist-improver-panel", sidebar_icon="mdi:auto-fix", require_admin=True,
        sidebar_title=f"Assist Improver ({count})" if count else "Assist Improver",
        module_url=f"{STATIC}/panel.js?v={VERSION}",
        # The panel keeps clear of a phone's status bar and home indicator itself (style.js), so its footer stays put to
        # the end of a scroll.
        handle_safe_area=True)


def remove_panel(hass):
    from homeassistant.components import frontend
    hass.data.pop(PANEL_KEY, None)
    frontend.async_remove_panel(hass, URL_PATH, warn_if_unknown=False)
