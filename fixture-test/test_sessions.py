"""What the proposer and reviewer see, from why they need it: the open friction upfront (within a budget), every
other session a page at a time, the sessions a change would apply to, replays only where a change could matter, and
full recordings loaded only when opened."""

from copy import deepcopy
import json

import pytest

from test_ai_roles import ANALYSIS
from recordings import TARGET, make_recording, recorded_today
from kit import variant
from custom_components.assist_improver import evidence, hypotheses, sessions as session_set, triage
from custom_components.assist_improver.analyzer import to_analysis
from custom_components.assist_improver.cases import CaseError
from custom_components.assist_improver.exploration import SessionView
from custom_components.assist_improver.hypotheses.goals import HOME_COULDNT

FIRST = "Toggle the fixture relay."


def household(*specs):
    """Sessions from (id, first request, friction?) specs; friction ones analysed with the fixture's friction."""
    base, analyses, views = make_recording(), [], []
    for rid, text, rough in specs:
        record = variant(base, rid, text)
        view = SessionView(record)
        analyses.append(to_analysis(rid, ANALYSIS, view) if rough else triage.smooth_analysis(rid, {"why": "fine"}))
        views.append(view)
    return hypotheses.Sessions(analyses, views)


def test_the_proposer_gets_open_friction_in_full_and_the_rest_one_line_each(monkeypatch):
    s = household(("roughaa01", FIRST, True), ("roughbb01", "Flip the fixture relay.", True),
                  ("smoothaa1", "Relay off.", False))
    monkeypatch.setattr(hypotheses.households, "SCENARIOS_SHOWN", 1)  # Room for one script: the rest come one line each.
    overview = s.overview()
    [shown] = overview["friction_scenarios"]
    assert shown["session"] in ("roughaa0", "roughbb0")  # Open friction only: not the smooth one.
    more = overview["more_friction"]
    assert len(more) == 1 and more[0]["goals_with_friction"] == [{
        "turn": 1, "summary": more[0]["goals_with_friction"][0]["summary"], "friction": ["extra turn"]}]  # Its kinds.
    assert "1 sessions without friction" in overview["other_sessions"]  # Smooth sessions are a count.
    assert {u["session"] for u in overview["friction_scenarios"]} | {m["session"] for m in more} == \
        {s for s, _ in s.open_friction()}  # Every open goal is in front of the proposer, one way or the other.


def test_a_goals_one_line_says_each_device_it_missed_and_which_the_home_couldnt_do():
    """A request for several devices whose first one was reached: its summary alone would name what was done."""
    s = household(("roughaa01", FIRST, True))
    goals = s.analyses["roughaa0"]["goals"]
    goals += [{"turn": 1, "summary": f"{name} off", "kind": "state", "entity_id": f"switch.{name.lower()}",
               "state": "off", "serves": 1, "reached": False, **why}
              for name, why in (("Fan", {}), ("Pump", {"home_couldnt": "failed"}))]
    assert s._goal_line("roughaa0", 1) == {
        "turn": 1, "summary": goals[0]["summary"], "friction": ["extra turn", "unmet"],
        "unmet": [{"summary": "Fan off"}, {"summary": "Pump off", "home_couldnt": HOME_COULDNT["failed"]}]}


def test_every_other_session_is_a_page_away_filtered_by_what_a_rule_touches(monkeypatch):
    s = household(*[(f"talk{n}xxxxx", f"Turn the fixture relay off {n}.", n % 2 == 0) for n in range(5)])
    monkeypatch.setattr(session_set, "PAGE", 2)
    first = s.listing()
    assert first["total"] == 5 and first["pages"] == 3 and len(first["sessions"]) == 2 and "next" in first
    assert s.listing(page=3)["sessions"] and "next" not in s.listing(page=3)
    assert {r["state"] for r in s.listing(state="without_friction", page=1)["sessions"]} == {"without_friction"}
    assert s.listing(words="off 3")["total"] == 1
    assert s.listing(device=TARGET)["total"] == 5 and s.listing(device="Fixture Relay")["total"] == 5
    assert s.listing(device="switch.nothing_like_it")["total"] == 0


def test_a_draft_comes_with_the_sessions_it_would_apply_to_without_friction_first():
    s = household(("roughaa01", FIRST, True), ("roughbb01", "Flip the fixture relay.", True),
                  ("smoothaa1", "Relay off.", False), ("elsewhra1", "Kitchen light on.", False))
    elsewhere = s.briefs["elsewhra"]
    elsewhere.update(entities=["light.kitchen"], words=["kitchen light"], domains=["light"],
                     requests=["Kitchen light on."])
    draft = {"goals": [{"session": "roughaa0", "goal_turn": 1}],
             "changes": [{"kind": "registry", "entity_id": TARGET, "aliases": ["garage button"]}]}
    applies = s.where_it_applies_to(draft)
    order = [r["session"] for r in applies["sessions"]]
    assert order[0] == "smoothaa" and "roughaa0" not in order and "elsewhra" not in order  # Its own goal isn't listed.
    assert applies["count"] == 2 and all(r["touches"] == "its devices" for r in applies["sessions"])


def test_a_change_applies_to_what_its_devices_heard_and_what_is_asked_of_the_rooms_and_floors_it_names():
    """A device with each of its entities: its lamp, its satellite."""
    s = household(("talkaaaa1", "Say it.", False))
    [talk], source = s.briefs.values(), s.household.source
    source["devices"] = {"post": {"name": "Post"}}
    source["entities"] = {e: {"name": e, "device_id": "post"} for e in ("light.post", "assist_satellite.post")}
    source["areas"] = {"den": {"name": "Den", "floor_id": "top"}}
    source["floors"] = {"top": {"name": "Upstairs"}}
    moved = {"kind": "registry", "device_id": "post", "area_id": "den"}
    for of_it, touches in (({"heard_by": ["post"]}, "its devices"), ({"entities": ["light.post"]}, "its devices"),
                           ({"heard_by": ["assist_satellite.post"]}, "its devices"), ({"words": ["den"]}, "their areas"),
                           ({"words": ["upstairs"]}, "their areas"), ({"words": ["attic"]}, None),
                           ({"requests": ["Turn off the lights in the den"]}, "their areas")):
        s.briefs["talkaaaa"] = {**talk, "heard_by": [], "entities": [], "words": [], **of_it}
        found = s.where_it_applies_to({"changes": [moved]})["sessions"]
        assert [r["touches"] for r in found] == ([touches] if touches else []), of_it
    record = make_recording()  # What heard a session: the device, and its satellite, each request names.
    record["turns"][1]["heard_by"] = {"device_id": "post", "satellite_id": "assist_satellite.post"}
    assert session_set.brief(SessionView(record), "talkaaaa1")["heard_by"] == ["assist_satellite.post", "fixture-phone"]


@pytest.mark.parametrize("name, request_, found", [
    ("Den", "Water the garden", False), ("Den", "Turn off the lights in the den", True), ("Den", "Den lights off", True),
    ("Den", "Close the den's blinds", True), ("Küche", "Küchenlicht an", True), ("Bad", "Schlafbad heizen", False),
    ("Éden", "Bonjour à l'éden", True), ("寝室", "今すぐ寝室の電気を消して", True), ("거실", "우리거실 불 꺼", True)])
def test_a_name_or_an_area_is_found_where_a_word_starts(name, request_, found):
    """A Latin letter right before it rules it out, and nothing else does: some scripts write no spaces."""
    b = {"entities": [], "heard_by": [], "words": [], "requests": [request_], "live_context": False, "domains": []}
    for kind in ("names", "areas"):
        fp = {"devices": set(), "names": set(), "areas": set(), "exposure": False, kind: {"attic", name.casefold()}}
        for said in (b, {**b, "requests": [], "words": ["upstairs", request_.casefold()]}):
            assert session_set.applies(said, fp) == (f"their {kind}" if found else None), kind


@pytest.mark.asyncio
async def test_regression_replays_only_the_sessions_a_change_could_affect(monkeypatch):
    s = household(("roughaa01", FIRST, True), ("smoothaa1", "Relay off.", False), ("elsewhra1", "Kitchen on.", False))
    s.briefs["elsewhra"].update(entities=["light.kitchen"], words=["kitchen light"], domains=["light"],
                                requests=["Kitchen on."], live_context=False)
    replayed = []

    async def replay_calls(recording, today, setup=None):
        replayed.append(recording["id"])
        return []
    monkeypatch.setattr(evidence, "replay_calls", replay_calls)

    async def no_implementation(self, hypothesis, setup):
        return []
    monkeypatch.setattr(evidence.Evidence, "implementation", no_implementation)
    checks = await evidence.Evidence(s, recorded_today(make_recording())).check(
        {"goals": [], "changes": [{"kind": "registry", "entity_id": TARGET, "aliases": ["garage button"]}]})
    assert sorted(set(replayed)) == ["roughaa01", "smoothaa1"]  # Not the kitchen session: nothing it did can change.
    assert checks["resolution_signals"]["not_replayed"]["count"] == 1


@pytest.mark.asyncio
async def test_the_same_request_said_every_evening_is_checked_and_listed_once(monkeypatch):
    """The newest stands for them; one said elsewhere, or whose calls said something else or were at another device,
    is another. What the home did meanwhile (a sensor of the hall's, one evening) makes none."""
    s = household(*[(f"evening{n}", FIRST, False) for n in range(6)])
    for n, b in enumerate(sorted(s.briefs)):
        s.briefs[b] |= {"started": f"2026-03-0{9 - n}T20:00:00+00:00"}
    s.briefs["evening1"]["entities"].append("binary_sensor.hall_motion")
    s.briefs["evening3"]["heard_by"] = ["hall-speaker"]
    s.briefs["evening4"]["domains"] = ["fan"]
    s.briefs["evening5"]["called"] = ["media_player.hall"]
    replayed = []

    async def replay_calls(recording, today, setup=None):
        replayed.append(recording["id"])
        return [(1, {"said": FIRST}, {"answered_by": "with" if setup else "without"})]
    monkeypatch.setattr(evidence, "replay_calls", replay_calls)
    found = await evidence.Evidence(s, recorded_today(make_recording())).check(
        {"goals": [], "changes": [{"kind": "registry", "entity_id": TARGET, "area_id": "fixture_area"}]})
    signals = found["resolution_signals"]
    assert sorted(set(replayed)) == ["evening0", "evening3", "evening4", "evening5"]
    assert signals["sessions_checked"] == 6
    assert {(r["session"], r["conversations"]) for r in signals["resolving_differently"]} == {
        ("evening0", 3), ("evening3", 1), ("evening4", 1), ("evening5", 1)}


@pytest.mark.asyncio
async def test_a_conversation_is_said_again_once_without_a_change_and_once_with_each(monkeypatch):
    """A draft checked, then its reviewer's check of the same changes, then another draft: only what differs is said.
    One that couldn't be said is tried again."""
    s, said = household(("talkaaaa1", FIRST, False)), []

    async def replay_calls(recording, today, setup=None):
        said.append((setup or {}).get("registry", {}).get("entities", {}).get(TARGET))
        if len(said) == 2:  # The first with a change.
            raise CaseError("Not this time.")
        return [(1, {"said": FIRST}, {"answered_by": "with" if setup else "without"})]
    monkeypatch.setattr(evidence, "replay_calls", replay_calls)
    facts = evidence.Evidence(s, recorded_today(make_recording()))
    hall, porch = ({"kind": "registry", "entity_id": TARGET, "area_id": area} for area in ("hall", "porch"))
    checks = [(await facts.check({"goals": [], "changes": [change]}))["resolution_signals"]
              for change in (hall, hall, hall, porch)]
    assert [c["count"] for c in checks] == [0, 1, 1, 1] and checks[1] == checks[2]
    assert said == [None, {"area_id": "hall"}, {"area_id": "hall"}, {"area_id": "porch"}]


@pytest.mark.asyncio
async def test_full_recordings_load_only_when_opened_and_only_a_few_stay(monkeypatch):
    base = make_recording()
    records = {f"lazy{n}xxxxx": variant(base, f"lazy{n}xxxxx", f"Fixture relay off {n}.") for n in range(4)}
    views = {rid: SessionView(r) for rid, r in records.items()}
    briefs = [session_set.brief(v, rid) for rid, v in views.items()]
    analyses = [triage.smooth_analysis(rid, {"why": "fine"}) for rid in records]
    loaded = []

    async def load(rid):
        loaded.append(rid)
        return SessionView(deepcopy(records[rid]))
    monkeypatch.setattr(session_set, "LOADED", 2)
    s = hypotheses.Sessions(analyses, briefs=briefs, loader=load, household=views["lazy0xxxxx"], assistant=None)
    assert loaded == [] and s.listing()["total"] == 4  # Listing and filtering read briefs only.
    for rid in ("lazy1xxxxx", "lazy2xxxxx", "lazy3xxxxx"):
        assert (await s.load(rid)) is not None
    assert s.views.get("lazy0xxx") is None  # The household is today's setup, never a session as it went.
    assert s.views.get("lazy1xxx") is None and s.views.get("lazy3xxx") is not None  # Only the newest two stay loaded.
    assert loaded == ["lazy1xxxxx", "lazy2xxxxx", "lazy3xxxxx"]
    result = await hypotheses.ReadSession(s).async_call(None, type("I", (), {"tool_args": {"session": "lazy1xxx"}})(), None)
    assert result.data["session"] == "lazy1xxx" and loaded[-1] == "lazy1xxxxx"  # Opened again: loaded again.


@pytest.mark.asyncio
async def test_briefs_are_made_once_per_recording_and_again_only_when_it_changes(hass):
    base = make_recording()
    stores = {"brief001": variant(base, "brief001", "Fixture relay off.")}
    exported = []

    class Recorder:
        index = {"brief001": {"status": "session_expired", "user_turns": 4, "updated": "1"}}

        def __init__(self):
            self.hass = hass

        async def export(self, rid):
            exported.append(rid)
            return deepcopy(stores[rid])
    recorder, cache = Recorder(), session_set.BriefCache(hass)
    briefs, household_view, _ = await session_set.catalog(cache, recorder, ["brief001"])
    assert [b["session"] for b in briefs] == ["brief001"] and household_view is not None
    await session_set.catalog(cache, recorder, ["brief001"])
    assert exported.count("brief001") == 2  # Once for the brief, once for the household's view: never again for the brief.
    recorder.index["brief001"]["updated"] = "2"
    await session_set.catalog(cache, recorder, ["brief001"])
    assert exported.count("brief001") == 3  # Changed: read once more, for its new brief and the household's view.


@pytest.mark.asyncio
async def test_a_brief_stamped_by_an_earlier_format_is_made_again_on_the_next_read(hass):
    base = make_recording()
    stores = {"brief001": variant(base, "brief001", "Fixture relay off.")}
    exported = []

    class Recorder:
        index = {"brief001": {"status": "session_expired", "user_turns": 4, "updated": "1"}}

        def __init__(self):
            self.hass = hass

        async def export(self, rid):
            exported.append(rid)
            return deepcopy(stores[rid])
    recorder, cache = Recorder(), session_set.BriefCache(hass)
    await cache.get(recorder, "brief001")
    await cache.get(recorder, "brief001")
    assert exported == ["brief001"]  # Same format: kept.
    cache.briefs["brief001"]["stamp"][-1] = session_set.BRIEF_FORMAT - 1  # Stored by the format before.
    await cache.get(recorder, "brief001")
    assert exported == ["brief001"] * 2
    assert cache.briefs["brief001"]["stamp"][-1] == session_set.BRIEF_FORMAT


@pytest.mark.asyncio
async def test_while_briefs_are_made_only_the_views_the_run_may_still_use_are_held(hass):
    """A view read in full is megabytes: while the briefs are made, only the newest that could be the household's view
    (replayable, else any) and the assistant's stay held, and the run gets the same two as choosing among them all."""
    import gc
    import weakref

    class View:  # A recording's view, read in full.
        def __init__(self, rid):
            self.rid = rid

    async def run(specs):
        """specs: {id: (started, replayable, used an assistant)}. Returns (household, assistant, held at each read)."""
        made, held = [], []

        class Cache:
            async def get(self, recorder, rid):
                gc.collect()
                held.append(sorted(ref().rid for ref in made if ref() is not None))
                view = View(rid)
                made.append(weakref.ref(view))
                started, replayable, assistant = specs[rid]
                return {"recording_id": rid, "started": started, "replayable": replayable,
                        "assistant": assistant}, view

            async def save(self, recorder):
                pass

        class Recorder:
            def __init__(self):
                self.hass = hass
        briefs, household, assistant = await session_set.catalog(Cache(), Recorder(), list(specs))
        assert [b["recording_id"] for b in briefs] == list(specs)
        return household and household.rid, assistant and assistant.rid, held

    household, assistant, held = await run({
        "old": ("2026-10-01", True, False), "mid": ("2026-10-02", False, True), "new": ("2026-10-03", True, False),
        "tie": ("2026-10-03", True, True),  # As new as the one before it: the first wins.
        "late": ("2026-10-04", False, False), "last": ("2026-10-01", False, False)})
    assert (household, assistant) == ("new", "tie")
    assert held == [[], ["old"], ["mid", "old"], ["mid", "new"], ["new", "tie"], ["new", "tie"]]
    household, assistant, held = await run({"a": ("2026-10-01", False, False), "b": ("2026-10-02", False, False),
                                            "c": ("2026-10-02", False, False)})
    assert (household, assistant, held[-1]) == ("b", None, ["b"])  # None replayable: the newest.


@pytest.mark.asyncio
async def test_a_view_and_its_time_zone_are_made_off_the_event_loop(hass, monkeypatch):
    """A view and a brief read every turn of a recording (megabytes): they're made off the event loop. The view shows
    the turns' times in the household's time zone, which Home Assistant may read from disk the first time: resolved
    once, off the event loop, and the view uses what it got."""
    import zoneinfo
    from test_retention import on_the_event_loop
    from custom_components.assist_improver import exploration
    from custom_components.assist_improver.hypotheses import scenario
    record = variant(make_recording(), "zoned001", FIRST)
    for turn in record["turns"]:
        turn["source"]["time_zone"] = "America/Los_Angeles"
    first = record["turns"][0]["source"]
    first["states"]["sensor.alarm"] = {"entity_id": "sensor.alarm", "state": "2026-10-24T10:00:00+00:00",
                                       "attributes": {"device_class": "timestamp"}}
    first["exposure"]["sensor.alarm"] = True
    looked_up, zone_info, made, turns_of = [], zoneinfo.ZoneInfo, [], exploration.recording_turns
    briefed, replayable = [], session_set.replayable_turns

    def watched(key):
        looked_up.append(on_the_event_loop())
        return zone_info(key)

    def making(*args, **kwargs):
        made.append(on_the_event_loop())
        return turns_of(*args, **kwargs)
    def briefing(recording):
        briefed.append(on_the_event_loop())
        return replayable(recording)
    monkeypatch.setattr(zoneinfo, "ZoneInfo", watched)
    monkeypatch.setattr(exploration, "recording_turns", making)
    monkeypatch.setattr(session_set, "replayable_turns", briefing)

    class Recorder:
        index = {"zoned001": {"status": "session_expired", "user_turns": 4, "updated": "1"}}

        def __init__(self):
            self.hass = hass

        async def export(self, rid):
            return deepcopy(record)
    _, view, _ = await session_set.catalog(session_set.BriefCache(hass), Recorder(), ["zoned001"])
    assert view.zone.key == "America/Los_Angeles"
    assert scenario({"recording_id": "zoned001", "goals": []}, view)["turns"][0]["at"] == "Wed 2025-12-31 16:00"
    assert not any(looked_up) and made and not any(made) and briefed and not any(briefed)


def test_decisions_come_upfront_bounded_and_read_improvement_reads_a_decided_one_whole():
    """A decided change's long value is cut upfront, saying read_improvement reads it whole, and it does, declined ones
    too (DETAILS P12.8.3)."""
    steps = [{"action": "switch.turn_on", "target": {"entity_id": TARGET}}] * 40
    changes = [{"kind": "registry", "entity_id": TARGET, "aliases": ["Garage"], "name": None, "area_id": ""},
               {"kind": "script", "id": "press", "config": {"sequence": steps[:2]}},
               {"kind": "script", "id": "press_all", "config": {"sequence": steps}}]
    feedback = [{"improvement": "imp9", "title": "Name it Garage", "decision": "decline", "status": "declined",
                 "note": "Not that name", "changes": changes, "details": {"changes": changes, "cause": "c"}}]
    [decision] = hypotheses.decisions(feedback)
    assert decision["improvement"] == "imp9" and decision["note"] == "Not that name" and decision["changes"][0] == {
        "kind": "registry", "entity_id": TARGET, "aliases": ["Garage"]}  # Empty values dropped.
    assert decision["changes"][1] == {"kind": "script", "id": "press", "config": {"sequence": steps[:2]}}
    cut = decision["changes"][2]["config"]
    assert len(cut) < len(json.dumps(steps)) and cut.endswith("more characters: read_improvement reads it whole]")
    s = household(("sess0001", "Turn on the relay.", True))
    s.feedback, s.existing = feedback, []
    read = next(t for t in hypotheses.reviewer_tools(s, hypotheses.SubmitReview(s)) if t.name == "read_improvement")
    whole = read.run("imp9")
    assert whole["changes"][2]["config"] == {"sequence": steps} and whole["status"] == "declined"
    assert "the household decided on imp9" in read.run("imp8")["error"]

