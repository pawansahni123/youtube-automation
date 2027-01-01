"""Select and caption an approved Long frame. Shorts use the opening visual."""

import os
import json
import shutil
import subprocess
import textwrap
from PIL import Image, ImageDraw, ImageFont
from _pipeline_utils import safe_run
from pathlib import Path
from _content_guard import read_proof, save_proof, check_file
from PIL import ImageFilter, ImageStat

SCRIPTS_DB_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "scripts.json")
MEDIA_DB_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "media.json")
THUMBNAIL_DIR = os.path.join(os.path.dirname(__file__), "..", "assets", "thumbnails")

THUMBNAIL_SIZE = (1280, 720)

# Common bold font locations to try, in order (Windows first, then Linux/Mac fallbacks)
FONT_CANDIDATES = [
    r"C:\Windows\Fonts\impact.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\Arial Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]


def load_latest(path):
    if not os.path.exists(path):
        raise FileNotFoundError(f"No {os.path.basename(path)} found. Run the earlier agents first.")
    with open(path, "r") as f:
        history = json.load(f)
    if not history:
        raise ValueError(f"{os.path.basename(path)} is empty.")
    return history[-1]


def find_font(size):
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def get_source_frame(media_item, output_path, at=1.0):
    """Get a still image to use as the thumbnail base -- extract a video frame
    or use the photo directly."""
    if media_item["type"] == "video" and media_item["file"] and os.path.exists(media_item["file"]):
        cmd = [
            "ffmpeg", "-y",
            "-ss", str(at),
            "-i", media_item["file"],
            "-frames:v", "1",
            output_path,
        ]
        subprocess.run(cmd, capture_output=True, check=True)
        return output_path
    elif media_item["type"] == "photo" and media_item["file"] and os.path.exists(media_item["file"]):
        shutil.copy(media_item["file"], output_path)
        return output_path
    else:
        return None


def shorten_for_thumbnail(title, max_words=6):
    """Thumbnails need very few words -- trim the title down to a punchy fragment."""
    words = title.replace("?", "").replace("!", "").split()
    return " ".join(words[:max_words]).upper()


def draw_text_with_outline(draw, position, text, font, fill, outline_fill, outline_width):
    x, y = position
    for dx in range(-outline_width, outline_width + 1):
        for dy in range(-outline_width, outline_width + 1):
            if dx != 0 or dy != 0:
                draw.text((x + dx, y + dy), text, font=font, fill=outline_fill)
    draw.text((x, y), text, font=font, fill=fill)


def build_thumbnail(source_image_path, title_text, output_path, center=(.5, .5)):
    img = Image.open(source_image_path).convert("RGB")

    target_ratio = THUMBNAIL_SIZE[0] / THUMBNAIL_SIZE[1]
    img_ratio = img.width / img.height
    if img_ratio > target_ratio:
        new_width = int(img.height * target_ratio)
        left = round((img.width - new_width) * center[0])
        img = img.crop((left, 0, left + new_width, img.height))
    else:
        new_height = int(img.width / target_ratio)
        top = round((img.height - new_height) * center[1])
        img = img.crop((0, top, img.width, top + new_height))
    img = img.resize(THUMBNAIL_SIZE, Image.LANCZOS)

    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    overlay_draw = ImageDraw.Draw(overlay)
    band_top = 0 if center[1] >= .5 else 444
    overlay_draw.rectangle([0, band_top, THUMBNAIL_SIZE[0], band_top + 276], fill=(0, 0, 0, 120))
    img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")

    draw = ImageDraw.Draw(img)
    font_size = 76

    short_text = shorten_for_thumbnail(title_text)
    wrapped = textwrap.wrap(short_text, width=14)[:3]

    while font_size > 40:
        font = find_font(font_size)
        max_line_width = max(draw.textlength(line, font=font) for line in wrapped)
        if max_line_width <= THUMBNAIL_SIZE[0] - 80:
            break
        font_size -= 8
        wrapped = textwrap.wrap(short_text, width=14)[:3]

    line_height = int(font_size * 1.15)
    total_text_height = line_height * len(wrapped)
    y = band_top + (276 - total_text_height) // 2

    for line in wrapped:
        line_width = draw.textlength(line, font=font)
        x = (THUMBNAIL_SIZE[0] - line_width) // 2
        draw_text_with_outline(draw, (x, y), line, font, fill="white", outline_fill="black", outline_width=6)
        y += line_height

    img.save(output_path, quality=92)
    return output_path


def run():
    root = Path(__file__).resolve().parents[1]
    record = load_latest(SCRIPTS_DB_PATH)
    media = load_latest(MEDIA_DB_PATH)
    if record.get('short_script'):
        read_proof(root, record, 'short', root / 'assets/final_videos/final_short.mp4', 'render')
        print('Short uses the validated opening frame.')
    if not record.get('long_script'):
        return
    directory = Path(THUMBNAIL_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    options = []
    for i, shot in enumerate(media['long_media'][:4]):
        check_file(record, 'long', shot['file'], shot['proof'], 'media')
        path = directory / f'candidate_{i}.jpg'
        get_source_frame(shot, str(path), min(1, (shot['seconds'] or 0) / 2))
        with Image.open(path) as image:
            gray = image.convert('L').resize((320, 180))
            score = ImageStat.Stat(gray.filter(ImageFilter.FIND_EDGES)).mean[0]
            score += ImageStat.Stat(gray).stddev[0] * .25 + abs(shot['center'][1] - .5) * 12
        options.append((score, path, shot['center']))
    _, frame, center = max(options)
    phrase = record['long_script']['thumbnail_phrase']
    if not 2 <= len(phrase.split()) <= 5 or len(phrase) > 32:
        raise ValueError('Expected 2-5 short thumbnail words.')
    output = directory / 'latest_thumbnail.jpg'
    build_thumbnail(frame, phrase, output, center)
    with Image.open(output) as image:
        if image.size != THUMBNAIL_SIZE or output.stat().st_size > 2_000_000:
            raise ValueError('Invalid thumbnail dimensions or size.')
        image.verify()
    save_proof(root, record, 'long', output, 'thumbnail')


if __name__ == "__main__":
    safe_run(run, "Thumbnail Agent")
