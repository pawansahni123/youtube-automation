"""Save a private inventory and YouTube Analytics history for WildFactsDailyTV."""

import argparse
import json
import pickle
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from _content_guard import load_history, write_json_atomic


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "private" / "channel_analytics.json"
CHANNEL_ID = "UCuTo_47D9JNduAByXvR4utg"
VIDEO_METRICS = (
    "views", "estimatedMinutesWatched", "averageViewDuration", "averageViewPercentage",
    "likes", "comments", "shares", "subscribersGained", "subscribersLost",
)
HISTORY_FIELDS = (
    "public_view_count", "analytics_views", "engaged_views", "average_view_percentage",
)
HISTORY_DAYS = 60
RETENTION_REFRESH_DAYS = 28
SHORTS_LABEL = re.compile(r"(?<!\w)#shorts\b", re.IGNORECASE)


def execute(request):
    return request.execute(num_retries=2)


def read_channel(youtube):
    response = execute(youtube.channels().list(part="snippet,contentDetails,statistics", mine=True))
    for item in response.get("items", []):
        if item["id"] == CHANNEL_ID:
            return item
    raise RuntimeError("Saved OAuth login does not match WildFactsDailyTV.")


def batches(items, size=50):
    for offset in range(0, len(items), size):
        yield items[offset:offset + size]


def read_inventory(youtube, playlist_id):
    uploads = {}
    page_token = None
    while True:
        page = execute(youtube.playlistItems().list(
            part="contentDetails", playlistId=playlist_id, maxResults=50, pageToken=page_token,
        ))
        for item in page.get("items", []):
            details = item["contentDetails"]
            uploads[details["videoId"]] = details.get("videoPublishedAt")
        page_token = page.get("nextPageToken")
        if not page_token:
            break

    videos = {}
    for video_ids in batches(list(uploads)):
        page = execute(youtube.videos().list(
            part="snippet,contentDetails,statistics,status", id=",".join(video_ids),
        ))
        for item in page.get("items", []):
            snippet = item["snippet"]
            videos[item["id"]] = {
                "metadata_status": "available",
                "title": snippet["title"],
                "description": snippet.get("description", ""),
                "tags": snippet.get("tags", []),
                "published_at": snippet.get("publishedAt") or uploads[item["id"]],
                "duration": item["contentDetails"]["duration"],
                "privacy": item["status"]["privacyStatus"],
                "statistics": item.get("statistics", {}),
                "thumbnails": snippet.get("thumbnails", {}),
            }
    return {
        video_id: videos.get(video_id, {
            "metadata_status": "not_returned_by_api",
            "published_at": published_at,
        })
        for video_id, published_at in uploads.items()
    }


def query_rows(analytics, start, end, metrics, **options):
    response = execute(analytics.reports().query(
        ids=f"channel=={CHANNEL_ID}", startDate=start.isoformat(), endDate=end.isoformat(),
        metrics=",".join(metrics), **options,
    ))
    columns = [column["name"] for column in response["columnHeaders"]]
    return [dict(zip(columns, values)) for values in response.get("rows", [])]


def read_totals(analytics, video_batches, channel_start, recent_start, through):
    totals = {"lifetime": {}, "last_28_days": {}}
    engaged_status = "not_queried"
    for options in video_batches:
        for label, start in (("lifetime", channel_start), ("last_28_days", recent_start)):
            metrics = VIDEO_METRICS
            if engaged_status != "rejected_by_api":
                metrics += ("engagedViews",)
            try:
                rows = query_rows(analytics, start, through, metrics, **options)
            except HttpError as error:
                if error.resp.status != 400 or metrics == VIDEO_METRICS:
                    raise
                rows = query_rows(analytics, start, through, VIDEO_METRICS, **options)
                engaged_status = "rejected_by_api"
            else:
                if metrics != VIDEO_METRICS:
                    engaged_status = "available"
            for row in rows:
                totals[label][row.pop("video")] = row
    return totals, engaged_status


def read_shorts(analytics, video_batches, start, through):
    if not video_batches:
        return set(), "not_queried"
    shorts = set()
    page_size = 200
    for start_index in range(1, sum(batch["maxResults"] for batch in video_batches) + 1, page_size):
        try:
            rows = query_rows(
                analytics, start, through, ("views",), dimensions="video", sort="-views",
                filters="creatorContentType==SHORTS", maxResults=page_size, startIndex=start_index,
            )
        except HttpError as error:
            if error.resp.status != 400:
                raise
            return shorts, "rejected_by_api"
        page = {row["video"] for row in rows}
        if page and page <= shorts:
            return shorts, "pagination_incomplete"
        shorts.update(page)
        if len(rows) < page_size:
            break
    return shorts, "available"


def read_retention(analytics, videos, previous, channel_start, through, limit):
    previous_videos = previous.get("videos", {})
    pending = []
    for video_id, video in videos.items():
        retention = previous_videos.get(video_id, {}).get("retention")
        video["retention"] = retention
        published_at = video.get("published_at")
        if video.get("metadata_status") != "available" or not published_at:
            continue
        published = date.fromisoformat(published_at[:10])
        if published > through:
            continue
        if retention:
            checked_through = date.fromisoformat(retention.get("latest_attempt", retention)["through"])
            refresh_days = 3 if (through - published).days < 14 else RETENTION_REFRESH_DAYS
            if (through - checked_through).days < refresh_days:
                continue
        pending.append((video_id, published))

    # Refresh missing curves first and prioritize recent uploads within each group.
    pending.sort(key=lambda item: (
        videos[item[0]]["retention"] is not None,
        (videos[item[0]]["retention"] or {}).get("through", ""),
        -item[1].toordinal(),
    ))
    attempted = 0
    for video_id, published in pending[:limit]:
        try:
            rows = query_rows(
                analytics, max(channel_start, published - timedelta(days=1)), through,
                ("audienceWatchRatio",), dimensions="elapsedVideoTimeRatio", filters=f"video=={video_id}",
            )
        except HttpError as error:
            if error.resp.status not in (400, 404):
                raise
            status = "rejected_by_api"
            rows = []
        else:
            status = "available" if rows else "no_data_returned"
        old = videos[video_id]["retention"]
        attempted += 1
        if not rows and old and old["points"]:
            old["latest_attempt"] = {"through": through.isoformat(), "status": status}
            continue
        videos[video_id]["retention"] = {
            "through": through.isoformat(),
            "status": status,
            "points": [[row["elapsedVideoTimeRatio"], row["audienceWatchRatio"]] for row in rows],
        }
    return {"attempted": attempted, "due_after_run": len(pending) - attempted}


def history_for(previous, today, through, videos):
    oldest = (today - timedelta(days=HISTORY_DAYS - 1)).isoformat()
    history = {
        day: snapshot for day, snapshot in previous.get("history", {}).items()
        if oldest <= day <= today.isoformat()
    }
    daily = {}
    for video_id, video in videos.items():
        lifetime = video["analytics"]["lifetime"] or {}
        public_views = video.get("statistics", {}).get("viewCount")
        daily[video_id] = [
            int(public_views) if public_views is not None else None,
            lifetime.get("views"), lifetime.get("engagedViews"), lifetime.get("averageViewPercentage"),
        ]
    history[today.isoformat()] = {"analytics_through": through.isoformat(), "videos": daily}
    return history


def collect(youtube, analytics, previous, now, retention_limit, upload_history=(), progress=print):
    channel = read_channel(youtube)
    channel_start = date.fromisoformat(channel["snippet"]["publishedAt"][:10]) - timedelta(days=1)
    videos = read_inventory(youtube, channel["contentDetails"]["relatedPlaylists"]["uploads"])
    if not videos and previous.get("videos"):
        raise RuntimeError("The uploads playlist returned no videos.")
    progress(f"Found {len(videos)} videos in the channel uploads playlist.")

    # The UTC date can be a day ahead of Pacific time. The API returns available days only.
    requested_end = now.date()
    daily = query_rows(
        analytics, requested_end - timedelta(days=33), requested_end,
        ("views", "estimatedMinutesWatched", "subscribersGained", "subscribersLost"),
        dimensions="day", sort="day",
    )
    through = date.fromisoformat(daily[-1]["day"]) if daily else requested_end
    recent_start = through - timedelta(days=27)
    video_batches = [
        {"dimensions": "video", "filters": "video==" + ",".join(video_ids),
         "maxResults": len(video_ids), "sort": "-views"}
        for video_ids in batches(list(videos))
    ]
    totals, engaged_status = read_totals(analytics, video_batches, channel_start, recent_start, through)
    shorts, shorts_status = read_shorts(analytics, video_batches, channel_start, through)
    upload_records = {row.get("video_id"): row for row in upload_history}
    for video_id, video in videos.items():
        video["analytics"] = {label: values.get(video_id) for label, values in totals.items()}
        upload = upload_records.get(video_id, {})
        if upload.get("topic"):
            video["pipeline_topic"] = upload["topic"]
        if video_id in shorts:
            video["format"] = "shorts_confirmed_by_analytics"
        elif upload.get("format") in ("short", "long"):
            video["format"] = upload["format"] + "_pipeline_label"
        elif SHORTS_LABEL.search(video.get("title", "")):
            video["format"] = "shorts_title_label"
        else:
            video["format"] = "unknown"
    progress("Fetched channel and per-video metrics. Checking audience retention.")
    retention = read_retention(analytics, videos, previous, channel_start, through, retention_limit)

    return {
        "schema_version": 1,
        "collected_at": now.isoformat(),
        "channel": {
            "id": channel["id"], "title": channel["snippet"]["title"],
            "statistics": channel["statistics"], "daily_analytics": daily,
        },
        "coverage": {
            "analytics_dates_timezone": "America/Los_Angeles",
            "requested_through": requested_end.isoformat(),
            "latest_channel_day_returned": through.isoformat() if daily else None,
            "lifetime_from": channel_start.isoformat(),
            "last_28_days_from": recent_start.isoformat(),
            "analytics_requested_through": through.isoformat(),
            "video_count": len(videos),
            "videos_with_lifetime_analytics": len(totals["lifetime"]),
            "videos_with_retention": sum(bool((v["retention"] or {}).get("points")) for v in videos.values()),
            "retention_refresh": retention,
            "engaged_views": engaged_status,
            "shorts_classification": shorts_status,
            "stayed_to_watch": "not_exposed_by_youtube_analytics_api_v2",
            "missing_values": "Null means the requested data was not returned.",
        },
        "videos": videos,
        "history_video_fields": HISTORY_FIELDS,
        "history": history_for(previous, now.date(), through, videos),
    }


def segmented_metrics(analytics, report):
    coverage = report['coverage']
    if not coverage.get('latest_channel_day_returned'):
        return {'status': 'pending'}
    start = date.fromisoformat(coverage['last_28_days_from'])
    end = date.fromisoformat(coverage['latest_channel_day_returned'])
    segments = {}
    for group, filters in [('all', {}), ('short', {'filters': 'creatorContentType==SHORTS'}),
                           ('long', {'filters': 'creatorContentType==VIDEO_ON_DEMAND'})]:
        result = {}
        for dimension in ('country', 'insightTrafficSourceType'):
            try:
                result[dimension] = query_rows(analytics, start, end, ('views',),
                                               dimensions=dimension, **filters)
            except HttpError as problem:
                if problem.resp.status not in (400, 403):
                    raise
                result[dimension] = None
        segments[group] = result
    totals = [r for r in report['channel']['daily_analytics'] if start.isoformat() <= r['day'] <= end.isoformat()]
    total = sum(row['views'] for row in totals) if len(totals) == 28 else None
    countries = segments['all'].get('country') or []
    us = next((r['views'] for r in countries if r['country'] == 'US'), None)
    segments['us_share'] = us / total if us is not None and total else None
    segments['country_coverage'] = sum(r['views'] for r in countries) / total if countries and total else None
    return segments


def experiments(report, uploads):
    """D+2 and D+7 mean calendar days including the publication day (Pacific)."""
    from zoneinfo import ZoneInfo
    from statistics import median
    snapshots = {row['analytics_through']: row['videos'] for row in report['history'].values()}
    results, groups = [], {}
    for row in uploads:
        if not row.get('experiment'):
            continue
        key = row['video_id']
        video = report['videos'].get(key, {})
        if video.get('privacy') != 'public' or not video.get('published_at'):
            continue
        published = datetime.fromisoformat(video['published_at']).astimezone(ZoneInfo('America/Los_Angeles')).date()
        result = {k: row.get(k) for k in ('video_id', 'format', 'experiment', 'hook_style', 'pillar')}
        result['hypothesis'] = 'An action question improves early viewing compared with a statement.'
        for age in (2, 7):
            through = (published + timedelta(days=age-1)).isoformat()
            metrics = snapshots.get(through, {}).get(key)
            result[f'day_{age}'] = metrics[1:] if metrics else None
            if metrics and metrics[3] is not None:
                group = f"{row['format']} / {row['pillar']} / {row['hook_style']} / day {age}"
                groups.setdefault(group, []).append(metrics[3])
        results.append(result)
    return {'rows': results, 'columns': HISTORY_FIELDS[1:],
            'apv_by_group': {g: {'n': len(v), 'median': median(v)} for g, v in groups.items()}}


def attach_studio(report, path):
    """Optional private standardized Studio export. Never estimate unavailable metrics."""
    import csv
    result = []
    if path.exists():
        with path.open(encoding='utf-8-sig', newline='') as stream:
            for row in csv.DictReader(stream):
                key = row['video_id']
                if key and key not in report['videos']:
                    raise ValueError('Studio row belongs to an unknown video.')
                start, end = (date.fromisoformat(row[k]) for k in ('start', 'end'))
                if end < start or end.isoformat() > report['coverage']['latest_channel_day_returned']:
                    continue
                result.append(dict(video_id=key, start=start.isoformat(), end=end.isoformat(),
                                   **{k: float(row[k]) if row.get(k) else None for k in (
                                       'impressions','ctr_percent','shown_in_feed','stayed_percent','returning_viewers')}))
    return result


def authenticated_services():
    # Match the existing Analytics agent's trusted local credential file.
    with (ROOT / "token_analytics.pickle").open("rb") as token:
        credential = pickle.load(token)
    if not credential.valid:
        credential.refresh(Request())
    return (
        build("youtube", "v3", credentials=credential, cache_discovery=False),
        build("youtubeAnalytics", "v2", credentials=credential, cache_discovery=False),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--retention-limit", type=int, default=100, help="Maximum video curves queried per run.")
    args = parser.parse_args()
    if args.retention_limit < 0:
        parser.error("--retention-limit must be nonnegative")

    try:
        previous = json.loads(OUTPUT.read_text(encoding="utf-8")) if OUTPUT.exists() else {}
        if previous and (previous.get("schema_version") != 1 or previous["channel"]["id"] != CHANNEL_ID):
            raise RuntimeError("Existing report has a different schema or channel.")
        try:
            upload_history = load_history(ROOT / "database" / "uploads.json")
        except ValueError:
            print("Optional local upload labels unavailable. Using the YouTube inventory.")
            upload_history = []
        youtube, analytics = authenticated_services()
        report = collect(youtube, analytics, previous, datetime.now(timezone.utc), args.retention_limit, upload_history)
        if not report['coverage']['latest_channel_day_returned']:
            raise RuntimeError('No processed channel day. Previous snapshot preserved.')
        report['segments'] = segmented_metrics(analytics, report)
        report['experiments'] = experiments(report, upload_history)
        report['studio'] = attach_studio(report, OUTPUT.with_name('studio.csv'))
        write_json_atomic(OUTPUT, report)
    except HttpError as error:
        print(f"YouTube API returned HTTP {error.resp.status}. Previous report preserved.", file=sys.stderr)
        return 1
    except RuntimeError as error:
        print(f"{error} Previous report preserved.", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"Refresh failed ({type(error).__name__}). Previous report preserved.", file=sys.stderr)
        return 1
    print(f"Saved private report to {OUTPUT}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
