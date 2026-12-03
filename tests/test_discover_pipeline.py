"""End-to-end mocked pipeline tests for discovery, deduplication, refilter, empty results, and analysis."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from urllib import parse as urlparse

_SCRIPTS = Path(__file__).resolve().parents[1] / "youtube-niche" / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import discover  # noqa: E402
from filters import SearchBudget, SearchConfig, StrictFilters  # noqa: E402
from storage import LocalCache  # noqa: E402
from youtube_api import QuotaTracker, YouTubeAPIClient  # noqa: E402


FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
REF_NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)


def _load_fixture(name: str):
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _make_mock_transport(*, empty_search: bool = False, search_error_status: int | None = None):
    search_data = _load_fixture("sample_search_response.json")
    videos_data = _load_fixture("sample_videos_response.json")["items"]
    channels_data = _load_fixture("sample_channels_response.json")["items"]
    playlists_data = _load_fixture("sample_playlist_items_response.json")

    videos_by_id = {v["id"]: v for v in videos_data}
    channels_by_id = {c["id"]: c for c in channels_data}
    channels_by_handle = {
        c["snippet"]["customUrl"].lower(): c
        for c in channels_data
        if c.get("snippet", {}).get("customUrl")
    }

    call_log = []

    def transport(url: str, timeout: float):
        parsed = urlparse.urlparse(url)
        endpoint = parsed.path.rsplit("/", 1)[-1]
        qs = urlparse.parse_qs(parsed.query)
        call_log.append((endpoint, {k: v[0] for k, v in qs.items() if k != "key"}))

        if endpoint == "search":
            if search_error_status is not None:
                return (
                    search_error_status,
                    json.dumps(
                        {
                            "error": {
                                "code": search_error_status,
                                "message": "Quota exceeded",
                                "errors": [{"reason": "quotaExceeded"}],
                            }
                        }
                    ),
                )
            if empty_search:
                return (200, json.dumps({"items": []}))
            return (200, json.dumps(search_data))

        if endpoint == "videos":
            ids = qs.get("id", [""])[0].split(",")
            items = [videos_by_id[i] for i in ids if i in videos_by_id]
            return (200, json.dumps({"items": items}))

        if endpoint == "channels":
            if "forHandle" in qs:
                handle = qs["forHandle"][0].lower()
                item = channels_by_handle.get(handle)
                return (200, json.dumps({"items": [item] if item else []}))
            ids = qs.get("id", [""])[0].split(",")
            items = [channels_by_id[i] for i in ids if i in channels_by_id]
            return (200, json.dumps({"items": items}))

        if endpoint == "playlistItems":
            pl_id = qs.get("playlistId", [""])[0]
            return (200, json.dumps(playlists_data.get(pl_id, {"items": []})))

        return (404, json.dumps({"error": {"message": "Unknown endpoint"}}))

    return transport, call_log


class TestDiscoveryPipeline(unittest.TestCase):
    def test_full_shorts_discovery_deduplicates_filters_and_ranks_repeatable_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport, _ = _make_mock_transport()
            cache = LocalCache(cache_dir=Path(tmp), enabled=True)
            quota = QuotaTracker(max_search_requests=3, max_quota_units=500)
            client = YouTubeAPIClient(api_key="MOCK_KEY", cache=cache, quota=quota, transport=transport)

            cfg = SearchConfig(
                mode="discover",
                strict_filters=StrictFilters(
                    content_format="shorts",
                    max_subscribers=5_000,
                    min_views=100_000,
                    published_within_days=30,
                ),
                budget=SearchBudget.from_depth("quick", max_results=5, max_search_requests=3),
            )
            result = discover.run_discovery(
                cfg, client=client, cache_dir=Path(tmp), save_snapshot=True, now=REF_NOW
            )

            self.assertEqual(result["status"], "ok")
            candidates = result["candidates"]
            channel_ids = [c["channel"]["channel_id"] for c in candidates]

            # Must strictly exclude established 450K channel, hidden-subs channel, and long-form channel
            self.assertNotIn("UC_BIG_ESTABLISHED_00003", channel_ids)
            self.assertNotIn("UC_HIDDEN_SUBS_000000004", channel_ids)
            self.assertNotIn("UC_LONG_EDUC_00000000006", channel_ids)

            # Must deduplicate UC_REP_SHORTS_0000000001 (appeared twice in search results)
            self.assertEqual(len(channel_ids), len(set(channel_ids)))
            self.assertEqual(len(candidates), 3)

            # Single viral outlier must be ranked BELOW repeatable channels
            classifications = {c["channel"]["channel_id"]: c["classification"] for c in candidates}
            self.assertEqual(classifications["UC_REP_SHORTS_0000000001"], "repeatable_high_performing_format")
            self.assertEqual(classifications["UC_MICRO_NEW_00000000005"], "repeatable_high_performing_format")
            self.assertEqual(classifications["UC_OUTLIER_0000000000002"], "single_viral_outlier")
            self.assertEqual(candidates[-1]["channel"]["channel_id"], "UC_OUTLIER_0000000000002")

            # Verify dedup match counter on UC_REP_SHORTS_0000000001
            rep_entry = next(c for c in candidates if c["channel"]["channel_id"] == "UC_REP_SHORTS_0000000001")
            self.assertEqual(rep_entry["matched_videos_in_discovery"], 2)
            self.assertEqual(rep_entry["best_video"]["video_id"], "vid_rep_001")

    def test_followup_refilter_reuses_session_at_zero_quota_and_never_relaxes_strict_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport, _ = _make_mock_transport()
            cache = LocalCache(cache_dir=Path(tmp), enabled=True)
            quota = QuotaTracker(max_search_requests=2, max_quota_units=400)
            client = YouTubeAPIClient(api_key="MOCK_KEY", cache=cache, quota=quota, transport=transport)

            cfg = SearchConfig(
                mode="discover",
                strict_filters=StrictFilters(content_format="shorts", max_subscribers=5_000, min_views=100_000),
                budget=SearchBudget.from_depth("quick", max_results=5, max_search_requests=2),
            )
            discover.run_discovery(cfg, client=client, cache_dir=Path(tmp), now=REF_NOW)

            # Follow-up 1: "Теперь ищи каналы до 1000 подписчиков." -> 0 quota!
            res_1k = discover.run_refilter(
                {"strict_filters": {"max_subscribers": 1_000}},
                cache_dir=Path(tmp),
                now=REF_NOW,
            )
            self.assertEqual(res_1k["status"], "ok")
            self.assertTrue(res_1k["reused_session"])
            self.assertEqual(res_1k["budget"]["quota_units_used"], 0)
            # Only UC_MICRO_NEW_00000000005 (860 subs) qualifies!
            self.assertEqual(len(res_1k["candidates"]), 1)
            self.assertEqual(res_1k["candidates"][0]["channel"]["channel_id"], "UC_MICRO_NEW_00000000005")
            self.assertLessEqual(res_1k["candidates"][0]["channel"]["subscriber_count"], 1_000)
            # Since fewer than 5 requested, concrete relaxation suggestions are returned (strict filter NOT relaxed!)
            self.assertTrue(res_1k["needs_more_discovery"])
            self.assertTrue(len(res_1k["relaxation_suggestions"]) >= 1)

            # Follow-up 2: "Увеличь минимальные просмотры до 1.5 млн" (on top of max_subs=1000 -> 0 matches!)
            res_strict_empty = discover.run_refilter(
                {"strict_filters": {"min_views": 1_500_000}},
                cache_dir=Path(tmp),
                now=REF_NOW,
            )
            self.assertEqual(res_strict_empty["candidates"], [])
            self.assertTrue(len(res_strict_empty["relaxation_suggestions"]) >= 1)

            # Follow-up 3: "Покажи только каналы, созданные за последние 60 дней" + max_subs=5000 + min_views=1M
            res_age = discover.run_refilter(
                {
                    "strict_filters": {
                        "max_subscribers": 5_000,
                        "min_views": 1_000_000,
                        "channel_age_max_days": 60,
                    }
                },
                cache_dir=Path(tmp),
                now=REF_NOW,
            )
            # UC_MICRO_NEW created 2026-10-15 (~49 days old, 1.15M views) passes; UC_REP created Aug 15 (~110d) excluded
            self.assertEqual(len(res_age["candidates"]), 1)
            self.assertEqual(res_age["candidates"][0]["channel"]["channel_id"], "UC_MICRO_NEW_00000000005")

    def test_empty_search_results_handled_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport, _ = _make_mock_transport(empty_search=True)
            client = YouTubeAPIClient(
                api_key="MOCK_KEY",
                cache=LocalCache(cache_dir=Path(tmp), enabled=False),
                quota=QuotaTracker(max_search_requests=2, max_quota_units=300),
                transport=transport,
            )
            cfg = SearchConfig(
                mode="niche",
                topic="ultra rare nonexistent niche",
                budget=SearchBudget.from_depth("quick", max_results=5, max_search_requests=2),
            )
            res = discover.run_discovery(cfg, client=client, cache_dir=Path(tmp), now=REF_NOW)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["candidates"], [])
            self.assertEqual(res["stats"]["discovered_videos"], 0)
            self.assertTrue(len(res["relaxation_suggestions"]) >= 1)

    def test_api_quota_exceeded_error_reported_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport, _ = _make_mock_transport(search_error_status=403)
            client = YouTubeAPIClient(
                api_key="MOCK_KEY",
                cache=LocalCache(cache_dir=Path(tmp), enabled=False),
                quota=QuotaTracker(max_search_requests=5, max_quota_units=600),
                transport=transport,
            )
            cfg = SearchConfig(mode="discover", budget=SearchBudget.from_depth("quick", max_search_requests=5))
            res = discover.run_discovery(cfg, client=client, cache_dir=Path(tmp), now=REF_NOW)
            self.assertEqual(res["status"], "error")
            self.assertTrue(res["api_error"]["is_quota_exceeded"])
            # Stops immediately after first 403 quotaExceeded instead of hammering API 5 times
            self.assertEqual(res["budget"]["failed_requests"], 1)

    def test_budget_exhausted_reports_budget_limited_not_zero_channels(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport, _ = _make_mock_transport()
            # Tiny quota budget (105 units): allows 1 search (100) + videos/channels/playlists hits cap
            client = YouTubeAPIClient(
                api_key="MOCK_KEY",
                cache=LocalCache(cache_dir=Path(tmp), enabled=False),
                quota=QuotaTracker(max_search_requests=1, max_quota_units=105),
                transport=transport,
            )
            cfg = SearchConfig(
                mode="discover",
                strict_filters=StrictFilters(content_format="shorts", max_subscribers=5_000),
                budget=SearchBudget.from_depth("quick", max_results=5, max_search_requests=5, max_quota_units=105),
            )
            res = discover.run_discovery(cfg, client=client, cache_dir=Path(tmp), now=REF_NOW)
            self.assertTrue(res["budget"]["budget_exhausted"])
            self.assertEqual(res["status"], "budget_limited")

    def test_direct_channel_analysis_by_handle_and_not_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport, _ = _make_mock_transport()
            client = YouTubeAPIClient(
                api_key="MOCK_KEY",
                cache=LocalCache(cache_dir=Path(tmp), enabled=False),
                quota=QuotaTracker(max_search_requests=1, max_quota_units=120),
                transport=transport,
            )
            res = discover.run_channel_analysis(
                "https://www.youtube.com/@bouncelabsim",
                client=client,
                cache_dir=Path(tmp),
                now=REF_NOW,
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["channel"]["channel_id"], "UC_REP_SHORTS_0000000001")
            self.assertEqual(res["classification"], "repeatable_high_performing_format")
            # Channels.list (1) + playlistItems.list (1) + videos.list (1) = 3 quota units!
            self.assertEqual(res["budget"]["quota_units_used"], 3)

            res_missing = discover.run_channel_analysis(
                "UC_DOES_NOT_EXIST_000000",
                client=client,
                cache_dir=Path(tmp),
                now=REF_NOW,
            )
            self.assertEqual(res_missing["status"], "error")
            self.assertEqual(res_missing["error_code"], "CHANNEL_NOT_FOUND")

    def test_automatic_query_selection_includes_exploratory_and_rotates(self):
        cfg_a = SearchConfig(mode="discover", strict_filters=StrictFilters(content_format="shorts"))
        q_a = discover.select_discovery_queries(cfg_a)
        self.assertEqual(len(q_a), 5)
        self.assertTrue(any(q["category"].startswith("exploratory:") for q in q_a))

        cfg_b = SearchConfig(
            mode="discover",
            strict_filters=StrictFilters(content_format="shorts"),
            budget=SearchBudget.from_depth("quick", query_offset=5),
        )
        q_b = discover.select_discovery_queries(cfg_b)
        self.assertEqual(len(q_b), 5)
        self.assertNotEqual([x["query"] for x in q_a], [x["query"] for x in q_b])

    def test_cli_shortcut_parsing(self):
        parser = discover.build_parser()
        cfg_shorts = discover.config_from_args(
            parser.parse_args(["shorts", "--max-subs", "5000", "--min-views", "1000000"])
        )
        self.assertEqual(cfg_shorts.mode, "discover")
        self.assertEqual(cfg_shorts.strict_filters.content_format, "shorts")
        self.assertEqual(cfg_shorts.strict_filters.max_subscribers, 5_000)
        self.assertEqual(cfg_shorts.strict_filters.min_views, 1_000_000)

        cfg_topic = discover.config_from_args(parser.parse_args(["roblox", "--max-subs", "1000"]))
        self.assertEqual(cfg_topic.mode, "niche")
        self.assertEqual(cfg_topic.topic, "roblox")
        self.assertEqual(cfg_topic.strict_filters.max_subscribers, 1_000)

        cfg_analyze = discover.config_from_args(
            parser.parse_args(["analyze", "https://www.youtube.com/@bouncelabsim"])
        )
        self.assertEqual(cfg_analyze.mode, "analyze")
        self.assertEqual(cfg_analyze.channel_target, "https://www.youtube.com/@bouncelabsim")

    def test_extend_session_rotates_queries_and_preserves_prior_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport, _ = _make_mock_transport()
            cache = LocalCache(cache_dir=Path(tmp), enabled=False)

            client1 = YouTubeAPIClient(
                api_key="MOCK_KEY",
                cache=cache,
                quota=QuotaTracker(max_search_requests=2, max_quota_units=400),
                transport=transport,
            )
            cfg1 = SearchConfig(
                mode="discover",
                strict_filters=StrictFilters(content_format="shorts", max_subscribers=5_000),
                budget=SearchBudget.from_depth("quick", max_results=5, max_search_requests=2),
            )
            res1 = discover.run_discovery(cfg1, client=client1, cache_dir=Path(tmp), now=REF_NOW)

            client2 = YouTubeAPIClient(
                api_key="MOCK_KEY",
                cache=cache,
                quota=QuotaTracker(max_search_requests=2, max_quota_units=400),
                transport=transport,
            )
            cfg2 = SearchConfig(
                mode="discover",
                strict_filters=StrictFilters(content_format="shorts", max_subscribers=5_000),
                budget=SearchBudget.from_depth("quick", max_results=10, max_search_requests=2),
            )
            res2 = discover.run_discovery(
                cfg2, client=client2, cache_dir=Path(tmp), extend_session=True, now=REF_NOW
            )
            self.assertEqual(res2["status"], "ok")
            # Queries rotated past the first 2 executed queries
            self.assertNotEqual(res1["queries_executed"], res2["queries_executed"])
            # Candidate pool preserved & deduplicated cleanly
            self.assertEqual(len(res2["candidates"]), 3)


if __name__ == "__main__":
    unittest.main()
