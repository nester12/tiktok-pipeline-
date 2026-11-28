# -------------------------------------------------------------------
# Fetch background footage from Google Drive.
# Rotates source videos and remembers recently used time ranges so long
# videos can supply many different non-overlapping background clips.
# -------------------------------------------------------------------
import json
import os
import random
import subprocess

import cv2
import numpy as np
from moviepy.editor import VideoFileClip

SOURCE_FILE_IDS = [
    "1KGqdG2TwoTlrlzwmumV_91EJxnZ3T_Yh",
    "1Bt3VWdc-ZOEMNFA4MF1DFfDkkbBCz7Bd",
    "1xqrtTpdopXkySnZvArgSZp5kb87KhLHs",
    "1tLLb0XXBfxu5KsxSD00vb-PxEvf8b8Xv",
    "1EIOebyFi2HyI2pWgDGBZ5v0g4CnaGJL6",
]

CACHE_DIR = "bg_cache"  # persisted between videos (and between days via actions/cache)
BAD_SOURCES_FILE = os.path.join(CACHE_DIR, "bad_sources.json")
OUTPUT_FILE = "background.mp4"
HISTORY_FILE = "recent_backgrounds.json"
NARRATION_AUDIO = "narration.wav"

# Background only needs to be as long as the narration (+ a small margin).
# Falls back to 75s if the narration has not been generated yet.
DEFAULT_DURATION = 75
DURATION_MARGIN = 1.5
WINDOW_STEP = 8
SAMPLE_FPS = 2
RECENT_SOURCE_LIMIT = 3
TOP_SEGMENTS_TO_CONSIDER = 4
RANGES_PER_SOURCE_LIMIT = 8
OVERLAP_BUFFER = 10


def load_history():
    try:
        if os.path.exists(HISTORY_FILE):
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                sources = data.get("recent_sources", [])
                ranges = data.get("recent_ranges", {})
                if not isinstance(sources, list):
                    sources = []
                if not isinstance(ranges, dict):
                    ranges = {}
                return {
                    "recent_sources": [s for s in sources if s in SOURCE_FILE_IDS][-RECENT_SOURCE_LIMIT:],
                    "recent_ranges": ranges,
                }
            # Backward compatibility with the old list-only history format.
            if isinstance(data, list):
                return {
                    "recent_sources": [s for s in data if s in SOURCE_FILE_IDS][-RECENT_SOURCE_LIMIT:],
                    "recent_ranges": {},
                }
    except Exception as exc:
        print(f"⚠️ Could not read background history: {exc}")
    return {"recent_sources": [], "recent_ranges": {}}


def save_history(history):
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history, f, indent=2)
    except Exception as exc:
        print(f"⚠️ Could not save background history: {exc}")


def remember_source(file_id):
    history = load_history()
    recent = [s for s in history["recent_sources"] if s != file_id]
    recent.append(file_id)
    history["recent_sources"] = recent[-RECENT_SOURCE_LIMIT:]
    save_history(history)


def remember_range(file_id, start, duration):
    history = load_history()
    ranges = history["recent_ranges"]
    source_ranges = ranges.get(file_id, [])
    if not isinstance(source_ranges, list):
        source_ranges = []
    source_ranges.append({
        "start": round(float(start), 2),
        "end": round(float(start + duration), 2),
    })
    ranges[file_id] = source_ranges[-RANGES_PER_SOURCE_LIMIT:]
    history["recent_ranges"] = ranges
    save_history(history)
    print(f"🧠 Remembered source {file_id} at t={start:.0f}s-{start + duration:.0f}s.")


def cache_path(file_id):
    return os.path.join(CACHE_DIR, f"{file_id}.mp4")


def load_bad_sources():
    try:
        with open(BAD_SOURCES_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()


def mark_bad_source(file_id):
    bad = load_bad_sources()
    bad.add(file_id)
    with open(BAD_SOURCES_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(bad), f)


def describe_bad_download(path):
    """Explain why a 'video' isn't a video - usually Drive sent an HTML page."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(4000).decode("utf-8", "ignore").lower()
    except Exception:
        return "no file was written"
    if "<html" in head:
        if "quota" in head or "too many users" in head:
            return f"Google Drive download quota exceeded ({size} bytes of HTML)"
        if "sign in" in head or "accounts.google.com" in head or "access" in head:
            return f"file is not shared as 'Anyone with the link' ({size} bytes of HTML)"
        return f"Google Drive returned an HTML page instead of the video ({size} bytes)"
    return f"file is not a readable video ({size} bytes)"


def download_source_video(file_id, dest):
    print(f"⬇️ Downloading source footage (file id: {file_id})...")
    subprocess.run(
        ["gdown", f"https://drive.google.com/uc?id={file_id}", "-O", dest],
        check=True,
    )


def is_valid_video(path):
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30,
        )
        return float(result.stdout.strip()) > 0
    except Exception:
        return False


def build_source_order():
    recent = load_history()["recent_sources"]
    bad = load_bad_sources()
    usable = [s for s in SOURCE_FILE_IDS if s not in bad]
    if not usable:
        print("⚠️ Every source failed earlier this run; trying them all again as a last resort.")
        usable, bad = list(SOURCE_FILE_IDS), set()
    if bad:
        print(f"⏭️ Skipping {len(bad)} source(s) that already failed this run: {sorted(bad)}")
    fresh = [s for s in usable if s not in recent]
    old = [s for s in usable if s in recent]
    random.shuffle(fresh)
    random.shuffle(old)
    print(f"🎞️ Background pool: {len(fresh)} preferred, {len(old)} recently used.")
    return fresh + old


def get_source(file_id):
    """Return a local path for a source, using the cache when possible."""
    path = cache_path(file_id)
    if os.path.exists(path) and is_valid_video(path):
        print(f"📦 Using cached source {file_id}")
        return path
    for attempt in range(1, 3):
        try:
            if os.path.exists(path):
                os.remove(path)
            download_source_video(file_id, path)
            if is_valid_video(path):
                print(f"✅ Valid download confirmed (file id: {file_id})")
                return path
            reason = describe_bad_download(path)
            print(f"⚠️ {file_id}: {reason} (attempt {attempt}/2).")
            if "html" in reason.lower() and "quota" not in reason.lower():
                break  # permission problems won't fix themselves on retry
        except Exception as exc:
            print(f"⚠️ Download failed (attempt {attempt}/2): {exc}")
    if os.path.exists(path):
        os.remove(path)
    mark_bad_source(file_id)
    return None


def download_valid_source():
    os.makedirs(CACHE_DIR, exist_ok=True)
    for file_id in build_source_order():
        path = get_source(file_id)
        if path:
            remember_source(file_id)
            return file_id, path
    raise RuntimeError("❌ None of the source videos could be downloaded successfully.")


def get_needed_duration():
    override = os.environ.get("BG_DURATION")
    if override:
        return float(override)
    if os.path.exists(NARRATION_AUDIO):
        try:
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", NARRATION_AUDIO],
                capture_output=True, text=True, timeout=30,
            )
            return float(result.stdout.strip()) + DURATION_MARGIN
        except Exception:
            pass
    return DEFAULT_DURATION


def score_motion(video_path, start, duration):
    cap = cv2.VideoCapture(video_path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    frame_interval = max(int(fps / SAMPLE_FPS), 1)
    start_frame = int(start * fps)
    end_frame = int((start + duration) * fps)
    cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)
    prev_gray = None
    diffs = []
    frame_idx = start_frame
    while frame_idx < end_frame:
        ret, frame = cap.read()
        if not ret:
            break
        if (frame_idx - start_frame) % frame_interval == 0:
            small = cv2.resize(frame, (160, 284))
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            if prev_gray is not None:
                diffs.append(np.mean(cv2.absdiff(gray, prev_gray)))
            prev_gray = gray
        frame_idx += 1
    cap.release()
    return float(np.mean(diffs)) if diffs else 0.0


def overlaps_recent(file_id, start, duration):
    recent_ranges = load_history()["recent_ranges"].get(file_id, [])
    end = start + duration
    for item in recent_ranges:
        try:
            old_start = float(item["start"])
            old_end = float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        # Add a small buffer so consecutive clips do not look almost identical.
        if start < old_end + OVERLAP_BUFFER and end > old_start - OVERLAP_BUFFER:
            return True
    return False


def choose_dynamic_segment(video_path, file_id, total_duration, segment_duration):
    if total_duration <= segment_duration:
        return 0.0

    starts = []
    start = 0.0
    while start + segment_duration <= total_duration:
        starts.append(start)
        start += WINDOW_STEP
    final_start = max(total_duration - segment_duration, 0.0)
    if all(abs(s - final_start) > 1.0 for s in starts):
        starts.append(final_start)

    fresh_starts = [s for s in starts if not overlaps_recent(file_id, s, segment_duration)]
    if fresh_starts:
        print(f"🆕 {len(fresh_starts)}/{len(starts)} timestamp windows have not been used recently.")
        starts = fresh_starts
    else:
        print("♻️ All timestamp windows overlap recent clips; recycling the best available section.")

    print(f"🔍 Scoring {len(starts)} candidate background sections...")
    scored = []
    for candidate_start in starts:
        score = score_motion(video_path, candidate_start, min(segment_duration, 15))
        scored.append((candidate_start, score))
        print(f"   t={candidate_start:.0f}s → motion score {score:.2f}")

    scored.sort(key=lambda item: item[1], reverse=True)
    shortlist = scored[:min(TOP_SEGMENTS_TO_CONSIDER, len(scored))]
    weights = [max(score, 0.1) for _, score in shortlist]
    chosen_start, chosen_score = random.choices(shortlist, weights=weights, k=1)[0]
    print(f"🎲 Selected t={chosen_start:.0f}s (motion score {chosen_score:.2f}).")
    return chosen_start


def main():
    selected_source, source_path = download_valid_source()
    clip = VideoFileClip(source_path)
    total_duration = clip.duration
    needed = get_needed_duration()
    print(f"📼 Source video duration: {total_duration:.1f}s | background needed: {needed:.1f}s")

    if total_duration <= needed:
        start = 0.0
        segment = clip
    else:
        start = choose_dynamic_segment(source_path, selected_source, total_duration, needed)
        # Small random nudge so even a recycled window never starts on the same frame.
        start = min(max(start + random.uniform(-3, 3), 0.0), total_duration - needed)
        segment = clip.subclip(start, start + needed)

    if random.random() < 0.5:
        from moviepy.video.fx.all import mirror_x
        segment = segment.fx(mirror_x)
        print("🪞 Mirrored background horizontally for extra variety.")

    segment.write_videofile(
        OUTPUT_FILE, fps=30, codec="libx264", audio=False, preset="fast"
    )
    remember_range(selected_source, start, min(needed, total_duration))
    clip.close()
    print(f"✅ Background saved from source {selected_source}, starting at t={start:.0f}s.")


if __name__ == "__main__":
    main()
