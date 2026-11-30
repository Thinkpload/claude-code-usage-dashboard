"""Core checks: python test_usage_report.py"""
import contextlib
import hashlib
import io
import json
import os
import tempfile
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from claude_usage_dashboard import usage_report as ur

CFG = dict(ur.DEFAULT_CONFIG)
CFG["observations"] = []
CFG["tz_offset_hours"] = 3
CFG["strip_prefixes"] = ["c--Users-ann-code-", "c--Users-ann"]
CFG["groups"] = [
    {"id": "core", "label": "Main work", "match": ["acme-api"]},
    {"id": "work", "label": "Work misc", "match": ["acme-*", "*-infra*"]},
    {"id": "personal", "label": "Personal", "match": ["*"]},
]

SLUG = "c--Users-ann-code-acme-api"


def write_session(root, slug, sid, records):
    d = os.path.join(root, slug)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, sid + ".jsonl"), "w", encoding="utf8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def asst(ts, req, model="claude-opus-5", out=100):
    return {"type": "assistant", "timestamp": ts, "requestId": req,
            "message": {"model": model, "usage": {"input_tokens": 1, "cache_creation_input_tokens": 10,
                                                  "cache_read_input_tokens": 1000, "output_tokens": out,
                                                  "output_tokens_details": {"thinking_tokens": 40}}}}


def user(ts, tool=False):
    content = [{"type": "tool_result"}] if tool else "hello"
    return {"type": "user", "timestamp": ts, "message": {"content": content}}


def test_scan_dedupes_and_applies_idle_rule():
    with tempfile.TemporaryDirectory() as root:
        # 12:00 UTC = 15:00 local; three lines of one call (one requestId) + a call after 30 min idle
        write_session(root, SLUG, "s1", [
            user("2026-09-01T12:00:00Z"),
            asst("2026-09-01T12:00:05Z", "r1"), asst("2026-09-01T12:00:05Z", "r1"), asst("2026-09-01T12:00:05Z", "r1"),
            user("2026-09-01T12:04:05Z", tool=True),
            asst("2026-09-01T12:34:05Z", "r2"),
        ])
        days = ur.scan(CFG, root)
    v = days["2026-09-01"]["acme-api"]
    assert v["models"]["claude-opus-5"]["calls"] == 2, "duplicate requestIds must collapse into one call"
    assert v["msgs"] == 1, "a tool_result is not a user message"
    assert v["sec"] == 245, f"5s + 240s, the 30 min gap does not count; got {v['sec']}"
    assert v["hours"][15] == 245, "activity lands in local hour 15"


def test_skill_attribution_and_context_buckets():
    with tempfile.TemporaryDirectory() as root:
        skill_call = {"type": "assistant", "timestamp": "2026-09-01T12:00:05Z", "requestId": "r1",
                      "message": {"model": "claude-opus-5", "usage": {"input_tokens": 1, "cache_read_input_tokens": 200_000, "output_tokens": 10},
                                  "content": [{"type": "tool_use", "id": "t1", "name": "Skill", "input": {"skill": "demo"}}]}}
        skill_body = {"type": "user", "timestamp": "2026-09-01T12:00:06Z", "isMeta": True, "sourceToolUseID": "t1",
                      "message": {"content": [{"type": "text", "text": "x" * 40_000}]}}  # ~10k tokens
        write_session(root, SLUG, "s1",
                      [user("2026-09-01T12:00:00Z"), skill_call, skill_body, asst("2026-09-01T12:00:30Z", "r2"), asst("2026-09-01T12:00:40Z", "r3")])
        days = ur.scan(CFG, root)
    ins = days["2026-09-01"]["acme-api"]["ins"]
    assert ins["ctx"]["150_250"] > 0 and ins["ctx"]["lt50"] > 0, "calls are bucketed by context size"
    # two calls after the skill loaded x 10k tokens x 0.5/1M
    assert abs(ins["skills"]["demo"] - 2 * 10_000 * 0.5 / 1e6) < 1e-9, ins["skills"]
    assert ins["sessions"] == 1 and ins["sessions_short"] == 0
    assert days["2026-09-01"]["acme-api"]["msgs"] == 1, "the meta record carrying the skill text is not a user message"


def test_effort_splits_spend():
    """Calls and their load units by effort level, so the page can set a call's share against its spend."""
    with tempfile.TemporaryDirectory() as root:
        hi, mx = asst("2026-09-01T12:00:05Z", "r1", out=100), asst("2026-09-01T12:00:30Z", "r2", out=900)
        hi["effort"], mx["effort"] = "high", "max"
        write_session(root, SLUG, "s1", [user("2026-09-01T12:00:00Z"), hi, mx])
        days = ur.scan(CFG, root)
    ins = days["2026-09-01"]["acme-api"]["ins"]
    assert dict(ins["effort"]) == {"high": 1, "max": 1}
    cells = ins["effort_cells"]                    # effort -> model -> context bucket -> [calls, units, output, cache write units]
    hi_c, mx_c = cells["high"]["claude-opus-5"]["lt50"], cells["max"]["claude-opus-5"]["lt50"]   # 1 011 tokens of context
    assert hi_c[0] == 1 and mx_c[0] == 1 and hi_c[2] == 100 and mx_c[2] == 900, cells
    assert abs(hi_c[1] + mx_c[1] - ins["units"]) < 1e-9 and mx_c[1] > hi_c[1], cells
    assert abs(hi_c[3] - 10 * ur.weights_for("claude-opus-5", CFG)["cache_create"] / 1e6) < 1e-12, "cache writes kept apart for the price"
    hist = ur.merge({"days": {}}, days)
    assert hist["days"]["2026-09-01"]["acme-api"]["ins"]["effort_cells"]["max"]["claude-opus-5"]["lt50"][2] == 900


CURRENT_MODELS = ["claude-fable-5-1", "claude-fable-5", "claude-opus-5-5", "claude-opus-5", "claude-opus-4-8", "claude-opus-4-7",
                  "claude-opus-4-6", "claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6", "claude-haiku-5-5", "claude-haiku-4-5"]


def test_every_current_model_has_its_own_weights_and_label():
    """A family prefix is only a fallback: claude-haiku-5-5 under claude-haiku costs 10x, claude-sonnet-5-5 under claude-sonnet-5 doubles cache reads."""
    w, labels = ur.DEFAULT_CONFIG["token_weights"], ur.DEFAULT_CONFIG["model_labels"]
    for m in CURRENT_MODELS:
        assert m in w, m + " is weighted by prefix, not by its own row"
        assert ur.weights_for(m, ur.DEFAULT_CONFIG) is w[m], m
        assert m in labels, m + " has no label"
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.example.json"), encoding="utf8") as f:
        example = json.load(f)
    assert example["token_weights"] == w and example["model_labels"] == labels, "config.example.json drifted from DEFAULT_CONFIG"


def test_user_weights_and_labels_add_to_the_defaults():
    """A config.json with its own token_weights or model_labels still gets models added to the code later."""
    old = ur.OUT_DIR
    with tempfile.TemporaryDirectory() as tmp:
        try:
            ur.set_out_dir(tmp)
            mine = {"input": 1, "cache_create": 1, "cache_read": 0, "output": 1}
            ur.save_json(ur.CONFIG_PATH, {"token_weights": {"claude-opus-5": mine}, "model_labels": {"claude-opus-5": "Mine"}})
            cfg = ur.load_config()
        finally:
            ur.set_out_dir(old)
    assert cfg["token_weights"]["claude-opus-5"] == mine and cfg["model_labels"]["claude-opus-5"] == "Mine", "the user's own entry wins"
    for k in ("token_weights", "model_labels"):
        for m, v in ur.DEFAULT_CONFIG[k].items():
            if m != "claude-opus-5":
                assert cfg[k].get(m) == v, k + ": " + m + " lost"


def test_models_without_their_own_weights_or_label_are_reported():
    """A model priced by a family row or by "default", or shown without a label, gets a warning in the run's output."""
    cfg = dict(ur.DEFAULT_CONFIG, token_weights={k: v for k, v in ur.DEFAULT_CONFIG["token_weights"].items() if k != "claude-opus-5-5"})
    tok = {"calls": 1, "input": 10, "cache_create": 0, "cache_read": 0, "output": 100}
    models = {"claude-opus-5": tok, "claude-opus-5-5": tok, "gpt-x": tok, "claude-sonnet-9": dict(tok, input=0, output=0)}
    data = {"today": "2026-11-16", "days": [{"d": "2026-11-15", "p": {"acme": {"models": models}}},
                                            {"d": "2026-09-01", "p": {"acme": {"models": {"claude-haiku-9": tok}}}}]}
    out = ur.model_warnings(data, cfg)
    assert not any(w.startswith("Warning: claude-opus-5 ") for w in out), "exact weights and a label: silent"
    assert any("claude-opus-5-5 is weighted as claude-opus-5 " in w for w in out), "matched by the longest prefix"
    assert any("gpt-x is weighted as default " in w for w in out), "matched by default"
    assert any("gpt-x has no label" in w for w in out) and not any("claude-opus-5-5 has no label" in w for w in out)
    assert not any("claude-sonnet-9" in w or "claude-haiku-9" in w for w in out), "no spend, or older than the window: silent"
    assert ur.weights_for("claude-opus-5-5", cfg) == cfg["token_weights"]["claude-opus-5"]


def test_groups_and_names():
    assert ur.project_name("c--Users-ann-code-acme-billing", CFG) == "acme-billing"
    assert ur.project_name("c--Users-ann", CFG) == "~"
    assert ur.group_of("acme-api", CFG) == "core"
    assert ur.group_of("acme-billing", CFG) == "work"
    assert ur.group_of("shared-infra-2", CFG) == "work"
    assert ur.group_of("stargazing-app", CFG) == "personal"


def test_aliases_fold_worktrees_into_their_project():
    """A worktree logs under a folder of its own; an alias adds its days into the main project on the dashboard,
    while history keeps them apart, so changing the alias later redraws the past too."""
    cfg = dict(CFG, aliases={"acme-api--worktrees-*": "acme-api"})
    def snap(sec, sid, calls):
        ins = dict(ur.new_ins(), units=calls, sessions=1, effort={"high": calls})
        return {"sec": sec, "hours": [sec] + [0] * 23, "msgs": 1, "sessions": [sid], "prompts": {"ship it": 1}, "ins": ins,
                "models": {"claude-opus-5": {"calls": calls, "input": 0, "cache_create": 0, "cache_read": 0, "output": 0, "thinking": 0}}}
    hist = {"days": {"2026-09-01": {"acme-api": snap(100, "a", 5), "acme-api--worktrees-z1": snap(40, "b", 2)},
                     "2026-09-02": {"acme-api--worktrees-z2": snap(30, "c", 1), "stargazing-app": snap(10, "d", 1)}}}
    data = ur.build_data(hist, cfg, datetime(2026, 9, 3, 12, tzinfo=ur.tz(cfg)))
    assert data["projects"] == {"acme-api": "core", "stargazing-app": "personal"}
    p = data["days"][0]["p"]["acme-api"]
    assert (p["sec"], p["hours"][0], p["sessions"], p["prompts"]) == (140, 140, ["a", "b"], {"ship it": 2})
    assert (p["models"]["claude-opus-5"]["calls"], p["ins"]["units"], p["ins"]["sessions"], p["ins"]["effort"]) == (7, 7, 2, {"high": 7})
    assert set(data["days"][1]["p"]) == {"acme-api", "stargazing-app"}, "a worktree alone on a day is renamed"
    assert set(hist["days"]["2026-09-01"]) == {"acme-api", "acme-api--worktrees-z1"}, "history is not rewritten"


def test_holidays_reach_the_page():
    """Dates from the config go into the page as is: its day norm drops to the day-off one on them."""
    cfg = dict(CFG, holidays=["2026-09-02"])
    data = ur.build_data({"days": {}}, cfg, datetime(2026, 9, 3, 12, tzinfo=ur.tz(cfg)))
    assert data["holidays"] == ["2026-09-02"]
    assert ur.build_data({"days": {}}, dict(CFG), datetime(2026, 9, 3, 12, tzinfo=ur.tz(CFG)))["holidays"] == []


def test_home_slug_matches_claude_code_encoding():
    """The default strip_prefixes must peel the home path off a real log folder name."""
    cfg = dict(CFG)
    cfg["strip_prefixes"] = [ur.home_slug(r"C:\Users\ann") + "-", ur.home_slug(r"C:\Users\ann")]
    assert ur.project_name("c--Users-ann-code-acme-api", cfg) == "code-acme-api"
    assert ur.project_name("c--Users-ann--dev-notes", cfg) == "dev-notes", "leading dashes are trimmed"
    assert ur.home_slug("/home/ann") == "-home-ann"


def test_merge_keeps_fuller_snapshot():
    hist = {"days": {"2026-09-01": {"P": {"sec": 100, "hours": [0] * 24, "msgs": 3, "sessions": ["a", "b"], "ins": ur.new_ins(),
                                          "models": {"claude-opus-5": {"calls": 5, "input": 0, "cache_create": 0, "cache_read": 0, "output": 0, "thinking": 0}}}}}}
    fresh = {"2026-09-01": {"P": {"sec": 40, "hours": [0] * 24, "msgs": 1, "mine": 0, "nudges": 0, "prompts": {}, "sessions": {"b"}, "ins": ur.new_ins(),
                                  "models": {"claude-opus-5": {"calls": 2, "input": 0, "cache_create": 0, "cache_read": 0, "output": 0, "thinking": 0}}}}}
    ur.merge(hist, fresh)
    assert hist["days"]["2026-09-01"]["P"]["sec"] == 100, "once the logs are pruned the older, fuller snapshot stays"


def test_calibration_per_plan_with_fable_and_windows():
    from datetime import datetime, timedelta, timezone
    cfg = dict(CFG)
    cfg["plan_history"] = [{"from": "2026-01-01", "plan": "pro"}, {"from": "2026-09-08", "plan": "max5"}]
    cfg["week_reset"] = "2026-09-17 20:00"        # windows: Thu 20:00 -> Thu 20:00
    cfg["boosts"] = [{"from": "2026-09-01", "to": "2026-09-13", "factor": 1.5}]
    cfg["observations"] = [{"at": "2026-09-12 06:00", "pct": 20, "fable_pct": 50}]
    opus = {"input": 0, "cache_create": 0, "cache_read": 0, "output": 1_000_000, "thinking": 0}   # 25 units
    fable = {"input": 0, "cache_create": 0, "cache_read": 0, "output": 1_000_000, "thinking": 0}  # 50 units
    hours = [0] * 24; hours[10] = 3600; hours[22] = 3600                                          # activity split evenly over 10:00 and 22:00
    day = lambda models: {"P": {"sec": 7200, "hours": hours, "msgs": 0, "sessions": [], "models": models}}
    hist = {"days": {"2026-09-10": day({"claude-opus-5": opus}),                     # half falls before 20:00 -> 12.5 units in the window
                     "2026-09-11": day({"claude-opus-5": opus, "claude-fable-5-1": fable})}}  # 75 units, 50 of them Fable
    assert ur.window_start(ur.parse_local("2026-09-12 06:00", cfg), cfg) == datetime(2026, 9, 10, 20, 0, tzinfo=timezone(timedelta(hours=3)))
    used = ur.units_between(hist, ur.parse_local("2026-09-10 20:00", cfg), ur.parse_local("2026-09-12 06:00", cfg), cfg)
    assert abs(used - 87.5) < 1e-6, used
    b = ur.calibrate(hist, cfg)
    assert not b["max5"]["estimated"] and b["pro"]["estimated"]
    assert abs(b["max5"]["all"] - 87.5 / 0.2 / 1.5) < 1e-6, b["max5"]        # the +50% promo is divided out
    assert abs(b["max5"]["fable"] - 50 / 0.5 / 1.5) < 1e-6, b["max5"]
    weeks, _ = ur.build_weeks(hist, cfg, ur.parse_local("2026-09-12 06:00", cfg))
    cur = weeks[-1]
    assert cur["plan"] == "max5" and cur["partial"] and abs(cur["pct"] - 20) < 1e-6 and abs(cur["fable_pct"] - 50) < 1e-6, cur


def test_parse_usage_from_endpoint_payload():
    cfg = dict(CFG)
    payload = {"limits": [                                             # the shape api/oauth/usage returned on 2026-09-14
        {"kind": "session", "group": "session", "percent": 49, "resets_at": "2026-09-14T15:30:00.891907+00:00", "scope": None},
        {"kind": "weekly_all", "group": "weekly", "percent": 48, "resets_at": "2026-09-17T17:00:00.891939+00:00", "scope": None},
        {"kind": "weekly_scoped", "group": "weekly", "percent": 49, "resets_at": "2026-09-17T16:59:59.892328+00:00",
         "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None}}]}
    obs, reset = ur.parse_usage(payload, cfg)
    assert obs == {"pct": 48, "fable_pct": 49, "five_pct": 49, "five_reset": "2026-09-14 18:30"} and reset == "2026-09-17 20:00", (obs, reset)   # UTC -> +3
    # reset times wobble around the minute from one fetch to the next: a second short of it still lands on the minute
    wobble = {"limits": [
        {"kind": "session", "group": "session", "percent": 49, "resets_at": "2026-09-14T15:29:59.991907+00:00", "scope": None},
        {"kind": "weekly_all", "group": "weekly", "percent": 48, "resets_at": "2026-09-17T16:59:59.892328+00:00", "scope": None}]}
    assert ur.parse_usage(wobble, cfg) == ({"pct": 48, "five_pct": 49, "five_reset": "2026-09-14 18:30"}, "2026-09-17 20:00")
    assert ur.parse_usage({"limits": []}, cfg) == (None, None)
    # the cloud session credit sits under a codename; it is the entry that carries a dollar limit
    credit = {"five_hour": {"utilization": 20.0, "limit_dollars": None, "used_dollars": None},
              "iguana_necktie": {"utilization": 0.55, "resets_at": "2026-11-05T07:59:00+00:00",
                                 "limit_dollars": 250, "used_dollars": 1.378266, "remaining_dollars": 248.621734}}
    assert ur.parse_credit(credit, cfg) == {"limit": 250, "used": 1.38, "expires": "2026-11-05 10:59"}
    assert ur.parse_credit(payload, cfg) is None
    # a rerun within the hour replaces the last reading; later on it appends
    cfg["observations"] = [{"at": "2026-09-14 16:00", "pct": 48}]
    ur.record_observation(cfg, {"at": "2026-09-14 16:40", "pct": 49}, ur.parse_local("2026-09-14 16:40", cfg))
    assert [o["pct"] for o in cfg["observations"]] == [49]
    ur.record_observation(cfg, {"at": "2026-09-14 18:00", "pct": 51}, ur.parse_local("2026-09-14 18:00", cfg))
    assert [o["pct"] for o in cfg["observations"]] == [49, 51]
    # a new 5-hour window within the hour is news, not a rerun: the reading of the window that closed stays
    cfg["observations"] = [{"at": "2026-09-14 16:00", "pct": 48, "five_pct": 79, "five_reset": "2026-09-14 16:10"}]
    ur.record_observation(cfg, {"at": "2026-09-14 16:20", "pct": 48, "five_pct": 2, "five_reset": "2026-09-14 21:10"}, ur.parse_local("2026-09-14 16:20", cfg))
    assert [o["five_pct"] for o in cfg["observations"]] == [79, 2]


def test_calibration_pools_observations_by_size():
    cfg = dict(CFG)
    cfg["plan_history"] = [{"from": "2026-01-01", "plan": "max5"}]
    cfg["week_reset"] = "2026-09-17 20:00"
    cfg["boosts"] = []
    opus = {"input": 0, "cache_create": 0, "cache_read": 0, "output": 1_000_000, "thinking": 0}   # 25 units a day
    hours = [0] * 24; hours[10] = 3600
    day = lambda: {"P": {"sec": 3600, "hours": hours, "msgs": 0, "sessions": [], "models": {"claude-opus-5": opus}}}
    hist = {"days": {f"2026-09-{d}": day() for d in ("11", "12", "13")}}                        # window opens Thu 10.09 20:00
    # an early reading of 1 % (rounded; really 25/1000 = 2.5 %) and a late one of 8 % (75/1000 = 7.5 %) at a budget of 1000
    cfg["observations"] = [{"at": "2026-09-11 12:00", "pct": 1}, {"at": "2026-09-13 12:00", "pct": 8}]
    b = ur.calibrate(hist, cfg)["max5"]["all"]
    assert abs(b - (25 + 75) / (0.01 + 0.08)) < 1e-6, b        # ~1111: the pooled ratio, not the mean of 2500 and 937
    assert 1000 < b < 1200


def test_boost_change_applies_mid_week():
    """A limit change lands at once, not at the next reset: each reading sees the factor of its own moment,
    and the window is drawn with the factor in effect at its end (now, for the current week)."""
    cfg = dict(CFG)
    cfg["plan_history"] = [{"from": "2026-01-01", "plan": "max5"}]
    cfg["week_reset"] = "2026-09-17 20:00"
    cfg["boosts"] = [{"from": "2026-09-01", "to": "2026-09-13", "factor": 1.5},      # 1000 -> 1500 ...
                     {"from": "2026-09-14", "to": "2099-12-31", "factor": 1.25}]     # ... then 1250 from the 14th
    opus = {"input": 0, "cache_create": 0, "cache_read": 0, "output": 1_000_000, "thinking": 0}   # 25 units a day
    hours = [0] * 24; hours[10] = 3600
    day = lambda: {"P": {"sec": 3600, "hours": hours, "msgs": 0, "sessions": [], "models": {"claude-opus-5": opus}}}
    hist = {"days": {f"2026-09-{d}": day() for d in ("11", "12", "13", "14")}}
    # 50 units against 1500 on the 12th, 100 units against 1250 on the 14th: both point at a base of 1000
    cfg["observations"] = [{"at": "2026-09-12 12:00", "pct": 100 * 50 / 1500}, {"at": "2026-09-14 12:00", "pct": 8}]
    assert abs(ur.calibrate(hist, cfg)["max5"]["all"] - 1000) < 1e-6
    weeks, _ = ur.build_weeks(hist, cfg, ur.parse_local("2026-09-14 12:00", cfg))
    assert weeks[-1]["boost"] == 1.25 and abs(weeks[-1]["pct"] - 8) < 1e-6, weeks[-1]   # what /usage shows now


def test_week_with_its_own_reading_follows_it():
    """A limit change nobody put into boosts (a promo, a new model) must not drag a week away from its own
    /usage reading: such a week takes its budget from its latest reading, the pooled budget covers the rest."""
    cfg = dict(CFG)
    cfg["plan_history"] = [{"from": "2026-01-01", "plan": "max5"}]
    cfg["week_reset"] = "2026-09-17 20:00"
    cfg["boosts"] = []
    opus = {"input": 0, "cache_create": 0, "cache_read": 0, "output": 1_000_000, "thinking": 0}   # 25 units a day
    hours = [0] * 24; hours[10] = 3600
    day = lambda: {"P": {"sec": 3600, "hours": hours, "msgs": 0, "sessions": [], "models": {"claude-opus-5": opus}}}
    hist = {"days": {f"2026-09-{d}": day() for d in ("11", "12", "13", "18", "19", "20")}}
    # last week 75 units = 7.5 % of 1000; this week the limit doubled unannounced: 50 units = 2.5 % of 2000
    cfg["observations"] = [{"at": "2026-09-13 12:00", "pct": 7.5}, {"at": "2026-09-19 12:00", "pct": 2.5}]
    weeks, _ = ur.build_weeks(hist, cfg, ur.parse_local("2026-09-20 12:00", cfg))
    last, cur = weeks[-2], weeks[-1]
    assert abs(last["budget"] - 1000) < 1e-6 and abs(cur["budget"] - 2000) < 1e-6, (last, cur)
    assert cur["pct"] == round(75 / 2000 * 100, 1), cur                                       # 2.5 % at the reading + one more day


def test_fable_load_is_fitted_to_the_readings():
    """The weights are API prices, and the weekly limit prices Fable steeper than they do: per unit Fable loads it
    k times as hard as the other models. k comes from the readings, and a week counts in load units, so a week that
    went from Fable to Opus after its last reading does not carry the Fable-heavy rate into its Opus-only days."""
    cfg = dict(CFG)
    cfg["plan_history"] = [{"from": "2026-01-01", "plan": "max5"}]
    cfg["week_reset"] = "2026-09-17 20:00"
    cfg["boosts"] = []
    opus = {"input": 0, "cache_create": 0, "cache_read": 0, "output": 1_000_000, "thinking": 0}   # 25 units
    fable = {"input": 0, "cache_create": 0, "cache_read": 0, "output": 1_000_000, "thinking": 0}  # 50 units, a load of 100 at k = 2
    hours = [0] * 24; hours[10] = 3600
    day = lambda models: {"P": {"sec": 3600, "hours": hours, "msgs": 0, "sessions": [], "models": models}}
    mixed = {"claude-opus-5": opus, "claude-fable-5-1": fable}                                    # 75 units, a load of 125
    hist = {"days": {**{f"2026-09-{d}": day({"claude-opus-5": opus}) for d in ("04", "05", "06", "11", "12", "13", "21", "22")},
                     "2026-09-18": day(mixed), "2026-09-19": day(mixed)}}
    # a limit of 1000 load units: two Opus weeks read 2.5, 5 and 7.5 % each, the mixed one 12.5 and 25 %
    cfg["observations"] = [{"at": f"2026-09-{d} 12:00", "pct": p} for d, p in (("04", 2.5), ("05", 5), ("06", 7.5),
                           ("11", 2.5), ("12", 5), ("13", 7.5), ("18", 12.5), ("19", 25))]
    b = ur.calibrate(hist, cfg)["max5"]
    assert b["fable_load"] == 2 and abs(b["all"] - 1000) < 1e-6, b
    weeks, _ = ur.build_weeks(hist, cfg, ur.parse_local("2026-09-25 12:00", cfg))
    opus_week, mixed_week = weeks[-3], weeks[-2]
    assert opus_week["pct"] == 7.5 and opus_week["budget"] == 1000, opus_week
    # 250 load units at 25 %, then 50 of Opus: 30 %, not the 200 / 600 = 33.3 % of the week's Fable-heavy start
    assert mixed_week["pct"] == 30 and mixed_week["units"] == 200, mixed_week
    assert abs(mixed_week["budget"] - 200 / 0.3) < 0.01, mixed_week                             # in units at the week's mix: units / budget = pct
    # the paid month (the 1st to the 30th) counts in load units too: 75 + 75 + 300 of them against three full weeks and
    # the running one's 148 h in September at 1000, not the units against budgets taken at each week's own mix
    sep = ur.build_billing_months(hist, weeks, cfg, ur.parse_local("2026-09-25 12:00", cfg))[0]
    assert sep["pct"] == round(100 * 450 / (3000 + 1000 * 148 / 168), 1) and sep["budget_units"] == 350, sep
    # seven readings are too few to tell Fable's weight from noise: k stays at the API prices
    cfg["observations"] = cfg["observations"][1:]
    assert ur.calibrate(hist, cfg)["max5"]["fable_load"] == 1
    # readings that all carry the same Fable share cannot tell k apart either, whole-percent rounding or not
    same = {"days": {f"2026-09-{d}": day(mixed) for d in range(18, 26)}}                           # 75 units a day
    cfg["observations"] = [{"at": f"2026-09-{d} 12:00", "pct": p} for d, p in
                           zip(range(18, 26), (8, 15, 22, 30, 38, 45, 52, 8))]                        # 7.5 % a day, a new week on the 25th
    assert ur.calibrate(same, cfg)["max5"]["fable_load"] == 1


def test_billing_months_split_weeks_and_run_to_the_end():
    """A paid month starts on the day the current plan began. It takes each limit week's budget pro rata to the
    time the week spends in it, and the share counts that time only: days with no budget neither pad nor dilute
    it. The running month is measured against its whole length, the days ahead at this week's budget."""
    cfg = dict(CFG)
    cfg["plan_history"] = [{"from": "2026-01-01", "plan": "pro"}, {"from": "2026-09-08", "plan": "max5"}]
    cfg["week_reset"] = "2026-09-17 20:00"        # the window Thu 01.10 20:00 -> Thu 08.10 20:00 straddles two paid months
    cfg["boosts"] = []
    opus = {"input": 0, "cache_create": 0, "cache_read": 0, "output": 1_000_000, "thinking": 0}   # 25 units a day
    hours = [0] * 24; hours[10] = 3600
    day = lambda: {"P": {"sec": 3600, "hours": hours, "msgs": 0, "sessions": [], "models": {"claude-opus-5": opus}}}
    hist = {"days": {d: day() for d in ("2026-10-06", "2026-10-07", "2026-10-08", "2026-10-09")}}
    cfg["observations"] = [{"at": "2026-10-07 12:00", "pct": 5}]   # 50 units = 5 % -> a budget of 1000
    now = ur.parse_local("2026-10-09 12:00", cfg)
    weeks, _ = ur.build_weeks(hist, cfg, now)
    assert ur.billing_day(cfg) == 8
    sep, oct_ = ur.build_billing_months(hist, weeks, cfg, now)
    assert (sep["start"], sep["end"], oct_["start"], oct_["end"]) == ("2026-09-08", "2026-10-07", "2026-10-08", "2026-11-07")
    # 08.09-07.10 holds 148 h of the first week (01.10 20:00 -> 08.10 00:00); before it there is no week, so no budget
    assert sep["budget"] == round(1000 * 148 / 168, 1) and sep["pct"] == round(100 * 50 / (1000 * 148 / 168), 1), sep
    assert sep["covered_days"] == round(148 / 24, 1) and sep["days"] == 30 and not sep["partial"], sep
    # 08.10-07.11 is running: all 31 days at 1000 a week, of which 50 units are spent so far
    assert oct_["budget"] == round(1000 * 31 / 7, 1) and oct_["budget_units"] == 50, oct_
    assert oct_["pct"] == round(100 * 50 / (1000 * 31 / 7), 1) and oct_["partial"] and oct_["days"] == 31, oct_
    # a billing day past the end of a short month falls on its last day
    assert ur.billing_start(date(2026, 3, 1), 31) == date(2026, 2, 28)


def test_five_hour_window_in_units():
    """The 5-hour window is sized like the week: the units spent since it opened (its reset minus 5 h) over the
    share /usage shows, pooled over the readings of the current plan, promos divided out and the current one applied."""
    cfg = dict(CFG)
    cfg["plan_history"] = [{"from": "2026-01-01", "plan": "pro"}, {"from": "2026-09-08", "plan": "max5"}]
    cfg["boosts"] = [{"from": "2026-09-01", "to": "2026-09-13", "factor": 1.5}]
    opus = {"input": 0, "cache_create": 0, "cache_read": 0, "output": 1_000_000, "thinking": 0}   # 25 units a day
    hours = [0] * 24; hours[10] = 3600; hours[14] = 3600                                          # half at 10:00, half at 14:00
    day = lambda: {"P": {"sec": 7200, "hours": hours, "msgs": 0, "sessions": [], "models": {"claude-opus-5": opus}}}
    hist = {"days": {"2026-09-05": day(), "2026-09-12": day(), "2026-09-15": day()}}
    cfg["observations"] = [
        {"at": "2026-09-05 15:00", "pct": 5, "five_pct": 90, "five_reset": "2026-09-05 18:00"},    # Pro: not this plan
        {"at": "2026-09-12 15:00", "pct": 5, "five_pct": 30, "five_reset": "2026-09-12 16:00"},    # 11:00-15:00: 12.5 units, x1.5 promo
        {"at": "2026-09-15 15:00", "pct": 5, "five_pct": 10, "five_reset": "2026-09-15 19:00"},    # 14:00-15:00: 12.5 units
        {"at": "2026-09-15 20:00", "pct": 6}]                                                       # no 5-hour reading
    f = ur.calibrate_five(hist, cfg, ur.parse_local("2026-09-15 20:00", cfg))
    assert abs(f["budget"] - (12.5 + 12.5) / (0.30 * 1.5 + 0.10)) < 0.05, f   # ~45.5 units, today's factor is 1
    assert f["pct"] == 10 and f["reset"] == "2026-09-15 19:00" and f["at"] == "2026-09-15 15:00" and f["readings"] == 2, f
    cfg["observations"] = [{"at": "2026-09-15 15:00", "pct": 5}]
    assert ur.calibrate_five(hist, cfg, ur.parse_local("2026-09-15 20:00", cfg)) is None


def test_refresh_button_only_on_local_page():
    """The refresh link reaches this machine, so only dashboard.html carries it; the published artifact
    must not, and the command it runs points at this script and this data folder."""
    data = {"refresh_url": ur.REFRESH_URL, "today": "2026-09-20", "days": [], "commits": {}, "projects": {}, "weeks": [], "billing_months": []}
    old = ur.OUT_DIR
    with tempfile.TemporaryDirectory() as tmp:
        try:
            ur.set_out_dir(tmp)
            paths = ur.render(data)[0]
            local, shared = (open(p, encoding="utf8").read() for p in paths)
            cmd = ur.refresh_command()
        finally:
            ur.set_out_dir(old)
    assert '"refresh_url": "claude-usage://refresh"' in local
    assert '"refresh_url": null' in shared and "claude-usage://refresh\"" not in shared
    assert os.path.abspath(ur.__file__) in cmd and f'--out-dir "{tmp}"' in cmd, cmd


def say(ts, text, **extra):
    return dict({"type": "user", "timestamp": ts, "message": {"content": text}}, **extra)


def test_presence_merges_parallel_sessions_and_counts_your_time():
    """Two sessions over the same minutes: Claude busy counts them once; your time is the gaps between your own
    messages across both sessions, up to break_minutes."""
    with tempfile.TemporaryDirectory() as root:
        write_session(root, SLUG, "s1", [say("2026-09-01T12:00:00Z", "first request to the model"), asst("2026-09-01T12:05:00Z", "r1"),
                                         say("2026-09-01T12:10:00Z", "go"), asst("2026-09-01T12:10:30Z", "r2")])
        write_session(root, "c--Users-ann-code-acme-web", "s2",
                      [say("2026-09-01T12:02:00Z", "a parallel request elsewhere"), asst("2026-09-01T12:08:00Z", "r3")])
        pres = {}
        days = ur.scan(CFG, root, presence=pres)
    p = pres["2026-09-01"]
    assert p["busy"] == 630, f"12:00-12:10:30 once, not 630 + 360; got {p['busy']}"
    assert p["you"] == 600 and p["longest"] == 600 and p["night"] == 0, p
    v = days["2026-09-01"]["acme-api"]
    assert v["mine"] == 2 and v["nudges"] == 1, v
    assert v["prompts"] == {"first request to the model": 1}, v["prompts"]


def test_presence_skips_what_is_not_you_and_splits_at_midnight():
    with tempfile.TemporaryDirectory() as root:
        write_session(root, SLUG, "s1", [
            say("2026-09-01T20:50:00Z", "late request number one"),                       # 23:50 local
            say("2026-09-01T20:55:00Z", "[Request interrupted by user]"),
            say("2026-09-01T20:56:00Z", "<command-name>/clear</command-name>"),
            say("2026-09-01T20:57:00Z", "subagent prompt text here", isSidechain=True),
            say("2026-09-01T20:58:00Z", "scripted prompt from claude -p", entrypoint="sdk-cli"),
            say("2026-09-01T21:05:00Z", "  Late   REQUEST number one  "),                 # 00:05, 15 min on: one stretch
            say("2026-09-01T21:40:00Z", "after a long break"),                            # 35 min on: a break
        ])
        pres = {}
        days = ur.scan(CFG, root, presence=pres)
    assert pres["2026-09-01"] == {"you": 600, "busy": 600, "longest": 900, "night": 0}, pres["2026-09-01"]
    assert pres["2026-09-02"] == {"you": 300, "busy": 300, "longest": 0, "night": 300}, pres["2026-09-02"]
    a, b = days["2026-09-01"]["acme-api"], days["2026-09-02"]["acme-api"]
    assert (a["mine"], b["mine"]) == (1, 2), "interruptions, command tags, subagents and claude -p are not yours"
    assert a["prompts"] == b["prompts"] == {"late request number one": 1}, (a["prompts"], b["prompts"])
    assert a["nudges"] == b["nudges"] == 0


def test_messages_typed_in_vs_code_are_yours():
    """The VS Code extension puts the open file or the selection in front of what you typed, and a paste arrives
    wrapped in a tag: still your message, and the request key is your words."""
    with tempfile.TemporaryDirectory() as root:
        write_session(root, SLUG, "s1", [
            say("2026-09-01T09:00:00Z", [{"type": "text", "text": "<ide_opened_file>The user opened the file a.py in the IDE.</ide_opened_file>"},
                                         {"type": "text", "text": "fix the login bug please"}]),
            say("2026-09-01T09:05:00Z", "<ide_selection>The user selected lines 1-9</ide_selection>\nwhy is this slow"),
            say("2026-09-01T09:08:00Z", '<pasted_content id="1">a long stack trace here</pasted_content> what does this mean'),
        ])
        days = ur.scan(CFG, root)
    v = days["2026-09-01"]["acme-api"]
    assert v["mine"] == 3, v["mine"]
    assert v["prompts"] == {"fix the login bug please": 1, "a long stack trace here what does this mean": 1}, v["prompts"]


def test_a_compact_summary_and_a_pasted_path_are_not_a_repeated_request():
    """The summary Claude Code writes after a compaction is not yours; a path in front of a request is what it is
    about, so two different requests about one folder are two keys, and a cut key says so."""
    long_path = "C:\\Users\\ann\\code\\acme-api\\docs\\specs\\2026-09-01-billing-and-invoices\\notes.md"
    with tempfile.TemporaryDirectory() as root:
        write_session(root, SLUG, "s1", [
            say("2026-09-01T09:00:00Z", "This session is being continued from a previous conversation that ran out of context.",
                isCompactSummary=True, isVisibleInTranscriptOnly=True),
            say("2026-09-01T09:01:00Z", f"{long_path} summarise the open questions"),
            say("2026-09-01T09:02:00Z", f"{long_path} turn this into tasks"),
            say("2026-09-01T09:03:00Z", "see https://example.com/x " + "word " * 30),
        ])
        days = ur.scan(CFG, root)
    v = days["2026-09-01"]["acme-api"]
    assert v["mine"] == 3, v["mine"]
    assert v["prompts"] == {"summarise the open questions": 1, "turn this into tasks": 1,
                            "see " + ("word " * 16)[:76] + "…": 1}, v["prompts"]


def test_waiting_for_claude_is_your_time_but_not_overnight_runs():
    """A break is quiet after Claude's last move, not after your last message: 40 minutes of watching a run and
    answering 5 minutes after it ends is one stretch. A gap over an hour is never counted, however busy Claude was."""
    run = [asst(f"2026-09-01T07:{m:02d}:00Z", f"r{m}") for m in range(5, 45, 5)]          # Claude busy 10:05-10:40 local
    night = [asst(f"2026-09-01T{h:02d}:{m:02d}:00Z", f"n{h}{m}") for h in (9, 10) for m in range(0, 60, 5)]
    with tempfile.TemporaryDirectory() as root:
        write_session(root, SLUG, "s1", [say("2026-09-01T07:00:00Z", "start the long refactor run")] + run +
                      [say("2026-09-01T07:45:00Z", "looks good, now the tests"),             # 5 min after the run: one stretch
                       say("2026-09-01T09:00:00Z", "kick off the overnight batch")] + night +
                      [say("2026-09-01T11:00:00Z", "morning, what did it do")])              # 2 h on, Claude busy all along
        pres = {}
        ur.scan(CFG, root, presence=pres)
    p = pres["2026-09-01"]
    assert p["you"] == 2700 and p["longest"] == 2700, p


def test_bookkeeping_before_your_message_is_not_claude_moving():
    """Claude Code logs a queue operation, an attachment and a file snapshot a moment before each of your messages:
    none of them is Claude at work, so 30 minutes of quiet after its reply stay a break."""
    with tempfile.TemporaryDirectory() as root:
        write_session(root, SLUG, "s1", [
            say("2026-09-01T07:00:00Z", "first request of the morning"), asst("2026-09-01T07:05:00Z", "r1"),
            say("2026-09-01T07:06:00Z", [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]),   # a tool ran: Claude
            {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-09-01T07:35:59Z"},
            {"type": "attachment", "timestamp": "2026-09-01T07:35:59Z"},
            {"type": "file-history-snapshot", "timestamp": "2026-09-01T07:35:59Z"},
            say("2026-09-01T07:36:00Z", "back after a break"),                                         # 30 min after the tool
        ])
        pres = {}
        ur.scan(CFG, root, presence=pres)
    p = pres["2026-09-01"]
    assert p["you"] == 0 and p["longest"] == 0, p


def test_scan_since_reads_only_recent_files_and_days():
    """The refresh button's quick build: a file untouched since the day before `since` is not read, and only days
    from `since` on come back, so history.json keeps the older ones; a session with a skipped file is not a cold start."""
    with tempfile.TemporaryDirectory() as root:
        write_session(root, SLUG, "old", [say("2026-09-03T09:00:00Z", "a record the skipped file holds"), asst("2026-09-03T09:01:00Z", "o1")])
        write_session(root, SLUG, "s1", [asst("2026-09-01T09:00:00Z", "a1")])
        write_session(root, SLUG, "new", [asst("2026-09-02T09:00:00Z", "n1"), asst("2026-09-03T09:00:00Z", "n2"), asst("2026-09-03T09:02:00Z", "n3")])
        write_session(root, SLUG + "/s1", "s1", [asst("2026-09-03T10:00:00Z", "a2")])     # s1/s1.jsonl: s1's subagent
        stale = datetime(2026, 9, 1, 12, tzinfo=timezone.utc).timestamp()
        for sid in ("old", "s1"):
            os.utime(os.path.join(root, SLUG, sid + ".jsonl"), (stale, stale))
        seen = []
        pres = {}
        days = ur.scan(CFG, root, presence=pres, since=date(2026, 9, 3), report=seen.append)
    assert sorted(days) == ["2026-09-03"] and sorted(pres) == ["2026-09-03"], (sorted(days), sorted(pres))
    v = days["2026-09-03"]["acme-api"]
    assert v["models"]["claude-opus-5"]["calls"] == 3 and v["mine"] == 0, "n2, n3 and a2; the stale file is not read"
    assert v["ins"]["sessions"] == 0, "new started on 09-02 and s1 has a skipped file: neither is a cold start on 09-03"
    assert seen and seen[-1] == 1.0 and seen == sorted(seen), seen


def test_progress_is_a_script_the_page_can_load():
    old = ur.OUT_DIR
    with tempfile.TemporaryDirectory() as tmp:
        try:
            ur.set_out_dir(tmp)
            ur.progress(1234, "scan", 41.6)
            body = open(os.path.join(tmp, "progress.js"), encoding="utf8").read()
        finally:
            ur.set_out_dir(old)
    assert body.startswith("window.PROGRESS=") and body.rstrip().endswith(";"), body
    assert json.loads(body.strip()[len("window.PROGRESS="):-1]) == {"run": 1234, "stage": "scan", "pct": 42}, body


def test_merge_keeps_fuller_presence():
    h = ur.merge({"days": {}}, {}, {"2026-09-01": {"you": 100.4, "busy": 500, "longest": 100, "night": 0}})
    h = ur.merge(h, {}, {"2026-09-01": {"you": 50, "busy": 200, "longest": 50, "night": 0}})
    assert h["presence"]["2026-09-01"] == {"you": 100, "busy": 500, "longest": 100, "night": 0}, h["presence"]
    assert "presence" not in ur.merge({"days": {}}, {}), "no presence passed, none written"


def test_prompt_text_stays_on_the_local_page():
    """Your words go to dashboard.html only; the artifact and the design sample get a hash per request, so the
    repeat counts still add up."""
    text = "deploy the staging build please"
    data = {"refresh_url": None, "today": "2026-09-20", "commits": {}, "projects": {"acme-api": "core"}, "weeks": [],
            "billing_months": [], "presence": {},
            "days": [{"d": "2026-09-20", "p": {"acme-api": {"sec": 1, "prompts": {text: 4}}}}]}
    old = ur.OUT_DIR
    with tempfile.TemporaryDirectory() as tmp:
        try:
            ur.set_out_dir(tmp)
            local, shared = (open(p, encoding="utf8").read() for p in ur.render(data)[0])
            design = open(os.path.join(tmp, "dashboard.design.html"), encoding="utf8").read()
        finally:
            ur.set_out_dir(old)
    key = "#" + hashlib.sha1(text.encode("utf8")).hexdigest()[:8]
    assert text in local
    for page in (shared, design):
        assert text not in page and f'"{key}": 4' in page


def test_prompt_text_cannot_break_out_of_the_script_block():
    """A request goes into JSON inside a <script>; a raw `<!--` plus `<script` would put the HTML parser into its double-escaped
    state, the template's `</script>` would stop closing the block and the page's JS would die."""
    text = "why does <!-- <script src=x> break the page"
    data = {"refresh_url": None, "today": "2026-09-20", "commits": {}, "projects": {"acme-api": "core"}, "weeks": [],
            "billing_months": [], "presence": {},
            "days": [{"d": "2026-09-20", "p": {"acme-api": {"sec": 1, "prompts": {text: 1}}}}]}
    old = ur.OUT_DIR
    with tempfile.TemporaryDirectory() as tmp:
        try:
            ur.set_out_dir(tmp)
            local = open(ur.render(data)[0][0], encoding="utf8").read()
        finally:
            ur.set_out_dir(old)
    assert "\\u003c!-- \\u003cscript src=x>" in local
    assert "<!-- <script" not in local and "<script src=x>" not in local


def test_break_check_reminds_after_a_long_stretch():
    """Prompts every 10 min: a reminder at 90 min, again no sooner than 30 min later; a 20-min pause starts afresh;
    a broken state file is not an error."""
    cfg = dict(CFG, break_minutes=15, remind_after_minutes=90)
    old = ur.OUT_DIR
    with tempfile.TemporaryDirectory() as tmp:
        try:
            ur.set_out_dir(tmp)
            seen = {hm: ur.break_check(cfg, ur.parse_local("2026-09-01 " + hm, cfg)) for hm in
                    ["09:00", "09:10", "09:20", "09:30", "09:40", "09:50", "10:00", "10:10", "10:20", "10:30", "10:40", "10:50", "11:00", "11:20"]}
            with open(os.path.join(tmp, "break.json"), "w") as f:
                f.write("{")
            broken = ur.break_check(cfg, ur.parse_local("2026-09-01 12:00", cfg))
        finally:
            ur.set_out_dir(old)
    assert [hm for hm, m in seen.items() if m] == ["10:30", "11:00"], seen
    assert "1 h 30 min" in seen["10:30"] and "2 h 00 min" in seen["11:00"], seen
    assert broken is None


def test_break_check_flag_prints_a_hook_message():
    old = ur.OUT_DIR
    buf = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp:
        try:
            ur.set_out_dir(tmp)
            t = datetime.now(timezone.utc)
            ur.save_json(os.path.join(tmp, "break.json"), {"start": (t - timedelta(hours=2)).isoformat(), "last": (t - timedelta(minutes=5)).isoformat()})
            with contextlib.redirect_stdout(buf):
                ur.main(["--break-check", "--out-dir", tmp])
        finally:
            ur.set_out_dir(old)
    out = json.loads(buf.getvalue())
    assert "without a break" in out["systemMessage"], out


def test_break_check_never_raises():
    old = ur.OUT_DIR
    with tempfile.TemporaryDirectory() as tmp:
        try:
            ur.set_out_dir(tmp)
            ur.save_json(os.path.join(tmp, "break.json"), {"start": "2026-09-01T10:00", "last": "2026-09-01T10:00"})
            ur.main(["--break-check", "--out-dir", tmp])
            with open(os.path.join(tmp, "break.json")) as f:
                assert datetime.fromisoformat(json.load(f)["last"]).tzinfo is not None, "the state file starts afresh"
        finally:
            ur.set_out_dir(old)


# ---------- the GLM dashboard: Claude Code on the z.ai GLM Coding Plan ----------

def glm_call(ts, req, model="glm-5.4", cache=100_000, out=1000):
    return {"type": "assistant", "timestamp": ts, "requestId": req,
            "message": {"model": model, "usage": {"input_tokens": 1, "cache_read_input_tokens": cache, "output_tokens": out}}}


def glm_settings(**over):
    cfg = ur.glm_config({**CFG, "glm": {**ur.DEFAULT_CONFIG["glm"], **over}})
    cfg["git_roots"] = []
    return cfg


def test_glm_scan_counts_glm_sessions_only_and_charges_by_the_hour():
    """Only the calls by the dashboard's models are counted, and only their sessions' time; off-peak a call is
    charged half, and what it was charged goes on record with its tokens."""
    peak, off, sat = "2026-11-25T07:00:00Z", "2026-11-25T20:00:00Z", "2026-11-28T07:00:00Z"   # Wed 15:00, Wed 23:00 and Sat 15:00 in Singapore
    with tempfile.TemporaryDirectory() as root:
        write_session(root, SLUG, "g1", [user("2026-11-25T06:59:00Z"), glm_call(peak, "r1"), glm_call(off, "r2"), glm_call(sat, "r3")])
        write_session(root, SLUG, "c1", [user("2026-09-01T12:00:00Z"), asst("2026-09-01T12:00:05Z", "r9")])
        write_session(root, SLUG, "m1", [user("2026-11-25T21:00:00Z"), asst("2026-11-25T21:00:05Z", "r8", model="<synthetic>"),
                                         glm_call("2026-11-25T21:00:10Z", "r7", model="glm-5.3-flash", cache=10_000)])
        cfg = glm_settings()
        pres = {}
        days = ur.scan(cfg, root, presence=pres, keep=ur.model_filter(cfg))
        plain = ur.scan(CFG, root)
    full = 100_000 * 110 / 1e6 + 1000 * 1600 / 1e6 + 1 * 460 / 1e6      # 12.6 credits at the standard rate
    assert sorted(days) == ["2026-11-25", "2026-11-26", "2026-11-28"] and sorted(pres) == ["2026-11-25", "2026-11-26"], "a session without a GLM call leaves neither days nor time"
    g = days["2026-11-25"]["acme-api"]
    assert list(g["models"]) == ["glm-5.4"] and g["models"]["glm-5.4"]["calls"] == 2 and g["msgs"] == 1, g["models"]
    assert abs(g["models"]["glm-5.4"]["units"] - 1.5 * full) < 1e-9 and abs(g["ins"]["units"] - 1.5 * full) < 1e-9, g["ins"]["units"]
    assert abs(ur.units_of(g["models"], cfg) - 1.5 * full) < 1e-9, "what was charged is on record, not priced again"
    assert abs(days["2026-11-28"]["acme-api"]["models"]["glm-5.4"]["units"] - 0.5 * full) < 1e-9, "the weekend is off-peak all day"
    m = days["2026-11-26"]["acme-api"]
    assert list(m["models"]) == ["glm-5.3-flash"] and m["models"]["glm-5.3-flash"]["calls"] == 1 and m["msgs"] == 1, "a call by another model in the same session is left out"
    assert "units" not in plain["2026-11-25"]["acme-api"]["models"]["glm-5.4"], "without an hourly price the units are not put on record"
    hist = ur.merge({"days": {}}, days)
    assert hist["days"]["2026-11-25"]["acme-api"]["models"]["glm-5.4"]["units"] == round(1.5 * full, 3)
    for mdl in ur.DEFAULT_CONFIG["glm"]["model_labels"]:
        assert ur.weights_for(mdl, cfg) is cfg["token_weights"][mdl], mdl + " is weighted by its own row"
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.example.json"), encoding="utf8") as f:
        example = json.load(f)
    assert example["glm"] == ur.DEFAULT_CONFIG["glm"] and example["dashboard"] == "claude", "config.example.json drifted from DEFAULT_CONFIG"


def test_glm_plans_are_published_and_the_week_follows_zai():
    """The plan's credits are the budget, readings or not; a reading from z.ai's own counter sets the week's spend,
    whoever spent it, and the share the logs explain stays beside it."""
    cfg = glm_settings(week_reset="2026-12-03 16:37", plan_history=[{"from": "2026-11-24", "plan": "pro"}])   # Wed 16:37 -> Wed 16:37
    tok = {"calls": 1, "input": 0, "cache_create": 0, "cache_read": 0, "output": 0, "thinking": 0, "units": 700.0}
    day = {"P": {"sec": 0, "hours": [3600 if h == 10 else 0 for h in range(24)], "msgs": 0, "sessions": [], "models": {"glm-5.4": tok}}}
    hist = {"days": {"2026-11-25": day, "2026-11-27": day}}
    now = ur.parse_local("2026-11-27 21:40", cfg)
    b = ur.calibrate(hist, cfg)
    assert b["pro"]["all"] == 60000 and not b["pro"]["estimated"] and b["lite"]["all"] == 10000 and b["max"]["estimated"] is False, b
    weeks, _ = ur.build_weeks(hist, cfg, now)
    assert [w["start"] for w in weeks] == ["2026-11-19", "2026-11-26"] and weeks[-1]["partial"], weeks
    assert weeks[0]["units"] == 700 and weeks[0]["pct"] == 1.2 and "logged" not in weeks[0], "no reading: the logs alone against the plan"
    assert ur.calibrate_five(hist, cfg, now) is None, "no reading of the 5-hour window yet"
    month = ur.build_billing_months(hist, weeks, cfg, now)[0]
    assert month["units"] == 1400 and month["pct"] == 0.5, month
    cfg["observations"] = [{"at": "2026-11-27 21:40", "pct": 25.7, "used": 15436, "budget": 60000, "five_pct": 16.4,
                            "five_reset": "2026-11-28 01:52", "level": "pro"}]
    weeks, _ = ur.build_weeks(hist, cfg, now)
    cur, first = weeks[-1], weeks[0]
    assert cur["units"] == 15436 and cur["budget"] == 60000 and cur["pct"] == 25.7 and cur["logged"] == 700, cur
    assert cur["fable_pct"] is None and cur["estimated"] is False and cur["boost"] == 1
    assert first["units"] == 700 and first["pct"] == 1.2, "a week on the logs alone is not dropped beside z.ai's counter"
    f = ur.calibrate_five(hist, cfg, now)
    assert f["budget"] == 12000 and f["pct"] == 16.4 and f["reset"] == "2026-11-28 01:52", f
    month = ur.build_billing_months(hist, weeks, cfg, now)[0]
    assert month["units"] == 16136.0 and month["budget_units"] == 16136.0 and month["pct"] == 6.3, "the month takes z.ai's share of the week over the logs"
    line = ur.quota_line({"weeks": weeks, "limits": {"five_hour": f}})
    assert "15,436 of 60,000" not in line and "15436 of 60000 credits this week (the logs explain 700)" in line and "16.4 %" in line, line


def test_parse_quota_from_zai_answer():
    """The shape /api/monitor/usage/quota/limit returned on 2026-11-27: of two credit limits the smaller one is the 5-hour window."""
    cfg = dict(CFG)
    now = ur.parse_local("2026-11-27 21:40", cfg)
    five = {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "usage": 12000, "currentValue": 1966, "remaining": 10033, "percentage": 16, "nextResetTime": 1795819913740}
    week = {"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "usage": 60000, "currentValue": 15436, "remaining": 44563, "percentage": 25, "nextResetTime": 1796305024983}
    obs, reset = ur.parse_quota({"code": 200, "data": {"level": "pro", "limits": [five, week]}}, cfg, now)
    assert obs == {"pct": 25.7, "used": 15436, "budget": 60000, "five_pct": 16.4, "five_reset": "2026-11-28 01:52", "five_budget": 12000, "level": "pro"}, obs
    assert reset == "2026-12-03 16:37"                                                      # epoch milliseconds -> +3
    assert ur.parse_quota({"data": {"limits": [week]}}, cfg, now) == ({"pct": 25.7, "used": 15436, "budget": 60000}, "2026-12-03 16:37")
    assert ur.parse_quota({"data": {"limits": [five]}}, cfg, now) == (None, None)             # one that resets within 5 hours is not the week's
    assert ur.parse_quota({"data": {"limits": []}}, cfg, now) == (None, None) and ur.parse_quota({}, cfg, now) == (None, None)


def test_fetch_quota_sends_the_key_only_to_its_own_host():
    """The plan's key goes to the host Claude Code is pointed at and nowhere else: on another provider nothing is sent."""
    import http.server
    import threading
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            body = json.dumps({"data": {"level": "pro", "limits": []}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    old, base = ur.SETTINGS_PATH, f"http://127.0.0.1:{srv.server_port}"
    no_proxy = {k: "" for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")}   # a proxy set in the shell would not pass localhost
    try:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, no_proxy):
            ur.SETTINGS_PATH = os.path.join(tmp, "settings.json")
            cfg = glm_settings(quota_url=base + "/api/monitor/usage/quota/limit")
            for env, why in (({"ANTHROPIC_BASE_URL": "https://api.anthropic.com", "ANTHROPIC_AUTH_TOKEN": "a-claude-key"}, "not theirs"),
                             ({"ANTHROPIC_BASE_URL": base + "/api/anthropic"}, "no ANTHROPIC_AUTH_TOKEN")):
                ur.save_json(ur.SETTINGS_PATH, {"env": env})
                try:
                    ur.fetch_quota(cfg)
                    raised = ""
                except RuntimeError as e:
                    raised = str(e)
                assert why in raised and "a-claude-key" not in raised, raised
            assert seen == [], "nothing was sent"
            ur.save_json(ur.SETTINGS_PATH, {"env": {"ANTHROPIC_BASE_URL": base + "/api/anthropic", "ANTHROPIC_AUTH_TOKEN": "a-plan-key"}})
            assert ur.fetch_quota(cfg)["data"]["level"] == "pro" and seen == [("/api/monitor/usage/quota/limit", "a-plan-key")], seen
    finally:
        ur.SETTINGS_PATH = old
        srv.shutdown()


def test_glm_page_is_the_same_template_in_other_words():
    """dashboard.glm.html beside dashboard.html: the words that name Claude, Fable and /usage give way to z.ai's, every
    rule still finds its place in the template, and the Claude page is not touched."""
    data = {"refresh_url": None, "today": "2026-11-27", "days": [], "commits": {}, "projects": {}, "weeks": [], "billing_months": []}
    old = ur.OUT_DIR
    with tempfile.TemporaryDirectory() as tmp:
        try:
            ur.set_out_dir(tmp)
            ru_paths, ru_missing = ur.render(data, "ru", ".glm", ur.skin_glm)
            ru_page, ru_shared = (open(p, encoding="utf8").read() for p in ru_paths)   # read at once: the next render writes the same names
            en_paths, en_missing = ur.render(data, "en", ".glm", ur.skin_glm)
            en_page = open(en_paths[0], encoding="utf8").read()
            plain, missing = ur.render(data, "en")
            files = sorted(os.listdir(tmp))
            claude = open(plain[0], encoding="utf8").read()
        finally:
            ur.set_out_dir(old)
    assert not ru_missing and not en_missing and not missing, (ru_missing, en_missing)
    assert files == ["dashboard.artifact.html", "dashboard.design.html", "dashboard.glm.artifact.html", "dashboard.glm.design.html",
                     "dashboard.glm.html", "dashboard.html", "data.glm.json", "data.json"], files
    assert ru_paths[0].endswith("dashboard.glm.html") and '"refresh_url": null' in ru_shared, "the page for an artifact carries no refresh link"
    assert "Счётчик GLM Coding Plan" in ru_page and "GLM Coding Plan usage" in en_page and "<h1>Claude Code usage</h1>" in claude
    for page in (ru_page, en_page):
        assert "#fable-fold,#fable-wrap{display:none}" in page and '<span><i class="k-dsh"></i>Fable</span>' not in page
        assert "z.ai GLM Coding Plan · ${DATA.limits.plan_now}" in page and "const last = DATA.limits.observations[nObs - 1] || {}" in page
        assert "cur.logged != null" in page and "charged(m, x)" in page
        # the page reads what is left of the limit and carries the switch back to what is spent
        assert "const REMAIN = true;" in page and 'id="swap"' in page and "localStorage.getItem('ccusage.remain')" in page
    assert ">Остаток</button>" in ru_page and ">Расход</button>" in ru_page and ">Left</button>" in en_page and ">Spent</button>" in en_page
    assert "const REMAIN = false;" in claude, "the Claude page reads what is spent and carries no switch"
    assert "Счётчик Claude Code" not in ru_page and "единицы нагрузки" not in ru_page and " ед." not in ru_page and "'спрашиваю остаток у z.ai'" in ru_page
    assert "load units" not in en_page and "'asking z.ai'" in en_page and "z.ai does not publish what an effort level costs." in en_page
    # a language without rules stays as it is; a rule whose text is gone from the template is reported, not skipped in silence
    assert ur.skin_glm("<title>Claude Code usage</title>", "de") == ("<title>Claude Code usage</title>", [])
    rules = {"xx": [("no such words", "x"), ("<p>a</p>", "<p>b</p>", "<p>c</p>"), ("<p>", None, "<div>")]}
    with mock.patch.object(ur, "GLM_SKIN", rules):
        assert ur.skin_glm("<title>t</title><p>a</p><p>b</p>", "xx") == ("<title>t</title><div>c</p>", ["glm wording: no such words"])


def test_a_plain_run_builds_the_dashboard_the_config_names():
    """With "dashboard": "glm" the scheduled command builds dashboard.glm.html and a history of its own, and leaves
    dashboard.html alone; what the run learns goes under config "glm", not over the Claude settings."""
    old, scan = ur.OUT_DIR, ur.scan
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as root:
        write_session(root, SLUG, "g1", [user("2026-11-25T20:00:00Z"), glm_call("2026-11-25T20:00:05Z", "r1")])
        ur.set_out_dir(tmp)
        ur.save_json(ur.CONFIG_PATH, {"dashboard": "glm", "glm": {"plan_history": [{"from": "2026-11-24", "plan": "pro"}]}})
        ur.scan = lambda cfg, projects_dir=None, **kw: scan(cfg, projects_dir=root, **kw)
        try:
            ur.main(["--no-fetch", "--reset", "2026-12-03 16:37"])
            files = sorted(os.listdir(tmp))
            with open(os.path.join(tmp, "config.json"), encoding="utf8") as f:
                cfg = json.load(f)
            ur.main(["--no-fetch", "--dashboard", "claude"])
            both = sorted(os.listdir(tmp))
        finally:
            ur.set_out_dir(old)
            ur.scan = scan
    assert "dashboard.glm.html" in files and "history.glm.json" in files and "dashboard.html" not in files, files
    assert "dashboard.html" in both and "history.json" in both, both
    assert cfg["dashboard"] == "glm" and cfg["glm"]["week_reset"] == "2026-12-03 16:37" and cfg["glm"]["plans"]["pro"]["week"] == 60000, cfg["glm"]
    assert cfg["glm"]["boosts"] == [] and cfg["glm"]["observations"] == [] and cfg["week_reset"] is None and cfg["boosts"] == [], "the Claude settings stay theirs"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
