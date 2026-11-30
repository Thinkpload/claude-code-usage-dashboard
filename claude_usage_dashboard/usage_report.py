#!/usr/bin/env python3
"""Claude Code usage report: active hours, tokens, project split, weekly limit usage.

Reads the session logs in ~/.claude/projects/**/*.jsonl, accumulates daily snapshots in
~/.claude/usage-report/history.json (so days Claude Code has already pruned survive) and
renders dashboard.html + dashboard.artifact.html.

    claude-usage-dashboard                 # rescan and build; the /usage reading is fetched with your login token
    claude-usage-dashboard --open          # ...and open it in a browser
    claude-usage-dashboard --no-fetch      # ...without touching the login token or the network
    claude-usage-dashboard --register-refresh   # Windows: let the refresh button on the dashboard rebuild it
    claude-usage-dashboard --observe 20 --fable 34          # /usage reading by hand: all-models week and Fable
    claude-usage-dashboard --observe 20 --fable 34 --reset "2026-09-17 20:00" --factor 1.5 --at "2026-09-12 05:50"
    claude-usage-dashboard --dashboard glm       # the dashboard for the z.ai GLM Coding Plan (dashboard.glm.html); config "dashboard" picks the usual one

From a checkout, with nothing installed: python -m claude_usage_dashboard
"""
import argparse
import bisect
import calendar
import copy
import fnmatch
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

HOME = os.path.expanduser("~")
PROJECTS_DIR = os.path.join(HOME, ".claude", "projects")
OUT_DIR = os.path.join(HOME, ".claude", "usage-report")
CONFIG_PATH = os.path.join(OUT_DIR, "config.json")
HISTORY_PATH = os.path.join(OUT_DIR, "history.json")
TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "template.html")
CREDENTIALS_PATH = os.path.join(HOME, ".claude", ".credentials.json")
SETTINGS_PATH = os.path.join(HOME, ".claude", "settings.json")   # where Claude Code keeps a third-party endpoint's key (env)
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"   # the endpoint behind Claude Code's own /usage panel
REFRESH_URL = "claude-usage://refresh"                     # the dashboard's refresh button; --register-refresh teaches Windows to open it
REFRESH_KEY = r"Software\Classes\claude-usage"

TOKEN_FIELDS = ("input", "cache_create", "cache_read", "output", "thinking")


def home_slug(home=None):
    """Claude Code names a project's log folder after its full path, with separators turned
    into dashes: C:\\Users\\ann\\code\\api -> c--Users-ann-code-api. Stripping the encoded home
    prefix turns that back into a readable project name."""
    return re.sub(r"[\\/:_]", "-", home if home is not None else HOME)


def set_out_dir(path):
    """Point the tool at a different data directory (config, history, rendered pages)."""
    global OUT_DIR, CONFIG_PATH, HISTORY_PATH
    OUT_DIR = os.path.abspath(os.path.expanduser(path))
    CONFIG_PATH = os.path.join(OUT_DIR, "config.json")
    HISTORY_PATH = os.path.join(OUT_DIR, "history.json")
    return OUT_DIR


DEFAULT_CONFIG = {
    "tz_offset_hours": 0,
    "idle_minutes": 10,
    # Your time: a pause between your own messages longer than this is a break; the --break-check hook
    # reminds you after remind_after_minutes without one.
    "break_minutes": 15,
    "remind_after_minutes": 90,
    # Weekdays that get the day-off norm in "Your time": "12-25" every year, "2026-12-24" just once.
    "holidays": [],
    # Dashboard language: "en" is the template itself, anything else needs i18n/<lang>.json.
    "lang": "en",
    "strip_prefixes": [home_slug() + "-", home_slug()],
    # Projects shown under another project's name, by pattern: {"acme-api--worktrees-*": "acme-api"} folds worktrees into their repo.
    "aliases": {},
    "groups": [
        {"id": "core", "label": "Main work", "match": []},
        {"id": "work", "label": "Work misc", "match": []},
        {"id": "personal", "label": "Personal", "match": ["*"]},
    ],
    "work_groups": ["core", "work"],
    "model_labels": {"claude-opus-5-5": "Opus 5.5", "claude-opus-5": "Opus 5", "claude-fable-5-1": "Fable 5.1", "claude-fable-5": "Fable 5",
                     "claude-sonnet-5-5": "Sonnet 5.5", "claude-sonnet-5": "Sonnet 5", "claude-haiku-5-5": "Haiku 5.5",
                     "claude-haiku-4-5": "Haiku 4.5", "claude-haiku-4-5-20251001": "Haiku 4.5", "claude-opus-4-8": "Opus 4.8",
                     "claude-opus-4-7": "Opus 4.7", "claude-opus-4-6": "Opus 4.6", "claude-sonnet-4-6": "Sonnet 4.6"},
    # Token weights for the limit's "load units": API prices per 1M tokens, used as weights only.
    # Every current model has its own row; the bare family rows only catch models not listed yet.
    # Haiku 5.5 is priced per request by prompt length; the weights take the up-to-100K tier.
    "token_weights": {
        "claude-fable-5-1": {"input": 10, "cache_create": 12.5, "cache_read": 0.25, "output": 50},
        "claude-fable-5": {"input": 10, "cache_create": 12.5, "cache_read": 1, "output": 50},
        "claude-fable": {"input": 10, "cache_create": 12.5, "cache_read": 0.25, "output": 50},
        "claude-opus-5-5": {"input": 4, "cache_create": 5, "cache_read": 0.2, "output": 20},
        "claude-opus-5": {"input": 5, "cache_create": 6.25, "cache_read": 0.5, "output": 25},
        "claude-opus-4-8": {"input": 5, "cache_create": 6.25, "cache_read": 0.5, "output": 25},
        "claude-opus-4-7": {"input": 5, "cache_create": 6.25, "cache_read": 0.5, "output": 25},
        "claude-opus-4-6": {"input": 5, "cache_create": 6.25, "cache_read": 0.5, "output": 25},
        "claude-opus": {"input": 5, "cache_create": 6.25, "cache_read": 0.5, "output": 25},
        "claude-sonnet-5-5": {"input": 2, "cache_create": 2.5, "cache_read": 0.1, "output": 10},
        "claude-sonnet-5": {"input": 2, "cache_create": 2.5, "cache_read": 0.2, "output": 10},
        "claude-sonnet-4-6": {"input": 3, "cache_create": 3.75, "cache_read": 0.3, "output": 15},
        "claude-sonnet": {"input": 3, "cache_create": 3.75, "cache_read": 0.3, "output": 15},
        "claude-haiku-5-5": {"input": 0.1, "cache_create": 0.125, "cache_read": 0.01, "output": 0.5},
        "claude-haiku-4-5": {"input": 1, "cache_create": 1.25, "cache_read": 0.1, "output": 5},
        "claude-haiku": {"input": 1, "cache_create": 1.25, "cache_read": 0.1, "output": 5},
        "default": {"input": 5, "cache_create": 6.25, "cache_read": 0.5, "output": 25},
    },
    "plans": {"pro": {"label": "Pro", "ratio": 1}, "max5": {"label": "Max 5x", "ratio": 5}, "max20": {"label": "Max 20x", "ratio": 20}},
    "plan_history": [{"from": "2026-01-01", "plan": "pro"}],
    # Factory guess for the Pro weekly budget in load units, replaced as soon as /usage readings
    # calibrate it. Derived from observed Pro weeks that ran into the ceiling; treat it as a
    # placeholder, not a published figure.
    "factory_weekly_units_pro": 350,
    # Weekly reset moment from /usage (local time); null = weeks start Monday 00:00.
    "week_reset": None,
    # /usage readings: {"at": "2026-09-12 05:50", "pct": 20, "fable_pct": 34, "budget_factor": 1.5}.
    # Budgets are calibrated per plan (a reading's plan is the one in force on its date).
    "observations": [],
    # Temporary boosts to the weekly budget: [{"from": "2026-09-01", "to": "2026-09-13", "factor": 1.5}]
    "boosts": [],
    "artifact_url": None,
    # Local git repos: where to look (.git no deeper than depth) and whose commits to count
    # (patterns passed to git --author).
    "git_roots": [{"path": "~/code", "depth": 2}],
    "git_authors": [],
    # Which dashboard a plain run builds: "claude", or "glm" for Claude Code on the z.ai GLM Coding Plan.
    "dashboard": "claude",
    # The GLM dashboard's own settings, under the common ones (time zone, groups, holidays, git): z.ai's published
    # rules, as of November 2026. It reads the same logs and lands beside the Claude page as dashboard.glm.html.
    "glm": {
        "models": ["glm*"],
        "model_labels": {"glm-5.4": "GLM-5.4", "glm-5.3-flash": "GLM-5.3-Flash", "glm-5.3": "GLM-5.3"},
        # The plan's credit multipliers x 100, so that one unit is one credit: a call's tokens x these / 1M. Writing
        # to the cache is free on the plan.
        "token_weights": {
            "glm-5.4": {"input": 460, "cache_create": 0, "cache_read": 110, "output": 1600},
            "glm-5.3-flash": {"input": 115, "cache_create": 0, "cache_read": 28, "output": 400},
            "glm-5.3": {"input": 690, "cache_create": 0, "cache_read": 170, "output": 2400},
            "default": {"input": 690, "cache_create": 0, "cache_read": 170, "output": 2400},
        },
        # What a plan holds: credits in one 5-hour window and in a week. Published, so no reading is needed to
        # know them; z.ai's reading says how much of them is gone, whoever spent it.
        "plans": {"lite": {"label": "Lite", "five": 2000, "week": 10000}, "pro": {"label": "Pro", "five": 12000, "week": 60000},
                  "max": {"label": "Max", "five": 28000, "week": 140000}},
        "plan_history": [{"from": "2026-01-01", "plan": "pro"}],
        "observations": [],
        "week_reset": None,
        "boosts": [],
        # Off-peak, a call is charged "off_peak" of its credits. Peak is Monday to Friday, 14:00-18:00 in Singapore.
        "peak": {"weekdays": [0, 1, 2, 3, 4], "from": 14, "to": 18, "tz_offset_hours": 8, "off_peak": 0.5},
        # z.ai's own counter of the plan, the call its usage plugin makes.
        "quota_url": "https://api.z.ai/api/monitor/usage/quota/limit",
        "artifact_url": None,
    },
}

# What the GLM dashboard takes from the common settings; everything else comes from its own section.
SHARED = ("tz_offset_hours", "idle_minutes", "break_minutes", "remind_after_minutes", "holidays", "lang", "strip_prefixes",
          "aliases", "groups", "work_groups", "git_roots", "git_authors")
MODEL_RE = re.compile(r'"model"\s*:\s*"([^"]*)"')


def tz(cfg):
    return timezone(timedelta(hours=cfg["tz_offset_hours"]))


def parse_ts(s, cfg):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(tz(cfg))


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf8") as f:
        return json.load(f)


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"   # temp file + rename: two runs at once (button + scheduler) used to interleave and corrupt the file
    with open(tmp, "w", encoding="utf8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def progress(run, stage, pct):
    """Where a build is, for the refresh button: progress.js beside the dashboard. A file:// page cannot fetch a
    file, but it can load a script, so the page re-reads this one while it waits. run = the build's start, in ms."""
    path = os.path.join(OUT_DIR, "progress.js")
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf8") as f:
            f.write("window.PROGRESS=" + json.dumps({"run": run, "stage": stage, "pct": round(pct)}) + ";\n")
        os.replace(tmp, path)
    except OSError:     # the browser is reading it right now: the next step writes again
        pass


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    user = load_json(CONFIG_PATH, {})
    cfg.update(user)
    # Models added to the code still reach a config.json that lists its own; the user's entry wins per key.
    for k in ("token_weights", "model_labels"):
        if isinstance(user.get(k), dict):
            cfg[k] = {**DEFAULT_CONFIG[k], **user[k]}
    mine = user.get("glm")
    if isinstance(mine, dict):   # the GLM section keeps the models and plans added to the code later, too
        cfg["glm"] = {**DEFAULT_CONFIG["glm"], **mine,
                      **{k: {**DEFAULT_CONFIG["glm"][k], **mine[k]} for k in ("token_weights", "model_labels", "plans") if isinstance(mine.get(k), dict)}}
    if not os.path.exists(CONFIG_PATH):
        save_json(CONFIG_PATH, cfg)
    return cfg


def glm_config(cfg):
    """The GLM dashboard's settings: its own section under the common ones, so none of the Claude plans, promos and
    readings leaks into it. What a run changes in it goes back with save_glm()."""
    return {**{k: cfg.get(k) for k in SHARED}, **copy.deepcopy(cfg["glm"])}


def save_glm(cfg, gcfg):
    """Keep what a GLM run changed (a reading, the week's reset, a plan z.ai reports) in config "glm"."""
    cfg["glm"] = {k: v for k, v in gcfg.items() if k not in SHARED or k in cfg["glm"]}
    return cfg


def model_filter(cfg):
    """keep(model) for a dashboard that counts only some models (config "models": ["glm*"]); None counts them all."""
    pats = cfg.get("models")
    return (lambda m: any(fnmatch.fnmatch(m, p) for p in pats)) if pats else None


def has_model(path, keep):
    """Does the session log hold a call by a model keep() lets through? Read raw: only the lines that name a model
    are looked at."""
    with open(path, encoding="utf8") as fh:
        return any(m and keep(m.group(1)) for line in fh if '"model"' in line for m in [MODEL_RE.search(line)])


def project_name(slug, cfg):
    name = slug
    for p in cfg["strip_prefixes"]:
        if name.lower().startswith(p.lower()):
            name = name[len(p):]
            break
    return name.lstrip("-") or "~"


def group_of(name, cfg):
    for g in cfg["groups"]:
        if any(fnmatch.fnmatch(name.lower(), m.lower()) for m in g["match"]):
            return g["id"]
    return cfg["groups"][-1]["id"]


def add_snap(a, b):
    """Two snapshots of a day added up: numbers and hour lists add, session lists join."""
    if isinstance(a, dict):
        return {k: add_snap(a[k], b[k]) if k in a and k in b else a.get(k, b.get(k)) for k in a | b}
    if isinstance(a, list):
        return sorted(set(a + b)) if any(isinstance(x, str) for x in a + b) else [x + y for x, y in zip(a, b)]
    return a + b


def fold_aliases(projects, cfg):
    """A day's projects with each one an alias matches added into the project the alias names."""
    out = {}
    for name, v in projects.items():
        name = next((to for pat, to in cfg["aliases"].items() if fnmatch.fnmatch(name.lower(), pat.lower())), name)
        out[name] = add_snap(out[name], v) if name in out else v
    return out


def new_ins():
    """Where the spend goes, in load units: context size, effort, subagents, skills, cold starts."""
    return {"units": 0.0, "ctx": {"lt50": 0.0, "50_100": 0.0, "100_150": 0.0, "150_250": 0.0, "250_400": 0.0, "gt400": 0.0},
            "effort": defaultdict(int), "effort_cells": {}, "side_units": 0.0, "cache_create_units": 0.0,
            "skills": defaultdict(float), "sessions": 0, "sessions_short": 0, "first_call_units": 0.0}


def new_project_day():
    return {"sec": 0.0, "hours": [0.0] * 24, "msgs": 0, "sessions": set(), "ins": new_ins(),
            "mine": 0, "nudges": 0, "prompts": defaultdict(int),
            "models": defaultdict(lambda: dict.fromkeys(("calls",) + TOKEN_FIELDS, 0))}


def text_size(content):
    """Rough token estimate for a tool result: characters / 4."""
    if isinstance(content, str):
        return len(content) // 4
    if isinstance(content, list):
        return sum(len(b.get("text", "")) // 4 for b in content if isinstance(b, dict))
    return 0


def prompt_text(content):
    """Text of a user message: the string itself, or its text blocks joined. What the IDE puts in front (the open
    file, the selection) is dropped and a paste is unwrapped, so what is left is what you typed."""
    if isinstance(content, list):
        content = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    text = content if isinstance(content, str) else ""
    text = re.sub(r"^(\s*<ide_[a-z_]+>.*?</ide_[a-z_]+>)+", "", text, flags=re.S)
    return re.sub(r"</?pasted_content[^>]*>", "", text)


def is_yours(r, text):
    """A message you typed: not a subagent's prompt, not a claude -p run, not a compaction summary, not an
    interruption or a command tag."""
    return bool(text) and not r.get("isSidechain") and r.get("entrypoint") != "sdk-cli" and not r.get("isCompactSummary") \
        and not text.startswith(("<", "[Request interrupted by user"))


def merge_intervals(pairs):
    """(start, end) pairs -> disjoint [start, end] runs, sorted; touching runs join."""
    out = []
    for a, b in sorted(pairs):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def split_by_day(a, b):
    """(start, end) -> (day, start, end) pieces cut at local midnight."""
    while a.date() < b.date():
        mid = datetime.combine(a.date() + timedelta(days=1), datetime.min.time(), tzinfo=a.tzinfo)
        yield a.date().isoformat(), a, mid
        a = mid
    yield a.date().isoformat(), a, b


def presence_days(busy, yours, cfg, acts=()):
    """Per day: you = gaps between your own messages, all sessions merged, unless the gap holds a break: more than
    break_minutes of quiet after Claude's last move (acts) before your next message, or over an hour in all, so an
    overnight run is not you; busy = any session running, parallel ones counted once; longest = your longest
    stretch without a break (to the day it started); night = your time at 00-06."""
    out = defaultdict(lambda: {"you": 0.0, "busy": 0.0, "longest": 0.0, "night": 0.0})
    for a, b in merge_intervals(busy):
        for d, x, y in split_by_day(a, b):
            out[d]["busy"] += (y - x).total_seconds()
    yours, acts = sorted(yours), sorted(acts)
    brk = cfg["break_minutes"] * 60

    def held(a, b):        # you were there from a to b: Claude kept you busy until a short pause before b
        i = bisect.bisect_left(acts, b) - 1
        last = acts[i] if i >= 0 and acts[i] > a else a
        return (b - a).total_seconds() <= 3600 and (b - last).total_seconds() <= brk

    for a, b in merge_intervals([(a, b) for a, b in zip(yours, yours[1:]) if held(a, b)]):
        start = out[a.date().isoformat()]
        start["longest"] = max(start["longest"], (b - a).total_seconds())
        for d, x, y in split_by_day(a, b):
            out[d]["you"] += (y - x).total_seconds()
            dawn = x.replace(hour=6, minute=0, second=0, microsecond=0)
            out[d]["night"] += max(0.0, (min(y, dawn) - x).total_seconds())
    return dict(out)


def scan(cfg, projects_dir=PROJECTS_DIR, presence=None, since=None, report=None, keep=None):
    """day -> project -> {sec, hours[24], msgs, sessions, models}. One API call = one requestId.
    A dict passed as presence is filled with presence_days() over every project.
    With since (a date) only days from it on come back, and a file untouched since the midnight before it is not
    read: its records are all older, and a gap or a stretch reaching into since starts no earlier than that midnight.
    report(share of bytes read) follows the progress.
    keep(model) -> bool leaves the other models' calls out, and a session log holding none of theirs is not read:
    its time is not theirs either. Where the price changes by the hour (config "peak") a call is charged then and
    there, and its units go on record with its tokens."""
    days = defaultdict(lambda: defaultdict(new_project_day))
    idle = timedelta(minutes=cfg["idle_minutes"])
    priced = bool(cfg.get("peak"))
    busy, yours, acts = [], [], []  # every session's active gaps; the moments of your own messages; of Claude's replies and tool results
    cutoff = datetime.combine(since - timedelta(days=1), datetime.min.time(), tzinfo=tz(cfg)).timestamp() if since else None
    todo = []                       # (project dir, [(file, size)]) still to read
    for pd in sorted(glob.glob(os.path.join(projects_dir, "*"))):
        if os.path.isdir(pd):
            todo.append((pd, [(f, st.st_size, cutoff is not None and st.st_mtime < cutoff)
                              for f in glob.glob(os.path.join(pd, "**", "*.jsonl"), recursive=True) for st in [os.stat(f)]]))
    total = sum(n for _, files in todo for _, n, skip in files if not skip) or 1
    done = 0
    for pd, files in todo:
        name = project_name(os.path.basename(pd), cfg)
        seen = set()
        stamps = defaultdict(list)  # session -> timestamps of every record (subagents included)
        sess = {}                   # session -> {calls, first_day, first_units}, for cold starts
        skipped = set()             # sessions with a file not read: where they started is unknown
        for f, size, skip in files:
            rel = os.path.relpath(f, pd).replace("\\", "/")
            sid = rel.split("/")[0].replace(".jsonl", "")
            if skip or (keep and not has_model(f, keep)):
                skipped.add(sid)
                continue
            pending = {}            # Skill tool-call id -> skill name
            loaded = {}             # skill -> size of its text in tokens (stays in context for the rest of the file)
            with open(f, encoding="utf8") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    t = r.get("timestamp")
                    if not t:
                        continue
                    dt = parse_ts(t, cfg)
                    stamps[sid].append(dt)
                    d = dt.date().isoformat()
                    typ = r.get("type")
                    if typ == "assistant":
                        acts.append(dt)
                    if typ == "user":
                        c = r.get("message", {}).get("content")
                        tool = isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c)
                        if tool:             # queue operations, attachments, snapshots logged before your message are not Claude
                            acts.append(dt)
                        if r.get("sourceToolUseID") in pending:  # the skill's text arrives as a separate meta record
                            loaded[pending.pop(r["sourceToolUseID"])] = text_size(c)
                        elif not r.get("isMeta") and not tool:
                            days[d][name]["msgs"] += 1
                            t = prompt_text(c).strip()
                            if is_yours(r, t):
                                yours.append(dt)
                                pdv = days[d][name]
                                pdv["mine"] += 1
                                if not t.startswith("/") and len(t) <= 15:
                                    pdv["nudges"] += 1
                                elif not t.startswith("/"):  # a path or a link is what the request is about, not the request
                                    k = re.sub(r"\s+", " ", re.sub(r"\S*[\\/]\S*", " ", t.lower())).strip()
                                    if len(k) >= 20:
                                        pdv["prompts"][k[:80] + "…" * (len(k) > 80)] += 1
                    elif typ == "assistant":
                        m = r.get("message", {})
                        for b in m.get("content") or []:
                            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Skill":
                                pending[b.get("id")] = (b.get("input") or {}).get("skill") or "?"
                        u = m.get("usage")
                        key = r.get("requestId") or m.get("id")
                        if not u or key in seen:
                            continue
                        seen.add(key)
                        model = m.get("model", "?")
                        if keep and not keep(model):
                            continue
                        mm = days[d][name]["models"][model]
                        tok = {"input": u.get("input_tokens") or 0, "cache_create": u.get("cache_creation_input_tokens") or 0,
                               "cache_read": u.get("cache_read_input_tokens") or 0, "output": u.get("output_tokens") or 0,
                               "thinking": (u.get("output_tokens_details") or {}).get("thinking_tokens") or 0}
                        mm["calls"] += 1
                        for k, v in tok.items():
                            mm[k] += v
                        # where the spend goes
                        w = weights_for(model, cfg, dt)
                        units = units_of({model: tok}, cfg, dt)
                        if priced:
                            mm["units"] = mm.get("units", 0.0) + units
                        ins = days[d][name]["ins"]
                        ins["units"] += units
                        ctx = tok["input"] + tok["cache_read"] + tok["cache_create"]
                        cb = "lt50" if ctx < 50e3 else "50_100" if ctx < 100e3 else "100_150" if ctx < 150e3 else "gt150"
                        ins["ctx"][cb if ctx < 150e3 else "150_250" if ctx < 250e3 else "250_400" if ctx < 400e3 else "gt400"] += units
                        ins["effort"][r.get("effort") or "?"] += 1
                        # effort stuck to the exact model and the context size: [calls, units, output, cache write units] per
                        # cell, so the page compares a level only with high on the same model version and at a similar context
                        cw = tok["cache_create"] * w["cache_create"] / 1e6
                        cell = ins["effort_cells"].setdefault(r.get("effort") or "?", {}).setdefault(model, {}).setdefault(cb, [0, 0.0, 0, 0.0])
                        cell[0] += 1
                        cell[1] += units
                        cell[2] += tok["output"]
                        cell[3] += cw
                        ins["cache_create_units"] += cw
                        if r.get("isSidechain"):
                            ins["side_units"] += units
                        for skill, size in loaded.items():  # every call re-reads the skill text from cache
                            ins["skills"][skill] += size * w["cache_read"] / 1e6
                        si = sess.setdefault(sid, {"calls": 0, "first_day": d, "first_units": units})
                        si["calls"] += 1
            done += size
            if report:
                report(done / total)
        for sid, st in stamps.items():
            st.sort()
            for a, b in zip(st, st[1:]):
                g = (b - a).total_seconds()
                if g <= idle.total_seconds():
                    pdv = days[a.date().isoformat()][name]
                    pdv["sec"] += g
                    pdv["hours"][a.hour] += g
                    busy.append((a, b))
            for dt in {s.date().isoformat() for s in st}:
                days[dt][name]["sessions"].add(sid)
        for sid, si in sess.items():
            if sid in skipped:
                continue
            ins = days[si["first_day"]][name]["ins"]
            ins["sessions"] += 1
            ins["sessions_short"] += si["calls"] < 3
            ins["first_call_units"] += si["first_units"]
    if since:
        days = {d: v for d, v in days.items() if d >= since.isoformat()}
    if presence is not None:
        presence.update({d: v for d, v in presence_days(busy, yours, cfg, acts).items() if not since or d >= since.isoformat()})
    if report:
        report(1.0)
    return days


def merge(history, fresh, presence=None):
    """Merge a scan into the history: for each (day, project) keep the fuller snapshot. Logs only
    grow while they live and vanish whole when pruned, so "more calls" means "more complete".
    Presence per day follows the same rule by its busy seconds."""
    days = history.setdefault("days", {})
    for d, projects in fresh.items():
        hd = days.setdefault(d, {})
        for name, v in projects.items():
            models = {m: (dict(x, units=round(x["units"], 3)) if "units" in x else dict(x)) for m, x in v["models"].items() if x["calls"]}
            ins = {k: (dict(x) if isinstance(x, dict) else x) for k, x in v["ins"].items()}
            for k in ("units", "side_units", "cache_create_units", "first_call_units"):
                ins[k] = round(ins[k], 3)
            ins["ctx"] = {k: round(x, 3) for k, x in ins["ctx"].items()}
            ins["skills"] = {k: round(x, 3) for k, x in ins["skills"].items() if x >= 0.001}
            ins["effort_cells"] = {e: {m: {b: [c[0], round(c[1], 4), c[2], round(c[3], 4)] for b, c in bs.items()} for m, bs in ms.items()}
                                   for e, ms in ins["effort_cells"].items()}
            snap = {"sec": int(v["sec"]), "hours": [int(h) for h in v["hours"]], "msgs": v["msgs"],
                    "mine": v["mine"], "nudges": v["nudges"], "prompts": dict(v["prompts"]),
                    "sessions": sorted(v["sessions"]), "models": models, "ins": ins}
            old = hd.get(name)
            if old is None or sum(x["calls"] for x in models.values()) >= sum(x["calls"] for x in old["models"].values()):
                hd[name] = snap
    if presence:
        pres = history.setdefault("presence", {})
        for d, p in presence.items():
            snap = {k: int(x) for k, x in p.items()}
            if d not in pres or snap["busy"] >= pres[d]["busy"]:
                pres[d] = snap
    return history


def weight_key(model, cfg):
    """The token_weights row a model is priced by: its own, the longest matching prefix, or "default"."""
    w = cfg["token_weights"]
    for prefix in sorted((k for k in w if k != "default"), key=len, reverse=True):
        if model.startswith(prefix):
            return prefix
    return "default"


def weights_for(model, cfg, t=None):
    """A model's weights; at moment t, with the peak-hour discount then in force (config "peak")."""
    w = cfg["token_weights"][weight_key(model, cfg)]
    if t is None or not cfg.get("peak"):
        return w
    p = cfg["peak"]
    q = t.astimezone(timezone(timedelta(hours=p.get("tz_offset_hours", 0))))
    return w if q.weekday() in p["weekdays"] and p["from"] <= q.hour < p["to"] else {k: v * p["off_peak"] for k, v in w.items()}


def model_warnings(data, cfg, days_back=30):
    """Models of the last days that are priced by someone else's row or shown without a label: say so, not silently."""
    cut = (datetime.strptime(data["today"], "%Y-%m-%d") - timedelta(days=days_back)).strftime("%Y-%m-%d")
    seen = {m for d in data["days"] if d["d"] > cut for v in d["p"].values()
            for m, x in v["models"].items() if units_of({m: x}, cfg) > 0}
    out = []
    for m in sorted(seen):
        k = weight_key(m, cfg)
        if k != m:
            out.append(f"Warning: {m} is weighted as {k} - check the prices (token_weights in config.json)")
        if m not in cfg["model_labels"]:
            out.append(f"Warning: {m} has no label in model_labels - the dashboard shows it as {m.replace('claude-', '', 1)!r}")
    return out


def units_of(models, cfg, t=None):
    """Load units = tokens x weights (per 1M), at moment t. A model entry carrying "units" was priced call by call,
    a price that changes by the hour: what it was charged is on record."""
    total = 0.0
    for m, x in models.items():
        if "units" in x:
            total += x["units"]
            continue
        w = weights_for(m, cfg, t)
        total += sum(x.get(k, 0) * w[k] for k in ("input", "cache_create", "cache_read", "output")) / 1e6
    return total


def day_units(history, d, cfg, only=None):
    """Load units for one day; only(model) -> bool narrows the models (Fable alone, say)."""
    total = 0.0
    for p in history["days"].get(d, {}).values():
        models = {m: x for m, x in p["models"].items() if only is None or only(m)}
        total += units_of(models, cfg)
    return total


def day_hours(history, d):
    hrs = [0] * 24
    for p in history["days"].get(d, {}).values():
        for i, sec in enumerate(p.get("hours") or []):
            hrs[i] += sec
    return hrs


def parse_local(s, cfg):
    """'YYYY-MM-DD HH:MM' or 'YYYY-MM-DD' (then end of day) -> datetime in the local zone."""
    if len(s) > 10:
        return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=tz(cfg))
    return datetime.strptime(s, "%Y-%m-%d").replace(hour=23, minute=59, tzinfo=tz(cfg))


def plan_on(date_str, cfg):
    plan = cfg["plan_history"][0]["plan"]
    for h in sorted(cfg["plan_history"], key=lambda h: h["from"]):
        if h["from"] <= date_str:
            plan = h["plan"]
    return plan


def window_start(t, cfg):
    """Start of the weekly limit window containing t: anchored on the /usage reset, else Monday 00:00."""
    if cfg.get("week_reset"):
        anchor = parse_local(cfg["week_reset"], cfg)
        k = (t - anchor) // timedelta(days=7)
        return anchor + timedelta(days=7) * k
    d = t.date() - timedelta(days=t.weekday())
    return datetime(d.year, d.month, d.day, tzinfo=tz(cfg))


def units_between(history, a, b, cfg, only=None):
    """Load units in [a, b). A partial day is split along the profile of active hours."""
    total = 0.0
    d = a.date()
    while d <= b.date():
        ds = d.strftime("%Y-%m-%d")
        day0 = datetime(d.year, d.month, d.day, tzinfo=tz(cfg))
        lo, hi = max(a, day0), min(b, day0 + timedelta(days=1))
        if hi > lo:
            du = day_units(history, ds, cfg, only)
            if lo == day0 and hi == day0 + timedelta(days=1):
                total += du
            else:
                hrs = day_hours(history, ds)
                h_lo = lo.hour if lo > day0 else 0
                h_hi = hi.hour if hi < day0 + timedelta(days=1) else 24
                part, whole = sum(hrs[h_lo:h_hi]), sum(hrs)
                total += du * (part / whole if whole else (hi - lo) / timedelta(days=1))
        d += timedelta(days=1)
    return total


FABLE = lambda m: m.startswith("claude-fable")


def boost_factor(t, cfg):
    """Budget multiplier in effect at moment t."""
    d = t.strftime("%Y-%m-%d")
    for bst in cfg.get("boosts", []):
        if bst["from"] <= d <= bst["to"]:
            return bst.get("factor", 1.0)
    return 1.0


def fit_fable_load(rows):
    """One plan's readings [(units, Fable units, share of the limit)] -> (k, budget in load units). The weights are API
    prices, and the weekly limit prices Fable steeper than they do: per unit Fable loads it k times as hard as the other
    models, so the limit counts load units = units + (k - 1) x Fable units. k is the one on a 0.5..4 grid that makes the
    readings agree best with one budget; it stays 1 below eight readings or when it cuts their squared error by less
    than half, so a handful of readings, whole-percent rounding, or readings with the same Fable share do not make a
    factor up."""
    def fit(k):
        load = [u + (k - 1) * uf for u, uf, _ in rows]
        # a pooled ratio: early-week readings (1-3 %, rounded to whole percent) weigh by their size, not equally
        budget = sum(load) / sum(s for _, _, s in rows)
        # the error in shares of the limit, not in units: a load unit grows with k, and the readings round to whole percent
        return sum((x / budget - s) ** 2 for x, (_, _, s) in zip(load, rows)), k, budget
    base, best = fit(1.0), min(fit(i / 20) for i in range(10, 81))
    return best[1:] if len(rows) >= 8 and best[0] < 0.5 * base[0] else base[1:]


def calibrate(history, cfg):
    """Per-plan budgets: {plan: {"all": load units, "fable": units|None, "fable_load": k, "estimated": bool}}.
    A plan's own /usage readings calibrate it; otherwise it is scaled from a calibrated plan by
    ratio (an estimate); with no readings at all, the factory guess."""
    rows = defaultdict(list)                       # plan -> [(units, Fable units, share of the limit)], one per reading
    fable = defaultdict(lambda: [0.0, 0.0])        # plan -> [sum of Fable units, sum of Fable budget shares]
    for o in cfg.get("observations", []):
        t = parse_local(o.get("at") or o["date"], cfg)
        ws = window_start(t, cfg)
        plan = plan_on(t.strftime("%Y-%m-%d"), cfg)
        factor = o.get("budget_factor") or boost_factor(t, cfg)
        used = units_between(history, ws, t, cfg)
        used_f = units_between(history, ws, t, cfg, FABLE)
        if o.get("pct", 0) > 0 and used > 0:
            rows[plan].append((used, used_f, o["pct"] / 100.0 * factor))
        if o.get("fable_pct", 0) > 0 and used_f > 0:
            fable[plan][0] += used_f
            fable[plan][1] += o["fable_pct"] / 100.0 * factor
    out = {}
    for plan in cfg["plans"]:
        fixed = cfg["plans"][plan].get("week")   # a plan with a published budget (z.ai's credits) is known without a reading
        k, budget = fit_fable_load(rows[plan]) if rows[plan] and not fixed else (1.0, None)
        f = fable[plan]
        out[plan] = {"all": float(fixed) if fixed else budget, "fable": f[0] / f[1] if f[1] else None, "fable_load": k,
                     "estimated": not rows[plan] and not fixed}
    ref = next((pl for pl in out if out[pl]["all"]), None)
    for plan, v in out.items():
        if v["all"] is None:
            if ref:
                r = cfg["plans"][plan]["ratio"] / cfg["plans"][ref]["ratio"]
                v["all"] = out[ref]["all"] * r
                v["fable"] = out[ref]["fable"] * r if out[ref]["fable"] else None
                v["fable_load"] = out[ref]["fable_load"]
            else:
                v["all"] = float(cfg["factory_weekly_units_pro"]) * cfg["plans"][plan]["ratio"]
    return out


def calibrate_five(history, cfg, now):
    """The 5-hour window in load units for the current plan, or None without a reading of it: the units spent since
    each window opened (its reset minus 5 h) over the share /usage showed, pooled like the week's budget, promos
    divided out and today's applied. Plus the latest reading, so the page knows how much of the open window is left.
    A plan with a published 5-hour budget (z.ai) takes that for the window's size."""
    plan = plan_on(now.strftime("%Y-%m-%d"), cfg)
    fixed = cfg["plans"][plan].get("five")
    used = share = 0.0
    last, n = None, 0
    for o in cfg.get("observations", []):
        if o.get("five_pct") is None or not o.get("five_reset"):
            continue
        last = o
        t = parse_local(o.get("at") or o["date"], cfg)
        u = units_between(history, parse_local(o["five_reset"], cfg) - timedelta(hours=5), t, cfg)
        if plan_on(t.strftime("%Y-%m-%d"), cfg) == plan and o["five_pct"] > 0 and u > 0:
            used += u
            share += o["five_pct"] / 100.0 * (o.get("budget_factor") or boost_factor(t, cfg))
            n += 1
    if not share and not (fixed and last):
        return None
    return {"budget": round(float(fixed), 1) if fixed else round(used / share * boost_factor(now, cfg), 1), "pct": last["five_pct"],
            "reset": last["five_reset"], "at": last.get("at"), "readings": n}


def build_weeks(history, cfg, now):
    budgets = calibrate(history, cfg)
    days = sorted(history["days"])
    if not days:
        return [], budgets
    first = parse_local(days[0], cfg).replace(hour=0, minute=0)
    ws = window_start(first, cfg)
    weeks = []
    while ws <= now:
        we = ws + timedelta(days=7)
        upto = min(we, now)
        plan = plan_on(upto.strftime("%Y-%m-%d"), cfg)  # plan at the end of the window: a plan change applies going forward
        b = budgets[plan]
        f = boost_factor(upto, cfg)  # the factor in effect at the window's end: a limit change applies mid-week, like the plan
        used, used_f = units_between(history, ws, upto, cfg), units_between(history, ws, upto, cfg, FABLE)
        k = b["fable_load"]  # the limit counts load units, Fable at k (see fit_fable_load)
        known = not b["estimated"]  # without a reading of its own we draw no percentage: scaling by ratio does not hold up
        budget = b["all"] * f if known else None
        fbudget = b["fable"] * f if known and b["fable"] else None
        # a week with a /usage reading of its own follows its latest one: the pooled budget misses limit changes
        # nobody put into boosts (a promo, a new model), and the week would drift away from what /usage shows
        logged, counted = used, False
        for o in sorted(cfg.get("observations", []), key=lambda o: parse_local(o.get("at") or o["date"], cfg)):
            t = parse_local(o.get("at") or o["date"], cfg)
            if not ws <= t < we or plan_on(t.strftime("%Y-%m-%d"), cfg) != plan:
                continue
            if budget and o.get("used") is not None:   # the provider's own counter (z.ai): what was spent in this window, by every tool on the plan
                used, budget, counted = float(o["used"]), float(o["budget"]), True
                continue
            u, uf = units_between(history, ws, t, cfg), units_between(history, ws, t, cfg, FABLE)
            if o.get("pct", 0) > 0 and u > 0:
                budget = (u + (k - 1) * uf) / (o["pct"] / 100.0)
            if o.get("fable_pct", 0) > 0 and uf > 0:
                fbudget = uf / (o["fable_pct"] / 100.0)
        load = used + (k - 1) * used_f
        pct = 100 * load / budget if budget else None
        if budget and load:
            budget *= used / load  # back to plain units at the week's own model mix, so units of budget reads as the pct
        weeks.append({"start": ws.strftime("%Y-%m-%d"), "end": (we - timedelta(minutes=1)).strftime("%Y-%m-%d"),
                      "start_at": ws.strftime("%Y-%m-%d %H:%M"), "plan": plan, "plan_label": cfg["plans"][plan]["label"],
                      "units": round(used, 2), "budget": round(budget, 2) if budget else None,
                      "pct": round(pct, 1) if budget else None,
                      "fable_units": round(used_f, 2), "fable_budget": round(fbudget, 2) if fbudget else None,
                      "fable_pct": round(100 * used_f / fbudget, 1) if fbudget else None, "fable_load": k,
                      "boost": f, "estimated": not known, "partial": we > now})
        if counted:
            weeks[-1]["logged"] = round(logged, 2)   # the share of the week's credits the logs can explain
        ws = we
    # drop the run of empty weeks at the start; on what the logs saw, so that a week by z.ai's counter does not
    # make the one before it look empty
    peak = max((w.get("logged", w["units"]) for w in weeks), default=0)
    while weeks and weeks[0]["units"] < 0.05 * peak:
        weeks.pop(0)
    return weeks, budgets


def billing_day(cfg):
    """The day a paid month starts: the day the current plan began (an upgrade restarts the billing cycle)."""
    return int(max(cfg["plan_history"], key=lambda h: h["from"])["from"][8:10])


def billing_start(d, day):
    """Start of the paid month holding date d; a billing day past the end of a short month falls on its last day."""
    on = lambda y, m: date(y, m, min(day, calendar.monthrange(y, m)[1]))
    s = on(d.year, d.month)
    return s if s <= d else on(d.year - (d.month == 1), d.month - 1 or 12)


def build_billing_months(history, weeks, cfg, now):
    """Paid months, oldest first -> load units and the share of the most the limit allowed in them. Limit windows
    straddle months, so each week lends a month its budget pro rata to the time it spends there, and the share
    counts that time only: days with no budget neither pad nor dilute it. The running month is measured against
    its whole length, the days ahead at this week's budget, so its share climbs to the final figure the way the
    week's does."""
    day = billing_day(cfg)
    out = []
    for s in sorted({billing_start(date.fromisoformat(d), day) for d in history["days"]}):
        e = billing_start(s + timedelta(days=31), day)
        ms, me = (datetime(x.year, x.month, x.day, tzinfo=tz(cfg)) for x in (s, e))
        used = load = budget = 0.0
        covered = timedelta(0)
        seen = seen_logged = 0.0
        for i, w in enumerate(weeks):
            ws = parse_local(w["start_at"], cfg)
            we = ws + timedelta(days=7) if i < len(weeks) - 1 else max(ws + timedelta(days=7), me)   # the last window holds now: the days ahead run on at its budget
            a, b = max(ws, ms), min(we, me)
            if b <= a or not w["budget"]:
                continue
            share = (b - a) / timedelta(days=7)
            covered += b - a
            seen, seen_logged = seen + w["units"], seen_logged + w.get("logged", w["units"])
            k, u = w["fable_load"], units_between(history, a, min(b, now), cfg)
            used += u
            load += u + (k - 1) * units_between(history, a, min(b, now), cfg, FABLE)
            # in load units, like the week (see build_weeks): a slice whose model mix differs from its week's weighs right
            wl = w["units"] + (k - 1) * w["fable_units"]
            budget += w["budget"] * (wl / w["units"] if w["units"] else 1) * share
        # a week by the provider's counter (z.ai) holds what every tool spent: the month takes the same share over its logs
        ratio = seen / seen_logged if seen_logged else 1.0
        pct = 100 * load * ratio / budget if budget else None
        if budget and load:
            budget *= used / load  # back to plain units at the month's own model mix, as for a week
        units = ratio * sum(day_units(history, d, cfg) for d in history["days"] if s.isoformat() <= d < e.isoformat())
        out.append({"start": s.isoformat(), "end": (e - timedelta(days=1)).isoformat(), "units": round(units, 1),
                    "budget": round(budget, 1) if budget else None, "budget_units": round(used * ratio, 1),
                    "pct": round(pct, 1) if budget else None,
                    "covered_days": round(covered / timedelta(days=1), 1), "days": (e - s).days, "partial": me > now})
    return out


def norm_name(s):
    """'acme-api', 'Acme API' and the slug Acme-API all collapse to one key."""
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def find_repos(cfg):
    repos = []
    for root in cfg.get("git_roots", []):
        base = os.path.expanduser(root["path"])
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, _ in os.walk(base):
            if ".git" in dirnames:
                repos.append(dirpath)
                dirnames[:] = []
                continue
            if dirpath[len(base):].count(os.sep) >= root.get("depth", 1):
                dirnames[:] = []
            else:
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "node_modules"]
    return repos


def git_commits(cfg, since, project_names):
    """day -> project -> [24] of your own commits in local repos (the part that reaches GitHub)."""
    authors = cfg.get("git_authors") or []
    if not authors:
        return {}, 0
    by_norm = {norm_name(n): n for n in project_names}
    out = defaultdict(lambda: defaultdict(lambda: [0] * 24))
    repos = find_repos(cfg)

    def log(repo):
        args = ["git", "-C", repo, "log", "--all", "--format=%aI", f"--since={since}"] + [f"--author={a}" for a in authors]
        try:
            return subprocess.run(args, capture_output=True, text=True, timeout=60, encoding="utf8", errors="replace",
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout   # under pythonw (the refresh button) each git would open a console window
        except (OSError, subprocess.SubprocessError):
            return ""

    with ThreadPoolExecutor(8) as ex:      # one git at a time took seconds over a few dozen repos
        logs = list(ex.map(log, repos))
    for repo, stdout in zip(repos, logs):
        name = by_norm.get(norm_name(os.path.basename(repo)), os.path.basename(repo))
        for line in stdout.splitlines():
            try:
                dt = datetime.fromisoformat(line.strip()).astimezone(tz(cfg))
            except ValueError:
                continue
            out[dt.strftime("%Y-%m-%d")][name][dt.hour] += 1
    return {d: dict(v) for d, v in out.items()}, len(repos)


def build_data(history, cfg, now):
    today = now.date()
    weeks, budgets = build_weeks(history, cfg, now)
    plan_now = plan_on(today.strftime("%Y-%m-%d"), cfg)
    days = [{"d": d, "p": fold_aliases(history["days"][d], cfg)} for d in sorted(history["days"])]
    names = sorted({n for d in days for n in d["p"]})
    months = sorted({d["d"][:7] for d in days}, reverse=True)
    commits, repo_count = git_commits(cfg, days[0]["d"] if days else today.strftime("%Y-%m-%d"), names)
    names = sorted(set(names) | {n for v in commits.values() for n in v})
    return {
        "generated": now.strftime("%Y-%m-%d %H:%M"),
        "today": today.strftime("%Y-%m-%d"),
        "groups": [{"id": g["id"], "label": g["label"]} for g in cfg["groups"]],
        "work_groups": cfg["work_groups"],
        "projects": {n: group_of(n, cfg) for n in names},
        "model_labels": cfg["model_labels"],
        "token_weights": cfg["token_weights"],
        "days": days,
        "months": months,
        "billing_months": build_billing_months(history, weeks, cfg, now),
        "weeks": weeks,
        "commits": commits,
        "git": {"repos": repo_count, "authors": cfg.get("git_authors", [])},
        "limits": {"calibrated": not budgets[plan_now]["estimated"], "plan_now": cfg["plans"][plan_now]["label"],
                   "budgets": {cfg["plans"][pl]["label"]: {k: (round(v, 2 if k == "fable_load" else 1) if isinstance(v, float) else v) for k, v in b.items()} for pl, b in budgets.items()},
                   "observations": cfg.get("observations", []), "week_reset": cfg.get("week_reset"),
                   "cloud_credit": cfg.get("cloud_credit"), "five_hour": calibrate_five(history, cfg, now)},
        "presence": history.get("presence", {}),
        "idle_minutes": cfg["idle_minutes"],
        "break_minutes": cfg["break_minutes"],
        "holidays": cfg.get("holidays", []),
        "config_path": CONFIG_PATH,
        "refresh_url": REFRESH_URL if refresh_registered() else None,
    }


def refresh_command():
    """What the claude-usage:// link runs: this script, windowless (pythonw), on the same data folder, quick."""
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(exe):
        exe = sys.executable
    return f'"{exe}" "{os.path.abspath(__file__)}" --out-dir "{OUT_DIR}" --quick'


def register_refresh():
    """Windows: register the claude-usage:// scheme for the current user (HKCU, no admin rights),
    so the refresh button on the local dashboard can rebuild it."""
    import winreg
    cmd = refresh_command()
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REFRESH_KEY) as k:
        winreg.SetValueEx(k, None, 0, winreg.REG_SZ, "URL:Claude usage dashboard refresh")
        winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REFRESH_KEY + r"\shell\open\command") as k:
        winreg.SetValueEx(k, None, 0, winreg.REG_SZ, cmd)
    return cmd


def refresh_registered():
    try:
        import winreg
        winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CURRENT_USER, REFRESH_KEY + r"\shell\open\command"))
        return True
    except (ImportError, OSError):
        return False


def trim_for_design(data, days=10, projects=4):
    """The same page on small data: the last N days and N projects, so a design model has something
    to look at and nothing to wade through (the full JSON is tens of kilobytes of digits)."""
    d = dict(data)
    d["days"] = data["days"][-days:]
    keep = defaultdict(float)
    for day in d["days"]:
        for name, v in day["p"].items():
            keep[name] += v["sec"]
    top = set(sorted(keep, key=keep.get, reverse=True)[:projects])
    d["days"] = [{"d": day["d"], "p": {n: v for n, v in day["p"].items() if n in top}} for day in d["days"]]
    first = d["days"][0]["d"] if d["days"] else data["today"]
    d["commits"] = {dd: {n: h for n, h in v.items() if n in top} for dd, v in data["commits"].items() if dd >= first}
    d["projects"] = {n: g for n, g in data["projects"].items() if n in top}
    d["weeks"] = [w for w in data["weeks"] if w["end"] >= first]
    d["months"] = sorted({day["d"][:7] for day in d["days"]}, reverse=True)
    d["billing_months"] = [b for b in data["billing_months"] if b["end"] >= first]
    d["presence"] = {k: v for k, v in data.get("presence", {}).items() if k >= first}
    return d


def adopt(path):
    """Adopt a look from Claude Design: the returned HTML -> template.html with its hooks restored."""
    with open(path, encoding="utf8") as f:
        s = f.read()
    i = s.find("const DATA = ")
    if i >= 0:  # data is inline, in any formatting: find where the JSON ends with the decoder
        j = i + len("const DATA = ")
        try:
            _, n = json.JSONDecoder().raw_decode(s[j:].lstrip())
            j += len(s[j:]) - len(s[j:].lstrip()) + n
            if s[j:j + 1] == ";":
                j += 1
            s = s[:i] + "const DATA = /*__DATA__*/null;" + s[j:]
        except ValueError:
            pass
    if "/*__DATA__*/null" not in s:
        raise SystemExit("No const DATA = ... in that file - it does not look like a dashboard page")
    m_head = re.search(r"<head[^>]*>(.*?)</head>", s, re.S)
    m_body = re.search(r"<body[^>]*>(.*)</body>", s, re.S)
    if m_head and m_body:
        head = re.sub(r"<meta[^>]*>", "", m_head.group(1)).strip()
        body = m_body.group(1).strip()
    elif "<!--BODY-->" in s:
        head, body = (x.strip() for x in s.split("<!--BODY-->", 1))
    else:
        k = s.rfind("</style>") + len("</style>")
        head, body = s[:k].strip(), s[k:].strip()
    if os.path.exists(TEMPLATE_PATH):
        os.replace(TEMPLATE_PATH, TEMPLATE_PATH.replace(".html", ".bak.html"))
    with open(TEMPLATE_PATH, "w", encoding="utf8") as f:
        f.write(head + "\n<!--BODY-->\n" + body + "\n")
    return TEMPLATE_PATH


def localize(tpl, lang):
    """Swap the template's English strings for another language using i18n/<lang>.json, a flat
    {english: translation} map. Longest strings first, so a short phrase cannot eat a longer one
    it is part of. The template stays the single source of truth: a new string simply shows up
    as untranslated, and the caller reports it."""
    if lang == "en":
        return tpl, []
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "i18n", f"{lang}.json")
    table = load_json(path, None)
    if table is None:
        raise SystemExit(f"No translation table for '{lang}': expected {path}")
    missing = [en for en in table if en not in tpl]
    for en in sorted(table, key=len, reverse=True):
        tpl = tpl.replace(en, table[en])
    return tpl, missing


def hide_prompts(data):
    """The published copies keep the repeat counts but not your words: each request becomes #<8 hex of its sha1>."""
    key = lambda s: "#" + hashlib.sha1(s.encode("utf8")).hexdigest()[:8]
    return dict(data, days=[{"d": day["d"], "p": {n: dict(v, prompts={key(k): c for k, c in (v.get("prompts") or {}).items()})
                                                  for n, v in day["p"].items()}} for day in data["days"]])


# The GLM page is the same template in other words: what names Claude, Fable and /usage gives way to z.ai's, units
# become credits, the Fable row is hidden, and the rails read what is left of the limit (REMAIN), with a switch back
# to what is spent. A rule is (old, new) for every occurrence, (first, last, new) for the first
# span from `first` up to `last`, and (first, None, new) for the first `first` alone. Rules that no longer match
# the template are reported, as untranslated strings are.
GLM_SKIN = {
    "en": [
        ("</style>", "#fable-fold,#fable-wrap{display:none}\n</style>"),
        ("const REMAIN = false;", "const REMAIN = true;"),
        ('<span><i class="k-dsh"></i>Fable</span>', ""),
        ('<span><i class="sw" style="background:var(--r3)"></i>Fable</span><span class="muted">? - that plan\'s budget is not calibrated</span>', ""),
        ("Claude Code usage", "GLM Coding Plan usage"),
        ("Claude Code · ${DATA.limits.plan_now}", "z.ai GLM Coding Plan · ${DATA.limits.plan_now}"),
        (": calibrated · ${nObs} readings`", ": the plan's credits, as z.ai counts them`"),
        ("(() => { const last = DATA.limits.observations[nObs - 1]; return `", "without a reading of their own.`; })()",
         "(() => { const last = DATA.limits.observations[nObs - 1] || {}, f5 = DATA.limits.five_hour; return `Plan ${DATA.limits.plan_now} on z.ai: "
         "${ru(bud.all || 0, 0)} credits a week${f5 ? ` and ${ru(f5.budget, 0)} in one 5-hour window` : ''}. "
         "${last.at ? `What is left comes from z.ai (latest ${last.at}: ${last.pct} %${last.five_pct != null ? ` of the week, ${last.five_pct} % of the 5-hour window` : ''}).` "
         ": 'No reading from z.ai yet: the percentage is counted from the logs.'} "
         "The logs see Claude Code only; the rest of the plan's spend is visible to z.ai alone. Week windows start ${DATA.limits.week_reset || 'Monday'}.`; })()"),
        ("<b>All models</b><br>${ru(cur.units, 0)} of ${ru(cur.budget, 0)} units - ${ru(cur.pct, 0)} %<br>",
         "<b>All models</b><br>${ru(cur.units, 0)} of ${ru(cur.budget, 0)} credits - ${ru(cur.pct, 0)} %<br>"
         "${cur.logged != null ? `<span class=\"k\">of them, in the Claude Code logs</span> ${ru(cur.logged, 0)} credits<br>` : ''}"),
        ("Sized from ${f5.readings} /usage readings of the 5-hour limit.", "The size is the plan's 5-hour credits."),
        ("in load units, from the logs; skills count only the re-reading of their text from cache, /usage counts more broadly",
         "in plan credits, from the logs; skills count only the re-reading of their text from cache; z.ai's own reading counts more broadly"),
        ("Anthropic does not publish what an effort level costs.", "z.ai does not publish what an effort level costs."),
        ("reach for Fable and subagents on the hard problems", "reach for GLM-5.4 and subagents on the hard problems"),
        ("<p><b>The limit.</b> Anthropic does not publish limits in tokens.", "was tested and does not hold.</p>",
         "<p><b>The limit.</b> The plan counts credits: a call's tokens times its model's multipliers, divided by 10,000; off-peak "
         "(all but Monday to Friday 14:00-18:00 in Singapore) a call is charged half. The logs give Claude Code's spend; what is left "
         "of the week and of the 5-hour window comes from z.ai's own reading, the one its usage plugin reads too. Other tools on the "
         "same plan spend from the same credits, so z.ai counts more than the logs do; a week without a reading is counted from the "
         "logs and is understated. The plan's key from settings.json is used for that one request and is never printed.</p>"),
        ("'fetching /usage'", "'asking z.ai'"),
        ("load units", "credits"),
        (re.compile(r"(?<=[\}\>\]]) units"), " credits"),
    ],
    "ru": [
        ("</style>", "#fable-fold,#fable-wrap{display:none}\n</style>"),
        ("const REMAIN = false;", "const REMAIN = true;"),
        ('<span><i class="k-dsh"></i>Fable</span>', ""),
        ('<span><i class="sw" style="background:var(--r3)"></i>Fable</span><span class="muted">? — бюджет тарифа не откалиброван</span>', ""),
        ("Счётчик Claude Code", "Счётчик GLM Coding Plan"),
        ("Claude Code · ${DATA.limits.plan_now}", "z.ai GLM Coding Plan · ${DATA.limits.plan_now}"),
        (": откалибровано · ${nObs} показ.`", ": кредиты плана, как их считает z.ai`"),
        ("(() => { const last = DATA.limits.observations[nObs - 1]; return `", "процента не имеют.`; })()",
         "(() => { const last = DATA.limits.observations[nObs - 1] || {}, f5 = DATA.limits.five_hour; return `План ${DATA.limits.plan_now} в z.ai: "
         "${ru(bud.all || 0, 0)} кредитов в неделю${f5 ? ` и ${ru(f5.budget, 0)} за 5 часов` : ''}. "
         "${last.at ? `Остаток — из показания z.ai (последнее ${last.at}: ${last.pct} %${last.five_pct != null ? ` за неделю, ${last.five_pct} % за 5 часов` : ''}).` "
         ": 'Показаний z.ai ещё нет: процент по журналам.'} "
         "Журналы видят только Claude Code, остальной расход плана виден только z.ai. Окна недели с ${DATA.limits.week_reset || 'понедельника'}.`; })()"),
        ("<b>Все модели</b><br>${ru(cur.units, 0)} из ${ru(cur.budget, 0)} ед. — ${ru(cur.pct, 0)} %<br>",
         "<b>Все модели</b><br>${ru(cur.units, 0)} из ${ru(cur.budget, 0)} кредитов — ${ru(cur.pct, 0)} %<br>"
         "${cur.logged != null ? `<span class=\"k\">из них по журналам Claude Code</span> ${ru(cur.logged, 0)} кредитов<br>` : ''}"),
        ("Размер окна — по показаниям 5-часового лимита в /usage: ${f5.readings}.", "Размер окна — 5-часовые кредиты тарифа."),
        ("в единицах нагрузки лимита, по журналам; навыки — только перечитывание их текста из кэша, /usage считает шире",
         "в кредитах плана z.ai, по журналам; навыки — только перечитывание их текста из кэша; показание z.ai считает шире"),
        ("Anthropic не публикует, во что обходится уровень усилия.", "z.ai не публикует, во что обходится уровень усилия."),
        ("можно смелее брать Fable и субагентов на сложное", "можно смелее брать GLM-5.4 и субагентов на сложное"),
        ("<p><b>Лимит.</b> Anthropic не публикует лимиты в токенах.", "пересчёт «Pro = Max ÷ 5» проверен и не сходится.</p>",
         "<p><b>Лимит.</b> План считает кредиты: токены вызова × множители модели / 10 000; вне часов пик (все, кроме пн–пт 14:00–18:00 "
         "по Сингапуру) вызов стоит вдвое дешевле. По журналам считается расход Claude Code, а остаток недели и 5-часового окна берётся "
         "из показания z.ai — то же, что читает его официальный плагин. Другие инструменты на том же плане тратят те же кредиты, "
         "поэтому z.ai считает больше журналов; неделя без показания считается по журналам и от того занижена. Ключ плана из "
         "settings.json идёт только в этот запрос и нигде не печатается.</p>"),
        ("'запрашиваю /usage'", "'спрашиваю остаток у z.ai'"),
        ("единицы нагрузки", "кредиты"),
        ("ед. нагрузки", "кредитов"),
        ("ед.", "кредитов"),
    ],
}


def skin_glm(tpl, lang):
    """Reword the template for the GLM dashboard in its language; a language without rules stays as it is."""
    missing = []
    for rule in GLM_SKIN.get(lang, ()):
        if len(rule) == 3:
            first, last, new = rule
            i = tpl.find(first)
            j = i + len(first) if last is None else tpl.find(last, i + len(first))
            if i < 0 or j < 0:
                missing.append(first)
                continue
            tpl = tpl[:i] + new + tpl[j + (len(last) if last else 0):]
        else:
            first, new = rule
            if hasattr(first, "pattern"):
                tpl, n = first.subn(lambda m: new, tpl)
            else:
                n = tpl.count(first)
                tpl = tpl.replace(first, new)
            if not n:
                missing.append("glm wording: " + (first.pattern if hasattr(first, "pattern") else first)[:80])
    return tpl, missing


def render(data, lang="en", suffix="", skin=None):
    """suffix names a second dashboard's files beside the first ones (dashboard.glm.html, data.glm.json); skin(tpl, lang)
    rewords the page for it, and its rules that no longer match the template come back with the untranslated strings."""
    with open(TEMPLATE_PATH, encoding="utf8") as f:
        tpl = f.read()
    tpl, missing = localize(tpl, lang)
    if skin:
        tpl, lost = skin(tpl, lang)
        missing += lost
    head, body = tpl.split("<!--BODY-->", 1)
    payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    shared = body.replace("/*__DATA__*/null", json.dumps(dict(hide_prompts(data), refresh_url=None), ensure_ascii=False).replace("<", "\\u003c"))  # a published page cannot reach this machine, nor carry your words
    body = body.replace("/*__DATA__*/null", payload)
    full = (f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">' + head + "</head><body>" + body + "</body></html>")
    paths = tuple(os.path.join(OUT_DIR, f"dashboard{suffix}{ext}") for ext in (".html", ".artifact.html"))
    for path, content in zip(paths, (full, head + shared)):
        with open(path, "w", encoding="utf8") as f:
            f.write(content)
    save_json(os.path.join(OUT_DIR, f"data{suffix}.json"), data)  # the same data on its own, for a hand-written template
    with open(os.path.join(OUT_DIR, f"dashboard{suffix}.design.html"), "w", encoding="utf8") as f:  # sample for Claude Design
        f.write(full.replace(payload, json.dumps(trim_for_design(hide_prompts(data)), ensure_ascii=False).replace("<", "\\u003c")))
    return paths, missing


def summary(data, days_back=30):
    cut = (datetime.strptime(data["today"], "%Y-%m-%d") - timedelta(days=days_back)).strftime("%Y-%m-%d")
    sec = defaultdict(float)
    out = calls = 0
    for d in data["days"]:
        if d["d"] <= cut:
            continue
        for name, v in d["p"].items():
            sec[data["projects"][name]] += v["sec"]
            for m in v["models"].values():
                out += m["output"]
                calls += m["calls"]
    total = sum(sec.values()) or 1
    work = sum(sec[g] for g in data["work_groups"])
    lines = [f"Last {days_back} days (through {data['today']}): {total/3600:.1f} active h, {calls} calls, {out/1e6:.2f}M tokens out"]
    for g in data["groups"]:
        lines.append(f"  {g['label']:<20} {sec[g['id']]/3600:6.1f} h  {100*sec[g['id']]/total:4.0f}%")
    lines.append(f"  work (core+work): {100*work/total:.0f}%")
    done = [w for w in data["weeks"] if not w["partial"] and not w["estimated"] and w["pct"] is not None][-4:]
    cur = data["weeks"][-1] if data["weeks"] else None
    if cur:
        tag = "calibrated" if not cur["estimated"] else "estimate; feed it a /usage reading"
        fab = f", Fable {cur['fable_pct']:.0f}%" if cur.get("fable_pct") is not None else ""
        lines.append(f"This week ({cur['plan_label']}): {cur['pct']:.0f}% of the limit{fab} ({tag})" if cur["pct"] is not None
                     else f"This week ({cur['plan_label']}): {cur['units']:.0f} units, this plan's budget is not calibrated - feed it a /usage reading")
    if done:
        lines.append(f"Full calibrated weeks ({len(done)}): {sum(w['pct'] for w in done) / len(done):.0f}% on average")
    return "\n".join(lines)


def quota_line(data):
    """One line on the plan: z.ai's counter for the week, how much of it the logs explain, and the open 5-hour window."""
    cur = data["weeks"][-1] if data["weeks"] else None
    if not cur:
        return "z.ai: no week with GLM calls yet"
    five = data["limits"].get("five_hour") or {}
    logged = f" (the logs explain {cur['logged']:.0f})" if cur.get("logged") is not None else ""
    return (f"z.ai: {cur['units']:.0f} of {cur['budget']:.0f} credits this week{logged}" if cur["budget"]
            else f"z.ai: {cur['units']:.0f} credits this week, the plan's budget is unknown") + \
        (f"; 5-hour window {five['pct']:.1f} %, resets {five['reset']}" if five else "")


def parse_usage(payload, cfg):
    """The /usage endpoint's answer -> a reading {"pct", "fable_pct", "five_pct", "five_reset"} plus the week's
    reset moment in local time, or (None, None) when there is no weekly limit in it."""
    obs, reset = {}, None
    # rounded, not cut: the endpoint wobbles around the minute (16:59:59.89 one fetch, 17:00:00.89 the next), and a week
    # edge at 19:59 instead of 20:00 hands the whole 19-20 hour of the boundary day to the other week
    when = lambda s: (parse_ts(s, cfg) + timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M")
    for lim in payload.get("limits", []):
        if lim.get("kind") == "session" and lim.get("percent") is not None and lim.get("resets_at"):   # the 5-hour window
            obs["five_pct"] = lim["percent"]
            obs["five_reset"] = when(lim["resets_at"])
        if lim.get("group") != "weekly" or lim.get("percent") is None:
            continue
        model = ((lim.get("scope") or {}).get("model") or {}).get("display_name")
        if lim.get("kind") == "weekly_all":
            obs["pct"] = lim["percent"]
            reset = when(lim["resets_at"])
        elif model == "Fable":
            obs["fable_pct"] = lim["percent"]
    return (obs, reset) if "pct" in obs else (None, None)


def parse_credit(payload, cfg):
    """The cloud session credit from the /usage answer -> {"limit", "used", "expires"} or None. It sits under
    a codename that may change, so it is found as the entry that carries a dollar limit."""
    for v in payload.values():
        if isinstance(v, dict) and v.get("limit_dollars") and v.get("used_dollars") is not None:
            return {"limit": v["limit_dollars"], "used": round(v["used_dollars"], 2),
                    "expires": parse_ts(v["resets_at"], cfg).strftime("%Y-%m-%d %H:%M") if v.get("resets_at") else None}
    return None


def fetch_usage(cfg):
    """Fetch the /usage reading with the Claude Code login token from ~/.claude/.credentials.json — the
    same call the /usage panel makes. The token goes to api.anthropic.com and nowhere else, and is
    never printed. Raises RuntimeError with a reason when it cannot. The plan recorded in the token
    (subscriptionType) is ignored: it freezes at login time."""
    tok = (load_json(CREDENTIALS_PATH, {}).get("claudeAiOauth") or {}).get("accessToken")
    if not tok:
        raise RuntimeError(f"no login token in {CREDENTIALS_PATH}")
    import urllib.error, urllib.request  # only here: the hook must not pay for them
    req = urllib.request.Request(USAGE_URL, headers={"Authorization": "Bearer " + tok,
                                                     "anthropic-beta": "oauth-2025-04-20", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            payload = json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}" + (" - the token has expired; open Claude Code and it refreshes" if e.code == 401 else ""))
    except OSError as e:
        raise RuntimeError(f"network: {getattr(e, 'reason', e)}")
    obs, reset = parse_usage(payload, cfg)
    if not obs:
        raise RuntimeError("no weekly limit in the answer")
    return obs, reset, parse_credit(payload, cfg)


def parse_quota(payload, cfg, now):
    """z.ai's answer -> a reading {"pct", "used", "budget", "five_pct", "five_reset", "level"} and the week's reset in
    local time, or (None, None) without a weekly limit in it. Of two credit limits the smaller one is the 5-hour window
    (a fifth of the week on every plan); one alone is told by how far its reset is. pct is the share used; "used" and
    "budget" are the week's credits by z.ai's own counter, whoever spent them."""
    data = payload.get("data") or {}
    when = lambda lim: (datetime.fromtimestamp(lim["nextResetTime"] / 1000, tz=timezone.utc) + timedelta(seconds=30)).astimezone(tz(cfg))
    used = lambda lim: round(100 * lim["currentValue"] / lim["usage"], 1)
    lims = [lim for lim in data.get("limits") or []
            if lim.get("type") == "CREDIT_LIMIT" and lim.get("nextResetTime") and lim.get("usage") and lim.get("currentValue") is not None]
    five = week = None
    if len(lims) >= 2:
        five, week = min(lims, key=lambda lim: lim["usage"]), max(lims, key=lambda lim: lim["usage"])
    elif lims:
        five, week = (lims[0], None) if (when(lims[0]) - now).total_seconds() <= 5.5 * 3600 else (None, lims[0])
    if not week:
        return None, None
    obs = {"pct": used(week), "used": week["currentValue"], "budget": week["usage"]}
    if five:
        obs["five_pct"], obs["five_reset"], obs["five_budget"] = used(five), when(five).strftime("%Y-%m-%d %H:%M"), five["usage"]
    if data.get("level"):
        obs["level"] = data["level"]
    return obs, when(week).strftime("%Y-%m-%d %H:%M")


def fetch_quota(cfg):
    """Read the GLM Coding Plan's own counter, the call z.ai's usage plugin makes, with the plan's key Claude Code
    works with (~/.claude/settings.json, env ANTHROPIC_AUTH_TOKEN), through the same proxy if one is set. The key
    goes to the host it was issued for and nowhere else: pointed at another provider, Claude Code's key is not
    z.ai's to ask, so nothing is sent. The key is never printed. Raises RuntimeError with a reason when it cannot."""
    env = load_json(SETTINGS_PATH, {}).get("env") or {}
    import urllib.error, urllib.parse, urllib.request  # only here: the hook must not pay for them
    host = urllib.parse.urlsplit(cfg["quota_url"]).netloc
    if urllib.parse.urlsplit(env.get("ANTHROPIC_BASE_URL") or "").netloc != host:
        raise RuntimeError(f"Claude Code is not on {host}, so the key in {SETTINGS_PATH} is not theirs to ask")
    if not env.get("ANTHROPIC_AUTH_TOKEN"):
        raise RuntimeError(f"no ANTHROPIC_AUTH_TOKEN in {SETTINGS_PATH}")
    proxies = {k[:-6].lower(): v for k, v in env.items() if k.lower() in ("http_proxy", "https_proxy")}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies)) if proxies else urllib.request.build_opener()
    req = urllib.request.Request(cfg["quota_url"], headers={"Authorization": env["ANTHROPIC_AUTH_TOKEN"], "Accept": "application/json"})
    try:
        with opener.open(req, timeout=20) as r:
            payload = json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}" + (" - the plan's key is not accepted" if e.code in (401, 403) else ""))
    except OSError as e:
        raise RuntimeError(f"network: {getattr(e, 'reason', e)}")
    if not isinstance(payload, dict):
        raise RuntimeError("the answer is not what the usage plugin gets")
    return payload


def record_observation(cfg, obs, now):
    """Add a reading; a rerun within the hour replaces the last one instead of piling up entries, unless a new
    5-hour window opened in between: the last reading of the one that closed is what sizes the window."""
    obs_list = cfg.setdefault("observations", [])
    if (obs_list and now - parse_local(obs_list[-1].get("at") or obs_list[-1]["date"], cfg) < timedelta(hours=1)
            and obs_list[-1].get("five_reset") in (None, obs.get("five_reset"))):
        obs_list[-1] = obs
    else:
        obs_list.append(obs)


def break_check(cfg, now):
    """UserPromptSubmit hook: the stretch of your prompts without a break, across all sessions (break.json in the
    data folder). Past remind_after_minutes returns a reminder, at most once every 30 min; a broken state file
    simply starts a new stretch."""
    path = os.path.join(OUT_DIR, "break.json")
    try:
        st = {k: datetime.fromisoformat(v) for k, v in load_json(path, {}).items() if v}
        if any(v.tzinfo is None for v in st.values()):
            raise ValueError("naive timestamp")
    except (ValueError, TypeError, AttributeError):
        st = {}
    if "start" not in st or "last" not in st or (now - st["last"]).total_seconds() > cfg["break_minutes"] * 60:
        st["start"] = now
    st["last"] = now
    run = int((now - st["start"]).total_seconds()) // 60
    msg = None
    if run >= cfg["remind_after_minutes"] and ("nudged" not in st or (now - st["nudged"]).total_seconds() >= 30 * 60):
        msg = f"You've been at it for {run // 60} h {run % 60:02d} min without a break - stand up for 10 minutes."
        st["nudged"] = now
    save_json(path, {k: v.isoformat() for k, v in st.items()})
    return msg


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--observe", type=float, metavar="PCT", help="/usage reading by hand: percent of the week (all models); without it the reading is fetched")
    ap.add_argument("--fable", type=float, metavar="PCT", help="/usage reading: percent of the week for Fable (its own scale)")
    ap.add_argument("--at", help="when the reading was taken, 'YYYY-MM-DD HH:MM' (default: now)")
    ap.add_argument("--reset", metavar="'YYYY-MM-DD HH:MM'", help="the week's reset moment, from /usage")
    ap.add_argument("--factor", type=float, default=1.0, help="budget multiplier for the reading's week (1.5 during a +50%% promo)")
    ap.add_argument("--no-fetch", action="store_true", help="do not fetch the /usage reading with the Claude Code login token")
    ap.add_argument("--dashboard", choices=("claude", "glm"), help="which dashboard to build: the Claude one, or the one for the z.ai GLM Coding Plan (default: config 'dashboard', else claude)")
    ap.add_argument("--open", action="store_true", help="open dashboard.html in a browser")
    ap.add_argument("--adopt", metavar="FILE.html", help="adopt a look: HTML from Claude Design -> template.html, then rebuild")
    ap.add_argument("--out-dir", metavar="DIR", help=f"data directory: config, history, rendered pages (default: {OUT_DIR})")
    ap.add_argument("--register-refresh", action="store_true", help="Windows: register claude-usage:// so the refresh button on the dashboard rebuilds it")
    ap.add_argument("--quick", action="store_true", help="read only the logs touched since the day before the last build; older days come from history.json (the refresh button; a run without it rereads everything)")
    ap.add_argument("--lang", help="dashboard language; needs i18n/<lang>.json (default: config 'lang', else en)")
    ap.add_argument("--break-check", action="store_true", help="UserPromptSubmit hook: remind to take a break after remind_after_minutes without one; nothing else runs")
    args = ap.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if args.out_dir:
        set_out_dir(args.out_dir)
    if args.break_check:  # a hook: never blocks the prompt, whatever goes wrong
        try:
            cfg = load_config()
            msg = break_check(cfg, datetime.now(tz(cfg)))
            if msg:
                print(json.dumps({"systemMessage": msg}, ensure_ascii=False))
        except Exception:
            pass
        return
    cfg = load_config()
    now = datetime.now(tz(cfg))
    which = args.dashboard or cfg.get("dashboard", "claude")
    base, cfg = cfg, glm_config(cfg) if which == "glm" else cfg
    suffix, keep, skin, history_path = (".glm", model_filter(cfg), skin_glm, os.path.join(OUT_DIR, "history.glm.json")) if which == "glm" \
        else ("", None, None, HISTORY_PATH)
    if args.register_refresh:
        if os.name != "nt":
            raise SystemExit("--register-refresh is Windows-only; elsewhere refresh from a scheduler or by hand")
        print(f"Refresh button registered: claude-usage:// runs {register_refresh()}")
    if args.adopt:
        print(f"Template updated: {adopt(args.adopt)} (the old one is beside it as template.bak.html)")
    run, last = int(time.time() * 1000), []

    def step(stage, pct):  # a write per percent, not per file
        if last[-1:] != [(stage, round(pct))]:
            last[:] = [(stage, round(pct))]
            progress(run, stage, pct)

    try:
        step("usage", 1)
        changed = False
        if args.reset:
            cfg["week_reset"] = args.reset
            changed = True
        if args.observe is not None:
            obs = {"at": args.at or now.strftime("%Y-%m-%d %H:%M"), "pct": args.observe, "budget_factor": args.factor}
            if args.fable is not None:
                obs["fable_pct"] = args.fable
            record_observation(cfg, obs, now)
            changed = True
        elif not args.no_fetch:
            try:
                credit = None
                if which == "glm":
                    obs, reset = parse_quota(fetch_quota(cfg), cfg, now)
                else:
                    obs, reset, credit = fetch_usage(cfg)
                obs["at"] = now.strftime("%Y-%m-%d %H:%M")        # no budget_factor: a promo comes from config "boosts"
                record_observation(cfg, obs, now)
                cfg["week_reset"] = reset
                today = now.strftime("%Y-%m-%d")
                if which == "glm" and obs.get("level") and obs["level"] != plan_on(today, cfg):
                    # z.ai names the plan in force: a new one counts from today, with the credits z.ai reports
                    cfg["plans"].setdefault(obs["level"], {"label": obs["level"].capitalize(), "five": obs.get("five_budget"), "week": obs["budget"]})
                    cfg["plan_history"].append({"from": today, "plan": obs["level"]})
                if credit:
                    cfg["cloud_credit"] = dict(credit, at=obs["at"])
                changed = True
                if which == "glm":
                    print(f"z.ai reading fetched: {obs['used']} of {obs['budget']} credits this week ({obs['pct']:.1f} %), "
                          f"5-hour window {obs.get('five_pct', '-')} %, resets {reset}")
                else:
                    fable = f"{obs['fable_pct']:.0f} %" if "fable_pct" in obs else "-"
                    print(f"/usage reading fetched: week {obs['pct']:.0f} %, Fable {fable}, resets {reset}")
            except RuntimeError as e:
                print(f"z.ai reading not fetched ({e}) - the week is counted from the logs alone" if which == "glm"
                      else f"/usage reading not fetched ({e}) - calibrating from earlier readings")
        if changed:
            save_json(CONFIG_PATH, save_glm(base, cfg) if which == "glm" else cfg)

        step("scan", 5)
        history = load_json(history_path, {"days": {}})
        since = datetime.fromisoformat(history["updated"]).date() if args.quick and history.get("updated") else None
        pres = {}
        history = merge(history, scan(cfg, presence=pres, since=since, report=lambda x: step("scan", 5 + 80 * x), keep=keep), pres)
        history["updated"] = now.isoformat()
        save_json(history_path, history)
        step("build", 85)
        data = build_data(history, cfg, now)
        step("render", 95)
        paths, missing = render(data, args.lang or cfg.get("lang", "en"), suffix, skin)
        print(summary(data))
        if which == "glm":
            print(quota_line(data))
        for w in model_warnings(data, cfg):
            print(w)
        if missing:
            print(f"Untranslated: {len(missing)} entries in the table no longer match the template, e.g. {missing[0][:60]!r}")
        step("done", 100)
        print(f"Dashboard: {paths[0]}")
        if args.open and hasattr(os, "startfile"):
            os.startfile(paths[0])
    except BaseException:
        progress(run, "failed", 0)
        raise


if __name__ == "__main__":
    main()
