# Apple TV Catalog (GUI + SQLite + TMDB + HTML Export)

A Python Tkinter GUI that searches Apple TV, persists results to a SQLite catalog,
optionally enriches entries via TMDB and exports interactive HTML/CSV/TSV.

Features
 - Apple TV multi-query search (rate-limited, concurrent)
 - Persistent SQLite DB with upsert/dedup by Apple TV content id
 - Best-effort seasons extraction from Apple TV page HTML
 - Optional TMDB enrichment (stores confidence in DB)
 - Export full DB to interactive HTML with client-side search/filter/sort

Requirements
 - Python 3.9+
 - See `requirements.txt` (install with pip)

Running
1. Install dependencies:

```bash
pip install -r requirements.txt
```

2. Run the GUI:

```bash
python atv2.py
```

Notes
 - `tkinter` is included with standard Python on Windows.
 - Use the DB buttons to open/create the SQLite catalog; configuration is saved to the DB.

Environment variables
 - `ATV_UTSCF` and `ATV_UTSK`: override the Apple TV API tokens if needed. You can place them in a `.env` file in the project root.

