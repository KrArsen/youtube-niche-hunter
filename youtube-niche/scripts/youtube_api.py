"""Lightweight, quota-aware YouTube Data API v3 client using Python stdlib only.

Supports official endpoints:
- search.list        (100 quota units/call, maxResults <= 50)
- videos.list        (1 quota unit/call, up to 50 IDs per batch)
- channels.list      (1 quota unit/call, up to 50 IDs per batch; supports forHandle/forUsername)
- playlistItems.list (1 quota unit/call, maxResults <= 50)

Never exposes credentials in error messages or logs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

from filters import (
    classify_video_format,
    detect_content_language,
    normalize_language_code,
    parse_iso_duration,
    parse_non_negative_int,
    parse_subscriber_count,
)
from storage import LocalCache


YOUTUBE_API_BASE = "https://www.googleapis.com/youtube/v3"

# Official YouTube Data API v3 quota unit costs
QUOTA_COSTS: Dict[str, int] = {
    "search": 100,
    "videos": 1,
    "channels": 1,
    "playlistItems": 1,
}

_KEY_QUERY_RE = re.compile(r"([?&]key=)[^&\s]+", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")
_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")


class MissingApiKeyError(RuntimeError):
    """Raised when no YouTube Data API key is configured."""


class BudgetExceededError(RuntimeError):
    """Raised when a request would exceed the configured search or quota budget."""


class YouTubeApiError(RuntimeError):
    """Structured error raised for YouTube Data API v3 HTTP/API failures."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        reason: Optional[str] = None,
        is_quota_exceeded: bool = False,
        is_rate_limited: bool = False,
    ) -> None:
        super().__init__(scrub_secrets(message))
        self.status_code = status_code
        self.reason = reason
        self.is_quota_exceeded = is_quota_exceeded
        self.is_rate_limited = is_rate_limited


def scrub_secrets(text: str) -> str:
    """Remove API keys from any URL or error message."""
    return _KEY_QUERY_RE.sub(r"\1REDACTED", text or "")


def sanitize_untrusted_text(text: Optional[str], max_len: int = 160) -> str:
    """Clean and bound untrusted external YouTube text to keep token usage low."""
    if not text:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", str(text))
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def local_config_paths() -> List[Path]:
    """Candidate user-level local configuration paths outside the git repo."""
    paths = [Path.home() / ".config" / "youtube-niche-hunter" / "config.json"]
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            paths.append(Path(appdata) / "youtube-niche-hunter" / "config.json")
    return paths


def resolve_api_key(explicit_key: Optional[str] = None) -> Tuple[Optional[str], str]:
    """Resolve YouTube Data API key from env var or secure local user config.

    Returns (api_key_or_None, source_description). Never returns the key in source_description.
    """
    if explicit_key and explicit_key.strip():
        return (explicit_key.strip(), "explicit_argument")

    env_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    if env_key:
        return (env_key, "env:YOUTUBE_API_KEY")

    for cfg_path in local_config_paths():
        if cfg_path.is_file():
            try:
                with cfg_path.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
                key = str(data.get("youtube_api_key", "")).strip()
                if key:
                    return (key, f"local_config:{cfg_path.name}")
            except (OSError, ValueError, TypeError):
                continue

    return (None, "missing")


def api_key_setup_instructions() -> Dict[str, Any]:
    """Return structured, beginner-friendly instructions to obtain a YouTube Data API v3 key."""
    return {
        "error_code": "MISSING_API_KEY",
        "message": (
            "YOUTUBE_API_KEY is not configured. Set the YOUTUBE_API_KEY environment variable "
            "or store it in your user-level local config outside this repository."
        ),
        "official_docs_url": "https://developers.google.com/youtube/v3/getting-started",
        "steps": [
            "1. Open Google Cloud Console (https://console.cloud.google.com/) and create or select a project.",
            "2. Enable 'YouTube Data API v3' under APIs & Services -> Library.",
            "3. Go to APIs & Services -> Credentials -> Create Credentials -> API key.",
            "4. Restrict the API key to 'YouTube Data API v3' for security.",
            "5. Export YOUTUBE_API_KEY in your shell (never commit API keys to Git).",
        ],
        "env_examples": {
            "macos_linux": 'export YOUTUBE_API_KEY="YOUR_API_KEY"',
            "windows_powershell": '$env:YOUTUBE_API_KEY="YOUR_API_KEY"',
            "windows_persistent": 'setx YOUTUBE_API_KEY "YOUR_API_KEY"',
            "local_config_file": str(local_config_paths()[0]),
            "local_config_format": '{"youtube_api_key": "YOUR_API_KEY"}',
        },
        "fallback_note": (
            "Without an API key, limited web-search discovery may be used if your host LLM provides "
            "web search tools, but statistics will be incomplete and unverified."
        ),
    }


@dataclass
class QuotaTracker:
    """Tracks official YouTube Data API v3 quota units and per-endpoint call counts."""

    max_search_requests: int = 5
    max_quota_units: int = 700
    quota_units_used: int = 0
    requests_by_endpoint: Dict[str, int] = field(
        default_factory=lambda: {"search": 0, "videos": 0, "channels": 0, "playlistItems": 0}
    )
    failed_requests: int = 0
    budget_exhausted: bool = False
    budget_exhausted_reason: Optional[str] = None

    def check_before_request(self, endpoint: str) -> None:
        cost = QUOTA_COSTS.get(endpoint, 1)
        if endpoint == "search" and self.requests_by_endpoint.get("search", 0) >= self.max_search_requests:
            self.budget_exhausted = True
            self.budget_exhausted_reason = (
                f"Reached search request limit ({self.max_search_requests} search.list calls)."
            )
            raise BudgetExceededError(self.budget_exhausted_reason)
        if self.quota_units_used + cost > self.max_quota_units:
            self.budget_exhausted = True
            self.budget_exhausted_reason = (
                f"Next {endpoint}.list call (+{cost} units) would exceed configured quota budget "
                f"({self.quota_units_used}/{self.max_quota_units} units)."
            )
            raise BudgetExceededError(self.budget_exhausted_reason)

    def record_success(self, endpoint: str) -> None:
        cost = QUOTA_COSTS.get(endpoint, 1)
        self.quota_units_used += cost
        self.requests_by_endpoint[endpoint] = self.requests_by_endpoint.get(endpoint, 0) + 1

    def record_failure(self) -> None:
        # Per official YouTube Data API v3 docs, failed requests still cost at least 1 unit.
        self.quota_units_used += 1
        self.failed_requests += 1

    def to_dict(self, cache: Optional[LocalCache] = None) -> Dict[str, Any]:
        return {
            "quota_units_used": self.quota_units_used,
            "quota_budget_limit": self.max_quota_units,
            "search_requests_used": self.requests_by_endpoint.get("search", 0),
            "search_requests_limit": self.max_search_requests,
            "requests_by_endpoint": dict(self.requests_by_endpoint),
            "failed_requests": self.failed_requests,
            "cache_hits": cache.hits if cache else 0,
            "cache_misses": cache.misses if cache else 0,
            "budget_exhausted": self.budget_exhausted,
            "budget_exhausted_reason": self.budget_exhausted_reason,
            "official_quota_note": (
                "Official costs: search.list=100 units, videos.list/channels.list/playlistItems.list=1 unit each "
                "(default project pool: 10,000 units/day; search.list default bucket: 100 calls/day)."
            ),
        }


# Default HTTP transport signature: (url: str, timeout: float) -> Tuple[int, str]
TransportFn = Callable[[str, float], Tuple[int, str]]


def _default_http_transport(url: str, timeout: float) -> Tuple[int, str]:
    req = urlrequest.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "YouTubeNicheHunter/0.1 (Arkent)",
        },
        method="GET",
    )
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read().decode("utf-8", errors="replace")
            return (status, body)
    except urlerror.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return (exc.code, body)
    except urlerror.URLError as exc:
        raise YouTubeApiError(f"Network error contacting YouTube API: {exc.reason}") from exc
    except TimeoutError as exc:
        raise YouTubeApiError("Request to YouTube API timed out.") from exc


class YouTubeAPIClient:
    """Official YouTube Data API v3 client with caching, batching, and quota tracking."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        cache: Optional[LocalCache] = None,
        quota: Optional[QuotaTracker] = None,
        timeout: float = 15.0,
        transport: Optional[TransportFn] = None,
    ) -> None:
        resolved_key, source = resolve_api_key(api_key)
        if not resolved_key:
            raise MissingApiKeyError("YOUTUBE_API_KEY is not configured.")
        self._api_key = resolved_key
        self.key_source = source
        self.cache = cache if cache is not None else LocalCache()
        self.quota = quota if quota is not None else QuotaTracker()
        self.timeout = timeout
        self._transport = transport or _default_http_transport

    def _request(self, endpoint: str, params: Dict[str, Any]) -> Dict[str, Any]:
        clean_params = {k: v for k, v in params.items() if v is not None and v != ""}

        cached = self.cache.get(endpoint, clean_params)
        if cached is not None:
            return cached

        self.quota.check_before_request(endpoint)

        query_params = dict(clean_params)
        query_params["key"] = self._api_key
        url = f"{YOUTUBE_API_BASE}/{endpoint}?{urlparse.urlencode(query_params)}"

        try:
            status_code, body = self._transport(url, self.timeout)
        except YouTubeApiError:
            self.quota.record_failure()
            raise

        parsed: Dict[str, Any] = {}
        if body:
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = {}

        if status_code >= 400:
            self.quota.record_failure()
            err_obj = parsed.get("error", {}) if isinstance(parsed, dict) else {}
            err_msg = err_obj.get("message") or f"HTTP {status_code} from YouTube API"
            err_list = err_obj.get("errors") or []
            reason = err_list[0].get("reason") if err_list and isinstance(err_list[0], dict) else None
            is_quota = reason in ("quotaExceeded", "dailyLimitExceeded", "dailyLimitExceededUnreg")
            is_rate = status_code == 429 or reason in ("rateLimitExceeded", "userRateLimitExceeded")
            raise YouTubeApiError(
                scrub_secrets(f"YouTube API error ({status_code}, {reason or 'unknown'}): {err_msg}"),
                status_code=status_code,
                reason=reason,
                is_quota_exceeded=is_quota,
                is_rate_limited=is_rate,
            )

        self.quota.record_success(endpoint)
        self.cache.set(endpoint, clean_params, parsed)
        return parsed

    def search_videos(
        self,
        query: str,
        *,
        max_results: int = 50,
        order: str = "viewCount",
        published_after: Optional[str] = None,
        published_before: Optional[str] = None,
        video_duration: str = "any",
        relevance_language: Optional[str] = None,
        safe_search: str = "none",
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "part": "snippet",
            "type": "video",
            "q": query,
            "maxResults": max(1, min(max_results, 50)),
            "order": order,
            "safeSearch": safe_search,
        }
        if video_duration in ("short", "medium", "long"):
            params["videoDuration"] = video_duration
        if published_after:
            params["publishedAfter"] = published_after
        if published_before:
            params["publishedBefore"] = published_before
        if relevance_language:
            params["relevanceLanguage"] = relevance_language

        resp = self._request("search", params)
        return resp.get("items") or []

    def search_channel_by_query(self, query: str) -> Optional[str]:
        """Fallback lookup for legacy /c/ custom URLs when handle lookup misses."""
        resp = self._request(
            "search",
            {"part": "snippet", "type": "channel", "q": query, "maxResults": 1},
        )
        items = resp.get("items") or []
        if not items:
            return None
        return items[0].get("id", {}).get("channelId") or items[0].get("snippet", {}).get("channelId")

    def get_videos_batch(self, video_ids: List[str]) -> List[Dict[str, Any]]:
        """Retrieve snippet, contentDetails, and statistics in batches of 50 (1 unit/batch)."""
        deduped = list(dict.fromkeys(vid for vid in video_ids if vid))
        results: List[Dict[str, Any]] = []
        for idx in range(0, len(deduped), 50):
            chunk = deduped[idx : idx + 50]
            resp = self._request(
                "videos",
                {
                    "part": "snippet,contentDetails,statistics",
                    "id": ",".join(chunk),
                    "maxResults": len(chunk),
                },
            )
            results.extend(resp.get("items") or [])
        return results

    def get_channels_batch(self, channel_ids: List[str]) -> List[Dict[str, Any]]:
        """Retrieve snippet, contentDetails, and statistics in batches of 50 (1 unit/batch)."""
        deduped = list(dict.fromkeys(cid for cid in channel_ids if cid))
        results: List[Dict[str, Any]] = []
        for idx in range(0, len(deduped), 50):
            chunk = deduped[idx : idx + 50]
            resp = self._request(
                "channels",
                {
                    "part": "snippet,contentDetails,statistics",
                    "id": ",".join(chunk),
                    "maxResults": len(chunk),
                },
            )
            results.extend(resp.get("items") or [])
        return results

    def get_channel_by_handle(self, handle: str) -> Optional[Dict[str, Any]]:
        clean = handle.strip()
        if not clean.startswith("@"):
            clean = "@" + clean
        resp = self._request(
            "channels",
            {"part": "snippet,contentDetails,statistics", "forHandle": clean},
        )
        items = resp.get("items") or []
        return items[0] if items else None

    def get_channel_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        resp = self._request(
            "channels",
            {"part": "snippet,contentDetails,statistics", "forUsername": username.strip()},
        )
        items = resp.get("items") or []
        return items[0] if items else None

    def get_playlist_video_ids(self, playlist_id: str, max_results: int = 15) -> List[str]:
        """Retrieve recent upload video IDs via playlistItems.list (1 quota unit)."""
        if not playlist_id:
            return []
        resp = self._request(
            "playlistItems",
            {
                "part": "contentDetails",
                "playlistId": playlist_id,
                "maxResults": max(1, min(max_results, 50)),
            },
        )
        video_ids: List[str] = []
        for item in resp.get("items") or []:
            vid = (item.get("contentDetails") or {}).get("videoId")
            if vid:
                video_ids.append(vid)
        return video_ids

    def resolve_channel(self, target: str) -> Optional[Dict[str, Any]]:
        """Resolve a channel URL, @handle, UC... ID, legacy /user/, or video URL."""
        kind, value = parse_channel_identifier(target)

        if kind == "channel_id":
            items = self.get_channels_batch([value])
            return items[0] if items else None

        if kind == "handle":
            ch = self.get_channel_by_handle(value)
            if ch:
                return ch
            # Graceful fallback for older custom URLs
            cid = self.search_channel_by_query(value)
            if cid:
                items = self.get_channels_batch([cid])
                return items[0] if items else None
            return None

        if kind == "username":
            ch = self.get_channel_by_username(value)
            if ch:
                return ch
            return self.get_channel_by_handle(value)

        if kind == "video_id":
            videos = self.get_videos_batch([value])
            if not videos:
                return None
            cid = (videos[0].get("snippet") or {}).get("channelId")
            if not cid:
                return None
            items = self.get_channels_batch([cid])
            return items[0] if items else None

        if kind == "custom":
            ch = self.get_channel_by_handle(value)
            if ch:
                return ch
            cid = self.search_channel_by_query(value)
            if cid:
                items = self.get_channels_batch([cid])
                return items[0] if items else None
            return None

        return None


def parse_channel_identifier(raw: str) -> Tuple[str, str]:
    """Classify user-provided channel URL, @handle, UC ID, or video URL."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("Channel identifier cannot be empty.")

    if _CHANNEL_ID_RE.match(text):
        return ("channel_id", text)
    if text.startswith("@"):
        return ("handle", text.split("/")[0].split("?")[0])

    if "://" in text or "youtube.com" in text.lower() or "youtu.be" in text.lower():
        normalized = text if "://" in text else "https://" + text
        parsed = urlparse.urlparse(normalized)
        host = parsed.netloc.lower()
        path_parts = [p for p in parsed.path.split("/") if p]
        query = urlparse.parse_qs(parsed.query)

        if "youtu.be" in host and path_parts:
            return ("video_id", path_parts[0])
        if path_parts and path_parts[0] == "watch" and "v" in query:
            return ("video_id", query["v"][0])
        if len(path_parts) >= 2 and path_parts[0] == "shorts":
            return ("video_id", path_parts[1])
        if path_parts and path_parts[0].startswith("@"):
            return ("handle", path_parts[0])
        if len(path_parts) >= 2 and path_parts[0] == "channel":
            return ("channel_id", path_parts[1])
        if len(path_parts) >= 2 and path_parts[0] == "user":
            return ("username", path_parts[1])
        if len(path_parts) >= 2 and path_parts[0] == "c":
            return ("custom", path_parts[1])
        if path_parts:
            return ("custom", path_parts[0])

    # Plain handle without '@'
    if re.fullmatch(r"[A-Za-z0-9._-]{3,50}", text):
        return ("handle", "@" + text)
    return ("custom", text)


def normalize_video_item(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Convert raw videos.list resource into a compact, sanitized, deterministic record."""
    snippet = raw.get("snippet") or {}
    content = raw.get("contentDetails") or {}
    stats = raw.get("statistics") or {}

    video_id = str(raw.get("id") or "")
    title = sanitize_untrusted_text(snippet.get("title"), max_len=120)
    desc = sanitize_untrusted_text(snippet.get("description"), max_len=240)
    raw_tags = snippet.get("tags") or []
    tags = [sanitize_untrusted_text(t, max_len=36) for t in raw_tags[:10] if t]
    duration_seconds = parse_iso_duration(content.get("duration"))
    live_status = str(snippet.get("liveBroadcastContent") or "none").lower()

    fmt, fmt_conf = classify_video_format(
        duration_seconds,
        title=title,
        description=desc,
        tags=tags,
        live_broadcast_content=live_status,
    )

    record: Dict[str, Any] = {
        "video_id": video_id,
        "url": f"https://www.youtube.com/shorts/{video_id}"
        if fmt == "shorts"
        else f"https://www.youtube.com/watch?v={video_id}",
        "watch_url": f"https://www.youtube.com/watch?v={video_id}",
        "channel_id": str(snippet.get("channelId") or ""),
        "title": title,
        "description_snippet": desc,
        "published_at": snippet.get("publishedAt"),
        "duration_iso": content.get("duration"),
        "duration_seconds": duration_seconds,
        "format_estimate": fmt,
        "format_confidence": fmt_conf,
        "live_broadcast_content": live_status,
        "category_id": snippet.get("categoryId"),
        "tags": tags,
        "default_language": normalize_language_code(snippet.get("defaultLanguage")),
        "default_audio_language": normalize_language_code(snippet.get("defaultAudioLanguage")),
        "view_count": parse_non_negative_int(stats.get("viewCount")),
        "like_count": parse_non_negative_int(stats.get("likeCount")),
        "comment_count": parse_non_negative_int(stats.get("commentCount")),
    }
    lang, lang_src = detect_content_language(record)
    record["content_language"] = lang
    record["language_source"] = lang_src
    return record


def normalize_channel_item(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Convert raw channels.list resource into a compact, sanitized channel record."""
    snippet = raw.get("snippet") or {}
    stats = raw.get("statistics") or {}
    content = raw.get("contentDetails") or {}
    related = content.get("relatedPlaylists") or {}

    channel_id = str(raw.get("id") or "")
    custom_url = snippet.get("customUrl")
    handle = None
    if isinstance(custom_url, str) and custom_url.strip():
        handle = custom_url.strip()
        if not handle.startswith("@"):
            handle = "@" + handle
    url = f"https://www.youtube.com/{handle}" if handle else f"https://www.youtube.com/channel/{channel_id}"

    subs, subs_hidden = parse_subscriber_count(stats)

    return {
        "channel_id": channel_id,
        "title": sanitize_untrusted_text(snippet.get("title"), max_len=100),
        "handle": handle,
        "url": url,
        "description_snippet": sanitize_untrusted_text(snippet.get("description"), max_len=220),
        "published_at": snippet.get("publishedAt"),
        "country": snippet.get("country"),  # Channel country != content language or audience geography
        "default_language": normalize_language_code(snippet.get("defaultLanguage")),
        "subscriber_count": subs,
        "subscriber_count_hidden": subs_hidden,
        "video_count": parse_non_negative_int(stats.get("videoCount")),
        "view_count": parse_non_negative_int(stats.get("viewCount")),
        "uploads_playlist_id": related.get("uploads")
        or (f"UU{channel_id[2:]}" if channel_id.startswith("UC") else None),
    }
