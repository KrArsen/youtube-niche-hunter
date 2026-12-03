"""Unit tests for breakout metrics, viral outlier detection, repeatability, and scoring."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest

_SCRIPTS = Path(__file__).resolve().parents[1] / "youtube-niche" / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from filters import RankingPreferences  # noqa: E402
from scoring import (  # noqa: E402
    analyze_recent_uploads,
    classify_channel_pattern,
    combine_opportunity_score,
    compute_deterministic_score,
    compute_snapshot_delta,
    compute_video_metrics,
    sort_candidates,
)


REF_NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)


class TestBreakoutMetrics(unittest.TestCase):
    def test_views_to_subs_and_lifetime_avg_views_per_day(self):
        video = {
            "video_id": "v1",
            "view_count": 500_000,
            "published_at": "2026-11-23T12:00:00Z",  # 10 days ago
            "format_estimate": "shorts",
        }
        channel = {
            "subscriber_count": 2_500,
            "subscriber_count_hidden": False,
            "published_at": "2026-10-04T12:00:00Z",  # 60 days ago
        }
        m = compute_video_metrics(video, channel, now=REF_NOW)
        self.assertEqual(m["views_to_subs_ratio"], 200.0)
        self.assertEqual(m["video_age_days"], 10.0)
        self.assertEqual(m["avg_views_per_day_since_pub"], 50_000.0)
        self.assertEqual(m["channel_age_days"], 60)
        self.assertEqual(m["subscriber_count_bounds"], [2_500, 2_509])
        self.assertTrue(m["subscriber_count_is_rounded"])
        self.assertIn("not live velocity", m["avg_views_per_day_note"].lower())

    def test_zero_and_hidden_subscribers_do_not_divide_by_zero(self):
        video = {"video_id": "v1", "view_count": 120_000, "published_at": "2026-12-01T12:00:00Z"}

        zero_ch = {"subscriber_count": 0, "subscriber_count_hidden": False, "published_at": "2026-11-30T00:00:00Z"}
        m_zero = compute_video_metrics(video, zero_ch, now=REF_NOW)
        self.assertIsNone(m_zero["views_to_subs_ratio"])
        self.assertIn("0 reported subscribers", m_zero["views_to_subs_ratio_note"])

        hid_ch = {"subscriber_count": None, "subscriber_count_hidden": True, "published_at": "2026-11-30T00:00:00Z"}
        m_hid = compute_video_metrics(video, hid_ch, now=REF_NOW)
        self.assertIsNone(m_hid["views_to_subs_ratio"])
        self.assertIn("hidden", m_hid["views_to_subs_ratio_note"])

    def test_niche_pivot_detected_on_older_channel(self):
        # Channel created in 2021, but recent uploads restarted after a 200-day hiatus
        recent = [
            {"view_count": 400_000, "published_at": "2026-11-28T00:00:00Z", "format_estimate": "shorts"},
            {"view_count": 320_000, "published_at": "2026-11-20T00:00:00Z", "format_estimate": "shorts"},
            {"view_count": 1_200, "published_at": "2026-03-01T00:00:00Z", "format_estimate": "shorts"},
        ]
        rep = analyze_recent_uploads(
            recent,
            target_format="shorts",
            success_view_threshold=100_000,
            channel_published_at="2021-05-01T00:00:00Z",
            now=REF_NOW,
        )
        self.assertTrue(rep["possible_niche_pivot"])
        self.assertEqual(rep["recent_strategy_start_date"], "2026-11-20")
        self.assertIsNotNone(rep["niche_pivot_note"])


class TestOutlierDetectionAndRanking(unittest.TestCase):
    def test_distinguishes_all_four_channel_classifications(self):
        # 1. Single viral outlier
        out_ch = {"subscriber_count": 3_000, "subscriber_count_hidden": False, "published_at": "2025-01-01T00:00:00Z"}
        out_v = {"video_id": "o1", "view_count": 1_800_000, "published_at": "2026-11-26T00:00:00Z", "format_estimate": "shorts"}
        out_recent = [
            {"view_count": 1_800_000, "published_at": "2026-11-26T00:00:00Z", "format_estimate": "shorts"},
            {"view_count": 4_000, "published_at": "2026-11-20T00:00:00Z", "format_estimate": "shorts"},
            {"view_count": 3_200, "published_at": "2026-11-15T00:00:00Z", "format_estimate": "shorts"},
            {"view_count": 2_800, "published_at": "2026-11-10T00:00:00Z", "format_estimate": "shorts"},
        ]
        out_vm = compute_video_metrics(out_v, out_ch, now=REF_NOW)
        out_rm = analyze_recent_uploads(out_recent, target_format="shorts", success_view_threshold=100_000, now=REF_NOW)
        cls_out, _ = classify_channel_pattern(out_ch, out_v, out_vm, out_rm)
        self.assertEqual(cls_out, "single_viral_outlier")
        self.assertGreater(out_rm["top_video_view_share"], 0.9)

        # 2. Repeatable high-performing format
        rep_ch = {"subscriber_count": 4_200, "subscriber_count_hidden": False, "published_at": "2026-08-15T00:00:00Z"}
        rep_v = {"video_id": "r1", "view_count": 1_450_000, "published_at": "2026-11-25T00:00:00Z", "format_estimate": "shorts"}
        rep_recent = [
            {"view_count": 1_450_000, "published_at": "2026-11-25T00:00:00Z", "format_estimate": "shorts"},
            {"view_count": 890_000, "published_at": "2026-11-20T00:00:00Z", "format_estimate": "shorts"},
            {"view_count": 620_000, "published_at": "2026-11-15T00:00:00Z", "format_estimate": "shorts"},
            {"view_count": 510_000, "published_at": "2026-11-10T00:00:00Z", "format_estimate": "shorts"},
        ]
        rep_vm = compute_video_metrics(rep_v, rep_ch, now=REF_NOW)
        rep_rm = analyze_recent_uploads(rep_recent, target_format="shorts", success_view_threshold=100_000, now=REF_NOW)
        cls_rep, _ = classify_channel_pattern(rep_ch, rep_v, rep_vm, rep_rm)
        self.assertEqual(cls_rep, "repeatable_high_performing_format")
        self.assertLess(rep_rm["top_video_view_share"], 0.5)

        # 3. Emerging breakout channel (2 hits on fresh channel)
        em_ch = {"subscriber_count": 900, "subscriber_count_hidden": False, "published_at": "2026-11-01T00:00:00Z"}
        em_v = {"video_id": "e1", "view_count": 420_000, "published_at": "2026-11-29T00:00:00Z", "format_estimate": "shorts"}
        em_recent = [
            {"view_count": 420_000, "published_at": "2026-11-29T00:00:00Z", "format_estimate": "shorts"},
            {"view_count": 180_000, "published_at": "2026-11-22T00:00:00Z", "format_estimate": "shorts"},
        ]
        em_vm = compute_video_metrics(em_v, em_ch, now=REF_NOW)
        em_rm = analyze_recent_uploads(em_recent, target_format="shorts", success_view_threshold=100_000, now=REF_NOW)
        cls_em, _ = classify_channel_pattern(em_ch, em_v, em_vm, em_rm)
        self.assertEqual(cls_em, "emerging_breakout_channel")

        # 4. Established channel
        est_ch = {"subscriber_count": 450_000, "subscriber_count_hidden": False, "published_at": "2019-05-10T00:00:00Z"}
        est_v = {"video_id": "s1", "view_count": 400_000, "published_at": "2026-11-25T00:00:00Z", "format_estimate": "long"}
        est_vm = compute_video_metrics(est_v, est_ch, now=REF_NOW)
        cls_est, _ = classify_channel_pattern(est_ch, est_v, est_vm, None)
        self.assertEqual(cls_est, "established_channel")

        # Repeatable format must outrank single viral outlier even when outlier has slightly more top-video views
        s_out = compute_deterministic_score(out_ch, out_v, out_vm, out_rm, cls_out)
        s_rep = compute_deterministic_score(rep_ch, rep_v, rep_vm, rep_rm, cls_rep)
        self.assertGreater(s_rep["deterministic_total"], s_out["deterministic_total"])
        self.assertGreater(s_rep["breakdown"]["repeatability"], s_out["breakdown"]["repeatability"])

        # 5. Viral hit pushed out of newest 15 uploads by frequent low-view uploads -> still single_viral_outlier
        stale_hit_recent = [
            {"view_count": 900, "published_at": "2026-12-01T00:00:00Z", "format_estimate": "shorts"},
            {"view_count": 1_100, "published_at": "2026-11-30T00:00:00Z", "format_estimate": "shorts"},
            {"view_count": 650, "published_at": "2026-11-29T00:00:00Z", "format_estimate": "shorts"},
            {"view_count": 1_200, "published_at": "2026-11-28T00:00:00Z", "format_estimate": "shorts"},
        ]
        stale_rm = analyze_recent_uploads(
            stale_hit_recent, target_format="shorts", success_view_threshold=100_000, now=REF_NOW
        )
        cls_stale, stale_reason = classify_channel_pattern(out_ch, out_v, out_vm, stale_rm)
        self.assertEqual(cls_stale, "single_viral_outlier")
        self.assertIn("not repeated", stale_reason.lower())

        ranked = sort_candidates(
            [
                {"id": "outlier", "best_video": out_v, "metrics": out_vm, "repeatability": out_rm, "classification": cls_out, "deterministic_score": s_out},
                {"id": "repeatable", "best_video": rep_v, "metrics": rep_vm, "repeatability": rep_rm, "classification": cls_rep, "deterministic_score": s_rep},
            ],
            RankingPreferences(),
        )
        self.assertEqual(ranked[0]["id"], "repeatable")

    def test_shorts_and_long_form_scored_with_separate_benchmarks(self):
        ch = {"subscriber_count": 5_000, "subscriber_count_hidden": False, "published_at": "2026-06-01T00:00:00Z"}
        v_short = {"video_id": "vs", "view_count": 150_000, "published_at": "2026-11-23T12:00:00Z", "format_estimate": "shorts"}
        v_long = {"video_id": "vl", "view_count": 150_000, "published_at": "2026-11-23T12:00:00Z", "format_estimate": "long"}

        ms = compute_video_metrics(v_short, ch, now=REF_NOW)
        ml = compute_video_metrics(v_long, ch, now=REF_NOW)
        sc_short = compute_deterministic_score(ch, v_short, ms, None, "emerging_breakout_channel")
        sc_long = compute_deterministic_score(ch, v_long, ml, None, "emerging_breakout_channel")

        # 150K views / 5K subs (30x) is substantially stronger for long-form than for Shorts
        self.assertGreater(
            sc_long["breakdown"]["breakout_performance"],
            sc_short["breakdown"]["breakout_performance"],
        )

    def test_combine_opportunity_score_bounds_and_metadata_confidence_cap(self):
        det = {
            "deterministic_total": 52.5,
            "breakdown": {"breakout_performance": 25.0, "recent_performance": 16.0, "repeatability": 11.5},
            "data_confidence": "High",
        }
        meta_combined = combine_opportunity_score(det, 22.0, 8.0, metadata_only=True)
        self.assertEqual(meta_combined["opportunity_score"], 82.5)
        self.assertEqual(meta_combined["deterministic_subtotal"], 52.5)
        self.assertEqual(meta_combined["qualitative_subtotal"], 30.0)
        # Metadata-only must downgrade High -> Medium
        self.assertEqual(meta_combined["confidence"], "Medium")
        self.assertEqual(meta_combined["analysis_basis"], "metadata_only")

        # Clamps out-of-range qualitative values safely
        clamped = combine_opportunity_score(det, 99.0, 50.0, metadata_only=False)
        self.assertEqual(clamped["qualitative_subtotal"], 35.0)
        self.assertEqual(clamped["opportunity_score"], 87.5)
        self.assertEqual(clamped["confidence"], "High")

    def test_snapshot_delta_never_fabricates_without_prior_observation(self):
        curr = {
            "observed_at": "2026-12-03T12:00:00Z",
            "subscriber_count": 4_500,
            "channel_view_count": 4_200_000,
            "top_video_id": "vid_rep_001",
            "top_video_views": 1_650_000,
        }
        self.assertIsNone(compute_snapshot_delta(None, curr))

        prev = {
            "observed_at": "2026-12-01T12:00:00Z",  # 48h earlier
            "subscriber_count": 4_200,
            "channel_view_count": 3_950_000,
            "top_video_id": "vid_rep_001",
            "top_video_views": 1_450_000,
        }
        delta = compute_snapshot_delta(prev, curr)
        self.assertIsNotNone(delta)
        self.assertEqual(delta["hours_elapsed"], 48.0)
        self.assertEqual(delta["delta_subscribers"], 300)
        self.assertEqual(delta["delta_channel_views"], 250_000)
        self.assertEqual(delta["delta_top_video_views"], 200_000)
        self.assertEqual(delta["observed_top_video_views_per_day"], 100_000.0)


if __name__ == "__main__":
    unittest.main()
