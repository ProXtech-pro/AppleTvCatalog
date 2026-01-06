#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Apple TV Search GUI + TMDB + SQLite Catalog (incremental, no duplicates)

What you get:
- Apple TV search (storefront by country code or numeric)
- Results table for the current scan (does NOT show query, does NOT show tmdb_confidence)
- Seasons count extraction from Apple TV page HTML (best-effort via "Stagione N"/"Season N")
- Optional TMDB enrichment (stores confidence in DB, but NOT shown in UI tables)
- SQLite database catalog (incremental, no duplicates via PRIMARY KEY atv_id)
- Separate "Database" tab that shows the entire DB content (no query shown)
- Config persistence in DB (storefront, workers, rps, tmdb settings), replaceable anytime
- Click a row (single-click) => generates download command per your rules and prompts to save to .txt
  - movie:  poetry run vt dl -al en -sl en AppleTVPlus <url>   (NO -m)
  - tv:     poetry run vt dl -al en -sl en -w S01 AppleTVPlus <url> (1 season or unknown)
           poetry run vt dl -al en -sl en -w S01-S0x AppleTVPlus <url> (x seasons, zero padded)
- Double-click a row => copies URL to clipboard

Important behavioral notes:
- The DB is NOT wiped by scans. UI Results is cleared each scan by design, DB is appended/upserted.
- Browse DB uses OPEN (askopenfilename) to avoid accidentally creating new empty DB.
- You also get a "New DB..." button if you want to create a fresh DB intentionally.
"""

import time
import threading
import requests
import csv
import sys
import re
import sqlite3
import logging
import os
from typing import List, Dict, Optional, Tuple
from dotenv import load_dotenv
load_dotenv()
DEFAULT_UTSCF = os.environ.get("ATV_UTSCF", "OjAAAAAAAAA~")
DEFAULT_UTSK = os.environ.get("ATV_UTSK", "6e3013c6d6fae3c2::::::baf1a0dbeffe95a4")

from concurrent.futures import ThreadPoolExecutor, as_completed
import tkinter as tk
from tkinter import ttk, filedialog, messagebox


# =========================
# Rate limit + retry layer
# =========================

class RateLimiter:
    def __init__(self, rps: float):
        if rps <= 0:
            raise ValueError("rps must be > 0")
        self.interval = 1.0 / rps
        self.lock = threading.Lock()
        self.next_time = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            if now < self.next_time:
                time.sleep(self.next_time - now)
            self.next_time = time.monotonic() + self.interval


def request_json_with_retry(
    session: requests.Session,
    url: str,
    params: dict,
    rate_limiter: Optional[RateLimiter],
    retries: int = 4,
    timeout: int = 12,
) -> Optional[dict]:
    for attempt in range(retries + 1):
        try:
            if rate_limiter:
                rate_limiter.wait()
            r = session.get(url, params=params, timeout=timeout)
            if r.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r.json()
        except Exception as e:
            logger.warning("request_json_with_retry attempt %s failed for %s: %s", attempt, url, e)
            if attempt >= retries:
                logger.exception("request_json_with_retry final failure for %s", url)
                return None
            time.sleep(0.6 * (2 ** attempt))
    return None


# =========================
# HTML quick season extraction (Apple TV page)
# =========================

def download_html(url: str, lang: str = "it-IT") -> str:
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept-Language": f"{lang},{lang.split('-')[0]};q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    try:
        r = requests.get(url, headers=headers, timeout=20)
        r.raise_for_status()
        return r.text
    except Exception as e:
        logger.exception("download_html failed for %s: %s", url, e)
        raise


# Basic logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def extract_seasons_from_html(html: str) -> Optional[int]:
    """
    Best-effort:
    - If the page contains 'Stagione <n>', return max(n).
    - Fallback patterns for EN.
    Returns None if nothing found.
    """
    if not html:
        return None

    patterns = [
        r"\bStagione\s+(\d+)\b",
        r"\bStagioni?\s+(\d+)\b",
        r"\bSeason\s+(\d+)\b",
        r"\bSeasons?\s+(\d+)\b",
    ]

    nums: List[int] = []
    for pat in patterns:
        nums.extend(int(x) for x in re.findall(pat, html, flags=re.IGNORECASE))

    return max(nums) if nums else None


# =========================
# Download command generator
# =========================

def _parse_seasons_count(value) -> Optional[int]:
    try:
        if value is None:
            return None
        if isinstance(value, int):
            return value
        s = str(value).strip()
        if not s:
            return None
        return int(float(s))
    except Exception:
        return None


def build_vt_command(atv_kind: str, url: str, seasons_count) -> str:
    """
    Rules:
      - movie:  poetry run vt dl -al en -sl en AppleTVPlus <url>   (NO -m)
      - series:
          - if 1 season or unknown: poetry run vt dl -al en -sl en -w S01 AppleTVPlus <url>
          - if multiple seasons:    poetry run vt dl -al en -sl en -w S01-S0x AppleTVPlus <url>
            where x is last season number, zero-padded (e.g., S01-S03)
    """
    url = (url or "").strip()
    kind = (atv_kind or "").strip().lower()

    if kind == "movie":
        return f"poetry run vt dl -al en -sl en AppleTVPlus {url}"

    if kind == "tv":
        sc = _parse_seasons_count(seasons_count)
        if sc is None or sc <= 1:
            return f"poetry run vt dl -al en -sl en -w S01 AppleTVPlus {url}"
        end = f"S{sc:02d}"
        return f"poetry run vt dl -al en -sl en -w S01-{end} AppleTVPlus {url}"

    return f"poetry run vt dl -al en -sl en AppleTVPlus {url}"


def safe_filename(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return "command"
    s = re.sub(r"[\\/:*?\"<>|]+", "_", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:120] if len(s) > 120 else s


# =========================
# Apple TV Search core (aligned to original)
# =========================

class ATVSearch:
    STOREFRONTS_URL = "https://uts-api.itunes.apple.com/uts/v3/storefronts"
    SEARCH_URL = "https://uts-api.itunes.apple.com/uts/v3/search"

    def __init__(self, storefront_input: str, rps: float):
        self.session = requests.Session()
        self.limiter = RateLimiter(rps)

        storefront_input = (storefront_input or "").strip()
        if storefront_input.isdigit():
            storefront_id = storefront_input
        else:
            storefront_id = self.get_storefront_for_region(storefront_input.upper()) or "143441"

        self.storefront_id = storefront_id

								   
        self.base_params = {
            "locale": "en-US",
            "pfm": "windows",
            "sf": self.storefront_id,
            "utscf": DEFAULT_UTSCF,
            "utsk": DEFAULT_UTSK,
            "v": "90",
            "caller": "js",
            "suppressAuthentication": "true",
        }

    @staticmethod
    def get_storefront_for_region(region: str) -> Optional[str]:
        if not region or len(region) != 2:
            return None

        params = {
            "utscf": DEFAULT_UTSCF,
            "utsk": DEFAULT_UTSK,
            "caller": "web",
            "sf": "143441",
            "v": "56",
            "pfm": "web",
            "locale": "en-US",
        }

        try:
            s = requests.Session()
            data = request_json_with_retry(
                session=s,
                url=ATVSearch.STOREFRONTS_URL,
                params=params,
                rate_limiter=None,
                retries=3,
                timeout=10,
            )
            if not data:
                return None
            region_data = data.get("data", {}).get(region.upper())
            if region_data:
                sid = region_data.get("storefrontId")
                return str(sid) if sid is not None else None
        except Exception as e:
            logger.exception(f"Error fetching storefronts: {e}")
        return None

    def search(self, term: str) -> List[Dict]:
        params = dict(self.base_params)
        params["searchTerm"] = term

        data = request_json_with_retry(
            session=self.session,
            url=self.SEARCH_URL,
            params=params,
            rate_limiter=self.limiter,
            retries=4,
            timeout=12,
        )
        if not data:
            return []

        shelves = data.get("data", {}).get("canvas", {}).get("shelves", [])
        if not shelves:
            return []

        results = []
        seen_ids = set()

        for shelf in shelves:
            shelf_id = shelf.get("id", "") or ""
            if "PN" in shelf_id or "people" in shelf_id.lower():
                continue

            for item in shelf.get("items", []) or []:
                content_id = item.get("id")
                if not content_id or content_id in seen_ids:
                    continue
                seen_ids.add(content_id)

                url = item.get("url", "") or ""
                if "/movie/" not in url and "/show/" not in url:
                    continue

                title = item.get("title") or ""
                localized_type = item.get("localizedType") or item.get("type") or ""
                atv_kind = "movie" if "/movie/" in url else "tv"

                results.append({
                    "id": content_id,
                    "title": title,
                    "type": localized_type,
                    "atv_kind": atv_kind,
                    "url": url,

                    "source_query": term,  # stored in DB only
										 

								
                    "seasons_count": "",

																	  
                    "tmdb_id": "",
                    "tmdb_type": "",
                    "tmdb_title": "",
                    "tmdb_year": "",
                    "tmdb_confidence": "",
                    "tmdb_genres": "",
                    "tmdb_overview": "",
                    "tmdb_vote_avg": "",
                    "tmdb_vote_count": "",
                    "tmdb_popularity": "",
                })

        return results


# =========================
# TMDB client (optional enrichment)
# =========================

class TMDBClient:
    BASE = "https://api.themoviedb.org/3"

    def __init__(self, api_key: str, rps: float, language: str = "en-US"):
        self.api_key = (api_key or "").strip()
        self.session = requests.Session()
        self.limiter = RateLimiter(rps)
        self.language = language or "en-US"

    def _get(self, path: str, params: dict, timeout: int = 12) -> Optional[dict]:
        if not self.api_key:
            return None
        url = f"{self.BASE}{path}"
        base = {
            "api_key": self.api_key,
            "language": self.language,
        }
        base.update(params or {})
        return request_json_with_retry(
            session=self.session,
            url=url,
            params=base,
            rate_limiter=self.limiter,
            retries=4,
            timeout=timeout,
        )

    def search(self, media_type: str, title: str, page: int = 1) -> Optional[dict]:
        return self._get(f"/search/{media_type}", {
            "query": title,
            "include_adult": "false",
            "page": page,
        })

    def details(self, media_type: str, tmdb_id: int) -> Optional[dict]:
        return self._get(f"/{media_type}/{tmdb_id}", {})

    @staticmethod
    def _extract_title_year(media_type: str, item: dict) -> Tuple[str, str]:
        if media_type == "movie":
            t = item.get("title") or ""
            d = item.get("release_date") or ""
        else:
            t = item.get("name") or ""
            d = item.get("first_air_date") or ""
        y = d[:4] if len(d) >= 4 else ""
        return t, y

    @staticmethod
    def _confidence(atv_title: str, tmdb_title: str) -> float:
        a = (atv_title or "").strip().lower()
        t = (tmdb_title or "").strip().lower()
        if not a or not t:
            return 0.0
        if a == t:
            return 1.0
        if t.startswith(a) or a.startswith(t):
            return 0.85
        if a in t or t in a:
            return 0.7
        aw = set(a.split())
        tw = set(t.split())
        if not aw or not tw:
            return 0.0
        overlap = len(aw & tw) / max(1, len(aw))
        return max(0.0, min(0.65, overlap))

    def enrich_one(self, atv_kind: str, atv_title: str) -> Dict:
        if not self.api_key:
            return {}

        media_type = "tv" if atv_kind == "tv" else "movie"
        data = self.search(media_type, atv_title, page=1)
        if not data:
            return {}

        results = data.get("results") or []
        if not results:
            return {}

        top = results[0]
        tmdb_id = top.get("id")
        if not tmdb_id:
            return {}

        tmdb_title, tmdb_year = self._extract_title_year(media_type, top)
        conf = self._confidence(atv_title, tmdb_title)

        det = self.details(media_type, int(tmdb_id)) or {}
        genres = det.get("genres") if isinstance(det, dict) else None
        genres_str = ""
        if isinstance(genres, list):
            names = [g.get("name") for g in genres if isinstance(g, dict) and g.get("name")]
            genres_str = ", ".join(names)

        overview = (det.get("overview") if isinstance(det, dict) else "") or ""

        return {
            "tmdb_id": str(tmdb_id),
            "tmdb_type": media_type,
            "tmdb_title": tmdb_title,
            "tmdb_year": tmdb_year,
            "tmdb_confidence": f"{conf:.3f}",
            "tmdb_genres": genres_str,
            "tmdb_overview": overview,
            "tmdb_vote_avg": str(top.get("vote_average", "")) if top.get("vote_average") is not None else "",
            "tmdb_vote_count": str(top.get("vote_count", "")) if top.get("vote_count") is not None else "",
            "tmdb_popularity": str(top.get("popularity", "")) if top.get("popularity") is not None else "",
        }


# =========================
# SQLite DB (incremental, no duplicates) + settings
# =========================

class CatalogDB:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        # Use a re-entrant lock to protect DB access across threads
        self.lock = threading.RLock()
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()

    def fetch_items_for_export(self, search: str = "", limit: int = 50000, offset: int = 0) -> List[dict]:
        """
        Returns rows for exporting directly from DB (not UI).
        """
        q = """
            SELECT
                atv_id, title, atv_kind, atv_type, url,
                seasons_count,
                tmdb_id, tmdb_title, tmdb_year, tmdb_genres,
                updated_at
            FROM items
        """
        params = []
        if search.strip():
            q += """
            WHERE
                lower(title) LIKE ? OR
                lower(url) LIKE ? OR
                lower(tmdb_title) LIKE ? OR
                lower(tmdb_genres) LIKE ?
            """
            s = f"%{search.strip().lower()}%"
            params.extend([s, s, s, s])

        q += " ORDER BY datetime(updated_at) DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        cur = self.conn.execute(q, params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


    def _init_schema(self):
        with self.lock:
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS items (
                    atv_id TEXT PRIMARY KEY,
                    atv_kind TEXT,
                    title TEXT,
                    atv_type TEXT,
                    url TEXT,
                    storefront_id TEXT,
                    last_source_query TEXT,
                    seasons_count INTEGER,

                    tmdb_id TEXT,
                    tmdb_type TEXT,
                    tmdb_title TEXT,
                    tmdb_year TEXT,
                    tmdb_confidence REAL,
                    tmdb_genres TEXT,
                    tmdb_overview TEXT,
                    tmdb_vote_avg REAL,
                    tmdb_vote_count INTEGER,
                    tmdb_popularity REAL,

                    created_at TEXT DEFAULT (datetime('now')),
                    updated_at TEXT DEFAULT (datetime('now'))
                );
                """
            )
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_items_kind ON items(atv_kind);")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_items_tmdb_id ON items(tmdb_id);")

            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TEXT DEFAULT (datetime('now'))
                );
                """
            )
            self.conn.commit()

    def set_setting(self, key: str, value: str):
        with self.lock:
            self.conn.execute(
                """
                INSERT INTO settings(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value=excluded.value,
                    updated_at=datetime('now');
                """,
                (key, value),
            )
            self.conn.commit()

    def get_setting(self, key: str, default: str = "") -> str:
        cur = self.conn.execute("SELECT value FROM settings WHERE key=? LIMIT 1;", (key,))
        row = cur.fetchone()
        return row[0] if row and row[0] is not None else default

    def upsert_item(self, item: Dict, storefront_id: str):
        atv_id = item.get("id") or ""
        if not atv_id:
            with self.lock:
                self.conn.execute(
                    """
                    INSERT INTO items (
                        atv_id, atv_kind, title, atv_type, url, storefront_id, last_source_query, seasons_count,
                        tmdb_id, tmdb_type, tmdb_title, tmdb_year, tmdb_confidence, tmdb_genres, tmdb_overview,
                        tmdb_vote_avg, tmdb_vote_count, tmdb_popularity
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(atv_id) DO UPDATE SET
                        atv_kind=excluded.atv_kind,
                        title=excluded.title,
                        atv_type=excluded.atv_type,
                        url=excluded.url,
                        storefront_id=excluded.storefront_id,
                        last_source_query=excluded.last_source_query,
                        seasons_count=COALESCE(excluded.seasons_count, items.seasons_count),

                        tmdb_id=COALESCE(excluded.tmdb_id, items.tmdb_id),
                        tmdb_type=COALESCE(excluded.tmdb_type, items.tmdb_type),
                        tmdb_title=COALESCE(excluded.tmdb_title, items.tmdb_title),
                        tmdb_year=COALESCE(excluded.tmdb_year, items.tmdb_year),
                        tmdb_confidence=COALESCE(excluded.tmdb_confidence, items.tmdb_confidence),
                        tmdb_genres=COALESCE(excluded.tmdb_genres, items.tmdb_genres),
                        tmdb_overview=CASE
                            WHEN excluded.tmdb_overview IS NOT NULL AND excluded.tmdb_overview <> '' THEN excluded.tmdb_overview
                            ELSE items.tmdb_overview
                        END,
                        tmdb_vote_avg=COALESCE(excluded.tmdb_vote_avg, items.tmdb_vote_avg),
                        tmdb_vote_count=COALESCE(excluded.tmdb_vote_count, items.tmdb_vote_count),
                        tmdb_popularity=COALESCE(excluded.tmdb_popularity, items.tmdb_popularity),

                        updated_at=datetime('now')
                    ;
                    "",
                    (
                        atv_id,
                        item.get("atv_kind") or "",
                        item.get("title") or "",
                        item.get("type") or "",
                        item.get("url") or "",
                        storefront_id or "",
                        item.get("source_query") or "",
                        sc_int,

                        item.get("tmdb_id") or None,
                        item.get("tmdb_type") or None,
                        item.get("tmdb_title") or None,
                        item.get("tmdb_year") or None,
                        tmdb_conf,
                        item.get("tmdb_genres") or None,
                        item.get("tmdb_overview") or None,
                        tmdb_vote_avg,
                        tmdb_vote_count,
                        tmdb_popularity,
                    )
                )
                tmdb_vote_avg=COALESCE(excluded.tmdb_vote_avg, items.tmdb_vote_avg),
                tmdb_vote_count=COALESCE(excluded.tmdb_vote_count, items.tmdb_vote_count),
                tmdb_popularity=COALESCE(excluded.tmdb_popularity, items.tmdb_popularity),

                updated_at=datetime('now')
            ;
            """,
            (
                atv_id,
                item.get("atv_kind") or "",
                item.get("title") or "",
                item.get("type") or "",
                item.get("url") or "",
                storefront_id or "",
                item.get("source_query") or "",
                sc_int,

                item.get("tmdb_id") or None,
                item.get("tmdb_type") or None,
                item.get("tmdb_title") or None,
                item.get("tmdb_year") or None,
                tmdb_conf,
                item.get("tmdb_genres") or None,
                item.get("tmdb_overview") or None,
                tmdb_vote_avg,
                tmdb_vote_count,
                tmdb_popularity,
            )
        )

    def bulk_upsert(self, items: List[Dict], storefront_id: str):
        with self.lock:
            for it in items:
                self.upsert_item(it, storefront_id)
            try:
                self.conn.commit()
            except Exception:
                pass

    def fetch_items(self, search: str = "", limit: int = 5000, offset: int = 0) -> List[dict]:
		   
																		
		   
        q = """
            SELECT
                atv_id, title, atv_kind, atv_type, url,
                seasons_count,
                tmdb_id, tmdb_title, tmdb_year, tmdb_genres,
                updated_at
            FROM items
        """
        params = []
        if search.strip():
            q += """
            WHERE
                lower(title) LIKE ? OR
                lower(url) LIKE ? OR
                lower(tmdb_title) LIKE ? OR
                lower(tmdb_genres) LIKE ?
            """
            s = f"%{search.strip().lower()}%"
            params.extend([s, s, s, s])

        q += " ORDER BY datetime(updated_at) DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        cur = self.conn.execute(q, params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def close(self):
        try:
            self.conn.commit()
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass


# =========================
# Utilities
# =========================

def parse_queries_from_text(text: str) -> List[str]:
    if not text:
        return []
    cleaned = text.replace(",", "\n")
    raw = [x.strip() for x in cleaned.splitlines()]
    out = []
    seen = set()
    for q in raw:
        if not q:
            continue
        key = q.strip().lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(q.strip())
    return out


# =========================
# Main GUI
# =========================

class ATVGui(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Apple TV Search + TMDB + SQLite Catalog (Incremental)")
        self.geometry("1500x900")

        self.running = False
        self.results: Dict[str, Dict] = {}
        self._sort_state = {}

        self.atv: Optional[ATVSearch] = None
        self.tmdb: Optional[TMDBClient] = None
        self.db: Optional[CatalogDB] = None
        self._storefront_id_resolved: str = ""

        self._build_ui()
        self._init_db()
        self.load_config_from_db_into_ui()
        self.load_db_view()

							   
		
    def export_html_from_db(self):
        if not self.db:
            self._init_db()
        if not self.db:
            messagebox.showerror("DB", "Database is not available.")
            return

        path = filedialog.asksaveasfilename(
            defaultextension=".html",
            filetypes=[("HTML", "*.html")],
        )
        if not path:
            return

        # Optional: reuse DB filter from the Database tab, if it exists
        try:
            search = (self.db_filter_var.get() or "").strip()
        except Exception:
            search = ""

        rows = self.db.fetch_items_for_export(search=search, limit=100000, offset=0)
        if not rows:
            messagebox.showinfo("Export", "No DB rows to export (check filter).")
            return

        def esc(s):
            s = "" if s is None else str(s)
            return (s.replace("&", "&amp;")
                     .replace("<", "&lt;")
                     .replace(">", "&gt;")
                     .replace('"', "&quot;")
                     .replace("'", "&#39;"))

        html = """<!DOCTYPE html>
    <html>
    <head>
    <meta charset="utf-8">
    <title>Apple TV Catalog (DB Export)</title>
    <style>
    body { font-family: Arial, sans-serif; margin: 16px; }
    .controls { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin: 10px 0 14px; }
    .controls label { font-size: 13px; color: #333; }
    input[type="text"], select { padding: 6px 8px; font-size: 14px; }
    button { padding: 6px 10px; font-size: 14px; }
    .small { color: #555; font-size: 12px; }
    table { border-collapse: collapse; width: 100%; }
    th, td { border: 1px solid #ccc; padding: 6px 8px; text-align: left; vertical-align: top; }
    th { background: #f0f0f0; position: sticky; top: 0; }
    tr:nth-child(even) { background: #fafafa; }
    tr:hover { background: #eef; cursor: pointer; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace; font-size: 12px; }
    #toast {
      position: fixed; right: 16px; bottom: 16px;
      background: #222; color: #fff; padding: 10px 12px; border-radius: 8px;
      opacity: 0; transition: opacity .15s ease;
      max-width: 70%; white-space: pre-wrap;
    }
    .badge { display:inline-block; padding:2px 8px; border:1px solid #ccc; border-radius:999px; font-size:12px; background:#fff; }
    </style>
    </head>
    <body>
    <h2>Apple TV Catalog (exported from SQLite DB)</h2>
    <div class="small">Click a row to copy VT command to clipboard. Use search/filter/sort below.</div>

    <div class="controls">
      <label>Search:
        <input id="q" type="text" placeholder="Type title / url / tmdb title ..." style="min-width: 320px;">
      </label>

      <label>Kind:
        <select id="kind">
          <option value="all">All</option>
          <option value="movie">Movie</option>
          <option value="tv">TV</option>
        </select>
      </label>

      <label>Sort Year:
        <select id="sortYear">
          <option value="desc" selected>Newest → Oldest</option>
          <option value="asc">Oldest → Newest</option>
        </select>
      </label>

      <button id="apply">Apply</button>
      <button id="reset">Reset</button>

      <span class="badge" id="counts">Visible: 0 | Movies: 0 | TV: 0</span>
    </div>

    <div id="toast"></div>

    <table id="tbl">
    <thead>
    <tr>
    <th>#</th>
    <th>Title</th>
    <th>Kind</th>
    <th>Type</th>
    <th>Seasons</th>
    <th>TMDB ID</th>
    <th>TMDB Title</th>
    <th>Year</th>
    <th>Genres</th>
    <th>URL</th>
    <th>Updated</th>
    </tr>
    </thead>
    <tbody>
    """

        for idx, r in enumerate(rows, start=1):
            title = r.get("title", "") or ""
            kind = (r.get("atv_kind", "") or "").strip().lower()
            atv_type = r.get("atv_type", "") or ""
            url = r.get("url", "") or ""
            seasons = r.get("seasons_count", "")
            tmdb_id = r.get("tmdb_id", "") or ""
            tmdb_title = r.get("tmdb_title", "") or ""
            tmdb_year = r.get("tmdb_year", "") or ""
            tmdb_genres = r.get("tmdb_genres", "") or ""
            updated = r.get("updated_at", "") or ""

            # Year for sorting: prefer tmdb_year; if missing, keep 0
            year_num = 0
            try:
                y = str(tmdb_year).strip()
                if len(y) >= 4 and y[:4].isdigit():
                    year_num = int(y[:4])
            except Exception:
                year_num = 0

            # data-search includes multiple fields for client-side search
            data_search = " ".join([
                str(title), str(kind), str(atv_type), str(seasons),
                str(tmdb_id), str(tmdb_title), str(tmdb_year), str(tmdb_genres),
                str(url), str(updated)
            ]).lower()

            html += (
                f"<tr "
                f"data-kind=\"{esc(kind)}\" "
                f"data-url=\"{esc(url)}\" "
                f"data-seasons=\"{esc(seasons)}\" "
                f"data-year=\"{year_num}\" "
                f"data-search=\"{esc(data_search)}\">"
                f"<td>{idx}</td>"
                f"<td>{esc(title)}</td>"
                f"<td>{esc(kind)}</td>"
                f"<td>{esc(atv_type)}</td>"
                f"<td>{esc(seasons)}</td>"
                f"<td>{esc(tmdb_id)}</td>"
                f"<td>{esc(tmdb_title)}</td>"
                f"<td>{esc(tmdb_year)}</td>"
                f"<td>{esc(tmdb_genres)}</td>"
                f"<td class=\"mono\">{esc(url)}</td>"
                f"<td>{esc(updated)}</td>"
                f"</tr>\n"
            )

        html += """</tbody>
    </table>

    <script>
    function parseIntSafe(v){
      if(v === null || v === undefined) return null;
      const s = String(v).trim();
      if(!s) return null;
      const n = parseInt(s, 10);
      return Number.isFinite(n) ? n : null;
    }

    function buildCmd(kind, url, seasons){
      kind = (kind || "").toLowerCase().trim();
      url = (url || "").trim();

      if(kind === "movie"){
        // NO -m
        return `poetry run vt dl -al en -sl en AppleTVPlus ${url}`;
      }

      if(kind === "tv"){
        const sc = parseIntSafe(seasons);
        if(sc === null || sc <= 1){
          return `poetry run vt dl -al en -sl en -w S01 AppleTVPlus ${url}`;
        }
        const end = String(sc).padStart(2, "0");
        return `poetry run vt dl -al en -sl en -w S01-S${end} AppleTVPlus ${url}`;
      }

      return `poetry run vt dl -al en -sl en AppleTVPlus ${url}`;
    }

    function toast(msg){
      const t = document.getElementById("toast");
      t.textContent = msg;
      t.style.opacity = "1";
      setTimeout(() => { t.style.opacity = "0"; }, 1200);
    }

    async function copyToClipboard(text){
      try{
        await navigator.clipboard.writeText(text);
        toast("Copied:\\n" + text);
      }catch(e){
        window.prompt("Copy command:", text);
      }
    }

    function updateCounts(visibleRows){
      let movies = 0, tv = 0;
      visibleRows.forEach(r => {
        const k = (r.getAttribute("data-kind") || "").toLowerCase();
        if(k === "movie") movies++;
        if(k === "tv") tv++;
      });
      document.getElementById("counts").textContent =
        `Visible: ${visibleRows.length} | Movies: ${movies} | TV: ${tv}`;
    }

    function applyFilters(){
      const q = (document.getElementById("q").value || "").trim().toLowerCase();
      const kind = document.getElementById("kind").value;
      const sortYear = document.getElementById("sortYear").value;

      const tbody = document.querySelector("#tbl tbody");
      const allRows = Array.from(tbody.querySelectorAll("tr"));

      // Filter first
      const visible = [];
      for(const tr of allRows){
        const k = (tr.getAttribute("data-kind") || "").toLowerCase();
        const s = (tr.getAttribute("data-search") || "").toLowerCase();

        const okKind = (kind === "all") || (k === kind);
        const okQ = (!q) || (s.indexOf(q) !== -1);

        if(okKind && okQ){
          tr.style.display = "";
          visible.push(tr);
        } else {
          tr.style.display = "none";
        }
      }

      // Sort visible by year
      visible.sort((a, b) => {
        const ya = parseInt(a.getAttribute("data-year") || "0", 10) || 0;
        const yb = parseInt(b.getAttribute("data-year") || "0", 10) || 0;
        return (sortYear === "asc") ? (ya - yb) : (yb - ya);
      });

      // Re-append in sorted order (only visible rows move)
      for(const tr of visible){
        tbody.appendChild(tr);
      }

      // Renumber visible rows (optional): keep global # as-is? You asked numbering mainly for counts.
      // Here we keep the original # column unchanged (DB export index).
      updateCounts(visible);
    }

    document.getElementById("apply").addEventListener("click", applyFilters);
    document.getElementById("reset").addEventListener("click", () => {
      document.getElementById("q").value = "";
      document.getElementById("kind").value = "all";
      document.getElementById("sortYear").value = "desc";
      applyFilters();
    });

    // Live search
    document.getElementById("q").addEventListener("input", () => applyFilters());
    document.getElementById("kind").addEventListener("change", () => applyFilters());
    document.getElementById("sortYear").addEventListener("change", () => applyFilters());

    // Click row -> copy command
    document.querySelectorAll("#tbl tbody tr").forEach(tr => {
      tr.addEventListener("click", () => {
        const kind = tr.getAttribute("data-kind");
        const url = tr.getAttribute("data-url");
        const seasons = tr.getAttribute("data-seasons");
        const cmd = buildCmd(kind, url, seasons);
        copyToClipboard(cmd);
      });
    });

    // Initial
    applyFilters();
    </script>

    </body>
    </html>
    """

        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(html)
            messagebox.showinfo("Export", "DB HTML exported successfully.")
        except Exception as e:
            messagebox.showerror("Export error", str(e))


							   
    def _build_ui(self):
        root = ttk.Frame(self)
        root.pack(fill="both", expand=True, padx=10, pady=10)

        # ---------- Config: Apple ----------
        cfg = ttk.LabelFrame(root, text="Apple TV Search Config")
        cfg.pack(fill="x", padx=5, pady=5)

        ttk.Label(cfg, text="Storefront (DE/IT/US or numeric like 143450)").grid(row=0, column=0, sticky="w", padx=5, pady=3)
        self.sf_entry = ttk.Entry(cfg, width=22)
        self.sf_entry.insert(0, "DE")
        self.sf_entry.grid(row=0, column=1, sticky="w", padx=5, pady=3)

        ttk.Label(cfg, text="AppleTV workers").grid(row=0, column=2, sticky="w", padx=5, pady=3)
        self.atv_workers = ttk.Spinbox(cfg, from_=1, to=30, width=6)
        self.atv_workers.set(6)
        self.atv_workers.grid(row=0, column=3, sticky="w", padx=5, pady=3)

        ttk.Label(cfg, text="AppleTV req/sec").grid(row=0, column=4, sticky="w", padx=5, pady=3)
        self.atv_rps = ttk.Spinbox(cfg, from_=0.5, to=20, increment=0.5, width=6)
        self.atv_rps.set(2.0)
        self.atv_rps.grid(row=0, column=5, sticky="w", padx=5, pady=3)

        ttk.Label(cfg, text="Search terms (one per line or comma-separated)").grid(row=1, column=0, sticky="w", padx=5, pady=3)
        self.terms = tk.Text(cfg, height=5, width=125)
        self.terms.grid(row=2, column=0, columnspan=6, sticky="we", padx=5, pady=5)
        self.terms.insert("1.0", "Severance\nFoundation\nTed Lasso")

        # ---------- Config: TMDB ----------
        tmdb_box = ttk.LabelFrame(root, text="TMDB Enrichment (Optional)")
        tmdb_box.pack(fill="x", padx=5, pady=5)

        self.tmdb_enable_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(tmdb_box, text="Enable TMDB", variable=self.tmdb_enable_var).grid(row=0, column=0, sticky="w", padx=5, pady=3)

        ttk.Label(tmdb_box, text="TMDB API key (v3)").grid(row=0, column=1, sticky="w", padx=5, pady=3)
        self.tmdb_key_entry = ttk.Entry(tmdb_box, width=48, show="*")
        self.tmdb_key_entry.grid(row=0, column=2, sticky="w", padx=5, pady=3)

        ttk.Label(tmdb_box, text="Language").grid(row=0, column=3, sticky="w", padx=5, pady=3)
        self.tmdb_lang_entry = ttk.Entry(tmdb_box, width=10)
        self.tmdb_lang_entry.insert(0, "en-US")
        self.tmdb_lang_entry.grid(row=0, column=4, sticky="w", padx=5, pady=3)

        ttk.Label(tmdb_box, text="TMDB workers").grid(row=1, column=1, sticky="w", padx=5, pady=3)
        self.tmdb_workers = ttk.Spinbox(tmdb_box, from_=1, to=30, width=6)
        self.tmdb_workers.set(6)
        self.tmdb_workers.grid(row=1, column=2, sticky="w", padx=5, pady=3)

        ttk.Label(tmdb_box, text="TMDB req/sec").grid(row=1, column=3, sticky="w", padx=5, pady=3)
        self.tmdb_rps = ttk.Spinbox(tmdb_box, from_=0.5, to=20, increment=0.5, width=6)
        self.tmdb_rps.set(3.0)
        self.tmdb_rps.grid(row=1, column=4, sticky="w", padx=5, pady=3)

        ttk.Label(tmdb_box, text="Confidence threshold (log low-conf)").grid(row=1, column=0, sticky="w", padx=5, pady=3)
        self.tmdb_thr = ttk.Spinbox(tmdb_box, from_=0.0, to=1.0, increment=0.05, width=6)
        self.tmdb_thr.set(0.70)
        self.tmdb_thr.grid(row=1, column=1, sticky="w", padx=5, pady=3)

        # ---------- DB ----------
        db_box = ttk.LabelFrame(root, text="SQLite Database (Incremental) + Settings")
        db_box.pack(fill="x", padx=5, pady=5)

        ttk.Label(db_box, text="DB file").grid(row=0, column=0, sticky="w", padx=5, pady=3)
        self.db_path_entry = ttk.Entry(db_box, width=60)
        self.db_path_entry.insert(0, "atv_catalog.db")
        self.db_path_entry.grid(row=0, column=1, sticky="w", padx=5, pady=3)

        self.db_open_btn = ttk.Button(db_box, text="Open DB...", command=self.open_db)
        self.db_open_btn.grid(row=0, column=2, sticky="w", padx=5, pady=3)

        self.db_new_btn = ttk.Button(db_box, text="New DB...", command=self.new_db)
        self.db_new_btn.grid(row=0, column=3, sticky="w", padx=5, pady=3)

        self.save_cfg_btn = ttk.Button(db_box, text="SAVE CONFIG TO DB (replace)", command=self.save_config_to_db)
        self.save_cfg_btn.grid(row=0, column=4, sticky="w", padx=5, pady=3)

        self.load_cfg_btn = ttk.Button(db_box, text="LOAD CONFIG FROM DB", command=self.load_config_from_db_into_ui)
        self.load_cfg_btn.grid(row=0, column=5, sticky="w", padx=5, pady=3)

        # ---------- Actions ----------
        actions = ttk.Frame(root)
        actions.pack(fill="x", padx=5, pady=5)

        self.start_btn = ttk.Button(actions, text="START SEARCH", command=self.start_search)
        self.start_btn.pack(side="left")

        self.fetch_seasons_btn = ttk.Button(actions, text="FETCH SEASONS (HTML)", command=self.fetch_seasons_html, state="disabled")
        self.fetch_seasons_btn.pack(side="left", padx=8)

        self.tmdb_btn = ttk.Button(actions, text="ENRICH TMDB", command=self.enrich_tmdb, state="disabled")
        self.tmdb_btn.pack(side="left", padx=8)

        self.export_btn = ttk.Button(actions, text="EXPORT CSV (current results)", command=self.export_csv, state="disabled")
        self.export_btn.pack(side="left", padx=8)
        
        self.export_html_btn = ttk.Button(actions, text="EXPORT HTML", command=self.export_html_results)
        self.export_html_btn.pack(side="left", padx=8)

        self.export_tsv_btn = ttk.Button(actions, text="EXPORT TSV", command=self.export_tsv_results)
        self.export_tsv_btn.pack(side="left", padx=8)
        
        self.export_db_html_btn = ttk.Button(actions, text="EXPORT DB HTML", command=self.export_html_from_db)
        self.export_db_html_btn.pack(side="left", padx=8)


        self.status = ttk.Label(root, text="Idle")
        self.status.pack(fill="x", padx=5, pady=5)

        # ---------- Notebook ----------
        self.nb = ttk.Notebook(root)
        self.nb.pack(fill="both", expand=True, padx=5, pady=5)

        # Results tab (current scan)
        res_tab = ttk.Frame(self.nb)
        self.nb.add(res_tab, text="Results (Scan)")

        top_res = ttk.Frame(res_tab)
        top_res.pack(fill="x", padx=5, pady=5)

        ttk.Label(top_res, text="Filter").pack(side="left")
        self.filter_var = tk.StringVar()
        self.filter_entry = ttk.Entry(top_res, textvariable=self.filter_var, width=40)
        self.filter_entry.pack(side="left", padx=8)
        self.filter_entry.bind("<KeyRelease>", lambda e: self.refresh_results_view())

        self.count_lbl = ttk.Label(top_res, text="0 items")
        self.kind_count_lbl = ttk.Label(top_res, text="Movies: 0 | TV: 0")
        self.kind_count_lbl.pack(side="right", padx=10)
        self.count_lbl.pack(side="right")

					
							 
									   
        cols = (
            "#",
            "title", "kind", "type",
            "seasons_count",
            "tmdb_id", "tmdb_title", "tmdb_year", "tmdb_genres",
            "url"
        )
        self.tree = ttk.Treeview(res_tab, columns=cols, show="headings")

        headings = {
            "#": "#",
            "title": "Title",
            "kind": "Kind",
            "type": "Type",
            "seasons_count": "Seasons",
            "tmdb_id": "TMDB ID",
            "tmdb_title": "TMDB Title",
            "tmdb_year": "Year",
            "tmdb_genres": "Genres",
            "url": "URL",
        }
        widths = {
            "#": 50,
            "title": 290,
            "kind": 60,
            "type": 140,
            "seasons_count": 70,
            "tmdb_id": 80,
            "tmdb_title": 260,
            "tmdb_year": 60,
            "tmdb_genres": 320,
            "url": 420,
        }
        for c in cols:
            self.tree.heading(c, text=headings[c], command=lambda col=c: self.sort_by(col))
            self.tree.column(c, width=widths[c], stretch=(c in ("title", "url", "tmdb_title", "tmdb_genres")))

        self.tree.pack(fill="both", expand=True, padx=5, pady=5)

        # Single-click -> generate/save command
        self.tree.bind("<ButtonRelease-1>", self.on_row_click_generate_command)

        # Double-click -> copy URL
        self.tree.bind("<Double-1>", self.on_double_click_copy_url)

        # Database tab (full DB)
        db_tab = ttk.Frame(self.nb)
        self.nb.add(db_tab, text="Database (Full)")

        db_top = ttk.Frame(db_tab)
        db_top.pack(fill="x", padx=5, pady=5)

        ttk.Label(db_top, text="DB Filter").pack(side="left")
        self.db_filter_var = tk.StringVar()
        self.db_filter_entry = ttk.Entry(db_top, textvariable=self.db_filter_var, width=40)
        self.db_filter_entry.pack(side="left", padx=8)
        self.db_filter_entry.bind("<KeyRelease>", lambda e: self.load_db_view())

        self.db_reload_btn = ttk.Button(db_top, text="RELOAD DB", command=self.load_db_view)
        self.db_reload_btn.pack(side="left", padx=8)

        self.db_count_lbl = ttk.Label(db_top, text="0 items")
        self.db_count_lbl.pack(side="right")

        db_cols = (
            "title", "kind", "type",
            "seasons_count",
            "tmdb_id", "tmdb_title", "tmdb_year", "tmdb_genres",
            "url", "updated_at"
        )
        self.db_tree = ttk.Treeview(db_tab, columns=db_cols, show="headings")

        db_headings = {
            "title": "Title",
            "kind": "Kind",
            "type": "Type",
            "seasons_count": "Seasons",
            "tmdb_id": "TMDB ID",
            "tmdb_title": "TMDB Title",
            "tmdb_year": "Year",
            "tmdb_genres": "Genres",
            "url": "URL",
            "updated_at": "Updated",
        }
        db_widths = {
            "title": 290,
            "kind": 60,
            "type": 140,
            "seasons_count": 70,
            "tmdb_id": 80,
            "tmdb_title": 260,
            "tmdb_year": 60,
            "tmdb_genres": 320,
            "url": 420,
            "updated_at": 150,
        }

        for c in db_cols:
            self.db_tree.heading(c, text=db_headings[c])
            self.db_tree.column(c, width=db_widths[c], stretch=(c in ("title", "url", "tmdb_title", "tmdb_genres")))

        self.db_tree.pack(fill="both", expand=True, padx=5, pady=5)

        # Log tab
        log_tab = ttk.Frame(self.nb)
        self.nb.add(log_tab, text="Log")
        self.log = tk.Text(log_tab, height=22)
        self.log.pack(fill="both", expand=True, padx=5, pady=5)

    # -------------------------
    # DB init / selection
    # -------------------------
    def _init_db(self):
        try:
            path = (self.db_path_entry.get() or "atv_catalog.db").strip()
            self.db = CatalogDB(path)
        except Exception as e:
            self.db = None
            self._log(f"DB init ERROR: {e}")

    def open_db(self):
        path = filedialog.askopenfilename(
            filetypes=[("SQLite DB", "*.db"), ("All files", "*.*")]
        )
        if not path:
            return
        self._set_db_path_and_open(path)

    def new_db(self):
        path = filedialog.asksaveasfilename(
            defaultextension=".db",
            filetypes=[("SQLite DB", "*.db"), ("All files", "*.*")]
        )
        if not path:
            return
        self._set_db_path_and_open(path)

    def _set_db_path_and_open(self, path: str):
        self.db_path_entry.delete(0, "end")
        self.db_path_entry.insert(0, path)

        try:
            if self.db:
                self.db.close()
        except Exception:
            pass

        try:
            self.db = CatalogDB(path)
            self._log(f"DB opened: {path}")
            self.load_config_from_db_into_ui()
            self.load_db_view()
        except Exception as e:
            self.db = None
            self._log(f"DB open ERROR: {e}")

    # -------------------------
    # Settings: save/load config
    # -------------------------
    def save_config_to_db(self):
        if not self.db:
            self._init_db()
        if not self.db:
            messagebox.showerror("DB", "Database is not available.")
            return

        self.db.set_setting("db_path", (self.db_path_entry.get() or "").strip())
        self.db.set_setting("storefront_input", (self.sf_entry.get() or "").strip())
        self.db.set_setting("apple_workers", str(self.atv_workers.get()))
        self.db.set_setting("apple_rps", str(self.atv_rps.get()))

        self.db.set_setting("tmdb_enabled", "1" if self.tmdb_enable_var.get() else "0")
        self.db.set_setting("tmdb_api_key", (self.tmdb_key_entry.get() or "").strip())
        self.db.set_setting("tmdb_language", (self.tmdb_lang_entry.get() or "").strip())
        self.db.set_setting("tmdb_workers", str(self.tmdb_workers.get()))
        self.db.set_setting("tmdb_rps", str(self.tmdb_rps.get()))
        self.db.set_setting("tmdb_threshold", str(self.tmdb_thr.get()))

        messagebox.showinfo("Config", "Configuration saved to DB (replaced).")

    def load_config_from_db_into_ui(self):
        if not self.db:
            self._init_db()
        if not self.db:
            return

        sf = self.db.get_setting("storefront_input", "")
        if sf:
            self.sf_entry.delete(0, "end")
            self.sf_entry.insert(0, sf)

        aw = self.db.get_setting("apple_workers", "")
        if aw:
            try:
                self.atv_workers.set(aw)
            except Exception:
                pass

        ar = self.db.get_setting("apple_rps", "")
        if ar:
            try:
                self.atv_rps.set(ar)
            except Exception:
                pass

        te = self.db.get_setting("tmdb_enabled", "")
        if te in ("0", "1"):
            self.tmdb_enable_var.set(te == "1")

        tk_key = self.db.get_setting("tmdb_api_key", "")
        if tk_key is not None:
            self.tmdb_key_entry.delete(0, "end")
            self.tmdb_key_entry.insert(0, tk_key)

        tl = self.db.get_setting("tmdb_language", "")
        if tl:
            self.tmdb_lang_entry.delete(0, "end")
            self.tmdb_lang_entry.insert(0, tl)

        tw = self.db.get_setting("tmdb_workers", "")
        if tw:
            try:
                self.tmdb_workers.set(tw)
            except Exception:
                pass

        tr = self.db.get_setting("tmdb_rps", "")
        if tr:
            try:
                self.tmdb_rps.set(tr)
            except Exception:
                pass

        tthr = self.db.get_setting("tmdb_threshold", "")
        if tthr:
            try:
                self.tmdb_thr.set(tthr)
            except Exception:
                pass

        self._log("Config loaded from DB.")

    # -------------------------
    # -------------------------
    # Thread-safe log + status
    # -------------------------
    def _log(self, msg: str):
        self.log.insert("end", msg + "\n")
        self.log.see("end")

    def ui_log(self, msg: str):
        self.after(0, lambda: self._log(msg))

    def ui_status(self, msg: str):
        self.after(0, lambda: self.status.config(text=msg))

    # -------------------------							  
							   						   
    # Results (current scan)
    # -------------------------
    def refresh_results_view(self):
        for iid in self.tree.get_children():
            self.tree.delete(iid)

        filt = (self.filter_var.get() or "").strip().lower()
        items = list(self.results.values())

        shown = 0
        movies = 0
        tvs = 0

        for it in items:
            title = it.get("title", "")
            url = it.get("url", "")
            kind = it.get("atv_kind", "")
            typ = it.get("type", "")
            sc = it.get("seasons_count", "")

            tmdb_id = it.get("tmdb_id", "")
            tmdb_title = it.get("tmdb_title", "")
            tmdb_year = it.get("tmdb_year", "")
            tmdb_genres = it.get("tmdb_genres", "")

            if filt:
                blob = f"{title} {url} {kind} {typ} {sc} {tmdb_id} {tmdb_title} {tmdb_year} {tmdb_genres}".lower()
                if filt not in blob:
                    continue

            shown += 1
            if kind == "movie":
                movies += 1
            elif kind == "tv":
                tvs += 1

            iid = it.get("id") or f"row{shown}"
            self.tree.insert(
                "",
                "end",
                iid=iid,
                values=(shown, title, kind, typ, sc, tmdb_id, tmdb_title, tmdb_year, tmdb_genres, url)
            )

        self.count_lbl.config(text=f"{shown} items")
        self.kind_count_lbl.config(text=f"Movies: {movies} | TV: {tvs}")


    def sort_by(self, col: str):
        asc = self._sort_state.get(col, True)
        self._sort_state[col] = not asc

        items = list(self.results.values())

        def as_int(v):
            try:
                if v is None or v == "":
                    return 0
                return int(float(v))
            except Exception:
                return 0

        def keyfunc(it: Dict):
            if col == "title":
                return (it.get("title") or "").lower()
            if col == "kind":
                return (it.get("atv_kind") or "").lower()
            if col == "type":
                return (it.get("type") or "").lower()
            if col == "seasons_count":
                return as_int(it.get("seasons_count"))
            if col == "tmdb_id":
                return (it.get("tmdb_id") or "")
            if col == "tmdb_title":
                return (it.get("tmdb_title") or "").lower()
            if col == "tmdb_year":
                return (it.get("tmdb_year") or "")
            if col == "tmdb_genres":
                return (it.get("tmdb_genres") or "").lower()
            if col == "url":
                return (it.get("url") or "").lower()
            return ""

        items.sort(key=keyfunc, reverse=not asc)

        for iid in self.tree.get_children():
            self.tree.delete(iid)

        filt = (self.filter_var.get() or "").strip().lower()
        shown = 0
        for it in items:
            title = it.get("title", "")
            url = it.get("url", "")
            kind = it.get("atv_kind", "")
            typ = it.get("type", "")
            sc = it.get("seasons_count", "")

            tmdb_id = it.get("tmdb_id", "")
            tmdb_title = it.get("tmdb_title", "")
            tmdb_year = it.get("tmdb_year", "")
            tmdb_genres = it.get("tmdb_genres", "")

            if filt:
                blob = f"{title} {url} {kind} {typ} {sc} {tmdb_id} {tmdb_title} {tmdb_year} {tmdb_genres}".lower()
                if filt not in blob:
                    continue

            iid = it.get("id") or f"row{shown}"
            self.tree.insert(
                "",
                "end",
                iid=iid,
                values=(shown, title, kind, typ, sc, tmdb_id, tmdb_title, tmdb_year, tmdb_genres, url)
            )
            shown += 1

        self.count_lbl.config(text=f"{shown} items")

							   
							 
							   
    def load_db_view(self):
        if not self.db:
            self._init_db()
        if not self.db:
            return

			   
        for iid in self.db_tree.get_children():
            self.db_tree.delete(iid)

        filt = (self.db_filter_var.get() or "").strip()
        rows = self.db.fetch_items(search=filt, limit=5000, offset=0)

        for r in rows:
            self.db_tree.insert(
                "",
                "end",
                iid=r.get("atv_id") or None,
                values=(
                    r.get("title", "") or "",
                    r.get("atv_kind", "") or "",
                    r.get("atv_type", "") or "",
                    (str(r.get("seasons_count")) if r.get("seasons_count") is not None else ""),
                    r.get("tmdb_id", "") or "",
                    r.get("tmdb_title", "") or "",
                    r.get("tmdb_year", "") or "",
                    r.get("tmdb_genres", "") or "",
                    r.get("url", "") or "",
                    r.get("updated_at", "") or "",
                )
            )

        self.db_count_lbl.config(text=f"{len(rows)} items")

							   
				 
							   
    def on_double_click_copy_url(self, _evt=None):
        sel = self.tree.selection()
        if not sel:
            return
        iid = sel[0]
        it = self.results.get(iid)
        url = it.get("url", "") if it else ""
        if not url:
            vals = self.tree.item(iid, "values")
            url = vals[-1] if vals else ""
        if not url:
            return
        self.clipboard_clear()
        self.clipboard_append(url)
        messagebox.showinfo("Copied", "URL copied to clipboard.")

    def on_row_click_generate_command(self, _evt=None):
        if self.running:
            return

        sel = self.tree.selection()
        if not sel:
            return

        iid = sel[0]
        it = self.results.get(iid)
        if not it:
            return

        title = it.get("title") or ""
        kind = it.get("atv_kind") or ""
        url = it.get("url") or ""
        seasons_count = it.get("seasons_count")

        if not url or kind not in ("movie", "tv"):
            return

        cmd = build_vt_command(kind, url, seasons_count)

        # ===== CLIPBOARD (NEW) =====
        try:
            self.clipboard_clear()
            self.clipboard_append(cmd)
            self.update_idletasks()
        except Exception as e:
            messagebox.showerror("Clipboard error", str(e))
            return
        # ===========================

        msg = f"Command copied to clipboard:\n\n{cmd}\n\nSave to file?"
        if not messagebox.askyesno("Save command", msg):
            return

        default_name = safe_filename(title)
        if kind == "tv":
            sc = _parse_seasons_count(seasons_count)
            if sc is None or sc <= 1:
                suffix = "_S01"
            else:
                suffix = f"_S01-S{sc:02d}"
            default_name = f"{default_name}{suffix}"

        path = filedialog.asksaveasfilename(
            defaultextension=".txt",
            initialfile=f"{default_name}.txt",
            filetypes=[("Text file", "*.txt"), ("All files", "*.*")]
        )
        if not path:
            return

        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(cmd.strip() + "\n")
            messagebox.showinfo("Saved", "Command saved successfully.")
        except Exception as e:
            messagebox.showerror("Save error", str(e))

    def start_search(self):
        if self.running:
            return

        queries = parse_queries_from_text(self.terms.get("1.0", "end").strip())
        if not queries:
            messagebox.showwarning("Config", "No search terms provided.")
            return

        if not self.db:
            self._init_db()
        if not self.db:
            messagebox.showerror("DB", "Database is not available.")
            return

											
        self.save_config_to_db()

        self.running = True
        self.results.clear()  # clears only current scan UI
        self.log.delete("1.0", "end")
        self.export_btn.config(state="disabled")
        self.fetch_seasons_btn.config(state="disabled")
        self.tmdb_btn.config(state="disabled")
        self.ui_status("Running search...")
        self.nb.select(2)  # Log: Results=0, Database=1, Log=2

        threading.Thread(target=self._search_worker, daemon=True).start()

    def _search_worker(self):
        try:
            sf_input = (self.sf_entry.get() or "").strip()
            queries = parse_queries_from_text(self.terms.get("1.0", "end").strip())

            atv_workers = int(self.atv_workers.get())
            atv_rps = float(self.atv_rps.get())

            self.atv = ATVSearch(storefront_input=sf_input, rps=atv_rps)
            self._storefront_id_resolved = self.atv.storefront_id

            self._log(f"Storefront input: {sf_input}")
            self._log(f"Resolved storefrontId: {self.atv.storefront_id}")
            self._log(f"Queries: {len(queries)}")
            self._log(f"AppleTV: workers={atv_workers}, rps={atv_rps}")
            self._log("")
            self._log("== Apple TV search ==")

            with ThreadPoolExecutor(max_workers=atv_workers) as ex:
                futures = {ex.submit(self.atv.search, q): q for q in queries}
                done = 0
                for f in as_completed(futures):
                    q = futures[f]
                    res = f.result() or []
                    for item in res:
                        cid = item.get("id")
                        if cid:
                            if cid not in self.results:
                                self.results[cid] = item
                            else:
                                for k in ("title", "type", "atv_kind", "url"):
                                    if not self.results[cid].get(k) and item.get(k):
                                        self.results[cid][k] = item.get(k)
                                self.results[cid]["source_query"] = q

                    done += 1
                    self.ui_status(f"AppleTV progress: {done}/{len(queries)} | unique={len(self.results)}")
                    self._log(f"{q} → {len(res)} (unique={len(self.results)})")

            self._log("")
            self._log(f"Apple TV DONE. Unique titles (this scan): {len(self.results)}")

            items_list = list(self.results.values())
            self.db.bulk_upsert(items_list, storefront_id=self._storefront_id_resolved)
            self._log(f"DB upsert: {len(items_list)} items (dedup by atv_id).")

            self.after(0, self.refresh_results_view)
            self.after(0, self.load_db_view)
            self.after(0, lambda: self.nb.select(0))
            self.after(0, lambda: self.export_btn.config(state="normal"))

            has_tv = any(it.get("atv_kind") == "tv" for it in self.results.values())
            if has_tv:
                self.after(0, lambda: self.fetch_seasons_btn.config(state="normal"))

            tmdb_enabled = bool(self.tmdb_enable_var.get())
            tmdb_key = (self.tmdb_key_entry.get() or "").strip()
            if tmdb_enabled and tmdb_key:
                self.after(0, lambda: self.tmdb_btn.config(state="normal"))

            self.ui_status(f"DONE. Scan titles: {len(self.results)} | DB updated")
            self.running = False

        except Exception as e:
            self.running = False
            self.ui_status("Error")
            self._log(f"ERROR: {e}")

							   
					  
							   
    def fetch_seasons_html(self):
        if self.running:
            return
        if not self.results:
            messagebox.showwarning("Seasons", "Run a search first.")
            return

        tv_items = [it for it in self.results.values() if it.get("atv_kind") == "tv" and it.get("url")]
        if not tv_items:
            messagebox.showinfo("Seasons", "No TV shows in results.")
            return

        self.running = True
        self.fetch_seasons_btn.config(state="disabled")
        self.ui_status("Fetching seasons from Apple TV page HTML (best-effort)...")
        self.nb.select(2)

        threading.Thread(target=self._fetch_seasons_html_worker, args=(tv_items,), daemon=True).start()

    def _fetch_seasons_html_worker(self, tv_items: List[Dict]):
        try:
            workers = 6
            done = 0

            self._log("")
            self._log("== Seasons (HTML) ==")

            def job(item: Dict):
                url = item["url"]
                html = download_html(url, lang="it-IT")
                sc = extract_seasons_from_html(html)
                return item["id"], sc

            with ThreadPoolExecutor(max_workers=workers) as ex:
                futures = [ex.submit(job, it) for it in tv_items]
                for f in as_completed(futures):
                    show_id, sc = f.result()
                    if show_id in self.results:
                        self.results[show_id]["seasons_count"] = str(sc) if sc is not None else ""
                    done += 1
                    self.ui_status(f"Seasons HTML: {done}/{len(tv_items)}")

            self.db.bulk_upsert(list(self.results.values()), storefront_id=self._storefront_id_resolved)

            self._log("Seasons (HTML) DONE. (DB updated)")
            self.after(0, self.refresh_results_view)
            self.after(0, self.load_db_view)
            self.after(0, lambda: self.nb.select(0))
            self.after(0, lambda: self.fetch_seasons_btn.config(state="normal"))

            self.ui_status("DONE (Seasons HTML).")
            self.running = False

        except Exception as e:
            self.running = False
            self.after(0, lambda: self.fetch_seasons_btn.config(state="normal"))
            self.ui_status("Error")
            self._log(f"ERROR (seasons html): {e}")

							   
					 
							   
    def enrich_tmdb(self):
        if self.running:
            return
        if not self.results:
            messagebox.showwarning("TMDB", "Run a search first.")
            return

        if not bool(self.tmdb_enable_var.get()):
            messagebox.showinfo("TMDB", "TMDB is disabled.")
            return

        key = (self.tmdb_key_entry.get() or "").strip()
        if not key:
            messagebox.showwarning("TMDB", "No TMDB API key provided.")
            return

        lang = (self.tmdb_lang_entry.get() or "en-US").strip()
        rps = float(self.tmdb_rps.get())
        self.tmdb = TMDBClient(api_key=key, rps=rps, language=lang)

        workers = int(self.tmdb_workers.get())
        thr = float(self.tmdb_thr.get())

        self.running = True
        self.tmdb_btn.config(state="disabled")
        self.ui_status("TMDB enrichment running...")
        self.nb.select(2)

        threading.Thread(target=self._tmdb_worker, args=(workers, thr), daemon=True).start()

    def _tmdb_worker(self, workers: int, thr: float):
        try:
            self._log("")
            self._log("== TMDB enrichment ==")

            items_list = list(self.results.values())

            def job(item: Dict):
                atv_kind = item.get("atv_kind", "")
                title = item.get("title", "")
                if not atv_kind or not title:
                    return item.get("id"), {}
                enrich = self.tmdb.enrich_one(atv_kind, title) or {}
                return item.get("id"), enrich

            done = 0
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futures = [ex.submit(job, it) for it in items_list]
                for f in as_completed(futures):
                    atv_id, enrich = f.result()
                    if atv_id and atv_id in self.results and enrich:
                        self.results[atv_id].update(enrich)

																  
                        try:
                            conf = float(self.results[atv_id].get("tmdb_confidence") or 0.0)
                        except Exception:
                            conf = 0.0
                        if conf < thr:
                            self._log(
                                f"LOW CONF (<{thr}): {self.results[atv_id].get('title')} -> "
                                f"{self.results[atv_id].get('tmdb_title')} [{conf:.3f}]"
                            )

                    done += 1
                    if done % 25 == 0 or done == len(items_list):
                        self.ui_status(f"TMDB: {done}/{len(items_list)}")

            self.db.bulk_upsert(list(self.results.values()), storefront_id=self._storefront_id_resolved)

            self._log("TMDB enrichment DONE. (DB updated)")
            self.after(0, self.refresh_results_view)
            self.after(0, self.load_db_view)
            self.after(0, lambda: self.nb.select(0))
            self.after(0, lambda: self.tmdb_btn.config(state="normal"))

            self.ui_status("DONE (TMDB enrichment).")
            self.running = False

        except Exception as e:
            self.running = False
            self.after(0, lambda: self.tmdb_btn.config(state="normal"))
            self.ui_status("Error")
            self._log(f"ERROR (tmdb): {e}")

							   
			
							   
                               
    def export_html_results(self):
        if not self.results:
            messagebox.showwarning("Export", "No results to export.")
            return

        path = filedialog.asksaveasfilename(
            defaultextension=".html",
            filetypes=[("HTML", "*.html")],
        )
        if not path:
            return

        rows = []
        idx = 0

        for it in self.results.values():
            idx += 1
            rows.append({
                "#": idx,
                "Title": it.get("title", ""),
                "Kind": it.get("atv_kind", ""),
                "Type": it.get("type", ""),
                "Seasons": it.get("seasons_count", ""),
                "TMDB ID": it.get("tmdb_id", ""),
                "TMDB Title": it.get("tmdb_title", ""),
                "Year": it.get("tmdb_year", ""),
                "Genres": it.get("tmdb_genres", ""),
                "URL": it.get("url", ""),
            })

        html = """<!DOCTYPE html>
    <html>
    <head>
    <meta charset="utf-8">
    <title>Apple TV Results</title>
    <style>
    body { font-family: Arial, sans-serif; }
    table { border-collapse: collapse; width: 100%; }
    th, td { border: 1px solid #ccc; padding: 6px 8px; text-align: left; }
    th { background: #f0f0f0; }
    tr:nth-child(even) { background: #fafafa; }
    </style>
    </head>
    <body>
    <h2>Apple TV Results</h2>
    <table>
    <thead>
    <tr>
    """

        for k in rows[0].keys():
            html += f"<th>{k}</th>"
        html += "</tr></thead><tbody>"

        for r in rows:
            html += "<tr>"
            for v in r.values():
                html += f"<td>{str(v)}</td>"
            html += "</tr>"

        html += "</tbody></table></body></html>"

        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(html)
            messagebox.showinfo("Export", "HTML exported successfully.")
        except Exception as e:
            messagebox.showerror("Export error", str(e))
            
    def export_tsv_results(self):
        if not self.results:
            messagebox.showwarning("Export", "No results to export.")
            return

        path = filedialog.asksaveasfilename(
            defaultextension=".tsv",
            filetypes=[("TSV", "*.tsv")],
        )
        if not path:
            return

        headers = ["#", "Title", "Kind", "Type", "Seasons",
                   "TMDB ID", "TMDB Title", "Year", "Genres", "URL"]

        try:
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write("\t".join(headers) + "\n")
                for i, it in enumerate(self.results.values(), start=1):
                    row = [
                        str(i),
                        it.get("title",""),
                        it.get("atv_kind",""),
                        it.get("type",""),
                        it.get("seasons_count",""),
                        it.get("tmdb_id",""),
                        it.get("tmdb_title",""),
                        it.get("tmdb_year",""),
                        it.get("tmdb_genres",""),
                        it.get("url",""),
                    ]
                    f.write("\t".join(row) + "\n")

            messagebox.showinfo("Export", "TSV exported successfully.")
        except Exception as e:
            messagebox.showerror("Export error", str(e))

    def export_csv(self):
        if not self.results:
            messagebox.showwarning("Export", "No current scan results to export.")
            return

        path = filedialog.asksaveasfilename(
            defaultextension=".csv",
            filetypes=[("CSV", "*.csv")],
        )
        if not path:
            return

        cols = [
            "id", "title", "type", "atv_kind", "url",
            "seasons_count",
            "tmdb_id", "tmdb_type", "tmdb_title", "tmdb_year", "tmdb_confidence",
            "tmdb_genres", "tmdb_vote_avg", "tmdb_vote_count", "tmdb_popularity",
        ]

        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for v in self.results.values():
                row = {k: v.get(k, "") for k in cols}
                w.writerow(row)

        messagebox.showinfo("Export", "CSV saved successfully.")

    def destroy(self):
        try:
            if self.db:
                self.db.close()
        except Exception:
            pass
        super().destroy()


if __name__ == "__main__":
    app = ATVGui()
    app.mainloop()
