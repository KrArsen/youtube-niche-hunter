"""Unit tests for YouTube API client, local TTL cache, quota budgets, and error handling."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib import parse as urlparse

_SCRIPTS = Path(__file__).resolve().parents[1] / "youtube-niche" / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from storage import LocalCache  # noqa: E402
from youtube_api import (  # noqa: E402
    BudgetExceededError,
    MissingApiKeyError,
    QuotaTracker,
    YouTubeAPIClient,
    YouTubeApiError,
    parse_channel_identifier,
    scrub_secrets,
)


class TestCacheAndApiClient(unittest.TestCase):
    def test_cache_hit_skips_http_and_costs_zero_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def transport(url: str, timeout: float):
                calls.append(url)
                return (200, json.dumps({"items": [{"id": "v1", "snippet": {"title": "Cached"}}]}))

            cache = LocalCache(cache_dir=Path(tmp), ttl_seconds=3600, enabled=True)
            quota = QuotaTracker(max_search_requests=5, max_quota_units=500)
            client = YouTubeAPIClient(api_key="SECRET_TEST_KEY_123", cache=cache, quota=quota, transport=transport)

            first = client.get_videos_batch(["v1"])
            second = client.get_videos_batch(["v1"])

            self.assertEqual(len(first), 1)
            self.assertEqual(len(second), 1)
            self.assertEqual(len(calls), 1)
            self.assertEqual(quota.quota_units_used, 1)
            self.assertEqual(cache.hits, 1)
            self.assertEqual(cache.misses, 1)

            # Verify API key is never written into cache files
            for f in (Path(tmp) / "api_cache").glob("*.json"):
                self.assertNotIn("SECRET_TEST_KEY_123", f.read_text(encoding="utf-8"))

    def test_cache_expiration_and_corrupted_file_resilience(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = LocalCache(cache_dir=Path(tmp), ttl_seconds=1, enabled=True)
            cache.set("videos", {"id": "v1"}, {"items": [{"id": "v1"}]})
            self.assertIsNotNone(cache.get("videos", {"id": "v1"}))

            # Simulate expired cache entry by backdating stored_at
            cache_file = next((Path(tmp) / "api_cache").glob("*.json"))
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            data["stored_at"] = time.time() - 120
            cache_file.write_text(json.dumps(data), encoding="utf-8")
            self.assertIsNone(cache.get("videos", {"id": "v1"}))

            # Corrupted JSON degrades cleanly to cache miss
            cache_file.write_text("{corrupt-json", encoding="utf-8")
            self.assertIsNone(cache.get("videos", {"id": "v1"}))

    def test_quota_and_search_request_limits_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            def transport(url: str, timeout: float):
                return (200, json.dumps({"items": []}))

            cache = LocalCache(cache_dir=Path(tmp), enabled=False)
            quota = QuotaTracker(max_search_requests=2, max_quota_units=250)
            client = YouTubeAPIClient(api_key="KEY", cache=cache, quota=quota, transport=transport)

            client.search_videos("query 1")
            client.search_videos("query 2")
            self.assertEqual(quota.quota_units_used, 200)
            self.assertEqual(quota.requests_by_endpoint["search"], 2)

            # 3rd search request must fail BEFORE making HTTP call
            with self.assertRaises(BudgetExceededError):
                client.search_videos("query 3")
            self.assertTrue(quota.budget_exhausted)
            self.assertEqual(quota.quota_units_used, 200)

    def test_batching_splits_more_than_50_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            batch_sizes = []

            def transport(url: str, timeout: float):
                qs = urlparse.parse_qs(urlparse.urlparse(url).query)
                ids = qs["id"][0].split(",")
                batch_sizes.append(len(ids))
                return (200, json.dumps({"items": [{"id": i} for i in ids]}))

            cache = LocalCache(cache_dir=Path(tmp), enabled=False)
            quota = QuotaTracker(max_search_requests=5, max_quota_units=100)
            client = YouTubeAPIClient(api_key="KEY", cache=cache, quota=quota, transport=transport)

            ids = [f"vid_{i}" for i in range(65)]
            items = client.get_videos_batch(ids)
            self.assertEqual(len(items), 65)
            self.assertEqual(batch_sizes, [50, 15])
            self.assertEqual(quota.quota_units_used, 2)

    def test_api_errors_and_secret_scrubbing(self):
        with tempfile.TemporaryDirectory() as tmp:
            def quota_403_transport(url: str, timeout: float):
                body = json.dumps(
                    {
                        "error": {
                            "code": 403,
                            "message": f"The request cannot be completed for {url}",
                            "errors": [{"reason": "quotaExceeded"}],
                        }
                    }
                )
                return (403, body)

            client = YouTubeAPIClient(
                api_key="SUPER_SECRET_XYZ",
                cache=LocalCache(cache_dir=Path(tmp), enabled=False),
                quota=QuotaTracker(max_search_requests=5, max_quota_units=500),
                transport=quota_403_transport,
            )
            with self.assertRaises(YouTubeApiError) as ctx:
                client.search_videos("test")

            err = ctx.exception
            self.assertTrue(err.is_quota_exceeded)
            self.assertEqual(err.status_code, 403)
            self.assertEqual(err.reason, "quotaExceeded")
            # Failed API call records 1 quota unit per official Google rules
            self.assertEqual(client.quota.failed_requests, 1)
            self.assertEqual(client.quota.quota_units_used, 1)
            # Secret MUST be scrubbed from error message
            self.assertNotIn("SUPER_SECRET_XYZ", str(err))

            def rate_429_transport(url: str, timeout: float):
                return (429, json.dumps({"error": {"message": "Too many requests", "errors": [{"reason": "rateLimitExceeded"}]}}))

            client_429 = YouTubeAPIClient(
                api_key="KEY",
                cache=LocalCache(cache_dir=Path(tmp), enabled=False),
                quota=QuotaTracker(max_search_requests=5, max_quota_units=500),
                transport=rate_429_transport,
            )
            with self.assertRaises(YouTubeApiError) as ctx429:
                client_429.get_videos_batch(["v1"])
            self.assertTrue(ctx429.exception.is_rate_limited)

    def test_missing_api_key_raises(self):
        old_env = os.environ.pop("YOUTUBE_API_KEY", None)
        try:
            with mock.patch("youtube_api.local_config_paths", return_value=[]):
                with self.assertRaises(MissingApiKeyError):
                    YouTubeAPIClient()
        finally:
            if old_env is not None:
                os.environ["YOUTUBE_API_KEY"] = old_env

    def test_channel_identifier_parsing_and_secret_scrubber(self):
        self.assertEqual(parse_channel_identifier("UC1234567890123456789012"), ("channel_id", "UC1234567890123456789012"))
        self.assertEqual(parse_channel_identifier("@bouncelabsim"), ("handle", "@bouncelabsim"))
        self.assertEqual(parse_channel_identifier("https://www.youtube.com/@bouncelabsim/shorts"), ("handle", "@bouncelabsim"))
        self.assertEqual(parse_channel_identifier("https://www.youtube.com/channel/UC1234567890123456789012"), ("channel_id", "UC1234567890123456789012"))
        self.assertEqual(parse_channel_identifier("https://www.youtube.com/user/LegacyName"), ("username", "LegacyName"))
        self.assertEqual(parse_channel_identifier("https://www.youtube.com/shorts/abcDEF12345"), ("video_id", "abcDEF12345"))
        self.assertEqual(parse_channel_identifier("https://youtu.be/abcDEF12345"), ("video_id", "abcDEF12345"))

        scrubbed = scrub_secrets("GET https://www.googleapis.com/youtube/v3/search?q=test&key=AIzaFake123&part=snippet")
        self.assertNotIn("AIzaFake123", scrubbed)
        self.assertIn("key=REDACTED", scrubbed)


if __name__ == "__main__":
    unittest.main()
