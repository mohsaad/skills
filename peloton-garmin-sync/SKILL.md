---
name: peloton-garmin-sync
description: Background Beelink cron pipeline that pulls completed Peloton cycling telemetry (power, cadence, speed, distance), merges 1-second heart rate from the overlapping Garmin watch activity, builds a Garmin-spoofed indoor cycling FIT file, uploads it to Garmin Connect (auto-forwarding to TrainingPeaks), and posts a summary to Discord at $0 LLM cost.
version: 1.0.0
metadata:
  hermes:
    category: fitness
    tags: [peloton, garmin, trainingpeaks, cycling, fit, heart-rate, power, cadence, discord, cron]
    requires_tools: [bash]
    config:
      discord_target_env: "PELOTON_SYNC_DISCORD_TARGET"
      state_dir: "~/.hermes/state/peloton-garmin-sync"
      lookback_hours: 48
      max_wait_hours: 12
      delete_garmin_stub: false
---

# Peloton → Garmin (1s Watch HR Merge) → TrainingPeaks Sync (Beelink Host Cron)

Automatically merges **Peloton indoor cycling telemetry** (1-second power, cadence, speed, distance, calories, total work) with **1-second heart rate** from your overlapping **Garmin watch activity**, writes a Garmin-device-attributed `.fit` file, and uploads it to **Garmin Connect** so Garmin computes Training Load/Effect and forwards the complete ride to **TrainingPeaks** via Garmin Connect ↔ TrainingPeaks AutoSync.

Runs directly on the Beelink host via `hermes cron create --no-agent --script` with **$0 LLM cost** and posts a concise Discord summary only when a ride is synced (or if tokens need re-auth).

---

## Architecture on Beelink (`--no-agent --script`)

- **Polling (`scripts/sync_dispatch.py`):** Runs every 15–30 minutes on the Beelink host (outside Docker) using a dedicated Python virtualenv (`~/.hermes/state/peloton-garmin-sync/venv`).
- **Peloton Telemetry (`scripts/peloton_client.py`):** Uses persisted Peloton Auth0 OAuth2 tokens (`peloton_tokens.json`, auto-refreshed headlessly) to fetch completed **cycling** workouts and `/performance_graph?every_n=1`.
- **Garmin Watch HR Matching (`scripts/garmin_client.py`):** Uses persisted `garth` OAuth tokens (`garmin_tokens/`) to find the overlapping Garmin watch activity with HR (skipping any activity that already has power), extracts 1-second HR from `get_activity_details()` (with automatic fallback to decoding the original `.fit` zip via `garmin-fit-sdk`), uploads the merged `.fit`, renames it to the Peloton class title, and optionally deletes the HR-only watch stub.
- **Graceful Watch-Sync Wait:** If a Peloton ride just finished and your Garmin watch hasn't synced to Garmin Connect yet, the workout is stored as `waiting_for_garmin_hr` in SQLite and retried automatically on subsequent cron ticks for up to **12 hours** (`--max-wait-hours`).
- **FIT Device Attribution (`scripts/fit_builder.py`):** Writes `FileId` + `DeviceInfo` with `Manufacturer.GARMIN` (default product ID `3843` / Edge 1040), `Sport.CYCLING` / `SubSport.INDOOR_CYCLING`, 1-second `Record` messages (power, cadence, HR, speed, distance), `Lap`, `Session` (including Coggan Normalized Power and total work in Joules), and `Activity` messages.
- **Deduplication & Locking:** Uses `fcntl.flock` (`sync.lock`) and SQLite (`~/.hermes/state/peloton-garmin-sync/synced.db`) so no ride is ever uploaded twice.

---

## One-Time Setup on Beelink

### 1. Create the Dedicated Venv & Install Dependencies
```bash
mkdir -p ~/.hermes/state/peloton-garmin-sync
python3 -m venv ~/.hermes/state/peloton-garmin-sync/venv
~/.hermes/state/peloton-garmin-sync/venv/bin/pip install --upgrade pip
~/.hermes/state/peloton-garmin-sync/venv/bin/pip install -r ~/.hermes/skills/peloton-garmin-sync/requirements.txt
```

### 2. Configure `~/.hermes/.env`
Add the Discord target channel and optional behavior flags to `~/.hermes/.env`:

```dotenv
# Required: Discord channel target for sync notifications (same format as JOB_SCOUT_DISCORD_TARGET)
PELOTON_SYNC_DISCORD_TARGET=discord:<channel_id>

# Optional: Set to true to delete the HR-only Garmin watch stub AFTER the merged FIT uploads
# Note: Deleting from Garmin does NOT delete an activity already pushed to TrainingPeaks.
PELOTON_DELETE_GARMIN_STUB=false

# Optional: Override spoofed Garmin device product ID (default 3843 = Edge 1040)
# PELOTON_FIT_PRODUCT_ID=3843
```

### 3. Bootstrap Peloton & Garmin OAuth Tokens (One-Time Interactive CLI)
```bash
~/.hermes/state/peloton-garmin-sync/venv/bin/python \
  ~/.hermes/skills/peloton-garmin-sync/scripts/auth_setup.py --all
```

- Tokens are saved with `0600` permissions in:
  - `~/.hermes/state/peloton-garmin-sync/peloton_tokens.json`
  - `~/.hermes/state/peloton-garmin-sync/garmin_tokens/`
- **If Garmin SSO hits a Cloudflare challenge:** Sign into Garmin SSO in a browser, grab `serviceTicketId` (`ST-...`) from the `mobile/api/login` network response, and run:
  ```bash
  ~/.hermes/state/peloton-garmin-sync/venv/bin/python \
    ~/.hermes/skills/peloton-garmin-sync/scripts/auth_setup.py --garmin --garmin-ticket "ST-..."
  ```
- **If Peloton Auth0 requires browser login:** Grab the Bearer token (and optional refresh token) from browser DevTools on `members.onepeloton.com` and run:
  ```bash
  ~/.hermes/state/peloton-garmin-sync/venv/bin/python \
    ~/.hermes/skills/peloton-garmin-sync/scripts/auth_setup.py --peloton --peloton-token "<jwt>" --peloton-refresh "<refresh>"
  ```
- **Verify both tokens anytime:**
  ```bash
  ~/.hermes/state/peloton-garmin-sync/venv/bin/python \
    ~/.hermes/skills/peloton-garmin-sync/scripts/auth_setup.py --check
  ```

### 4. Dry-Run Test Before Enabling Cron
```bash
~/.hermes/state/peloton-garmin-sync/venv/bin/python \
  ~/.hermes/skills/peloton-garmin-sync/scripts/sync_dispatch.py --dry-run --verbose
```
Inspect the generated `.fit` files in `~/.hermes/state/peloton-garmin-sync/fits/` and the previewed Discord card on stderr.

### 5. Register the Beelink Host Cron Wrapper
Create a tiny executable host wrapper `~/.hermes/scripts/peloton_garmin_sync.sh` (so it always runs with the venv Python):

```bash
cat <<'EOF' > ~/.hermes/scripts/peloton_garmin_sync.sh
#!/usr/bin/env bash
set -euo pipefail
exec "$HOME/.hermes/state/peloton-garmin-sync/venv/bin/python" \
  "$HOME/.hermes/skills/peloton-garmin-sync/scripts/sync_dispatch.py"
EOF
chmod +x ~/.hermes/scripts/peloton_garmin_sync.sh
```

Schedule it every 15 minutes via Hermes host cron (`--no-agent --script`):
```bash
hermes cron create \
  --name peloton-garmin-sync \
  --schedule "*/15 * * * *" \
  --no-agent \
  --script ~/.hermes/scripts/peloton_garmin_sync.sh
```

---

## Garmin ↔ TrainingPeaks Notes
- Ensure **Garmin Connect ↔ TrainingPeaks AutoSync** is enabled in TrainingPeaks (`Settings → Apps & Devices → Garmin Connect → Completed Workouts`).
- **Important duplicate caveat with watch activities:** When your Garmin watch syncs an HR-only activity to Garmin Connect, Garmin immediately forwards that watch activity to TrainingPeaks before the 15-minute cron merges power/cadence from Peloton. Deleting the watch stub from Garmin Connect (`PELOTON_DELETE_GARMIN_STUB=true`) cleans up Garmin Connect, but TrainingPeaks does **not** automatically delete previously synced activities—you'll see both in TP (the HR-only stub and the full power+cadence+HR Peloton ride) unless you discard the stub in TP or pause auto-sync on the watch until after upload.

---

## Discord Notification Format
When a cycling workout is merged and uploaded, `sync_dispatch.py` posts a single compact card to `$PELOTON_SYNC_DISCORD_TARGET` via `hermes send`:

```markdown
🚴 **Synced Peloton → Garmin → TP**
**30 min Power Zone Endurance Ride — Matt Wilpers** (`30m`)
⚡ **198 W** avg · **212 W** NP · **356 kJ** · 🔁 **86 rpm**
❤️ **154 bpm** avg / **172** max (`99%` 1s HR) · 📏 **10.8 mi**
_Garmin `#9876543210` · HR from watch `#1234567890`_
```

If no new rides qualify, stdout stays empty and nothing is posted to Discord. If Peloton or Garmin tokens expire, a rate-limited alert (max once per 24h) is posted with the exact re-auth command.

---

## Useful Manual Commands
- **Re-sync a specific Peloton workout ID:**
  ```bash
  ~/.hermes/state/peloton-garmin-sync/venv/bin/python \
    ~/.hermes/skills/peloton-garmin-sync/scripts/sync_dispatch.py --force-workout <peloton_workout_id> --verbose
  ```
- **Sync with immediate watch-stub cleanup for a single run:**
  ```bash
  ~/.hermes/state/peloton-garmin-sync/venv/bin/python \
    ~/.hermes/skills/peloton-garmin-sync/scripts/sync_dispatch.py --delete-garmin-stub --verbose
  ```
- **Inspect audit log:**
  ```bash
  tail -n 20 ~/.hermes/state/peloton-garmin-sync/sync_log.jsonl
  ```
