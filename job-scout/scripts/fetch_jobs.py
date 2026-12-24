#!/usr/bin/env python3
"""Keyless Job Scout Fetcher (Python 3 stdlib only — zero pip dependencies).

Polls public keyless ATS JSON endpoints (Ashby, Greenhouse, Lever, SmartRecruiters, Workable)
plus optional keyless discovery feeds (HN Who's Hiring via Algolia, Remotive, RemoteOK, Jobicy,
Himalayas), filters by target locations & engineering/ML/robotics roles, deduplicates against
a local SQLite database, and emits ranked candidate postings as JSON for Hermes to evaluate
and post to Discord.
"""

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
DEFAULT_COMPANIES = SKILL_DIR / "companies.json"
DEFAULT_DB = Path.home() / ".hermes" / "state" / "job-scout" / "seen_jobs.db"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; HermesJobScout/1.0; +https://mohsaad.com)",
    "Accept": "application/json",
}

# Location matching: Seattle metro, SF Bay Area, Chicago metro, US Remote / Remote
TARGET_LOC_RE = re.compile(
    r"("
    r"seattle|bellevue|redmond|kirkland|bothell|tacoma|everett|washington\b|"
    r"san francisco|bay area|palo alto|mountain view|sunnyvale|menlo park|san jose|"
    r"redwood city|san mateo|south san francisco|oakland|berkeley|emeryville|"
    r"foster city|los altos|los gatos|santa clara|fremont|hayward|cupertino|san carlos|"
    r"burlingame|milpitas|campbell|alameda|pleasanton|livermore|\bsf\b|"
    r"chicago|evanston|naperville|oak brook|"
    r"\bremote\b|anywhere in the us|united states\s*\(remote\)|us\s*-\s*remote"
    r")",
    re.IGNORECASE,
)

# Reject non-US remote postings (e.g. "Remote - UK", "Remote - EMEA", "Remote - India")
NON_US_REMOTE_RE = re.compile(
    r"remote[^a-zA-Z]*(uk|united kingdom|europe|emea|apac|india|germany|france|japan|"
    r"australia|brazil|latam|canada|london|berlin|paris|munich|singapore|korea|israel|"
    r"poland|netherlands|spain|italy|sweden|norway|ireland)",
    re.IGNORECASE,
)

# Positive role title patterns (SWE / ML / Physical AI / Robotics / Deployment / Infra / Systems)
POSITIVE_TITLE_RE = re.compile(
    r"("
    r"software|engineer|developer|architect|tech lead|technical lead|"
    r"member of technical staff|\bmts\b|machine learning|\bml\b|\bai\b|"
    r"robotics|roboticist|autonomy|autonomous|perception|mapping|localization|\bslam\b|"
    r"physical ai|embodied|world model|\bvla\b|robot learning|manipulation|teleoperation|"
    r"deployment engineer|forward deployed|\bfde\b|field robotics|fleet deployment|"
    r"robotics deployment|deployment software|bringup|commissioning|solutions architect|"
    r"sensor fusion|calibration|computer vision|vision|point cloud|lidar|3d|"
    r"infrastructure|infra|platform|distributed|systems|backend|back-end|compute|"
    r"inference|training|compiler|kernel|cuda|gpu|mlops|simulation|sim-to-real|"
    r"embedded|firmware|flight software|controls|planning|navigation|gnc|fleet|"
    r"data platform|data infra|evaluation|eval|observability|reliability|\bsre\b|"
    r"research scientist|applied scientist|research engineer|deep learning|reinforcement learning"
    r")",
    re.IGNORECASE,
)

# Hard exclusions that NEVER get overridden (interns, non-eng, PM/design/sales/GTM/ops)
HARD_EXCLUDE_TITLE_RE = re.compile(
    r"("
    r"\bintern\b|\binternship\b|\bco-op\b|new grad|university grad|campus|entry[\s-]level|"
    r"account executive|sales|business development|\bbdr\b|\bsdr\b|solutions consultant|"
    r"customer success|customer support|technical support|recruiter|recruiting|talent|"
    r"people partner|human resources|\bhr\b|marketing|communications|brand|copywriter|"
    r"legal|counsel|attorney|paralegal|compliance|policy|government affairs|"
    r"accounting|accountant|finance|fp&a|payroll|tax|billing|controller|procurement|"
    r"supply chain|buyer|inventory|warehouse associate|operator|cdl|driver|"
    r"technician|machinist|welder|assembler|fabricator|electrician|mechanic|installer|"
    r"workplace|facilities|office manager|executive assistant|receptionist|security guard|"
    r"clinical|nurse|doctor|dermatologist|medical|pharmacist|patient|"
    r"product designer|graphic designer|ux designer|ui designer|industrial designer|"
    r"program manager|project manager|product manager|\btpm\b|chief of staff|operations manager|operations lead|ops planning|"
    r"frontend|front-end|ios engineer|android engineer|mobile engineer|"
    r"it support|helpdesk|desktop support|general application|general interest|"
    r"opportunistic|future opportunities|field service tech|field technician|"
    r"data annotator|annotator|labeler|trainer \(contract\)"
    r")",
    re.IGNORECASE,
)

# Soft exclusions (hardware/manufacturing disciplines unless explicitly a software/ML role)
SOFT_EXCLUDE_TITLE_RE = re.compile(
    r"("
    r"mechanical engineer|electrical engineer|pcb|manufacturing engineer|quality engineer|"
    r"thermal|structural|stress engineer|civil engineer|chemical engineer|"
    r"process engineer|packaging engineer|system safety engineer"
    r")",
    re.IGNORECASE,
)

# Only rescues SOFT_EXCLUDE_TITLE_RE when title is explicitly a software/ML role
SOFTWARE_OVERRIDE_RE = re.compile(
    r"(software engineer|ml engineer|machine learning engineer|robotics software)",
    re.IGNORECASE,
)

# Fast local heuristic weights tailored to Mohammad Saad's profile (mohsaad.com)
HEURISTIC_BOOSTS: List[Tuple[re.Pattern, int]] = [
    (re.compile(r"\b(slam|factor graph|localization|fleet mapping|hd map|mapping)\b", re.I), 18),
    (re.compile(r"\b(perception|sensor fusion|calibration|lidar|point cloud|3d vision)\b", re.I), 18),
    (re.compile(r"\b(physical ai|embodied ai|world model|vla|vision-language-action|robot learning|imitation learning|gr00t|isaac)\b", re.I), 18),
    (re.compile(r"\b(robotics deployment|forward deployed|\bfde\b|deployment engineer|field robotics|fleet deployment|pre-live|commissioning|bringup)\b", re.I), 16),
    (re.compile(r"\b(robotics|autonomy|autonomous|drone|uav|av|manipulation|teleoperation|humanoid)\b", re.I), 14),
    (re.compile(r"\b(computer vision|pytorch|vision model|multimodal|sim-to-real|simulation|omniverse)\b", re.I), 12),
    (re.compile(r"\b(c\+\+|cpp|ros|ros2|kalman|particle filter|odometry|real-time)\b", re.I), 10),
    (re.compile(r"\b(ml infra|ml infrastructure|distributed|kubernetes|k8s|aws|data platform|eval|observability|inference|training infra)\b", re.I), 10),
    (re.compile(r"\b(senior|staff|lead|principal|sr\.|member of technical staff|\bmts\b)\b", re.I), 10),
    (re.compile(r"\b(seattle|bellevue|redmond|remote)\b", re.I), 6),
]

HEURISTIC_PENALTIES: List[Tuple[re.Pattern, int]] = [
    (re.compile(r"\b(junior|associate|level i\b|engineer i\b|early career)\b", re.I), -15),
    (re.compile(r"\b(director|vp\b|vice president|head of|ciso|cto)\b", re.I), -12),
    (re.compile(r"\b(engineering manager|senior manager|\bmanager,)\b", re.I), -8),
    (re.compile(r"\b(clearance|ts/sci|top secret|polygraph)\b", re.I), -12),
]

HTML_TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")

# Compensation & equity extraction (run on FULL job text before truncation, since
# CA/WA pay transparency ranges usually appear at the bottom of job descriptions)
SALARY_RANGE_RE = re.compile(
    r"\$\s*(\d{2,3}(?:,\d{3})+|\d{3}\s*[kK])\s*(?:USD)?\s*(?:[-–—]|to)\s*\$?\s*(\d{2,3}(?:,\d{3})+|\d{3}\s*[kK])",
    re.IGNORECASE,
)
EQUITY_PCT_RE = re.compile(
    r"(\d+(?:\.\d+)?%\s*(?:[-–—]|to)\s*\d+(?:\.\d+)?%\s*(?:equity|ownership)?)",
    re.IGNORECASE,
)
EQUITY_MENTION_RE = re.compile(
    r"\b(equity|rsu|rsus|stock options?|stock grant|ownership stake|founding equity|meaningful equity|significant equity)\b",
    re.IGNORECASE,
)

# Seniority level extraction (tier 1..5)
LEVEL_PATTERNS: List[Tuple[int, str, re.Pattern]] = [
    (5, "Senior Staff / Principal", re.compile(r"\b(senior staff|sr\.?\s*staff|principal|distinguished|fellow|l7\b|ic7\b|\bv\b)", re.I)),
    (4, "Staff / Tech Lead", re.compile(r"(?:(?<!technical\s)\bstaff\b|\btech(?:nical)?\s+lead\b|\blead\b|\bfounding\b|\bl6\b|\bic6\b|\biv\b)", re.I)),
    (3, "Senior / MTS", re.compile(r"\b(senior|sr\.?|member of technical staff|\bmts\b|l5\b|ic5\b|iii\b)\b", re.I)),
    (1, "Junior / Entry", re.compile(r"\b(junior|associate|entry[\s-]level|level\s*i\b|engineer\s*i\b|early career)\b", re.I)),
]


def _parse_usd_token(tok: str) -> Optional[int]:
    s = tok.strip().lower().replace(",", "").replace(" ", "")
    mult = 1000 if s.endswith("k") else 1
    if s.endswith("k"):
        s = s[:-1]
    try:
        val = int(float(s) * mult)
        # Keep plausible annual US SWE base salaries ($90k - $1.2M)
        return val if 90_000 <= val <= 1_200_000 else None
    except Exception:
        return None


def extract_comp_and_equity(full_text: str, structured_comp: str = "") -> Dict[str, Any]:
    """Extract annualized USD base range + equity info from structured comp and full JD text."""
    lo_best, hi_best = None, None
    for source_txt in (structured_comp, full_text):
        if not source_txt:
            continue
        for m in SALARY_RANGE_RE.finditer(source_txt):
            lo = _parse_usd_token(m.group(1))
            hi = _parse_usd_token(m.group(2))
            if lo and hi and hi >= lo:
                # Prefer the highest plausible base range (handles multi-zone Bay/Seattle bands)
                if hi_best is None or hi > hi_best:
                    lo_best, hi_best = lo, hi
        if lo_best is not None:
            break

    eq_pct = EQUITY_PCT_RE.search(full_text or "")
    has_equity = bool(eq_pct or EQUITY_MENTION_RE.search(f"{structured_comp} {full_text}"))
    equity_note = ""
    if eq_pct:
        equity_note = eq_pct.group(1).strip()
    elif re.search(r"\b(significant|meaningful|substantial|generous|founding)\s+equity\b", full_text or "", re.I):
        equity_note = "Significant equity"
    elif re.search(r"\b(rsus?|stock options?|equity)\b", f"{structured_comp} {full_text}", re.I):
        equity_note = "Equity included"

    comp_display = structured_comp.strip()
    if lo_best and hi_best:
        comp_display = f"${lo_best // 1000}k–${hi_best // 1000}k"
        if equity_note:
            comp_display += f" + {equity_note}"
    elif equity_note and equity_note.lower() not in comp_display.lower():
        comp_display = f"{comp_display} ({equity_note})".strip()

    return {
        "base_min_usd": lo_best,
        "base_max_usd": hi_best,
        "base_mid_usd": ((lo_best + hi_best) // 2) if (lo_best and hi_best) else None,
        "has_equity": has_equity,
        "equity_note": equity_note,
        "compensation": comp_display,
    }


def extract_level(title: str) -> Tuple[int, str]:
    for tier, label, pat in LEVEL_PATTERNS:
        if pat.search(title or ""):
            return tier, label
    return 2, "IC / Unspecified"


def strip_html(raw: Optional[str], max_chars: Optional[int] = 1200) -> str:
    if not raw:
        return ""
    text = HTML_TAG_RE.sub(" ", html.unescape(raw))
    text = WS_RE.sub(" ", text).strip()
    if max_chars is not None and len(text) > max_chars:
        return text[:max_chars].rsplit(" ", 1)[0] + "..."
    return text


def fetch_json(url: str, timeout: int = 12) -> Optional[Any]:
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def parse_iso_date(val: Any) -> Optional[dt.datetime]:
    if not val:
        return None
    if isinstance(val, (int, float)):
        # Handle milliseconds vs seconds
        ts = val / 1000.0 if val > 1e11 else float(val)
        try:
            return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc)
        except Exception:
            return None
    if isinstance(val, str):
        s = val.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            parsed = dt.datetime.fromisoformat(s)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.astimezone(dt.timezone.utc)
        except Exception:
            return None
    return None


def make_job_id(source: str, raw_id: str, url: str) -> str:
    base = f"{source}:{raw_id or url}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:20]


def format_ashby_comp(job: Dict[str, Any]) -> str:
    comp = job.get("compensation")
    if not isinstance(comp, dict):
        return ""
    summary = comp.get("compensationTierSummary")
    if summary:
        return str(summary).strip()
    tiers = comp.get("summaryComponents") or []
    parts = []
    for t in tiers:
        if isinstance(t, dict) and t.get("label"):
            lo, hi = t.get("minValue"), t.get("maxValue")
            if lo and hi:
                parts.append(f"{t['label']}: ${int(lo):,}–${int(hi):,}")
    return "; ".join(parts)


# ---------------------------------------------------------------------------
# ATS Fetchers (all public, keyless JSON APIs)
# ---------------------------------------------------------------------------

def fetch_ashby(company: Dict[str, Any]) -> List[Dict[str, Any]]:
    slug = company["slug"]
    data = fetch_json(
        f"https://api.ashbyhq.com/posting-api/job-board/{urllib.parse.quote(slug)}?includeCompensation=true"
    )
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        return []
    out = []
    for j in data["jobs"]:
        loc = j.get("location") or ""
        secondary = [
            s.get("location", "")
            for s in (j.get("secondaryLocations") or [])
            if isinstance(s, dict)
        ]
        loc_parts = [p for p in [loc, *secondary] if p]
        if j.get("isRemote"):
            loc_parts.append("Remote")
        loc_str = " | ".join(dict.fromkeys(loc_parts))
        url = j.get("jobUrl") or j.get("applyUrl") or ""
        full_desc = j.get("descriptionPlain") or strip_html(j.get("descriptionHtml"), None)
        full_desc = WS_RE.sub(" ", full_desc).strip()
        comp_info = extract_comp_and_equity(full_desc, format_ashby_comp(j))
        level_tier, level_label = extract_level(j.get("title") or "")
        posted = parse_iso_date(j.get("publishedAt"))
        out.append({
            "id": make_job_id(f"ashby:{slug}", str(j.get("id", "")), url),
            "source": f"ashby:{slug}",
            "company": company["name"],
            "category": company.get("category", "startup"),
            "title": (j.get("title") or "").strip(),
            "location": loc_str,
            "department": (j.get("department") or j.get("team") or "").strip(),
            "level_tier": level_tier,
            "level_label": level_label,
            **comp_info,
            "url": url,
            "posted_at": posted.isoformat() if posted else None,
            "description": full_desc[:1200],
        })
    return out


def fetch_greenhouse(company: Dict[str, Any]) -> List[Dict[str, Any]]:
    slug = company["slug"]
    data = fetch_json(
        f"https://boards-api.greenhouse.io/v1/boards/{urllib.parse.quote(slug)}/jobs?content=true"
    )
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        return []
    out = []
    for j in data["jobs"]:
        loc = (j.get("location") or {}).get("name", "") or ""
        depts = [d.get("name", "") for d in (j.get("departments") or []) if isinstance(d, dict)]
        url = j.get("absolute_url") or ""
        posted = parse_iso_date(j.get("first_published") or j.get("updated_at"))
        full_desc = strip_html(j.get("content"), None)
        comp_info = extract_comp_and_equity(full_desc, "")
        level_tier, level_label = extract_level(j.get("title") or "")
        out.append({
            "id": make_job_id(f"greenhouse:{slug}", str(j.get("id", "")), url),
            "source": f"greenhouse:{slug}",
            "company": company["name"],
            "category": company.get("category", "startup"),
            "title": (j.get("title") or "").strip(),
            "location": loc.strip(),
            "department": ", ".join(d for d in depts if d),
            "level_tier": level_tier,
            "level_label": level_label,
            **comp_info,
            "url": url,
            "posted_at": posted.isoformat() if posted else None,
            "description": full_desc[:1200],
        })
    return out


def fetch_lever(company: Dict[str, Any]) -> List[Dict[str, Any]]:
    slug = company["slug"]
    data = fetch_json(f"https://api.lever.co/v0/postings/{urllib.parse.quote(slug)}?mode=json")
    if not isinstance(data, list):
        return []
    out = []
    for j in data:
        cats = j.get("categories") or {}
        loc = cats.get("location") or ""
        workplace = j.get("workplaceType") or ""
        if workplace.lower() == "remote" and "remote" not in loc.lower():
            loc = f"{loc} | Remote".strip(" |")
        url = j.get("hostedUrl") or j.get("applyUrl") or ""
        posted = parse_iso_date(j.get("createdAt"))
        full_desc = (
            (j.get("descriptionPlain") or strip_html(j.get("description"), None))
            + " "
            + (j.get("additionalPlain") or strip_html(j.get("additional"), None))
        )
        full_desc = WS_RE.sub(" ", full_desc).strip()
        structured_comp = ""
        sr = j.get("salaryRange")
        if isinstance(sr, dict) and sr.get("min") and sr.get("max"):
            structured_comp = f"${int(sr['min']):,}–${int(sr['max']):,}"
        comp_info = extract_comp_and_equity(full_desc, structured_comp)
        level_tier, level_label = extract_level(j.get("text") or "")
        out.append({
            "id": make_job_id(f"lever:{slug}", str(j.get("id", "")), url),
            "source": f"lever:{slug}",
            "company": company["name"],
            "category": company.get("category", "startup"),
            "title": (j.get("text") or "").strip(),
            "location": loc.strip(),
            "department": (cats.get("team") or cats.get("department") or "").strip(),
            "level_tier": level_tier,
            "level_label": level_label,
            **comp_info,
            "url": url,
            "posted_at": posted.isoformat() if posted else None,
            "description": full_desc[:1200],
        })
    return out


def fetch_smartrecruiters(company: Dict[str, Any]) -> List[Dict[str, Any]]:
    slug = company["slug"]
    data = fetch_json(
        f"https://api.smartrecruiters.com/v1/companies/{urllib.parse.quote(slug)}/postings?limit=100"
    )
    if not isinstance(data, dict) or not isinstance(data.get("content"), list):
        return []
    out = []
    for j in data["content"]:
        loc_obj = j.get("location") or {}
        parts = [loc_obj.get("city", ""), loc_obj.get("region", ""), loc_obj.get("country", "")]
        if loc_obj.get("remote"):
            parts.append("Remote")
        loc = ", ".join(p for p in parts if p)
        ref = j.get("id", "")
        url = f"https://jobs.smartrecruiters.com/{slug}/{ref}" if ref else ""
        posted = parse_iso_date(j.get("releasedDate"))
        out.append({
            "id": make_job_id(f"smartrecruiters:{slug}", str(ref), url),
            "source": f"smartrecruiters:{slug}",
            "company": company["name"],
            "category": company.get("category", "startup"),
            "title": (j.get("name") or "").strip(),
            "location": loc,
            "department": (j.get("department") or {}).get("label", ""),
            "compensation": "",
            "url": url,
            "posted_at": posted.isoformat() if posted else None,
            "description": "",
        })
    return out


def fetch_workable(company: Dict[str, Any]) -> List[Dict[str, Any]]:
    slug = company["slug"]
    data = fetch_json(
        f"https://apply.workable.com/api/v1/widget/accounts/{urllib.parse.quote(slug)}?details=true"
    )
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        return []
    out = []
    for j in data["jobs"]:
        parts = [j.get("city", ""), j.get("state", ""), j.get("country", "")]
        if j.get("telecommuting"):
            parts.append("Remote")
        loc = ", ".join(p for p in parts if p)
        url = j.get("url") or ""
        posted = parse_iso_date(j.get("published_on"))
        out.append({
            "id": make_job_id(f"workable:{slug}", str(j.get("shortcode", "")), url),
            "source": f"workable:{slug}",
            "company": company["name"],
            "category": company.get("category", "startup"),
            "title": (j.get("title") or "").strip(),
            "location": loc,
            "department": (j.get("department") or "").strip(),
            "compensation": "",
            "url": url,
            "posted_at": posted.isoformat() if posted else None,
            "description": strip_html(j.get("description"), 1200),
        })
    return out


_WORKDAY_LOCK = threading.Lock()
_EIGHTFOLD_LOCK = threading.Lock()


def _parse_relative_posted_on(text: str) -> Optional[str]:
    if not text:
        return None
    s = text.strip().lower()
    now = dt.datetime.now(dt.timezone.utc)
    if "today" in s:
        return now.isoformat()
    if "yesterday" in s:
        return (now - dt.timedelta(days=1)).isoformat()
    m = re.search(r"(\d+)\+?\s*days?\s*ago", s)
    if m:
        return (now - dt.timedelta(days=int(m.group(1)))).isoformat()
    return None


def _parse_amazon_date(text: str) -> Optional[str]:
    if not text:
        return None
    cleaned = WS_RE.sub(" ", text).strip()
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return dt.datetime.strptime(cleaned, fmt).replace(tzinfo=dt.timezone.utc).isoformat()
        except Exception:
            pass
    return None


def fetch_workday(company: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Fetch public Workday CXS JSON boards (e.g. NVIDIA, Boston Dynamics)."""
    parts = (company.get("slug") or "").split("/")
    if len(parts) < 3:
        return []
    host, tenant, site = parts[0], parts[1], parts[2]
    queries = company.get("queries") or [""]
    max_pages = int(company.get("max_pages", 3))
    url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": f"https://{host}",
        "Referer": f"https://{host}/{site}",
    }
    seen_paths = set()
    out: List[Dict[str, Any]] = []

    for q in queries:
        for page in range(max_pages):
            offset = page * 20
            payload = json.dumps({
                "appliedFacets": {},
                "limit": 20,
                "offset": offset,
                "searchText": q,
            }).encode("utf-8")
            with _WORKDAY_LOCK:
                time.sleep(0.25)
                try:
                    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
                    with urllib.request.urlopen(req, timeout=12) as resp:
                        if resp.status != 200:
                            break
                        data = json.loads(resp.read().decode("utf-8", errors="replace"))
                except Exception:
                    break
            postings = data.get("jobPostings") if isinstance(data, dict) else None
            if not isinstance(postings, list) or not postings:
                break
            for j in postings:
                ext_path = j.get("externalPath") or ""
                if not ext_path or ext_path in seen_paths:
                    continue
                seen_paths.add(ext_path)
                title = (j.get("title") or "").strip()
                loc_text = (j.get("locationsText") or "").strip()
                # Workday embeds primary city in externalPath (/job/US-CA-Santa-Clara/...) when multi-location
                path_loc = ""
                m_loc = re.match(r"^/job/([^/]+)/", ext_path)
                if m_loc:
                    path_loc = m_loc.group(1).replace("-", " ")
                loc_combined = loc_text
                if path_loc and ("location" in loc_text.lower() or not loc_text):
                    loc_combined = f"{path_loc} ({loc_text})" if loc_text else path_loc
                job_url = f"https://{host}/en-US/{site}{ext_path}"
                bullets = " ".join(str(b) for b in (j.get("bulletFields") or []))
                desc_seed = f"{title} {q} {bullets} {loc_combined}".strip()
                comp_info = extract_comp_and_equity(desc_seed, "")
                level_tier, level_label = extract_level(title)
                out.append({
                    "id": make_job_id(f"workday:{tenant}", ext_path, job_url),
                    "source": f"workday:{tenant}",
                    "company": company["name"],
                    "category": company.get("category", "big-tech"),
                    "title": title,
                    "location": loc_combined,
                    "department": q or "",
                    "level_tier": level_tier,
                    "level_label": level_label,
                    **comp_info,
                    "url": job_url,
                    "posted_at": _parse_relative_posted_on(j.get("postedOn") or ""),
                    "description": desc_seed[:1200],
                })
            if len(postings) < 20:
                break
    return out


def fetch_amazon(company: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Fetch targeted US engineering/robotics/AI postings from amazon.jobs JSON API."""
    queries = company.get("queries") or [
        "robotics",
        "physical ai",
        "robotics deployment",
        "perception computer vision",
        "machine learning infrastructure",
    ]
    seen_ids = set()
    out: List[Dict[str, Any]] = []
    for q in queries:
        qs = urllib.parse.urlencode({
            "base_query": q,
            "country": "USA",
            "result_limit": 50,
            "sort": "recent",
        })
        data = fetch_json(f"https://www.amazon.jobs/en/search.json?{qs}", timeout=12)
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            continue
        for j in data["jobs"]:
            jid = str(j.get("id_icims") or j.get("id") or "")
            if not jid or jid in seen_ids:
                continue
            seen_ids.add(jid)
            title = (j.get("title") or "").strip()
            biz = (j.get("business_category") or "").strip()
            comp_name = (j.get("company_name") or "").strip()
            raw_desc = " ".join(
                strip_html(j.get(k), None)
                for k in ("description_short", "basic_qualifications", "preferred_qualifications")
                if j.get(k)
            )
            # Strictly exclude Zoox (current employer) if it ever surfaces under Amazon subsidiaries
            if "zoox" in f"{title} {biz} {comp_name} {raw_desc[:300]}".lower():
                continue
            loc = (j.get("normalized_location") or j.get("location") or "").strip()
            job_path = j.get("job_path") or ""
            job_url = f"https://www.amazon.jobs{job_path}" if job_path.startswith("/") else job_path
            comp_info = extract_comp_and_equity(raw_desc, "")
            level_tier, level_label = extract_level(title)
            out.append({
                "id": make_job_id("amazon", jid, job_url),
                "source": "amazon:jobs",
                "company": company["name"],
                "category": company.get("category", "big-tech"),
                "title": title,
                "location": loc,
                "department": biz or q,
                "level_tier": level_tier,
                "level_label": level_label,
                **comp_info,
                "url": job_url,
                "posted_at": _parse_amazon_date(j.get("posted_date") or ""),
                "description": WS_RE.sub(" ", raw_desc).strip()[:1200],
            })
    return out


def fetch_eightfold_v2(company: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Fetch public Eightfold v2 JSON career boards (e.g. Netflix)."""
    parts = (company.get("slug") or "").split("/")
    if len(parts) < 2:
        return []
    host, domain = parts[0], parts[1]
    queries = company.get("queries") or ["machine learning", "infrastructure", "computer vision"]
    seen_ids = set()
    out: List[Dict[str, Any]] = []
    for q in queries:
        qs = urllib.parse.urlencode({
            "domain": domain,
            "query": q,
            "num": 50,
            "sort_by": "timestamp",
        })
        with _EIGHTFOLD_LOCK:
            time.sleep(0.25)
            data = fetch_json(f"https://{host}/api/apply/v2/jobs?{qs}", timeout=12)
        if not isinstance(data, dict) or not isinstance(data.get("positions"), list):
            continue
        for j in data["positions"]:
            jid = str(j.get("id") or "")
            if not jid or jid in seen_ids:
                continue
            seen_ids.add(jid)
            title = (j.get("name") or "").strip()
            locs = j.get("locations") or []
            loc_str = " | ".join(str(x) for x in locs if x) or str(j.get("location") or "")
            url = j.get("canonicalPositionUrl") or f"https://{host}/careers/job/{jid}"
            posted = parse_iso_date(j.get("t_create"))
            desc = strip_html(j.get("job_description"), None) or f"{title} {j.get('department') or ''} {q}"
            comp_info = extract_comp_and_equity(desc, "")
            level_tier, level_label = extract_level(title)
            out.append({
                "id": make_job_id(f"eightfold:{domain}", jid, url),
                "source": f"eightfold:{domain}",
                "company": company["name"],
                "category": company.get("category", "big-tech"),
                "title": title,
                "location": loc_str,
                "department": (j.get("department") or q).strip(),
                "level_tier": level_tier,
                "level_label": level_label,
                **comp_info,
                "url": url,
                "posted_at": posted.isoformat() if posted else None,
                "description": WS_RE.sub(" ", desc).strip()[:1200],
            })
    return out


def fetch_eightfold_pcsx(company: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Fetch public Eightfold PCSX JSON career boards (e.g. Microsoft)."""
    parts = (company.get("slug") or "").split("/")
    if len(parts) < 2:
        return []
    host, domain = parts[0], parts[1]
    queries = company.get("queries") or ["robotics", "physical ai"]
    seen_ids = set()
    out: List[Dict[str, Any]] = []
    for q in queries:
        qs = urllib.parse.urlencode({"domain": domain, "query": q, "start": 0})
        with _EIGHTFOLD_LOCK:
            time.sleep(1.0)
            data = fetch_json(f"https://{host}/api/pcsx/search?{qs}", timeout=12)
        positions = ((data or {}).get("data") or {}).get("positions") if isinstance(data, dict) else None
        if not isinstance(positions, list):
            continue
        for j in positions:
            jid = str(j.get("id") or "")
            if not jid or jid in seen_ids:
                continue
            seen_ids.add(jid)
            title = (j.get("name") or "").strip()
            locs = j.get("standardizedLocations") or j.get("locations") or []
            loc_str = " | ".join(str(x) for x in locs if x)
            pos_url = j.get("positionUrl") or ""
            url = f"https://{host}{pos_url}" if pos_url.startswith("/") else pos_url
            posted = parse_iso_date(j.get("postedTs"))
            desc = f"{title} {j.get('department') or ''} {q} {loc_str}".strip()
            comp_info = extract_comp_and_equity(desc, "")
            level_tier, level_label = extract_level(title)
            out.append({
                "id": make_job_id(f"pcsx:{domain}", jid, url),
                "source": f"pcsx:{domain}",
                "company": company["name"],
                "category": company.get("category", "big-tech"),
                "title": title,
                "location": loc_str,
                "department": (j.get("department") or q).strip(),
                "level_tier": level_tier,
                "level_label": level_label,
                **comp_info,
                "url": url,
                "posted_at": posted.isoformat() if posted else None,
                "description": desc[:1200],
            })
    return out


ATS_FETCHERS = {
    "ashby": fetch_ashby,
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "smartrecruiters": fetch_smartrecruiters,
    "workable": fetch_workable,
    "workday": fetch_workday,
    "amazon": fetch_amazon,
    "eightfold_v2": fetch_eightfold_v2,
    "eightfold_pcsx": fetch_eightfold_pcsx,
}

# ---------------------------------------------------------------------------
# Keyless Discovery Feeds (HN Who's Hiring, Remotive, RemoteOK, Jobicy, Himalayas)
# ---------------------------------------------------------------------------

def fetch_hn_whos_hiring() -> List[Dict[str, Any]]:
    """Fetch comments from the most recent Hacker News 'Ask HN: Who is hiring?' thread."""
    search = fetch_json(
        "https://hn.algolia.com/api/v1/search_by_date?query=%22Ask+HN:+Who+is+hiring%22&tags=story,author_whoishiring&hitsPerPage=1"
    )
    if not isinstance(search, dict) or not search.get("hits"):
        return []
    story = search["hits"][0]
    story_id = story.get("objectID")
    if not story_id:
        return []
    comments = fetch_json(
        f"https://hn.algolia.com/api/v1/search_by_date?tags=comment,story_{story_id}&hitsPerPage=200"
    )
    if not isinstance(comments, dict) or not isinstance(comments.get("hits"), list):
        return []
    out = []
    for c in comments["hits"]:
        # Only top-level job posts (parent_id == story_id)
        if str(c.get("parent_id")) != str(story_id):
            continue
        text = strip_html(c.get("comment_text"), 1500)
        if not text:
            continue
        first_line = text.split("  ")[0][:140]
        parts = [p.strip() for p in first_line.split("|")]
        company = parts[0][:60] if parts else "HN Startup"
        title = parts[1][:100] if len(parts) > 1 else first_line[:100]
        loc = " | ".join(parts[2:4]) if len(parts) > 2 else first_line
        oid = str(c.get("objectID", ""))
        url = f"https://news.ycombinator.com/item?id={oid}"
        posted = parse_iso_date(c.get("created_at"))
        out.append({
            "id": make_job_id("hn-hiring", oid, url),
            "source": "feed:hn-whos-hiring",
            "company": company,
            "category": "discovery",
            "title": title,
            "location": loc,
            "department": "HN Who's Hiring",
            "compensation": "",
            "url": url,
            "posted_at": posted.isoformat() if posted else None,
            "description": text[:1200],
        })
    return out


def fetch_remotive() -> List[Dict[str, Any]]:
    data = fetch_json("https://remotive.com/api/remote-jobs?limit=100")
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        return []
    out = []
    for j in data["jobs"]:
        url = j.get("url") or ""
        posted = parse_iso_date(j.get("publication_date"))
        loc = j.get("candidate_required_location") or "Remote"
        if "remote" not in loc.lower():
            loc = f"Remote ({loc})"
        out.append({
            "id": make_job_id("remotive", str(j.get("id", "")), url),
            "source": "feed:remotive",
            "company": (j.get("company_name") or "").strip(),
            "category": "discovery",
            "title": (j.get("title") or "").strip(),
            "location": loc,
            "department": (j.get("category") or "").strip(),
            "compensation": (j.get("salary") or "").strip(),
            "url": url,
            "posted_at": posted.isoformat() if posted else None,
            "description": strip_html(j.get("description"), 1200),
        })
    return out


def fetch_remoteok() -> List[Dict[str, Any]]:
    data = fetch_json("https://remoteok.com/api")
    if not isinstance(data, list):
        return []
    out = []
    for j in data[1:120]:
        if not isinstance(j, dict) or not j.get("position"):
            continue
        url = j.get("apply_url") or j.get("url") or ""
        posted = parse_iso_date(j.get("date"))
        loc = j.get("location") or "Remote"
        if "remote" not in loc.lower():
            loc = f"Remote ({loc})"
        comp = ""
        if j.get("salary_min") and j.get("salary_max"):
            comp = f"${int(j['salary_min']):,}–${int(j['salary_max']):,}"
        out.append({
            "id": make_job_id("remoteok", str(j.get("id", "")), url),
            "source": "feed:remoteok",
            "company": (j.get("company") or "").strip(),
            "category": "discovery",
            "title": (j.get("position") or "").strip(),
            "location": loc,
            "department": ", ".join(j.get("tags") or [])[:80],
            "compensation": comp,
            "url": url,
            "posted_at": posted.isoformat() if posted else None,
            "description": strip_html(j.get("description"), 1200),
        })
    return out


def fetch_jobicy() -> List[Dict[str, Any]]:
    data = fetch_json("https://jobicy.com/api/v2/remote-jobs?count=50&geo=usa&industry=engineering")
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        return []
    out = []
    for j in data["jobs"]:
        url = j.get("url") or ""
        posted = parse_iso_date(j.get("pubDate"))
        comp = ""
        if j.get("annualSalaryMin") and j.get("annualSalaryMax"):
            comp = f"${j['annualSalaryMin']}–${j['annualSalaryMax']} {j.get('salaryCurrency', 'USD')}"
        out.append({
            "id": make_job_id("jobicy", str(j.get("id", "")), url),
            "source": "feed:jobicy",
            "company": (j.get("companyName") or "").strip(),
            "category": "discovery",
            "title": html.unescape(j.get("jobTitle") or "").strip(),
            "location": f"Remote ({j.get('jobGeo', 'USA')})",
            "department": ", ".join(j.get("jobIndustry") or []) if isinstance(j.get("jobIndustry"), list) else "",
            "compensation": comp,
            "url": url,
            "posted_at": posted.isoformat() if posted else None,
            "description": strip_html(j.get("jobDescription") or j.get("jobExcerpt"), 1200),
        })
    return out


def fetch_himalayas() -> List[Dict[str, Any]]:
    data = fetch_json("https://himalayas.app/jobs/api?limit=50")
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        return []
    out = []
    for j in data["jobs"]:
        url = j.get("applicationLink") or j.get("guid") or ""
        posted = parse_iso_date(j.get("pubDate"))
        locs = j.get("locationRestrictions") or []
        loc = f"Remote ({', '.join(locs)})" if locs else "Remote"
        comp = ""
        if j.get("minSalary") and j.get("maxSalary"):
            comp = f"${int(j['minSalary']):,}–${int(j['maxSalary']):,} {j.get('currency', 'USD')}"
        out.append({
            "id": make_job_id("himalayas", str(j.get("guid", "")), url),
            "source": "feed:himalayas",
            "company": (j.get("companyName") or "").strip(),
            "category": "discovery",
            "title": (j.get("title") or "").strip(),
            "location": loc,
            "department": ", ".join(j.get("categories") or [])[:80],
            "compensation": comp,
            "url": url,
            "posted_at": posted.isoformat() if posted else None,
            "description": strip_html(j.get("description") or j.get("excerpt"), 1200),
        })
    return out


DISCOVERY_FETCHERS = {
    "hn": fetch_hn_whos_hiring,
    "remotive": fetch_remotive,
    "remoteok": fetch_remoteok,
    "jobicy": fetch_jobicy,
    "himalayas": fetch_himalayas,
}

# ---------------------------------------------------------------------------
# Filtering, Heuristic Scoring & SQLite Deduplication
# ---------------------------------------------------------------------------

def passes_location(job: Dict[str, Any]) -> bool:
    loc = job.get("location") or ""
    if not TARGET_LOC_RE.search(loc):
        # For HN posts, also check title/desc start
        if job.get("source") == "feed:hn-whos-hiring":
            if not TARGET_LOC_RE.search(job.get("description", "")[:250]):
                return False
        else:
            return False
    # Reject explicitly non-US remote unless US/target city is also listed
    if NON_US_REMOTE_RE.search(loc) and not re.search(
        r"(seattle|bellevue|san francisco|bay area|palo alto|mountain view|chicago|\bus\b|\busa\b|united states)",
        loc,
        re.I,
    ):
        return False
    return True


def passes_role(job: Dict[str, Any]) -> bool:
    title = job.get("title") or ""
    if not title:
        return False
    # Exclude current employer if it appears in discovery feeds or parent-company boards
    if "zoox" in f"{job.get('company') or ''} {title} {job.get('department') or ''}".lower():
        return False
    if HARD_EXCLUDE_TITLE_RE.search(title):
        return False
    if SOFT_EXCLUDE_TITLE_RE.search(title) and not SOFTWARE_OVERRIDE_RE.search(title):
        return False
    # Discovery feeds are noisier — require explicit ML/robotics/physical-AI/deployment/infra signal
    if job.get("category") == "discovery":
        blob = f"{title} {job.get('description', '')[:500]}"
        if not re.search(
            r"(robotics|autonomy|perception|slam|lidar|point cloud|computer vision|pytorch|"
            r"physical ai|embodied|world model|deployment engineer|forward deployed|"
            r"machine learning|ml infra|distributed systems|c\+\+|sensor fusion|"
            r"ai infra|inference|gpu|kubernetes)",
            blob,
            re.I,
        ):
            return False
    return bool(POSITIVE_TITLE_RE.search(title))


def comp_level_score(job: Dict[str, Any]) -> int:
    """0-100 score weighting pay (base range), equity signal, and seniority level."""
    # Pay component (0-55 pts): scales from $150k (10 pts) up to $350k+ (55 pts);
    # postings without listed pay get a neutral baseline (22 pts) so top unlisted
    # startups aren't completely invisible, while high-pay roles rise cleanly to the top.
    mid = job.get("base_mid_usd")
    max_usd = job.get("base_max_usd")
    pay_ref = max_usd or mid
    if pay_ref:
        pay_pts = max(8, min(55, int(10 + ((pay_ref - 150_000) / 200_000) * 45)))
    else:
        pay_pts = 22

    # Equity component (0-15 pts)
    eq_note = (job.get("equity_note") or "").lower()
    if "%" in eq_note or "significant" in eq_note or "founding" in (job.get("title") or "").lower():
        eq_pts = 15
    elif job.get("has_equity"):
        eq_pts = 10
    else:
        eq_pts = 0

    # Level component (0-30 pts) — optimized for Senior (3) to Staff (4) sweet spot
    tier = job.get("level_tier") or extract_level(job.get("title") or "")[0]
    level_pts_map = {5: 30, 4: 30, 3: 24, 2: 10, 1: 0}
    level_pts = level_pts_map.get(tier, 10)

    return max(0, min(100, pay_pts + eq_pts + level_pts))


def heuristic_score(job: Dict[str, Any]) -> int:
    title = job.get("title") or ""
    loc = job.get("location") or ""
    desc = job.get("description") or ""
    cat = job.get("category") or ""
    score = 30
    if cat in ("robotics", "autonomy", "physical-ai"):
        score += 12
    elif cat in ("cv-spatial", "ml-infra", "ml-lab", "big-tech"):
        score += 8

    # Title matches weigh double vs description-only matches
    for pat, weight in HEURISTIC_BOOSTS:
        if pat.search(title):
            score += weight
        elif pat.search(f"{loc} {desc}"):
            score += max(3, weight // 2)

    for pat, penalty in HEURISTIC_PENALTIES:
        if pat.search(f"{title} {desc[:400]}"):
            score += penalty

    return max(0, min(100, score))


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS seen_jobs (
            id TEXT PRIMARY KEY,
            source TEXT,
            company TEXT,
            title TEXT,
            url TEXT,
            first_seen_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def filter_unseen(conn: sqlite3.Connection, jobs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not jobs:
        return []
    cur = conn.cursor()
    seen = set()
    ids = [j["id"] for j in jobs]
    # Chunk IN clauses safely
    for i in range(0, len(ids), 400):
        chunk = ids[i : i + 400]
        placeholders = ",".join("?" for _ in chunk)
        for (jid,) in cur.execute(f"SELECT id FROM seen_jobs WHERE id IN ({placeholders})", chunk):
            seen.add(jid)
    return [j for j in jobs if j["id"] not in seen]


def mark_seen(conn: sqlite3.Connection, jobs: List[Dict[str, Any]]) -> None:
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    conn.executemany(
        "INSERT OR IGNORE INTO seen_jobs (id, source, company, title, url, first_seen_at) VALUES (?, ?, ?, ?, ?, ?)",
        [(j["id"], j["source"], j["company"], j["title"], j["url"], now) for j in jobs],
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Watchlist Management Helpers
# ---------------------------------------------------------------------------

def manage_company(companies_path: Path, action: str, name: str, ats: str = "", slug: str = "", category: str = "robotics") -> None:
    data = json.loads(companies_path.read_text())
    companies = data.get("companies", [])
    if action == "mute":
        matched = False
        for c in companies:
            if c["name"].lower() == name.lower() or c["slug"].lower() == name.lower():
                c["enabled"] = False
                matched = True
        if not matched:
            print(json.dumps({"error": f"Company '{name}' not found in {companies_path}"}))
            sys.exit(1)
        companies_path.write_text(json.dumps(data, indent=2) + "\n")
        print(json.dumps({"status": "muted", "company": name}))
    elif action == "add":
        if ats not in ATS_FETCHERS or not slug:
            print(json.dumps({"error": "Must provide --ats (ashby|greenhouse|lever|smartrecruiters|workable) and --slug"}))
            sys.exit(1)
        # Live verify before saving
        probe = ATS_FETCHERS[ats]({"name": name, "ats": ats, "slug": slug, "category": category})
        if not probe:
            print(json.dumps({"error": f"Could not verify {ats}:{slug} (0 jobs or HTTP error)"}))
            sys.exit(1)
        for c in companies:
            if c["ats"] == ats and c["slug"].lower() == slug.lower():
                c["enabled"] = True
                companies_path.write_text(json.dumps(data, indent=2) + "\n")
                print(json.dumps({"status": "re-enabled", "company": c["name"], "open_jobs": len(probe)}))
                return
        companies.append({
            "name": name,
            "category": category,
            "ats": ats,
            "slug": slug,
            "tags": [category],
            "enabled": True,
        })
        data["companies"] = companies
        companies_path.write_text(json.dumps(data, indent=2) + "\n")
        print(json.dumps({"status": "added", "company": name, "ats": ats, "slug": slug, "open_jobs": len(probe)}))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    p = argparse.ArgumentParser(description="Keyless Robotics & ML Job Scout Fetcher")
    p.add_argument("--companies", type=Path, default=DEFAULT_COMPANIES, help="Path to companies.json")
    p.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite seen-jobs DB path")
    p.add_argument("--include-feeds", action="store_true", help="Also query keyless discovery feeds (HN, Remotive, RemoteOK, Jobicy, Himalayas)")
    p.add_argument("--feeds", type=str, default="hn,remotive,remoteok,jobicy,himalayas", help="Comma-separated discovery feeds when --include-feeds is set")
    p.add_argument("--categories", type=str, default="", help="Optional comma-separated categories (robotics,autonomy,cv-spatial,ml-lab,ml-infra)")
    p.add_argument("--since-days", type=int, default=0, help="Only keep jobs posted within the last N days (when timestamp is available)")
    p.add_argument("--min-score", type=int, default=55, help="Minimum local fit score (0-100) to include in output")
    p.add_argument("--min-base", type=int, default=0, help="Optional minimum listed max-base USD filter (e.g. 200000); keeps unlisted comp only if 0")
    p.add_argument("--min-level", type=int, default=3, help="Minimum seniority level tier (1=Junior, 2=IC/Unspec, 3=Senior/MTS, 4=Staff/Lead, 5=SrStaff/Principal)")
    p.add_argument("--max-level", type=int, default=4, help="Maximum seniority level tier (default 4 = Staff/Lead, excluding Senior Staff/Principal)")
    p.add_argument("--sort", choices=["comp_level", "fit"], default="comp_level", help="Sort order: comp_level (pay/equity/level + fit, default) or fit")
    p.add_argument("--limit", type=int, default=15, help="Max new jobs to output for Hermes to pick the daily top 5")
    p.add_argument("--max-per-company", type=int, default=2, help="Max jobs returned per company to keep daily top 5 diverse (0 = unlimited)")
    p.add_argument("--workers", type=int, default=20, help="Concurrent HTTP workers")
    p.add_argument("--dry-run", action="store_true", help="Do not write to seen_jobs DB")
    p.add_argument("--bootstrap", action="store_true", help="Mark ALL matching backlog jobs as seen, returning only the freshest top --limit for an initial digest")
    p.add_argument("--out", type=Path, default=None, help="Write JSON output to file instead of stdout")

    # Watchlist management flags
    p.add_argument("--mute-company", type=str, default="", help="Disable a company by name or slug in companies.json")
    p.add_argument("--add-company", type=str, default="", help="Verify and add a company name to companies.json")
    p.add_argument("--ats", type=str, default="", help="ATS type for --add-company")
    p.add_argument("--slug", type=str, default="", help="ATS slug for --add-company")
    p.add_argument("--category", type=str, default="robotics", help="Category for --add-company")
    args = p.parse_args()

    if args.mute_company:
        manage_company(args.companies, "mute", args.mute_company)
        return
    if args.add_company:
        manage_company(args.companies, "add", args.add_company, args.ats, args.slug, args.category)
        return

    cfg = json.loads(args.companies.read_text())
    companies = [c for c in cfg.get("companies", []) if c.get("enabled", True)]
    if args.categories:
        allowed = {x.strip().lower() for x in args.categories.split(",") if x.strip()}
        companies = [c for c in companies if c.get("category", "").lower() in allowed]

    all_raw: List[Dict[str, Any]] = []
    failed_sources: List[str] = []

    def run_company(c: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
        fn = ATS_FETCHERS.get(c["ats"])
        if not fn:
            return c["name"], []
        jobs = fn(c)
        return c["name"], jobs

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [pool.submit(run_company, c) for c in companies]
        feed_futs = {}
        if args.include_feeds:
            for fname in [x.strip().lower() for x in args.feeds.split(",") if x.strip()]:
                if fname in DISCOVERY_FETCHERS:
                    feed_futs[pool.submit(DISCOVERY_FETCHERS[fname])] = f"feed:{fname}"

        for fut in concurrent.futures.as_completed(futs):
            cname, jobs = fut.result()
            if not jobs:
                failed_sources.append(cname)
            else:
                all_raw.extend(jobs)

        for fut, label in feed_futs.items():
            try:
                jobs = fut.result()
                all_raw.extend(jobs)
            except Exception:
                failed_sources.append(label)

    # Filter location & role
    filtered = [j for j in all_raw if passes_location(j) and passes_role(j)]

    # Optional recency cutoff (only applied if job has a posted_at timestamp)
    if args.since_days > 0:
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.since_days)
        recent = []
        for j in filtered:
            p_dt = parse_iso_date(j.get("posted_at"))
            if p_dt is None or p_dt >= cutoff:
                recent.append(j)
        filtered = recent

    # Deduplicate by job ID within this batch
    deduped_map = {}
    for j in filtered:
        deduped_map[j["id"]] = j
    filtered = list(deduped_map.values())

    # Deduplicate against SQLite seen_jobs
    conn = init_db(args.db)
    unseen = filter_unseen(conn, filtered)

    # Enrich & score
    for j in unseen:
        if "level_tier" not in j:
            tier, label = extract_level(j.get("title") or "")
            j["level_tier"] = tier
            j["level_label"] = label
        if "base_max_usd" not in j:
            cinfo = extract_comp_and_equity(j.get("description") or "", j.get("compensation") or "")
            j.update(cinfo)
        j["heuristic_score"] = heuristic_score(j)
        j["comp_level_score"] = comp_level_score(j)
        # Combined ranking score: 55% pay/equity/level + 45% domain/stack fit
        j["combined_score"] = int(round(0.55 * j["comp_level_score"] + 0.45 * j["heuristic_score"]))

    # Sort by pay/equity/level composite (default) or pure fit
    if args.sort == "comp_level":
        unseen.sort(
            key=lambda j: (
                -j["combined_score"],
                -(j.get("base_max_usd") or 0),
                -(j.get("level_tier") or 0),
                -j["heuristic_score"],
            )
        )
    else:
        unseen.sort(
            key=lambda j: (
                -j["heuristic_score"],
                -j["comp_level_score"],
                -(parse_iso_date(j.get("posted_at")).timestamp() if parse_iso_date(j.get("posted_at")) else 0),
            )
        )

    qualified = [
        j
        for j in unseen
        if j["heuristic_score"] >= args.min_score
        and args.min_level <= (j.get("level_tier") or 2) <= args.max_level
        and (args.min_base <= 0 or (j.get("base_max_usd") or 0) >= args.min_base)
    ]
    if args.max_per_company > 0:
        selected = []
        per_co: Dict[str, int] = {}
        for j in qualified:
            co = j.get("company", "")
            if per_co.get(co, 0) >= args.max_per_company:
                continue
            per_co[co] = per_co.get(co, 0) + 1
            selected.append(j)
            if len(selected) >= args.limit:
                break
    else:
        selected = qualified[: args.limit]

    if not args.dry_run:
        if args.bootstrap:
            # Mark ALL filtered backlog as seen so future runs only alert on truly new jobs
            mark_seen(conn, unseen)
        else:
            # Mark all unseen jobs from this sweep as seen so low-scoring ones aren't re-evaluated forever
            mark_seen(conn, unseen)
    conn.close()

    payload = {
        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "stats": {
            "companies_queried": len(companies),
            "companies_empty_or_failed": len(failed_sources),
            "total_raw_jobs": len(all_raw),
            "after_location_and_role_filter": len(filtered),
            "new_unseen_jobs": len(unseen),
            "above_min_score": len(qualified),
            "returned_for_ranking": len(selected),
            "dry_run": args.dry_run,
            "bootstrap": args.bootstrap,
        },
        "failed_sources": sorted(failed_sources)[:20],
        "jobs": selected,
    }

    out_text = json.dumps(payload, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(out_text)
    else:
        print(out_text)


if __name__ == "__main__":
    main()
