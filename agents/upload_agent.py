"""
Upload Agent
------------
Purpose: Take the final videos (assets/final_videos/), the SEO metadata
(database/seo.json), and the thumbnail (assets/thumbnails/) and upload them
to YouTube using OAuth (not a plain API key, since this acts on your behalf).

First run: opens a browser window asking you to log in and grant permission.
After that, a token file is saved so future runs are fully automatic (no
browser popup) until the token expires or is revoked.

SAFETY DEFAULT: videos are uploaded as "private" by default (see
UPLOAD_PRIVACY_STATUS in .env) so nothing goes live without you reviewing it
first in YouTube Studio. Change to "public" once you trust the pipeline.

Requires: google-auth-oauthlib, google-api-python-client (already installed),
and client_secret.json in the project root (see setup instructions).

Run standalone for testing:
    python agents/upload_agent.py
"""

import os
import sys
import subprocess
from pathlib import Path
from _content_guard import (append_record, exclusive, file_sha256, fingerprint,
                            normalize_title, read_proof, validate_seo)
import time
import pickle
import datetime
from _pipeline_utils import safe_run
from _content_guard import build_upload_plan, load_history, latest as load_latest
from dotenv import load_dotenv
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

PROJECT_ROOT = os.path.join(os.path.dirname(__file__), "..")
CLIENT_SECRETS_FILE = os.path.join(PROJECT_ROOT, "client_secret.json")
TOKEN_FILE = os.path.join(PROJECT_ROOT, "token.pickle")

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

SCRIPTS_DB_PATH = os.path.join(PROJECT_ROOT, "database", "scripts.json")
SEO_DB_PATH = os.path.join(PROJECT_ROOT, "database", "seo.json")
UPLOADS_DB_PATH = os.path.join(PROJECT_ROOT, "database", "uploads.json")
QA_DB_PATH = os.path.join(PROJECT_ROOT, "database", "qa_reports.json")
FINAL_VIDEOS_DIR = os.path.join(PROJECT_ROOT, "assets", "final_videos")
THUMBNAIL_PATH = os.path.join(PROJECT_ROOT, "assets", "thumbnails", "latest_thumbnail.jpg")

PRIVACY_STATUS = os.getenv("UPLOAD_PRIVACY_STATUS") or "private"  # private / unlisted / public
CATEGORY_ID = os.getenv("UPLOAD_CATEGORY_ID", "24")  # 24 = Entertainment
MADE_FOR_KIDS = os.getenv("UPLOAD_MADE_FOR_KIDS", "false").lower() == "true"


STATE_PATH = Path(PROJECT_ROOT) / 'database/publish_state.json'


def checkpoint():
    """Persist before sending bytes. A failed push must stop a hosted upload."""
    if os.getenv('GITHUB_ACTIONS') != 'true':
        return
    if os.environ.get('GITHUB_REF') != 'refs/heads/main':
        raise RuntimeError('Publishing requires the main branch.')
    def git(*args):
        subprocess.run(['git', *args], cwd=PROJECT_ROOT, check=True, timeout=90)
    git('add', '--', 'database/publish_state.json', 'database/uploads.json')
    git('-c', 'user.name=YouTube Automation Bot', '-c', 'user.email=actions@github.com',
        'commit', '-m', 'Checkpoint upload progress [skip ci]', '--',
        'database/publish_state.json', 'database/uploads.json')
    git('pull', '--rebase', '--autostash', 'origin', 'main')
    git('push', 'origin', 'HEAD:main')


def remember(row, status, **data):
    row.update(status=status, updated=datetime.datetime.now(datetime.timezone.utc).isoformat(), **data)
    append_record(STATE_PATH, dict(row))
    checkpoint()


def identity(item, scripts):
    fmt = item['format']
    return dict(key=fingerprint([fmt, scripts['timestamp'], item['video_sha256']]),
                format=fmt, run_id=scripts['run_id'], script_timestamp=scripts['timestamp'],
                script_hash=fingerprint(scripts[fmt + '_script']), video_sha256=item['video_sha256'],
                title_hash=fingerprint(normalize_title(item['title'])))


def states():
    return {row['key']: row for row in load_history(STATE_PATH)}


def check_pending(plan, scripts):
    rows = list(states().values())
    for item in plan:
        current = identity(item, scripts)
        for row in rows:
            if row['format'] != item['format']:
                continue
            if any(row[k] == current[k] for k in ('run_id', 'script_hash', 'video_sha256', 'title_hash')):
                raise RuntimeError('Upload already attempted. Reconcile before retry: ' + row['key'])


def set_thumbnail(youtube, row, path):
    if file_sha256(path) != row['thumbnail_hash']:
        raise ValueError('Thumbnail changed since upload.')
    youtube.thumbnails().set(videoId=row['video_id'], media_body=MediaFileUpload(str(path))).execute()
    remember(row, 'complete')


def reconcile(key, video_id):
    """Explicit recovery only. Verify the owner's remote ID instead of guessing by title."""
    from _shorts_feedback import CHANNEL_ID
    row = states()[key]
    if row.get('video_id', video_id) != video_id:
        raise ValueError('Remote ID does not match the saved upload response.')
    with (Path(PROJECT_ROOT) / 'token_analytics.pickle').open('rb') as source:
        read_only = build('youtube', 'v3', credentials=pickle.load(source), cache_discovery=False)
    result = read_only.videos().list(part='snippet', id=video_id).execute()['items']
    if len(result) != 1 or result[0]['snippet']['channelId'] != CHANNEL_ID:
        raise ValueError('Wrong channel or inaccessible video.')
    title = result[0]['snippet']['title']
    if fingerprint(normalize_title(title)) != row['title_hash']:
        raise ValueError('Title mismatch. Manual review required.')
    history = load_history(UPLOADS_DB_PATH)
    if any(r.get('video_id') == video_id and r.get('video_sha256') != row['video_sha256'] for r in history):
        raise ValueError('ID already linked to a different artifact.')
    if not any(r.get('video_id') == video_id for r in history):
        log_upload(video_id, 'https://www.youtube.com/watch?v=' + video_id, row['format'],
                   title, {}, row['video_sha256'], row['script_timestamp'])
    if row['status'] != 'complete':
        remember(row, 'thumbnail_pending' if row.get('thumbnail_hash') else 'complete', video_id=video_id)


def get_authenticated_service():
    if not os.path.exists(CLIENT_SECRETS_FILE):
        raise FileNotFoundError(
            f"{CLIENT_SECRETS_FILE} not found. Follow the OAuth setup steps to create it first."
        )

    creds = None
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE, "rb") as token:
            creds = pickle.load(token)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            print("[Upload Agent] No saved login found -- opening browser for one-time authorization...")
            flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRETS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)

        with open(TOKEN_FILE, "wb") as token:
            pickle.dump(creds, token)

    return build("youtube", "v3", credentials=creds)


def upload_video(youtube, video_path, title, description, tags):
    if not os.path.exists(video_path):
        raise FileNotFoundError(f"Video file not found: {video_path}")

    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "tags": tags,
            "categoryId": CATEGORY_ID,
        },
        "status": {
            "privacyStatus": PRIVACY_STATUS,
            "selfDeclaredMadeForKids": MADE_FOR_KIDS,
        },
    }

    # Upload in 5MB chunks (not the whole file in one shot) so a network drop
    # only loses one chunk -- the resumable upload picks back up from there.
    media = MediaFileUpload(video_path, chunksize=5 * 1024 * 1024, resumable=True, mimetype="video/mp4")

    print(f"[Upload Agent] Uploading \"{title}\" ({os.path.basename(video_path)})...")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    consecutive_errors = 0
    max_consecutive_errors = 8

    while response is None:
        try:
            status, response = request.next_chunk(num_retries=5)
            consecutive_errors = 0
            if status:
                print(f"[Upload Agent]   {int(status.progress() * 100)}% uploaded...")
        except Exception as e:
            if getattr(getattr(e, 'resp', None), 'status', 500) not in (408, 429, 500, 502, 503, 504):
                raise RuntimeError('Upload rejected. Check the pending intent.') from None
            consecutive_errors += 1
            if consecutive_errors > max_consecutive_errors:
                raise RuntimeError(
                    f"Upload failed after {max_consecutive_errors} consecutive chunk retries"
                ) from e
            wait_seconds = min(5 * consecutive_errors, 60)
            print(f"[Upload Agent] Network hiccup on chunk upload. "
                  f"Retrying in {wait_seconds}s ({consecutive_errors}/{max_consecutive_errors})...")
            time.sleep(wait_seconds)

    video_id = response["id"]
    return video_id, f"https://www.youtube.com/watch?v={video_id}"


def log_upload(video_id, video_url, video_format, title, topic_info, video_sha256, script_timestamp):
    os.makedirs(os.path.dirname(UPLOADS_DB_PATH), exist_ok=True)
    record = {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "video_id": video_id,
        "video_url": video_url,
        "format": video_format,
        "title": title,
        "topic": topic_info.get("chosen_topic"),
        "topic_id": topic_info.get("topic_id"), "run_id": topic_info.get("run_id"),
        "pillar": topic_info.get("pillar"), "hook_style": topic_info.get("hook_style"),
        "experiment": topic_info.get("experiment") if video_format == "short" else None,
        "unique_angle": topic_info.get("unique_angle"),
        "video_sha256": video_sha256,
        "script_timestamp": script_timestamp,
    }

    append_record(UPLOADS_DB_PATH, record)


def run():
    seo_record = load_latest(SEO_DB_PATH)
    scripts = load_latest(SCRIPTS_DB_PATH)
    qa = load_history(QA_DB_PATH)
    history = load_history(UPLOADS_DB_PATH)
    plan = build_upload_plan(PROJECT_ROOT, scripts, seo_record, qa[-1] if qa else {}, history)
    if not scripts.get('run_id') or not seo_record.get('formats'):
        raise ValueError('Regenerate legacy scripts and metadata before publishing.')
    if PRIVACY_STATUS not in ('private', 'unlisted', 'public'):
        raise ValueError('Invalid upload privacy.')
    if os.getenv('WILDFACTS_TEST') == '1' or os.getenv('PYTEST_CURRENT_TEST'):
        raise RuntimeError('Test execution blocked.')
    if not plan:
        return {}
    check_pending(plan, scripts)
    for item in plan:
        fmt = item['format']
        read_proof(PROJECT_ROOT, scripts, fmt, item['path'], 'render')
        if fmt == 'long':
            read_proof(PROJECT_ROOT, scripts, fmt, THUMBNAIL_PATH, 'thumbnail')
        validate_seo(item['seo'])
    youtube = get_authenticated_service()
    results = {}
    for item in plan:
        fmt, meta = item['format'], item['seo']
        row = identity(item, scripts)
        if fmt == 'long':
            row['thumbnail_hash'] = file_sha256(THUMBNAIL_PATH)
        hashtags = [h for h in meta['hashtags'] if h.lower() != '#shorts']
        if fmt == 'short':
            hashtags.append('#Shorts')
        description = meta['description'].strip() + '\n\n' + ' '.join(hashtags)
        if len(description.encode('utf-8')) > 5000:
            raise ValueError('Description exceeds byte limit.')
        remember(row, 'intent')
        if file_sha256(item['path']) != item['video_sha256']:
            raise ValueError('Video changed since QA.')
        video_id, video_url = upload_video(youtube, item['path'], item['title'], description, meta['tags'])
        remember(row, 'accepted', video_id=video_id)
        log_upload(video_id, video_url, fmt, item['title'], scripts['topic'],
                   item['video_sha256'], scripts['timestamp'])
        remember(row, 'thumbnail_pending' if fmt == 'long' else 'complete')
        if fmt == 'long':
            set_thumbnail(youtube, row, THUMBNAIL_PATH)
        results[fmt] = video_url
    return results


def main():
    if sys.argv[1:] == ['--preflight']:
        run_id = os.getenv('GITHUB_RUN_ID')
        if run_id and any(r['run_id'] == run_id for r in states().values()):
            raise RuntimeError('This workflow already attempted publication. Reconcile by format.')
        return
    with exclusive(str(STATE_PATH) + '.publishing'):
        if sys.argv[1:2] == ['--reconcile'] and len(sys.argv) == 4:
            return reconcile(*sys.argv[2:])
        if sys.argv[1:2] == ['--retry-thumbnail'] and len(sys.argv) == 3:
            row = states()[sys.argv[2]]
            if row['status'] != 'thumbnail_pending':
                raise ValueError('No pending thumbnail.')
            return set_thumbnail(get_authenticated_service(), row, THUMBNAIL_PATH)
        if len(sys.argv) != 1:
            raise ValueError('Unknown arguments. No upload attempted.')
        return run()


if __name__ == '__main__':
    safe_run(main, "Upload Agent")
