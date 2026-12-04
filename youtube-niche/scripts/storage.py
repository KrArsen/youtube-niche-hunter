"""Local JSON cache, session candidate-pool storage, and optional historical snapshots.

Pure Python standard library implementation supporting Windows, macOS, and Linux.
Never stores API keys or credentials.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any, Callable, Dict, List, Optional
from urllib import request as urlrequest


DEFAULT_CACHE_TTL_SECONDS = 6 * 3600  # 6 hours
MAX_SNAPSHOTS_PER_CHANNEL = 20


def default_cache_dir() -> Path:
    """Resolve cross-platform user cache directory outside the git repository."""
    env_override = os.environ.get("YOUTUBE_NICHE_CACHE_DIR")
    if env_override:
        return Path(env_override).expanduser()

    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "youtube-niche-hunter"
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        return Path(xdg_cache) / "youtube-niche-hunter"
    return Path.home() / ".cache" / "youtube-niche-hunter"


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    tmp_path.replace(path)


class LocalCache:
    """File-backed TTL cache for YouTube Data API v3 responses."""

    def __init__(
        self,
        cache_dir: Optional[Path] = None,
        ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        enabled: bool = True,
    ) -> None:
        self.base_dir = (cache_dir or default_cache_dir()) / "api_cache"
        self.ttl_seconds = max(0, int(ttl_seconds))
        self.enabled = enabled
        self.hits = 0
        self.misses = 0

    def _key_path(self, endpoint: str, params: Dict[str, Any]) -> Path:
        # Exclude any credential parameter defensively before hashing.
        safe_params = {
            k: v for k, v in sorted(params.items()) if k.lower() != "key" and v is not None
        }
        canonical = json.dumps({"endpoint": endpoint, "params": safe_params}, sort_keys=True)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return self.base_dir / f"{endpoint}_{digest[:24]}.json"

    def get(self, endpoint: str, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not self.enabled or self.ttl_seconds <= 0:
            self.misses += 1
            return None

        path = self._key_path(endpoint, params)
        if not path.is_file():
            self.misses += 1
            return None

        try:
            with path.open("r", encoding="utf-8") as fh:
                entry = json.load(fh)
            stored_at = float(entry.get("stored_at", 0))
            if (time.time() - stored_at) > self.ttl_seconds:
                self.misses += 1
                return None
            payload = entry.get("payload")
            if isinstance(payload, dict):
                self.hits += 1
                return payload
        except (OSError, ValueError, TypeError):
            pass

        self.misses += 1
        return None

    def set(self, endpoint: str, params: Dict[str, Any], payload: Dict[str, Any]) -> None:
        if not self.enabled or self.ttl_seconds <= 0:
            return
        path = self._key_path(endpoint, params)
        entry = {"stored_at": time.time(), "endpoint": endpoint, "payload": payload}
        try:
            _write_json_atomic(path, entry)
        except OSError:
            # Caching failure must never crash discovery.
            pass


class SessionStore:
    """Stores the most recent enriched candidate pool for zero-quota follow-up refiltering."""

    def __init__(self, session_path: Optional[Path] = None, cache_dir: Optional[Path] = None) -> None:
        if session_path is not None:
            self.path = Path(session_path)
        else:
            self.path = (cache_dir or default_cache_dir()) / "last_session.json"

    def save(self, data: Dict[str, Any]) -> Path:
        envelope = {
            "saved_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            **data,
        }
        _write_json_atomic(self.path, envelope)
        return self.path

    def load(self) -> Optional[Dict[str, Any]]:
        if not self.path.is_file():
            return None
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None


class SnapshotStore:
    """Optional local historical snapshots for measuring real changes across runs."""

    def __init__(self, snapshot_path: Optional[Path] = None, cache_dir: Optional[Path] = None) -> None:
        if snapshot_path is not None:
            self.path = Path(snapshot_path)
        else:
            self.path = (cache_dir or default_cache_dir()) / "snapshots.json"

    def _load_all(self) -> Dict[str, List[Dict[str, Any]]]:
        if not self.path.is_file():
            return {}
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def get_latest(self, channel_id: str) -> Optional[Dict[str, Any]]:
        history = self._load_all().get(channel_id) or []
        return history[-1] if history else None

    def record(self, channel_id: str, snapshot: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Append a real observation and return the previous observation (if any)."""
        all_data = self._load_all()
        history = all_data.get(channel_id) or []
        previous = history[-1] if history else None
        history.append(snapshot)
        all_data[channel_id] = history[-MAX_SNAPSHOTS_PER_CHANNEL:]
        try:
            _write_json_atomic(self.path, all_data)
        except OSError:
            pass
        return previous


def fetch_shortlist_thumbnails(
    candidates: List[Dict[str, Any]],
    *,
    cache_dir: Optional[Path] = None,
    max_count: int = 5,
    timeout: float = 10.0,
    fetcher: Optional[Callable[[str, float], bytes]] = None,
) -> int:
    """Download lightweight static YouTube thumbnails ONLY for the top shortlisted videos.

    Uses static i.ytimg.com endpoints (0 YouTube Data API quota units). Attaches
    `thumbnail_local_path` onto each candidate's `best_video` dict when fetched.
    """
    thumbs_dir = (cache_dir or default_cache_dir()) / "thumbnails"
    thumbs_dir.mkdir(parents=True, exist_ok=True)

    def _default_fetch(url: str, to: float) -> bytes:
        req = urlrequest.Request(url, headers={"User-Agent": "YouTubeNicheHunter/0.2 (Arkent)"})
        with urlrequest.urlopen(req, timeout=to) as resp:
            return resp.read()

    get_bytes = fetcher or _default_fetch
    downloaded = 0

    for item in candidates[: max(0, max_count)]:
        best = item.get("best_video") or {}
        vid = best.get("video_id")
        if not vid:
            continue
        dst = thumbs_dir / f"{vid}.jpg"
        if dst.is_file() and dst.stat().st_size > 1000:
            best["thumbnail_local_path"] = str(dst)
            downloaded += 1
            continue
        for variant in ("hqdefault", "sddefault"):
            url = f"https://i.ytimg.com/vi/{vid}/{variant}.jpg"
            try:
                raw = get_bytes(url, timeout)
                if raw and len(raw) > 1000:
                    dst.write_bytes(raw)
                    best["thumbnail_local_path"] = str(dst)
                    downloaded += 1
                    break
            except Exception:
                continue
    return downloaded

