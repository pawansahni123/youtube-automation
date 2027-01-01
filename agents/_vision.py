"""Require a positive subject review for every scene. Unavailable is not a pass."""
import base64
import json
import subprocess

import requests

from _pipeline_utils import (GEMINI_API_KEYS, GEMINI_MODEL_NAME, OPENROUTER_API_KEY,
                             parse_json_response)


def frame(path, second):
    result = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(second), '-i', str(path),
                             '-frames:v', '1', '-vf', 'scale=384:384:force_original_aspect_ratio=decrease',
                             '-f', 'image2pipe', '-vcodec', 'mjpeg', '-'],
                            check=True, capture_output=True, timeout=30)
    if not result.stdout:
        raise ValueError('Missing review frame.')
    return base64.b64encode(result.stdout).decode('ascii')


def review(prompt, frames):
    if GEMINI_API_KEYS:
        try:
            parts = [{'text': prompt}] + [{'inline_data': {'mime_type': 'image/jpeg', 'data': f}}
                                          for f in frames]
            response = requests.post('https://generativelanguage.googleapis.com/v1beta/models/' +
                                     GEMINI_MODEL_NAME + ':generateContent',
                                     params={'key': GEMINI_API_KEYS[0]},
                                     json={'contents': [{'parts': parts}]}, timeout=65)
            response.raise_for_status()
            return parse_json_response(response.json()['candidates'][0]['content']['parts'][0]['text'])
        except (ValueError, KeyError, TypeError, IndexError, requests.RequestException):
            pass
    if OPENROUTER_API_KEY:
        content = [{'type': 'text', 'text': prompt}] + [
            {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + f}} for f in frames]
        response = requests.post('https://openrouter.ai/api/v1/chat/completions',
                                 headers={'Authorization': 'Bearer ' + OPENROUTER_API_KEY},
                                 json={'model': 'openrouter/free',
                                       'messages': [{'role': 'user', 'content': content}]}, timeout=65)
        response.raise_for_status()
        return parse_json_response(response.json()['choices'][0]['message']['content'])
    raise ValueError('Visual review unavailable.')


def position_subjects(script, items, subject):
    shots = [item for item in items if not item.get('replay_of')]
    for start in range(0, len(shots), 6):
        batch = shots[start:start+6]
        frames, instructions = [], []
        for shot in batch:
            beat = script['sections'][shot['section']-1]
            times = [0] if shot['type'] == 'photo' else [0, min(1.2, shot['seconds'] * .65)]
            frames.extend(frame(shot['file'], t) for t in times)
            instructions.append([shot['section'], len(times), beat['visual_suggestion'], beat['narration']])
        result = review('Check wildlife footage. Each row gives section, frame count, expected action, speech. '
                        'Reject wrong species, missing action in the opening, visual contradictions, '
                        'irrelevant or broken footage. Context shots may illustrate habitat. '
                        'For every row return JSON {"shots":[{"section":1,"matches":true,"x":0.5,"y":0.5}]}. '
                        'x,y are normalized subject center coordinates. Subject and rows: '
                        + json.dumps([subject, instructions]), frames)
        if len(result.get('shots', [])) != len(batch):
            raise ValueError('Incomplete visual review.')
        for item, response in zip(batch, result['shots']):
            if (response['section'] != item['section'] or response.get('matches') is not True or
                    not all(0 <= response[k] <= 1 for k in ('x', 'y'))):
                raise ValueError(f"Scene {item['section']} requires replacement or review.")
            item['center'] = [response['x'], response['y']]
            item['visual_pass'] = True
    for shot in items:
        if shot.get('replay_of'):
            original = items[shot['replay_of']-1]
            shot.update(center=original['center'], visual_pass=original['visual_pass'])
