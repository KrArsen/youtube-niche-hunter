"""Breakout detection, repeatability validation, and transparent opportunity scoring.

Separates deterministic quantitative metrics (0-65 points) from qualitative
LLM automation assessments (0-35 points) for a transparent 0-100 opportunity score.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import math
import re
import statistics
from typing import Any, Dict, List, Optional, Tuple

from filters import (
    DEFAULT_LONG_MIN_VIEWS,
    DEFAULT_SHORTS_MIN_VIEWS,
    RankingPreferences,
    StrictFilters,
    detect_clip_or_vlog_signals,
    parse_iso_datetime,
    subscriber_rounding_bounds,
)

_TOKEN_RE = re.compile(r"[a-zA-Z0-9\u0400-\u04FF]+")
_GENERIC_TITLE_WORDS = frozenset({
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "at", "for", "with",
    "is", "are", "was", "were", "be", "this", "that", "it", "you", "your", "my",
    "shorts", "short", "youtubeshorts", "viral", "viralshorts", "fyp", "trending",
    "subscribe", "video", "part", "new", "best", "top", "watch", "wait", "until",
    "end", "funny", "memes", "meme", "reels", "tiktok", "как", "это", "что",
    "для", "или", "под", "про", "без", "при", "его", "она", "они", "все", "всё",
})


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _log_scale_score(value: float, low_ref: float, high_ref: float, max_points: float) -> float:
    """Smooth logarithmic scaling from low_ref (0 pts) to high_ref (max_points)."""
    if value <= 0 or high_ref <= low_ref:
        return 0.0
    if value <= low_ref:
        return round(max_points * 0.15 * (value / low_ref), 2) if low_ref > 0 else 0.0
    num = math.log10(value) - math.log10(low_ref)
    den = math.log10(high_ref) - math.log10(low_ref)
    ratio = _clamp(num / den, 0.0, 1.0)
    return round(max_points * (0.15 + 0.85 * ratio), 2)


def compute_video_metrics(
    video: Dict[str, Any],
    channel: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Calculate deterministic video & channel breakout metrics.

    Note: avg_views_per_day_since_pub is lifetime average views/day since
    publication, NOT instantaneous current view velocity.
    """
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    views = video.get("view_count")
    subs = channel.get("subscriber_count")
    subs_hidden = bool(channel.get("subscriber_count_hidden", False))

    # Publication age
    pub_raw = video.get("published_at")
    video_age_days: Optional[float] = None
    avg_views_per_day: Optional[float] = None
    if pub_raw:
        delta_seconds = max(0.0, (ref_now - parse_iso_datetime(pub_raw)).total_seconds())
        video_age_days = round(delta_seconds / 86400.0, 2)
        if views is not None:
            # Floor age to 1.0 day to prevent extreme extrapolation on <24h uploads.
            avg_views_per_day = round(float(views) / max(video_age_days, 1.0), 1)

    # Channel creation age
    ch_pub_raw = channel.get("published_at")
    channel_age_days: Optional[int] = None
    if ch_pub_raw:
        ch_delta = max(0.0, (ref_now - parse_iso_datetime(ch_pub_raw)).total_seconds())
        channel_age_days = int(ch_delta // 86400)

    # Views-to-subscribers ratio (never divide by 0, never treat hidden as 0)
    ratio: Optional[float] = None
    ratio_note: Optional[str] = None
    if views is None:
        ratio_note = "video view count unavailable"
    elif subs is None:
        ratio_note = "subscriber count hidden" if subs_hidden else "subscriber count unavailable"
    elif subs == 0:
        ratio = None
        ratio_note = "0 reported subscribers; raw ratio undefined"
    else:
        ratio = round(float(views) / float(subs), 2)

    # Subscriber rounding disclosure
    sub_bounds: Optional[List[int]] = None
    sub_is_rounded = False
    if subs is not None:
        lo, hi, is_rounded = subscriber_rounding_bounds(subs)
        sub_bounds = [lo, hi]
        sub_is_rounded = is_rounded

    return {
        "video_age_days": video_age_days,
        "avg_views_per_day_since_pub": avg_views_per_day,
        "avg_views_per_day_note": "Lifetime average since publication, not live velocity.",
        "channel_age_days": channel_age_days,
        "views_to_subs_ratio": ratio,
        "views_to_subs_ratio_note": ratio_note,
        "subscriber_count_bounds": sub_bounds,
        "subscriber_count_is_rounded": sub_is_rounded,
    }


def analyze_recent_uploads(
    recent_videos: List[Dict[str, Any]],
    *,
    target_format: str = "all",
    success_view_threshold: Optional[int] = None,
    channel_published_at: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Compute repeatability, upload frequency, concentration, and pivot signals."""
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    # Separate format-aligned uploads so Shorts and long-form are never equated.
    if target_format in ("shorts", "long"):
        scoped = [v for v in recent_videos if v.get("format_estimate") == target_format]
        # Fall back to all non-live videos only if none matched the heuristic tag.
        if not scoped:
            scoped = [v for v in recent_videos if v.get("format_estimate") != "live"]
            format_scope_note = "no exact format-matched recent uploads; computed across all recent uploads"
        else:
            format_scope_note = f"computed on {len(scoped)} recent {target_format} uploads"
    else:
        scoped = [v for v in recent_videos if v.get("format_estimate") != "live"]
        format_scope_note = f"computed across {len(scoped)} recent uploads (all formats)"

    view_values = [v["view_count"] for v in scoped if isinstance(v.get("view_count"), int)]
    pub_dates = sorted(
        [parse_iso_datetime(v["published_at"]) for v in scoped if v.get("published_at")]
    )

    if not view_values:
        return {
            "recent_uploads_analyzed": 0,
            "format_scope_note": format_scope_note,
            "median_recent_views": None,
            "max_recent_views": None,
            "avg_recent_views": None,
            "successful_recent_uploads_count": 0,
            "success_view_threshold": success_view_threshold,
            "top_video_view_share": None,
            "consistency_score": 0.0,
            "recent_upload_frequency_per_week": None,
            "recent_strategy_start_date": None,
            "possible_niche_pivot": False,
            "niche_pivot_note": None,
        }

    # Determine format-appropriate success threshold if not passed explicitly.
    if success_view_threshold is None:
        shorts_count = sum(1 for v in scoped if v.get("format_estimate") == "shorts")
        dominant_shorts = shorts_count >= max(1, len(scoped) / 2)
        threshold = DEFAULT_SHORTS_MIN_VIEWS if (target_format == "shorts" or (target_format == "all" and dominant_shorts)) else DEFAULT_LONG_MIN_VIEWS
    else:
        threshold = success_view_threshold

    median_views = int(round(statistics.median(view_values)))
    max_views = max(view_values)
    total_views = sum(view_values)
    avg_views = round(total_views / len(view_values), 1)
    successful_count = sum(1 for v in view_values if v >= threshold)

    top_share = round(max_views / total_views, 3) if total_views > 0 else 1.0

    # Consistency combines median-to-max ratio and fraction of videos reaching >= 25% of median.
    if max_views > 0 and len(view_values) >= 2:
        med_to_max = median_views / max_views
        floor_line = max(1, int(median_views * 0.25))
        above_floor_ratio = sum(1 for v in view_values if v >= floor_line) / len(view_values)
        # Discount consistency if top video accounts for almost everything.
        spread_factor = max(0.0, 1.0 - max(0.0, top_share - 0.5) * 1.6)
        consistency = round(_clamp(0.5 * med_to_max + 0.25 * above_floor_ratio + 0.25 * spread_factor, 0.0, 1.0), 3)
    elif len(view_values) == 1:
        consistency = 0.0
    else:
        consistency = 0.0

    # Upload frequency (uploads per week across observed recent upload span)
    upload_freq: Optional[float] = None
    strategy_start: Optional[str] = None
    possible_pivot = False
    pivot_note: Optional[str] = None

    if pub_dates:
        earliest_recent = pub_dates[0]
        latest_recent = pub_dates[-1]
        strategy_start = earliest_recent.date().isoformat()

        if len(pub_dates) >= 2:
            span_days = max((latest_recent - earliest_recent).total_seconds() / 86400.0, 1.0)
            upload_freq = round((len(pub_dates) - 1) / (span_days / 7.0), 2)
        else:
            age_since_only = max((ref_now - earliest_recent).total_seconds() / 86400.0, 7.0)
            upload_freq = round(7.0 / age_since_only, 2)

        # Distinguish channel creation date from recent content strategy start.
        max_gap_days = 0.0
        gap_resume_date: Optional[str] = None
        for idx in range(1, len(pub_dates)):
            gap = (pub_dates[idx] - pub_dates[idx - 1]).total_seconds() / 86400.0
            if gap > max_gap_days:
                max_gap_days = gap
                gap_resume_date = pub_dates[idx].date().isoformat()

        if max_gap_days >= 90 and gap_resume_date:
            possible_pivot = True
            strategy_start = gap_resume_date
            pivot_note = (
                f"Detected {int(max_gap_days)}-day upload hiatus before {gap_resume_date}; "
                "current format may have started recently on an older channel."
            )
        elif channel_published_at:
            ch_created = parse_iso_datetime(channel_published_at)
            dormant_days = (earliest_recent - ch_created).total_seconds() / 86400.0
            if dormant_days >= 180 and len(recent_videos) < 20:
                possible_pivot = True
                pivot_note = (
                    f"Channel created {ch_created.date().isoformat()}, but observed uploads start "
                    f"{earliest_recent.date().isoformat()} ({int(dormant_days)} days later) — possible pivot or dormant revival."
                )

    return {
        "recent_uploads_analyzed": len(view_values),
        "format_scope_note": format_scope_note,
        "median_recent_views": median_views,
        "max_recent_views": max_views,
        "avg_recent_views": avg_views,
        "successful_recent_uploads_count": successful_count,
        "success_view_threshold": threshold,
        "top_video_view_share": top_share,
        "consistency_score": consistency,
        "recent_upload_frequency_per_week": upload_freq,
        "recent_strategy_start_date": strategy_start,
        "possible_niche_pivot": possible_pivot,
        "niche_pivot_note": pivot_note,
    }


def classify_channel_pattern(
    channel: Dict[str, Any],
    video: Dict[str, Any],
    video_metrics: Dict[str, Any],
    repeat_metrics: Optional[Dict[str, Any]],
) -> Tuple[str, str]:
    """Classify channel into one of the four breakout archetypes (or moderate_performer).

    Returns (classification_code, explanation).
    """
    subs = channel.get("subscriber_count")
    ch_age_days = video_metrics.get("channel_age_days")
    ratio = video_metrics.get("views_to_subs_ratio")
    v_format = video.get("format_estimate", "long")

    # Format-calibrated ratio benchmarks (Shorts naturally get higher views/sub than long-form)
    strong_ratio = 20.0 if v_format == "shorts" else 5.0
    breakout_ratio = 8.0 if v_format == "shorts" else 2.5
    established_subs = 100_000

    # 1. Established channel check
    if subs is not None and subs >= established_subs and (ratio is None or ratio < strong_ratio):
        return (
            "established_channel",
            f"Large existing subscriber base ({subs:,}) without disproportionate small-channel breakout ratio.",
        )
    if (
        subs is not None
        and subs >= 50_000
        and ch_age_days is not None
        and ch_age_days >= 365
        and (ratio is None or ratio < breakout_ratio)
    ):
        return (
            "established_channel",
            f"Mature channel ({subs:,} subs, {ch_age_days} days old) with standard ratio relative to audience size.",
        )

    # 2. Repeatability-backed classification (when recent uploads were fetched)
    if repeat_metrics and repeat_metrics.get("recent_uploads_analyzed", 0) >= 2:
        n_analyzed = repeat_metrics["recent_uploads_analyzed"]
        succ_count = repeat_metrics.get("successful_recent_uploads_count", 0)
        top_share = repeat_metrics.get("top_video_view_share")
        median_views = repeat_metrics.get("median_recent_views") or 0
        threshold = repeat_metrics.get("success_view_threshold") or (
            DEFAULT_SHORTS_MIN_VIEWS if v_format == "shorts" else DEFAULT_LONG_MIN_VIEWS
        )

        # Single viral outlier: either top video dominates the recent sample OR the
        # discovered viral hit is no longer repeated across >=3 newer uploads (0 recent hits, tiny median).
        best_views = video.get("view_count") or 0
        if (
            n_analyzed >= 3
            and succ_count <= 1
            and median_views < threshold * 0.25
            and (
                (top_share is not None and top_share >= 0.72)
                or (succ_count == 0 and best_views >= threshold)
            )
        ):
            if succ_count == 0 and best_views >= threshold:
                return (
                    "single_viral_outlier",
                    f"Discovered hit ({best_views:,} views) was not repeated across the {n_analyzed} newest uploads "
                    f"(0 uploads >= {threshold:,}; median {median_views:,} views).",
                )
            return (
                "single_viral_outlier",
                f"Top video accounts for {top_share * 100:.0f}% of recent views ({n_analyzed} uploads analyzed); "
                f"median recent views ({median_views:,}) remain low.",
            )

        # Repeatable high-performing format: multiple strong hits + broad distribution.
        if (
            succ_count >= 3
            and (top_share is None or top_share < 0.65)
            and median_views >= threshold * 0.35
        ):
            return (
                "repeatable_high_performing_format",
                f"{succ_count} of {n_analyzed} recent uploads hit >= {threshold:,} views "
                f"(median {median_views:,}, top video share {(top_share or 0) * 100:.0f}%).",
            )

        # Emerging breakout channel: 2 hits, or strong breakout ratio with early momentum.
        is_strong_ratio = (ratio is not None and ratio >= breakout_ratio) or (subs == 0)
        if succ_count >= 2 or (is_strong_ratio and (top_share is None or top_share < 0.85)):
            return (
                "emerging_breakout_channel",
                f"Strong early traction ({succ_count} high-performing recent uploads; "
                f"views/subs ratio {ratio if ratio is not None else 'n/a'}).",
            )

        # If 2 uploads and 1 big hit: still emerging, not enough history to call outlier yet.
        if n_analyzed < 3 and succ_count >= 1:
            return (
                "emerging_breakout_channel",
                f"Only {n_analyzed} recent uploads available; early breakout signal requires monitoring.",
            )

        return (
            "moderate_performer",
            f"Recent uploads ({n_analyzed}) show modest consistency (median {median_views:,} views).",
        )

    # 3. Pre-validation classification (single video only)
    if (ratio is not None and ratio >= breakout_ratio) or (subs == 0 and (video.get("view_count") or 0) >= 50_000):
        return (
            "emerging_breakout_channel",
            "Breakout video-to-subscriber ratio detected; recent upload history not yet validated.",
        )

    return ("moderate_performer", "Standard performance based on single observed video.")


def compute_deterministic_score(
    channel: Dict[str, Any],
    video: Dict[str, Any],
    video_metrics: Dict[str, Any],
    repeat_metrics: Optional[Dict[str, Any]],
    classification: str,
    *,
    ranking_preferences: Optional[RankingPreferences] = None,
) -> Dict[str, Any]:
    """Calculate the deterministic portion (0-65 points) of the 0-100 Opportunity Score.

    Weights (Section 11):
    - Breakout performance: 0-30 points
    - Recent performance:   0-20 points
    - Repeatability:        0-15 points
    (Qualitative LLM layers add Automation 0-25 + Low complexity 0-10 = 35 points.)
    """
    prefs = ranking_preferences or RankingPreferences()
    v_format = video.get("format_estimate", "long")
    is_shorts = v_format == "shorts"

    views = video.get("view_count") or 0
    subs = channel.get("subscriber_count")
    ratio = video_metrics.get("views_to_subs_ratio")
    avg_per_day = video_metrics.get("avg_views_per_day_since_pub") or 0.0
    video_age_days = video_metrics.get("video_age_days")

    # 1. Breakout performance (0-30 pts) — format-calibrated
    # Shorts typically reach higher views/sub than long-form; calibrate separately!
    if ratio is not None:
        ratio_pts = _log_scale_score(
            ratio,
            low_ref=5.0 if is_shorts else 1.5,
            high_ref=500.0 if is_shorts else 80.0,
            max_points=24.0,
        )
    elif subs == 0 and views > 0:
        ratio_pts = 22.0  # Strong breakout signal with 0 reported subs, capped slightly for uncertainty.
    else:
        # Hidden/unknown subscriber count: conservative mid-low credit, never inflated.
        ratio_pts = 8.0

    # Small-channel discovery bonus (0-6 pts)
    if subs is None:
        size_bonus = 1.5
    elif subs <= 1_000:
        size_bonus = 6.0
    elif subs <= 5_000:
        size_bonus = 5.0
    elif subs <= 10_000:
        size_bonus = 4.0
    elif subs <= 50_000:
        size_bonus = 2.5
    else:
        size_bonus = 0.5

    breakout_points = round(_clamp(ratio_pts + size_bonus, 0.0, 30.0), 1)

    # 2. Recent performance (0-20 pts) — format-calibrated views + lifetime avg/day + recency
    views_pts = _log_scale_score(
        float(views),
        low_ref=50_000.0 if is_shorts else 20_000.0,
        high_ref=5_000_000.0 if is_shorts else 1_500_000.0,
        max_points=10.0,
    )
    pace_pts = _log_scale_score(
        float(avg_per_day),
        low_ref=2_000.0 if is_shorts else 800.0,
        high_ref=250_000.0 if is_shorts else 75_000.0,
        max_points=8.0,
    )
    if video_age_days is not None and video_age_days <= 14:
        recency_pts = 2.0
    elif video_age_days is not None and video_age_days <= 30:
        recency_pts = 1.4
    elif video_age_days is not None and video_age_days <= 90:
        recency_pts = 0.7
    else:
        recency_pts = 0.2
    recent_performance_points = round(_clamp(views_pts + pace_pts + recency_pts, 0.0, 20.0), 1)

    # 3. Repeatability (0-15 pts)
    if repeat_metrics and repeat_metrics.get("recent_uploads_analyzed", 0) >= 2:
        succ = repeat_metrics.get("successful_recent_uploads_count", 0)
        consistency = repeat_metrics.get("consistency_score", 0.0)
        top_share = repeat_metrics.get("top_video_view_share") or 1.0
        n_analyzed = repeat_metrics["recent_uploads_analyzed"]

        hit_pts = min(succ, 5) * 1.8  # up to 9.0 pts
        cons_pts = consistency * 6.0  # up to 6.0 pts
        raw_repeat = hit_pts + cons_pts

        if prefs.penalize_single_outlier and classification == "single_viral_outlier":
            raw_repeat = min(raw_repeat, 3.0)
        elif n_analyzed < 3:
            # Few uploads -> cap repeatability until more data exists
            raw_repeat = min(raw_repeat, 7.5)
        elif top_share >= 0.75:
            raw_repeat *= 0.65

        repeatability_points = round(_clamp(raw_repeat, 0.0, 15.0), 1)
    else:
        # Recent uploads not yet validated or single upload only -> neutral conservative score
        repeatability_points = 4.0

    # Extra mild ranking preference adjustments
    if prefs.prefer_repeatable and classification == "repeatable_high_performing_format":
        repeatability_points = round(min(15.0, repeatability_points + 1.0), 1)

    deterministic_total = round(
        breakout_points + recent_performance_points + repeatability_points, 1
    )

    # Deterministic data confidence
    confidence_reasons: List[str] = []
    if subs is None:
        confidence_reasons.append("subscriber count hidden or unavailable")
    if video_metrics.get("subscriber_count_is_rounded"):
        confidence_reasons.append("subscriber count rounded to 3 significant figures by YouTube")
    if not repeat_metrics or repeat_metrics.get("recent_uploads_analyzed", 0) < 3:
        confidence_reasons.append("fewer than 3 recent uploads analyzed")
    if video.get("format_confidence") == "low" and is_shorts:
        confidence_reasons.append("Shorts status inferred from duration only (no native API flag)")

    if subs is None or not repeat_metrics or repeat_metrics.get("recent_uploads_analyzed", 0) < 2:
        data_confidence = "Low"
    elif len(confidence_reasons) >= 2:
        data_confidence = "Medium"
    else:
        data_confidence = "High"

    return {
        "deterministic_total": deterministic_total,
        "deterministic_max": 65.0,
        "breakdown": {
            "breakout_performance": breakout_points,
            "breakout_max": 30.0,
            "recent_performance": recent_performance_points,
            "recent_performance_max": 20.0,
            "repeatability": repeatability_points,
            "repeatability_max": 15.0,
        },
        "data_confidence": data_confidence,
        "confidence_notes": confidence_reasons,
        "note": "Deterministic score (0-65) measures observed channel traction only, not probability of success.",
    }


def combine_opportunity_score(
    deterministic_score: Dict[str, Any],
    automation_potential_points: float,
    low_complexity_points: float,
    *,
    metadata_only: bool = True,
) -> Dict[str, Any]:
    """Combine deterministic (0-65) and LLM qualitative (0-35) scores into 0-100 total.

    Enforces confidence downgrade when analysis is metadata-only (Section 10).
    """
    det_total = float(deterministic_score["deterministic_total"])
    auto_pts = round(_clamp(float(automation_potential_points), 0.0, 25.0), 1)
    comp_pts = round(_clamp(float(low_complexity_points), 0.0, 10.0), 1)
    qual_total = round(auto_pts + comp_pts, 1)
    total = round(_clamp(det_total + qual_total, 0.0, 100.0), 1)

    base_conf = deterministic_score.get("data_confidence", "Medium")
    if metadata_only:
        # Metadata-only qualitative assessment cannot be High confidence.
        overall_confidence = "Low" if base_conf == "Low" else "Medium"
    else:
        overall_confidence = base_conf

    return {
        "opportunity_score": total,
        "max_score": 100.0,
        "deterministic_subtotal": det_total,
        "qualitative_subtotal": qual_total,
        "components": {
            "breakout_performance": deterministic_score["breakdown"]["breakout_performance"],
            "recent_performance": deterministic_score["breakdown"]["recent_performance"],
            "repeatability": deterministic_score["breakdown"]["repeatability"],
            "automation_potential": auto_pts,
            "low_production_complexity": comp_pts,
        },
        "confidence": overall_confidence,
        "analysis_basis": "metadata_only" if metadata_only else "media_inspected",
        "disclaimer": "Opportunity score is a structured research heuristic, not a probability of success.",
    }


def _tokenize_title(title: str) -> List[str]:
    # Strip hashtags first so #shorts/#viral don't distort template similarity
    without_tags = re.sub(r"#\S+", " ", title or "")
    tokens = [t.lower() for t in _TOKEN_RE.findall(without_tags)]
    return [t for t in tokens if len(t) >= 2 and t not in _GENERIC_TITLE_WORDS]


def analyze_pipeline_fingerprint(
    channel: Dict[str, Any],
    best_video: Dict[str, Any],
    recent_videos: Optional[List[Dict[str, Any]]],
    *,
    video_metrics: Optional[Dict[str, Any]] = None,
    repeat_metrics: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute deterministic automation-pipeline metadata signals (0 extra API quota).

    Signals are structural indicators (template repetition, tight duration cluster,
    high young-channel upload cadence, clip/vlog noise) — never proof of AI/code use.
    """
    videos = [v for v in (recent_videos or []) if v.get("format_estimate") != "live"]
    if best_video and all(v.get("video_id") != best_video.get("video_id") for v in videos):
        videos = [best_video] + videos

    # 1. Title template repetition (pairwise Jaccard + recurring 2-grams)
    token_sets: List[set[str]] = []
    bigram_counts: Counter[str] = Counter()
    for v in videos[:15]:
        toks = _tokenize_title(v.get("title", ""))
        if toks:
            token_sets.append(set(toks))
            seen_bg = set()
            for i in range(len(toks) - 1):
                bg = f"{toks[i]} {toks[i + 1]}"
                if bg not in seen_bg:
                    bigram_counts[bg] += 1
                    seen_bg.add(bg)

    title_template_score = 0.0
    if len(token_sets) >= 3:
        pair_sims: List[float] = []
        for i in range(len(token_sets)):
            for j in range(i + 1, len(token_sets)):
                union = len(token_sets[i] | token_sets[j])
                if union > 0:
                    pair_sims.append(len(token_sets[i] & token_sets[j]) / union)
        avg_jaccard = sum(pair_sims) / len(pair_sims) if pair_sims else 0.0
        max_bg_share = (
            (bigram_counts.most_common(1)[0][1] / len(token_sets)) if bigram_counts else 0.0
        )
        title_template_score = round(_clamp(0.65 * avg_jaccard + 0.35 * max_bg_share, 0.0, 1.0), 3)

    recurring_phrases = [
        phrase for phrase, cnt in bigram_counts.most_common(5) if cnt >= 2
    ]

    # 2. Duration consistency across recent uploads (tight cluster -> scripted/templated render)
    durations = [
        int(v["duration_seconds"])
        for v in videos[:15]
        if isinstance(v.get("duration_seconds"), int) and v["duration_seconds"] > 0
    ]
    duration_stddev: Optional[float] = None
    duration_cv: Optional[float] = None
    duration_label = "insufficient_data"
    if len(durations) >= 3:
        mean_dur = statistics.mean(durations)
        duration_stddev = round(statistics.pstdev(durations), 1)
        duration_cv = round(duration_stddev / mean_dur, 3) if mean_dur > 0 else None
        if duration_cv is not None:
            if duration_cv <= 0.25:
                duration_label = "tight"
            elif duration_cv <= 0.50:
                duration_label = "moderate"
            else:
                duration_label = "wide"

    # 3. High upload cadence on a young channel (<120 days)
    ch_age = (video_metrics or {}).get("channel_age_days")
    freq_wk = (repeat_metrics or {}).get("recent_upload_frequency_per_week")
    vid_cnt = channel.get("video_count")
    high_cadence_young = False
    if ch_age is not None and ch_age <= 120:
        per_day_total = (vid_cnt / max(ch_age, 1)) if isinstance(vid_cnt, int) else 0.0
        if (freq_wk is not None and freq_wk >= 5.0) or per_day_total >= 0.7:
            high_cadence_young = True

    # 4. Clip-farm / live-vlog negative signals across channel + sampled videos
    clip_signals: List[str] = []
    seen_sig: set[str] = set()
    for v in videos[:6]:
        for sig in detect_clip_or_vlog_signals(v, channel):
            if sig not in seen_sig:
                seen_sig.add(sig)
                clip_signals.append(sig)
    is_clip_or_vlog = len(clip_signals) > 0

    # Auxiliary 0-10 pipeline signal score (separate from 0-65 deterministic breakout score)
    sig_pts = 0.0
    sig_pts += min(4.5, title_template_score * 9.0)
    if duration_label == "tight":
        sig_pts += 3.0
    elif duration_label == "moderate":
        sig_pts += 1.5
    if high_cadence_young:
        sig_pts += 2.5
    if is_clip_or_vlog:
        sig_pts = max(0.0, sig_pts - 4.0)
    sig_pts = round(_clamp(sig_pts, 0.0, 10.0), 1)

    return {
        "title_template_score": title_template_score,
        "recurring_title_phrases": recurring_phrases,
        "duration_stddev_seconds": duration_stddev,
        "duration_cv": duration_cv,
        "duration_consistency": duration_label,
        "high_cadence_young_channel": high_cadence_young,
        "clip_or_vlog_signals": clip_signals[:5],
        "is_likely_clip_or_vlog": is_clip_or_vlog,
        "pipeline_signal_score": sig_pts,
        "note": "Metadata-only structural fingerprint; indicators of templated production, not proof of AI or code.",
    }


def extract_seed_queries(
    channel: Dict[str, Any],
    recent_videos: List[Dict[str, Any]],
    *,
    content_format: str = "shorts",
    max_queries: int = 3,
) -> List[Dict[str, str]]:
    """Extract 2-3 distinctive micro-niche queries from a seed channel for sibling discovery."""
    suffix = " #shorts" if content_format == "shorts" else ""
    candidates: List[str] = []

    # 1. Recurring 2-grams from recent video titles (strongest format signature)
    fp = analyze_pipeline_fingerprint(channel, recent_videos[0] if recent_videos else {}, recent_videos)
    for phrase in fp.get("recurring_title_phrases") or []:
        candidates.append(f"{phrase}{suffix}")

    # 2. Most frequent non-generic video tags across recent uploads
    tag_counts: Counter[str] = Counter()
    for v in recent_videos[:15]:
        for t in v.get("tags") or []:
            clean = re.sub(r"[^a-zA-Z0-9\u0400-\u04FF\s-]", "", str(t)).strip().lower()
            if len(clean) >= 3 and clean not in _GENERIC_TITLE_WORDS:
                tag_counts[clean] += 1

    top_tags = [t for t, _ in tag_counts.most_common(6)]
    if len(top_tags) >= 2:
        candidates.append(f"{top_tags[0]} {top_tags[1]}{suffix}")
    if len(top_tags) >= 3:
        candidates.append(f"{top_tags[0]} {top_tags[2]}{suffix}")
    elif len(top_tags) == 1:
        candidates.append(f"{top_tags[0]}{suffix}")

    # 3. Fallback: top content words from best-performing video title
    if recent_videos:
        best = max(recent_videos, key=lambda v: v.get("view_count") or 0)
        toks = _tokenize_title(best.get("title", ""))
        if len(toks) >= 2:
            candidates.append(f"{' '.join(toks[:3])}{suffix}")

    # Deduplicate while preserving priority order
    seen: set[str] = set()
    queries: List[Dict[str, str]] = []
    for q in candidates:
        norm = " ".join(q.lower().split())
        if norm and norm not in seen:
            seen.add(norm)
            queries.append({"category": "seed_expand", "query": q.strip(), "order": "viewCount"})
        if len(queries) >= max_queries:
            break
    return queries


def sort_candidates(
    candidates: List[Dict[str, Any]], preferences: RankingPreferences
) -> List[Dict[str, Any]]:
    """Sort scored candidate records deterministically according to RankingPreferences."""

    def sort_key(item: Dict[str, Any]) -> Tuple[Any, ...]:
        score = item.get("deterministic_score", {}).get("deterministic_total", 0.0)
        metrics = item.get("metrics", {})
        repeat = item.get("repeatability") or {}
        pipeline = item.get("pipeline_signals") or {}
        views = item.get("best_video", {}).get("view_count") or 0
        ratio = metrics.get("views_to_subs_ratio")
        ratio_val = ratio if ratio is not None else -1.0
        avg_day = metrics.get("avg_views_per_day_since_pub") or 0.0
        rep_pts = item.get("deterministic_score", {}).get("breakdown", {}).get("repeatability", 0.0)
        pipe_pts = pipeline.get("pipeline_signal_score", 0.0)
        is_outlier = 1 if item.get("classification") == "single_viral_outlier" else 0
        outlier_rank = -is_outlier if preferences.penalize_single_outlier else 0

        if preferences.sort_by == "views_to_subs":
            return (outlier_rank, ratio_val, score, views)
        if preferences.sort_by == "views":
            return (outlier_rank, views, score, ratio_val)
        if preferences.sort_by == "avg_views_per_day":
            return (outlier_rank, avg_day, score, views)
        if preferences.sort_by == "repeatability":
            return (outlier_rank, rep_pts, repeat.get("median_recent_views") or 0, score)
        if preferences.sort_by == "automation_signals":
            not_clip = 0 if pipeline.get("is_likely_clip_or_vlog") else 1
            return (outlier_rank, not_clip, round(score + pipe_pts * 2.0, 2), pipe_pts, views)
        return (outlier_rank, score, views, ratio_val)

    return sorted(candidates, key=sort_key, reverse=True)


def compute_snapshot_delta(
    previous_snapshot: Optional[Dict[str, Any]],
    current_snapshot: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Compute observed growth delta between two distinct real snapshots.

    Returns None if no earlier distinct snapshot exists — never fabricates growth.
    """
    if not previous_snapshot:
        return None
    prev_ts = previous_snapshot.get("observed_at")
    curr_ts = current_snapshot.get("observed_at")
    if not prev_ts or not curr_ts:
        return None

    dt_prev = parse_iso_datetime(prev_ts)
    dt_curr = parse_iso_datetime(curr_ts)
    hours_elapsed = (dt_curr - dt_prev).total_seconds() / 3600.0
    if hours_elapsed <= 0.01:
        return None

    prev_views = previous_snapshot.get("top_video_views")
    curr_views = current_snapshot.get("top_video_views")
    same_video = (
        previous_snapshot.get("top_video_id")
        and previous_snapshot.get("top_video_id") == current_snapshot.get("top_video_id")
    )
    delta_top_views = (
        (curr_views - prev_views)
        if (same_video and prev_views is not None and curr_views is not None)
        else None
    )

    prev_ch_views = previous_snapshot.get("channel_view_count")
    curr_ch_views = current_snapshot.get("channel_view_count")
    delta_ch_views = (
        (curr_ch_views - prev_ch_views)
        if (prev_ch_views is not None and curr_ch_views is not None)
        else None
    )

    prev_subs = previous_snapshot.get("subscriber_count")
    curr_subs = current_snapshot.get("subscriber_count")
    delta_subs = (
        (curr_subs - prev_subs)
        if (prev_subs is not None and curr_subs is not None)
        else None
    )

    days_elapsed = hours_elapsed / 24.0
    observed_ch_views_per_day = (
        round(delta_ch_views / days_elapsed, 1)
        if (delta_ch_views is not None and days_elapsed >= 0.04)
        else None
    )
    observed_top_views_per_day = (
        round(delta_top_views / days_elapsed, 1)
        if (delta_top_views is not None and days_elapsed >= 0.04)
        else None
    )

    return {
        "previous_observed_at": prev_ts,
        "current_observed_at": curr_ts,
        "hours_elapsed": round(hours_elapsed, 2),
        "delta_subscribers": delta_subs,
        "delta_channel_views": delta_ch_views,
        "observed_channel_views_per_day": observed_ch_views_per_day,
        "delta_top_video_views": delta_top_views,
        "observed_top_video_views_per_day": observed_top_views_per_day,
        "note": "Real observed change between two saved local snapshots (subscriber deltas reflect YouTube 3-sig-fig rounding).",
    }


def compute_channel_entry_signal(
    channel: Dict[str, Any],
    video_metrics: Dict[str, Any],
    repeat_metrics: Optional[Dict[str, Any]],
    classification: str,
    deterministic_score: Dict[str, Any],
    pipeline_signals: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute a transparent per-channel niche entry readiness rating (0-10) + verdict.

    Evaluates whether entering a format modeled on this channel looks attractive
    based on observed traction, repeatability, and pipeline signals (NOT a guarantee
    of views or monetization).
    """
    det_total = float(deterministic_score.get("deterministic_total", 0.0))
    ps = pipeline_signals or {}
    pipe_score = float(ps.get("pipeline_signal_score", 0.0))
    is_clip = bool(ps.get("is_likely_clip_or_vlog", False))
    ch_age = video_metrics.get("channel_age_days")
    subs = channel.get("subscriber_count")
    ratio = video_metrics.get("views_to_subs_ratio")

    green_flags: List[str] = []
    red_flags: List[str] = []

    if classification == "repeatable_high_performing_format":
        green_flags.append("Repeatable format across multiple recent uploads")
    elif classification == "emerging_breakout_channel":
        green_flags.append("Early breakout traction on a small channel")
    elif classification == "single_viral_outlier":
        red_flags.append("Single viral outlier — recent uploads did not repeat the hit")
    elif classification == "established_channel":
        red_flags.append("Established large channel — harder to extrapolate for a new creator")

    if ch_age is not None and ch_age <= 90:
        green_flags.append(f"Young channel ({ch_age} days old) gaining rapid traction")
    if ratio is not None and ratio >= 50:
        green_flags.append(f"Disproportionate reach ({ratio:.0f}x views-to-subscribers)")
    if subs is None:
        red_flags.append("Subscriber count hidden — traction ratio cannot be verified")

    if repeat_metrics and repeat_metrics.get("recent_uploads_analyzed", 0) >= 3:
        succ = repeat_metrics.get("successful_recent_uploads_count", 0)
        total = repeat_metrics.get("recent_uploads_analyzed", 0)
        if succ >= 3:
            green_flags.append(f"{succ} of {total} recent uploads passed the view benchmark")
        elif succ == 0:
            red_flags.append(f"0 of {total} newest uploads passed the view benchmark")
    else:
        red_flags.append("Limited recent upload sample — needs more observation")

    if pipe_score >= 6.0 and not is_clip:
        green_flags.append(f"Strong templated/pipeline fingerprint ({pipe_score}/10)")
    if ps.get("duration_consistency") == "tight":
        green_flags.append("Tight video duration cluster (consistent repeatable structure)")
    if is_clip:
        red_flags.append(
            f"Clip/vlog signals detected ({', '.join(ps.get('clip_or_vlog_signals') or [])}) — reused-content or filming risk"
        )

    # Deterministic entry rating on 0-10 scale (traction 70% + pipeline signal 30%, minus penalties)
    base_rating = (det_total / 65.0) * 7.0 + (pipe_score / 10.0) * 3.0
    if classification == "single_viral_outlier":
        base_rating = min(base_rating, 4.5)
    elif classification == "established_channel":
        base_rating = min(base_rating, 5.0)
    if is_clip:
        base_rating -= 2.0
    rating_10 = round(_clamp(base_rating, 0.0, 10.0), 1)

    if rating_10 >= 6.8 and classification in ("repeatable_high_performing_format", "emerging_breakout_channel") and not is_clip:
        verdict_code = "worth_testing"
        verdict_ru = "Хорошо для входа — стоит тестировать"
        verdict_en = "Good to enter — worth testing"
    elif rating_10 >= 4.5 and classification != "single_viral_outlier":
        verdict_code = "needs_validation"
        verdict_ru = "Средне — требуется дополнительный анализ"
        verdict_en = "Moderate — needs additional validation"
    else:
        verdict_code = "not_recommended"
        verdict_ru = "Слабо для входа — не рекомендую заходить"
        verdict_en = "Weak entry signal — not recommended"

    return {
        "entry_rating_10": rating_10,
        "verdict_code": verdict_code,
        "verdict_ru": verdict_ru,
        "verdict_en": verdict_en,
        "green_flags": green_flags[:4],
        "red_flags": red_flags[:4],
        "note": "Deterministic entry indicator based on observed traction and metadata; combine with LLM automation & competition review before launching.",
    }


def compute_niche_entry_verdict(
    candidates: List[Dict[str, Any]],
    *,
    mode: str = "discover",
    budget_exhausted: bool = False,
) -> Dict[str, Any]:
    """Summarize whether the discovered niche/batch looks attractive to enter overall."""
    if not candidates:
        return {
            "entry_rating_10": 0.0,
            "verdict_code": "needs_validation",
            "verdict_ru": "Недостаточно данных — проверьте фильтры или расширьте поиск",
            "verdict_en": "Insufficient data — adjust filters or widen discovery",
            "strong_candidates_count": 0,
            "repeatable_channels_count": 0,
            "young_breakouts_count": 0,
            "positive_signals": [],
            "caution_signals": [
                "Search budget exhausted before enough matches were found."
                if budget_exhausted
                else "No channels passed the active strict filters in this sample."
            ],
            "competition_note": "Zero matches in a narrow budgeted search does NOT imply low or high market competition.",
            "note": "Research heuristic only — not a probability of success or guaranteed monetization.",
        }

    ratings = [
        float((c.get("entry_signal") or {}).get("entry_rating_10", 0.0))
        for c in candidates
    ]
    strong_count = sum(
        1 for c in candidates if (c.get("entry_signal") or {}).get("verdict_code") == "worth_testing"
    )
    repeatable_count = sum(
        1 for c in candidates if c.get("classification") == "repeatable_high_performing_format"
    )
    young_count = sum(
        1
        for c in candidates
        if isinstance((c.get("channel") or {}).get("channel_age_days"), int)
        and c["channel"]["channel_age_days"] <= 90
    )
    outlier_count = sum(
        1 for c in candidates if c.get("classification") == "single_viral_outlier"
    )
    clip_count = sum(
        1 for c in candidates if (c.get("pipeline_signals") or {}).get("is_likely_clip_or_vlog")
    )

    top_slice = sorted(ratings, reverse=True)[:3]
    avg_top = sum(top_slice) / len(top_slice)
    cluster_bonus = 0.6 if strong_count >= 2 else (0.3 if strong_count == 1 else -0.6)
    overall_rating = round(_clamp(avg_top + cluster_bonus, 0.0, 10.0), 1)

    positives: List[str] = []
    cautions: List[str] = []

    if strong_count >= 1:
        positives.append(f"{strong_count} of {len(candidates)} shortlisted channels show strong entry signals")
    if repeatable_count >= 1:
        positives.append(f"{repeatable_count} channels show repeatable multi-video traction (not single-hit spikes)")
    if young_count >= 1:
        positives.append(f"{young_count} channels are <=90 days old and already breaking out")

    if outlier_count > 0:
        cautions.append(f"{outlier_count} shortlisted channels are single-video viral outliers")
    if clip_count > 0:
        cautions.append(f"{clip_count} channels carry clip/vlog noise signals — verify originality visually")
    if repeatable_count == 0:
        cautions.append("No channel in this shortlist yet proved 3+ repeatable hits — validate before scaling")
    if budget_exhausted:
        cautions.append("Search stopped at configured API budget; sample may miss additional channels")

    if overall_rating >= 7.0 and strong_count >= 1:
        v_code = "worth_testing"
        v_ru = "Хорошо для входа — стоит запускать тест (5–10 роликов)"
        v_en = "Good to enter — worth running a small 5-10 video test"
    elif overall_rating >= 4.8:
        v_code = "needs_validation"
        v_ru = "Заходить осторожно — требуется дополнительная проверка"
        v_en = "Cautious entry — needs additional validation first"
    else:
        v_code = "not_recommended"
        v_ru = "Не рекомендую заходить в текущем виде"
        v_en = "Not recommended to enter as-is"

    return {
        "entry_rating_10": overall_rating,
        "verdict_code": v_code,
        "verdict_ru": v_ru,
        "verdict_en": v_en,
        "strong_candidates_count": strong_count,
        "repeatable_channels_count": repeatable_count,
        "young_breakouts_count": young_count,
        "positive_signals": positives,
        "caution_signals": cautions,
        "competition_note": "Assess market competition separately; small API samples do not prove low competition.",
        "note": "Research heuristic only — not a probability of success or guaranteed monetization.",
    }

