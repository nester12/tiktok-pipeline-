# -------------------------------------------------------------------
# Generate TTS Voiceover (Kokoro)
# -------------------------------------------------------------------

import json
import os
import shutil
import subprocess

import numpy as np
import soundfile as sf

from generate_story import build_prompt, generate_story, parse_story_output, select_story_niche

STORY_FILE = "story.txt"
RAW_AUDIO_FILE = "narration_raw.wav"
AUDIO_FILE = "narration.wav"
JSON_FILE = "timestamps.json"
TITLE_FILE = "title.txt"
TARGET_PACE_FILE = "target_pace.json"
TITLE_PAUSE_MS = 350
AUDIO_META_FILE = "audio_meta.json"

KOKORO_VOICE = os.environ.get("KOKORO_VOICE", "am_michael")
KOKORO_LANG = os.environ.get("KOKORO_LANG", "a")
# Slightly faster narration keeps energy up; most top story accounts run 1.1-1.2x.
KOKORO_SPEED = float(os.environ.get("KOKORO_SPEED", "1.1"))

TARGET_DURATION = float(os.environ.get("TARGET_DURATION", "60"))
MIN_DURATION = float(os.environ.get("MIN_DURATION", "50"))
MAX_SINGLE_DURATION = float(os.environ.get("MAX_SINGLE_DURATION", "70"))
MAX_STORY_RETRIES = int(os.environ.get("MAX_STORY_RETRIES", "2"))
SAMPLE_RATE = 24000
JOIN_PAUSE_MS = 45

_pipeline = None


def ensure_ffmpeg():
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg was not found.")
    if not shutil.which("ffprobe"):
        raise RuntimeError("ffprobe was not found.")


def get_duration(path):
    ensure_ffmpeg()
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path],
        check=True,
        capture_output=True,
        text=True,
    )
    return float(result.stdout.strip())


def get_target_wpm():
    # Kokoro am_michael at 1.0x measures ~165-171 WPM in the logs; planning for
    # 145 made almost every story overshoot the 60s target.
    default_wpm = float(os.environ.get("DEFAULT_WPM", str(round(168 * KOKORO_SPEED))))
    if os.path.exists(TARGET_PACE_FILE):
        try:
            with open(TARGET_PACE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            candidate = data.get("target_wpm") or data.get("avg_wpm")
            if candidate and 115 <= float(candidate) <= 210:
                print(f"🎯 Using learned narration pace: {float(candidate):.0f} WPM")
                return float(candidate)
        except Exception as exc:
            print(f"⚠️ Could not read pacing data: {exc}")
    print(f"ℹ️ Using natural narrator target: {default_wpm:.0f} WPM")
    return default_wpm


def get_pipeline():
    global _pipeline
    if _pipeline is not None:
        return _pipeline
    try:
        from kokoro import KPipeline
    except ImportError as exc:
        raise RuntimeError("Kokoro TTS is not installed. Run pip install -r requirements.txt.") from exc
    print(f"📦 Loading Kokoro TTS ({KOKORO_VOICE})...")
    _pipeline = KPipeline(lang_code=KOKORO_LANG)
    return _pipeline


def _to_numpy(audio):
    if audio is None:
        return None
    if hasattr(audio, "detach"):
        audio = audio.detach().cpu().numpy()
    audio = np.asarray(audio, dtype=np.float32).squeeze()
    if audio.ndim != 1:
        audio = audio.reshape(-1)
    return audio


def prepare_for_tts(text):
    """Light cleanup only; keep the author's punctuation/prosody intact."""
    text = " ".join(text.replace("\n", " ").split())
    return text.strip()


def _synthesize(pipeline, text, label):
    parts = []
    pause = np.zeros(int(SAMPLE_RATE * JOIN_PAUSE_MS / 1000), dtype=np.float32)
    try:
        generator = pipeline(prepare_for_tts(text), voice=KOKORO_VOICE, speed=KOKORO_SPEED)
        for index, result in enumerate(generator, start=1):
            audio = getattr(result, "audio", None)
            if audio is None:
                try:
                    audio = result[2]
                except Exception:
                    audio = None
            audio = _to_numpy(audio)
            if audio is None or audio.size == 0:
                continue
            if parts:
                parts.append(pause)
            parts.append(audio)
            print(f"  ✓ {label} segment {index}")
    except Exception as exc:
        raise RuntimeError(f"Kokoro failed while generating voice '{KOKORO_VOICE}': {exc}") from exc
    return parts


def generate_raw_voiceover(story_text, title=""):
    """Narrate the title (shown as the on-screen hook card) then the story.
    Returns the time in seconds at which the title finishes."""
    pipeline = get_pipeline()
    print(f"🎙️ Kokoro '{KOKORO_VOICE}' at {KOKORO_SPEED:.2f}x...")

    audio_parts = []
    title_end = 0.0
    if title:
        audio_parts = _synthesize(pipeline, title, "title")
        if audio_parts:
            title_end = sum(len(a) for a in audio_parts) / SAMPLE_RATE
            audio_parts.append(np.zeros(int(SAMPLE_RATE * TITLE_PAUSE_MS / 1000), dtype=np.float32))
    audio_parts += _synthesize(pipeline, story_text, "story")

    if not audio_parts:
        raise RuntimeError("Kokoro returned no usable voice audio.")

    full_audio = np.concatenate(audio_parts)
    sf.write(RAW_AUDIO_FILE, full_audio, SAMPLE_RATE)
    return title_end


def master_audio(input_path, output_path):
    """Normalize loudness without changing pitch, speed or story timing."""
    ensure_ffmpeg()
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", input_path, "-af", "loudnorm=I=-16:TP=-1.5:LRA=11", output_path],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"FFmpeg failed while mastering narration: {exc.stderr}") from exc


def synthesize_naturally(story_text, title=""):
    title_end = generate_raw_voiceover(story_text, title)
    master_audio(RAW_AUDIO_FILE, AUDIO_FILE)
    final_duration = get_duration(AUDIO_FILE)
    word_count = len(story_text.split()) + len(title.split())
    natural_wpm = word_count / max(final_duration, 0.1) * 60
    print(f"📏 Natural voice: {final_duration:.1f}s | {natural_wpm:.0f} WPM | title ends at {title_end:.2f}s")
    return final_duration, natural_wpm, title_end


def generate_word_timestamps(audio_path):
    try:
        import whisper
    except ImportError as exc:
        raise RuntimeError("Whisper is not installed.") from exc

    print("⏳ Creating word timestamps...")
    model = whisper.load_model("tiny")
    result = model.transcribe(audio_path, word_timestamps=True)

    timestamps = []
    for segment in result.get("segments", []):
        for word_info in segment.get("words", []):
            word = word_info.get("word", "").strip()
            if not word:
                continue
            timestamps.append({"word": word, "start": round(float(word_info["start"]), 2), "end": round(float(word_info["end"]), 2)})

    with open(JSON_FILE, "w", encoding="utf-8") as f:
        json.dump(timestamps, f, indent=2)
    print(f"✅ Created {len(timestamps)} word timestamps.")


def save_audio_meta(story_text, duration, measured_wpm, title="", title_end=0.0):
    with open(AUDIO_META_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "title": title,
            "title_end": round(title_end, 3),
            "duration_seconds": round(duration, 2),
            "word_count": len(story_text.split()),
            "measured_wpm": round(measured_wpm, 1),
            "voice": KOKORO_VOICE,
            "speed": KOKORO_SPEED,
            "target_duration": TARGET_DURATION,
            "complete_single_video": duration < 120,
        }, f, indent=2)


def main():
    ensure_ffmpeg()
    target_wpm = get_target_wpm()
    # Leave ~4s of the target for the spoken title card.
    base_word_target = max(45, int(round(target_wpm * (TARGET_DURATION - 4) / 60)))

    story_text = None
    title = ""
    title_end = 0.0
    duration = None
    measured_wpm = None

    for attempt in range(1, MAX_STORY_RETRIES + 1):
        word_target = base_word_target
        if attempt > 1 and duration:
            scale = TARGET_DURATION / max(duration, 1)
            word_target = int(round(len(story_text.split()) * scale))
            lower_bound = max(40, int(base_word_target * 0.65))
            upper_bound = max(lower_bound + 20, int(base_word_target * 1.45))
            word_target = max(lower_bound, min(upper_bound, word_target))

        print(f"\n🔁 Story/audio attempt {attempt}/{MAX_STORY_RETRIES} — target {word_target} words")
        if attempt == 1:
            niche = select_story_niche()
        prompt = build_prompt(niche, word_target)
        title, story_text = parse_story_output(generate_story(prompt))
        print(f"🪝 Hook title: {title}")
        with open(STORY_FILE, "w", encoding="utf-8") as f:
            f.write(story_text)
        with open(TITLE_FILE, "w", encoding="utf-8") as f:
            f.write(title)

        duration, measured_wpm, title_end = synthesize_naturally(story_text, title)
        print(f"⏱️ Final audio duration: {duration:.1f}s")

        if MIN_DURATION <= duration <= MAX_SINGLE_DURATION:
            print("✅ Complete story fits the requested video length; keeping it unchanged.")
            break
        if duration < MIN_DURATION:
            print("⚠️ Story is too short for the requested format; requesting one longer version.")
        else:
            print("⚠️ Story is too long for the requested format; requesting one tighter version.")
    else:
        print("⚠️ Using the final natural narration after retry limit.")

    generate_word_timestamps(AUDIO_FILE)
    save_audio_meta(story_text, duration, measured_wpm, title, title_end)
    print(f"✅ Finished: {len(story_text.split())} words | {duration:.1f}s | voice={KOKORO_VOICE}")


if __name__ == "__main__":
    main()
