"""
Script Agent
------------
Purpose: Take the research notes (database/research.json, latest entry) and write
two full, word-for-word, ready-to-narrate video scripts:
  1. A Short about one observable fact, opening with action and a close-up replay
  2. A Long-form video (8-10 minutes, ~1200-1500 words)

Both scripts are broken into labeled sections (Hook, Body beats, CTA) so the
Voice Agent and Editor Agent can later sync narration with visuals/timing.

Run standalone for testing:
    python agents/script_agent.py
"""

import os
from _content_guard import normalize_title
from _pipeline_utils import safe_run, call_ai, call_json, parse_json_response
import sys
import json
import time
import datetime
import requests
from dotenv import load_dotenv

load_dotenv()


RESEARCH_DB_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "research.json")
SCRIPTS_DB_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "scripts.json")
ASSETS_DIR = os.path.join(os.path.dirname(__file__), "..", "assets")


def load_latest_research():
    """Read the most recent research produced by research_agent.py."""
    if not os.path.exists(RESEARCH_DB_PATH):
        raise FileNotFoundError(
            "No research.json found. Run research_agent.py first."
        )

    with open(RESEARCH_DB_PATH, "r") as f:
        history = json.load(f)

    if not history:
        raise ValueError("research.json is empty. Run research_agent.py first.")

    return history[-1]  # most recent run (has "topic" + "research" keys)



def build_prompt(topic_info, research, script_type):
    if script_type == "short":
        length_instruction = (
            "Write a 25–45 second Short, about 65–100 words, built around only the core fact. "
            "When a reference excerpt is provided, make factual claims it supports. "
            "The first section must be labeled Hook. Its footage starts at frame one, showing "
            "the subject doing the action. Write at most six spoken words for Hook. "
            "Write a second section labeled Payoff to explain what the viewer sees in the close-up "
            "replay. Use at most fourteen words across Hook and Payoff together. "
            "For Hook's visual_suggestion, write a short stock-footage query naming the exact "
            "animal or subject and its observable action, with no style adjectives. "
            "Follow with one or two short sections that explain the same fact and its consequence. "
            "End on the payoff or a new detail about it."
        )
    else:
        length_instruction = (
            "Write a Long-form script for an 8-10 minute YouTube video. "
            "Target 1200-1500 spoken words total. Include natural pacing, "
            "transitions between facts, and moments that re-hook the viewer "
            "(pattern interrupts) every 45-60 seconds to maintain retention."
        )
        if research.get("long_plan"):
            length_instruction += (
                " Develop the distinct question in the long plan and use the planned footage "
                "searches as visual suggestions where relevant."
            )

    return f"""You are a professional YouTube scriptwriter for a faceless channel (US audience).

Topic: {topic_info.get("chosen_topic")}
Working title: {topic_info.get("suggested_title")}
Unique angle: {topic_info.get("unique_angle")}

Research to use (do not invent new facts beyond this):
Core fact: {json.dumps(research.get("core_fact"))}
Reference excerpt: {json.dumps(research.get("source_excerpt"))}
Long plan: {json.dumps(research.get("long_plan") if script_type == "long" else None)}
Hook ideas: {json.dumps(research.get("hook_ideas"))}
Key facts: {json.dumps(research.get("key_facts"))}
Supporting points: {json.dumps(research.get("supporting_points"))}
Suggested structure: {json.dumps(research.get("suggested_structure"))}
CTA suggestion: {research.get("cta_suggestion")}

{length_instruction}

Write it as pure narration -- exactly what the voiceover artist will read aloud, in a
confident, conversational tone. No stage directions inside the spoken lines.

Respond ONLY in valid JSON, no markdown, no preamble, in this exact shape:
{{
  "title": "final video title (can refine the working title)",
  "estimated_word_count": 123,
  "sections": [
    {{"label": "Hook", "narration": "...", "visual_suggestion": "short note on what to show on screen"}},
    {{"label": "Fact 1", "narration": "...", "visual_suggestion": "..."}}
  ]
}}

Use one section object per beat. For the Short the first two labels must be Hook and Payoff."""


def generate_script(topic_info, research, script_type):
    prompt = build_prompt(topic_info, research, script_type)
    if script_type == "long":
        return call_json(prompt)

    def parse_short(value):
        script = parse_json_response(value)
        sections = script.get("sections")
        if not isinstance(sections, list) or len(sections) < 3:
            raise ValueError("Short needs a Hook, Payoff, and explanation.")
        for section in sections:
            if not isinstance(section, dict) or not all(
                isinstance(section.get(key), str) and section[key].strip()
                for key in ("label", "narration", "visual_suggestion")
            ):
                raise ValueError("Each Short beat needs a label, narration and a visual suggestion.")
        hook, payoff = sections[:2]
        if [hook["label"], payoff["label"]] != ["Hook", "Payoff"]:
            raise ValueError("The Short must start with Hook and Payoff.")
        hook_words = len(hook["narration"].split())
        if hook_words > 6 or hook_words + len(payoff["narration"].split()) > 14:
            raise ValueError("The Short's Hook and Payoff must fit in the opening.")
        script["action_opening"] = True
        return script

    return call_ai(prompt, response_parser=parse_short)


def long_plan_queries(topic, research):
    from media_agent import search_pexels_video

    plan = research.get("long_plan")
    if not topic.get("related_short_title") or not isinstance(plan, dict):
        return []
    angle = plan.get("angle")
    queries = plan.get("footage_queries")
    if not isinstance(angle, str) or not angle.strip() or not isinstance(queries, list):
        return []
    if normalize_title(angle) in {
        normalize_title(topic.get("unique_angle", "")), normalize_title(research.get("core_fact", "")),
    }:
        return []
    if not all(isinstance(query, str) and query.strip() for query in queries):
        return []
    distinct_queries = list(dict.fromkeys(query.strip().lower() for query in queries))[:3]
    if len(distinct_queries) != 3:
        return []
    clips = {search_pexels_video(query, orientation="landscape") for query in distinct_queries}
    return distinct_queries if None not in clips and len(clips) == 3 else []


def script_to_plain_text(script):
    lines = [f"TITLE: {script['title']}", f"Estimated words: {script.get('estimated_word_count', '?')}", ""]
    for section in script["sections"]:
        lines.append(f"[{section['label']}]")
        lines.append(section["narration"])
        if section.get("visual_suggestion"):
            lines.append(f"(Visual: {section['visual_suggestion']})")
        lines.append("")
    return "\n".join(lines)


def save_result(topic_info, research, short_script, long_script):
    os.makedirs(os.path.dirname(SCRIPTS_DB_PATH), exist_ok=True)
    os.makedirs(ASSETS_DIR, exist_ok=True)

    record = {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "topic": topic_info,
        "short_script": short_script,
        "long_script": long_script,
    }

    history = []
    if os.path.exists(SCRIPTS_DB_PATH):
        with open(SCRIPTS_DB_PATH, "r") as f:
            try:
                history = json.load(f)
            except json.JSONDecodeError:
                history = []

    history.append(record)
    with open(SCRIPTS_DB_PATH, "w") as f:
        json.dump(history, f, indent=2)

    # Also save human-readable .txt versions for quick review (only for formats we made)
    if short_script:
        with open(os.path.join(ASSETS_DIR, "latest_script_short.txt"), "w", encoding="utf-8") as f:
            f.write(script_to_plain_text(short_script))
    if long_script:
        with open(os.path.join(ASSETS_DIR, "latest_script_long.txt"), "w", encoding="utf-8") as f:
            f.write(script_to_plain_text(long_script))

    return record


def run():
    # Optional command-line arg controls which format(s) to produce:
    #   python agents/script_agent.py         -> both (default, backward compatible)
    #   python agents/script_agent.py short    -> only the Short
    #   python agents/script_agent.py long     -> only the Long-form
    format_mode = sys.argv[1].lower() if len(sys.argv) > 1 else "both"
    if format_mode not in ("both", "short", "long", "long-if-ready"):
        print(f"[Script Agent] Unknown format arg '{format_mode}', defaulting to 'both'.")
        format_mode = "both"

    print("[Script Agent] Loading latest research...")
    record = load_latest_research()
    topic_info = record["topic"]
    research = record["research"]

    required_footage = []
    if format_mode == "long-if-ready":
        required_footage = long_plan_queries(topic_info, research)
        if not required_footage:
            print("[Script Agent] No separate Long plan with audience evidence and matching footage.")
            return None

    short_script = None
    long_script = None

    if format_mode in ("both", "short"):
        print(f"[Script Agent] Writing SHORT script for: {topic_info.get('chosen_topic')}")
        short_script = generate_script(topic_info, research, "short")

    if format_mode in ("both", "long", "long-if-ready"):
        print("[Script Agent] Writing LONG-FORM script...")
        long_script = generate_script(topic_info, research, "long")
        if required_footage:
            sections = long_script.get("sections")
            if not isinstance(sections, list) or len(sections) < len(required_footage):
                raise ValueError("Long script needs a section for each planned shot.")
            long_script["required_footage_queries"] = required_footage

    saved = save_result(topic_info, research, short_script, long_script)
    if format_mode == "long-if-ready" and os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as outputs:
            outputs.write("selected=true\n")

    print(f"\n[Script Agent] Done (mode: {format_mode}). Scripts saved to database/scripts.json")
    if short_script:
        print("--- SHORT SCRIPT PREVIEW ---")
        print(script_to_plain_text(short_script))
    return saved


if __name__ == "__main__":
    safe_run(run, "Script Agent")
