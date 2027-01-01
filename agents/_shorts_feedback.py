"""Rank public Short titles using the channel's private, recent Analytics."""

import datetime as dt
import json
import pickle
import re
from pathlib import Path

import httplib2
from google.auth.exceptions import GoogleAuthError
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from _content_guard import load_history, normalize_title


ROOT = Path(__file__).resolve().parents[1]
REPORT_PATH = ROOT / "reports" / "private" / "channel_analytics.json"
CHANNEL_ID = "UCuTo_47D9JNduAByXvR4utg"
SIGNALS = []  # Memory only. Numerical performance never enters public history or prompts.
SHORT_LABEL = re.compile(r"(?<!\w)#shorts\b", re.IGNORECASE)
REPORT_SHORT_FORMATS = {"short_pipeline_label", "shorts_title_label", "shorts_confirmed_by_analytics"}


def rank_titles(examples):
    """Return titles only. Private counts stay inside this process."""
    ranked = sorted(
        examples, key=lambda item: (item[2], item[1]), reverse=True,
    )
    titles = {}
    for title, attention, subscribers in ranked:
        if title and attention >= 25:
            titles.setdefault(normalize_title(title), title)
        if len(titles) == 6:
            break
    return list(titles.values())


def report_titles(path, today):
    with path.open(encoding="utf-8") as report_file:
        report = json.load(report_file)
    through = dt.date.fromisoformat(report["coverage"]["latest_channel_day_returned"])
    if report["channel"]["id"] != CHANNEL_ID or not 0 <= (today - through).days <= 7:
        return []
    examples = []
    for video in report["videos"].values():
        if video["privacy"] != "public" or video["format"] not in REPORT_SHORT_FORMATS:
            continue
        metrics = video["analytics"]["last_28_days"]
        if not metrics:
            continue
        attention = metrics.get("engagedViews")
        if attention is None:
            attention = metrics.get("views", 0)
        examples.append((video["title"], attention, metrics.get("subscribersGained") or 0))
        SIGNALS.append((video["title"], attention, metrics.get("subscribersGained") or 0,
                        metrics.get("averageViewPercentage")))
    return rank_titles(examples)


def cloud_titles(today):
    # Workflows already restore this read-only OAuth credential. Never launch
    # an interactive login during topic selection.
    with (ROOT / "token_analytics.pickle").open("rb") as saved_token:
        credential = pickle.load(saved_token)
    transport = AuthorizedHttp(credential, http=httplib2.Http(timeout=15))
    analytics = build("youtubeAnalytics", "v2", http=transport, cache_discovery=False)
    through = today - dt.timedelta(days=3)
    query = {
        "ids": f"channel=={CHANNEL_ID}",
        "startDate": (through - dt.timedelta(days=27)).isoformat(),
        "endDate": through.isoformat(),
        "dimensions": "video",
        "maxResults": 50,
    }
    try:
        response = analytics.reports().query(
            **query, metrics="engagedViews,subscribersGained,averageViewPercentage", sort="-engagedViews",
        ).execute()
    except HttpError as error:
        if error.resp.status != 400:
            raise
        response = analytics.reports().query(
            **query, metrics="views,subscribersGained", sort="-views",
        ).execute()
    metrics = {row[0]: row[1:] for row in response.get('rows', [])}
    if not metrics:
        return []

    youtube = build("youtube", "v3", http=transport, cache_discovery=False)
    response = youtube.videos().list(
        part="snippet,status", id=",".join(metrics),
    ).execute()
    known_shorts = {
        row.get("video_id") for row in load_history(ROOT / "database" / "uploads.json")
        if row.get("format") == "short"
    }
    examples = []
    for video in response.get("items", []):
        video_id = video["id"]
        title = video["snippet"]["title"]
        if (video["snippet"]["channelId"] == CHANNEL_ID
                and video["status"].get("privacyStatus") == "public"
                and (video_id in known_shorts or SHORT_LABEL.search(title))):
            attention, gained, *apv = metrics[video_id]
            examples.append((title, attention, gained))
            SIGNALS.append((title, attention, gained, apv[0] if apv else None))
    return rank_titles(examples)


def load_short_examples():
    SIGNALS.clear()
    today = dt.datetime.now(dt.timezone.utc).date()
    try:
        titles = report_titles(REPORT_PATH, today)
        if titles:
            return titles
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        return cloud_titles(today)
    except (OSError, EOFError, pickle.UnpicklingError, GoogleAuthError,
            httplib2.HttpLib2Error, HttpError, ValueError):
        print("[Topic Agent] Recent channel Analytics unavailable; continuing with trend and upload history.")
        return []
