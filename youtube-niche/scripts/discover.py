#!/usr/bin/env python3
"""YouTube Niche Hunter — standalone, token-efficient Python discovery engine (Arkent).

Implements the 11-step token-efficient pipeline:
1. Discover candidate videos (rotating automatic queries or targeted niche queries)
2. Deduplicate video and channel identifiers
3. Retrieve full statistics in batches (up to 50 IDs per 1-unit API call)
4. Apply strict deterministic numerical/date/format/language filters in Python
5. Calculate deterministic breakout metrics
6. Rank preliminary candidates
7. Fetch recent uploads ONLY for the strongest shortlisted channels
8. Validate repeatability, single-outlier concentration, and post-validation filters
9. Score deterministically (0-65) and attach optional real historical deltas
10. Save enriched candidate pool locally for zero-quota follow-up refiltering
11. Return compact structured JSON ready for LLM qualitative analysis
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple

# Ensure sibling modules resolve cleanly when run as a script from any working directory.
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from filters import (
    DEFAULT_MAX_SUBSCRIBERS,
    DEFAULT_PUBLISHED_WITHIN_DAYS,
    QualitativeFilters,
    RankingPreferences,
    SearchBudget,
    SearchConfig,
    StrictFilters,
    check_candidate_strict_filters,
    compute_published_window,
    detect_content_language,
    parse_iso_datetime,
    suggest_filter_relaxations,
)
from scoring import (
    analyze_pipeline_fingerprint,
    analyze_recent_uploads,
    classify_channel_pattern,
    compute_channel_entry_signal,
    compute_deterministic_score,
    compute_niche_entry_verdict,
    compute_snapshot_delta,
    compute_video_metrics,
    extract_seed_queries,
    sort_candidates,
)
from storage import (
    LocalCache,
    SessionStore,
    SnapshotStore,
    default_cache_dir,
    fetch_shortlist_thumbnails,
)
from youtube_api import (
    BudgetExceededError,
    MissingApiKeyError,
    QuotaTracker,
    YouTubeAPIClient,
    YouTubeApiError,
    api_key_setup_instructions,
    normalize_channel_item,
    normalize_video_item,
    resolve_api_key,
)


_REFERENCES_DIR = _SCRIPTS_DIR.parent / "references"


def load_discovery_queries(references_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Load rotating automatic discovery query bank from references/discovery_queries.json."""
    path = (references_dir or _REFERENCES_DIR) / "discovery_queries.json"
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def select_discovery_queries(
    config: SearchConfig,
    *,
    references_dir: Optional[Path] = None,
) -> List[Dict[str, str]]:
    """Build a bounded, diverse list of discovery or niche-targeted search queries."""
    budget_limit = config.budget.max_search_requests
    fmt = config.strict_filters.content_format
    offset = config.budget.query_offset

    if config.mode == "niche":
        topic = (config.topic or "").strip()
        variations = _generate_niche_queries(topic, fmt, config.strict_filters.content_language)
        if not variations:
            return []
        rotated = variations[offset % len(variations) :] + variations[: offset % len(variations)]
        return rotated[:budget_limit]

    # Automatic discovery: route by production_track (code / remotion / aivideo / hybrid / any)
    bank = load_discovery_queries(references_dir)
    code_archetypes: List[Dict[str, Any]] = bank.get("code_remotion_archetypes") or []
    aivideo_archetypes: List[Dict[str, Any]] = bank.get("aivideo_archetypes") or []
    ai_archetypes: List[Dict[str, Any]] = bank.get("ai_archetypes") or []
    categories: List[Dict[str, Any]] = bank.get("categories") or []
    exploratory: List[Dict[str, Any]] = bank.get("exploratory") or []

    track = config.production_track
    buckets: List[List[Dict[str, str]]] = []
    exp_entries: List[Dict[str, str]] = []

    if track in ("code", "remotion") and code_archetypes:
        # 100% programmatic / Remotion / Manim / Canvas / What-If Verse track
        code_cat_ids = {
            "procedural_animations", "physics_simulations", "data_visualizations",
            "automated_comparisons", "animated_education", "unusual_visual_formats",
        }
        # For 'remotion', keep What-If kinetic / data / mental models / quizzes right at the front
        primary = list(code_archetypes)
        if track == "remotion":
            remotion_order = [
                "what_if_kinetic_motion", "mental_models_coding_ui",
                "data_charts_maps_finance", "visual_quizzes_timers",
                "manim_math_physics", "procedural_audio_physics",
            ]
            primary.sort(key=lambda c: remotion_order.index(c["id"]) if c.get("id") in remotion_order else 99)
        source_groups = primary + [c for c in categories if c.get("id") in code_cat_ids]
        for cat in source_groups:
            prefix = "code_archetype:" if cat in primary else "code_cat:"
            cat_name = f"{prefix}{cat.get('id', 'general')}"
            q_list = _pick_format_queries(cat, fmt)
            if q_list:
                buckets.append([{"category": cat_name, "query": q, "order": "viewCount"} for q in q_list])
    elif track == "aivideo" and aivideo_archetypes:
        # Pure AI video-generation track (Veo / Kling / Sora / Runway)
        ai_cat_ids = {"ai_animations", "animal_stories", "historical_storytelling", "3d_simulations", "faceless_documentaries"}
        source_groups = aivideo_archetypes + [c for c in categories if c.get("id") in ai_cat_ids]
        for cat in source_groups:
            prefix = "aivideo_archetype:" if cat in aivideo_archetypes else "aivideo_cat:"
            cat_name = f"{prefix}{cat.get('id', 'general')}"
            q_list = _pick_format_queries(cat, fmt)
            if q_list:
                buckets.append([{"category": cat_name, "query": q, "order": "viewCount"} for q in q_list])
    elif track == "hybrid" and (code_archetypes or aivideo_archetypes):
        # Interleave code/Remotion motion graphics with AI asset/storytelling tracks
        max_n = max(len(code_archetypes), len(aivideo_archetypes))
        for i in range(max_n):
            if i < len(code_archetypes):
                c = code_archetypes[i]
                q_list = _pick_format_queries(c, fmt)
                if q_list:
                    buckets.append([{"category": f"hybrid_code:{c['id']}", "query": q, "order": "viewCount"} for q in q_list])
            if i < len(aivideo_archetypes):
                a = aivideo_archetypes[i]
                q_list = _pick_format_queries(a, fmt)
                if q_list:
                    buckets.append([{"category": f"hybrid_ai:{a['id']}", "query": q, "order": "viewCount"} for q in q_list])
    elif config.ai_focus and ai_archetypes:
        # Backward-compatible broad AI/automation focus
        ai_cat_ids = {
            "ai_animations", "3d_simulations", "procedural_animations",
            "physics_simulations", "data_visualizations", "automated_comparisons",
            "historical_storytelling", "animal_stories", "emerging_formats",
        }
        source_groups = ai_archetypes + [c for c in categories if c.get("id") in ai_cat_ids]
        for cat in source_groups:
            cat_name = f"ai_archetype:{cat.get('id', 'general')}" if cat in ai_archetypes else cat.get("id", "general")
            q_list = _pick_format_queries(cat, fmt)
            if q_list:
                buckets.append([{"category": cat_name, "query": q, "order": "viewCount"} for q in q_list])
    else:
        for cat in categories:
            cat_name = cat.get("id", "general")
            q_list = _pick_format_queries(cat, fmt)
            if q_list:
                buckets.append([{"category": cat_name, "query": q, "order": "viewCount"} for q in q_list])

        for exp in exploratory:
            q_list = _pick_format_queries(exp, fmt)
            for q in q_list:
                exp_entries.append({"category": f"exploratory:{exp.get('id', 'open')}", "query": q, "order": "viewCount"})

    # Interleave buckets round-robin, injecting exploratory queries regularly
    interleaved: List[Dict[str, str]] = []
    max_len = max((len(b) for b in buckets), default=0)
    exp_idx = 0
    for round_i in range(max_len):
        for bucket_i, bucket in enumerate(buckets):
            if round_i < len(bucket):
                interleaved.append(bucket[round_i])
                # Insert an exploratory query every 4 category queries so discovery is never AI-only
                if len(interleaved) % 4 == 3 and exp_entries:
                    interleaved.append(exp_entries[exp_idx % len(exp_entries)])
                    exp_idx += 1

    # Add remaining exploratory queries
    while exp_idx < len(exp_entries):
        interleaved.append(exp_entries[exp_idx])
        exp_idx += 1

    if not interleaved:
        return []

    start = offset % len(interleaved)
    ordered = interleaved[start:] + interleaved[:start]
    # Deduplicate by query string while preserving order
    seen: set[str] = set()
    selected: List[Dict[str, str]] = []
    for item in ordered:
        key = item["query"].strip().lower()
        if key not in seen:
            seen.add(key)
            selected.append(item)
        if len(selected) >= budget_limit:
            break
    return selected


def _pick_format_queries(entry: Dict[str, Any], fmt: str) -> List[str]:
    if fmt == "shorts":
        return list(entry.get("shorts") or entry.get("queries") or [])
    if fmt == "long":
        return list(entry.get("long") or entry.get("queries") or [])
    # 'all': alternate shorts and long queries
    shorts_q = list(entry.get("shorts") or [])
    long_q = list(entry.get("long") or [])
    combined: List[str] = []
    for i in range(max(len(shorts_q), len(long_q))):
        if i < len(shorts_q):
            combined.append(shorts_q[i])
        if i < len(long_q):
            combined.append(long_q[i])
    return combined or list(entry.get("queries") or [])


def _generate_niche_queries(
    topic: str, fmt: str, content_language: Optional[str] = None
) -> List[Dict[str, str]]:
    """Generate a compact, diverse collection of niche query variations."""
    t = topic.strip()
    if not t:
        return []

    is_ru = content_language == "ru"
    if fmt == "shorts":
        templates = (
            [
                (f"{t} #shorts", "viewCount"),
                (f"{t} анимация #shorts", "viewCount"),
                (f"{t} факты #shorts", "viewCount"),
                (f"{t} история #shorts", "relevance"),
                (f"{t} симуляция #shorts", "date"),
                (f"{t} сравнение #shorts", "viewCount"),
                (f"{t} топ #shorts", "relevance"),
            ]
            if is_ru
            else [
                (f"{t} #shorts", "viewCount"),
                (f"{t} shorts", "viewCount"),
                (f"{t} animation #shorts", "viewCount"),
                (f"{t} facts #shorts", "relevance"),
                (f"{t} simulation #shorts", "viewCount"),
                (f"{t} story #shorts", "relevance"),
                (f"{t} evolution #shorts", "viewCount"),
                (f"{t} comparison #shorts", "relevance"),
                (f"{t} experiment #shorts", "date"),
                (f"{t} explained #shorts", "viewCount"),
            ]
        )
    elif fmt == "long":
        templates = (
            [
                (f"{t} объяснение", "viewCount"),
                (f"{t} документальный", "viewCount"),
                (f"{t} история", "relevance"),
                (f"{t} симуляция", "viewCount"),
                (f"{t} разбор", "relevance"),
                (f"{t} эволюция", "viewCount"),
            ]
            if is_ru
            else [
                (f"{t}", "viewCount"),
                (f"{t} explained", "viewCount"),
                (f"{t} documentary", "viewCount"),
                (f"{t} simulation", "viewCount"),
                (f"{t} story", "relevance"),
                (f"{t} evolution", "viewCount"),
                (f"{t} comparison", "relevance"),
                (f"{t} breakdown", "date"),
                (f"{t} 3d animation", "viewCount"),
                (f"{t} deep dive", "relevance"),
            ]
        )
    else:
        templates = (
            [
                (f"{t}", "viewCount"),
                (f"{t} #shorts", "viewCount"),
                (f"{t} история", "viewCount"),
                (f"{t} анимация", "relevance"),
                (f"{t} симуляция", "viewCount"),
                (f"{t} объяснение", "relevance"),
            ]
            if is_ru
            else [
                (f"{t}", "viewCount"),
                (f"{t} #shorts", "viewCount"),
                (f"{t} animation", "viewCount"),
                (f"{t} simulation", "viewCount"),
                (f"{t} explained", "relevance"),
                (f"{t} comparison", "viewCount"),
                (f"{t} story", "relevance"),
                (f"{t} facts", "date"),
            ]
        )

    return [{"category": "niche", "query": q, "order": order} for q, order in templates]


def _search_duration_param(content_format: str) -> str:
    if content_format == "shorts":
        return "short"  # API 'short' = under 4 minutes; Python strictly filters <= 180s
    return "any"  # For 'long' and 'all', keep 'any' so both medium (4-20m) and long (>20m) appear


def _compact_video_summary(video: Dict[str, Any]) -> Dict[str, Any]:
    """Strip bloated fields so LLM context stays minimal."""
    return {
        "video_id": video["video_id"],
        "url": video["url"],
        "title": video["title"],
        "published_at": video["published_at"],
        "duration_seconds": video["duration_seconds"],
        "format_estimate": video["format_estimate"],
        "format_confidence": video["format_confidence"],
        "view_count": video["view_count"],
        "like_count": video["like_count"],
        "comment_count": video["comment_count"],
        "content_language": video.get("content_language"),
        "language_source": video.get("language_source"),
        "tags": (video.get("tags") or [])[:6],
        "description_snippet": video.get("description_snippet", "")[:160],
    }


def _evaluate_pool(
    config: SearchConfig,
    videos_by_id: Dict[str, Dict[str, Any]],
    channels_by_id: Dict[str, Dict[str, Any]],
    recent_uploads_by_channel: Dict[str, List[Dict[str, Any]]],
    *,
    client: Optional[YouTubeAPIClient] = None,
    snapshot_store: Optional[SnapshotStore] = None,
    save_snapshot: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Run deterministic filtering, selective repeatability validation, and scoring on a candidate pool."""
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    sf = config.strict_filters
    rejection_counts: Dict[str, int] = {}

    # 1. Pre-validation strict filtering + deduplicate to best-performing qualified video per channel
    qualified_by_channel: Dict[str, Dict[str, Any]] = {}
    matched_count_by_channel: Dict[str, int] = {}

    for video in videos_by_id.values():
        cid = video.get("channel_id")
        channel = channels_by_id.get(cid) if cid else None
        if not channel:
            rejection_counts["channel_metadata_unavailable"] = (
                rejection_counts.get("channel_metadata_unavailable", 0) + 1
            )
            continue

        # Re-resolve language using channel fallback if video lacked tags
        if not video.get("content_language"):
            lang, src = detect_content_language(video, channel)
            video["content_language"] = lang
            video["language_source"] = src

        passed, reasons = check_candidate_strict_filters(video, channel, sf, now=ref_now)
        if not passed:
            for r in reasons:
                rejection_counts[r] = rejection_counts.get(r, 0) + 1
            continue

        matched_count_by_channel[cid] = matched_count_by_channel.get(cid, 0) + 1
        existing = qualified_by_channel.get(cid)
        if existing is None or (video.get("view_count") or 0) > (existing["best_video"].get("view_count") or 0):
            v_metrics = compute_video_metrics(video, channel, now=ref_now)
            prelim_class, prelim_reason = classify_channel_pattern(channel, video, v_metrics, None)
            prelim_score = compute_deterministic_score(
                channel,
                video,
                v_metrics,
                None,
                prelim_class,
                ranking_preferences=config.ranking_preferences,
            )
            qualified_by_channel[cid] = {
                "channel": channel,
                "best_video": video,
                "metrics": v_metrics,
                "classification": prelim_class,
                "classification_reason": prelim_reason,
                "deterministic_score": prelim_score,
            }

    # 2. Rank preliminary candidates and select only the top N for recent-uploads validation
    prelim_ranked = sort_candidates(list(qualified_by_channel.values()), config.ranking_preferences)
    to_validate = prelim_ranked[: config.budget.max_channels_to_validate]

    # 3. Fetch recent uploads ONLY for shortlisted channels not already fetched
    warnings: List[str] = []
    if client is not None:
        channels_needing_uploads = [
            item["channel"]
            for item in to_validate
            if item["channel"]["channel_id"] not in recent_uploads_by_channel
        ]
        playlist_video_ids_by_channel: Dict[str, List[str]] = {}
        all_recent_video_ids: List[str] = []

        for ch in channels_needing_uploads:
            uploads_pl = ch.get("uploads_playlist_id")
            if not uploads_pl:
                recent_uploads_by_channel[ch["channel_id"]] = []
                continue
            try:
                vids = client.get_playlist_video_ids(
                    uploads_pl, max_results=config.budget.recent_uploads_per_channel
                )
                playlist_video_ids_by_channel[ch["channel_id"]] = vids
                all_recent_video_ids.extend(vids)
            except BudgetExceededError as exc:
                warnings.append(f"Stopped recent-upload validation early: {exc}")
                break
            except YouTubeApiError as exc:
                # Some channels have private/empty uploads playlists (404); handle gracefully
                warnings.append(f"Could not fetch uploads for {ch['channel_id']}: {exc}")
                recent_uploads_by_channel[ch["channel_id"]] = []

        # Batch-fetch details for all uncached recent videos in chunks of 50 (1 unit per 50 videos!)
        missing_vid_ids = [vid for vid in dict.fromkeys(all_recent_video_ids) if vid not in videos_by_id]
        if missing_vid_ids:
            try:
                raw_recent = client.get_videos_batch(missing_vid_ids)
                for raw_v in raw_recent:
                    nv = normalize_video_item(raw_v)
                    videos_by_id[nv["video_id"]] = nv
            except BudgetExceededError as exc:
                warnings.append(f"Stopped batch video fetch early: {exc}")
            except YouTubeApiError as exc:
                warnings.append(f"Recent video stats batch error: {exc}")

        for cid, vid_list in playlist_video_ids_by_channel.items():
            recent_uploads_by_channel[cid] = [
                videos_by_id[vid] for vid in vid_list if vid in videos_by_id
            ]

    # 4. Validate repeatability & enforce post-validation strict filters
    final_candidates: List[Dict[str, Any]] = []
    for item in to_validate:
        ch = item["channel"]
        cid = ch["channel_id"]
        best_v = item["best_video"]
        v_metrics = item["metrics"]
        recent_list = recent_uploads_by_channel.get(cid)

        repeat_metrics: Optional[Dict[str, Any]] = None
        if recent_list is not None:
            threshold = sf.effective_min_views(best_v.get("format_estimate", sf.content_format))
            repeat_metrics = analyze_recent_uploads(
                recent_list,
                target_format=sf.content_format,
                success_view_threshold=threshold,
                channel_published_at=ch.get("published_at"),
                now=ref_now,
            )

        # Enforce post-validation strict filters (never silently relaxed!)
        if sf.min_successful_recent_uploads is not None or sf.min_median_recent_views is not None:
            passed_post, post_reasons = check_candidate_strict_filters(
                best_v, ch, sf, now=ref_now, post_validation_metrics=repeat_metrics or {}
            )
            if not passed_post:
                for r in post_reasons:
                    rejection_counts[r] = rejection_counts.get(r, 0) + 1
                continue

        classification, class_reason = classify_channel_pattern(ch, best_v, v_metrics, repeat_metrics)
        det_score = compute_deterministic_score(
            ch,
            best_v,
            v_metrics,
            repeat_metrics,
            classification,
            ranking_preferences=config.ranking_preferences,
        )
        pipeline_signals = analyze_pipeline_fingerprint(
            ch,
            best_v,
            recent_list,
            video_metrics=v_metrics,
            repeat_metrics=repeat_metrics,
        )
        entry_signal = compute_channel_entry_signal(
            ch,
            v_metrics,
            repeat_metrics,
            classification,
            det_score,
            pipeline_signals,
        )

        # Optional real historical snapshot delta
        historical_delta: Optional[Dict[str, Any]] = None
        if snapshot_store is not None:
            current_snap = {
                "observed_at": ref_now.isoformat().replace("+00:00", "Z"),
                "subscriber_count": ch.get("subscriber_count"),
                "channel_view_count": ch.get("view_count"),
                "video_count": ch.get("video_count"),
                "top_video_id": best_v.get("video_id"),
                "top_video_views": best_v.get("view_count"),
            }
            if save_snapshot:
                prev_snap = snapshot_store.record(cid, current_snap)
            else:
                prev_snap = snapshot_store.get_latest(cid)
            historical_delta = compute_snapshot_delta(prev_snap, current_snap)

        recent_titles = [
            {
                "title": rv["title"],
                "views": rv["view_count"],
                "duration_seconds": rv["duration_seconds"],
                "published_at": rv["published_at"],
                "format_estimate": rv["format_estimate"],
            }
            for rv in (recent_list or [])[:6]
        ]

        final_candidates.append(
            {
                "channel": {
                    "channel_id": cid,
                    "title": ch["title"],
                    "handle": ch["handle"],
                    "url": ch["url"],
                    "published_at": ch["published_at"],
                    "channel_age_days": v_metrics["channel_age_days"],
                    "subscriber_count": ch["subscriber_count"],
                    "subscriber_count_hidden": ch["subscriber_count_hidden"],
                    "subscriber_count_bounds": v_metrics["subscriber_count_bounds"],
                    "subscriber_count_is_rounded": v_metrics["subscriber_count_is_rounded"],
                    "public_video_count": ch["video_count"],
                    "total_channel_views": ch["view_count"],
                    "country": ch["country"],
                    "default_language": ch["default_language"],
                    "description_snippet": ch["description_snippet"],
                },
                "best_video": _compact_video_summary(best_v),
                "matched_videos_in_discovery": matched_count_by_channel.get(cid, 1),
                "metrics": {
                    "views_to_subs_ratio": v_metrics["views_to_subs_ratio"],
                    "views_to_subs_ratio_note": v_metrics["views_to_subs_ratio_note"],
                    "video_age_days": v_metrics["video_age_days"],
                    "avg_views_per_day_since_pub": v_metrics["avg_views_per_day_since_pub"],
                    "avg_views_per_day_note": v_metrics["avg_views_per_day_note"],
                },
                "repeatability": repeat_metrics,
                "recent_sample_videos": recent_titles,
                "classification": classification,
                "classification_reason": class_reason,
                "deterministic_score": det_score,
                "pipeline_signals": pipeline_signals,
                "entry_signal": entry_signal,
                "historical_delta": historical_delta,
            }
        )

    ranked_final = sort_candidates(final_candidates, config.ranking_preferences)
    shortlist = ranked_final[: config.budget.max_results]

    suggestions: List[str] = []
    if len(shortlist) < config.budget.max_results:
        suggestions = suggest_filter_relaxations(rejection_counts, sf)

    return {
        "shortlist": shortlist,
        "total_qualified_before_limit": len(ranked_final),
        "total_discovered_videos": len(videos_by_id),
        "total_discovered_channels": len(channels_by_id),
        "rejection_summary": dict(sorted(rejection_counts.items(), key=lambda kv: kv[1], reverse=True)[:10]),
        "relaxation_suggestions": suggestions,
        "warnings": warnings,
    }


def run_discovery(
    config: SearchConfig,
    *,
    client: Optional[YouTubeAPIClient] = None,
    cache_dir: Optional[Path] = None,
    session_path: Optional[Path] = None,
    no_cache: bool = False,
    extend_session: bool = False,
    save_snapshot: bool = False,
    fetch_thumbnails: bool = False,
    references_dir: Optional[Path] = None,
    custom_queries: Optional[List[Dict[str, str]]] = None,
    exclude_channel_ids: Optional[set[str]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Execute automatic discovery or targeted niche search."""
    config.validate()
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    resolved_cache_dir = cache_dir or default_cache_dir()
    session_store = SessionStore(session_path=session_path, cache_dir=resolved_cache_dir)
    snapshot_store = SnapshotStore(cache_dir=resolved_cache_dir)

    if client is None:
        cache = LocalCache(cache_dir=resolved_cache_dir, enabled=not no_cache)
        quota = QuotaTracker(
            max_search_requests=config.budget.max_search_requests,
            max_quota_units=config.budget.max_quota_units,
        )
        try:
            client = YouTubeAPIClient(cache=cache, quota=quota)
        except MissingApiKeyError:
            return {
                "status": "error",
                **api_key_setup_instructions(),
                "search_config": config.summary_dict(),
            }

    videos_by_id: Dict[str, Dict[str, Any]] = {}
    channels_by_id: Dict[str, Dict[str, Any]] = {}
    recent_uploads_by_channel: Dict[str, List[Dict[str, Any]]] = {}
    prior_queries: List[str] = []

    if extend_session:
        prev = session_store.load()
        if prev:
            videos_by_id.update(prev.get("videos_by_id") or {})
            channels_by_id.update(prev.get("channels_by_id") or {})
            recent_uploads_by_channel.update(prev.get("recent_uploads_by_channel") or {})
            prior_queries = list(prev.get("queries_executed") or [])
            if config.budget.query_offset == 0:
                config.budget.query_offset = len(prior_queries)

    queries = (
        list(custom_queries)
        if custom_queries is not None
        else select_discovery_queries(config, references_dir=references_dir)
    )
    pub_after_dt, pub_before_dt = compute_published_window(config.strict_filters, ref_now)
    pub_after_iso = pub_after_dt.isoformat().replace("+00:00", "Z") if pub_after_dt else None
    pub_before_iso = pub_before_dt.isoformat().replace("+00:00", "Z") if pub_before_dt else None
    dur_param = _search_duration_param(config.strict_filters.content_format)

    discovered_video_ids: List[str] = []
    executed_queries: List[str] = []
    warnings: List[str] = []
    api_error: Optional[Dict[str, Any]] = None

    for q_spec in queries:
        try:
            items = client.search_videos(
                q_spec["query"],
                max_results=50,
                order=q_spec.get("order", "viewCount"),
                published_after=pub_after_iso,
                published_before=pub_before_iso,
                video_duration=dur_param,
                relevance_language=config.strict_filters.content_language,
            )
            executed_queries.append(q_spec["query"])
            for item in items:
                vid = (item.get("id") or {}).get("videoId")
                if vid:
                    discovered_video_ids.append(vid)
        except BudgetExceededError as exc:
            warnings.append(str(exc))
            break
        except YouTubeApiError as exc:
            api_error = {
                "message": str(exc),
                "status_code": exc.status_code,
                "reason": exc.reason,
                "is_quota_exceeded": exc.is_quota_exceeded,
                "is_rate_limited": exc.is_rate_limited,
            }
            warnings.append(str(exc))
            if exc.is_quota_exceeded or exc.status_code in (400, 401, 403):
                break

    # Deduplicate video IDs and fetch full details in 50-ID batches
    new_video_ids = [vid for vid in dict.fromkeys(discovered_video_ids) if vid not in videos_by_id]
    if new_video_ids:
        try:
            raw_videos = client.get_videos_batch(new_video_ids)
            for raw_v in raw_videos:
                nv = normalize_video_item(raw_v)
                if nv["video_id"]:
                    videos_by_id[nv["video_id"]] = nv
        except BudgetExceededError as exc:
            warnings.append(str(exc))
        except YouTubeApiError as exc:
            warnings.append(str(exc))

    # Deduplicate channel IDs and fetch full channel statistics in 50-ID batches
    needed_channel_ids = [
        cid
        for cid in dict.fromkeys(v.get("channel_id", "") for v in videos_by_id.values())
        if cid and cid not in channels_by_id
    ]
    if needed_channel_ids:
        try:
            raw_channels = client.get_channels_batch(needed_channel_ids)
            for raw_c in raw_channels:
                nc = normalize_channel_item(raw_c)
                if nc["channel_id"]:
                    channels_by_id[nc["channel_id"]] = nc
        except BudgetExceededError as exc:
            warnings.append(str(exc))
        except YouTubeApiError as exc:
            warnings.append(str(exc))

    if exclude_channel_ids:
        videos_by_id = {
            vid: v for vid, v in videos_by_id.items() if v.get("channel_id") not in exclude_channel_ids
        }
        channels_by_id = {
            cid: c for cid, c in channels_by_id.items() if cid not in exclude_channel_ids
        }

    eval_result = _evaluate_pool(
        config,
        videos_by_id,
        channels_by_id,
        recent_uploads_by_channel,
        client=client,
        snapshot_store=snapshot_store,
        save_snapshot=save_snapshot,
        now=ref_now,
    )
    warnings.extend(eval_result["warnings"])

    if fetch_thumbnails and eval_result["shortlist"]:
        fetch_shortlist_thumbnails(eval_result["shortlist"], cache_dir=resolved_cache_dir, max_count=5)

    # Persist enriched candidate pool for instant zero-quota follow-up refiltering
    try:
        session_store.save(
            {
                "config": config.to_dict(),
                "collected_at": ref_now.isoformat().replace("+00:00", "Z"),
                "queries_executed": prior_queries + executed_queries,
                "videos_by_id": videos_by_id,
                "channels_by_id": channels_by_id,
                "recent_uploads_by_channel": recent_uploads_by_channel,
            }
        )
    except OSError as exc:
        warnings.append(f"Could not save local session cache: {exc}")

    budget_info = client.quota.to_dict(client.cache)
    status = "ok"
    if api_error and not eval_result["shortlist"]:
        status = "error" if api_error.get("is_quota_exceeded") or api_error.get("status_code") in (401, 403) else "partial"
    elif budget_info["budget_exhausted"] and len(eval_result["shortlist"]) < config.budget.max_results:
        status = "budget_limited"

    return {
        "status": status,
        "collected_at": ref_now.isoformat().replace("+00:00", "Z"),
        "untrusted_external_data": True,
        "search_config": config.summary_dict(),
        "queries_executed": executed_queries,
        "stats": {
            "discovered_videos": eval_result["total_discovered_videos"],
            "discovered_channels": eval_result["total_discovered_channels"],
            "qualified_channels": eval_result["total_qualified_before_limit"],
            "returned_channels": len(eval_result["shortlist"]),
            "rejection_summary": eval_result["rejection_summary"],
        },
        "budget": budget_info,
        "niche_entry_verdict": compute_niche_entry_verdict(
            eval_result["shortlist"],
            mode=config.mode,
            budget_exhausted=budget_info["budget_exhausted"],
        ),
        "candidates": eval_result["shortlist"],
        "relaxation_suggestions": eval_result["relaxation_suggestions"],
        "api_error": api_error,
        "warnings": warnings,
        "limitations": _standard_limitations(),
    }


def run_refilter(
    updates: Dict[str, Any],
    *,
    cache_dir: Optional[Path] = None,
    session_path: Optional[Path] = None,
    save_snapshot: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Re-apply modified filters to the saved session pool with ZERO API quota usage."""
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    resolved_cache_dir = cache_dir or default_cache_dir()
    session_store = SessionStore(session_path=session_path, cache_dir=resolved_cache_dir)
    snapshot_store = SnapshotStore(cache_dir=resolved_cache_dir)

    saved = session_store.load()
    if not saved:
        return {
            "status": "error",
            "error_code": "NO_SAVED_SESSION",
            "message": "No previous search session found to refilter. Run a discovery search first.",
        }

    base_config = SearchConfig.from_dict(saved["config"])
    updated_config = base_config.with_updates(updates)

    videos_by_id = saved.get("videos_by_id") or {}
    channels_by_id = saved.get("channels_by_id") or {}
    recent_uploads_by_channel = saved.get("recent_uploads_by_channel") or {}

    eval_result = _evaluate_pool(
        updated_config,
        videos_by_id,
        channels_by_id,
        recent_uploads_by_channel,
        client=None,
        snapshot_store=snapshot_store,
        save_snapshot=save_snapshot,
        now=ref_now,
    )

    try:
        session_store.save(
            {
                **saved,
                "config": updated_config.to_dict(),
            }
        )
    except OSError:
        pass

    needs_more_api = len(eval_result["shortlist"]) < updated_config.budget.max_results
    return {
        "status": "ok",
        "reused_session": True,
        "original_collected_at": saved.get("collected_at"),
        "evaluated_at": ref_now.isoformat().replace("+00:00", "Z"),
        "untrusted_external_data": True,
        "search_config": updated_config.summary_dict(),
        "stats": {
            "discovered_videos": eval_result["total_discovered_videos"],
            "discovered_channels": eval_result["total_discovered_channels"],
            "qualified_channels": eval_result["total_qualified_before_limit"],
            "returned_channels": len(eval_result["shortlist"]),
            "rejection_summary": eval_result["rejection_summary"],
        },
        "budget": {
            "quota_units_used": 0,
            "search_requests_used": 0,
            "reused_local_session": True,
        },
        "niche_entry_verdict": compute_niche_entry_verdict(
            eval_result["shortlist"],
            mode=updated_config.mode,
            budget_exhausted=False,
        ),
        "candidates": eval_result["shortlist"],
        "needs_more_discovery": needs_more_api,
        "relaxation_suggestions": eval_result["relaxation_suggestions"],
        "warnings": eval_result["warnings"],
        "limitations": _standard_limitations(),
    }


def run_channel_analysis(
    channel_target: str,
    *,
    content_format: str = "all",
    recent_limit: int = 20,
    client: Optional[YouTubeAPIClient] = None,
    cache_dir: Optional[Path] = None,
    no_cache: bool = False,
    save_snapshot: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Analyze a single YouTube channel URL, handle, or ID (~3 quota units typical)."""
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    resolved_cache_dir = cache_dir or default_cache_dir()
    snapshot_store = SnapshotStore(cache_dir=resolved_cache_dir)

    if client is None:
        cache = LocalCache(cache_dir=resolved_cache_dir, enabled=not no_cache)
        quota = QuotaTracker(max_search_requests=1, max_quota_units=120)
        try:
            client = YouTubeAPIClient(cache=cache, quota=quota)
        except MissingApiKeyError:
            return {
                "status": "error",
                **api_key_setup_instructions(),
                "channel_target": channel_target,
            }

    try:
        raw_channel = client.resolve_channel(channel_target)
    except (ValueError, BudgetExceededError, YouTubeApiError) as exc:
        return {
            "status": "error",
            "error_code": "CHANNEL_LOOKUP_FAILED",
            "message": str(exc),
            "channel_target": channel_target,
            "budget": client.quota.to_dict(client.cache),
        }

    if not raw_channel:
        return {
            "status": "error",
            "error_code": "CHANNEL_NOT_FOUND",
            "message": f"No public YouTube channel found for '{channel_target}'.",
            "channel_target": channel_target,
            "budget": client.quota.to_dict(client.cache),
        }

    channel = normalize_channel_item(raw_channel)
    uploads_pl = channel.get("uploads_playlist_id")
    recent_videos: List[Dict[str, Any]] = []
    warnings: List[str] = []

    if uploads_pl:
        try:
            vid_ids = client.get_playlist_video_ids(uploads_pl, max_results=recent_limit)
            if vid_ids:
                raw_vids = client.get_videos_batch(vid_ids)
                recent_videos = [normalize_video_item(rv) for rv in raw_vids]
        except (BudgetExceededError, YouTubeApiError) as exc:
            warnings.append(f"Could not load recent uploads: {exc}")

    shorts_videos = [v for v in recent_videos if v.get("format_estimate") == "shorts"]
    long_videos = [v for v in recent_videos if v.get("format_estimate") == "long"]

    scoped_videos = (
        shorts_videos
        if content_format == "shorts" and shorts_videos
        else (long_videos if content_format == "long" and long_videos else recent_videos)
    )
    best_video = (
        max(scoped_videos, key=lambda v: v.get("view_count") or 0)
        if scoped_videos
        else None
    )

    repeat_metrics = analyze_recent_uploads(
        recent_videos,
        target_format=content_format,
        channel_published_at=channel.get("published_at"),
        now=ref_now,
    )

    if best_video:
        v_metrics = compute_video_metrics(best_video, channel, now=ref_now)
        classification, class_reason = classify_channel_pattern(
            channel, best_video, v_metrics, repeat_metrics
        )
        det_score = compute_deterministic_score(
            channel, best_video, v_metrics, repeat_metrics, classification
        )
    else:
        v_metrics = {
            "video_age_days": None,
            "avg_views_per_day_since_pub": None,
            "avg_views_per_day_note": "No recent public videos available.",
            "channel_age_days": (
                int(max(0.0, (ref_now - parse_iso_datetime(channel["published_at"])).total_seconds()) // 86400)
                if channel.get("published_at")
                else None
            ),
            "views_to_subs_ratio": None,
            "views_to_subs_ratio_note": "No public videos to evaluate.",
            "subscriber_count_bounds": None,
            "subscriber_count_is_rounded": False,
        }
        classification = "moderate_performer"
        class_reason = "No recent public videos available."
        det_score = {
            "deterministic_total": 0.0,
            "deterministic_max": 65.0,
            "breakdown": {"breakout_performance": 0.0, "recent_performance": 0.0, "repeatability": 0.0},
            "data_confidence": "Low",
            "confidence_notes": ["No public uploads retrieved."],
        }

    pipeline_signals = analyze_pipeline_fingerprint(
        channel,
        best_video or {},
        recent_videos,
        video_metrics=v_metrics,
        repeat_metrics=repeat_metrics,
    )
    entry_signal = compute_channel_entry_signal(
        channel,
        v_metrics,
        repeat_metrics,
        classification,
        det_score,
        pipeline_signals,
    )

    # Optional real snapshot delta
    current_snap = {
        "observed_at": ref_now.isoformat().replace("+00:00", "Z"),
        "subscriber_count": channel.get("subscriber_count"),
        "channel_view_count": channel.get("view_count"),
        "video_count": channel.get("video_count"),
        "top_video_id": best_video.get("video_id") if best_video else None,
        "top_video_views": best_video.get("view_count") if best_video else None,
    }
    prev_snap = (
        snapshot_store.record(channel["channel_id"], current_snap)
        if save_snapshot
        else snapshot_store.get_latest(channel["channel_id"])
    )
    historical_delta = compute_snapshot_delta(prev_snap, current_snap)

    return {
        "status": "ok",
        "mode": "analyze",
        "collected_at": ref_now.isoformat().replace("+00:00", "Z"),
        "untrusted_external_data": True,
        "channel": {
            "channel_id": channel["channel_id"],
            "title": channel["title"],
            "handle": channel["handle"],
            "url": channel["url"],
            "published_at": channel["published_at"],
            "channel_age_days": v_metrics["channel_age_days"],
            "subscriber_count": channel["subscriber_count"],
            "subscriber_count_hidden": channel["subscriber_count_hidden"],
            "subscriber_count_bounds": v_metrics["subscriber_count_bounds"],
            "subscriber_count_is_rounded": v_metrics["subscriber_count_is_rounded"],
            "public_video_count": channel["video_count"],
            "total_channel_views": channel["view_count"],
            "country": channel["country"],
            "default_language": channel["default_language"],
            "description_snippet": channel["description_snippet"],
        },
        "format_breakdown_recent": {
            "total_recent_fetched": len(recent_videos),
            "shorts_candidates": len(shorts_videos),
            "long_form": len(long_videos),
        },
        "best_recent_video": _compact_video_summary(best_video) if best_video else None,
        "metrics": v_metrics,
        "repeatability": repeat_metrics,
        "recent_videos": [_compact_video_summary(v) for v in recent_videos[:12]],
        "classification": classification,
        "classification_reason": class_reason,
        "deterministic_score": det_score,
        "pipeline_signals": pipeline_signals,
        "entry_signal": entry_signal,
        "niche_entry_verdict": entry_signal,
        "historical_delta": historical_delta,
        "budget": client.quota.to_dict(client.cache),
        "warnings": warnings,
        "limitations": _standard_limitations(),
    }


def run_expand(
    config: SearchConfig,
    *,
    client: Optional[YouTubeAPIClient] = None,
    cache_dir: Optional[Path] = None,
    session_path: Optional[Path] = None,
    no_cache: bool = False,
    save_snapshot: bool = False,
    fetch_thumbnails: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Two-stage micro-niche expansion from a seed channel (~300 quota units typical).

    1. Inspect seed channel + recent uploads (~3 quota units).
    2. Extract 2-3 distinctive recurring title phrases & tags.
    3. Run bounded sibling discovery to find the cluster of similar breakout channels.
    """
    config.validate()
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    resolved_cache_dir = cache_dir or default_cache_dir()

    if client is None:
        cache = LocalCache(cache_dir=resolved_cache_dir, enabled=not no_cache)
        quota = QuotaTracker(
            max_search_requests=config.budget.max_search_requests,
            max_quota_units=config.budget.max_quota_units,
        )
        try:
            client = YouTubeAPIClient(cache=cache, quota=quota)
        except MissingApiKeyError:
            return {
                "status": "error",
                **api_key_setup_instructions(),
                "search_config": config.summary_dict(),
            }

    try:
        raw_seed = client.resolve_channel(config.channel_target or "")
    except (ValueError, BudgetExceededError, YouTubeApiError) as exc:
        return {
            "status": "error",
            "error_code": "SEED_CHANNEL_LOOKUP_FAILED",
            "message": str(exc),
            "channel_target": config.channel_target,
            "budget": client.quota.to_dict(client.cache),
        }

    if not raw_seed:
        return {
            "status": "error",
            "error_code": "CHANNEL_NOT_FOUND",
            "message": f"No public YouTube channel found for '{config.channel_target}'.",
            "channel_target": config.channel_target,
            "budget": client.quota.to_dict(client.cache),
        }

    seed_channel = normalize_channel_item(raw_seed)
    seed_recent: List[Dict[str, Any]] = []
    uploads_pl = seed_channel.get("uploads_playlist_id")
    if uploads_pl:
        try:
            vids = client.get_playlist_video_ids(uploads_pl, max_results=20)
            if vids:
                seed_recent = [normalize_video_item(rv) for rv in client.get_videos_batch(vids)]
        except (BudgetExceededError, YouTubeApiError):
            pass

    seed_queries = extract_seed_queries(
        seed_channel,
        seed_recent,
        content_format=config.strict_filters.content_format,
        max_queries=min(config.budget.max_search_requests, 5),
    )
    if not seed_queries:
        return {
            "status": "error",
            "error_code": "NO_SEED_QUERIES",
            "message": "Could not extract distinctive search queries from seed channel uploads.",
            "seed_channel": {"channel_id": seed_channel["channel_id"], "title": seed_channel["title"], "url": seed_channel["url"]},
            "budget": client.quota.to_dict(client.cache),
        }

    result = run_discovery(
        config,
        client=client,
        cache_dir=resolved_cache_dir,
        session_path=session_path,
        no_cache=no_cache,
        save_snapshot=save_snapshot,
        fetch_thumbnails=fetch_thumbnails,
        custom_queries=seed_queries,
        exclude_channel_ids={seed_channel["channel_id"]},
        now=ref_now,
    )
    result["mode"] = "expand"
    result["seed_channel"] = {
        "channel_id": seed_channel["channel_id"],
        "title": seed_channel["title"],
        "handle": seed_channel["handle"],
        "url": seed_channel["url"],
        "subscriber_count": seed_channel["subscriber_count"],
    }
    result["extracted_seed_queries"] = [q["query"] for q in seed_queries]
    return result


def run_check_setup(*, verify_api: bool = False, cache_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Verify Python environment, API key presence (never printing key), and cache writability."""
    key, source = resolve_api_key()
    cdir = cache_dir or default_cache_dir()
    cache_writable = False
    try:
        cdir.mkdir(parents=True, exist_ok=True)
        probe = cdir / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        cache_writable = True
    except OSError:
        cache_writable = False

    result: Dict[str, Any] = {
        "status": "ok" if key and cache_writable else "setup_incomplete",
        "python_version": sys.version.split()[0],
        "api_key_configured": bool(key),
        "api_key_source": source,
        "cache_dir": str(cdir),
        "cache_writable": cache_writable,
        "references_present": (_REFERENCES_DIR / "discovery_queries.json").is_file(),
    }
    if not key:
        result["setup_instructions"] = api_key_setup_instructions()
    elif verify_api:
        try:
            client = YouTubeAPIClient(cache=LocalCache(cache_dir=cdir, enabled=False), quota=QuotaTracker(1, 10))
            # 1-unit lightweight verification against official @YouTube channel
            ch = client.get_channel_by_handle("@YouTube")
            result["api_live_verified"] = bool(ch)
            result["quota_units_used"] = client.quota.quota_units_used
        except YouTubeApiError as exc:
            result["status"] = "api_error"
            result["api_live_verified"] = False
            result["api_error"] = str(exc)
    return result


def _standard_limitations() -> List[str]:
    return [
        "YouTube Data API v3 has no native isShort boolean; Shorts are inferred from duration <= 180s and #shorts cues.",
        "Public subscriberCount is rounded down to 3 significant figures by YouTube; hidden counts are never treated as zero.",
        "Public videoCount includes public Shorts and long-form uploads, excluding private/unlisted videos.",
        "avg_views_per_day_since_pub is lifetime average since publication, not instantaneous live velocity.",
        "Metadata-only automation analysis is qualitative and cannot prove AI or code usage without media inspection.",
    ]


# ---------------------------------------------------------------------------
# CLI Argument Parsing
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="discover.py",
        description="YouTube Niche Hunter — quota-aware YouTube breakout discovery engine (Arkent).",
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="discover",
        help="Mode or shortcut: discover | shorts | code | remotion | aivideo | hybrid | ai | niche | analyze | expand | refilter | check-setup | <topic>",
    )
    parser.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Optional topic (for niche mode) or channel URL/@handle/ID (for analyze/expand mode).",
    )

    # Strict filters
    parser.add_argument("--topic", default=None, help="Niche topic for targeted search.")
    parser.add_argument("--channel", default=None, help="Channel URL, @handle, or ID for analysis.")
    parser.add_argument("--format", dest="content_format", choices=["shorts", "long", "all"], default=None)
    parser.add_argument("--min-subs", type=int, default=None, help="Strict minimum subscriber count.")
    parser.add_argument("--max-subs", type=int, default=None, help="Strict maximum subscriber count (default 50000).")
    parser.add_argument("--no-sub-limit", action="store_true", help="Remove maximum subscriber cap.")
    parser.add_argument("--allow-hidden-subs", action="store_true", help="Allow channels with hidden subscriber counts.")
    parser.add_argument("--min-views", type=int, default=None, help="Strict minimum video views.")
    parser.add_argument("--max-views", type=int, default=None, help="Strict maximum video views.")
    parser.add_argument("--channel-age-days", type=int, default=None, help="Max channel age in days (30, 90, 180, 365...).")
    parser.add_argument("--channel-created-after", default=None, help="Channel created on/after YYYY-MM-DD.")
    parser.add_argument("--channel-created-before", default=None, help="Channel created on/before YYYY-MM-DD.")
    parser.add_argument("--published-days", type=int, default=None, help="Video published within last N days (default 30).")
    parser.add_argument("--published-after", default=None, help="Video published on/after YYYY-MM-DD.")
    parser.add_argument("--published-before", default=None, help="Video published on/before YYYY-MM-DD.")
    parser.add_argument("--min-videos", type=int, default=None, help="Minimum public channel video count.")
    parser.add_argument("--max-videos", type=int, default=None, help="Maximum public channel video count.")
    parser.add_argument("--min-ratio", type=float, default=None, help="Minimum views-to-subscribers ratio.")
    parser.add_argument("--min-avg-views-per-day", type=float, default=None, help="Minimum lifetime avg views/day.")
    parser.add_argument("--min-successful-uploads", type=int, default=None, help="Minimum successful recent uploads.")
    parser.add_argument("--min-median-views", type=int, default=None, help="Minimum median recent video views.")
    parser.add_argument("--language", default=None, help="Content language ISO 639-1 (en, ru, es, pt, hi, any).")
    parser.add_argument(
        "--track",
        choices=["any", "code", "remotion", "aivideo", "hybrid"],
        default=None,
        help="Production track: code (Remotion/Manim/Canvas/physics), remotion (What-If kinetic graphics), aivideo (Veo/Kling/Sora), hybrid, or any.",
    )
    parser.add_argument("--ai-focus", action="store_true", help="Prioritize hidden AI/faceless/procedural query archetypes.")
    parser.add_argument("--exclude-clips-vlogs", action="store_true", help="Exclude obvious movie/TV clips, podcasts, and live vlogs.")

    # Qualitative filter tags (passed through to LLM for shortlisted filtering)
    parser.add_argument("--production-method", choices=["any", "ai", "code", "hybrid", "faceless"], default=None)
    parser.add_argument("--automation-potential", choices=["any", "medium_or_higher", "high"], default=None)
    parser.add_argument("--production-complexity", choices=["any", "medium_or_lower", "low"], default=None)
    parser.add_argument("--topic-refinement", default=None, help="Qualitative topic refinement (e.g. '3D animations').")

    # Ranking & Budget
    parser.add_argument(
        "--sort-by",
        choices=["deterministic_score", "views_to_subs", "views", "avg_views_per_day", "repeatability", "automation_signals"],
        default=None,
    )
    parser.add_argument("--depth", choices=["quick", "standard", "deep"], default="quick")
    parser.add_argument("--results", type=int, default=None, help="Number of channels to return (default 5).")
    parser.add_argument("--max-search-requests", type=int, default=None, help="Override discovery search.list cap.")
    parser.add_argument("--max-quota", type=int, default=None, help="Override max API quota units.")
    parser.add_argument("--query-offset", type=int, default=0, help="Rotate discovery queries by N positions.")

    # Session, cache, snapshots, thumbnails, diagnostics
    parser.add_argument("--reuse-session", action="store_true", help="Refilter last saved session without API calls.")
    parser.add_argument("--extend-session", action="store_true", help="Run fresh queries and merge into last session.")
    parser.add_argument("--session-file", default=None, help="Custom path for session JSON.")
    parser.add_argument("--cache-dir", default=None, help="Custom directory for API cache and snapshots.")
    parser.add_argument("--no-cache", action="store_true", help="Bypass local API response cache.")
    parser.add_argument("--save-snapshot", action="store_true", help="Record local channel snapshot for future delta checks.")
    parser.add_argument("--fetch-thumbnails", action="store_true", help="Download static thumbnails for top 5 shortlisted channels (0 API quota).")
    parser.add_argument("--verify-api", action="store_true", help="With check-setup, make 1-unit live verification call.")
    parser.add_argument("--print-config-only", action="store_true", help="Print structured search config summary without API calls.")
    return parser


def config_from_args(args: argparse.Namespace) -> SearchConfig:
    """Build validated SearchConfig from parsed CLI arguments."""
    cmd = (args.command or "discover").strip()
    cmd_lower = cmd.lower()

    mode = "discover"
    topic = args.topic
    channel_target = args.channel
    fmt = args.content_format
    track = args.track or "any"
    ai_focus = bool(args.ai_focus)
    exclude_clips_vlogs = bool(args.exclude_clips_vlogs)
    default_sort = "deterministic_score"
    default_search_req = args.max_search_requests
    default_prod_method = args.production_method or "any"

    if cmd_lower == "discover":
        mode = "discover"
    elif cmd_lower == "shorts":
        mode = "discover"
        fmt = fmt or "shorts"
    elif cmd_lower in ("code", "remotion"):
        mode = "discover"
        track = "remotion" if cmd_lower == "remotion" else "code"
        exclude_clips_vlogs = True
        fmt = fmt or "shorts"
        default_sort = "automation_signals"
        default_prod_method = args.production_method or "code"
    elif cmd_lower in ("aivideo", "video-gen", "videogen"):
        mode = "discover"
        track = "aivideo"
        ai_focus = True
        exclude_clips_vlogs = True
        fmt = fmt or "shorts"
        default_sort = "automation_signals"
        default_prod_method = args.production_method or "ai"
    elif cmd_lower == "hybrid":
        mode = "discover"
        track = "hybrid"
        ai_focus = True
        exclude_clips_vlogs = True
        fmt = fmt or "shorts"
        default_sort = "automation_signals"
        default_prod_method = args.production_method or "hybrid"
    elif cmd_lower == "ai":
        mode = "discover"
        ai_focus = True
        exclude_clips_vlogs = True
        fmt = fmt or "shorts"
        default_sort = "automation_signals"
    elif cmd_lower == "niche":
        mode = "niche"
        topic = topic or args.target
    elif cmd_lower == "analyze":
        mode = "analyze"
        channel_target = channel_target or args.target
    elif cmd_lower == "expand":
        mode = "expand"
        channel_target = channel_target or args.target
        fmt = fmt or "shorts"
        if default_search_req is None and args.depth == "quick":
            default_search_req = 3
    else:
        # Direct topic shortcut: e.g. `/youtube-niche roblox`
        mode = "niche"
        topic = topic or (f"{cmd} {args.target}".strip() if args.target else cmd)

    max_subs: Optional[int]
    if args.no_sub_limit:
        max_subs = None
    elif args.max_subs is not None:
        max_subs = args.max_subs
    else:
        max_subs = DEFAULT_MAX_SUBSCRIBERS

    pub_days = args.published_days
    if pub_days is None and not args.published_after and not args.published_before:
        pub_days = DEFAULT_PUBLISHED_WITHIN_DAYS

    strict = StrictFilters(
        content_format=fmt or "all",
        min_subscribers=args.min_subs,
        max_subscribers=max_subs,
        allow_hidden_subscribers=bool(args.allow_hidden_subs),
        min_views=args.min_views,
        max_views=args.max_views,
        channel_age_max_days=args.channel_age_days,
        channel_created_after=args.channel_created_after,
        channel_created_before=args.channel_created_before,
        published_within_days=pub_days,
        published_after=args.published_after,
        published_before=args.published_before,
        min_channel_videos=args.min_videos,
        max_channel_videos=args.max_videos,
        min_views_to_subs_ratio=args.min_ratio,
        min_avg_views_per_day=args.min_avg_views_per_day,
        min_successful_recent_uploads=args.min_successful_uploads,
        min_median_recent_views=args.min_median_views,
        content_language=args.language,
        exclude_clips_vlogs=exclude_clips_vlogs,
    )
    ranking = RankingPreferences(sort_by=args.sort_by or default_sort)
    qualitative = QualitativeFilters(
        production_method=default_prod_method,
        automation_potential=args.automation_potential or "any",
        production_complexity=args.production_complexity or "any",
        topic_refinement=args.topic_refinement,
    )
    budget = SearchBudget.from_depth(
        depth=args.depth,
        max_results=args.results if args.results is not None else 5,
        max_search_requests=default_search_req,
        max_quota_units=args.max_quota,
        query_offset=args.query_offset,
    )
    cfg = SearchConfig(
        mode=mode,
        topic=topic,
        channel_target=channel_target,
        production_track=track,
        ai_focus=ai_focus,
        strict_filters=strict,
        ranking_preferences=ranking,
        qualitative_filters=qualitative,
        budget=budget,
    )
    cfg.validate()
    return cfg


def _extract_refilter_updates(args: argparse.Namespace) -> Dict[str, Any]:
    """Collect only explicitly specified CLI overrides for follow-up refiltering."""
    sf_updates: Dict[str, Any] = {}
    if args.content_format is not None:
        sf_updates["content_format"] = args.content_format
    if args.min_subs is not None:
        sf_updates["min_subscribers"] = args.min_subs
    if args.no_sub_limit:
        sf_updates["max_subscribers"] = None
    elif args.max_subs is not None:
        sf_updates["max_subscribers"] = args.max_subs
    if args.allow_hidden_subs:
        sf_updates["allow_hidden_subscribers"] = True
    if args.min_views is not None:
        sf_updates["min_views"] = args.min_views
    if args.max_views is not None:
        sf_updates["max_views"] = args.max_views
    if args.channel_age_days is not None:
        sf_updates["channel_age_max_days"] = args.channel_age_days
        sf_updates["channel_created_after"] = None
        sf_updates["channel_created_before"] = None
    if args.channel_created_after is not None:
        sf_updates["channel_created_after"] = args.channel_created_after
        sf_updates["channel_age_max_days"] = None
    if args.channel_created_before is not None:
        sf_updates["channel_created_before"] = args.channel_created_before
    if args.published_days is not None:
        sf_updates["published_within_days"] = args.published_days
        sf_updates["published_after"] = None
        sf_updates["published_before"] = None
    if args.published_after is not None:
        sf_updates["published_after"] = args.published_after
        sf_updates["published_within_days"] = None
    if args.published_before is not None:
        sf_updates["published_before"] = args.published_before
    if args.min_videos is not None:
        sf_updates["min_channel_videos"] = args.min_videos
    if args.max_videos is not None:
        sf_updates["max_channel_videos"] = args.max_videos
    if args.min_ratio is not None:
        sf_updates["min_views_to_subs_ratio"] = args.min_ratio
    if args.min_avg_views_per_day is not None:
        sf_updates["min_avg_views_per_day"] = args.min_avg_views_per_day
    if args.min_successful_uploads is not None:
        sf_updates["min_successful_recent_uploads"] = args.min_successful_uploads
    if args.min_median_views is not None:
        sf_updates["min_median_recent_views"] = args.min_median_views
    if args.language is not None:
        sf_updates["content_language"] = None if args.language.lower() == "any" else args.language.lower()
    if args.exclude_clips_vlogs:
        sf_updates["exclude_clips_vlogs"] = True

    qf_updates: Dict[str, Any] = {}
    if args.production_method is not None:
        qf_updates["production_method"] = args.production_method
    if args.automation_potential is not None:
        qf_updates["automation_potential"] = args.automation_potential
    if args.production_complexity is not None:
        qf_updates["production_complexity"] = args.production_complexity
    if args.topic_refinement is not None:
        qf_updates["topic_refinement"] = args.topic_refinement

    rp_updates: Dict[str, Any] = {}
    if args.sort_by is not None:
        rp_updates["sort_by"] = args.sort_by

    budget_updates: Dict[str, Any] = {}
    if args.results is not None:
        budget_updates["max_results"] = args.results

    out: Dict[str, Any] = {}
    if sf_updates:
        out["strict_filters"] = sf_updates
    if qf_updates:
        out["qualitative_filters"] = qf_updates
    if rp_updates:
        out["ranking_preferences"] = rp_updates
    if budget_updates:
        out["budget"] = budget_updates
    return out


def main(argv: Optional[List[str]] = None) -> int:
    # Ensure clean UTF-8 output on Windows consoles
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except OSError:
            pass

    parser = build_parser()
    args = parser.parse_args(argv)
    cache_dir = Path(args.cache_dir).expanduser() if args.cache_dir else None
    session_path = Path(args.session_file).expanduser() if args.session_file else None
    cmd_lower = (args.command or "discover").strip().lower()

    try:
        if cmd_lower == "check-setup":
            payload = run_check_setup(verify_api=args.verify_api, cache_dir=cache_dir)
        elif cmd_lower == "refilter" or args.reuse_session:
            updates = _extract_refilter_updates(args)
            payload = run_refilter(
                updates,
                cache_dir=cache_dir,
                session_path=session_path,
                save_snapshot=args.save_snapshot,
            )
        else:
            cfg = config_from_args(args)
            if args.print_config_only:
                payload = {"status": "ok", "search_config": cfg.summary_dict(), "raw_config": cfg.to_dict()}
            elif cfg.mode == "analyze":
                payload = run_channel_analysis(
                    cfg.channel_target or "",
                    content_format=cfg.strict_filters.content_format,
                    client=None,
                    cache_dir=cache_dir,
                    no_cache=args.no_cache,
                    save_snapshot=args.save_snapshot,
                )
            elif cfg.mode == "expand":
                payload = run_expand(
                    cfg,
                    client=None,
                    cache_dir=cache_dir,
                    session_path=session_path,
                    no_cache=args.no_cache,
                    save_snapshot=args.save_snapshot,
                    fetch_thumbnails=args.fetch_thumbnails,
                )
            else:
                payload = run_discovery(
                    cfg,
                    cache_dir=cache_dir,
                    session_path=session_path,
                    no_cache=args.no_cache,
                    extend_session=args.extend_session,
                    save_snapshot=args.save_snapshot,
                    fetch_thumbnails=args.fetch_thumbnails,
                )
    except ValueError as exc:
        payload = {"status": "error", "error_code": "INVALID_CONFIG", "message": str(exc)}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 2

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    if cmd_lower == "check-setup":
        return 0 if payload.get("status") in ("ok", "setup_incomplete") else 1
    return 0 if payload.get("status") in ("ok", "budget_limited", "partial") else 1


if __name__ == "__main__":
    raise SystemExit(main())
