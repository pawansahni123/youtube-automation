"""Experimental weights. Keep all channel-derived scores in the private folder."""
import datetime as dt
from statistics import median
from _content_guard import normalize_title

WEIGHTS = {'demand': 25, 'history': 25, 'retention': 20, 'relevance': 15,
           'opportunity': 10, 'feasibility': 5}
PILLARS = ('abilities', 'danger', 'strange', 'intelligence', 'survival')


def growth_deltas(candidates, history, now):
    previous = {}
    for row in history[-24:]:
        when = dt.datetime.fromisoformat(row['timestamp'])
        elapsed = (now - when).total_seconds() / 3600
        if 1 <= elapsed <= 48:
            for video in row['candidates_considered']:
                previous[video['video_id']] = (elapsed, video['views'])
    for item in candidates:
        old = previous.get(item['video_id'])
        item['growth_per_hour'] = (round((item['views'] - old[1]) / old[0], 2)
                                   if old and item['views'] >= old[1] else None)
    return candidates


def score_topic(topic, candidates, signals):
    subject = set(normalize_title(topic['source_subject']).split()) - {'the', 'a', 'of'}
    def match(title):
        return bool(subject & set(normalize_title(title).split()))
    peers = [x for x in candidates if match(x['title'])]
    speeds = [x['growth_per_hour'] for x in peers if x.get('growth_per_hour') is not None]
    pool = [x['growth_per_hour'] for x in candidates if x.get('growth_per_hour') is not None]
    related = [row for row in signals if row[1] and match(row[0])]
    retention = [row[3] for row in related if row[3] is not None]
    def percentile(value, values):
        return 100 * sum(x < value or (0.5 if x == value else 0) for x in values) / len(values)
    def performance(row):
        return row[1] + row[2] * 100
    components = dict(
        demand=percentile(median(speeds), pool) if speeds else None,
        history=percentile(median(map(performance, related)), list(map(performance, signals))) if related else None,
        retention=min(100, median(retention)) if retention else None,
        relevance=100 if topic['pillar'] in PILLARS else 0,
        opportunity=100 / len(peers) if peers else None,
        feasibility=topic['footage_confidence'] * 100)
    coverage = sum(WEIGHTS[k] for k, value in components.items() if value is not None)
    total = sum(WEIGHTS[k] * value for k, value in components.items() if value is not None)
    return dict(components=components, coverage=coverage, score=round(total / coverage, 2),
                samples=len(related), weights=WEIGHTS, version=1)


def choose(options, candidates, signals, recent):
    scored = []
    for item in options:
        if (item.get('pillar') not in PILLARS or item.get('wildlife') is not True
                or not 0 <= item.get('footage_confidence', -1) <= 1):
            continue
        if any(normalize_title(row.get('source_subject', '')) == normalize_title(item['source_subject'])
               for row in recent[-8:]):
            continue
        if len(recent) >= 2 and all(row.get('pillar') == item['pillar'] for row in recent[-2:]):
            continue
        ranking = score_topic(item, candidates, signals)
        # Shrink missing data towards neutral instead of rewarding empty evidence.
        ranking['adjusted'] = 50 + (ranking['score'] - 50) * ranking['coverage'] / 100
        scored.append((item, ranking))
    if not scored:
        raise ValueError('No eligible fresh wildlife angle.')
    return max(scored, key=lambda pair: pair[1]['adjusted'])
