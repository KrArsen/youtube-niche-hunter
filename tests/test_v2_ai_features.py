"""Automated tests for v0.2.0 AI/pipeline fingerprints, clip/vlog exclusion, expand, and thumbnails."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest

_SCRIPTS = Path(__file__).resolve().parents[1] / "youtube-niche" / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import discover  # noqa: E402
from filters import (  # noqa: E402
    RankingPreferences,
    SearchBudget,
    SearchConfig,
    StrictFilters,
    check_candidate_strict_filters,
)
from scoring import (  # noqa: E402
    analyze_pipeline_fingerprint,
    extract_seed_queries,
    sort_candidates,
)
from storage import LocalCache, fetch_shortlist_thumbnails  # noqa: E402
from youtube_api import QuotaTracker, YouTubeAPIClient  # noqa: E402

import test_discover_pipeline as tdp  # noqa: E402


REF_NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)


class TestV2AIFeatures(unittest.TestCase):
    def test_pipeline_fingerprint_detects_templated_channel_vs_clip_farm(self):
        templated_channel = {"title": "BounceLab Sim", "description_snippet": "2D physics daily", "video_count": 90}
        templated_recent = [
            {"video_id": "v1", "title": "Bouncing Ball Physics Level 1 #shorts", "duration_seconds": 34, "format_estimate": "shorts", "tags": ["physics", "simulation"]},
            {"video_id": "v2", "title": "Bouncing Ball Physics Level 2 #shorts", "duration_seconds": 36, "format_estimate": "shorts", "tags": ["physics", "simulation"]},
            {"video_id": "v3", "title": "Bouncing Ball Physics Level 3 #shorts", "duration_seconds": 35, "format_estimate": "shorts", "tags": ["physics", "simulation"]},
            {"video_id": "v4", "title": "Bouncing Ball Physics Level 4 #shorts", "duration_seconds": 33, "format_estimate": "shorts", "tags": ["physics", "simulation"]},
        ]
        fp_auto = analyze_pipeline_fingerprint(
            templated_channel,
            templated_recent[0],
            templated_recent,
            video_metrics={"channel_age_days": 60},
            repeat_metrics={"recent_upload_frequency_per_week": 14.0},
        )
        self.assertGreater(fp_auto["title_template_score"], 0.5)
        self.assertIn("bouncing ball", fp_auto["recurring_title_phrases"])
        self.assertEqual(fp_auto["duration_consistency"], "tight")
        self.assertTrue(fp_auto["high_cadence_young_channel"])
        self.assertFalse(fp_auto["is_likely_clip_or_vlog"])
        self.assertGreaterEqual(fp_auto["pipeline_signal_score"], 8.0)

        clip_channel = {"title": "Daily Movie Scenes", "description_snippet": "Best #movie clips and reactions", "video_count": 200}
        clip_recent = [
            {"video_id": "c1", "title": "Fresh Prince funny scene #movie #comedy", "duration_seconds": 15, "format_estimate": "shorts", "tags": ["movie", "comedy"]},
            {"video_id": "c2", "title": "Home Alone reaction clip #reaction", "duration_seconds": 115, "format_estimate": "shorts", "tags": ["reaction"]},
            {"video_id": "c3", "title": "Podcast interview moment #podcast", "duration_seconds": 58, "format_estimate": "shorts", "tags": ["podcast"]},
        ]
        fp_clip = analyze_pipeline_fingerprint(
            clip_channel,
            clip_recent[0],
            clip_recent,
            video_metrics={"channel_age_days": 500},
            repeat_metrics={"recent_upload_frequency_per_week": 2.0},
        )
        self.assertTrue(fp_clip["is_likely_clip_or_vlog"])
        self.assertEqual(fp_clip["duration_consistency"], "wide")
        self.assertLess(fp_clip["pipeline_signal_score"], fp_auto["pipeline_signal_score"])

    def test_exclude_clips_vlogs_strict_filter(self):
        video = {
            "video_id": "v1",
            "title": "What Happens When You Bet Uncle Phil #movie #shorts",
            "description_snippet": "Classic TV scene",
            "published_at": "2026-11-25T12:00:00Z",
            "duration_seconds": 45,
            "format_estimate": "shorts",
            "view_count": 500_000,
            "tags": ["movie", "shorts"],
        }
        channel = {
            "channel_id": "c1",
            "title": "Clip Farm",
            "published_at": "2025-01-01T00:00:00Z",
            "subscriber_count": 2_000,
            "subscriber_count_hidden": False,
            "video_count": 40,
        }
        passed_default, _ = check_candidate_strict_filters(
            video, channel, StrictFilters(content_format="shorts", exclude_clips_vlogs=False), now=REF_NOW
        )
        self.assertTrue(passed_default)

        passed_strict, reasons = check_candidate_strict_filters(
            video, channel, StrictFilters(content_format="shorts", exclude_clips_vlogs=True), now=REF_NOW
        )
        self.assertFalse(passed_strict)
        self.assertTrue(any(r.startswith("clip_or_vlog_excluded:") for r in reasons))

    def test_ai_focus_selects_hidden_ai_archetypes(self):
        cfg = SearchConfig(
            mode="discover",
            ai_focus=True,
            strict_filters=StrictFilters(content_format="shorts", exclude_clips_vlogs=True),
            budget=SearchBudget.from_depth("quick", max_search_requests=5),
        )
        queries = discover.select_discovery_queries(cfg)
        self.assertEqual(len(queries), 5)
        self.assertTrue(all(q["category"].startswith("ai_archetype:") for q in queries))

    def test_seed_query_extraction_and_expand_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport, _ = tdp._make_mock_transport()
            client = YouTubeAPIClient(
                api_key="MOCK_KEY",
                cache=LocalCache(cache_dir=Path(tmp), enabled=False),
                quota=QuotaTracker(max_search_requests=3, max_quota_units=500),
                transport=transport,
            )
            cfg = SearchConfig(
                mode="expand",
                channel_target="https://www.youtube.com/@bouncelabsim",
                strict_filters=StrictFilters(content_format="shorts", max_subscribers=5_000, min_views=100_000),
                budget=SearchBudget.from_depth("quick", max_results=5, max_search_requests=2),
            )
            res = discover.run_expand(cfg, client=client, cache_dir=Path(tmp), now=REF_NOW)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["mode"], "expand")
            self.assertEqual(res["seed_channel"]["channel_id"], "UC_REP_SHORTS_0000000001")
            self.assertTrue(len(res["extracted_seed_queries"]) >= 1)
            # Seed channel must be excluded from its own sibling results
            returned_ids = [c["channel"]["channel_id"] for c in res["candidates"]]
            self.assertNotIn("UC_REP_SHORTS_0000000001", returned_ids)
            self.assertIn("UC_MICRO_NEW_00000000005", returned_ids)

    def test_thumbnail_downloader_bounds_to_top_n_and_reuses_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            fetched_urls = []

            def fake_fetch(url: str, timeout: float) -> bytes:
                fetched_urls.append(url)
                return b"\xff\xd8\xff" + b"0" * 2048

            candidates = [{"best_video": {"video_id": f"vid_{i}"}} for i in range(8)]
            count1 = fetch_shortlist_thumbnails(candidates, cache_dir=Path(tmp), max_count=3, fetcher=fake_fetch)
            self.assertEqual(count1, 3)
            self.assertEqual(len(fetched_urls), 3)
            self.assertIn("thumbnail_local_path", candidates[0]["best_video"])
            self.assertNotIn("thumbnail_local_path", candidates[4]["best_video"])

            # Second call reuses existing files with 0 network calls
            count2 = fetch_shortlist_thumbnails(candidates, cache_dir=Path(tmp), max_count=3, fetcher=fake_fetch)
            self.assertEqual(count2, 3)
            self.assertEqual(len(fetched_urls), 3)

    def test_cli_ai_and_expand_shortcuts_and_automation_sort(self):
        parser = discover.build_parser()
        cfg_ai = discover.config_from_args(parser.parse_args(["ai", "--max-subs", "10000"]))
        self.assertTrue(cfg_ai.ai_focus)
        self.assertTrue(cfg_ai.strict_filters.exclude_clips_vlogs)
        self.assertEqual(cfg_ai.strict_filters.content_format, "shorts")
        self.assertEqual(cfg_ai.ranking_preferences.sort_by, "automation_signals")

        cfg_exp = discover.config_from_args(parser.parse_args(["expand", "@bouncelabsim", "--max-subs", "20000"]))
        self.assertEqual(cfg_exp.mode, "expand")
        self.assertEqual(cfg_exp.channel_target, "@bouncelabsim")
        self.assertEqual(cfg_exp.budget.max_search_requests, 3)

        # automation_signals ranking places templated non-clip ahead of clip farm
        items = [
            {
                "id": "clip",
                "best_video": {"view_count": 2_000_000},
                "metrics": {"views_to_subs_ratio": 100.0},
                "classification": "repeatable_high_performing_format",
                "deterministic_score": {"deterministic_total": 55.0, "breakdown": {"repeatability": 12.0}},
                "pipeline_signals": {"pipeline_signal_score": 1.0, "is_likely_clip_or_vlog": True},
            },
            {
                "id": "auto",
                "best_video": {"view_count": 900_000},
                "metrics": {"views_to_subs_ratio": 120.0},
                "classification": "repeatable_high_performing_format",
                "deterministic_score": {"deterministic_total": 52.0, "breakdown": {"repeatability": 11.0}},
                "pipeline_signals": {"pipeline_signal_score": 9.0, "is_likely_clip_or_vlog": False},
            },
        ]
        ranked = sort_candidates(items, RankingPreferences(sort_by="automation_signals"))
        self.assertEqual(ranked[0]["id"], "auto")

    def test_v3_code_remotion_aivideo_and_hybrid_tracks(self):
        parser = discover.build_parser()

        cfg_code = discover.config_from_args(parser.parse_args(["code", "--max-subs", "25000"]))
        self.assertEqual(cfg_code.production_track, "code")
        self.assertEqual(cfg_code.qualitative_filters.production_method, "code")
        self.assertTrue(cfg_code.strict_filters.exclude_clips_vlogs)
        q_code = discover.select_discovery_queries(cfg_code)
        self.assertEqual(len(q_code), 5)
        self.assertTrue(all(q["category"].startswith("code_archetype:") for q in q_code))

        cfg_remotion = discover.config_from_args(parser.parse_args(["remotion", "--max-subs", "25000"]))
        self.assertEqual(cfg_remotion.production_track, "remotion")
        q_rem = discover.select_discovery_queries(cfg_remotion)
        self.assertEqual(q_rem[0]["category"], "code_archetype:what_if_kinetic_motion")

        cfg_aiv = discover.config_from_args(parser.parse_args(["aivideo", "--max-subs", "10000"]))
        self.assertEqual(cfg_aiv.production_track, "aivideo")
        self.assertEqual(cfg_aiv.qualitative_filters.production_method, "ai")
        q_aiv = discover.select_discovery_queries(cfg_aiv)
        self.assertTrue(all(q["category"].startswith("aivideo_archetype:") for q in q_aiv))

        cfg_hyb = discover.config_from_args(parser.parse_args(["hybrid"]))
        self.assertEqual(cfg_hyb.production_track, "hybrid")
        q_hyb = discover.select_discovery_queries(cfg_hyb)
        self.assertTrue(any(q["category"].startswith("hybrid_code:") for q in q_hyb))
        self.assertTrue(any(q["category"].startswith("hybrid_ai:") for q in q_hyb))

    def test_niche_entry_verdict_present_across_all_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport, _ = tdp._make_mock_transport()
            client = YouTubeAPIClient(
                api_key="MOCK_KEY",
                cache=LocalCache(cache_dir=Path(tmp), enabled=False),
                quota=QuotaTracker(max_search_requests=5, max_quota_units=600),
                transport=transport,
            )

            # 1. discover
            cfg = SearchConfig(
                mode="discover",
                strict_filters=StrictFilters(content_format="shorts", max_subscribers=5_000, min_views=100_000),
                budget=SearchBudget.from_depth("quick", max_results=5, max_search_requests=2),
            )
            res_disc = discover.run_discovery(cfg, client=client, cache_dir=Path(tmp), now=REF_NOW)
            self.assertIn("niche_entry_verdict", res_disc)
            self.assertEqual(res_disc["niche_entry_verdict"]["verdict_code"], "worth_testing")
            self.assertGreaterEqual(res_disc["niche_entry_verdict"]["entry_rating_10"], 7.0)
            for cand in res_disc["candidates"]:
                self.assertIn("entry_signal", cand)
                self.assertIn("entry_rating_10", cand["entry_signal"])
                self.assertIn("verdict_ru", cand["entry_signal"])
            # Outlier candidate must be flagged not_recommended
            out_cand = next(c for c in res_disc["candidates"] if c["classification"] == "single_viral_outlier")
            self.assertEqual(out_cand["entry_signal"]["verdict_code"], "not_recommended")

            # 2. refilter (0 quota)
            res_ref = discover.run_refilter({"strict_filters": {"max_subscribers": 1_000}}, cache_dir=Path(tmp), now=REF_NOW)
            self.assertIn("niche_entry_verdict", res_ref)
            self.assertEqual(res_ref["niche_entry_verdict"]["verdict_code"], "worth_testing")

            # 3. analyze
            res_ana = discover.run_channel_analysis(
                "https://www.youtube.com/@bouncelabsim", client=client, cache_dir=Path(tmp), now=REF_NOW
            )
            self.assertIn("niche_entry_verdict", res_ana)
            self.assertIn("entry_signal", res_ana)
            self.assertEqual(res_ana["niche_entry_verdict"]["verdict_code"], "worth_testing")

            # 4. expand
            cfg_exp = SearchConfig(
                mode="expand",
                channel_target="@bouncelabsim",
                strict_filters=StrictFilters(content_format="shorts", max_subscribers=5_000, min_views=100_000),
                budget=SearchBudget.from_depth("quick", max_results=5, max_search_requests=1),
            )
            res_exp = discover.run_expand(cfg_exp, client=client, cache_dir=Path(tmp), now=REF_NOW)
            self.assertIn("niche_entry_verdict", res_exp)


if __name__ == "__main__":
    unittest.main()
