"""Reject broken inputs before the editor can substitute stale or blank media."""
import json
import math
from pathlib import Path
import subprocess

from PIL import Image


def probe(path, kind):
    path = Path(path)
    if not path.is_file() or not path.stat().st_size:
        raise ValueError(f'No usable {kind}.')
    if kind == 'photo':
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            image.load()
            if min(image.size) < 240:
                raise ValueError('Photo too small.')
        return None
    data = subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json',
                           str(path)], check=True, capture_output=True, timeout=30)
    info = json.loads(data.stdout)
    duration = float(info['format']['duration'])
    if not math.isfinite(duration) or duration <= 0 or not any(
            s['codec_type'] == kind for s in info['streams']):
        raise ValueError(f'Invalid {kind} input.')
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(path),
                    '-map', '0:' + kind[0] + ':0', '-f', 'null', '-'],
                   check=True, capture_output=True, timeout=180)
    return duration
