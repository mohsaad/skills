---
name: job-scout
description: Poll 130+ keyless robotics, Physical AI, robotics deployment, ML/AI startup, and Big Tech career APIs (plus keyless discovery feeds), auto-discover new robotics/Physical AI startups monthly, filter to the daily Top 5 Senior-to-Staff roles ranked by pay, equity, and level, and post to Discord.
version: 1.3.0
metadata:
  hermes:
    category: career
    tags: [jobs, robotics, physical-ai, deployment, big-tech, ml, infra, discord, ats, ashby, greenhouse, lever, workday, self-updating]
    requires_tools: [bash]
    config:
      discord_channel: "#jobs"
      discord_target_env: "JOB_SCOUT_DISCORD_TARGET"
      state_db: "~/.hermes/state/job-scout/seen_jobs.db"
      max_posts_per_digest: 5
      min_fit_score: 75
      include_discovery_feeds: true
      monthly_discovery_auto_add: true
      monthly_discovery_max_add: 15
---

# Robotics, Physical AI, Deployment & Big Tech Job Scout (Beelink Hermes → Discord)

Automatically monitors **131 verified robotics, Physical AI, robotics deployment, autonomy, computer vision, ML/AI startup, and Big Tech** career feeds via public, **keyless** JSON APIs (Ashby, Greenhouse, Lever, Workday CXS, Amazon Jobs, Eightfold) plus optional keyless discovery feeds (HN "Who's Hiring" via Algolia, Remotive, RemoteOK, Jobicy, Himalayas). Deduplicates postings locally in SQLite on your Beelink server, scores only **newly posted** roles against [`profile.md`](./profile.md), and posts high-signal matches to Discord.

## Prerequisites
- **Python 3.9+** on the Beelink (zero `pip` dependencies — `scripts/fetch_jobs.py` uses Python stdlib only).
- **Outbound HTTPS access** from the Beelink to public ATS endpoints (`api.ashbyhq.com`, `boards-api.greenhouse.io`, `api.lever.co`) and optional discovery feeds (`hn.algolia.com`, `remotive.com`, `remoteok.com`, `jobicy.com`, `himalayas.app`).
- **No API keys required.**

---

## Architecture on Beelink (Host `--no-agent --script` Dispatch)
Because Hermes on the Beelink runs agent `terminal` calls inside Docker, scheduled jobs run directly on the **host** via `hermes cron create --no-agent --script` so they have persistent access to `~/.hermes/state/job-scout/seen_jobs.db`, `~/.hermes/skills/job-scout/companies.json`, and `hermes send`:
- **Daily (`~/.hermes/scripts/job_scout_daily.py` → `scripts/daily_dispatch.py`):** Fetches all 130+ keyless ATS/career boards (+ keyless discovery feeds on Mondays), exits immediately with **$0 LLM cost** if 0 unseen Senior–Staff roles match, otherwise makes **one single Bedrock Haiku Converse call** (~7k–15k tokens, ~$0.01/run) to pick the Top 5 by pay/equity/level and posts **5 separate messages** to `#jobs` (`$JOB_SCOUT_DISCORD_TARGET` in `~/.hermes/.env`) via `hermes send` (no header).
- **Monthly (`~/.hermes/scripts/job_scout_monthly.py` → `scripts/monthly_discovery_dispatch.py`):** **$0.00 LLM cost** — discovers newly hiring robotics startups (YC OSS + HN Who's Hiring + TechCrunch RSS), verifies keyless ATS boards, updates `companies.json`, checks board health, and posts the summary to `#jobs` if anything changed.

---

## Manual / Interactive Workflow

Follow these steps whenever triggered on the daily schedule or when the user asks to check for jobs in Discord.

### Step 1: Fetch, Extract Comp/Level & Deduplicate New Postings
Run the keyless fetcher script (use `--include-feeds` on weekly/Monday runs or whenever `include_discovery_feeds` is true; omit `--include-feeds` for fast ~10–15s daily ATS-only sweeps):

```bash
python3 <skill_dir>/scripts/fetch_jobs.py \
  --sort comp_level \
  --min-score 55 \
  --min-level 3 \
  --max-level 4 \
  --max-per-company 2 \
  --limit 15
```

- The script queries all enabled companies in [`companies.json`](./companies.json) concurrently, extracts **full-JD base pay ranges (`base_min_usd`–`base_max_usd`), equity signals (`has_equity`, `equity_note`), and seniority tiers (`level_tier`, `level_label`)** before truncating descriptions, enforces the **Senior through Staff** band (`--min-level 3 --max-level 4`, excluding below-Senior and excluding Senior Staff/Principal+), filters to **Seattle / Bay Area / Chicago / US Remote** and **SWE / ML / Robotics / Infra** roles, excludes non-engineering/internships/TPM/Zoox, skips jobs already in SQLite (`seen_jobs.db`), and returns up to 15 top pre-ranked candidates as JSON.
- If `stats.returned_for_ranking == 0`:
  - **Scheduled daily run:** Respond with exactly `[SILENT]` (do not spam `#jobs` with "no new jobs").
  - **Manual user request:** Reply concisely with the scan stats (`Scanned 100+ companies — no new matching roles since last check.`).

---

### Step 2: Filter to Top 5 by Pay / Equity / Level (with Fit Gate)
Read [`profile.md`](./profile.md) and evaluate each candidate returned in Step 1:

1. **Experience Fit Gate (≥ 75 / 100) & Level Band (`Senior`–`Staff`):** Score domain alignment (perception, mapping, SLAM, sensor fusion/calibration, point clouds, robotics/autonomy systems, 3D CV, ML/distributed infra), tech stack overlap (C++, Python, PyTorch, ROS, AWS/K8s), and target location. Drop anything below **75**, below **Senior** (junior/mid), or **Senior Staff / Principal+**.
2. **Rank Eligible Roles Strictly by Pay / Equity / Level:**
   - **Base Pay & Total Comp:** Higher disclosed USD ranges first (e.g., `$240k–$360k` > `$190k–$250k` > unlisted).
   - **Equity Upside:** Prioritize postings with explicit equity/RSU/founding equity signals and high-upside robotics/AI startups.
   - **Level / Seniority:** `Staff / Tech Lead / Founding` (`4`) > `Senior / MTS` (`3`).
   - Use Experience Fit Score as the tie-breaker.
3. **Cap strictly at Top 5 per day** (`config.max_posts_per_digest: 5`), keeping at most **1–2 roles per company** so the daily Top 5 is diverse.

---

### Step 3: Post Daily Top 5 to Discord `#jobs` (One Message Per Role, No Header)
Send **1 individual top-level Discord message per role** (up to 5 messages/day, ranked #1 → #5) to **`#jobs`** (configured via `JOB_SCOUT_DISCORD_TARGET=discord:<channel_id>` in `~/.hermes/.env`) with **no header/intro message** so each card stays clean and can be reacted to, threaded, or replied to directly.

**Hermes Separate-Message Delivery Rule:**
- A single cron output posts as one combined message (paragraphs do not split into separate messages).
- Send each of the Top 5 roles as its own top-level message to `#jobs` (`$JOB_SCOUT_DISCORD_TARGET`) using the built-in `hermes send` CLI (one call per role, up to 5 calls):
  ```bash
  hermes send --to "$JOB_SCOUT_DISCORD_TARGET" --file - <<'EOF'
  **#1 · Company — Role Title** · `Staff / Tech Lead` · `Fit 95`
  💰 **$240k–$360k + Equity** · 📍 Seattle, WA · 🗓 Dec 16
  _Why:_ One sharp sentence connecting the role to Mohammad's experience.
  <https://...>
  EOF
  ```
- After sending the individual cards (or if 0 roles qualify on a scheduled run), respond with exactly `[SILENT]` so cron does not post any extra header or summary message.

Each job message includes:
- **#Rank · Company — Role Title** · `[Level]` · `Fit XX`
- **Comp & Equity:** Exact base range + equity signal (or `Comp unlisted · Equity`) · Location · Posted date (if available)
- **Why it fits:** 1 sharp sentence connecting the role to Mohammad's specific background (e.g., *TRI sensor fusion/calibration*, *Amazon Robotics point-cloud segmentation / vision QC*, *Zoox fleet mapping*, or *AKASA distributed systems/AWS infra*).
- Direct apply link wrapped in `<...>` to avoid bulky link embeds.

#### Daily Top 5 Discord Messages Example

**Message 1:**
```markdown
**#1 · Shield AI — Staff Software Engineer, Perception** · `Staff / Tech Lead` · `Fit 95`
💰 **$240k–$360k + Equity** · 📍 Seattle, WA / San Mateo, CA · 🗓 Dec 16
_Why:_ Direct bullseye for your TRI sensor fusion/calibration, Iris drone CV, and Zoox perception/mapping stack at Staff scope in Seattle.
<https://jobs.ashbyhq.com/shield/0b01f430-06ec-42c9-9d13-0a3e4ef34cae>
```

**Message 2:**
```markdown
**#2 · Lambda — Senior Software Engineer** · `Senior / MTS` · `Fit 83`
💰 **$266k–$395k + Equity** · 📍 Bellevue, WA / San Francisco, CA / Remote · 🗓 Dec 16
_Why:_ High-comp AI cloud infrastructure role locally in Bellevue/Remote leveraging your AKASA distributed systems, AWS, and K8s background.
<https://jobs.ashbyhq.com/Lambda/56d8d1f1-d247-41b3-93e0-359160ef2ed2>
```

*(Messages 3–5 follow the exact same 4-line card format for roles #3–#5.)*

---

### Step 4: Monthly Self-Updating Company Discovery (1st Week of Each Month)
Once a month (e.g., 3rd of each month at 10:00 AM PT, right after the monthly HN "Who's Hiring" thread drops) — or whenever the user says **`discover companies`** / **`refresh watchlist`** in Discord — run the keyless startup discovery pipeline to find newly funded/hiring robotics & autonomy startups and audit existing boards:

```bash
python3 <skill_dir>/scripts/discover_companies.py \
  --focus robotics \
  --auto-add \
  --check-health \
  --max-add 15
```

- **What it queries (100% keyless):**
  1. **Y Combinator OSS JSON API** (`yc-oss.github.io/api/tags/robotics.json` & `companies/hiring.json`) — newly active & hiring YC robotics/autonomy startups.
  2. **Hacker News "Who's Hiring" (Algolia API)** — latest 2 monthly threads filtered for robotics/autonomy/perception/CV startups in target hubs/remote.
  3. **TechCrunch Robotics RSS** (`techcrunch.com/category/robotics/feed/`) — newly announced/funded robotics startups.
- **Safety & Anti-Collision Gates:** Every candidate's career page is crawled for a genuine public ATS link (Ashby, Greenhouse, Lever, SmartRecruiters, Workable), verified live for HTTP 200 JSON, required to have **≥1 open SWE/ML/Robotics/Infra role** in Seattle/Bay/Chicago/Remote, and checked for genuine robotics/ML domain content. Muted companies (`enabled: false`) and `excluded_companies` (e.g., `Zoox`) are never re-added.
- **Health Check:** `--check-health` flags any existing watchlist board that has been empty/unreachable for 2+ consecutive monthly checks (e.g., if a startup migrated ATS platforms).
- **Optional `--focus both`:** Use `--focus both` if the user wants to discover new ML infrastructure startups as well as robotics startups. Omit `--auto-add` to preview candidates before updating `companies.json`.

#### Monthly Discovery Discord Report Example
```markdown
**🧭 Monthly Watchlist Refresh — Jan 2027**
_Probed 64 robotics startups (YC + HN Who's Hiring + TechCrunch) · Watchlist now **106** companies_

**Added (6 verified keyless ATS boards):**
- **Acme Robotics** (`ashby:acmerobotics`) — 4 matching roles · _e.g. Senior Perception Engineer (SF)_
- **Stratos Autonomy** (`greenhouse:stratos`) — 3 matching roles · _e.g. Staff SLAM Engineer (Seattle)_

**⚠️ Stale Boards (empty 2+ months):**
- **ExampleCo** (`lever:exampleco`) — may have migrated ATS; reply `mute ExampleCo` or `check ExampleCo`.

_Reply `mute <company>` to remove any newly added startup._
```

---

### Step 5: Handle Interactive Follow-Ups in Discord
When the user replies in the Discord channel (either directly to an individual job card or in the channel):
- **Reply to a job card (or `details #<n>`)**: Summarize the full description, team, key requirements, and likely interview focus areas for that posting (or mute its company if the user replies *"mute"*).
- **`discover companies` / `refresh watchlist`**: Run Step 4 on demand (add `--focus both` if they ask for ML infra too).
- **`add <company>`**: Discover its public ATS slug (Ashby/Greenhouse/Lever/SmartRecruiters/Workable) — or pass its website to `discover_companies.py --seed-url <url> --auto-add` — and add it:
  ```bash
  python3 <skill_dir>/scripts/fetch_jobs.py --add-company "<Name>" --ats <ats> --slug <slug> --category <category>
  ```
- **`mute <company>`**: Disable it in `companies.json` (the monthly discovery script respects muted entries and will never re-add them):
  ```bash
  python3 <skill_dir>/scripts/fetch_jobs.py --mute-company "<Name>"
  ```
- **`run now` / `check jobs`**: Execute Step 1–3 on demand.
- **`stats` / `watchlist`**: Report count of enabled companies by category in `companies.json` and total seen jobs in `seen_jobs.db`.

---

## Guardrails
- **Never fabricate job listings or URLs:** Only post jobs returned by `scripts/fetch_jobs.py` in the current run.
- **Never post duplicate listings:** Always rely on the SQLite `seen_jobs.db` store (do not use `--dry-run` on scheduled runs).
- **Never recommend Zoox** (current employer) unless the user explicitly asks.
- **Post one message per role (no header):** Send only 1 individual message per job (up to 5/day) with no intro/summary message so each card can be reacted to, threaded, or replied to cleanly.
- **No API keys or scraping workarounds:** Only query public keyless JSON APIs; never scrape LinkedIn or Indeed directly from the Beelink IP.
