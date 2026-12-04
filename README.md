# YouTube Niche Hunter — by Arkent

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-green.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-Stdlib%20Only-brightgreen.svg)](#architecture)

> [Русская версия (README.ru.md)](README.ru.md)

**YouTube Niche Hunter** is a lightweight, open-source Claude Code Skill published under the **Arkent** brand. It discovers small, overlooked breakout YouTube channels and identifies repeatable content formats that can realistically be automated with AI, code, or reusable production pipelines — using only the official YouTube Data API v3 and Python's standard library.

No web app, no database server, no third-party `pip` dependencies, no scraping, and no telemetry.

---

## Key Features

- **AI & Pipeline Fingerprint Detection (v0.2.0)**: Targets hidden AI/faceless archetypes without relying on "AI" keywords, computes zero-quota structural signals (`title_template_score`, duration tightness, young-channel cadence), filters movie-clip/vlog noise (`--exclude-clips-vlogs`), supports two-stage micro-niche cluster expansion (`expand <channel>`), and optional **0-quota** Top-5 thumbnail download (`--fetch-thumbnails`) for visual verification.
- **Strict Deterministic Filtering**: Enforces exact subscriber bounds, video views, channel age, video publication dates, public video counts, content language, and breakout thresholds in Python before any LLM token is spent. Never silently relaxes strict limits and never treats hidden subscriber counts as zero.
- **Repeatability vs. Single-Hit Filtering**: Fetches recent uploads only for top shortlisted channels to distinguish repeatable high-performing formats from single viral outliers, emerging breakouts, and established channels.
- **Transparent Opportunity Score (0–100)**: Combines deterministic quantitative metrics (0–65 pts: breakout 30, recent performance 20, repeatability 15) with qualitative LLM automation evaluation (0–35 pts: automation potential 25, low production complexity 10) and honest confidence labels.
- **Low Token & API Quota Consumption**: Batches up to 50 IDs per 1-unit API call, deduplicates channels, caches API responses locally, and supports **0-quota local session refiltering** on follow-up requests.
- **Claude-Independent Engine**: The underlying Python CLI (`youtube-niche/scripts/discover.py`) runs standalone and can be integrated with other LLM agents or local scripts.
- **Bilingual Experience**: Defaults to Russian when invoked with bare `/youtube-niche`, and automatically adapts to English or the user's language.

---

## Installation

### Option 1: Beginner-Friendly Installation via Claude Code

Open Claude Code and say:

> **"Install the YouTube Niche Hunter skill from this GitHub repository: `https://github.com/KrArsen/youtube-niche-hunter`"**

When installing, the agent should follow this safe, transparent checklist (no admin privileges required, no unreviewed remote installer scripts, never overwriting unrelated files):

1. **Retrieve the repository** (e.g., `git clone` into a temporary or projects folder).
2. **Inspect the skill files** (`youtube-niche/SKILL.md` and `youtube-niche/scripts/*.py`) before executing any code.
3. **Copy the skill directories** (`youtube-niche/`, `youtube-code/`, `youtube-aivideo/`) into Claude Code's personal skills folder:
   - macOS / Linux: `~/.claude/skills/`
   - Windows: `%USERPROFILE%\.claude\skills\`
   *(Registers `/youtube-niche`, `/youtube-code`, and `/youtube-aivideo`. Or copy into `<your-project>/.claude/skills/` for a single project.)*
4. **Verify Python 3.10+** is available (`python3 --version` or `python --version`).
5. **Verify API key configuration** (check `YOUTUBE_API_KEY` without printing its value; guide setup if missing).
6. **Verify installation** by running:
   ```bash
   python3 ~/.claude/skills/youtube-niche/scripts/discover.py check-setup
   ```
7. **Confirm how to invoke** `/youtube-niche` in Claude Code.

### Option 2: Manual Installation

#### macOS / Linux
```bash
git clone https://github.com/KrArsen/youtube-niche-hunter.git youtube-niche-hunter
mkdir -p ~/.claude/skills
cp -R youtube-niche-hunter/youtube-niche youtube-niche-hunter/youtube-code youtube-niche-hunter/youtube-aivideo ~/.claude/skills/
python3 ~/.claude/skills/youtube-niche/scripts/discover.py check-setup
```

#### Windows (PowerShell)
```powershell
git clone https://github.com/KrArsen/youtube-niche-hunter.git youtube-niche-hunter
New-Item -ItemType Directory -Force "$env:USERPROFILE\.claude\skills" | Out-Null
Copy-Item -Recurse -Force .\youtube-niche-hunter\youtube-niche, .\youtube-niche-hunter\youtube-code, .\youtube-niche-hunter\youtube-aivideo "$env:USERPROFILE\.claude\skills\"
python "$env:USERPROFILE\.claude\skills\youtube-niche\scripts\discover.py" check-setup
```

#### Project-Level Installation (Optional)
Copy `youtube-niche/` to `.claude/skills/youtube-niche/` inside any repository to share the skill with teammates in that workspace.

---

## YouTube Data API v3 Setup

YouTube Niche Hunter uses the free official **YouTube Data API v3** (default daily quota: **10,000 units/day**).

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create or select a project.
2. Go to **APIs & Services → Library**, search for **YouTube Data API v3**, and click **Enable**.
3. Go to **APIs & Services → Credentials → Create Credentials → API key**.
4. *(Recommended)* Restrict the key to **YouTube Data API v3**.
5. Set the `YOUTUBE_API_KEY` environment variable (never commit credentials to Git):

```bash
# macOS / Linux (add to ~/.zshrc or ~/.bashrc)
export YOUTUBE_API_KEY="YOUR_API_KEY"
```

```powershell
# Windows PowerShell (current session)
$env:YOUTUBE_API_KEY = "YOUR_API_KEY"

# Windows persistent user environment variable
setx YOUTUBE_API_KEY "YOUR_API_KEY"
```

Alternatively, store the key outside the repository in a local user config file:
- macOS / Linux: `~/.config/youtube-niche-hunter/config.json`
- Windows: `%USERPROFILE%\.config\youtube-niche-hunter\config.json` (or `%APPDATA%\youtube-niche-hunter\config.json`)

```json
{
  "youtube_api_key": "YOUR_API_KEY"
}
```

Verify setup (and optionally spend 1 quota unit to test connectivity):
```bash
python3 ~/.claude/skills/youtube-niche/scripts/discover.py check-setup --verify-api
```

*Without an API key*: the skill explains how to configure one and can optionally fall back to limited web search (if available in your host LLM), with explicit warnings that statistics will be incomplete and unverified.

---

## Usage Examples

### Inside Claude Code

```text
/youtube-niche                                    # Interactive wizard (includes Code vs AI Video track)
/youtube-code                                     # Dedicated shortcut: 100% code / Remotion / Manim / Canvas
/youtube-aivideo                                  # Dedicated shortcut: AI video-gen (Veo / Kling / Sora / Runway)
/youtube-niche remotion --max-subs 20000          # What If Verse / IFOLOGY kinetic motion-graphics niches
/youtube-niche code --max-subs 10000              # Procedural physics, Manim, data charts, visual quizzes
/youtube-niche aivideo --max-subs 10000           # Surreal AI gadgets, smart pet homes, 3D anatomy, POV history
/youtube-niche hybrid --max-subs 20000            # Remotion/FFmpeg + AI visuals & TTS
/youtube-niche analyze https://youtube.com/@handle
/youtube-niche expand https://youtube.com/@handle
/youtube-niche shorts --max-subs 5000 --min-views 1000000
```

Natural language requests work directly (skipping redundant setup questions):

> "Find YouTube Shorts channels with fewer than 5,000 subscribers that recently received over one million views."

Follow-up refinements reuse your locally cached candidate pool at **0 API quota cost**:

- *"Now search only channels under 1,000 subscribers."*
- *"Keep only 3D animations."*
- *"Raise minimum views to 1,000,000."*
- *"Show only channels created in the last 3 months."*
- *"Find 10 more similar channels."* (rotates queries and merges into the pool)

### Standalone Python CLI (Agent-Independent)

```bash
# Quick automatic Shorts discovery (default: <= 50K subs, >= 100K views, last 30 days)
python youtube-niche/scripts/discover.py shorts --max-subs 5000 --min-views 1000000

# Targeted niche search with custom subscriber range and language
python youtube-niche/scripts/discover.py niche "physics simulation" --format shorts --min-subs 500 --max-subs 10000 --language en --depth standard --results 10

# Analyze a single channel (~3 quota units)
python youtube-niche/scripts/discover.py analyze "https://www.youtube.com/@handle" --save-snapshot

# Zero-quota follow-up refilter on the last saved session
python youtube-niche/scripts/discover.py refilter --max-subs 1000 --channel-age-days 90

# Fetch fresh rotated queries and merge into the session pool
python youtube-niche/scripts/discover.py shorts --max-subs 5000 --extend-session --results 15
```

---

## Architecture & Token-Efficient Pipeline

```text
youtube-niche-hunter/
├── README.md
├── README.ru.md
├── LICENSE
├── .gitignore
├── youtube-niche/
│   ├── SKILL.md                      # Concise Claude Code skill instructions
│   ├── scripts/
│   │   ├── discover.py               # Standalone CLI & 11-step orchestration pipeline
│   │   ├── youtube_api.py            # Stdlib YouTube Data API v3 client + quota guardrails
│   │   ├── filters.py                # Strict filters, rounding bounds, duration & language helpers
│   │   ├── scoring.py                # Breakout metrics, outlier detection, 0-65 deterministic score
│   │   └── storage.py                # Local TTL API cache, session store, optional snapshots
│   └── references/
│       ├── discovery_queries.json    # 14 niche categories + exploratory non-AI queries
│       ├── filter_presets.json       # Advanced filter presets (loaded on demand)
│       └── analysis_rules.md         # Qualitative automation rubric & report format (loaded on demand)
└── tests/
    ├── fixtures/                     # Mock YouTube Data API v3 responses
    ├── test_filters.py
    ├── test_scoring.py
    ├── test_api_and_cache.py
    └── test_discover_pipeline.py
```

**11-Step Pipeline**:
1. Run bounded rotating/niche `search.list` calls.
2. Deduplicate video IDs and channel IDs.
3. Batch `videos.list` and `channels.list` (50 IDs per 1-unit call).
4. Enforce strict numerical, date, format, and language filters in Python.
5. Compute deterministic breakout metrics.
6. Rank preliminary candidates.
7. Fetch recent uploads (`playlistItems.list`) **only** for top shortlisted channels.
8. Validate repeatability, single-outlier concentration, and post-validation filters.
9. Pass only a compact, sanitized JSON shortlist to the LLM.
10. Perform qualitative automation feasibility & complexity analysis (0–35 pts).
11. Generate the concise final report with ranked table, Top 3 deep dives, and verdict.

---

## API Quota Consumption

Official YouTube Data API v3 costs: `search.list` = **100 units**, `videos.list` = **1 unit**, `channels.list` = **1 unit**, `playlistItems.list` = **1 unit** (failed calls cost 1 unit; default daily project pool = **10,000 units/day**; default `search.list` bucket on new projects = **100 calls/day**).

| Mode / Depth | `search.list` Calls | Typical Total Quota | Daily Pool Share |
|---|---:|---:|---:|
| `quick` (default) | ~5 | ~520–560 units | ~5.5% |
| `standard` | ~15 | ~1,550–1,650 units | ~16% |
| `deep` | ~30 | ~3,100–3,300 units | ~32% |
| `analyze` (single channel) | 0 | **~3 units** | ~0.03% |
| `refilter` (follow-up) | 0 | **0 units** | 0% |

Local TTL caching (6 hours by default) eliminates repeat API costs across iterative queries.

---

## Running Automated Tests

All tests use Python's built-in `unittest` module with local JSON fixtures (no API key or internet access required):

```bash
python -m unittest discover -s tests -v
```

*(Note: Mocked unit tests validate logic, filters, scoring, cache, quota guardrails, and error handling — they are not a substitute for a live API test with a real `YOUTUBE_API_KEY`.)*

---

## Known Limitations

- **Shorts Detection**: YouTube Data API v3 has no native `isShort` boolean. Shorts are inferred from duration `<= 180s` (reflecting YouTube's 3-minute Shorts limit) plus `#shorts` cues, without inspecting stream aspect ratios; short horizontal clips under 3 minutes can occasionally match.
- **Rounded & Hidden Subscribers**: YouTube rounds public `subscriberCount` down to 3 significant figures (e.g., `5,000` represents `5,000–5,009`). Hidden subscriber counts (`hiddenSubscriberCount: true`) are never converted to `0` and are excluded by default when subscriber limits are set.
- **Public Video Count**: `statistics.videoCount` includes public Shorts and long-form uploads, excluding private and unlisted videos.
- **Average Views/Day ≠ Live Velocity**: `avg_views_per_day_since_pub` measures lifetime average views since publication, not instantaneous current velocity. Use `--save-snapshot` across multiple dates to measure real observed deltas.
- **Channel Creation vs. Niche Pivot**: An older channel may have recently pivoted into a new format; the engine flags long upload gaps as potential pivots, but full historical back-catalogs are not crawled.
- **Language vs. Geography**: Content language (`defaultAudioLanguage` / `defaultLanguage` / script heuristic) is separated from `channel.country`; audience demographics and RPM are never invented.
- **Metadata-Only Automation Analysis**: Unless actual video frames and audio are inspected, automation indicators are qualitative hypotheses with lowered confidence (capped at `Medium` or `Low`) and never proof of AI/code production.
- **Competition & Success**: Opportunity Score (0–100) is a research heuristic, not a probability of success or guaranteed monetization. Few discovered channels in a budgeted search sample do not prove low market competition.

---

## License

MIT License © 2026 **Arkent**. See [LICENSE](LICENSE).
