"""
Research Agent
---------------
Purpose: Take the topic chosen by Topic Agent (database/topics.json, latest entry)
and gather well-organized research: key facts, a strong hook, supporting points,
and a suggested narrative structure -- everything the Script Agent will need to
write the actual video script.

For newly selected topics, supplies a public reference passage and checks
that the quoted support for the main fact is present in that passage.

Run standalone for testing:
    python agents/research_agent.py
"""

import os
from _content_guard import append_record, load_history
from _pipeline_utils import safe_run, call_ai, parse_json_response
import json
import time
import datetime
import re
from urllib.parse import quote
import requests
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

TOPICS_DB_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "topics.json")
RESEARCH_DB_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "research.json")


def load_latest_topic():
    """Read the most recent topic chosen by topic_agent.py."""
    if not os.path.exists(TOPICS_DB_PATH):
        raise FileNotFoundError(
            "No topics.json found. Run topic_agent.py first to generate a topic."
        )

    with open(TOPICS_DB_PATH, "r") as f:
        history = json.load(f)

    if not history:
        raise ValueError("topics.json is empty. Run topic_agent.py first.")

    return history[-1]["chosen"]  # most recent run


def find_reference(topic_info):
    subject = topic_info.get("source_subject")
    if not subject:
        return None
    subject = " ".join(subject.split())
    if not subject or "|" in subject:
        raise ValueError("The reference subject must be a single name or two names in parentheses.")

    for previous in reversed(load_history(RESEARCH_DB_PATH)[-40:]):
        ref = previous.get("research", {}).get("reference", {})
        if ref.get("evidence") and previous["topic"].get("source_subject") == subject:
            age = datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(ref["retrieved_at"])
            if 0 <= age.total_seconds() < 86400:
                return ref
    titles = [subject]
    aliases = re.fullmatch(r"([^()]+?)\s*\(([^()]+)\)", subject)
    if aliases:
        titles.extend(name.strip() for name in aliases.groups() if name.strip())

    try:
        for candidate in dict.fromkeys(titles):
            response = requests.get(
                "https://en.wikipedia.org/w/api.php",
                params={
                    "action": "query", "titles": candidate, "redirects": 1,
                    "prop": "extracts|pageprops|info", "explaintext": 1, "format": "json", "formatversion": 2,
                },
                headers={"User-Agent": "WildFactsDailyTV/1.0 (https://www.youtube.com/@WildFactsDailyTV)"},
                timeout=12,
            )
            response.raise_for_status()
            page = next(iter(response.json()["query"]["pages"]), {})
            article = page.get("extract") or ""
            if article.strip() and "disambiguation" not in page.get("pageprops", {}):
                title = page["title"]
                break
        else:
            raise ValueError(f"No usable Wikipedia article found for {subject!r}.")
    except requests.RequestException as error:
        reason = f"HTTP {error.response.status_code}" if error.response is not None else type(error).__name__
        raise ValueError(f"Wikipedia reference lookup failed ({reason}).") from None
    except (KeyError, TypeError, AttributeError):
        raise ValueError("Wikipedia returned an invalid reference response.") from None

    angle = f"{topic_info.get('chosen_topic', '')} {topic_info.get('unique_angle', '')}"
    keywords = set(re.findall(r"[a-z]{4,}", angle.lower()))
    paragraphs = [paragraph.strip() for paragraph in article.splitlines() if len(paragraph.strip()) >= 80]
    ranked = sorted(paragraphs[1:], key=lambda paragraph: len(
        keywords.intersection(re.findall(r"[a-z]{4,}", paragraph.lower()))
    ), reverse=True)
    evidence = "\n\n".join(paragraphs[:1] + ranked[:6])[:6500] or article[:6500]
    return {"title": title, "url": f"https://en.wikipedia.org/wiki/{quote(title.replace(' ', '_'), safe='')}",
            "evidence": evidence, "publisher": "Wikipedia contributors",
            "revision": page.get("lastrevid"), "published_at": None,
            "retrieved_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}


def research_long(topic, reference):
    """Use sentence IDs so the model cannot fabricate citations or silently shorten quotes."""
    if not reference:
        raise ValueError('Standalone Long requires an article.')
    sentences = re.split(r'(?<=[.!?])\s+(?=[A-Z])|\n+', reference['evidence'])
    evidence = {f'S{i}': s.strip() for i, s in enumerate(sentences, 1)
                if 45 <= len(s.strip()) <= 550 and s.strip().endswith(('.', '!', '?'))}
    if len(evidence) < 3:
        raise ValueError('Insufficient source material for a standalone Long.')
    prompt = """Plan one original, connected US wildlife documentary of 5-8 minutes.
Select 6-12 distinct supporting sentence IDs in story order. At least three must directly
support the central mystery. Use only supplied evidence. No invented numbers or motives.
Give three distinct stock searches for the first three shots. Each names the animal and
a visible action. Give the discovery sequence, surprising midpoint and final explanation.
Return JSON only with this shape:
{"angle":"one focused question","ids":["S1","S3","S4"],
"footage_queries":["query one","query two","query three"],"hook_ideas":["..."],
"outline":["opening","discovery","midpoint","resolution"],"ending":"viewer question"}
""" + json.dumps({'topic': topic['chosen_topic'], 'subject': topic['source_subject'],
                   'angle': topic['unique_angle'], 'sentences': evidence})

    def parse(text):
        plan = parse_json_response(text)
        ids = plan.get('ids')
        queries = plan.get('footage_queries')
        if (not isinstance(ids, list) or not all(isinstance(i, str) and i in evidence for i in ids)
                or len({evidence[i] for i in ids}) < 3):
            raise ValueError('Long requires at least three distinct source sentences.')
        if (not isinstance(queries, list) or len(queries) != 3
                or not all(isinstance(q, str) and q.strip() for q in queries)
                or len({q.strip().lower() for q in queries}) != 3
                or not isinstance(plan.get('angle'), str) or not plan['angle'].strip()):
            raise ValueError('Long needs a question and three distinct shots.')
        claims = {f'C{i}': dict(statement=evidence[key], quote=evidence[key], source_url=reference['url'])
                  for i, key in enumerate(dict.fromkeys(ids), 1)}
        return dict(reference=reference, claims=claims, core_fact=claims['C1']['statement'],
                    source_excerpt=claims['C1']['quote'], hook_ideas=plan.get('hook_ideas', []),
                    suggested_structure=plan.get('outline', []), cta_suggestion=plan.get('ending'),
                    long_plan=dict(angle=plan['angle'], footage_queries=queries))
    return call_ai(prompt, response_parser=parse)


def research_topic(topic_info):
    """Ask Gemini to produce structured research notes for the chosen topic."""
    reference = find_reference(topic_info)
    if topic_info.get('format') == 'long':
        return research_long(topic_info, reference)
    source_instruction = (
        "Use this public reference as factual evidence. Choose one observable core_fact directly "
        "supported by it and copy one complete supporting sentence verbatim into source_excerpt. "
        "If necessary, adjust the angle to a behavior the article actually describes. Do not add "
        "precise claims the reference does not support.\n" + json.dumps(reference, ensure_ascii=False)
        if reference else "Use established factual claims. source_excerpt may be null for legacy topic records."
    )
    long_instruction = (
        "A related Short showed audience interest. Suggest a long_plan only if you can explain a "
        "different question in depth with three distinct real shots. footage_queries must be "
        "short stock searches, each naming the animal and specific action. Use null if there is "
        "insufficient material."
        if topic_info.get("related_short_title") else "Set long_plan to null."
    )
    prompt = f"""You are a research assistant for a faceless YouTube channel (US audience).

Chosen topic: {topic_info.get("chosen_topic")}
Suggested title: {topic_info.get("suggested_title")}
Unique angle: {topic_info.get("unique_angle")}
Format: {topic_info.get("format")}

Keep the Short focused on one fact the viewer can see in real footage.
{source_instruction}
{long_instruction}

Respond ONLY in valid JSON, no markdown, no preamble, in this exact shape:
{{
  "core_fact": "one specific visual fact",
  "source_excerpt": "one verbatim supporting sentence from the supplied reference",
  "claims": [{{"statement":"one supported claim", "quote":"exact supporting sentence from the article"}}],
  "long_plan": {{"angle": "a distinct explanatory question", "footage_queries": ["three specific stock search queries"]}},
  "hook_ideas": ["3 strong opening lines/hooks under 15 words each"],
  "key_facts": [
    {{"fact": "a specific, accurate, interesting fact", "why_it_matters": "why this grabs attention"}}
  ],
  "supporting_points": ["3-6 additional points or examples that build the narrative"],
  "suggested_structure": ["ordered list of beats: Hook, Payoff, Explanation"],
  "cta_suggestion": "a natural call-to-action line for the end of the video"
}}

Include 3-6 independent observations with direct evidence, or fewer if needed.
Avoid superlatives, dangerous advice, unverifiable measurements and invented animal motives.
Keep supporting points tied to the same mechanism. Do not invent statistics or studies."""

    def parse_notes(value):
        notes = parse_json_response(value)
        if reference:
            fact = notes.get("core_fact")
            excerpt = notes.get("source_excerpt")
            passage = " ".join(reference["evidence"].split())
            if (not isinstance(fact, str) or not fact.strip() or not isinstance(excerpt, str)
                    or len(excerpt.strip()) < 20 or " ".join(excerpt.split()) not in passage):
                raise ValueError("Research must quote a supporting sentence from the supplied reference.")
            notes["reference"] = reference
            claims = [{"statement": fact, "quote": excerpt}] + notes.get("claims", [])
            unique = {}
            for item in claims:
                statement = item.get("statement", "").strip()
                quote_text = " ".join(item.get("quote", "").split())
                if not statement or len(quote_text) < 20 or quote_text not in passage:
                    raise ValueError("Unsupported research claim.")
                if set(re.findall(r"\d+(?:\.\d+)?", statement)) - set(re.findall(r"\d+(?:\.\d+)?", quote_text)):
                    raise ValueError("Unsupported measurement.")
                unique.setdefault(quote_text, {"statement": statement, "quote": quote_text,
                                              "source_url": reference["url"]})
            notes["claims"] = {f"C{i}": claim for i, claim in enumerate(unique.values(), 1)}
        return notes

    return call_ai(prompt, response_parser=parse_notes)


def save_result(topic_info, research):
    os.makedirs(os.path.dirname(RESEARCH_DB_PATH), exist_ok=True)
    record = {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "topic": topic_info,
        "research": research,
    }

    append_record(RESEARCH_DB_PATH, record)


    return record


def run():
    print("[Research Agent] Loading latest topic from topics.json...")
    topic_info = load_latest_topic()
    print(f"[Research Agent] Researching: {topic_info.get('chosen_topic')}")

    if not topic_info.get('run_id') or not topic_info.get('source_subject'):
        raise ValueError('A fresh wildlife topic is required.')
    research = research_topic(topic_info)
    record = save_result(topic_info, research)

    print("[Research Agent] Done. Research notes:")
    print(json.dumps(research, indent=2))
    return record


if __name__ == "__main__":
    safe_run(run, "Research Agent")
