"""Unit tests for strict deterministic filters, subscriber rounding, and parsing."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest

_SCRIPTS = Path(__file__).resolve().parents[1] / "youtube-niche" / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from filters import (  # noqa: E402
    SearchConfig,
    StrictFilters,
    check_candidate_strict_filters,
    classify_video_format,
    detect_content_language,
    parse_iso_duration,
    parse_subscriber_count,
    subscriber_rounding_bounds,
    suggest_filter_relaxations,
)


REF_NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)


def _sample_video(**overrides):
    base = {
        "video_id": "v1",
        "channel_id": "c1",
        "title": "3D Simulation Test #shorts",
        "description_snippet": "Procedural physics loop #shorts",
        "published_at": "2026-11-25T12:00:00Z",
        "duration_seconds": 45,
        "format_estimate": "shorts",
        "format_confidence": "medium",
        "live_broadcast_content": "none",
        "view_count": 250_000,
        "content_language": "en",
        "default_audio_language": "en",
        "default_language": "en",
        "tags": ["shorts", "physics"],
    }
    base.update(overrides)
    return base


def _sample_channel(**overrides):
    base = {
        "channel_id": "c1",
        "title": "Test Sim",
        "published_at": "2026-10-01T12:00:00Z",
        "subscriber_count": 1_000,
        "subscriber_count_hidden": False,
        "video_count": 20,
        "view_count": 600_000,
        "country": "US",
        "default_language": "en",
    }
    base.update(overrides)
    return base


class TestParsingAndRounding(unittest.TestCase):
    def test_parse_iso_duration(self):
        self.assertEqual(parse_iso_duration("PT45S"), 45)
        self.assertEqual(parse_iso_duration("PT2M30S"), 150)
        self.assertEqual(parse_iso_duration("PT1H2M3S"), 3723)
        self.assertEqual(parse_iso_duration("P1DT1M"), 86460)
        self.assertIsNone(parse_iso_duration("INVALID"))
        self.assertIsNone(parse_iso_duration(None))

    def test_subscriber_rounding_bounds_three_sig_figs(self):
        # Exact under 1,000
        self.assertEqual(subscriber_rounding_bounds(0), (0, 0, False))
        self.assertEqual(subscriber_rounding_bounds(999), (999, 999, False))
        # 1,000..9,999 -> step 10
        self.assertEqual(subscriber_rounding_bounds(1_000), (1_000, 1_009, True))
        self.assertEqual(subscriber_rounding_bounds(4_210), (4_210, 4_219, True))
        # 10,000..99,999 -> step 100
        self.assertEqual(subscriber_rounding_bounds(50_000), (50_000, 50_099, True))
        # 100,000..999,999 -> step 1,000
        self.assertEqual(subscriber_rounding_bounds(125_000), (125_000, 125_999, True))
        # >= 1,000,000 -> step 10,000
        self.assertEqual(subscriber_rounding_bounds(1_250_000), (1_250_000, 1_259_999, True))

    def test_hidden_subscribers_never_treated_as_zero(self):
        subs, hidden = parse_subscriber_count({"hiddenSubscriberCount": True})
        self.assertIsNone(subs)
        self.assertTrue(hidden)

        subs_missing, hidden_missing = parse_subscriber_count({"hiddenSubscriberCount": False})
        self.assertIsNone(subs_missing)
        self.assertFalse(hidden_missing)

        subs_zero, hidden_zero = parse_subscriber_count(
            {"hiddenSubscriberCount": False, "subscriberCount": "0"}
        )
        self.assertEqual(subs_zero, 0)
        self.assertFalse(hidden_zero)

    def test_format_classification_respects_180s_shorts_rule_and_live(self):
        self.assertEqual(classify_video_format(45, "Test #shorts"), ("shorts", "medium"))
        self.assertEqual(classify_video_format(150, "2.5 min clip #shorts"), ("shorts", "medium"))
        self.assertEqual(classify_video_format(150, "2.5 min clip"), ("shorts", "low"))
        self.assertEqual(classify_video_format(181, "3m1s video"), ("long", "high"))
        self.assertEqual(classify_video_format(60, "Live stream", live_broadcast_content="live"), ("live", "high"))

    def test_language_distinguished_from_channel_country(self):
        # Channel country is DE, but video audio is en-US -> language must be 'en', never 'de'
        vid = _sample_video(default_audio_language="en-US", default_language=None)
        ch = _sample_channel(country="DE", default_language=None)
        lang, src = detect_content_language(vid, ch)
        self.assertEqual(lang, "en")
        self.assertEqual(src, "api_audio_language")

        # Cyrillic script heuristic when API language tags omitted
        ru_vid = _sample_video(
            title="Как устроен двигатель в 3D анимации",
            description_snippet="",
            default_audio_language=None,
            default_language=None,
        )
        ru_ch = _sample_channel(country="US", default_language=None)
        lang_ru, src_ru = detect_content_language(ru_vid, ru_ch)
        self.assertEqual(lang_ru, "ru")
        self.assertEqual(src_ru, "script_heuristic_cyrillic")


class TestStrictFilters(unittest.TestCase):
    def test_subscriber_thresholds_and_strict_enforcement(self):
        sf = StrictFilters(content_format="shorts", max_subscribers=1_000, min_views=100_000)

        passed_exact, reasons = check_candidate_strict_filters(
            _sample_video(), _sample_channel(subscriber_count=1_000), sf, now=REF_NOW
        )
        self.assertTrue(passed_exact)
        self.assertEqual(reasons, [])

        # Never include a channel reported above strict max_subscribers
        passed_over, reasons_over = check_candidate_strict_filters(
            _sample_video(), _sample_channel(subscriber_count=1_010), sf, now=REF_NOW
        )
        self.assertFalse(passed_over)
        self.assertTrue(any(r.startswith("subscribers_above_max") for r in reasons_over))

    def test_custom_subscriber_range(self):
        sf = StrictFilters(content_format="shorts", min_subscribers=500, max_subscribers=5_000)

        ok_mid, _ = check_candidate_strict_filters(
            _sample_video(), _sample_channel(subscriber_count=2_400), sf, now=REF_NOW
        )
        self.assertTrue(ok_mid)

        ok_low, r_low = check_candidate_strict_filters(
            _sample_video(), _sample_channel(subscriber_count=450), sf, now=REF_NOW
        )
        self.assertFalse(ok_low)
        self.assertTrue(any(r.startswith("subscribers_below_min") for r in r_low))

        ok_high, r_high = check_candidate_strict_filters(
            _sample_video(), _sample_channel(subscriber_count=5_010), sf, now=REF_NOW
        )
        self.assertFalse(ok_high)
        self.assertTrue(any(r.startswith("subscribers_above_max") for r in r_high))

        # Invalid range raises ValueError
        with self.assertRaises(ValueError):
            StrictFilters(min_subscribers=10_000, max_subscribers=1_000).validate()

    def test_hidden_subscribers_excluded_under_limits_allowed_when_unlimited(self):
        hidden_ch = _sample_channel(subscriber_count=None, subscriber_count_hidden=True)

        # With max_subscribers set -> strictly excluded
        sf_capped = StrictFilters(content_format="shorts", max_subscribers=5_000)
        passed, reasons = check_candidate_strict_filters(_sample_video(), hidden_ch, sf_capped, now=REF_NOW)
        self.assertFalse(passed)
        self.assertIn("subscriber_count_hidden", reasons)

        # With no subscriber limits -> allowed
        sf_unlimited = StrictFilters(content_format="shorts", min_subscribers=None, max_subscribers=None)
        passed_unlim, _ = check_candidate_strict_filters(_sample_video(), hidden_ch, sf_unlimited, now=REF_NOW)
        self.assertTrue(passed_unlim)

        # Explicitly opted-in allow_hidden_subscribers -> allowed
        sf_optin = StrictFilters(
            content_format="shorts", max_subscribers=5_000, allow_hidden_subscribers=True
        )
        passed_optin, _ = check_candidate_strict_filters(_sample_video(), hidden_ch, sf_optin, now=REF_NOW)
        self.assertTrue(passed_optin)

    def test_video_view_thresholds_and_format_defaults(self):
        # Default min views: 100K for Shorts, 50K for Long-form
        sf_all = StrictFilters(content_format="all", min_views=None)
        passed_short_low, r_short = check_candidate_strict_filters(
            _sample_video(format_estimate="shorts", view_count=75_000),
            _sample_channel(),
            sf_all,
            now=REF_NOW,
        )
        self.assertFalse(passed_short_low)
        self.assertTrue(any(r.startswith("views_below_min") for r in r_short))

        passed_long_ok, _ = check_candidate_strict_filters(
            _sample_video(format_estimate="long", duration_seconds=600, view_count=75_000),
            _sample_channel(),
            sf_all,
            now=REF_NOW,
        )
        self.assertTrue(passed_long_ok)

        # Custom min and max views
        sf_range = StrictFilters(content_format="shorts", min_views=100_000, max_views=500_000)
        passed_above, r_above = check_candidate_strict_filters(
            _sample_video(view_count=800_000), _sample_channel(), sf_range, now=REF_NOW
        )
        self.assertFalse(passed_above)
        self.assertTrue(any(r.startswith("views_above_max") for r in r_above))

    def test_channel_age_and_custom_creation_date_range(self):
        sf_90d = StrictFilters(content_format="shorts", channel_age_max_days=90)
        ok_young, _ = check_candidate_strict_filters(
            _sample_video(), _sample_channel(published_at="2026-10-01T00:00:00Z"), sf_90d, now=REF_NOW
        )
        self.assertTrue(ok_young)

        ok_old, r_old = check_candidate_strict_filters(
            _sample_video(), _sample_channel(published_at="2026-01-01T00:00:00Z"), sf_90d, now=REF_NOW
        )
        self.assertFalse(ok_old)
        self.assertIn("channel_older_than_limit", r_old)

        sf_custom = StrictFilters(
            content_format="shorts",
            channel_created_after="2025-01-01",
            channel_created_before="2025-12-31",
        )
        ok_in, _ = check_candidate_strict_filters(
            _sample_video(), _sample_channel(published_at="2025-06-15T00:00:00Z"), sf_custom, now=REF_NOW
        )
        self.assertTrue(ok_in)
        ok_out, r_out = check_candidate_strict_filters(
            _sample_video(), _sample_channel(published_at="2026-02-01T00:00:00Z"), sf_custom, now=REF_NOW
        )
        self.assertFalse(ok_out)
        self.assertIn("channel_newer_than_limit", r_out)

    def test_video_publication_date_filters(self):
        sf_14d = StrictFilters(content_format="shorts", published_within_days=14)
        ok_recent, _ = check_candidate_strict_filters(
            _sample_video(published_at="2026-11-25T12:00:00Z"), _sample_channel(), sf_14d, now=REF_NOW
        )
        self.assertTrue(ok_recent)

        ok_stale, r_stale = check_candidate_strict_filters(
            _sample_video(published_at="2026-11-01T12:00:00Z"), _sample_channel(), sf_14d, now=REF_NOW
        )
        self.assertFalse(ok_stale)
        self.assertIn("video_too_old", r_stale)

        # Custom date range
        sf_window = StrictFilters(
            content_format="shorts",
            published_within_days=None,
            published_after="2026-10-01",
            published_before="2026-10-31",
        )
        ok_oct, _ = check_candidate_strict_filters(
            _sample_video(published_at="2026-10-15T08:00:00Z"), _sample_channel(), sf_window, now=REF_NOW
        )
        self.assertTrue(ok_oct)
        ok_nov, r_nov = check_candidate_strict_filters(
            _sample_video(published_at="2026-11-05T08:00:00Z"), _sample_channel(), sf_window, now=REF_NOW
        )
        self.assertFalse(ok_nov)
        self.assertIn("video_after_window", r_nov)

    def test_channel_video_count_filters(self):
        sf = StrictFilters(content_format="shorts", min_channel_videos=5, max_channel_videos=30)
        ok_mid, _ = check_candidate_strict_filters(
            _sample_video(), _sample_channel(video_count=18), sf, now=REF_NOW
        )
        self.assertTrue(ok_mid)

        ok_low, r_low = check_candidate_strict_filters(
            _sample_video(), _sample_channel(video_count=3), sf, now=REF_NOW
        )
        self.assertFalse(ok_low)
        self.assertTrue(any(r.startswith("channel_videos_below_min") for r in r_low))

        ok_high, r_high = check_candidate_strict_filters(
            _sample_video(), _sample_channel(video_count=55), sf, now=REF_NOW
        )
        self.assertFalse(ok_high)
        self.assertTrue(any(r.startswith("channel_videos_above_max") for r in r_high))

    def test_combined_filters_and_post_validation_metrics(self):
        sf = StrictFilters(
            content_format="shorts",
            min_subscribers=200,
            max_subscribers=5_000,
            min_views=200_000,
            channel_age_max_days=180,
            published_within_days=30,
            max_channel_videos=30,
            content_language="en",
            min_views_to_subs_ratio=50.0,
            min_avg_views_per_day=10_000.0,
            min_successful_recent_uploads=3,
            min_median_recent_views=150_000,
        )
        passed_all, reasons = check_candidate_strict_filters(
            _sample_video(view_count=400_000, published_at="2026-11-28T12:00:00Z"),
            _sample_channel(subscriber_count=2_000, video_count=14),
            sf,
            now=REF_NOW,
            post_validation_metrics={
                "successful_recent_uploads_count": 4,
                "median_recent_views": 220_000,
            },
        )
        self.assertTrue(passed_all)
        self.assertEqual(reasons, [])

        # Fail post-validation repeatability threshold
        failed_rep, rep_reasons = check_candidate_strict_filters(
            _sample_video(view_count=400_000, published_at="2026-11-28T12:00:00Z"),
            _sample_channel(subscriber_count=2_000, video_count=14),
            sf,
            now=REF_NOW,
            post_validation_metrics={
                "successful_recent_uploads_count": 1,
                "median_recent_views": 12_000,
            },
        )
        self.assertFalse(failed_rep)
        self.assertTrue(any(r.startswith("successful_uploads_below_min") for r in rep_reasons))
        self.assertTrue(any(r.startswith("median_recent_views_below_min") for r in rep_reasons))

    def test_config_with_updates_and_relaxation_suggestions(self):
        cfg = SearchConfig()
        updated = cfg.with_updates({"strict_filters": {"max_subscribers": 1_000, "min_views": 1_000_000}})
        self.assertEqual(updated.strict_filters.max_subscribers, 1_000)
        self.assertEqual(updated.strict_filters.min_views, 1_000_000)
        # Original config remains untouched
        self.assertEqual(cfg.strict_filters.max_subscribers, 50_000)

        suggestions = suggest_filter_relaxations(
            {"subscribers_above_max:4200>1000": 15, "views_below_min:80000<1000000": 8},
            updated.strict_filters,
        )
        self.assertTrue(any("max subscribers" in s.lower() for s in suggestions))
        self.assertTrue(any("minimum views" in s.lower() for s in suggestions))


if __name__ == "__main__":
    unittest.main()
