#!/usr/bin/env python3
"""Monthly Self-Updating Company Discovery for Job Scout (Python 3 stdlib only).

Discovers newly hiring robotics, autonomy, computer vision, and ML/AI startups from
keyless public sources:
  1. Y Combinator OSS JSON API (yc-oss.github.io — robotics + hiring AI/ML/hard-tech startups)
  2. Hacker News "Who's Hiring" monthly threads (hn.algolia.com — last 2 months)
  3. TechCrunch Robotics RSS feed (techcrunch.com/category/robotics/feed/)
  4. Optional seed URLs passed via CLI (--seed-url / --seed-file)

Resolves each startup's public keyless ATS endpoint (Ashby, Greenhouse, Lever,
SmartRecruiters, Workable), validates live open SWE/ML/Robotics/Infra roles in target
locations (Seattle, Bay Area, Chicago, US Remote) + domain authenticity to prevent
slug collisions, optionally checks existing watchlist health, and can automatically
append verified companies into companies.json.
"""

import argparse
import concurrent.futures
import datetime as dt
import html
import json
import re
import sqlite3
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

import fetch_jobs as fj  # Reuse ATS fetchers, location/role filters, and SQLite helpers

DEFAULT_COMPANIES = SKILL_DIR / "companies.json"
DEFAULT_DB = Path.home() / ".hermes" / "state" / "job-scout" / "seen_jobs.db"

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
}

ATS_LINK_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("ashby", re.compile(r"https?://(?:jobs|app)\.ashbyhq\.com/([a-zA-Z0-9._-]+)", re.I)),
    ("greenhouse", re.compile(r"https?://(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([a-zA-Z0-9._-]+)", re.I)),
    ("lever", re.compile(r"https?://jobs\.(?:eu\.)?lever\.co/([a-zA-Z0-9._-]+)", re.I)),
    ("smartrecruiters", re.compile(r"https?://careers\.smartrecruiters\.com/([a-zA-Z0-9._-]+)", re.I)),
    ("workable", re.compile(r"https?://apply\.workable\.com/([a-zA-Z0-9._-]+)", re.I)),
]

INVALID_SLUGS = {
    "embed", "jobs", "v1", "v0", "api", "posting-api", "login", "signup",
    "careers", "apply", "job_board", "job-board", "widget", "accounts", "static",
}

ROBOTICS_DOMAIN_RE = re.compile(
    r"\b("
    r"robotics|robot|robotic|humanoid|manipulation|physical ai|embodied ai|vla|robot learning|autonomy|"
    r"robotics deployment|forward deployed|field robotics|fleet deployment|"
    r"autonomous (?:vehicle|robot|drone|system|driving|navigation|flight|aviation|vessel|machine|truck|mobile|fleet|aircraft|maritime|ground|excavat|farm|tractor)|"
    r"drone|uav|unmanned|lidar|radar|sensor fusion|slam|localization|hd map|fleet mapping|"
    r"perception|point cloud|ros|ros2|sim-to-real|isaac|gr00t|mujoco|gazebo|actuator|"
    r"mechatronics|computer vision|3d vision|spatial intelligence|world model|"
    r"self-driving|teleoperation|warehouse automation|surgical robot|"
    r"drone delivery|defense autonomy|maritime autonomy|spacecraft|gnc"
    r")\b",
    re.IGNORECASE,
)

ML_INFRA_DOMAIN_RE = re.compile(
    r"\b("
    r"machine learning|deep learning|pytorch|cuda|gpu cluster|inference|foundation model|"
    r"llm|multimodal|ml infrastructure|mlops|distributed training|reinforcement learning|"
    r"ai infrastructure|vector database|model serving|kernel|compiler|synthetic data|"
    r"computer vision|ai research|evaluation"
    r")\b",
    re.IGNORECASE,
)

IGNORE_DOMAINS = {
    "techcrunch.com", "twitter.com", "x.com", "linkedin.com", "facebook.com",
    "youtube.com", "youtu.be", "instagram.com", "github.com", "medium.com",
    "substack.com", "news.ycombinator.com", "ycombinator.com", "crunchbase.com",
    "bloomberg.com", "reuters.com", "wsj.com", "nytimes.com", "theverge.com",
    "wired.com", "arxiv.org", "wikipedia.org", "apple.com", "google.com",
    "amazon.com", "microsoft.com", "meta.com", "nvidia.com", "tesla.com",
    "wordpress.org", "w3.org", "gravatar.com", "t.co", "bit.ly",
}

URL_RE = re.compile(r"https?://[a-zA-Z0-9._~:/?#\[\]@!$&'()*+,;=%-]+")


def normalize_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def fetch_html(url: str, timeout: int = 8) -> Tuple[str, str]:
    req = urllib.request.Request(url, headers=BROWSER_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "pdf" in ctype or "image" in ctype or "octet-stream" in ctype:
                return resp.geturl(), ""
            raw = resp.read(250_000)
            return resp.geturl(), raw.decode("utf-8", errors="replace")
    except Exception:
        return "", ""


def extract_ats_links(blob: str) -> List[Tuple[str, str]]:
    found: List[Tuple[str, str]] = []
    seen: Set[Tuple[str, str]] = set()
    for ats, pat in ATS_LINK_PATTERNS:
        for m in pat.finditer(blob or ""):
            slug = m.group(1).strip("/.,);:\"'")
            if not slug or slug.lower() in INVALID_SLUGS or len(slug) < 2:
                continue
            key = (ats, slug.lower())
            if key not in seen:
                seen.add(key)
                found.append((ats, slug))
    return found


def domain_of(url: str) -> str:
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def init_discovery_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_checked (
            key TEXT PRIMARY KEY,
            name TEXT,
            status TEXT,
            ats TEXT,
            slug TEXT,
            checked_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS board_health (
            key TEXT PRIMARY KEY,
            company TEXT,
            consecutive_empty INTEGER NOT NULL DEFAULT 0,
            last_job_count INTEGER NOT NULL DEFAULT 0,
            last_checked_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def recently_checked_keys(conn: sqlite3.Connection, recheck_days: int) -> Set[str]:
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=recheck_days)).isoformat()
    rows = conn.execute(
        "SELECT key FROM discovery_checked WHERE checked_at >= ?", (cutoff,)
    ).fetchall()
    return {r[0] for r in rows}


def record_checked(
    conn: sqlite3.Connection,
    key: str,
    name: str,
    status: str,
    ats: str = "",
    slug: str = "",
) -> None:
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO discovery_checked (key, name, status, ats, slug, checked_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            status=excluded.status, ats=excluded.ats, slug=excluded.slug, checked_at=excluded.checked_at
        """,
        (key, name, status, ats, slug, now),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Keyless Candidate Collectors
# ---------------------------------------------------------------------------

def parse_yc_batch_year(batch: str) -> int:
    m = re.search(r"(20\d{2})", batch or "")
    if m:
        return int(m.group(1))
    m2 = re.search(r"[WSFX](\d{2})\b", batch or "", re.I)
    if m2:
        return 2000 + int(m2.group(1))
    return 0


def collect_yc_candidates(focus: str = "robotics") -> List[Dict[str, Any]]:
    """Collect actively hiring robotics (and optionally ML/CV/infra) YC startups."""
    candidates: Dict[str, Dict[str, Any]] = {}

    def ingest(items: List[Dict[str, Any]], source_label: str, require_domain_match: bool) -> None:
        for c in items:
            if not isinstance(c, dict):
                continue
            if c.get("status") not in (None, "Active"):
                continue
            if not c.get("isHiring"):
                continue
            name = (c.get("name") or "").strip()
            website = (c.get("website") or "").strip()
            if not name or not website:
                continue
            tags = [str(t).lower() for t in (c.get("tags") or [])]
            blob = f"{name} {c.get('one_liner', '')} {c.get('long_description', '')} {' '.join(tags)}"
            loc = c.get("all_locations") or ""

            is_tagged_robotics = any(
                t in ("robotics", "drones", "autonomous vehicles", "aerospace", "defense")
                for t in tags
            )
            is_robotics = bool(is_tagged_robotics or ROBOTICS_DOMAIN_RE.search(blob))
            is_ml = bool(
                any(t in ("computer vision", "machine learning", "artificial intelligence", "ai", "developer tools", "infrastructure") for t in tags)
                and ML_INFRA_DOMAIN_RE.search(blob)
            )

            if require_domain_match:
                if focus == "robotics" and not is_robotics:
                    continue
                if focus == "both" and not (is_robotics or is_ml):
                    continue

            # Prefer US / target hub / remote / unspecified locations
            if loc and not fj.TARGET_LOC_RE.search(loc) and not re.search(r"\b(us|usa|united states|ca|wa|il)\b", loc, re.I):
                continue

            dom = domain_of(website)
            if not dom or dom in IGNORE_DOMAINS:
                continue

            cat = "robotics" if is_robotics else "ml-infra"
            if re.search(r"\b(drone|uav|autonomous vehicle|defense|maritime|space|lidar)\b", blob, re.I):
                cat = "autonomy"
            elif not is_robotics and re.search(r"\b(computer vision|3d vision|video|multimodal|spatial)\b", blob, re.I):
                cat = "cv-spatial"

            batch = c.get("batch") or ""
            batch_yr = parse_yc_batch_year(batch)
            key = normalize_name(name)
            if key not in candidates:
                candidates[key] = {
                    "name": name,
                    "website": website,
                    "domain": dom,
                    "category": cat,
                    "summary": (c.get("one_liner") or "")[:160],
                    "batch": batch,
                    "batch_year": batch_yr,
                    "discovered_via": source_label,
                    "direct_ats": [],
                    "priority": (4 if is_tagged_robotics else (2 if is_robotics else 1))
                    + (1 if fj.TARGET_LOC_RE.search(loc) else 0),
                }

    # 1. Dedicated YC robotics tag feed (compact & high signal)
    rob = fj.fetch_json("https://yc-oss.github.io/api/tags/robotics.json", timeout=15)
    if isinstance(rob, list):
        ingest(rob, "yc-oss:robotics", require_domain_match=False)

    # 2. Broader YC hiring feed filtered to robotics/autonomy (+ ML infra if focus == "both")
    hiring = fj.fetch_json("https://yc-oss.github.io/api/companies/hiring.json", timeout=20)
    if isinstance(hiring, list):
        ingest(hiring, "yc-oss:hiring", require_domain_match=True)

    result = list(candidates.values())
    # Prioritize tagged robotics + target locations + newest YC batches first
    result.sort(key=lambda x: (-x["priority"], -x.get("batch_year", 0), x["name"]))
    return result


def collect_hn_candidates(focus: str = "robotics") -> List[Dict[str, Any]]:
    """Scan the latest 2 monthly 'Ask HN: Who is hiring?' threads for robotics/ML startups."""
    search = fj.fetch_json(
        "https://hn.algolia.com/api/v1/search_by_date?query=%22Ask+HN:+Who+is+hiring%22&tags=story,author_whoishiring&hitsPerPage=2",
        timeout=12,
    )
    if not isinstance(search, dict) or not search.get("hits"):
        return []

    candidates: Dict[str, Dict[str, Any]] = {}
    for story in search["hits"]:
        sid = story.get("objectID")
        if not sid:
            continue
        comments = fj.fetch_json(
            f"https://hn.algolia.com/api/v1/search_by_date?tags=comment,story_{sid}&hitsPerPage=250",
            timeout=15,
        )
        if not isinstance(comments, dict) or not isinstance(comments.get("hits"), list):
            continue
        for c in comments["hits"]:
            if str(c.get("parent_id")) != str(sid):
                continue
            raw_html = c.get("comment_text") or ""
            text = fj.strip_html(raw_html, 2000)
            if not text:
                continue
            is_robotics = bool(ROBOTICS_DOMAIN_RE.search(text))
            is_ml = bool(ML_INFRA_DOMAIN_RE.search(text))
            if focus == "robotics" and not is_robotics:
                continue
            if focus == "both" and not (is_robotics or is_ml):
                continue
            if not fj.TARGET_LOC_RE.search(text[:350]):
                continue

            # Extract company name from standard HN header: "Company Name | Role | Location | ..."
            first_seg = text.split("|")[0].strip()
            # Clean URLs or parentheticals out of name
            company_name = re.sub(r"\(https?://[^)]+\)", "", first_seg)
            company_name = re.sub(r"https?://\S+", "", company_name).strip(" -–—•:*")[:55]
            if not company_name or len(company_name) < 2:
                continue

            direct_ats = extract_ats_links(html.unescape(raw_html))
            urls = [u.rstrip(".,);:\"'") for u in URL_RE.findall(html.unescape(raw_html))]
            website = ""
            for u in urls:
                dom = domain_of(u)
                if dom and dom not in IGNORE_DOMAINS and not any(
                    x in dom for x in ("ashbyhq.com", "greenhouse.io", "lever.co", "workable.com", "smartrecruiters.com")
                ):
                    website = f"https://{dom}"
                    break

            if not direct_ats and not website:
                continue

            cat = "robotics" if is_robotics else "ml-infra"
            if re.search(r"\b(drone|uav|autonomous vehicle|defense|maritime|lidar)\b", text, re.I):
                cat = "autonomy"

            key = normalize_name(company_name)
            if key not in candidates:
                candidates[key] = {
                    "name": company_name,
                    "website": website,
                    "domain": domain_of(website) if website else "",
                    "category": cat,
                    "summary": text[:160],
                    "batch": "",
                    "discovered_via": "hn-whos-hiring",
                    "direct_ats": direct_ats,
                    "priority": 3 if direct_ats else 2,
                }
    return list(candidates.values())


def collect_techcrunch_robotics() -> List[Dict[str, Any]]:
    """Parse TechCrunch Robotics RSS feed for newly mentioned robotics startup URLs."""
    _, xml_text = fetch_html("https://techcrunch.com/category/robotics/feed/", timeout=12)
    if not xml_text:
        return []
    candidates: Dict[str, Dict[str, Any]] = {}
    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return []

    ns = {"content": "http://purl.org/rss/1.0/modules/content/"}
    for item in root.findall(".//item")[:25]:
        title = (item.findtext("title") or "").strip()
        desc = (item.findtext("description") or "") + " " + (item.findtext("content:encoded", namespaces=ns) or "")
        for u in URL_RE.findall(html.unescape(desc)):
            u = u.rstrip(".,);:\"'<>")
            dom = domain_of(u)
            if not dom or dom in IGNORE_DOMAINS or dom.endswith(".gov") or dom.endswith(".edu"):
                continue
            if any(bad in dom for bad in ("techcrunch", "wp.com", "gravatar", "doubleclick", "google", "yahoo", "aol")):
                continue
            # Use domain stem as provisional name; refined from ATS board metadata if verified
            stem = dom.split(".")[0].replace("-", " ").title()
            key = normalize_name(stem)
            if key and key not in candidates:
                candidates[key] = {
                    "name": stem,
                    "website": f"https://{dom}",
                    "domain": dom,
                    "category": "robotics",
                    "summary": title[:160],
                    "batch": "",
                    "discovered_via": "techcrunch-robotics",
                    "direct_ats": [],
                    "priority": 2,
                }
    return list(candidates.values())


# ---------------------------------------------------------------------------
# ATS Resolution & Strict Validation
# ---------------------------------------------------------------------------

def resolve_and_validate(
    cand: Dict[str, Any],
    existing_keys: Set[Tuple[str, str]],
    existing_names: Set[str],
) -> Dict[str, Any]:
    """Discover ATS slug from career pages and strictly verify open matching roles."""
    name = cand["name"]
    website = cand.get("website") or ""
    domain = cand.get("domain") or ""
    candidates_ats: List[Tuple[str, str, bool]] = []  # (ats, slug, is_direct_link)

    for ats, slug in cand.get("direct_ats") or []:
        candidates_ats.append((ats, slug, True))

    # Crawl /careers, /jobs, and homepage to find authentic ATS links
    if website and not candidates_ats:
        base = website.rstrip("/")
        pages = [f"{base}/careers", f"{base}/jobs", base]
        for page_url in pages:
            final_url, body = fetch_html(page_url, timeout=7)
            if not final_url and not body:
                continue
            links = extract_ats_links(f"{final_url}\n{body}")
            if links:
                for ats, slug in links:
                    candidates_ats.append((ats, slug, True))
                break

    # Fallback for JS/React SPA career pages that don't embed static ATS links in raw HTML:
    # Probe likely slugs derived from company name/domain, enforcing a strict identity check below.
    if not candidates_ats:
        stem = domain.split(".")[0] if domain else ""
        slug_name = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        slug_compact = re.sub(r"[^a-z0-9]+", "", name.lower())
        for guess in dict.fromkeys(s for s in [stem, slug_name, slug_compact] if s and len(s) >= 4):
            candidates_ats.append(("ashby", guess, False))
            candidates_ats.append(("greenhouse", guess, False))

    # Deduplicate candidate ATS pairs
    seen_pairs: Set[Tuple[str, str]] = set()
    unique_ats: List[Tuple[str, str, bool]] = []
    for ats, slug, is_direct in candidates_ats:
        k = (ats, slug.lower())
        if k in seen_pairs or k in existing_keys:
            continue
        seen_pairs.add(k)
        unique_ats.append((ats, slug, is_direct))

    if not unique_ats:
        return {"status": "no_ats_found", "candidate": cand}

    name_tokens = [t for t in re.findall(r"[a-z0-9]+", name.lower()) if len(t) >= 3 and t not in ("inc", "llc", "labs", "corp")]

    for ats, slug, is_direct in unique_ats:
        fetcher = fj.ATS_FETCHERS.get(ats)
        if not fetcher:
            continue
        jobs = fetcher({"name": name, "ats": ats, "slug": slug, "category": cand["category"]})
        if not jobs:
            continue

        # Refine company name from Greenhouse board metadata if provisional (e.g. from RSS)
        verified_name = name
        board_name = ""
        if ats == "greenhouse":
            meta = fj.fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{urllib.parse.quote(slug)}", timeout=6)
            if isinstance(meta, dict) and meta.get("name"):
                board_name = str(meta["name"]).strip()
                if cand["discovered_via"] == "techcrunch-robotics":
                    verified_name = board_name
                    if normalize_name(verified_name) in existing_names:
                        return {"status": "already_exists", "candidate": cand}

        # Strict identity check for guessed slugs (prevents unrelated company collisions)
        if not is_direct:
            sample_blob = (
                f"{board_name} "
                + " ".join(f"{j.get('title', '')} {j.get('description', '')[:400]}" for j in jobs[:5])
            ).lower()
            dom_hit = bool(domain and domain in sample_blob)
            name_hit = bool(name.lower() in sample_blob) or (
                len(name_tokens) >= 2 and all(t in sample_blob for t in name_tokens[:2])
            )
            if not (dom_hit or name_hit):
                continue

        # Check matching roles in target locations
        matching = [j for j in jobs if fj.passes_location(j) and fj.passes_role(j)]
        if not matching:
            continue

        # Anti-collision authenticity check: verify actual board content matches robotics/ML domain
        board_text = " ".join(
            f"{j.get('title', '')} {j.get('department', '')} {j.get('description', '')[:350]}"
            for j in matching[:8]
        )
        has_robotics = bool(ROBOTICS_DOMAIN_RE.search(board_text))
        has_ml = bool(ML_INFRA_DOMAIN_RE.search(board_text))
        if not (has_robotics or has_ml):
            continue

        # Score best matching role on this board
        best_score = max(fj.heuristic_score(j) for j in matching)
        if best_score < 50:
            continue

        # Refine category based on real board content
        category = cand["category"]
        if has_robotics and category not in ("robotics", "autonomy"):
            category = "robotics"

        return {
            "status": "verified",
            "entry": {
                "name": verified_name,
                "category": category,
                "ats": ats,
                "slug": slug,
                "tags": sorted(set([category, cand["discovered_via"].split(":")[0]])),
                "enabled": True,
                "discovered_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"),
                "discovered_via": cand["discovered_via"],
            },
            "meta": {
                "total_jobs": len(jobs),
                "matching_jobs": len(matching),
                "best_score": best_score,
                "sample_titles": [j["title"] for j in sorted(matching, key=lambda x: -fj.heuristic_score(x))[:3]],
                "summary": cand.get("summary", ""),
                "website": website,
                "batch": cand.get("batch", ""),
            },
        }

    return {"status": "no_matching_roles", "candidate": cand}


# ---------------------------------------------------------------------------
# Watchlist Health Check
# ---------------------------------------------------------------------------

def check_watchlist_health(
    companies: List[Dict[str, Any]], conn: sqlite3.Connection, workers: int = 20
) -> List[Dict[str, Any]]:
    """Check existing enabled companies for stale/dead boards (2+ consecutive empty checks)."""
    enabled = [c for c in companies if c.get("enabled", True)]
    stale: List[Dict[str, Any]] = []
    now = dt.datetime.now(dt.timezone.utc).isoformat()

    def probe_one(c: Dict[str, Any]) -> Tuple[Dict[str, Any], int]:
        fn = fj.ATS_FETCHERS.get(c["ats"])
        if not fn:
            return c, 0
        jobs = fn(c)
        return c, len(jobs)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for c, count in pool.map(probe_one, enabled):
            key = f"{c['ats']}:{c['slug'].lower()}"
            row = conn.execute(
                "SELECT consecutive_empty FROM board_health WHERE key = ?", (key,)
            ).fetchone()
            prev_empty = row[0] if row else 0
            new_empty = 0 if count > 0 else prev_empty + 1
            conn.execute(
                """
                INSERT INTO board_health (key, company, consecutive_empty, last_job_count, last_checked_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    consecutive_empty=excluded.consecutive_empty,
                    last_job_count=excluded.last_job_count,
                    last_checked_at=excluded.last_checked_at
                """,
                (key, c["name"], new_empty, count, now),
            )
            if new_empty >= 2:
                stale.append({
                    "name": c["name"],
                    "ats": c["ats"],
                    "slug": c["slug"],
                    "consecutive_empty": new_empty,
                })
    conn.commit()
    return stale


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    p = argparse.ArgumentParser(description="Monthly Self-Updating Robotics & ML Startup Discovery")
    p.add_argument("--companies", type=Path, default=DEFAULT_COMPANIES, help="Path to companies.json")
    p.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite state DB path")
    p.add_argument("--focus", choices=["robotics", "both"], default="robotics", help="Discover robotics/autonomy startups only (default) or both robotics + ML infra")
    p.add_argument("--sources", type=str, default="yc,hn,tc", help="Comma-separated discovery sources (yc,hn,tc)")
    p.add_argument("--seed-url", action="append", default=[], help="Extra startup URL(s) to probe (repeatable)")
    p.add_argument("--max-candidates", type=int, default=80, help="Max candidate startups to crawl per run")
    p.add_argument("--max-add", type=int, default=15, help="Max newly verified startups to add per monthly run")
    p.add_argument("--recheck-days", type=int, default=60, help="Skip re-crawling previously failed domains checked within N days")
    p.add_argument("--workers", type=int, default=16, help="Concurrent HTTP workers")
    p.add_argument("--auto-add", action="store_true", help="Automatically append verified new startups to companies.json")
    p.add_argument("--check-health", action="store_true", help="Also audit existing companies.json boards for dead/migrated slugs")
    p.add_argument("--out", type=Path, default=None, help="Write JSON report to file instead of stdout")
    args = p.parse_args()

    cfg = json.loads(args.companies.read_text())
    existing_companies = cfg.get("companies", [])
    excluded = {normalize_name(x) for x in cfg.get("excluded_companies", ["Zoox"])}
    existing_keys: Set[Tuple[str, str]] = {
        (c["ats"], c["slug"].lower()) for c in existing_companies
    }
    existing_names: Set[str] = {normalize_name(c["name"]) for c in existing_companies} | excluded

    conn = fj.init_db(args.db)
    init_discovery_tables(conn)
    skip_keys = recently_checked_keys(conn, args.recheck_days)

    sources = {s.strip().lower() for s in args.sources.split(",") if s.strip()}
    raw_candidates: List[Dict[str, Any]] = []

    if "yc" in sources:
        raw_candidates.extend(collect_yc_candidates(focus=args.focus))
    if "hn" in sources:
        raw_candidates.extend(collect_hn_candidates(focus=args.focus))
    if "tc" in sources:
        raw_candidates.extend(collect_techcrunch_robotics())
    for u in args.seed_url:
        dom = domain_of(u)
        if dom:
            raw_candidates.append({
                "name": dom.split(".")[0].replace("-", " ").title(),
                "website": u if u.startswith("http") else f"https://{u}",
                "domain": dom,
                "category": "robotics",
                "summary": "Seed URL",
                "batch": "",
                "discovered_via": "seed-url",
                "direct_ats": extract_ats_links(u),
                "priority": 5,
            })

    # Deduplicate & drop companies already in companies.json, excluded, or recently checked
    to_check: List[Dict[str, Any]] = []
    seen_cands: Set[str] = set()
    for c in sorted(raw_candidates, key=lambda x: (-x.get("priority", 0), -x.get("batch_year", 0), x["name"])):
        nkey = normalize_name(c["name"])
        dkey = c.get("domain") or nkey
        if not nkey or nkey in existing_names or nkey in seen_cands:
            continue
        if dkey in skip_keys and c.get("discovered_via") != "seed-url":
            continue
        seen_cands.add(nkey)
        to_check.append(c)
        if len(to_check) >= args.max_candidates:
            break

    verified: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [
            pool.submit(resolve_and_validate, c, existing_keys, existing_names)
            for c in to_check
        ]
        for fut in concurrent.futures.as_completed(futs):
            res = fut.result()
            status = res["status"]
            if status == "verified":
                entry = res["entry"]
                k = (entry["ats"], entry["slug"].lower())
                if k not in existing_keys and normalize_name(entry["name"]) not in existing_names:
                    existing_keys.add(k)
                    existing_names.add(normalize_name(entry["name"]))
                    verified.append(res)
                    record_checked(conn, res["meta"].get("website") or entry["slug"], entry["name"], "verified", entry["ats"], entry["slug"])
            else:
                c = res["candidate"]
                record_checked(conn, c.get("domain") or normalize_name(c["name"]), c["name"], status)

    # Rank newly verified startups by best job fit + robotics focus + matching job count
    verified.sort(
        key=lambda r: (
            -(1 if r["entry"]["category"] in ("robotics", "autonomy") else 0),
            -r["meta"]["best_score"],
            -r["meta"]["matching_jobs"],
            r["entry"]["name"],
        )
    )
    selected = verified[: args.max_add]

    added_entries: List[Dict[str, Any]] = []
    if args.auto_add and selected:
        for r in selected:
            existing_companies.append(r["entry"])
            added_entries.append(r["entry"])
        cfg["companies"] = existing_companies
        cfg["updated"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        args.companies.write_text(json.dumps(cfg, indent=2) + "\n")

    stale_boards: List[Dict[str, Any]] = []
    if args.check_health:
        stale_boards = check_watchlist_health(existing_companies, conn, workers=args.workers)

    conn.close()

    report = {
        "run_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "stats": {
            "focus": args.focus,
            "sources": sorted(sources),
            "raw_candidates_found": len(raw_candidates),
            "candidates_probed": len(to_check),
            "newly_verified": len(verified),
            "selected": len(selected),
            "auto_added": len(added_entries),
            "total_watchlist_size": len(existing_companies),
            "stale_boards_flagged": len(stale_boards),
        },
        "new_companies": [
            {
                **r["entry"],
                **r["meta"],
            }
            for r in selected
        ],
        "stale_boards": stale_boards,
    }

    out_text = json.dumps(report, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(out_text)
    else:
        print(out_text)


if __name__ == "__main__":
    main()
