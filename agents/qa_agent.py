"""Check the final streams, narration, scene timing and subject after cropping.
Production scripts require positive visual review. Legacy records cannot be uploaded.
"""

import os
from _pipeline_utils import safe_run, GEMINI_API_KEYS
from _content_guard import active_formats, file_sha256, load_history, binding, read_proof, append_record
import re
import json
import subprocess
import datetime
from _vision import review, frame

PROJECT_ROOT = os.path.join(os.path.dirname(__file__), "..")
FINAL_VIDEOS_DIR = os.path.join(PROJECT_ROOT, "assets", "final_videos")
AUDIO_DIR = os.path.join(PROJECT_ROOT, "assets", "audio")
QA_DB_PATH = os.path.join(PROJECT_ROOT, "database", "qa_reports.json")
SCRIPTS_DB_PATH = os.path.join(PROJECT_ROOT, "database", "scripts.json")

EXPECTED_RESOLUTIONS = {
    "short": (1080, 1920),
    "long": (1920, 1080),
}

# If more than this fraction of the video is solid black, treat it as a
# likely media-download failure rather than intentional content.
MAX_BLACK_RATIO = 0.0

# How much the final video's duration is allowed to differ from the
# voiceover's duration before we flag it as a mismatch (seconds).
MAX_DURATION_DRIFT_SECONDS = 1.0

def run_ffprobe_json(path):
    result = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", path],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe could not read {path}: {result.stderr.strip()}")
    return json.loads(result.stdout)


def check_streams_and_resolution(path, format_name, issues):
    info = run_ffprobe_json(path)
    streams = info.get("streams", [])
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    if not video_streams:
        issues.append(f"[{format_name}] No video stream found in the file at all.")
        return None

    if not audio_streams:
        issues.append(f"[{format_name}] No audio stream found -- voiceover audio is missing.")

    width = video_streams[0].get("width")
    height = video_streams[0].get("height")
    expected_w, expected_h = EXPECTED_RESOLUTIONS[format_name]
    if (width, height) != (expected_w, expected_h):
        issues.append(
            f"[{format_name}] Resolution is {width}x{height}, expected {expected_w}x{expected_h}."
        )

    duration = float(info.get("format", {}).get("duration", 0))
    return duration


def check_duration_matches_audio(final_duration, format_name, issues):
    if final_duration < 2.0:
        issues.append(f"[{format_name}] Final video is suspiciously short ({final_duration:.1f}s).")
    audio_path = os.path.join(AUDIO_DIR, f"latest_voiceover_{format_name}.mp3")
    if not os.path.exists(audio_path):
        issues.append(f"[{format_name}] Voiceover file is missing; duration cannot be verified.")
        return

    try:
        audio_info = run_ffprobe_json(audio_path)
        audio_duration = float(audio_info.get("format", {}).get("duration", 0))
    except Exception:
        issues.append(f"[{format_name}] Voiceover cannot be read; duration cannot be verified.")
        return

    drift = abs(final_duration - audio_duration)
    if drift > MAX_DURATION_DRIFT_SECONDS:
        issues.append(
            f"[{format_name}] Final video duration ({final_duration:.1f}s) doesn't match "
            f"the voiceover duration ({audio_duration:.1f}s) -- drift of {drift:.1f}s. "
            f"Audio and visuals may be out of sync."
        )

def check_black_screen_ratio(path, format_name, total_duration, issues):
    """Uses FFmpeg's blackdetect filter to measure how much of the video is
    solid black -- a strong signal that Media Agent couldn't find clips and
    Editor Agent silently filled sections with black."""
    if total_duration <= 0:
        return

    result = subprocess.run(
        ["ffmpeg", "-i", path, "-vf", "blackdetect=d=0.5:pic_th=0.98", "-an", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        issues.append(f"[{format_name}] FFmpeg black-screen analysis failed.")
        return
    black_durations = re.findall(r"black_duration:([\d.]+)", result.stderr)
    total_black = sum(float(d) for d in black_durations)
    ratio = total_black / total_duration

    if ratio > MAX_BLACK_RATIO:
        issues.append(
            f"[{format_name}] {ratio * 100:.0f}% of the video is solid black "
            f"(threshold is {MAX_BLACK_RATIO * 100:.0f}%) -- Media Agent likely failed to find "
            f"clips for multiple sections. Check database/media.json for sections with "
            f"\"type\": null."
        )


def final_review(path, fmt, record, scenes):
    subject = record['topic']['source_subject']
    elapsed = 0
    times = []
    for scene in scenes:
        times.append(elapsed + min(scene['seconds'] * .5, 1.5))
        elapsed += scene['seconds']
    for start in range(0, len(times), 6):
        frames = [frame(path, t) for t in times[start:start+6]]
        sections = record[fmt + '_script']['sections'][start:start+6]
        result = review('Review the cropped, captioned frames in order. Reject blank or corrupt footage, '
                        'a badly cut off subject, wrong animal, misleading action or illegible text. '
                        'Allow habitat scenes where appropriate. Return JSON {"passed":true} only if all pass. '
                        + json.dumps([subject, [s['narration'] for s in sections]]), frames)
        if result.get('passed') is not True:
            raise ValueError('Cropped visual review failed.')


def check_video(format_name, opening_shot=None):
    """Run all checks for one format (short/long). Returns (issues, checked: bool)."""
    path = os.path.join(FINAL_VIDEOS_DIR, f"final_{format_name}.mp4")
    if not os.path.exists(path):
        return [], False  # nothing to check, this format wasn't generated this run

    issues = []
    print(f"[QA Agent] Checking {format_name} video: streams, resolution, duration...")
    duration = check_streams_and_resolution(path, format_name, issues)

    if duration is not None:
        check_duration_matches_audio(duration, format_name, issues)
        print(f"[QA Agent] Checking {format_name} video: black-screen ratio...")
        check_black_screen_ratio(path, format_name, duration, issues)

    return issues, True


def production_checks(record, fmt, path):
    voice = read_proof(PROJECT_ROOT, record, fmt, os.path.join(AUDIO_DIR, f'latest_voiceover_{fmt}.mp3'), 'voice')
    render = read_proof(PROJECT_ROOT, record, fmt, path, 'render')
    if render['voice_hash'] != voice['sha256'] or not record[fmt + '_script'].get('reviewed'):
        raise ValueError('Narration or script changed after approval.')
    final_review(path, fmt, record, render['scenes'])
    result = subprocess.run(['ffmpeg', '-nostdin', '-v', 'info', '-xerror', '-i', path,
                             '-af', 'silencedetect=n=-45dB:d=3,volumedetect',
                             '-vf', 'freezedetect=n=-55dB:d=2', '-f', 'null', '-'],
                            capture_output=True, text=True, timeout=300, check=True)
    stats = result.stderr
    peak = re.search(r'max_volume: ([\d.-]+) dB', stats)
    if not peak or float(peak[1]) < -32 or 'silence_start:' in stats:
        raise ValueError('Voice is too quiet or contains a long silence.')
    for start in re.findall(r'freeze_start: ([\d.]+)', stats):
        end = 0
        for scene in render['scenes']:
            end += scene['seconds']
            if end > float(start) + .1:
                if scene['type'] == 'video':
                    raise ValueError('Frozen video requires review.')
                break


def save_report(all_issues, checked_formats, script_record, hashes):
    record = dict(timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                  checked_formats=checked_formats, passed=not all_issues, issues=all_issues,
                  script_timestamp=script_record['timestamp'], video_sha256=hashes)
    if 'run_id' in script_record:
        record['bindings'] = {fmt: binding(script_record, fmt) for fmt in checked_formats}
    append_record(QA_DB_PATH, record)


def run():
    print("[QA Agent] Reviewing Editor Agent's output before it goes any further...")

    all_issues = []
    checked_formats = []
    scripts = load_history(SCRIPTS_DB_PATH)
    if not scripts:
        raise ValueError('No scripts found to validate against.')
    script_record = scripts[-1]
    hashes = {}

    for format_name in active_formats(script_record):
        script = script_record[f"{format_name}_script"]
        opening_shot = script["sections"][0]["visual_suggestion"] if (
            format_name == "short" and script.get("action_opening")
        ) else None
        issues, was_checked = check_video(format_name, opening_shot)
        if was_checked:
            checked_formats.append(format_name)
            path = os.path.join(FINAL_VIDEOS_DIR, f'final_{format_name}.mp4')
            hashes[format_name] = file_sha256(path)
            if 'run_id' in script_record:
                try:
                    production_checks(script_record, format_name, path)
                except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
                    issues.append(f'[{format_name}] Production QA failed: {error}')
            script_time = datetime.datetime.fromisoformat(script_record['timestamp'])
            if script_time.tzinfo is None:
                raise ValueError('Script timestamp must include a timezone.')
            for artifact in (path, os.path.join(AUDIO_DIR, f'latest_voiceover_{format_name}.mp3')):
                if os.path.exists(artifact) and os.path.getmtime(artifact) + 2 < script_time.timestamp():
                    issues.append(f'[{format_name}] Output predates the current script; regenerate voice and video.')
        else:
            issues.append(f'[{format_name}] Expected video is missing.')
        all_issues.extend(issues)

    save_report(all_issues, checked_formats, script_record, hashes)
    if not checked_formats:
        raise FileNotFoundError("No final videos found to check. Run editor_agent.py first.")

    if all_issues:
        print("\n[QA Agent] FOUND PROBLEMS WITH THE EDIT:")
        for issue in all_issues:
            print(f"  - {issue}")
        raise RuntimeError(
            f"QA check failed with {len(all_issues)} issue(s) -- see above. "
            f"Stopping before Thumbnail/SEO/Upload so nothing broken gets published. "
            f"Full report saved to database/qa_reports.json."
        )

    print(f"\n[QA Agent] All checks passed for: {', '.join(checked_formats)}. Editor Agent did its job correctly.")


if __name__ == "__main__":
    safe_run(run, "QA Agent")
