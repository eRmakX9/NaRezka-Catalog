#!/usr/bin/env python3
"""Download a small daily snapshot of NaRezka's TMDB catalog categories."""

import json
import os
import sys
import time
import re
from concurrent.futures import ThreadPoolExecutor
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
RELATED_DIR = OUTPUT_DIR / "related"
RELATED_POSTER_DIR = OUTPUT_DIR / "related-posters"
RELATED_CACHE_SECONDS = 7 * 86400
PAGES_PER_CATEGORY = 20

CATEGORIES = {
    "trending": "trending/all/week",
    "new-releases": "movie/now_playing",
    "popular": "movie/popular",
    "anime": "discover/tv?with_genres=16&with_original_language=ja&sort_by=popularity.desc",
}


def fetch_json(path: str, page: int | None = None, *, require_results: bool = True) -> dict:
    endpoint, _, embedded_query = path.partition("?")
    params = dict(parse_qsl(embedded_query)) if embedded_query else {}
    if page is not None:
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
                if not isinstance(data, dict) or (require_results and not isinstance(data.get("results"), list)):
                    raise RuntimeError(f"Unexpected TMDB response for {path}")
                return data
        except (HTTPError, URLError, TimeoutError, RuntimeError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"Could not fetch {path}, page {page}: {last_error}")



def media_key(item: dict) -> str:
    media = item.get("media_type") or ("tv" if "first_air_date" in item else "movie")
    return f"{media}_{item.get('id', 0)}" if media in ("movie", "tv") and item.get("id") else ""


def title_of(item: dict) -> str:
    return item.get("title") or item.get("name") or ""


def title_words(title: str) -> list[str]:
    return re.findall(r"[^\W_]+", title.casefold())


def same_series(a: str, b: str) -> bool:
    # A single common word is not sufficient evidence of a franchise.
    x, y = title_words(a), title_words(b)
    if not x or not y:
        return False
    if x == y:
        return len(x) >= 2
    short, long = sorted((x, y), key=len)
    return len(short) >= 2 and long[:len(short)] == short


def collection_label(name: str) -> str:
    return re.sub(r"\s*(?:\([^)]*(?:коллекц|collection)[^)]*\)|[-–:]?\s*(?:коллекция|collection))\s*$", "", name, flags=re.I).strip()


def compact(item: dict, media: str | None = None) -> dict:
    item = dict(item)
    if media:
        item["media_type"] = media
    return {k: item[k] for k in (
        "id", "media_type", "title", "name", "original_title", "original_name",
        "release_date", "first_air_date", "overview", "original_language",
        "poster_path", "vote_average", "genre_ids"
    ) if k in item}


def optional_json(path: str, **kwargs) -> dict:
    try:
        return fetch_json(path, **kwargs)
    except Exception as exc:
        print(f"WARNING: {path}: {exc}")
        return {}


def update_related(item: dict) -> None:
    key = media_key(item)
    if not key:
        return
    destination = RELATED_DIR / f"{key}.json"
    if destination.exists() and time.time() - destination.stat().st_mtime < RELATED_CACHE_SECONDS:
        # Git checkout resets mtimes: use the embedded UTC timestamp instead.
        try:
            previous = json.loads(destination.read_text(encoding="utf-8"))
            age = time.time() - datetime.fromisoformat(previous["updated_at"]).timestamp()
            if 0 <= age < RELATED_CACHE_SECONDS:
                return
        except (OSError, ValueError, KeyError, TypeError):
            pass
    media, ident = key.split("_", 1)
    data = fetch_json(f"{media}/{ident}?append_to_response=recommendations,similar", require_results=False)
    current = compact({**item, **data}, media)
    recommendations = [
        compact(candidate, media) for endpoint in ("recommendations", "similar")
        for candidate in data.get(endpoint, {}).get("results", [])
        if isinstance(candidate, dict) and candidate.get("id")
    ]
    parts = {}
    label = ""
    if media == "movie":
        collection = data.get("belongs_to_collection") or {}
        if collection.get("id"):
            group = fetch_json(f"collection/{collection['id']}", require_results=False)
            label = collection_label(group.get("name") or collection.get("name") or "")
            for part in group.get("parts", []):
                part = compact(part, "movie")
                if media_key(part):
                    parts[media_key(part)] = part
    # Discover explicitly matching named spin-offs and separately listed sequels.
    # Do not mistake every recommendation for a franchise member.
    title = title_of(current)
    original = current.get("original_title") or current.get("original_name") or ""
    if label and len(title_words(label)) >= 2:
        query = urlencode({"query": label, "include_adult": "false"})
        search = optional_json(f"search/multi?{query}", page=1)
        for candidate in search.get("results", []):
            if media_key(candidate) and same_series(label, title_of(candidate)):
                candidate = compact(candidate)
                parts[media_key(candidate)] = candidate
    for candidate in recommendations:
        if same_series(title, title_of(candidate)) or same_series(
            original, candidate.get("original_title") or candidate.get("original_name") or ""
        ) or (label and same_series(label, title_of(candidate))):
            parts[media_key(candidate)] = candidate
    parts[key] = current
    if len(parts) < 2:
        parts.clear()
        label = ""
    elif not label:
        # Only use a title-based label when the source has no named collection.
        label = title
    seen = set(parts) | {key}
    suggested = []
    for candidate in recommendations:
        candidate_key = media_key(candidate)
        if candidate_key and candidate_key not in seen:
            seen.add(candidate_key)
            suggested.append(candidate)
        if len(suggested) >= 12:
            break
    result = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "franchise": label,
        "parts": list(parts.values()),
        "recommendations": suggested,
    }
    destination.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")


def update_related_catalog() -> None:
    RELATED_DIR.mkdir(parents=True, exist_ok=True)
    titles = {}
    for page in OUTPUT_DIR.glob("*/page-*.json"):
        for item in json.loads(page.read_text(encoding="utf-8")).get("results", []):
            if media_key(item):
                titles[media_key(item)] = item
    def safe_update(item: dict) -> None:
        try:
            update_related(item)
        except Exception as exc:
            print(f"WARNING: related data {media_key(item)}: {exc}")
    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(safe_update, titles.values()))
    print(f"Related data refresh complete: {len(titles)} catalog titles.")
    # Keep previously discovered titles available, but prune old snapshots.
    for file in RELATED_DIR.glob("*.json"):
        try:
            updated = json.loads(file.read_text(encoding="utf-8"))["updated_at"]
            if file.stem not in titles and time.time() - datetime.fromisoformat(updated).timestamp() > 30 * 86400:
                file.unlink()
        except (OSError, ValueError, KeyError, TypeError):
            continue


def mirror_related_posters() -> None:
    RELATED_POSTER_DIR.mkdir(parents=True, exist_ok=True)
    paths = set()
    for file in RELATED_DIR.glob("*.json"):
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
            for item in data.get("parts", []) + data.get("recommendations", []):
                path = item.get("poster_path")
                if isinstance(path, str) and path.startswith("/"):
                    paths.add(path)
        except (OSError, ValueError):
            continue
    def download(path: str) -> None:
        name = path.rsplit("/", 1)[-1]
        destination = RELATED_POSTER_DIR / name
        if destination.exists() and destination.stat().st_size:
            return
        try:
            request = Request(f"https://image.tmdb.org/t/p/w185{path}", headers={
                "User-Agent": "NaRezka-Catalog-Updater/1.0", "Accept": "image/*"})
            with urlopen(request, timeout=20) as response:
                if response.status == 200 and response.headers.get("Content-Type", "").startswith("image/"):
                    payload = response.read()
                    if payload:
                        destination.write_bytes(payload)
        except (OSError, HTTPError, URLError, TimeoutError) as exc:
            print(f"WARNING: related poster {name}: {exc}")
    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(download, sorted(paths)))
    # Bound the published thumbnail directory to the active related snapshots.
    active = {p.rsplit("/", 1)[-1] for p in paths}
    for file in RELATED_POSTER_DIR.iterdir():
        if file.is_file() and file.name not in active:
            file.unlink()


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
    update_related_catalog()
    mirror_related_posters()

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
