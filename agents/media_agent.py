"""Select distinct, attributable Pexels media and verify each shot before rendering."""

import os
import subprocess
from _content_guard import append_record, receipt, file_sha256, active_formats
from _pipeline_utils import safe_run
import re
import json
import time
import datetime
import requests
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

PEXELS_API_KEY = os.getenv("PEXELS_API_KEY")

SCRIPTS_DB_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "scripts.json")
MEDIA_DB_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "media.json")
MEDIA_DIR = os.path.join(os.path.dirname(__file__), "..", "assets", "media")


def load_latest_scripts():
    if not os.path.exists(SCRIPTS_DB_PATH):
        raise FileNotFoundError("No scripts.json found. Run script_agent.py first.")

    with open(SCRIPTS_DB_PATH, "r") as f:
        history = json.load(f)

    if not history:
        raise ValueError("scripts.json is empty. Run script_agent.py first.")

    return history[-1]


def clean_query(visual_suggestion, narration, anchor_keywords=None):
    """Turn a visual suggestion into a short, effective search query, always
    grounded with the topic's anchor keywords so results stay on-subject."""
    text = visual_suggestion or narration
    text = re.sub(r"[^A-Za-z0-9 ]", " ", text)
    words = text.split()

    anchor_keywords = anchor_keywords or []
    # Keep the anchor keywords first (guarantees relevance), then fill remaining
    # slots with words from the visual suggestion, capped at 6 words total.
    remaining_slots = max(6 - len(anchor_keywords), 2)
    section_words = [w for w in words if w.lower() not in [a.lower() for a in anchor_keywords]]
    query_words = anchor_keywords + section_words[:remaining_slots]
    return " ".join(query_words)


from functools import lru_cache
from pathlib import Path
from _media_checks import probe

ASSETS = {}
USED = set()


@lru_cache(maxsize=128)
def candidates(query, orientation, kind):
    if not PEXELS_API_KEY:
        raise ValueError('Pexels is not configured.')
    route = 'videos/search' if kind == 'video' else 'v1/search'
    for attempt in range(3):
        response = requests.get('https://api.pexels.com/' + route,
                                headers={'Authorization': PEXELS_API_KEY},
                                params={'query': query, 'orientation': orientation, 'per_page': 8},
                                timeout=30)
        if response.status_code not in (429, 500, 502, 503, 504):
            break
        time.sleep(3 * 2 ** attempt)
    response.raise_for_status()
    data = response.json()
    rows = []
    for obj in data[kind + 's']:
        if kind == 'video':
            choices = [c for c in obj['video_files'] if c.get('file_type') == 'video/mp4'
                       and min(c.get('width') or 0, c.get('height') or 0) >= 540]
            if not choices:
                continue
            url = min(choices, key=lambda c: abs(max(c['width'], c['height']) - 1920))['link']
            author = obj['user']['name']
        else:
            url, author = obj['src']['large2x'], obj['photographer']
        text = (obj.get('alt', '') + ' ' + obj['url']).lower().replace('-', ' ')
        score = sum(w in text for w in set(query.lower().split())) + min(obj.get('duration', 0), 12)/12
        ASSETS[url] = dict(asset_id=kind + ':' + str(obj['id']), creator=author, source=obj['url'],
                           license='https://www.pexels.com/license/', relevance=round(score, 2))
        rows.append((score, url))
    return [url for score, url in sorted(rows, reverse=True)]


def search_pexels_video(query, orientation='portrait'):
    return next((url for url in candidates(query, orientation, 'video')
                 if ASSETS[url]['asset_id'] not in USED), None)


def search_pexels_photo(query, orientation='portrait'):
    return next((url for url in candidates(query, orientation, 'photo')
                 if ASSETS[url]['asset_id'] not in USED), None)


def download_file(url, output_path, max_retries=4):
    """Download with retries -- network drops mid-download are common on flaky
    connections, especially for larger video files."""
    wait_seconds = 5
    last_error = None

    for attempt in range(1, max_retries + 1):
        try:
            response = requests.get(url, stream=True, timeout=60)
            response.raise_for_status()
            with open(output_path, "wb") as f:
                for chunk in response.iter_content(chunk_size=8192):
                    f.write(chunk)
            return  # success
        except requests.exceptions.RequestException as e:
            last_error = e
            if attempt < max_retries:
                print(f"[Media Agent] Download hiccup ({e}). Retrying in {wait_seconds}s "
                      f"({attempt}/{max_retries})...")
                time.sleep(wait_seconds)
                wait_seconds *= 2
            else:
                print(f"[Media Agent] Download failed after {max_retries} attempts: {e}")

    raise last_error


def fetch_media_for_script(script, script_type, orientation, anchor_keywords, *, record=None):
    directory = Path(MEDIA_DIR) / script_type
    directory.mkdir(parents=True, exist_ok=True)
    required = script.get('required_footage_queries', [])
    opening = script_type == 'short' and script.get('action_opening')
    manifest, used_urls, hashes = [], set(), set()
    for i, section in enumerate(script['sections'], 1):
        if opening and i == 2:
            manifest.append({**manifest[0], 'section': i, 'label': section['label'],
                             'zoom': 1.2, 'replay_of': 1})
            continue
        required_video = i == 1 or i <= len(required)
        if i <= len(required):
            query = required[i - 1]
        else:
            query = clean_query(section.get('visual_suggestion', ''), section.get('narration', ''),
                                [] if opening and i == 1 else anchor_keywords)
        options = [('video', orientation)]
        if orientation == 'portrait':
            options.append(('video', 'landscape'))
        if not required_video:
            options.append(('photo', orientation))
        found = False
        for kind, framing in options:
            search = search_pexels_video if kind == 'video' else search_pexels_photo
            for _ in range(3):
                url = search(query, orientation=framing)
                if not url or url in used_urls:
                    break
                used_urls.add(url)
                source = ASSETS.get(url, {})
                if source:
                    USED.add(source['asset_id'])
                dest = directory / ('section_%02d.%s' % (i, 'mp4' if kind == 'video' else 'jpg'))
                attempt = dest.with_name('pending_' + dest.name)
                item = dict(section=i, label=section['label'], query=query, type=kind,
                            file=str(dest), **source)
                try:
                    download_file(url, str(attempt))
                    if record is not None:
                        duration = probe(attempt, kind)
                        digest = file_sha256(attempt)
                        if digest in hashes or not source.get('creator'):
                            continue
                        hashes.add(digest)
                        attempt.replace(dest)
                        item['proof'] = receipt(record, script_type, dest, 'media')
                        item['seconds'] = duration
                    elif attempt.exists():
                        attempt.replace(dest)
                except (OSError, ValueError, requests.RequestException, subprocess.SubprocessError):
                    continue
                manifest.append(item)
                found = True
                break
            if found:
                break
        if not found:
            raise ValueError(f'No valid distinct footage for {script_type} section {i}.')
    return manifest


def run():
    from _vision import position_subjects
    record = load_latest_scripts()
    topic = record['topic']
    anchors = [topic['source_subject'].split('(')[0].strip()]
    output = dict(timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                  topic=topic, script_timestamp=record['timestamp'], short_media=[], long_media=[])
    for fmt in active_formats(record):
        script = record[fmt + '_script']
        items = fetch_media_for_script(script, fmt, 'portrait' if fmt == 'short' else 'landscape',
                                       anchors, record=record)
        position_subjects(script, items, topic['source_subject'])
        output[fmt + '_media'] = items
    append_record(MEDIA_DB_PATH, output)
    return output


if __name__ == '__main__':
    safe_run(run, 'Media Agent')
