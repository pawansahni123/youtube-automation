"""US narration, with provider timing and per-script validation."""
import asyncio
import base64
import os
from pathlib import Path
import re
import time

import edge_tts
import requests

from _content_guard import active_formats, latest, save_proof
from _pipeline_utils import safe_run
from _media_checks import probe

ROOT = Path(__file__).resolve().parents[1]
VOICE = os.getenv('EDGE_TTS_VOICE', 'en-US-GuyNeural')
RATES = {'short': os.getenv('EDGE_TTS_SHORT_RATE', '+5%'),
         'long': os.getenv('EDGE_TTS_LONG_RATE', '-3%')}


async def edge(text, path, fmt):
    # Keep the speaker consistent, vary pace and let punctuation control pauses.
    stream = edge_tts.Communicate(text, VOICE, rate=RATES[fmt], boundary='WordBoundary',
                                  receive_timeout=120)
    cues = []
    with path.open('wb') as output:
        async for part in stream.stream():
            if part['type'] == 'audio':
                output.write(part['data'])
            elif part['type'] == 'WordBoundary':
                start = part['offset'] / 1e7
                cues.append([start, start + part['duration'] / 1e7, part['text']])
    return cues


def eleven(text, path, fmt):
    voice = os.getenv('ELEVENLABS_VOICE_ID', '21m00Tcm4TlvDq8ikWAM')
    url = f'https://api.elevenlabs.io/v1/text-to-speech/{voice}/with-timestamps'
    body = {'text': text, 'model_id': 'eleven_multilingual_v2',
            'voice_settings': {'stability': 0.43 if fmt == 'short' else 0.58, 'similarity_boost': 0.75}}
    for attempt in range(3):
        response = requests.post(url, headers={'xi-api-key': os.environ['ELEVENLABS_API_KEY']},
                                 json=body, timeout=(12, 240 if fmt == 'long' else 90))
        if response.status_code == 429 and attempt < 2:
            time.sleep(10 * (2 ** attempt))
            continue
        response.raise_for_status()  # An ambiguous paid request is never resubmitted.
        obj = response.json()
        path.write_bytes(base64.b64decode(obj['audio_base64'], validate=True))
        timing = obj['alignment']
        return [[timing['character_start_times_seconds'][match.start()],
                 timing['character_end_times_seconds'][match.end() - 1], match.group()]
                for match in re.finditer(r'\S+', ''.join(timing['characters']))]


def validate_timing(duration, cues, words, fmt):
    low, high = (30, 50) if fmt == 'short' else (300, 480)
    if not low <= duration <= high or not 95 <= 60 * words / duration <= 215:
        raise ValueError(f'{fmt} pacing or duration outside target ({duration:.1f}s).')
    if not cues or cues[0][0] > 1 or abs(duration - cues[-1][1]) > 2:
        raise ValueError('Narration lacks usable speech boundaries.')
    last = -1
    for start, end, word in cues:
        if not (0 <= start < end <= duration + .5 and start >= last and word.strip()):
            raise ValueError('Invalid speech timing.')
        last = start


def run():
    record = latest(ROOT / 'database/scripts.json')
    directory = ROOT / 'assets/audio'
    directory.mkdir(parents=True, exist_ok=True)
    for fmt in active_formats(record):
        script = record[fmt + '_script']
        text = ' '.join(s['narration'].strip() for s in script['sections'])
        output = directory / f'latest_voiceover_{fmt}.mp3'
        temporary = output.with_suffix('.partial.mp3')
        provider = 'elevenlabs' if os.getenv('ELEVENLABS_API_KEY') else 'edge'
        if provider == 'elevenlabs':
            cues = eleven(text, temporary, fmt)
        else:
            for attempt in range(3):
                try:
                    cues = asyncio.run(edge(text, temporary, fmt))
                    break
                except (OSError, asyncio.TimeoutError, edge_tts.exceptions.EdgeTTSException):
                    if attempt == 2:
                        raise
                    time.sleep(3 * (attempt + 1))
        duration = probe(temporary, 'audio')
        validate_timing(duration, cues, len(text.split()), fmt)
        temporary.replace(output)
        save_proof(ROOT, record, fmt, output, 'voice', provider=provider, duration=duration, cues=cues)
        print(f'{fmt} narration verified: {provider}, {duration:.1f}s')


if __name__ == '__main__':
    safe_run(run, 'Voice Agent')
