# -------------------------------------------------------------------
# Generate TTS Voiceover
# Order: Gemini TTS -> Inworld TTS -> Kokoro (local, always available)
# -------------------------------------------------------------------

import base64
import io
import json
import os
import re
import shutil
import subprocess
import time

import numpy as np
import requests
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

# Which voices to try, in order. Kokoro runs locally so it should stay last.
TTS_PROVIDER_ORDER = [
    p.strip().lower()
    for p in os.environ.get("TTS_PROVIDER_ORDER", "gemini,inworld,kokoro").split(",")
    if p.strip()
]
TTS_HTTP_RETRIES = int(os.environ.get("TTS_HTTP_RETRIES", "2"))
RETRYABLE_STATUS = {429, 500, 502, 503, 504}

# Gemini TTS: the "style" is how the line is performed; the text is read verbatim.
GEMINI_TTS_MODEL = os.environ.get("GEMINI_TTS_MODEL", "gemini-3.8-flash-tts")
GEMINI_TTS_VOICE = os.environ.get("GEMINI_TTS_VOICE", "Charon")
GEMINI_TITLE_STYLE = os.environ.get(
    "GEMINI_TITLE_STYLE",
    "an intriguing hook, said like you're leaning in to tell a friend something you can't believe happened",
)
GEMINI_STORY_STYLE = os.environ.get(
    "GEMINI_STORY_STYLE",
    "a gripping storyteller telling a true story to a friend: conversational and natural, a brisk pace, "
    "real emotion, building tension towards the twist and letting the reveal land",
)

# Inworld TTS
INWORLD_MODEL = os.environ.get("INWORLD_MODEL", "inworld-tts-2")
INWORLD_VOICE = os.environ.get("INWORLD_VOICE_NAME", "").strip() or "Dennis"
INWORLD_SPEED = float(os.environ.get("INWORLD_SPEED", "1.1"))
INWORLD_MAX_CHARS = 1800  # endpoint limit is 2,000; leave headroom

VOICE_USED = {"provider": "kokoro", "voice": KOKORO_VOICE}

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


# ---------------------------- shared helpers ----------------------------

def _resample(audio, rate):
    if rate == SAMPLE_RATE or audio.size == 0:
        return audio
    new_len = int(round(len(audio) * SAMPLE_RATE / rate))
    return np.interp(np.linspace(0, len(audio) - 1, new_len), np.arange(len(audio)), audio).astype(np.float32)


def _decode_audio_bytes(raw, fallback_rate=SAMPLE_RATE):
    """Decode WAV (or headerless 16-bit PCM) bytes into float32 mono at SAMPLE_RATE."""
    if raw[:4] == b"RIFF":
        audio, rate = sf.read(io.BytesIO(raw), dtype="float32")
    else:
        audio = np.frombuffer(raw[: len(raw) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
        rate = fallback_rate
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    return _resample(np.asarray(audio, dtype=np.float32), rate)


def _post_with_retries(name, url, headers, payload, timeout=180):
    last_error = None
    for attempt in range(1, TTS_HTTP_RETRIES + 1):
        try:
            response = requests.post(url, headers=headers, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            last_error = f"network error: {exc}"
        else:
            if response.ok:
                return response.json()
            last_error = f"HTTP {response.status_code}: {response.text[:300]}"
            if response.status_code not in RETRYABLE_STATUS:
                break
        if attempt < TTS_HTTP_RETRIES:
            wait = 5 * attempt
            print(f"  ⚠️ {name} attempt {attempt} failed ({last_error}); retrying in {wait}s")
            time.sleep(wait)
    raise RuntimeError(f"{name} failed: {last_error}")


def _split_for_limit(text, limit):
    """Split on sentence boundaries so each request stays under the provider's limit."""
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if current and len(current) + 1 + len(sentence) > limit:
            chunks.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        chunks.append(current)
    return chunks


# ---------------------------- Gemini TTS ----------------------------

def _find_audio_b64(node):
    """The Interactions API nests the audio under steps[].content[].data; search for it."""
    if isinstance(node, dict):
        data = node.get("data")
        if isinstance(data, str) and len(data) > 1000:
            return data
        for value in node.values():
            found = _find_audio_b64(value)
            if found:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_audio_b64(item)
            if found:
                return found
    return None


def _gemini_tts(text, style):
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set")
    payload = {
        "model": GEMINI_TTS_MODEL,
        "input": [{
            "type": "user_input",
            "content": [{
                "type": "text",
                "text": prepare_for_tts(text),
                "annotations": [{"type": "speech_metadata", "style": style}],
            }],
        }],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": GEMINI_TTS_VOICE}]},
    }
    data = _post_with_retries(
        "Gemini TTS",
        "https://generativelanguage.googleapis.com/v1beta/interactions",
        {"x-goog-api-key": api_key, "Content-Type": "application/json"},
        payload,
    )
    b64 = _find_audio_b64(data)
    if not b64:
        raise RuntimeError(f"Gemini TTS returned no audio: {json.dumps(data)[:300]}")
    return _decode_audio_bytes(base64.b64decode(b64))


def synth_gemini(text, label):
    style = GEMINI_TITLE_STYLE if label == "title" else GEMINI_STORY_STYLE
    audio = _gemini_tts(text, style)
    print(f"  ✓ Gemini {label} ({len(audio) / SAMPLE_RATE:.1f}s)")
    return [audio]


# ---------------------------- Inworld TTS ----------------------------

def _inworld_tts(text):
    api_key = os.environ.get("INWORLD_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("INWORLD_API_KEY is not set")
    payload = {
        "text": text,
        "voiceId": INWORLD_VOICE,
        "modelId": INWORLD_MODEL,
        "audioConfig": {
            "audioEncoding": "WAV",
            "sampleRateHertz": SAMPLE_RATE,
            "speakingRate": INWORLD_SPEED,
        },
    }
    data = _post_with_retries(
        "Inworld TTS",
        "https://api.inworld.ai/tts/v1/voice",
        {"Authorization": f"Basic {api_key}", "Content-Type": "application/json"},
        payload,
    )
    b64 = data.get("audioContent")
    if not b64:
        raise RuntimeError(f"Inworld TTS returned no audio: {json.dumps(data)[:300]}")
    return _decode_audio_bytes(base64.b64decode(b64))


def synth_inworld(text, label):
    parts = []
    pause = np.zeros(int(SAMPLE_RATE * JOIN_PAUSE_MS / 1000), dtype=np.float32)
    for index, chunk in enumerate(_split_for_limit(prepare_for_tts(text), INWORLD_MAX_CHARS), start=1):
        if parts:
            parts.append(pause)
        parts.append(_inworld_tts(chunk))
        print(f"  ✓ Inworld {label} part {index}")
    return parts


# ---------------------------- Kokoro (local) ----------------------------

def synth_kokoro(text, label):
    return _synthesize(get_pipeline(), text, label)


PROVIDERS = {
    "gemini": (synth_gemini, lambda: GEMINI_TTS_VOICE),
    "inworld": (synth_inworld, lambda: INWORLD_VOICE),
    "kokoro": (synth_kokoro, lambda: KOKORO_VOICE),
}


def _voiceover_with(synth, story_text, title):
    audio_parts = []
    title_end = 0.0
    if title:
        audio_parts = [a for a in synth(title, "title") if a.size]
        if audio_parts:
            title_end = sum(len(a) for a in audio_parts) / SAMPLE_RATE
            audio_parts.append(np.zeros(int(SAMPLE_RATE * TITLE_PAUSE_MS / 1000), dtype=np.float32))
    story_parts = [a for a in synth(story_text, "story") if a.size]
    if not story_parts:
        raise RuntimeError("no usable story audio")
    return audio_parts + story_parts, title_end


def generate_raw_voiceover(story_text, title=""):
    """Narrate the title (shown as the on-screen hook card) then the story, trying
    each voice provider in order. Title and story always use the same voice.
    Returns the time in seconds at which the title finishes."""
    order = [p for p in TTS_PROVIDER_ORDER if p in PROVIDERS] or ["kokoro"]
    if "kokoro" not in order:
        order.append("kokoro")

    errors = []
    for provider in order:
        synth, voice_name = PROVIDERS[provider]
        print(f"🎙️ Trying {provider} voice '{voice_name()}'...")
        try:
            audio_parts, title_end = _voiceover_with(synth, story_text, title)
        except Exception as exc:
            print(f"⚠️ {provider} failed: {exc}")
            errors.append(f"{provider}: {exc}")
            continue
        sf.write(RAW_AUDIO_FILE, np.concatenate(audio_parts), SAMPLE_RATE)
        VOICE_USED.update(provider=provider, voice=voice_name())
        print(f"✅ Narration voice: {provider} ('{voice_name()}')")
        return title_end

    raise RuntimeError("All voice providers failed:\n" + "\n".join(errors))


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


def save_audio_meta(story_text, duration, measured_wpm, title="", title_end=0.0, niche=""):
    with open(AUDIO_META_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "title": title,
            "niche": niche,
            "title_end": round(title_end, 3),
            "duration_seconds": round(duration, 2),
            "word_count": len(story_text.split()),
            "measured_wpm": round(measured_wpm, 1),
            "voice_provider": VOICE_USED["provider"],
            "voice": VOICE_USED["voice"],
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
    save_audio_meta(story_text, duration, measured_wpm, title, title_end, niche)
    print(f"✅ Finished: {len(story_text.split())} words | {duration:.1f}s | voice={VOICE_USED['provider']}:{VOICE_USED['voice']}")


if __name__ == "__main__":
    main()
