# -------------------------------------------------------------------
# TikTok renderer: Reddit-style hook card + punchy grouped captions
# -------------------------------------------------------------------
import json
import os

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from moviepy.editor import AudioFileClip, CompositeVideoClip, ImageClip, VideoFileClip

BACKGROUND_VIDEO = "background.mp4"
NARRATION_AUDIO = "narration.wav"
TIMESTAMPS_JSON = "timestamps.json"
AUDIO_META_FILE = "audio_meta.json"
OUTPUT_VIDEO = "final_short.mp4"

W, H = 1080, 1920
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
CHANNEL_NAME = os.environ.get("CHANNEL_NAME", "only1_short_story")

# Captions
WORDS_PER_GROUP = 3          # show a short phrase, highlight the word being spoken
CAPTION_FONT_SIZE = 84
CAPTION_Y = 0.50             # centre of screen - where eyes already are
ACTIVE_COLOR = "#FFE600"
IDLE_COLOR = "#FFFFFF"
STROKE = 7


def font(path, size):
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return ImageFont.load_default()


def wrap(draw, text, fnt, max_w):
    lines, line = [], ""
    for word in text.split():
        test = f"{line} {word}".strip()
        if draw.textlength(test, font=fnt) <= max_w:
            line = test
        else:
            if line:
                lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


# ---------------------------------------------------------------- hook card
def create_title_card(title):
    """A post-style card - the format story viewers instantly recognise."""
    card_w = 940
    pad = 44
    title_font = font(FONT_BOLD, 54)
    name_font = font(FONT_BOLD, 36)
    meta_font = font(FONT_REG, 30)

    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    lines = wrap(probe, title, title_font, card_w - 2 * pad)
    line_h = 68
    header_h = 110
    footer_h = 80
    card_h = pad + header_h + len(lines) * line_h + footer_h

    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    x0 = (W - card_w) // 2
    y0 = int(H * 0.33) - card_h // 2
    # soft shadow + card
    d.rounded_rectangle((x0 + 8, y0 + 12, x0 + card_w + 8, y0 + card_h + 12), 36, fill=(0, 0, 0, 110))
    d.rounded_rectangle((x0, y0, x0 + card_w, y0 + card_h), 36, fill=(255, 255, 255, 255))

    # header: avatar + channel name + verified-style badge
    ax, ay = x0 + pad, y0 + pad
    d.ellipse((ax, ay, ax + 84, ay + 84), fill="#FF4500")
    d.ellipse((ax + 22, ay + 30, ax + 62, ay + 62), fill="white")
    d.text((ax + 104, ay + 4), CHANNEL_NAME, font=name_font, fill="#1A1A1B")
    d.text((ax + 104, ay + 48), "story time", font=meta_font, fill="#7C7C7C")

    ty = y0 + pad + header_h
    for line in lines:
        d.text((x0 + pad, ty), line, font=title_font, fill="#1A1A1B")
        ty += line_h

    fy = ty + 18
    d.text((x0 + pad, fy), "▲ Vote     ● Comment     ↗ Share", font=meta_font, fill="#7C7C7C")
    return np.array(img)


# ---------------------------------------------------------------- captions
def draw_outlined(draw, xy, text, fnt, fill):
    x, y = xy
    for dx in range(-STROKE, STROKE + 1):
        for dy in range(-STROKE, STROKE + 1):
            if dx * dx + dy * dy <= STROKE * STROKE:
                draw.text((x + dx, y + dy), text, font=fnt, fill="black")
    draw.text((x, y), text, font=fnt, fill=fill)


def create_group_image(words, active_idx):
    """Render a 1-3 word phrase, highlighting the word currently spoken."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    fnt = font(FONT_BOLD, CAPTION_FONT_SIZE)
    words = [w.upper() for w in words]

    # Shrink if a long phrase would overflow the screen.
    size = CAPTION_FONT_SIZE
    space = d.textlength(" ", font=fnt)
    while size > 50:
        total = sum(d.textlength(w, font=fnt) for w in words) + space * (len(words) - 1)
        if total <= W - 120:
            break
        size -= 6
        fnt = font(FONT_BOLD, size)
        space = d.textlength(" ", font=fnt)

    total = sum(d.textlength(w, font=fnt) for w in words) + space * (len(words) - 1)
    x = (W - total) / 2
    y = int(H * CAPTION_Y) - size // 2
    for i, w in enumerate(words):
        draw_outlined(d, (x, y), w, fnt, ACTIVE_COLOR if i == active_idx else IDLE_COLOR)
        x += d.textlength(w, font=fnt) + space
    return np.array(img)


def group_words(words):
    """Split into short phrases, breaking early at sentence punctuation."""
    groups, cur = [], []
    for w in words:
        cur.append(w)
        if len(cur) >= WORDS_PER_GROUP or w["word"].rstrip().endswith((".", "!", "?", ",", "—")):
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)
    return groups


def clean_word(text):
    return text.strip().strip('"“”')


# ---------------------------------------------------------------- main
def fit_background(bg_clip, duration):
    if bg_clip.duration < duration:
        bg_clip = bg_clip.loop(duration=duration + 1)
    else:
        bg_clip = bg_clip.subclip(0, min(bg_clip.duration, duration + 0.5))
    w, h = bg_clip.size
    if w / h > W / H:
        bg_clip = bg_clip.crop(x_center=w / 2, width=int(h * W / H))
    else:
        bg_clip = bg_clip.crop(y_center=h / 2, height=int(w * H / W))
    return bg_clip.resize((W, H))


def main():
    for f in [BACKGROUND_VIDEO, NARRATION_AUDIO, TIMESTAMPS_JSON]:
        if not os.path.exists(f):
            raise FileNotFoundError(f"❌ Missing required file: '{f}'. Run generate_audio.py first!")

    audio_clip = AudioFileClip(NARRATION_AUDIO)
    duration = audio_clip.duration

    with open(TIMESTAMPS_JSON, "r", encoding="utf-8") as f:
        word_data = json.load(f)

    meta = {}
    if os.path.exists(AUDIO_META_FILE):
        with open(AUDIO_META_FILE, "r", encoding="utf-8") as f:
            meta = json.load(f)
    title = (meta.get("title") or "").strip()
    title_end = float(meta.get("title_end") or 0.0)

    bg_clip = fit_background(VideoFileClip(BACKGROUND_VIDEO), duration)
    layers = [bg_clip]

    # Hook card on screen from frame 1 until the title has been read.
    if title and title_end > 0:
        card_dur = min(title_end + 0.25, duration)
        card = (ImageClip(create_title_card(title)).set_start(0).set_duration(card_dur)
                .crossfadeout(0.15))
        layers.append(card)
        print(f"🪝 Hook card: '{title}' for {card_dur:.2f}s")

    story_words = [w for w in word_data if clean_word(w["word"]) and w["start"] >= title_end - 0.05]
    print(f"🎨 Building captions for {len(story_words)} words...")
    for group in group_words(story_words):
        texts = [clean_word(w["word"]) for w in group]
        for i, w in enumerate(group):
            start = w["start"]
            # Stay on screen until the next word starts so there's no flicker.
            if i + 1 < len(group):
                end = group[i + 1]["start"]
            else:
                end = w["end"] + 0.05
            end = min(max(end, start + 0.08), duration)
            layers.append(ImageClip(create_group_image(texts, i))
                          .set_start(start).set_duration(end - start))

    final = CompositeVideoClip(layers, size=(W, H)).set_audio(audio_clip).set_duration(duration)
    final.write_videofile(OUTPUT_VIDEO, fps=30, codec="libx264", audio_codec="aac",
                          preset="fast", threads=4)
    print(f"\n🎉 Rendered -> '{OUTPUT_VIDEO}'")


if __name__ == "__main__":
    main()
