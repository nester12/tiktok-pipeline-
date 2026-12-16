# -------------------------------------------------------------------
# Review our own TikTok videos' performance (runs every 2 days)
#
# 1. Pulls @only1_short_story's recent videos + stats from SocialCrawl.
# 2. Matches each video back to the title / topic / voice that made it
#    (video_history.json, written by upload.py).
# 3. Asks the story LLM to turn the numbers into concrete lessons.
# 4. Saves performance_notes.txt (read by generate_story.py when writing
#    new stories) and performance_report.json (the raw numbers).
# -------------------------------------------------------------------

import json
import os
import re
import statistics
from collections import defaultdict
from datetime import datetime, timezone

from fetch_style_examples import OWN_HANDLE, get_profile_videos, normalize_video
from generate_story import generate_story

VIDEO_HISTORY_FILE = "video_history.json"
NOTES_FILE = "performance_notes.txt"
REPORT_FILE = "performance_report.json"

OWN_VIDEO_LIMIT = int(os.environ.get("REVIEW_VIDEO_LIMIT", "40"))
# TikTok views keep moving for the first day or two; judge videos once they've settled.
MIN_AGE_HOURS = float(os.environ.get("REVIEW_MIN_AGE_HOURS", "36"))
MIN_VIDEOS = int(os.environ.get("REVIEW_MIN_VIDEOS", "6"))
MAX_NOTES_CHARS = 1500


def words(text):
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def title_key(text, n=7):
    return " ".join(words(text)[:n])


def load_history():
    try:
        with open(VIDEO_HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def match_history(caption, history):
    """Captions start with the hook title, so match on the title's first words."""
    cap = title_key(caption, 7)
    if not cap:
        return {}
    for entry in reversed(history):
        key = title_key(entry.get("title", ""), 7)
        if key and (cap.startswith(key) or key.startswith(cap)):
            return entry
    return {}


def age_hours(created_at):
    if not created_at:
        return None
    try:
        created = datetime.fromisoformat(created_at)
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - created).total_seconds() / 3600


def collect(api_key):
    history = load_history()
    videos = []
    for raw in get_profile_videos(api_key, OWN_HANDLE, OWN_VIDEO_LIMIT):
        item = normalize_video(raw, f"@{OWN_HANDLE}", True)
        age = age_hours(item.get("created_at"))
        if age is not None and age < MIN_AGE_HOURS:
            continue
        meta = match_history(item["caption"], history)
        views = item["views"]
        engagement = (item["likes"] + item["comments"] + 2 * item["shares"]) / views if views else 0.0
        videos.append({
            "url": item["url"],
            "posted": item["created_at"],
            "title": meta.get("title") or re.split(r"\s#", item["caption"])[0][:160],
            "niche": meta.get("niche", ""),
            "voice": meta.get("voice_provider", ""),
            "duration": item.get("duration") or meta.get("duration_seconds"),
            "views": views,
            "likes": item["likes"],
            "comments": item["comments"],
            "shares": item["shares"],
            "engagement_rate": round(engagement, 4),
        })
    return videos


def group_average(videos, field):
    groups = defaultdict(list)
    for v in videos:
        if v.get(field):
            groups[v[field]].append(v["views"])
    return {
        k: {"videos": len(vs), "median_views": int(statistics.median(vs))}
        for k, vs in sorted(groups.items(), key=lambda kv: -statistics.median(kv[1]))
    }


def build_prompt(videos, by_voice, by_niche):
    ranked = sorted(videos, key=lambda v: v["views"], reverse=True)
    lines = [
        f'{i}. views={v["views"]} likes={v["likes"]} comments={v["comments"]} shares={v["shares"]} '
        f'eng={v["engagement_rate"]:.3f} voice={v["voice"] or "?"} topic="{v["niche"] or "?"}" title="{v["title"]}"'
        for i, v in enumerate(ranked, start=1)
    ]
    return f"""
You are reviewing the performance of a TikTok account that posts AI-narrated first-person drama stories
(a hook title shown on screen and read aloud, then a ~60 second story over gameplay footage).

Here are its recent videos, ranked by views (all at least {MIN_AGE_HOURS:.0f} hours old):
{chr(10).join(lines)}

Median views by narration voice: {json.dumps(by_voice)}
Median views by story topic: {json.dumps(by_niche)}

Compare the top third with the bottom third. Write SHORT, concrete lessons the story writer should
follow for the next videos: what kinds of hook titles, topics and openings got watched, and what to stop doing.
Rules:
- Only claim patterns the numbers actually show; with few videos, say a pattern is tentative.
- Quote or paraphrase specific winning title shapes so the writer can imitate the shape (not copy the story).
- 5-8 bullet points, each one line, starting with "- ". Under {MAX_NOTES_CHARS} characters total.
- Output only the bullet points.
""".strip()


def main():
    api_key = os.environ.get("SOCIALCRAWL_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("❌ SOCIALCRAWL_API_KEY is missing.")

    videos = collect(api_key)
    print(f"📊 {len(videos)} settled videos from @{OWN_HANDLE}")
    if len(videos) < MIN_VIDEOS:
        print(f"ℹ️ Need at least {MIN_VIDEOS} settled videos to judge; keeping the previous notes.")
        return

    by_voice = group_average(videos, "voice")
    by_niche = group_average(videos, "niche")
    lessons = generate_story(build_prompt(videos, by_voice, by_niche)).strip()
    bullets = [line.strip() for line in lessons.splitlines() if line.strip().startswith(("-", "•", "*"))]
    lessons = "\n".join(bullets) if bullets else lessons
    lessons = lessons[:MAX_NOTES_CHARS]

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with open(NOTES_FILE, "w", encoding="utf-8") as f:
        f.write(f"(Reviewed {stamp}, {len(videos)} videos)\n{lessons}\n")
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "reviewed_at": stamp,
            "handle": OWN_HANDLE,
            "median_views": int(statistics.median(v["views"] for v in videos)),
            "by_voice": by_voice,
            "by_niche": by_niche,
            "lessons": lessons,
            "videos": sorted(videos, key=lambda v: v["views"], reverse=True),
        }, f, indent=2)

    print("✅ Lessons for the story writer:\n" + lessons)


if __name__ == "__main__":
    main()
