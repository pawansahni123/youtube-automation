"""Use speech timings, verified scenes and a subject-aware crop for each format."""

import os
import json
import shutil
import subprocess
import tempfile
from _pipeline_utils import safe_run
from _content_guard import active_formats, read_proof, check_file, save_proof
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SCRIPTS_DB_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "scripts.json")
MEDIA_DB_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "media.json")
AUDIO_DIR = os.path.join(os.path.dirname(__file__), "..", "assets", "audio")
OUTPUT_DIR = os.path.join(os.path.dirname(__file__), "..", "assets", "final_videos")

# (width, height) per format
RESOLUTIONS = {
    "short": (1080, 1920),  # vertical 9:16
    "long": (1920, 1080),   # horizontal 16:9
}


def check_ffmpeg():
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        raise EnvironmentError(
            "FFmpeg not found on PATH. Install it and make sure 'ffmpeg' and "
            "'ffprobe' work from a new terminal window before running this agent."
        )


def load_latest(path, label):
    if not os.path.exists(path):
        raise FileNotFoundError(f"No {os.path.basename(path)} found. Run the earlier agents first.")
    with open(path, "r") as f:
        history = json.load(f)
    if not history:
        raise ValueError(f"{os.path.basename(path)} is empty.")
    return history[-1]


def get_audio_duration(path):
    result = subprocess.run(
        ["ffprobe", "-v", "quiet", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True,
    )
    return float(result.stdout.strip())


def compute_section_durations(sections, total_duration):
    """Split total_duration across sections proportional to word count."""
    word_counts = [max(len(s["narration"].split()), 1) for s in sections]
    total_words = sum(word_counts)
    durations = [total_duration * (wc / total_words) for wc in word_counts]
    return durations


def opening_visual_durations(durations):
    """Start the replay at 1.5 seconds and keep it on screen through second six."""
    total = sum(durations)
    if total <= 6:
        raise ValueError("The Short needs enough runtime for its opening and explanation.")
    opening_end = max(6.0, sum(durations[:2]))
    remaining = total - opening_end
    scale = remaining / sum(durations[2:])
    return [1.5, opening_end - 1.5] + [duration * scale for duration in durations[2:]]


def format_srt_time(seconds):
    seconds, ms = divmod(max(0, round(seconds * 1000)), 1000)
    minutes, s = divmod(seconds, 60)
    h, m = divmod(minutes, 60)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def timed_captions(cues, size):
    lines = []
    for i in range(0, len(cues), size):
        group = cues[i:i+size]
        lines.extend([str(i//size + 1),
                      format_srt_time(group[0][0]) + ' --> ' + format_srt_time(group[-1][1]),
                      ' '.join(c[2] for c in group), ''])
    return '\n'.join(lines)


def beat_durations(sections, cues, duration):
    # Locate each boundary among the provider's actual word timestamps.
    counts = [len(s['narration'].split()) for s in sections]
    edges = [0]
    for i in range(1, len(counts)):
        at = min(len(cues)-1, round(len(cues)*sum(counts[:i])/sum(counts)))
        edges.append(cues[at][0])
    edges.append(duration)
    lengths = [b-a for a, b in zip(edges, edges[1:])]
    if min(lengths) < .15:
        raise ValueError('Missing speech for a scene.')
    return lengths


def chunk_words(narration, max_words=5):
    """Break narration into short caption-sized word groups (readable on screen at once)."""
    words = narration.split()
    return [" ".join(words[i:i + max_words]) for i in range(0, len(words), max_words)]


def build_srt_captions(sections, durations, max_words=5):
    """Build an SRT subtitle file's contents, evenly spreading each section's
    caption chunks across that section's allotted duration."""
    lines = []
    index = 1
    current_time = 0.0

    for section, duration in zip(sections, durations):
        chunks = chunk_words(section["narration"], max_words=max_words)
        if not chunks:
            current_time += duration
            continue

        per_chunk_duration = duration / len(chunks)
        for chunk in chunks:
            start = current_time
            end = current_time + per_chunk_duration
            lines.append(f"{index}")
            lines.append(f"{format_srt_time(start)} --> {format_srt_time(end)}")
            lines.append(chunk)
            lines.append("")  # blank line separates SRT entries
            index += 1
            current_time = end

    return "\n".join(lines)


def build_section_clip(media_item, duration, resolution, temp_dir, index):
    """Turn one media file (video or photo) into a normalized silent clip of `duration` seconds."""
    width, height = resolution
    output_path = os.path.join(temp_dir, f"clip_{index:02d}.mp4")

    zoom = media_item.get("zoom", 1)
    zoom_width = round(width * zoom / 2) * 2
    zoom_height = round(height * zoom / 2) * 2
    cx, cy = media_item.get("center", [.5, .5])
    scale_filter = (f"scale={zoom_width}:{zoom_height}:force_original_aspect_ratio=increase,"
                    f"crop={width}:{height}:x='clip(iw*{cx}-ow/2,0,iw-ow)':y='clip(ih*{cy}-oh/2,0,ih-oh)',setsar=1")

    if media_item["type"] == "video" and media_item["file"]:
        cmd = [
            "ffmpeg", "-y",
            "-stream_loop", "-1", "-i", media_item["file"],
            "-t", str(duration),
            "-vf", f"{scale_filter},fps=30",
            "-an", "-pix_fmt", "yuv420p",
            output_path,
        ]
    elif media_item["type"] == "photo" and media_item["file"]:
        cmd = [
            "ffmpeg", "-y",
            "-loop", "1", "-i", media_item["file"],
            "-t", str(duration),
            "-vf", f"{scale_filter},fps=30",
            "-an", "-pix_fmt", "yuv420p",
            output_path,
        ]
    else:
        raise ValueError(f'No usable footage for section {index}.')

    subprocess.run(cmd, capture_output=True, check=True)
    return output_path


def concat_clips(clip_paths, temp_dir, output_path):
    list_file = os.path.join(temp_dir, "concat_list.txt")
    with open(list_file, "w") as f:
        for clip in clip_paths:
            # FFmpeg concat demuxer needs forward slashes / escaped paths
            f.write(f"file '{os.path.abspath(clip).replace(os.sep, '/')}'\n")

    cmd = [
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0", "-i", list_file,
        "-c", "copy",
        output_path,
    ]
    subprocess.run(cmd, capture_output=True, check=True)


# SRT defaults to a small ASS canvas. Set the Shorts canvas explicitly so
# font size and margins are output pixels, rather than scaling captions onto
# the subject's face. Leave room below for the title and right-side controls.
CAPTION_STYLES = {
    "short": "PlayResX=1080,PlayResY=1920,FontName=Arial,FontSize=58,Bold=1,"
             "PrimaryColour=&H00FFFFFF,"
             "OutlineColour=&H00000000,BorderStyle=1,Outline=3,Shadow=0,"
             "Alignment=2,MarginV=380,MarginL=100,MarginR=220",
    "long": "FontName=Arial,FontSize=14,Bold=1,PrimaryColour=&H00FFFFFF,"
            "OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=0,"
            "Alignment=2,MarginV=80",
}


def mux_audio_video_with_captions(video_filename, audio_path, captions_filename, output_path, script_type, cwd):
    """Burns in captions.srt onto the video and muxes with the voiceover audio.
    Runs with cwd=temp_dir and uses relative filenames for video/captions so we
    never have to escape colons/backslashes in Windows paths for the subtitles filter."""
    style = CAPTION_STYLES[script_type]
    cmd = [
        "ffmpeg", "-y",
        "-i", video_filename,
        "-i", audio_path,
        "-filter_complex", f"[0:v]subtitles={captions_filename}:force_style='{style}'[v]",
        "-map", "[v]", "-map", "1:a:0",
        "-c:v", "libx264", "-preset", "medium", "-crf", "20",
        "-af", "loudnorm=I=-16:TP=-1.5:LRA=9", "-ar", "48000",
        "-c:a", "aac", "-b:a", "192k", "-ac", "2",
        "-shortest",
        output_path,
    ]
    subprocess.run(cmd, capture_output=True, check=True, cwd=cwd)


def assemble_video(script, media_manifest, audio_path, script_type, cues):
    resolution = RESOLUTIONS[script_type]
    sections = script["sections"]

    print(f"[Editor Agent] ({script_type}) Measuring voiceover duration...")
    total_duration = get_audio_duration(audio_path)
    durations = beat_durations(sections, cues, total_duration)

    media_by_section = {m["section"]: m for m in media_manifest}
    if len(media_manifest) != len(sections) or set(media_by_section) != set(range(1, len(sections)+1)):
        raise ValueError('Missing or duplicate media section.')
    visual_durations = durations
    if script_type == "short" and script.get("action_opening"):
        for index in (1, 2):
            clip = media_by_section.get(index, {})
            if clip.get("type") != "video" or not clip.get("file"):
                raise ValueError("The Short opening needs a video and its close-up replay.")
        visual_durations = opening_visual_durations(durations)

    with tempfile.TemporaryDirectory() as temp_dir:
        clip_paths = []
        for i, (section, duration) in enumerate(zip(sections, visual_durations), start=1):
            media_item = media_by_section.get(i, {"type": None, "file": None})
            print(f"[Editor Agent] ({script_type}) Building clip {i}/{len(sections)} "
                  f"[{section['label']}] -- {duration:.1f}s...")
            clip_path = build_section_clip(media_item, duration, resolution, temp_dir, i)
            clip_paths.append(clip_path)

        print(f"[Editor Agent] ({script_type}) Concatenating clips...")
        silent_video_path = os.path.join(temp_dir, "silent_video.mp4")
        concat_clips(clip_paths, temp_dir, silent_video_path)

        print(f"[Editor Agent] ({script_type}) Generating captions...")
        captions_content = timed_captions(cues, 3 if script_type == 'short' else 5)
        captions_path = os.path.join(temp_dir, "captions.srt")
        with open(captions_path, "w", encoding="utf-8") as f:
            f.write(captions_content)

        os.makedirs(OUTPUT_DIR, exist_ok=True)
        final_path = os.path.abspath(os.path.join(OUTPUT_DIR, f"final_{script_type}.mp4"))
        print(f"[Editor Agent] ({script_type}) Burning in captions + adding voiceover audio "
              f"(this step re-encodes, may take a bit longer)...")
        mux_audio_video_with_captions(
            "silent_video.mp4", os.path.abspath(audio_path), "captions.srt",
            final_path, script_type, cwd=temp_dir,
        )

    return final_path, visual_durations


def validate_media(record, fmt, items):
    if not record[fmt + '_script'].get('reviewed'):
        raise ValueError('Missing editorial approval.')
    for item in items:
        if not all(item.get(k) for k in ('creator', 'asset_id', 'license', 'source', 'visual_pass')):
            raise ValueError('Missing rights or visual review.')
        check_file(record, fmt, item['file'], item['proof'], 'media')


def run():
    check_ffmpeg()
    record = load_latest(SCRIPTS_DB_PATH, 'scripts')
    media = load_latest(MEDIA_DB_PATH, 'media')
    if media['script_timestamp'] != record['timestamp']:
        raise ValueError('Mismatched media manifest.')
    for fmt in active_formats(record):
        path = Path(AUDIO_DIR) / f'latest_voiceover_{fmt}.mp3'
        voice = read_proof(ROOT, record, fmt, path, 'voice')
        items = media[fmt + '_media']
        validate_media(record, fmt, items)
        output, durations = assemble_video(record[fmt + '_script'], items, str(path), fmt, voice['cues'])
        save_proof(ROOT, record, fmt, output, 'render', voice_hash=voice['sha256'],
                   scenes=[{'seconds': d, 'type': item['type']} for d, item in zip(durations, items)])


if __name__ == "__main__":
    safe_run(run, "Editor Agent")
