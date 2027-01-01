"""Create an independent, validated metadata package for every active format."""
import datetime
import json
from pathlib import Path

from _content_guard import (active_formats, append_record, binding, fingerprint, latest,
                            normalize_title, validate_seo)
from _pipeline_utils import call_ai, parse_json_response, safe_run

ROOT = Path(__file__).resolve().parents[1]


def generate(script, research, fmt, examples=()):
    current = script[fmt + '_script']
    limit = 92 if fmt == 'short' else 100
    prompt = f"""Package this {fmt} wildlife video in natural US English.
Use only the supplied narration and supported claims. Promise an action for a Short or
a specific question and outcome for a Long. Avoid unsupported numbers and superlatives.
Five different titles of at most {limit} characters each. No hashtags in titles or description.
Include one reason per option, 3-15 relevant tags and 2-4 hashtags. No ranking claims.
Return JSON only: {{"title_variants":[{{"title":"...", "why":"..."}}], "recommended_title_index":0,
"description":"...", "tags":["..."], "hashtags":["#Wildlife","..."]}}. Index is zero-based.
Prior public title patterns for context only, never copy: {json.dumps(examples)}
Narration: {json.dumps([s['narration'] for s in current['sections']])}
Claims: {json.dumps(research['claims'])}"""
    def parse(text):
        obj = parse_json_response(text)
        try:
            validate_seo(obj)
            titles = [v['title'] for v in obj['title_variants']]
            if any(len(t) > limit for t in titles) or not all(v.get('why') for v in obj['title_variants']):
                raise ValueError('Shorten titles or supply reasons.')
            if '#' in obj['description']:
                raise ValueError('Hashtags belong in a separate field.')
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError('Invalid SEO schema') from exc
        return obj
    return call_ai(prompt, response_parser=parse)


def run():
    scripts = latest(ROOT / 'database/scripts.json')
    research = latest(ROOT / 'database/research.json')
    if scripts['research_id'] != fingerprint(research) or research['topic'] != scripts['topic']:
        raise ValueError('Research and script do not match.')
    result = dict(timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                  topic=scripts['topic'], script_timestamp=scripts['timestamp'], formats={})
    directory = ROOT / 'assets/seo'
    directory.mkdir(parents=True, exist_ok=True)
    used = set()
    for fmt in active_formats(scripts):
        seo = generate(scripts, research['research'], fmt,
                       scripts['topic'].get('title_examples', {}).get(fmt, []))
        title = normalize_title(seo['title_variants'][seo['recommended_title_index']]['title'])
        if title in used:
            raise ValueError('Both formats selected the same title. Regenerate metadata.')
        used.add(title)
        result['formats'][fmt] = dict(**binding(scripts, fmt), seo=seo, seo_hash=fingerprint(seo))
        (directory / f'latest_seo_{fmt}.txt').write_text(json.dumps(seo, indent=2), encoding='utf-8')
    append_record(ROOT / 'database/seo.json', result)
    return result


if __name__ == '__main__':
    safe_run(run, 'SEO Agent')
