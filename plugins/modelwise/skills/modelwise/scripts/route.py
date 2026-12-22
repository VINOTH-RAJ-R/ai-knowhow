#!/usr/bin/env python3
"""Modelwise router: pick a model + effort for a task, using only the registry files.

Standard library only (Python 3.8+), so it runs anywhere the skill is installed.

Examples:
  python3 route.py --task code.build --complexity moderate
  python3 route.py --task image.generate --priority cost --provider openai
  python3 route.py --task research.deep --complexity complex --json
  python3 route.py --list-tasks
  python3 route.py --model claude-sonnet-5-6
  python3 route.py --table > ROUTING_TABLE.md
  python3 route.py --models > MODELS.md
"""
import argparse
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REGISTRY = os.path.normpath(os.path.join(HERE, "..", "registry"))
E_ORDER = ["E0", "E1", "E2", "E3", "E4", "E5", "E6"]
SPEED_RANK = {"fastest": 3, "fast": 2, "medium": 1, "slow": 0}
DEFAULT_STATUSES = ("current", "previous")
LEGACY_STATUSES = ("current", "previous", "legacy")
# Assumed size of one generation job for per-unit priced media models.
MEDIA_UNITS = {"usd_per_image": 1, "usd_per_second": 8, "usd_per_minute": 1}


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_registry(root=REGISTRY):
    tasks = load_json(os.path.join(root, "tasks.json"))
    scale = load_json(os.path.join(root, "effort-scale.json"))
    models = []
    for path in sorted(glob.glob(os.path.join(root, "models", "*", "*.json"))):
        card = load_json(path)
        card["_path"] = os.path.relpath(path, os.path.dirname(root))
        models.append(card)
    return tasks, scale, models


def find_task(tasks, task_id):
    for t in tasks["tasks"]:
        if t["id"] == task_id:
            return t
    ids = ", ".join(t["id"] for t in tasks["tasks"])
    sys.exit("Unknown task '%s'. Known tasks: %s" % (task_id, ids))


def effort_floor(card, task_id, level):
    """Raise the E-level to the card's floor for this task, if it sets one (e.g. {"code.*": "E4"})."""
    floor = None
    for pattern, lvl in ((card.get("effort") or {}).get("floor") or {}).items():
        if pattern == task_id or (pattern.endswith(".*") and task_id.startswith(pattern[:-1])):
            floor = lvl
    if floor and E_ORDER.index(floor) > E_ORDER.index(level):
        return floor
    return level


def native_effort(card, level, scale, round_up, task_id=None):
    """Map a normalized E-level onto the model's own effort setting."""
    if task_id:
        level = effort_floor(card, task_id, level)
    eff = card.get("effort") or {}
    levels = eff.get("levels") or []
    if not eff.get("parameter") or not levels:
        return None
    vendor_map = dict(scale["vendor_mappings"].get(card["provider"], {}).get("map", {}))
    vendor_map.update(eff.get("map") or {})
    wanted = vendor_map.get(level)
    if wanted in levels:
        return wanted
    # Walk the E-scale outward from the wanted level until we hit a supported value.
    idx = E_ORDER.index(level)
    steps = list(range(1, len(E_ORDER)))
    for step in steps:
        for direction in ((1, -1) if round_up else (-1, 1)):
            j = idx + direction * step
            if 0 <= j < len(E_ORDER):
                cand = vendor_map.get(E_ORDER[j])
                if cand in levels:
                    return cand
    return eff.get("default")


def estimate_cost(card, task, complexity):
    p = card.get("pricing") or {}
    unit = p.get("unit")
    if unit == "usd_per_mtok":
        tokens = (task.get("tokens") or {}).get(complexity)
        if not tokens or p.get("input") is None or p.get("output") is None:
            return None
        tin, tout = tokens
        return (tin * p["input"] + tout * p["output"]) / 1_000_000.0
    if unit in MEDIA_UNITS and p.get("per_unit") is not None:
        return p["per_unit"] * MEDIA_UNITS[unit]
    return None


def agent_run_estimate(card, task, complexity, level, tasks):
    """List-price range for running the task as a helper-agent loop (modelwise-run).

    Each step re-reads the context from cache, and the context grows as the run goes on, so
    cost rises faster than the step count. Calibration lives in tasks.json["agent_run"].
    """
    ar = tasks.get("agent_run")
    p = card.get("pricing") or {}
    if not ar or p.get("unit") != "usd_per_mtok" or p.get("input") is None or p.get("output") is None:
        return None
    pin, pout = p["input"], p["output"]
    pcache = p.get("cached_input") if p.get("cached_input") is not None else pin * 0.1
    turns = (task.get("agent_turns") or {}).get(complexity) or ar["turns"][complexity]
    out_tokens = ar["output_per_turn"] * ar["effort_output_factor"].get(level, 1.0)

    long_ctx = p.get("long_context")

    def total(steps, base, growth):
        avg_context = base + growth * steps
        i, o, c = pin, pout, pcache
        if long_ctx and avg_context > long_ctx["above_tokens"]:
            i, o = long_ctx["input"], long_ctx["output"]
            c = long_ctx.get("cached_input") if long_ctx.get("cached_input") is not None else i * 0.1
        per_step = avg_context * c + ar["cache_write_per_turn"] * i * 1.25 + out_tokens * o
        return steps * per_step / 1_000_000.0

    ctx = ar["context_tokens"]
    low = total(turns[0], ctx["base"][0], ctx["per_turn"][0])
    high = total(turns[1], ctx["base"][1], ctx["per_turn"][1])
    mid = lambda pair: (pair[0] + pair[1]) / 2.0
    typical = total(round(mid(turns)), mid(ctx["base"]), mid(ctx["per_turn"]))
    return {"low_usd": round(low, 2), "typical_usd": round(typical, 2), "high_usd": round(high, 2),
            "steps": list(turns), "warn": high > ar.get("warn_above_usd", float("inf"))}


def candidates(task, complexity, models, provider, statuses, tasks):
    need = set(task["requires"])
    min_fit = tasks["min_fit_by_complexity"][complexity]
    pool = []
    for m in models:
        if m["status"] not in statuses:
            continue
        if provider != "any" and m["provider"] != provider:
            continue
        if not need.issubset(set(m.get("capabilities", []))):
            continue
        fit = m.get("fit", {}).get(task["id"], 0)
        if fit <= 0:
            continue
        pool.append((m, fit))
    qualified = [(m, f) for m, f in pool if f >= min_fit]
    relaxed = False
    if not qualified and pool:
        # Nothing clears the bar: keep the strongest options and say so.
        best = max(f for _, f in pool)
        qualified = [(m, f) for m, f in pool if f >= best - 0.5]
        relaxed = True
    return qualified, relaxed


def rank(entries, priority, min_fit):
    """Order candidates for a priority.

    balanced: the cheapest model that clears the quality bar with one point of headroom
              (min_fit + 1, capped at 5). Models below the headroom line come after.
    cost:     the cheapest model that clears the bar.
    quality:  the highest fit, then the cheapest.
    speed:    the fastest model with headroom, then the cheapest.
    """
    big = float("inf")
    target = min(min_fit + 1, 5)

    def cost(e):
        return e["cost"] if e["cost"] is not None else big

    def stale(e):
        return 0 if e["card"]["status"] == "current" else 1

    no_prices = all(e["cost"] is None for e in entries)
    if priority in ("balanced", "cost") and no_prices:
        # No published per-task price (image and audio models): cost can't rank them, so fit decides.
        # For cost priority, speed is the only remaining proxy.
        priority = "speed" if priority == "cost" else "balanced_fit"
    if priority == "balanced_fit":
        key = lambda e: (e["fit"] < target, -e["fit"], stale(e))
    elif priority == "quality":
        key = lambda e: (-e["fit"], stale(e), cost(e))
    elif priority == "cost":
        key = lambda e: (cost(e), -e["fit"], stale(e))
    elif priority == "speed":
        key = lambda e: (e["fit"] < target, -SPEED_RANK.get(e["card"].get("speed", "medium"), 1), cost(e), -e["fit"])
    else:
        key = lambda e: (e["fit"] < target, cost(e), -e["fit"], stale(e))
    return sorted(entries, key=key)


def cost_comparison(task, complexity, models, provider, scale, round_up, min_fit, recommended_id,
                    tasks=None, level=None):
    """Every *current* model that can do the task, cheapest first, with its effort, fit and cost.

    Includes models below the quality bar (flagged), so users see what they'd save or risk by switching.
    """
    need = set(task["requires"])
    level = level or task["effort"][complexity]
    rows = []
    for m in models:
        if m["status"] != "current":
            continue
        if provider != "any" and m["provider"] != provider:
            continue
        fit = m.get("fit", {}).get(task["id"], 0)
        if fit <= 0 or not need.issubset(set(m.get("capabilities", []))):
            continue
        cost = estimate_cost(m, task, complexity)
        if m["id"] == recommended_id:
            note = "recommended"
        elif fit < min_fit:
            note = "below the quality bar for %s tasks" % complexity
        else:
            note = ""
        rows.append({
            "model": m["id"],
            "name": m["display_name"],
            "provider": m["provider"],
            "tier": m["tier"],
            "effort": native_effort(m, level, scale, round_up, task["id"]),
            "fit": fit,
            "meets_quality_bar": fit >= min_fit,
            "est_cost_usd": round(cost, 4) if cost is not None else None,
            "est_cost_per_1000_runs_usd": round(cost * 1000, 2) if cost is not None else None,
            "agent_run": agent_run_estimate(m, task, complexity, level, tasks or {}),
            "note": note,
            "_cost": cost,  # unrounded, for sorting and volume totals; removed before output
        })
    big = float("inf")
    rows.sort(key=lambda r: (r["_cost"] if r["_cost"] is not None else big, -r["fit"], r["model"]))
    return rows


def volume_totals(volume, rows):
    """Totals for running the task `volume` times, at list price and with the 50% Batch discount."""
    if not volume:
        return None
    out = []
    for r in rows:
        # Multiply the unrounded cost: rounding per run first skews totals by up to a third.
        c = r["_cost"]
        out.append({"model": r["model"], "provider": r["provider"],
                    "total_usd": round(c * volume, 2) if c is not None else None,
                    "total_batch_usd": round(c * volume * 0.5, 2) if c is not None else None,
                    "meets_quality_bar": r["meets_quality_bar"]})
    return {"runs": volume, "rows": out,
            "note": "Batch = 50% off for non-urgent jobs (both vendors). Prompt caching of shared instructions lowers it further."}


def route(task_id, complexity="moderate", priority="balanced", provider="any",
          include_legacy=False, registry=None, volume=None, effort_level=None):
    registry = registry or load_registry()
    tasks, scale, models = registry
    task = find_task(tasks, task_id)
    level = effort_level or task["effort"][complexity]
    statuses = LEGACY_STATUSES if include_legacy else DEFAULT_STATUSES
    pool, relaxed = candidates(task, complexity, models, provider, statuses, tasks)
    round_up = priority == "quality" or complexity in ("complex", "frontier")
    entries = []
    for card, fit in pool:
        entries.append({
            "card": card,
            "fit": fit,
            "cost": estimate_cost(card, task, complexity),
            "effort": native_effort(card, level, scale, round_up, task["id"]),
            "agent": agent_run_estimate(card, task, complexity, level, tasks),
        })
    ranked = rank(entries, priority, tasks["min_fit_by_complexity"][complexity])

    def summary(e, why=None):
        if not e:
            return None
        c = e["card"]
        out = {
            "model": c["id"],
            "name": c["display_name"],
            "provider": c["provider"],
            "tier": c["tier"],
            "status": c["status"],
            "fit": e["fit"],
            "effort": e["effort"],
            "effort_parameter": (c.get("effort") or {}).get("parameter"),
            "est_cost_usd": round(e["cost"], 4) if e["cost"] is not None else None,
            "agent_run": e.get("agent"),
            "prompt_style": c.get("prompt_style"),
            "card": c["_path"],
            "watch_out": c.get("watch_out", []),
            "prompt_tips": c.get("prompt_tips", []),
            "verified": c.get("verified"),
        }
        if why:
            out["why"] = why
        return out

    top = ranked[0] if ranked else None
    cheaper = None
    stronger = None
    if top:
        cheaper_pool = [e for e in ranked if e is not top and e["cost"] is not None and top["cost"] is not None and e["cost"] < top["cost"]]
        if cheaper_pool:
            cheaper = sorted(cheaper_pool, key=lambda e: (-e["fit"], e["cost"]))[0]
        stronger_pool = [e for e in ranked if e is not top and e["fit"] > top["fit"]]
        if stronger_pool:
            stronger = sorted(stronger_pool, key=lambda e: (-e["fit"], e["cost"] or 0))[0]
    per_provider = {}
    for e in ranked:
        per_provider.setdefault(e["card"]["provider"], e)
    # A model from another vendor with the same fit and cost is a genuine tie; say so rather than pretend.
    tie = None
    if top:
        for e in ranked[1:]:
            if (e["card"]["provider"] != top["card"]["provider"] and e["fit"] == top["fit"]
                    and e["cost"] is not None and top["cost"] is not None
                    and abs(e["cost"] - top["cost"]) <= 0.05 * top["cost"]):
                tie = e
                break

    min_fit = tasks["min_fit_by_complexity"][complexity]
    comparison = cost_comparison(task, complexity, models, provider, scale, round_up, min_fit,
                                 top["card"]["id"] if top else None, tasks, level)

    totals = volume_totals(volume, comparison)
    for row in comparison:
        del row["_cost"]

    fallback = None
    if not top and task.get("fallback"):
        fb = task["fallback"]
        fallback = {"note": fb["note"],
                    "route": route(fb["task"], complexity, priority, provider, include_legacy, registry)}

    return {
        "task": task_id,
        "task_label": task["label"],
        "complexity": complexity,
        "priority": priority,
        "provider_filter": provider,
        "effort_level": level,
        "effort_level_name": next(l["name"] for l in scale["levels"] if l["level"] == level),
        "template": task["template"],
        "relaxed_quality_bar": relaxed,
        "recommended": summary(top),
        "ranking_basis": ("list price" if any(e["cost"] is not None for e in entries)
                          else "fit (no published prices for this task)"),
        "tie_with": summary(tie, "Same fit and about the same cost from another vendor: either is a good choice."),
        "fallback": fallback,
        "cheaper_option": summary(cheaper, "Lower cost; quality may drop a little."),
        "stronger_option": summary(stronger, "Higher quality ceiling at higher cost."),
        "best_per_provider": {k: summary(v) for k, v in per_provider.items()},
        "ranked": [summary(e) for e in ranked[:6]],
        "cost_comparison": comparison,
        "volume": totals,
        "app_settings": scale.get("app_mappings", {}),
        "cost_note": "List-price estimate for one typical task of this size, without caching or batch discounts. Use it to compare models, not as a quote.",
    }


def fmt_cost(c):
    if c is None:
        return "n/a"
    if c < 0.001:
        return "<$0.001"
    if c < 0.10:
        # A third decimal keeps small costs consistent with the per-1,000 column ($0.014 vs $14.00).
        return "$%.3f" % c
    return "$%.2f" % c


def print_human(r):
    print("Task:        %s  (%s)" % (r["task"], r["task_label"]))
    print("Complexity:  %s   Priority: %s   Providers: %s" % (r["complexity"], r["priority"], r["provider_filter"]))
    print("Effort:      %s (%s) on the normalized scale" % (r["effort_level"], r["effort_level_name"]))
    print("Template:    %s" % r["template"])
    print("Ranked by:   %s" % r.get("ranking_basis", "list price"))
    if r["relaxed_quality_bar"]:
        print("NOTE: no model fully clears the quality bar for this complexity; showing the strongest available.")
    rec = r["recommended"]
    if not rec:
        print("\nNo model in the registry can do this task with the current filters.")
        if r.get("fallback"):
            print("\n" + r["fallback"]["note"] + "\n")
            print_human(r["fallback"]["route"])
        return
    print("\nRECOMMENDED  %s  [%s]  effort=%s  fit=%s/5  est=%s" % (
        rec["model"], rec["provider"], rec["effort"] or "-", rec["fit"], fmt_cost(rec["est_cost_usd"])))
    ar = rec.get("agent_run")
    if ar:
        print("             as a helper-agent run (modelwise-run): typical %s, range %s–%s over about %d–%d steps%s" % (
            fmt_cost(ar["typical_usd"]), fmt_cost(ar["low_usd"]), fmt_cost(ar["high_usd"]), ar["steps"][0], ar["steps"][1],
            "  ⚠ large run" if ar["warn"] else ""))
    for label, key in (("TIE        ", "tie_with"), ("CHEAPER    ", "cheaper_option"), ("STRONGER   ", "stronger_option")):
        o = r[key]
        if o:
            print("%s  %s  [%s]  effort=%s  fit=%s/5  est=%s" % (
                label, o["model"], o["provider"], o["effort"] or "-", o["fit"], fmt_cost(o["est_cost_usd"])))
    print("\nBest per provider:")
    for prov, o in r["best_per_provider"].items():
        print("  %-10s %s  effort=%s  est=%s" % (prov, o["model"], o["effort"] or "-", fmt_cost(o["est_cost_usd"])))
    print_comparison(r["cost_comparison"])
    if r.get("volume"):
        v = r["volume"]
        print("\nFor %d runs (list / with Batch 50%% off):" % v["runs"])
        for row in v["rows"]:
            if row["total_usd"] is not None:
                print("  %-24s $%-10s $%s" % (row["model"], "{:,.2f}".format(row["total_usd"]), "{:,.2f}".format(row["total_batch_usd"])))
    print("\n" + r["cost_note"])


def print_comparison(rows):
    if not rows:
        return
    print("\nCost across current models (per run / per 1,000 runs):")
    for c in rows:
        per_k = "n/a" if c["est_cost_per_1000_runs_usd"] is None else "$%.2f" % c["est_cost_per_1000_runs_usd"]
        print("  %-24s %-9s effort=%-7s fit=%-3s %-7s %-9s %s" % (
            c["model"], c["provider"], c["effort"] or "-", c["fit"], fmt_cost(c["est_cost_usd"]), per_k, c["note"]))


def print_tasks(tasks):
    for t in tasks["tasks"]:
        print("%-18s %s" % (t["id"], t["label"]))


def print_model(models, model_id):
    for m in models:
        if m["id"] == model_id:
            clean = {k: v for k, v in m.items() if not k.startswith("_")}
            print(json.dumps(clean, indent=2))
            return
    sys.exit("Unknown model '%s'." % model_id)


STATUS_ORDER = ["current", "previous", "legacy", "deprecated", "restricted"]
STATUS_MEANING = {
    "current": "recommended now",
    "previous": "superseded but fully served",
    "legacy": "old, still served",
    "deprecated": "shutdown announced",
    "restricted": "invite or program only",
}
VENDOR_NAMES = {"anthropic": "Anthropic (Claude)", "openai": "OpenAI"}


def fmt_price(card):
    pr = card.get("pricing") or {}
    if pr.get("unit") == "usd_per_mtok" and pr.get("input") is not None:
        return "$%g / $%g" % (pr["input"], pr["output"]) if pr.get("output") is not None else "$%g in" % pr["input"]
    if pr.get("per_unit") is not None:
        return "$%g %s" % (pr["per_unit"], pr["unit"].replace("usd_per_", "per "))
    return "n/a"


def models_list(registry):
    """Markdown list of every model card, grouped by vendor and status, with its sources."""
    models = registry[2]
    by_vendor = {}
    for m in models:
        by_vendor.setdefault(m["provider"], []).append(m)
    domains = sorted({src["url"].split("/")[2] for m in models for src in m.get("sources", [])})
    lines = [
        "# Models in the registry",
        "",
        "Generated by `scripts/route.py --models` from `registry/models/`. Do not edit by hand: run `python3 tools/validate.py --fix`.",
        "",
        "**%d models** from %d vendors: %s." % (len(models), len(by_vendor), ", ".join(
            "%s %d" % (VENDOR_NAMES.get(v, v), len(ms)) for v, ms in sorted(by_vendor.items()))),
        "",
        "| Status | Meaning | " + " | ".join(VENDOR_NAMES.get(v, v) for v in sorted(by_vendor)) + " |",
        "|---|---|" + "---|" * len(by_vendor),
    ]
    for st in STATUS_ORDER:
        counts = [sum(1 for m in by_vendor[v] if m["status"] == st) for v in sorted(by_vendor)]
        if any(counts):
            lines.append("| %s | %s | %s |" % (st, STATUS_MEANING[st], " | ".join(str(c) for c in counts)))
    lines += [
        "",
        "## Where the facts come from",
        "Every price, limit and effort level on a card is taken from the vendor's own documentation, linked in the card's `sources`, and checked on the card's `verified` date. Third-party blogs, leaks and social media are not used. Sources by site: " +
        ", ".join("`%s`" % d for d in domains) + ".",
        "",
        "Fit ratings (0–5 per task) are curated judgments built from those docs, not benchmark scores. A daily GitHub Action (`tools/watch_models.py`) checks the vendors' model overview pages for IDs the registry doesn't know, cards past their retirement date, and cards not re-verified in 45 days.",
        "",
        "Prices are list prices in USD per million tokens (input / output) unless another unit is shown.",
    ]
    for v in sorted(by_vendor):
        lines += ["", "## %s" % VENDOR_NAMES.get(v, v)]
        for st in STATUS_ORDER:
            ms = sorted((m for m in by_vendor[v] if m["status"] == st),
                        key=lambda m: (m.get("released") or "", m["id"]), reverse=True)
            if not ms:
                continue
            lines += ["", "### %s (%d)" % (st.capitalize(), len(ms)), "",
                      "| Model | ID | Tier | Released | Price | Verified | Sources |", "|---|---|---|---|---|---|---|"]
            for m in ms:
                srcs = " · ".join("[%s](%s)" % (src["url"].rstrip("/").split("/")[-1].replace(".md", ""), src["url"])
                                  for src in m.get("sources", []))
                retires = " (retires %s)" % m["retires"] if m.get("retires") else ""
                lines.append("| %s | `%s` | %s | %s | %s | %s | %s |" % (
                    m["display_name"], m["id"], m["tier"], (m.get("released") or "n/a") + retires,
                    fmt_price(m), m.get("verified", "n/a"), srcs))
    return "\n".join(lines) + "\n"


def table(registry):
    tasks, scale, models = registry
    lines = [
        "# Routing table",
        "",
        "Generated by `scripts/route.py --table` from the registry. Do not edit by hand.",
        "Use this when you can't run scripts (e.g. inside ChatGPT): find the task row and the complexity column.",
        "Each cell shows **model @ effort (cost per run)** for priority = balanced.",
        "",
        "**Per run** = one typical task of that size (for extraction/classification: one item). Multiply by your volume; Batch halves it.",
        "",
        "**Other priorities without the script:** *cost* → the cheapest ✓ row in the task's cost table; *quality* → the highest-fit row (frontier column);",
        "*speed* → the fast/fastest tier with ✓. **One vendor only:** use only that vendor's rows — its cheapest ✓ row is the budget pick, its next row up is the stronger pick.",
        "",
        "**Setting the model and effort in apps:**",
        "",
    ]
    for app, how in scale.get("app_mappings", {}).items():
        if not app.startswith("$"):
            lines.append("- **%s**: %s" % (app, how))
    lines.append("")
    for t in tasks["tasks"]:
        lines.append("## %s: %s" % (t["id"], t["label"]))
        lines.append("")
        lines.append("Template: `%s`" % t["template"])
        lines.append("")
        if t.get("fallback") and not route(t["id"], "moderate", "balanced", "any", registry=registry)["recommended"]:
            lines.append("> %s Routes shown are for `%s`." % (t["fallback"]["note"], t["fallback"]["task"]))
            lines.append("")
            t = dict(find_task(tasks, t["fallback"]["task"]), template=t["template"])
        lines.append("| Complexity | Effort | Recommended | Cheaper | Best Anthropic | Best OpenAI |")
        lines.append("|---|---|---|---|---|---|")
        for cx in ("simple", "moderate", "complex", "frontier"):
            r = route(t["id"], cx, "balanced", "any", registry=registry)

            def cell(o):
                if not o:
                    return "-"
                return "%s @ %s (%s)" % (o["model"], o["effort"] or "default", fmt_cost(o["est_cost_usd"]))

            bp = r["best_per_provider"]
            lines.append("| %s | %s %s | %s | %s | %s | %s |" % (
                cx, r["effort_level"], r["effort_level_name"], cell(r["recommended"]), cell(r["cheaper_option"]),
                cell(bp.get("anthropic")), cell(bp.get("openai"))))
        lines.append("")
        # Cost of every current model at each complexity, so users can compare without the script.
        grid = {cx: {c["model"]: c for c in route(t["id"], cx, "balanced", "any", registry=registry)["cost_comparison"]}
                for cx in ("simple", "moderate", "complex", "frontier")}
        ids = sorted({m for cx in grid for m in grid[cx]},
                     key=lambda m: (next((grid[cx][m]["est_cost_usd"] or 0) for cx in grid if m in grid[cx]), m))
        if ids:
            lines.append("Cost per run across current models (✓ = clears the quality bar at that complexity; @ = effort):")
            lines.append("")
            lines.append("| Model | simple | moderate | complex | frontier |")
            lines.append("|---|---|---|---|---|")
            for m in ids:
                cells = []
                for cx in ("simple", "moderate", "complex", "frontier"):
                    c = grid[cx].get(m)
                    cells.append("-" if not c else "%s%s @%s" % (fmt_cost(c["est_cost_usd"]), " ✓" if c["meets_quality_bar"] else "", c["effort"] or "default"))
                lines.append("| %s | %s |" % (m, " | ".join(cells)))
            lines.append("")
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Recommend a model and effort level from the Modelwise registry.")
    ap.add_argument("--task", help="Task id from registry/tasks.json (see --list-tasks).")
    ap.add_argument("--complexity", default="moderate", choices=["simple", "moderate", "complex", "frontier"])
    ap.add_argument("--priority", default="balanced", choices=["quality", "balanced", "cost", "speed"])
    ap.add_argument("--provider", default="any", choices=["any", "anthropic", "openai"])
    ap.add_argument("--include-legacy", action="store_true", help="Also consider legacy models.")
    ap.add_argument("--effort-level", choices=["E0", "E1", "E2", "E3", "E4", "E5", "E6"],
                    help="Override the task's normalized effort level (e.g. E3 to price Opus at medium instead of high).")
    ap.add_argument("--volume", type=int, help="How many times the task runs (e.g. 50000 tickets): adds total and batch cost.")
    ap.add_argument("--json", action="store_true", help="Machine-readable output.")
    ap.add_argument("--list-tasks", action="store_true")
    ap.add_argument("--model", help="Print one model card.")
    ap.add_argument("--table", action="store_true", help="Print the full routing table as Markdown.")
    ap.add_argument("--models", action="store_true", help="Print every model card with its sources as Markdown.")
    args = ap.parse_args(argv)

    registry = load_registry()
    if args.list_tasks:
        print_tasks(registry[0])
    elif args.model:
        print_model(registry[2], args.model)
    elif args.table:
        sys.stdout.write(table(registry))
    elif args.models:
        sys.stdout.write(models_list(registry))
    elif args.task:
        r = route(args.task, args.complexity, args.priority, args.provider, args.include_legacy, registry, args.volume,
                  args.effort_level)
        if args.json:
            print(json.dumps(r, indent=2))
        else:
            print_human(r)
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
