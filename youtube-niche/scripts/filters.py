"""Structured search configuration, parsing helpers, and strict deterministic filters.

Separates search configuration into four distinct layers:
- StrictFilters: deterministic numerical/date/format rules (never silently relaxed).
- RankingPreferences: ordering preferences for candidate prioritization.
- QualitativeFilters: LLM-applied filters evaluated only on shortlisted channels.
- SearchBudget: API request and quota guardrails.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
import math
import re
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_MAX_SUBSCRIBERS = 50_000
DEFAULT_SHORTS_MIN_VIEWS = 100_000
DEFAULT_LONG_MIN_VIEWS = 50_000
DEFAULT_PUBLISHED_WITHIN_DAYS = 30
SHORTS_MAX_DURATION_SECONDS = 180  # YouTube expanded Shorts up to 3 minutes (Oct 2024)

BUDGET_PRESETS: Dict[str, Dict[str, int]] = {
    "quick": {
        "max_search_requests": 5,
        "max_channels_to_validate": 12,
        "recent_uploads_per_channel": 15,
        "max_quota_units": 700,
    },
    "standard": {
        "max_search_requests": 15,
        "max_channels_to_validate": 25,
        "recent_uploads_per_channel": 15,
        "max_quota_units": 1_800,
    },
    "deep": {
        "max_search_requests": 30,
        "max_channels_to_validate": 40,
        "recent_uploads_per_channel": 20,
        "max_quota_units": 3_500,
    },
}

VALID_FORMATS = ("shorts", "long", "all")
VALID_MODES = ("discover", "niche", "analyze", "expand")
VALID_TRACKS = ("any", "code", "remotion", "aivideo", "hybrid")
VALID_DEPTHS = ("quick", "standard", "deep")
VALID_PRODUCTION_METHODS = ("any", "ai", "code", "hybrid", "faceless")
VALID_AUTOMATION_LEVELS = ("any", "medium_or_higher", "high")
VALID_COMPLEXITY_LEVELS = ("any", "medium_or_lower", "low")
VALID_SORT_MODES = (
    "deterministic_score",
    "views_to_subs",
    "views",
    "avg_views_per_day",
    "repeatability",
    "automation_signals",
)

_CLIP_VLOG_KEYWORDS = (
    "#movie",
    "#film",
    "#moviescene",
    "#tvshow",
    "#series",
    "#netflix",
    "#duet",
    "#vlog",
    "#dailyvlog",
    "#familyvlog",
    "#prank",
    "#podcast",
    "#interview",
    "#travelvlog",
    "#recipe",
    "#cookingvlog",
    "#grwm",
    "#unboxing",
    "movie clip",
    "movie scene",
    "film clip",
    "fresh prince",
    "home alone",
)

_ISO_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)
_CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_SPANISH_HINTS_RE = re.compile(r"[¿¡ñáéíóúü]", re.IGNORECASE)
_PORTUGUESE_HINTS_RE = re.compile(r"[ãõçêôáéíóú]", re.IGNORECASE)
_SHORTS_TAG_RE = re.compile(r"(^|\s)#shorts?\b", re.IGNORECASE)


@dataclass
class StrictFilters:
    """Deterministic filters applied in Python before LLM analysis.

    Strict filters are never silently relaxed. If insufficient candidates pass,
    the engine reports exact rejection counts and suggests filter adjustments.
    """

    content_format: str = "all"  # shorts | long | all
    min_subscribers: Optional[int] = None
    max_subscribers: Optional[int] = DEFAULT_MAX_SUBSCRIBERS
    allow_hidden_subscribers: bool = False
    min_views: Optional[int] = None  # None -> format-aware default (100K Shorts, 50K Long)
    max_views: Optional[int] = None
    channel_age_max_days: Optional[int] = None
    channel_created_after: Optional[str] = None  # YYYY-MM-DD
    channel_created_before: Optional[str] = None  # YYYY-MM-DD
    published_within_days: Optional[int] = DEFAULT_PUBLISHED_WITHIN_DAYS
    published_after: Optional[str] = None  # YYYY-MM-DD
    published_before: Optional[str] = None  # YYYY-MM-DD
    min_channel_videos: Optional[int] = None
    max_channel_videos: Optional[int] = None
    min_views_to_subs_ratio: Optional[float] = None
    min_avg_views_per_day: Optional[float] = None
    min_successful_recent_uploads: Optional[int] = None
    min_median_recent_views: Optional[int] = None
    content_language: Optional[str] = None  # ISO 639-1 e.g. en, ru, es, pt, hi
    exclude_clips_vlogs: bool = False  # Filter obvious movie/TV clips, reactions, and live vlogs

    def validate(self) -> None:
        if self.content_format not in VALID_FORMATS:
            raise ValueError(f"Unsupported format '{self.content_format}'. Expected one of {VALID_FORMATS}.")
        if self.min_subscribers is not None and self.min_subscribers < 0:
            raise ValueError("min_subscribers must be >= 0.")
        if self.max_subscribers is not None and self.max_subscribers < 0:
            raise ValueError("max_subscribers must be >= 0.")
        if (
            self.min_subscribers is not None
            and self.max_subscribers is not None
            and self.min_subscribers > self.max_subscribers
        ):
            raise ValueError("min_subscribers cannot exceed max_subscribers.")
        if self.min_views is not None and self.min_views < 0:
            raise ValueError("min_views must be >= 0.")
        if self.max_views is not None and self.max_views < 0:
            raise ValueError("max_views must be >= 0.")
        if self.min_views is not None and self.max_views is not None and self.min_views > self.max_views:
            raise ValueError("min_views cannot exceed max_views.")
        if self.min_channel_videos is not None and self.min_channel_videos < 0:
            raise ValueError("min_channel_videos must be >= 0.")
        if self.max_channel_videos is not None and self.max_channel_videos < 0:
            raise ValueError("max_channel_videos must be >= 0.")
        if (
            self.min_channel_videos is not None
            and self.max_channel_videos is not None
            and self.min_channel_videos > self.max_channel_videos
        ):
            raise ValueError("min_channel_videos cannot exceed max_channel_videos.")
        if self.channel_age_max_days is not None and self.channel_age_max_days <= 0:
            raise ValueError("channel_age_max_days must be > 0.")
        if self.published_within_days is not None and self.published_within_days <= 0:
            raise ValueError("published_within_days must be > 0.")
        if self.min_views_to_subs_ratio is not None and self.min_views_to_subs_ratio < 0:
            raise ValueError("min_views_to_subs_ratio must be >= 0.")
        if self.min_avg_views_per_day is not None and self.min_avg_views_per_day < 0:
            raise ValueError("min_avg_views_per_day must be >= 0.")
        if self.min_successful_recent_uploads is not None and self.min_successful_recent_uploads < 0:
            raise ValueError("min_successful_recent_uploads must be >= 0.")
        if self.min_median_recent_views is not None and self.min_median_recent_views < 0:
            raise ValueError("min_median_recent_views must be >= 0.")
        for label, raw in (
            ("channel_created_after", self.channel_created_after),
            ("channel_created_before", self.channel_created_before),
            ("published_after", self.published_after),
            ("published_before", self.published_before),
        ):
            if raw is not None:
                parse_iso_datetime(raw)
        if self.channel_created_after and self.channel_created_before:
            if parse_iso_datetime(self.channel_created_after) > parse_iso_datetime(self.channel_created_before, end_of_day=True):
                raise ValueError("channel_created_after cannot be after channel_created_before.")
        if self.published_after and self.published_before:
            if parse_iso_datetime(self.published_after) > parse_iso_datetime(self.published_before, end_of_day=True):
                raise ValueError("published_after cannot be after published_before.")
        if self.content_language is not None:
            cleaned = self.content_language.strip().lower()
            self.content_language = cleaned if cleaned and cleaned != "any" else None

    def effective_min_views(self, video_format: str) -> int:
        """Return effective minimum views threshold respecting format-specific defaults."""
        if self.min_views is not None:
            return self.min_views
        if video_format == "shorts" or self.content_format == "shorts":
            return DEFAULT_SHORTS_MIN_VIEWS
        return DEFAULT_LONG_MIN_VIEWS


@dataclass
class RankingPreferences:
    """Non-strict preferences controlling ordering of qualified channels."""

    sort_by: str = "deterministic_score"
    prefer_repeatable: bool = True
    penalize_single_outlier: bool = True

    def validate(self) -> None:
        if self.sort_by not in VALID_SORT_MODES:
            raise ValueError(f"Unsupported sort_by '{self.sort_by}'. Expected one of {VALID_SORT_MODES}.")


@dataclass
class QualitativeFilters:
    """Semantic filters evaluated by the LLM ONLY on shortlisted candidates."""

    production_method: str = "any"  # any | ai | code | hybrid | faceless
    automation_potential: str = "any"  # any | medium_or_higher | high
    production_complexity: str = "any"  # any | medium_or_lower | low
    topic_refinement: Optional[str] = None

    def validate(self) -> None:
        if self.production_method not in VALID_PRODUCTION_METHODS:
            raise ValueError(f"Unsupported production_method '{self.production_method}'.")
        if self.automation_potential not in VALID_AUTOMATION_LEVELS:
            raise ValueError(f"Unsupported automation_potential '{self.automation_potential}'.")
        if self.production_complexity not in VALID_COMPLEXITY_LEVELS:
            raise ValueError(f"Unsupported production_complexity '{self.production_complexity}'.")


@dataclass
class SearchBudget:
    """API quota and candidate validation budgets."""

    depth: str = "quick"  # quick | standard | deep
    max_search_requests: int = 5
    max_results: int = 5
    max_channels_to_validate: int = 12
    recent_uploads_per_channel: int = 15
    max_quota_units: int = 700
    query_offset: int = 0

    @classmethod
    def from_depth(
        cls,
        depth: str = "quick",
        max_results: int = 5,
        max_search_requests: Optional[int] = None,
        max_quota_units: Optional[int] = None,
        query_offset: int = 0,
    ) -> "SearchBudget":
        if depth not in VALID_DEPTHS:
            raise ValueError(f"Unsupported depth '{depth}'. Expected one of {VALID_DEPTHS}.")
        preset = BUDGET_PRESETS[depth]
        clamped_results = max(1, min(max_results, 50))
        channels_to_validate = max(preset["max_channels_to_validate"], min(clamped_results * 2, 40))
        req_limit = max_search_requests if max_search_requests is not None else preset["max_search_requests"]
        quota_limit = max_quota_units if max_quota_units is not None else max(
            preset["max_quota_units"], req_limit * 110 + channels_to_validate * 3
        )
        return cls(
            depth=depth,
            max_search_requests=max(1, req_limit),
            max_results=clamped_results,
            max_channels_to_validate=channels_to_validate,
            recent_uploads_per_channel=preset["recent_uploads_per_channel"],
            max_quota_units=max(10, quota_limit),
            query_offset=max(0, query_offset),
        )

    def validate(self) -> None:
        if self.depth not in VALID_DEPTHS:
            raise ValueError(f"Unsupported depth '{self.depth}'.")
        if self.max_search_requests < 1:
            raise ValueError("max_search_requests must be >= 1.")
        if not 1 <= self.max_results <= 50:
            raise ValueError("max_results must be between 1 and 50.")
        if self.max_quota_units < 1:
            raise ValueError("max_quota_units must be >= 1.")


@dataclass
class SearchConfig:
    """Complete structured search configuration."""

    mode: str = "discover"  # discover | niche | analyze | expand
    topic: Optional[str] = None
    channel_target: Optional[str] = None
    production_track: str = "any"  # any | code | remotion | aivideo | hybrid
    ai_focus: bool = False  # Legacy alias for automated track focus
    strict_filters: StrictFilters = field(default_factory=StrictFilters)
    ranking_preferences: RankingPreferences = field(default_factory=RankingPreferences)
    qualitative_filters: QualitativeFilters = field(default_factory=QualitativeFilters)
    budget: SearchBudget = field(default_factory=SearchBudget)

    def validate(self) -> None:
        if self.mode not in VALID_MODES:
            raise ValueError(f"Unsupported mode '{self.mode}'. Expected one of {VALID_MODES}.")
        if self.production_track not in VALID_TRACKS:
            raise ValueError(f"Unsupported production_track '{self.production_track}'. Expected one of {VALID_TRACKS}.")
        if self.mode == "niche" and not (self.topic and self.topic.strip()):
            raise ValueError("Topic is required when mode is 'niche'.")
        if self.mode in ("analyze", "expand") and not (self.channel_target and self.channel_target.strip()):
            raise ValueError(f"channel_target is required when mode is '{self.mode}'.")
        self.strict_filters.validate()
        self.ranking_preferences.validate()
        self.qualitative_filters.validate()
        self.budget.validate()

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SearchConfig":
        cfg = cls(
            mode=data.get("mode", "discover"),
            topic=data.get("topic"),
            channel_target=data.get("channel_target"),
            production_track=data.get("production_track", "any"),
            ai_focus=bool(data.get("ai_focus", False)),
            strict_filters=StrictFilters(**(data.get("strict_filters") or {})),
            ranking_preferences=RankingPreferences(**(data.get("ranking_preferences") or {})),
            qualitative_filters=QualitativeFilters(**(data.get("qualitative_filters") or {})),
            budget=SearchBudget(**(data.get("budget") or {})),
        )
        cfg.validate()
        return cfg

    def with_updates(self, updates: Dict[str, Any]) -> "SearchConfig":
        """Return a new SearchConfig with selected fields updated for follow-up queries."""
        payload = self.to_dict()
        for section in ("strict_filters", "ranking_preferences", "qualitative_filters", "budget"):
            if section in updates and isinstance(updates[section], dict):
                payload[section].update(updates[section])
        for top_key in ("mode", "topic", "channel_target", "production_track", "ai_focus"):
            if top_key in updates:
                payload[top_key] = updates[top_key]
        return SearchConfig.from_dict(payload)

    def summary_dict(self) -> Dict[str, Any]:
        """Compact human-readable configuration summary for pre-execution confirmation."""
        sf = self.strict_filters
        qf = self.qualitative_filters
        return {
            "mode": self.mode,
            "production_track": self.production_track,
            "ai_focus": self.ai_focus,
            "topic": self.topic,
            "channel_target": self.channel_target,
            "format": sf.content_format,
            "exclude_clips_vlogs": sf.exclude_clips_vlogs,
            "subscribers": {
                "min": sf.min_subscribers,
                "max": sf.max_subscribers,
                "allow_hidden": sf.allow_hidden_subscribers,
            },
            "views": {
                "min": sf.min_views
                if sf.min_views is not None
                else (
                    DEFAULT_SHORTS_MIN_VIEWS
                    if sf.content_format == "shorts"
                    else (DEFAULT_LONG_MIN_VIEWS if sf.content_format == "long" else "100000 (shorts) / 50000 (long)")
                ),
                "max": sf.max_views,
            },
            "published_window": {
                "within_days": sf.published_within_days,
                "after": sf.published_after,
                "before": sf.published_before,
            },
            "channel_age": {
                "max_days": sf.channel_age_max_days,
                "created_after": sf.channel_created_after,
                "created_before": sf.channel_created_before,
            },
            "channel_videos": {
                "min": sf.min_channel_videos,
                "max": sf.max_channel_videos,
            },
            "breakout_thresholds": {
                "min_views_to_subs_ratio": sf.min_views_to_subs_ratio,
                "min_avg_views_per_day": sf.min_avg_views_per_day,
                "min_successful_recent_uploads": sf.min_successful_recent_uploads,
                "min_median_recent_views": sf.min_median_recent_views,
            },
            "content_language": sf.content_language or "any",
            "qualitative_filters": {
                "production_method": qf.production_method,
                "automation_potential": qf.automation_potential,
                "production_complexity": qf.production_complexity,
                "topic_refinement": qf.topic_refinement,
            },
            "budget": {
                "depth": self.budget.depth,
                "max_search_requests": self.budget.max_search_requests,
                "max_results": self.budget.max_results,
            },
        }


# ---------------------------------------------------------------------------
# Parsing & Normalization Utilities
# ---------------------------------------------------------------------------


def parse_iso_datetime(value: str, *, end_of_day: bool = False) -> datetime:
    """Parse an ISO-8601 date or timestamp into a UTC-aware datetime."""
    text = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if end_of_day:
            dt = dt + timedelta(hours=23, minutes=59, seconds=59)
        return dt
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_iso_duration(duration: Optional[str]) -> Optional[int]:
    """Parse YouTube ISO 8601 duration (e.g. 'PT1M12S', 'PT45S') to seconds."""
    if not duration or not isinstance(duration, str):
        return None
    match = _ISO_DURATION_RE.match(duration.strip())
    if not match:
        return None
    days = int(match.group("days") or 0)
    hours = int(match.group("hours") or 0)
    minutes = int(match.group("minutes") or 0)
    seconds = int(match.group("seconds") or 0)
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def subscriber_rounding_bounds(reported: int) -> Tuple[int, int, bool]:
    """Return (lower_bound, upper_bound, is_rounded) for YouTube's 3-sig-fig subscriber rounding.

    YouTube Data API v3 rounds public subscriberCount down to 3 significant figures:
    - < 1,000: exact (step = 1)
    - 1,000..9,999: step = 10
    - 10,000..99,999: step = 100
    - 100,000..999,999: step = 1,000
    - >= 10^k: step = 10^(k - 2)
    """
    if reported < 0:
        raise ValueError("Subscriber count cannot be negative.")
    if reported < 1_000:
        return (reported, reported, False)
    exponent = int(math.floor(math.log10(reported)))
    step = 10 ** (exponent - 2)
    return (reported, reported + step - 1, True)


def classify_video_format(
    duration_seconds: Optional[int],
    title: str = "",
    description: str = "",
    tags: Optional[List[str]] = None,
    live_broadcast_content: str = "none",
) -> Tuple[str, str]:
    """Classify a video as 'shorts', 'long', 'live', or 'unknown' with confidence.

    YouTube Data API v3 provides no native `isShort` flag. Duration <= 180s
    (with <= 60s or `#shorts` as stronger cues) is the best official-API signal
    without inspecting video stream aspect ratios.
    """
    if live_broadcast_content in ("live", "upcoming"):
        return ("live", "high")
    if duration_seconds is None or duration_seconds <= 0:
        return ("unknown", "low")

    tag_text = " ".join(tags or [])
    has_shorts_tag = bool(
        _SHORTS_TAG_RE.search(title or "")
        or _SHORTS_TAG_RE.search(description or "")
        or any(t.lower().lstrip("#") in ("short", "shorts", "youtubeshorts") for t in (tags or []))
    )

    if duration_seconds <= 60:
        return ("shorts", "medium" if has_shorts_tag else "low")
    if duration_seconds <= SHORTS_MAX_DURATION_SECONDS:
        if has_shorts_tag:
            return ("shorts", "medium")
        # 61-180s could be either a 3-minute Short or a short horizontal clip.
        return ("shorts", "low")
    return ("long", "high")


def normalize_language_code(lang: Optional[str]) -> Optional[str]:
    """Normalize BCP-47 language tag (e.g. 'en-US', 'pt-BR') to ISO 639-1 base code."""
    if not lang or not isinstance(lang, str):
        return None
    cleaned = lang.strip().lower()
    if not cleaned or cleaned in ("zxx", "und", "none"):
        return None
    return cleaned.split("-")[0].split("_")[0]


def detect_content_language(
    video: Dict[str, Any],
    channel: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], str]:
    """Determine video content language separately from channel country.

    Returns (iso_639_1_code_or_None, source_label).
    Never uses channel country as proof of content language.
    """
    audio_lang = normalize_language_code(video.get("default_audio_language"))
    if audio_lang:
        return (audio_lang, "api_audio_language")

    snippet_lang = normalize_language_code(video.get("default_language"))
    if snippet_lang:
        return (snippet_lang, "api_video_language")

    if channel:
        ch_lang = normalize_language_code(channel.get("default_language"))
        if ch_lang:
            return (ch_lang, "api_channel_language")

    # Lightweight script-based heuristic only for unambiguous scripts or strong diacritics.
    sample = f"{video.get('title', '')} {video.get('description_snippet', '')}".strip()
    if sample:
        cyrillic_count = len(_CYRILLIC_RE.findall(sample))
        devanagari_count = len(_DEVANAGARI_RE.findall(sample))
        if cyrillic_count >= 5:
            return ("ru", "script_heuristic_cyrillic")
        if devanagari_count >= 4:
            return ("hi", "script_heuristic_devanagari")
        if len(_PORTUGUESE_HINTS_RE.findall(sample)) >= 2 and any(ch in sample.lower() for ch in ("ã", "õ", "ç")):
            return ("pt", "script_heuristic_diacritics")
        if len(_SPANISH_HINTS_RE.findall(sample)) >= 2 and any(ch in sample.lower() for ch in ("ñ", "¿", "¡")):
            return ("es", "script_heuristic_diacritics")

    return (None, "unknown")


def parse_subscriber_count(raw_stats: Dict[str, Any]) -> Tuple[Optional[int], bool]:
    """Extract (subscriber_count, is_hidden) safely. Never coerces hidden/missing to 0."""
    hidden = bool(raw_stats.get("hiddenSubscriberCount", False))
    raw_val = raw_stats.get("subscriberCount")
    if hidden or raw_val is None or raw_val == "":
        return (None, True if hidden else False)
    try:
        parsed = int(raw_val)
        return (parsed if parsed >= 0 else None, False)
    except (TypeError, ValueError):
        return (None, False)


def parse_non_negative_int(value: Any) -> Optional[int]:
    """Safely parse API string integers without inventing zeros on missing values."""
    if value is None or value == "":
        return None
    try:
        parsed = int(value)
        return parsed if parsed >= 0 else None
    except (TypeError, ValueError):
        return None


def compute_published_window(
    filters: StrictFilters, now: Optional[datetime] = None
) -> Tuple[Optional[datetime], Optional[datetime]]:
    """Resolve effective (after_utc, before_utc) video publication window."""
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    after_dt: Optional[datetime] = None
    before_dt: Optional[datetime] = None

    if filters.published_after:
        after_dt = parse_iso_datetime(filters.published_after)
    elif filters.published_within_days is not None:
        after_dt = ref_now - timedelta(days=filters.published_within_days)

    if filters.published_before:
        before_dt = parse_iso_datetime(filters.published_before, end_of_day=True)

    return (after_dt, before_dt)


def compute_channel_creation_window(
    filters: StrictFilters, now: Optional[datetime] = None
) -> Tuple[Optional[datetime], Optional[datetime]]:
    """Resolve effective (created_after_utc, created_before_utc) window."""
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    after_dt: Optional[datetime] = None
    before_dt: Optional[datetime] = None

    if filters.channel_created_after:
        after_dt = parse_iso_datetime(filters.channel_created_after)
    if filters.channel_age_max_days is not None:
        age_cutoff = ref_now - timedelta(days=filters.channel_age_max_days)
        after_dt = max(after_dt, age_cutoff) if after_dt is not None else age_cutoff
    if filters.channel_created_before:
        before_dt = parse_iso_datetime(filters.channel_created_before, end_of_day=True)

    return (after_dt, before_dt)


# ---------------------------------------------------------------------------
# Strict Deterministic Filtering
# ---------------------------------------------------------------------------


def detect_clip_or_vlog_signals(
    video: Dict[str, Any], channel: Optional[Dict[str, Any]] = None
) -> List[str]:
    """Return deterministic keyword signals indicating movie/TV clips, reactions, or live vlogs."""
    parts = [
        str(video.get("title") or ""),
        str(video.get("description_snippet") or ""),
        " ".join(f"#{str(t).lstrip('#')}" for t in (video.get("tags") or [])),
    ]
    if channel:
        parts.append(str(channel.get("title") or ""))
        parts.append(str(channel.get("description_snippet") or ""))
    blob = " ".join(parts).lower()
    hits = [kw for kw in _CLIP_VLOG_KEYWORDS if kw in blob]
    return hits


def check_candidate_strict_filters(
    video: Dict[str, Any],
    channel: Dict[str, Any],
    filters: StrictFilters,
    *,
    now: Optional[datetime] = None,
    post_validation_metrics: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, List[str]]:
    """Evaluate all strict filters against a (video, channel) candidate.

    Returns (passed, rejection_reasons). Every check is deterministic and never
    silently relaxed.
    """
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    reasons: List[str] = []

    # 1. Content format
    v_format = video.get("format_estimate") or classify_video_format(
        video.get("duration_seconds"),
        video.get("title", ""),
        video.get("description_snippet", ""),
        video.get("tags"),
        video.get("live_broadcast_content", "none"),
    )[0]
    if v_format == "live":
        reasons.append("live_stream_excluded")
    elif filters.content_format == "shorts" and v_format != "shorts":
        reasons.append(f"format_mismatch:{v_format}")
    elif filters.content_format == "long" and v_format != "long":
        reasons.append(f"format_mismatch:{v_format}")

    # 2. Subscriber count (strict, never treat hidden/unknown as 0)
    subs = channel.get("subscriber_count")
    subs_hidden = bool(channel.get("subscriber_count_hidden", False))
    has_sub_limit = filters.min_subscribers is not None or filters.max_subscribers is not None
    if subs is None:
        if has_sub_limit and not filters.allow_hidden_subscribers:
            reasons.append("subscriber_count_hidden" if subs_hidden else "subscriber_count_unavailable")
    else:
        if filters.min_subscribers is not None and subs < filters.min_subscribers:
            reasons.append(f"subscribers_below_min:{subs}<{filters.min_subscribers}")
        if filters.max_subscribers is not None and subs > filters.max_subscribers:
            reasons.append(f"subscribers_above_max:{subs}>{filters.max_subscribers}")

    # 3. Video views
    views = video.get("view_count")
    min_views_req = filters.effective_min_views(v_format)
    if views is None:
        reasons.append("view_count_unavailable")
    else:
        if views < min_views_req:
            reasons.append(f"views_below_min:{views}<{min_views_req}")
        if filters.max_views is not None and views > filters.max_views:
            reasons.append(f"views_above_max:{views}>{filters.max_views}")

    # 4. Video publication date
    pub_after, pub_before = compute_published_window(filters, ref_now)
    v_pub_raw = video.get("published_at")
    if pub_after is not None or pub_before is not None:
        if not v_pub_raw:
            reasons.append("video_published_at_unavailable")
        else:
            v_pub_dt = parse_iso_datetime(v_pub_raw)
            if pub_after is not None and v_pub_dt < pub_after:
                reasons.append("video_too_old")
            if pub_before is not None and v_pub_dt > pub_before:
                reasons.append("video_after_window")

    # 5. Channel age / creation date
    ch_after, ch_before = compute_channel_creation_window(filters, ref_now)
    ch_pub_raw = channel.get("published_at")
    if ch_after is not None or ch_before is not None:
        if not ch_pub_raw:
            reasons.append("channel_created_at_unavailable")
        else:
            ch_pub_dt = parse_iso_datetime(ch_pub_raw)
            if ch_after is not None and ch_pub_dt < ch_after:
                reasons.append("channel_older_than_limit")
            if ch_before is not None and ch_pub_dt > ch_before:
                reasons.append("channel_newer_than_limit")

    # 6. Public channel video count
    video_count = channel.get("video_count")
    if filters.min_channel_videos is not None or filters.max_channel_videos is not None:
        if video_count is None:
            reasons.append("channel_video_count_unavailable")
        else:
            if filters.min_channel_videos is not None and video_count < filters.min_channel_videos:
                reasons.append(f"channel_videos_below_min:{video_count}<{filters.min_channel_videos}")
            if filters.max_channel_videos is not None and video_count > filters.max_channel_videos:
                reasons.append(f"channel_videos_above_max:{video_count}>{filters.max_channel_videos}")

    # 7. Content language (distinguished from channel country)
    if filters.content_language:
        detected_lang = video.get("content_language")
        if detected_lang is None:
            detected_lang, _ = detect_content_language(video, channel)
        if detected_lang is None:
            reasons.append("content_language_unknown")
        elif detected_lang != filters.content_language:
            reasons.append(f"content_language_mismatch:{detected_lang}!={filters.content_language}")

    # 7b. Optional movie-clip / live-vlog exclusion
    if filters.exclude_clips_vlogs:
        clip_hits = detect_clip_or_vlog_signals(video, channel)
        if clip_hits:
            reasons.append(f"clip_or_vlog_excluded:{clip_hits[0]}")

    # 8. Breakout performance thresholds (video-level)
    if filters.min_views_to_subs_ratio is not None:
        if subs is None or views is None:
            reasons.append("views_to_subs_ratio_unavailable")
        else:
            effective_ratio = float(views) / float(subs) if subs > 0 else float(views)
            if effective_ratio < filters.min_views_to_subs_ratio:
                reasons.append(
                    f"ratio_below_min:{effective_ratio:.2f}<{filters.min_views_to_subs_ratio}"
                )

    if filters.min_avg_views_per_day is not None:
        if views is None or not v_pub_raw:
            reasons.append("avg_views_per_day_unavailable")
        else:
            age_days = max((ref_now - parse_iso_datetime(v_pub_raw)).total_seconds() / 86400.0, 1.0)
            avg_per_day = float(views) / age_days
            if avg_per_day < filters.min_avg_views_per_day:
                reasons.append(
                    f"avg_views_per_day_below_min:{avg_per_day:.1f}<{filters.min_avg_views_per_day}"
                )

    # 9. Post-validation repeatability thresholds (checked once recent uploads exist)
    if post_validation_metrics is not None:
        if filters.min_successful_recent_uploads is not None:
            succ = post_validation_metrics.get("successful_recent_uploads_count")
            if succ is None or succ < filters.min_successful_recent_uploads:
                reasons.append(
                    f"successful_uploads_below_min:{succ}<{filters.min_successful_recent_uploads}"
                )
        if filters.min_median_recent_views is not None:
            med = post_validation_metrics.get("median_recent_views")
            if med is None or med < filters.min_median_recent_views:
                reasons.append(
                    f"median_recent_views_below_min:{med}<{filters.min_median_recent_views}"
                )

    return (len(reasons) == 0, reasons)


def suggest_filter_relaxations(
    rejection_counts: Dict[str, int], filters: StrictFilters
) -> List[str]:
    """Return concrete suggestions when strict filters yield too few results."""
    if not rejection_counts:
        return ["Try increasing search depth (standard or deep) or broadening the search topic."]

    bucket_totals: Dict[str, int] = {}
    for reason, count in rejection_counts.items():
        prefix = reason.split(":")[0]
        bucket_totals[prefix] = bucket_totals.get(prefix, 0) + count

    ordered = sorted(bucket_totals.items(), key=lambda kv: kv[1], reverse=True)
    suggestions: List[str] = []
    for key, count in ordered[:3]:
        if key == "subscribers_above_max" and filters.max_subscribers is not None:
            next_cap = filters.max_subscribers * 2 if filters.max_subscribers < 50_000 else filters.max_subscribers * 3
            suggestions.append(
                f"Increase max subscribers from {filters.max_subscribers:,} to {next_cap:,} ({count} candidates excluded)."
            )
        elif key == "subscribers_below_min" and filters.min_subscribers is not None:
            suggestions.append(
                f"Lower min subscribers below {filters.min_subscribers:,} ({count} candidates excluded)."
            )
        elif key == "subscriber_count_hidden":
            suggestions.append(
                f"Allow hidden subscriber counts if you want to inspect channels hiding their count ({count} excluded)."
            )
        elif key == "views_below_min":
            current = filters.effective_min_views(filters.content_format)
            suggestions.append(
                f"Lower minimum views from {current:,} to {max(10_000, current // 2):,} ({count} candidates excluded)."
            )
        elif key == "video_too_old" and filters.published_within_days is not None:
            suggestions.append(
                f"Expand publication window beyond {filters.published_within_days} days ({count} candidates excluded)."
            )
        elif key == "channel_older_than_limit":
            suggestions.append(
                f"Relax channel creation age filter — older channels often pivot into new niches ({count} excluded)."
            )
        elif key == "channel_videos_above_max" and filters.max_channel_videos is not None:
            suggestions.append(
                f"Raise max channel videos above {filters.max_channel_videos} ({count} candidates excluded)."
            )
        elif key in ("content_language_mismatch", "content_language_unknown"):
            suggestions.append(
                f"Relax content language filter (many creators leave API language tags unset; {count} excluded)."
            )
        elif key == "format_mismatch":
            suggestions.append(
                f"Switch format filter to 'all' to include both Shorts and long-form ({count} excluded)."
            )
        elif key in ("ratio_below_min", "avg_views_per_day_below_min", "successful_uploads_below_min", "median_recent_views_below_min"):
            suggestions.append(
                f"Relax breakout threshold '{key}' ({count} candidates excluded)."
            )

    if not suggestions:
        suggestions.append("Increase search depth (standard/deep) to sample more candidate videos.")
    return suggestions
