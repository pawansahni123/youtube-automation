"""Local checks that prevent stale or duplicate uploads. No network calls."""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from contextlib import contextmanager
import unicodedata


def load_history(path):
    path = Path(path)
    if not path.exists():
        return []
    try:
        history = json.loads(path.read_text(encoding='utf-8-sig'))
    except (ValueError, OSError) as exc:
        raise ValueError(f'Cannot read {path.name}; repair history before continuing.') from exc
    if not isinstance(history, list) or any(not isinstance(row, dict) for row in history):
        raise ValueError(f'{path.name} must contain a list of records.')
    return history


def write_json_atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix=path.name + '.', suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, indent=2, ensure_ascii=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


@contextmanager
def exclusive(path):
    """The OS releases this lock even if the writer dies."""
    path = Path(str(path) + '.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as stream:
        if os.name == 'nt':
            import msvcrt
            if not stream.tell():
                stream.write(b'0')
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def append_record(path, record):
    if not isinstance(record, dict):
        raise ValueError('Expected a record object.')
    with exclusive(path):
        history = load_history(path)
        if history:
            write_json_atomic(str(path) + '.bak', history)
        write_json_atomic(path, history + [record])


def latest(path):
    history = load_history(path)
    if not history:
        raise ValueError(f'No records in {Path(path).name}.')
    return history[-1]


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def binding(record, fmt):
    if fmt not in active_formats(record):
        raise ValueError(f'Inactive format {fmt}')
    if os.getenv('GITHUB_ACTIONS') and record['run_id'] != os.environ['GITHUB_RUN_ID']:
        raise ValueError('Script belongs to another workflow run.')
    return dict(run_id=record['run_id'], topic_id=record['topic_id'], research_id=record['research_id'],
                script_timestamp=record['timestamp'], format=fmt,
                script_hash=fingerprint(record[fmt + '_script']))


def verify_binding(record, fmt, proof):
    if any(proof.get(k) != v for k, v in binding(record, fmt).items()):
        raise ValueError(f'Stale or mismatched {fmt} artifact.')


def receipt(record, fmt, path, stage, **extra):
    return dict(**binding(record, fmt), path=Path(path).name, sha256=file_sha256(path),
                stage=stage, agent_version=os.environ.get('GITHUB_SHA', 'local-v2'),
                validated=True, **extra)


def check_file(record, fmt, path, proof, stage):
    verify_binding(record, fmt, proof)
    if not (proof.get('validated') is True and proof.get('stage') == stage
            and proof.get('path') == Path(path).name and proof.get('sha256') == file_sha256(path)):
        raise ValueError(f'Invalid {stage} artifact for {fmt}.')


def proof_path(project, fmt, stage):
    return Path(project) / 'assets' / 'run_state' / f'{fmt}_{stage}.json'


def save_proof(project, record, fmt, path, stage, **extra):
    value = receipt(record, fmt, path, stage, **extra)
    write_json_atomic(proof_path(project, fmt, stage), value)
    return value


def read_proof(project, record, fmt, path, stage):
    proof = json.loads(proof_path(project, fmt, stage).read_text(encoding='utf-8'))
    check_file(record, fmt, path, proof, stage)
    return proof


def normalize_title(title):
    title = unicodedata.normalize('NFKC', title).casefold()
    title = re.sub(r'#shorts\b', '', title)
    return ' '.join(re.findall(r'\w+', title))


def short_title(title):
    title = re.sub(r'#shorts\b', '', title, flags=re.I).strip()
    return title[:92].rstrip() + ' #Shorts'


def active_formats(script_record):
    formats = [fmt for fmt in ('short', 'long') if script_record.get(fmt + '_script')]
    if os.getenv('WILDFACTS_FORMAT') == 'long' and formats != ['long']:
        raise ValueError('Only Long requires exactly one Long and no Short.')
    if not formats:
        raise ValueError('Latest script has no active formats.')
    return formats


def validate_seo(seo):
    options = seo['title_variants']
    if len(options) != 5:
        raise ValueError('Exactly five titles required.')
    titles = [row['title'].strip() for row in options]
    if (len(set(map(normalize_title, titles))) != 5 or
            any(not normalize_title(t) or len(t) > 100 or re.search(r'[<>]|#shorts\b', t, re.I) for t in titles)):
        raise ValueError('Duplicate, invalid or empty title.')
    index = seo.get('recommended_title_index')
    if type(index) is not int or not 0 <= index < 5:
        raise ValueError('Invalid SEO title selection.')
    for field, low, high in [('tags', 3, 20), ('hashtags', 1, 5)]:
        tags = seo[field]
        if not isinstance(tags, list) or not low <= len(tags) <= high or any(
                not isinstance(t, str) or not t.strip() for t in tags):
            raise ValueError(f'Invalid {field}')
        if len({x.strip().casefold() for x in tags}) != len(tags):
            raise ValueError(f'Repeated {field}')
    if not all(re.fullmatch(r'#\w+', t) for t in seo['hashtags']):
        raise ValueError('Invalid hashtag.')
    if len(','.join(seo['tags'])) + sum(2 for t in seo['tags'] if ' ' in t) > 500:
        raise ValueError('Tag limit exceeded.')
    desc = seo['description']
    if not desc.strip() or '<' in desc or '>' in desc or len(desc.encode('utf-8')) > 4800:
        raise ValueError('Invalid description.')


def build_upload_plan(project, scripts, seo_record, qa_report, history):
    """Check all active formats before any network operation."""
    project = Path(project)
    stamp = scripts.get('timestamp')
    if not stamp or seo_record.get('script_timestamp') != stamp:
        raise ValueError('SEO is not tied to the current script.')
    if qa_report.get('passed') is not True or qa_report.get('script_timestamp') != stamp:
        raise ValueError('Current script has no matching successful QA report.')
    plan = []
    for fmt in active_formats(scripts):
        path = project / 'assets' / 'final_videos' / f'final_{fmt}.mp4'
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f'Missing or empty {fmt} video.')
        digest = file_sha256(path)
        if qa_report.get('video_sha256', {}).get(fmt) != digest:
            raise ValueError(f'{fmt} video changed since QA or was not checked.')
        if 'run_id' in scripts:
            verify_binding(scripts, fmt, qa_report['bindings'][fmt])
            metadata = seo_record['formats'][fmt]
            verify_binding(scripts, fmt, metadata)
            seo = metadata['seo']
            if fingerprint(seo) != metadata['seo_hash']:
                raise ValueError('SEO changed after validation.')
            validate_seo(seo)
        else:
            # Historical records can be inspected, but upload_agent rejects them.
            seo = seo_record['seo']
        index = seo.get('recommended_title_index', 0)
        if type(index) is not int or not 0 <= index < len(seo['title_variants']):
            raise ValueError('Invalid SEO title selection.')
        title = seo['title_variants'][index]['title'].strip()
        if not normalize_title(title):
            raise ValueError('SEO title is empty.')
        final_title = short_title(title) if fmt == 'short' else re.sub(r'#shorts\b', '', title, flags=re.I).strip()[:100]
        completed = None
        for previous in history:
            if (previous.get('script_timestamp') == stamp and previous.get('format') == fmt
                    and previous.get('video_id') and previous.get('video_sha256') == digest):
                completed = previous['video_id']
                continue
            if previous.get('video_sha256') == digest:
                raise ValueError(f'{fmt} video bytes were already uploaded as {previous.get("video_id")}.')
            if previous.get('format') == fmt and normalize_title(previous.get('title', '')) == normalize_title(final_title):
                raise ValueError(f'{fmt} title already uploaded as {previous.get("video_id")}.')
        if not completed:
            plan.append(dict(format=fmt, path=str(path), title=final_title, video_sha256=digest, seo=seo))
    return plan
