#!/usr/bin/env python3
"""Download a small daily snapshot of NaRezka's TMDB catalog categories."""

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, parse_qsl
from urllib.request import Request, urlopen

TOKEN = os.environ.get("TMDB_READ_ACCESS_TOKEN", "").strip()
if not TOKEN:
    sys.exit("Missing TMDB_READ_ACCESS_TOKEN secret.")

BASE_URL = "https://api.themoviedb.org/3"
OUTPUT_DIR = Path("catalog")
POSTER_BASE_URL = "https://image.tmdb.org/t/p/w500"
POSTER_DIR = OUTPUT_DIR / "posters"
PAGES_PER_CATEGORY = 20

CATEGORIES = {
    "trending": "trending/all/week",
    "new-releases": "movie/now_playing",
    "popular": "movie/popular",
    "anime": "discover/tv?with_genres=16&with_original_language=ja&sort_by=popularity.desc",
}


def fetch_json(path: str, page: int) -> dict:
    endpoint, _, embedded_query = path.partition("?")
    params = dict(parse_qsl(embedded_query)) if embedded_query else {}
    params["page"] = str(page)
    params["language"] = "ru-RU"
    url = f"{BASE_URL}/{endpoint}?{urlencode(params)}"
    request = Request(url, headers={
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json",
        "User-Agent": "NaRezka-Catalog-Updater/1.0",
    })
    last_error = None
    for attempt in range(3):
        try:
            with urlopen(request, timeout=35) as response:
                if response.status != 200:
                    raise RuntimeError(f"TMDB returned HTTP {response.status}")
                data = json.loads(response.read().decode("utf-8"))
                if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                    raise RuntimeError(f"Unexpected TMDB response for {path}")
                return data
        except (HTTPError, URLError, TimeoutError, RuntimeError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"Could not fetch {path}, page {page}: {last_error}")



def download_posters() -> None:
    """Mirror every poster used by the current JSON pages to GitHub Pages."""
    POSTER_DIR.mkdir(parents=True, exist_ok=True)
    poster_paths = set()

    for json_file in OUTPUT_DIR.glob("*/page-*.json"):
        try:
            data = json.loads(json_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"WARNING: cannot read {json_file}: {exc}")
            continue
        for item in data.get("results", []):
            poster_path = item.get("poster_path")
            if isinstance(poster_path, str) and poster_path.startswith("/"):
                poster_paths.add(poster_path)

    downloaded = 0
    failed = 0
    for poster_path in sorted(poster_paths):
        filename = poster_path.rsplit("/", 1)[-1]
        destination = POSTER_DIR / filename
        if destination.exists() and destination.stat().st_size > 0:
            continue

        request = Request(f"{POSTER_BASE_URL}{poster_path}", headers={
            "User-Agent": "NaRezka-Catalog-Updater/1.0",
            "Accept": "image/*",
        })
        last_error = None
        for attempt in range(3):
            try:
                with urlopen(request, timeout=35) as response:
                    content_type = response.headers.get("Content-Type", "")
                    image_data = response.read()
                    if response.status != 200 or not content_type.startswith("image/") or not image_data:
                        raise RuntimeError(f"Unexpected poster response: HTTP {response.status}, {content_type}")
                    destination.write_bytes(image_data)
                    downloaded += 1
                    print(f"Downloaded poster {filename}: {len(image_data)} bytes")
                    last_error = None
                    break
            except (HTTPError, URLError, TimeoutError, RuntimeError, OSError) as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
        if last_error is not None:
            failed += 1
            print(f"WARNING: could not download poster {poster_path}: {last_error}")

    print(f"Poster mirror complete: {downloaded} downloaded, {len(poster_paths) - downloaded - failed} already present, {failed} failed.")

def main() -> None:
    updated_at = datetime.now(timezone.utc).isoformat()
    for slug, path in CATEGORIES.items():
        category_dir = OUTPUT_DIR / slug
        category_dir.mkdir(parents=True, exist_ok=True)
        for page in range(1, PAGES_PER_CATEGORY + 1):
            data = fetch_json(path, page)
            data["_narezka"] = {
                "category": slug,
                "page": page,
                "updated_at": updated_at,
                "source": "TMDB",
            }
            destination = category_dir / f"page-{page}.json"
            destination.write_text(
                json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            print(f"Updated {destination}: {len(data['results'])} items")

    download_posters()

    manifest = {
        "updated_at": updated_at,
        "pages_per_category": PAGES_PER_CATEGORY,
        "categories": list(CATEGORIES.keys()),
    }
    (OUTPUT_DIR / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print("Catalog update completed successfully.")


if __name__ == "__main__":
    main()
