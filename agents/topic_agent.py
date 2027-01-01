"""Choose original wildlife topics with recent public view deltas and private audience signals."""

import os
from _content_guard import append_record
from _pipeline_utils import safe_run, call_ai, parse_json_response
from _content_guard import load_history, normalize_title
from _shorts_feedback import load_short_examples, SIGNALS
from _performance import choose, growth_deltas
from _content_guard import fingerprint
from pathlib import Path
import uuid
import json
import time
import datetime
import requests
from dotenv import load_dotenv
from googleapiclient.discovery import build

load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY")
REGION_CODE = os.getenv("REGION_CODE", "US")
NICHE_KEYWORDS = ["wildlife animal behavior", "strange animal facts", "animal survival"]

DB_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "topics.json")
UPLOADS_DB_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "uploads.json")

# How many of the most recent chosen topics to show Gemini, so it can
# actively avoid repeating the same subject/category too often.
RECENT_TOPICS_TO_AVOID = 8


def get_youtube_client():
    if not YOUTUBE_API_KEY:
        raise ValueError("YOUTUBE_API_KEY missing. Set it in your .env file.")
    return build("youtube", "v3", developerKey=YOUTUBE_API_KEY)


def search_recent_videos(youtube, keyword, hours_back=48, max_results=15):
    """Search YouTube for videos on `keyword` published in the last `hours_back` hours."""
    published_after = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours_back)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    search_response = youtube.search().list(
        q=keyword,
        part="id",
        type="video",
        order="date" if keyword == NICHE_KEYWORDS[-1] else "viewCount",
        publishedAfter=published_after,
        regionCode=REGION_CODE,
        maxResults=max_results,
    ).execute()

    video_ids = [item["id"]["videoId"] for item in search_response.get("items", [])]
    return video_ids


def get_video_stats(youtube, video_ids):
    """Fetch view counts + publish times for a list of video IDs."""
    if not video_ids:
        return []

    stats_response = youtube.videos().list(
        part="snippet,statistics",
        id=",".join(video_ids),
    ).execute()

    results = []
    now = datetime.datetime.now(datetime.timezone.utc)

    for item in stats_response.get("items", []):
        try:
            views = int(item["statistics"].get("viewCount", 0))
            published_at = datetime.datetime.strptime(
                item["snippet"]["publishedAt"], "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=datetime.timezone.utc)
            hours_since = max((now - published_at).total_seconds() / 3600, 0.5)
            velocity = round(views / hours_since, 2)

            results.append({
                "title": item["snippet"]["title"],
                "channel": item["snippet"]["channelTitle"],
                "video_id": item["id"],
                "views": views,
                "hours_since_published": round(hours_since, 1),
                "velocity_score": velocity,
                "matched_keyword": None,  # filled in by caller
            })
        except (KeyError, ValueError):
            continue

    return results


def collect_trending_candidates(top_n=8):
    """Search every niche keyword, merge results, sort by velocity_score."""
    youtube = get_youtube_client()
    all_candidates = []

    for keyword in NICHE_KEYWORDS:
        video_ids = search_recent_videos(youtube, keyword)
        stats = get_video_stats(youtube, video_ids)
        for s in stats:
            s["matched_keyword"] = keyword
        all_candidates.extend(stats)

    # Remove duplicates (same video found via multiple keywords)
    seen = set()
    unique_candidates = []
    for c in all_candidates:
        if c["video_id"] not in seen:
            seen.add(c["video_id"])
            unique_candidates.append(c)

    unique_candidates.sort(key=lambda x: x["velocity_score"], reverse=True)
    history = load_history(DB_PATH)
    if history:
        prior = [v['video_id'] for v in history[-1]['candidates_considered']
                 if v['video_id'] not in seen][:12]
        for video in get_video_stats(youtube, prior):
            if video['hours_since_published'] <= 48:
                unique_candidates.append(video)
    growth_deltas(unique_candidates, history, datetime.datetime.now(datetime.timezone.utc))
    growing = sorted((row for row in unique_candidates if row['growth_per_hour'] is not None),
                     key=lambda row: row['growth_per_hour'], reverse=True)[:top_n]
    fresh = [row for row in unique_candidates if row not in growing]
    return growing + fresh[:top_n + 6 - len(growing)]


def load_recent_chosen_topics():
    """Read the last few chosen topics so Gemini can avoid repeating the same
    subject/category too often."""
    history = load_history(DB_PATH)
    recent = history[-RECENT_TOPICS_TO_AVOID:]
    topics = [
        {
            "chosen_topic": r["chosen"].get("chosen_topic"),
            "matched_keyword": r["chosen"].get("matched_keyword"),
        }
        for r in recent if "chosen" in r
    ]
    uploads = load_history(UPLOADS_DB_PATH)[-30:]
    topics.extend({'chosen_topic': r.get('topic') or r.get('title'),
                   'matched_keyword': 'published video', 'title': r.get('title')}
                  for r in uploads)
    return topics


def ask_gemini_to_pick_best_topic(candidates, short_examples=()):
    """Send the top trending videos to Gemini and get back one recommended topic + angle."""
    titles_block = "\n".join(
        f"- \"{c['title']}\" (channel: {c['channel']}, lifetime average: {c['velocity_score']} views/hr, recent delta/hr: {c.get('growth_per_hour')}, "
        f"matched niche keyword: \"{c['matched_keyword']}\")"
        for c in candidates
    )

    recent_topics = load_recent_chosen_topics()
    recent_block = (
        "\n".join(f"- {t['chosen_topic']} (niche: {t['matched_keyword']}; title: {t.get('title', '')})" for t in recent_topics)
        if recent_topics else "(no recent history yet)"
    )
    examples_block = json.dumps(short_examples, ensure_ascii=False)

    prompt = f"""You are a YouTube content strategist for a faceless channel targeting a US audience,
covering these niche keywords: {", ".join(NICHE_KEYWORDS)}.

Public US-region discovery leads, audience geography unconfirmed. A missing delta is unknown,
each tagged with which niche keyword it matched:
{titles_block}

Here are our most recently published topics. Look for a different subject or
mechanism from these recent picks:
{recent_block}

These public titles from our channel were selected using recent YouTube
Analytics. Use them as signals of audience interest, not topics to repeat.
An empty list means to work from the available trends and upload history.
{examples_block}

Task:
1. For each option, choose one unusual behavior or natural mechanism within the configured
   niches. Prefer a wildlife action when the audience examples and trends
   support it. Choose a specific action likely to have stock video of the
   action itself, even if a competing trend is faster.
2. Suggest a fresh title and a unique angle built around that one observable fact.
3. Use a single English Wikipedia article title for the reference lookup.
   Prefer the common name when it is the article title.
4. Set related_short_title to the exact title of a supplied example only if it
   shows a closely related audience interest. Otherwise use null.

Cover only real wildlife, no unrelated entertainment or invented rescues. Pick three distinct
species from the data. Return ONLY JSON with an "options" list of three objects,
each in this shape:
{{
  "wildlife": true,
  "pillar": "one of abilities, danger, strange, intelligence, survival",
  "footage_confidence": 0.7,
  "chosen_topic": "...",
  "suggested_title": "...",
  "unique_angle": "...",
  "format": "short",
  "source_subject": "one English Wikipedia article title",
  "related_short_title": null,
  "matched_keyword": "the niche keyword this topic belongs to",
  "reasoning": "..."
}}"""

    long_only = os.getenv('WILDFACTS_FORMAT') == 'long'
    if long_only:
        prompt += """
Standalone Long assignment. Return format long and related_short_title null in every option.
Choose a question that can sustain a 5-8 minute documentary. Prefer common, well-documented
animals with abundant landscape footage showing a range of behaviours. Build an explanatory
arc across at least three discoveries. No prior Short or related video is needed."""
    def parse_topic(value):
        response = parse_json_response(value)
        chosen = response
        if candidates:
            recent = [entry['chosen'] for entry in load_history(DB_PATH)[-8:]]
            try:
                chosen, ranking = choose(response.get("options", []), candidates, SIGNALS, recent)
            except (TypeError, KeyError, AttributeError) as error:
                raise ValueError('Invalid wildlife proposal.') from error
            append_record(Path(DB_PATH).parent.parent / 'reports/private/topic_scores.json',
                          dict(topic=chosen['chosen_topic'], score=ranking,
                               at=datetime.datetime.now(datetime.timezone.utc).isoformat()))
        required = ("chosen_topic", "suggested_title", "unique_angle", "source_subject")
        if any(not isinstance(chosen.get(key), str) or not chosen[key].strip() for key in required):
            raise ValueError("Topic selection must include a title, angle and reference subject.")
        chosen["format"] = "long" if long_only else "short"
        if chosen.get("related_short_title") not in short_examples:
            chosen["related_short_title"] = None
        return chosen

    return call_ai(prompt, response_parser=parse_topic)


def save_result(candidates, chosen):
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    record = {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "candidates_considered": candidates,
        "chosen": chosen,
    }

    append_record(DB_PATH, record)


    return record


def run():
    print(f"[Topic Agent] Searching trending videos for niche: {NICHE_KEYWORDS} in {REGION_CODE}...")
    candidates = collect_trending_candidates()

    if not candidates:
        raise ValueError('No fresh topic candidates found; stopping before old content can be reused.')

    print(f"[Topic Agent] Found {len(candidates)} candidates. Asking Gemini to choose the best one "
          f"(with diversity in mind)...")
    long_only = os.getenv('WILDFACTS_FORMAT') == 'long'
    short_examples = [] if long_only else load_short_examples()
    chosen = ask_gemini_to_pick_best_topic(candidates, short_examples)
    title = normalize_title(chosen.get('suggested_title', ''))
    if not title or any(normalize_title(r.get('title', '')) == title for r in load_history(UPLOADS_DB_PATH)):
        raise ValueError('Suggested title is empty or already published; select a fresh topic.')

    # Only allow public editorial fields into production history.
    chosen = {k: chosen.get(k) for k in ('chosen_topic','source_subject','suggested_title',
              'unique_angle','matched_keyword','format','related_short_title','pillar','reasoning')}
    chosen['run_id'] = os.getenv('GITHUB_RUN_ID') or uuid.uuid4().hex
    chosen['topic_id'] = fingerprint([chosen['source_subject'], chosen['unique_angle']])
    if long_only:
        chosen['hook_style'] = 'central mystery'
        chosen['related_short_title'] = None
    else:
        chosen['hook_style'] = ('action then question' if len(load_history(DB_PATH)) % 2 else 'action then statement')
        chosen['experiment'] = 'opening-v1'
        chosen['title_examples'] = {'short': short_examples[:3]}
    record = save_result(candidates, chosen)
    print("[Topic Agent] Done. Chosen topic:")
    print(json.dumps(chosen, indent=2))
    return record


if __name__ == "__main__":
    safe_run(run, "Topic Agent")
