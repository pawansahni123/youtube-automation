"""Advisory strategy based on public examples. Never auto-apply topic changes."""

import os
from _content_guard import append_record, load_history
from _pipeline_utils import safe_run, call_json
import re
import json
import time
import datetime
import requests
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))


PROJECT_ROOT = os.path.join(os.path.dirname(__file__), "..")
ENV_PATH = os.path.join(PROJECT_ROOT, ".env")
UPLOADS_DB_PATH = os.path.join(PROJECT_ROOT, "database", "uploads.json")
ANALYTICS_DB_PATH = os.path.join(PROJECT_ROOT, "database", "analytics.json")
STRATEGY_DB_PATH = os.path.join(PROJECT_ROOT, "database", "strategy.json")
CHANGELOG_PATH = os.path.join(PROJECT_ROOT, "database", "strategy_changelog.json")
STRATEGY_DIR = os.path.join(PROJECT_ROOT, "assets", "strategy")

NICHE_PIVOT_MIN_VIDEOS = 20
AUTO_APPLY_CONFIDENCE_LEVELS = {"medium", "high"}


def load_json(path, default=None):
    return load_history(path)


def build_prompt(uploads, latest_analytics, total_video_count):
    confidence_note = (
        f"Only {total_video_count} videos uploaded so far -- this is EARLY DATA. "
        f"Do not recommend a full niche pivot until at least {NICHE_PIVOT_MIN_VIDEOS} videos "
        f"have been published. Keep recommendations lightweight and clearly flag low confidence."
        if total_video_count < NICHE_PIVOT_MIN_VIDEOS else
        f"{total_video_count} videos uploaded -- enough data to make a more confident call "
        f"on format focus and whether a niche pivot is warranted."
    )

    return f"""You are a YouTube channel strategist for a faceless automation channel.

Total videos published so far: {total_video_count}
{confidence_note}

Upload history (topics + formats):
{json.dumps(uploads, indent=2)}

Most recent performance analysis from the Analytics Agent:
{json.dumps(latest_analytics, indent=2) if latest_analytics else "No analytics data available yet."}

Based on this, decide the channel's strategy going forward.

Respond ONLY in valid JSON, no markdown, no preamble, in this exact shape:
{{
  "confidence_level": "low" or "medium" or "high",
  "format_focus": {{
    "short_weight": 0.0 to 1.0,
    "long_weight": 0.0 to 1.0,
    "reasoning": "why this split"
  }},
  "niche_status": "keep_current" or "adjust_angle" or "consider_pivot",
  "niche_reasoning": "why this status",
  "suggested_niche_keywords": ["only fill this in if niche_status is not 'keep_current' -- a comma-style keyword list ready to paste into NICHE_KEYWORDS in .env"],
  "next_topic_patterns": ["2-4 concrete topic/title patterns to try next, based on what's worked or on strong genre bets if data is too thin"],
  "action_summary": "1-2 sentence plain-English summary of what to actually do next"
}}"""


def generate_strategy(uploads, analytics_history):
    latest_analytics = None  # Private metrics never enter provider prompts.
    total_video_count = len(uploads)

    examples = [{k: row.get(k) for k in ("format", "topic", "title")} for row in uploads[-30:]]
    prompt = build_prompt(examples, latest_analytics, total_video_count)
    return call_json(prompt)


def strategy_to_plain_text(strategy, total_video_count):
    lines = [
        f"=== STRATEGY (based on {total_video_count} videos, confidence: {strategy['confidence_level']}) ===",
        "",
        strategy["action_summary"],
        "",
        "=== FORMAT FOCUS ===",
        f"Short: {strategy['format_focus']['short_weight'] * 100:.0f}%  |  "
        f"Long: {strategy['format_focus']['long_weight'] * 100:.0f}%",
        f"Why: {strategy['format_focus']['reasoning']}",
        "",
        f"=== NICHE STATUS: {strategy['niche_status'].upper()} ===",
        strategy["niche_reasoning"],
    ]

    if strategy.get("suggested_niche_keywords"):
        lines.append("")
        lines.append("Suggested new NICHE_KEYWORDS for .env:")
        lines.append(", ".join(strategy["suggested_niche_keywords"]))

    lines.append("")
    lines.append("=== TOPIC PATTERNS TO TRY NEXT ===")
    for pattern in strategy["next_topic_patterns"]:
        lines.append(f"- {pattern}")

    return "\n".join(lines)


def save_result(strategy, total_video_count):
    os.makedirs(os.path.dirname(STRATEGY_DB_PATH), exist_ok=True)
    os.makedirs(STRATEGY_DIR, exist_ok=True)

    record = {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "total_video_count": total_video_count,
        "strategy": strategy,
    }

    append_record(STRATEGY_DB_PATH, record)

    with open(os.path.join(STRATEGY_DIR, "latest_strategy.txt"), "w", encoding="utf-8") as f:
        f.write(strategy_to_plain_text(strategy, total_video_count))


def run():
    print("[Strategy Agent] Loading upload history + analytics history...")
    uploads = load_json(UPLOADS_DB_PATH, [])
    analytics_history = load_json(ANALYTICS_DB_PATH, [])

    if not uploads:
        print("[Strategy Agent] No uploads yet -- run upload_agent.py first to have something to analyze.")
        return None

    print(f"[Strategy Agent] Analyzing {len(uploads)} uploaded video(s)...")
    strategy = generate_strategy(uploads, analytics_history)

    save_result(strategy, len(uploads))
    maybe_auto_apply_niche_change(strategy, len(uploads))

    print("\n[Strategy Agent] Done. Strategy:")
    print(strategy_to_plain_text(strategy, len(uploads)))
    return strategy


if __name__ == "__main__":
    safe_run(run, "Strategy Agent")
