#!/usr/bin/env python3
"""Behavior tests for the router. Run: python3 tools/test_route.py"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "plugins", "modelwise", "skills", "modelwise", "scripts"))
import route  # noqa: E402

REG = route.load_registry()
TASKS = [t["id"] for t in REG[0]["tasks"]]
CX = ("simple", "moderate", "complex", "frontier")


def r(task, cx="moderate", priority="balanced", provider="any"):
    return route.route(task, cx, priority, provider, registry=REG)


class RouterTests(unittest.TestCase):
    def test_every_task_has_a_route_or_fallback(self):
        for t in TASKS:
            for cx in CX:
                res = r(t, cx)
                self.assertTrue(res["recommended"] or (res["fallback"] and res["fallback"]["route"]["recommended"]),
                                "%s/%s has no route" % (t, cx))

    def test_never_recommends_deprecated_or_restricted(self):
        for t in TASKS:
            for cx in CX:
                for p in ("quality", "balanced", "cost", "speed"):
                    rec = r(t, cx, p)["recommended"]
                    if rec:
                        self.assertIn(rec["status"], ("current", "previous"), "%s %s %s" % (t, cx, p))

    def test_media_capabilities_respected(self):
        self.assertEqual(r("image.generate")["recommended"]["provider"], "openai")
        self.assertIsNone(r("image.generate", provider="anthropic")["recommended"])
        self.assertIsNone(r("video.generate")["recommended"])
        self.assertIsNotNone(r("video.generate")["fallback"])

    def test_media_without_prices_ranks_by_fit(self):
        res = r("image.generate", "moderate")
        self.assertEqual(res["recommended"]["model"], "gpt-image-2.6-sunburst")
        self.assertIn("no published prices", res["ranking_basis"])

    def test_palette_contrast_and_scale(self):
        sys.path.insert(0, os.path.join(ROOT, "plugins", "modelwise", "skills", "modelwise", "scripts"))
        import palette
        self.assertAlmostEqual(palette.contrast((0, 0, 0), (255, 255, 255)), 21.0, places=1)
        r = palette.analyse(["0a4e9b", "e41f26", "d1e5ad"])
        verdict = {t["text"]: t["normal_text"] for t in r["text_on_primary"]}
        self.assertEqual(verdict["white"], "pass")
        self.assertEqual(verdict["#e41f26"], "fail")   # red text on the blue is unreadable
        self.assertEqual([s["step"] for s in r["colours"][0]["scale"]], ["900", "700", "500", "300", "100"])

    def test_cost_priority_is_never_pricier_than_balanced(self):
        for t in TASKS:
            b, c = r(t, "moderate", "balanced")["recommended"], r(t, "moderate", "cost")["recommended"]
            if b and c and b["est_cost_usd"] is not None and c["est_cost_usd"] is not None:
                self.assertLessEqual(c["est_cost_usd"], b["est_cost_usd"], t)

    def test_quality_priority_has_highest_fit(self):
        for t in TASKS:
            res = r(t, "complex", "quality")
            if res["recommended"]:
                self.assertEqual(res["recommended"]["fit"], max(x["fit"] for x in res["ranked"]), t)

    def test_effort_is_a_supported_level(self):
        cards = {c["id"]: c for c in REG[2]}
        for t in TASKS:
            for cx in CX:
                for o in r(t, cx)["ranked"]:
                    levels = cards[o["model"]]["effort"]["levels"]
                    if levels and o["effort"] is not None:
                        self.assertIn(o["effort"], levels, "%s %s %s" % (t, cx, o["model"]))

    def test_harder_tasks_never_get_lower_effort(self):
        order = ["E0", "E1", "E2", "E3", "E4", "E5", "E6"]
        for t in REG[0]["tasks"]:
            levels = [order.index(t["effort"][cx]) for cx in CX]
            self.assertEqual(levels, sorted(levels), t["id"])

    def test_provider_filter(self):
        for p in ("anthropic", "openai"):
            for o in r("code.build", "complex", provider=p)["ranked"]:
                self.assertEqual(o["provider"], p)

    def test_cost_comparison_covers_both_vendors_and_marks_pick(self):
        for t in ("code.build", "text.write", "data.extract"):
            res = r(t, "moderate")
            rows = res["cost_comparison"]
            self.assertEqual({x["provider"] for x in rows}, {"anthropic", "openai"}, t)
            self.assertEqual([x["model"] for x in rows if x["note"] == "recommended"], [res["recommended"]["model"]], t)
            costs = [x["est_cost_usd"] for x in rows if x["est_cost_usd"] is not None]
            self.assertEqual(costs, sorted(costs), t)
            self.assertTrue(all(x["model"] for x in rows if x["note"] != "recommended"))

    def test_volume_totals_and_inline_tips(self):
        res = route.route("data.extract", "simple", "cost", "any", registry=REG, volume=10000)
        row = res["volume"]["rows"][0]
        per_1000 = res["cost_comparison"][0]["est_cost_per_1000_runs_usd"]
        # per_1000 is itself rounded to cents, so allow 10 x half a cent.
        self.assertAlmostEqual(row["total_usd"], per_1000 * 10, delta=0.06)
        self.assertAlmostEqual(row["total_batch_usd"], row["total_usd"] / 2, delta=0.01)
        self.assertTrue(res["recommended"]["prompt_tips"])
        self.assertIsNone(r("code.build")["volume"])

    def test_effort_floor_for_luna_coding(self):
        rows = {c["model"]: c for c in r("code.quick", "simple", "balanced", "openai")["cost_comparison"]}
        self.assertEqual(rows["gpt-6-luna"]["effort"], "high")
        rows = {c["model"]: c for c in r("text.transform", "simple", "balanced", "openai")["cost_comparison"]}
        self.assertNotEqual(rows["gpt-6-luna"]["effort"], "high")

    def test_translate_model_never_picked_for_voice_agents(self):
        for cx in ("simple", "moderate", "complex"):
            self.assertNotEqual(r("audio.agent", cx)["recommended"]["model"], "gpt-realtime-translate")

    def test_image_tasks_fall_back_to_prompt_writing_for_anthropic(self):
        for task in ("image.generate", "image.edit"):
            res = r(task, "moderate", "balanced", "anthropic")
            self.assertIsNone(res["recommended"])
            self.assertEqual(res["fallback"]["route"]["recommended"]["provider"], "anthropic")

    def test_volume_totals_use_unrounded_cost(self):
        res = route.route("data.extract", "simple", "cost", "any", registry=REG, volume=50000)
        per_1000 = {c["model"]: c["est_cost_per_1000_runs_usd"] for c in res["cost_comparison"]}
        for row in [x for x in res["volume"]["rows"] if x["total_usd"] is not None]:
            self.assertAlmostEqual(row["total_usd"], per_1000[row["model"]] * 50, delta=0.5, msg=row["model"])
            self.assertAlmostEqual(row["total_batch_usd"], row["total_usd"] / 2, delta=0.01, msg=row["model"])
        self.assertTrue(all("_cost" not in c for c in res["cost_comparison"]))

    def test_agent_run_ranges_cover_measured_runs(self):
        # Real modelwise-run helper runs, 2026-10-30 to 2026-11-14, at list price
        # (Sonnet 5.5 cache reads at the documented $0.10 per million tokens).
        measured = [("text.transform", "moderate", "E3", "claude-opus-5-5", 0.98),
                    ("code.review", "complex", "E4", "claude-opus-5-5", 3.37),
                    ("code.build", "complex", "E4", "claude-opus-5-5", 5.12),
                    ("code.build", "complex", "E4", "claude-opus-5-5", 26.05),
                    ("code.review", "moderate", "E3", "claude-sonnet-5-5", 0.62),
                    ("code.frontend", "moderate", "E3", "claude-sonnet-5-5", 2.41)]
        cards = {m["id"]: m for m in REG[2]}
        for task, cx, level, model, actual in measured:
            ar = route.agent_run_estimate(cards[model], route.find_task(REG[0], task), cx, level, REG[0])
            self.assertLessEqual(ar["low_usd"], actual, (task, model))
            self.assertGreaterEqual(ar["high_usd"], actual, (task, model))
            self.assertTrue(ar["low_usd"] <= ar["typical_usd"] <= ar["high_usd"])

    def test_agent_run_warns_on_big_runs_and_uses_long_context_prices(self):
        big = r("code.build", "complex", "balanced", "anthropic")["recommended"]["agent_run"]
        self.assertTrue(big["warn"])
        small = r("code.quick", "simple", "balanced", "anthropic")["recommended"]["agent_run"]
        self.assertFalse(small["warn"])
        rows = {c["model"]: c["agent_run"] for c in r("code.build", "complex", "balanced", "anthropic")["cost_comparison"]}
        # Haiku crosses its 100K-token price step in a long run, so it can't look nearly free.
        self.assertGreater(rows["claude-haiku-5-5"]["high_usd"], 1.0)

    def test_effort_level_override(self):
        high = route.route("code.build", "complex", "balanced", "anthropic", registry=REG)
        med = route.route("code.build", "complex", "balanced", "anthropic", registry=REG, effort_level="E3")
        self.assertEqual(med["effort_level"], "E3")
        self.assertLess(med["recommended"]["agent_run"]["typical_usd"], high["recommended"]["agent_run"]["typical_usd"])

    def test_limit_check_predictions(self):
        sys.path.insert(0, os.path.join(ROOT, "plugins", "modelwise", "skills", "modelwise", "scripts"))
        import limit_check
        self.assertEqual(limit_check.predict(None, 13.6, 3.6, 33.1, 41)["verdict"], "learning")
        self.assertEqual(limit_check.predict(0.5, 1.9, 0.35, 4.8, 41)["verdict"], "fits")
        self.assertEqual(limit_check.predict(0.5, 13.6, 3.6, 33.1, 41)["verdict"], "likely fits")
        hit = limit_check.predict(0.5, 13.6, 3.6, 33.1, 85, [60, 220])
        self.assertEqual(hit["verdict"], "likely hits the limit")
        self.assertGreaterEqual(hit["phases_needed"], 2)
        self.assertLess(hit["stops_near_step"], 140)

    def test_statusline_helper_reads_plan_windows(self):
        sys.path.insert(0, os.path.join(ROOT, "plugins", "modelwise", "skills", "modelwise", "scripts"))
        import statusline
        data = {"rate_limits": {"five_hour": {"used_percentage": 41.2, "resets_at": 1795000000},
                                "seven_day": {"used_percentage": 46}}}
        found = statusline.windows(data)
        self.assertEqual(found["5h"]["pct"], 41.2)
        self.assertEqual(found["week"]["pct"], 46.0)
        self.assertEqual(statusline.windows({}), {})
        self.assertEqual(statusline.segment(found), "usage 5h 41% · wk 46%")

    def test_known_sensible_picks(self):
        # Guards against accidental regressions in fit ratings or scoring.
        self.assertIn(r("data.extract", "simple")["recommended"]["tier"], ("fast",))
        self.assertIn(r("code.build", "complex")["recommended"]["tier"], ("flagship", "frontier"))
        self.assertIn(r("reason.hard", "frontier")["recommended"]["tier"], ("flagship", "frontier"))

    def test_superseded_models_are_not_picked(self):
        # Same price as their successors, so a tie must never send users to the old version.
        cards = {m["id"]: m["status"] for m in REG[2]}
        for t in TASKS:
            for cx in CX:
                for pr in ("balanced", "quality", "cost"):
                    for prov in ("anthropic", "openai", "any"):
                        rec = r(t, cx, pr, prov)["recommended"]
                        if rec:
                            self.assertEqual(cards[rec["model"]], "current", (t, cx, pr, prov, rec["model"]))


if __name__ == "__main__":
    unittest.main(verbosity=1)
