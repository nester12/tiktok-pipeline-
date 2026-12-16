import json
import os
import random
import time

import requests

STORY_OUTPUT_FILE = "story.txt"
TREND_SUMMARY_FILE = "trend_summary.json"
RECENT_TOPICS_FILE = "recent_story_topics.json"
STYLE_NOTES_FILE = "style_notes.txt"
PERFORMANCE_NOTES_FILE = "performance_notes.txt"  # written by review_performance.py

GEMINI_MODEL = os.environ.get("GEMINI_STORY_MODEL", "gemini-2.5-flash")
GROQ_MODEL = os.environ.get("GROQ_STORY_MODEL", "openai/gpt-oss-120b")
GROQ_FALLBACK_MODEL = os.environ.get("GROQ_STORY_FALLBACK_MODEL", "openai/gpt-oss-20b")
REQUEST_TIMEOUT = 45
GEMINI_RETRIES = 2
# Groq has been the provider that actually answers (Gemini 503s most days),
# so it goes first. Override with STORY_PROVIDER_ORDER="gemini,groq".
PROVIDER_ORDER = [p.strip().lower() for p in os.environ.get("STORY_PROVIDER_ORDER", "groq,gemini").split(",") if p.strip()]
GROQ_RETRIES = 2
RETRYABLE_STATUS = {429, 500, 502, 503, 504}

STORY_NICHES = [
    "a family secret discovered at a gathering",
    "a roommate who crossed an important boundary",
    "discovering that someone close has been dishonest",
    "an event or celebration that changes unexpectedly",
    "a neighbor disagreement that keeps escalating",
    "a workplace betrayal by someone trusted",
    "a housing dispute with a hidden motive",
    "a friend group falling apart over one secret",
    "a money dispute that exposes a family secret",
    "a stranger's small action that turns out to matter much more",
    "a wedding where the speech reveals too much",
    "an inheritance that comes with a strange condition",
    "a babysitting job where the kids know something the parents don't",
    "a landlord who keeps entering the apartment uninvited",
    "a group chat message sent to the wrong person",
    "a coworker taking credit until one email proves otherwise",
    "a sibling who has been secretly living a double life",
    "a first date that turns out to be connected to the narrator's past",
    "a lost item returned with a note that changes everything",
    "a holiday dinner where one gift exposes a lie",
    "a partner's 'business trip' that doesn't add up",
    "a new neighbor who seems to know too much about the narrator",
    "a DNA test result that rewrites family history",
    "a best friend's engagement built on a secret",
    "a job interview where the interviewer is someone from the narrator's past",
    "a parent who has been quietly paying off someone's debt",
    "a school reunion where an old rumor finally gets answered",
    "a delivery driver who notices something everyone else missed",
    "a house sale that uncovers something hidden in the walls",
    "a petty HOA rule war that ends in an unexpected win",
]
RECENT_TOPIC_LIMIT = 12


def load_json(path, default):
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as exc:
        print(f"Could not read {path}: {exc}")
    return default


def load_style_notes():
    try:
        if os.path.exists(STYLE_NOTES_FILE):
            with open(STYLE_NOTES_FILE, "r", encoding="utf-8") as f:
                return f.read().strip()
    except Exception:
        pass
    return ""


def load_performance_notes():
    try:
        if os.path.exists(PERFORMANCE_NOTES_FILE):
            with open(PERFORMANCE_NOTES_FILE, "r", encoding="utf-8") as f:
                return f.read().strip()
    except Exception:
        pass
    return ""


def load_recent_topics():
    data = load_json(RECENT_TOPICS_FILE, [])
    return [str(x).strip() for x in data if str(x).strip()][-RECENT_TOPIC_LIMIT:] if isinstance(data, list) else []


def remember_topic(topic):
    recent = load_recent_topics()
    recent.append(topic)
    try:
        with open(RECENT_TOPICS_FILE, "w", encoding="utf-8") as f:
            json.dump(recent[-RECENT_TOPIC_LIMIT:], f, indent=2, ensure_ascii=False)
    except Exception as exc:
        print(f"Could not save recent topic history: {exc}")


def topic_is_recent(topic, recent):
    words = set(topic.lower().split())
    for old in recent:
        old_words = set(old.lower().split())
        if topic.lower() == old.lower():
            return True
        if words and old_words:
            overlap = len(words & old_words) / max(len(words | old_words), 1)
            if overlap >= 0.65:
                return True
    return False


def load_trending_topics():
    data = load_json(TREND_SUMMARY_FILE, {})
    raw = data.get("top_topics", []) if isinstance(data, dict) else []
    topics = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            topics.append(item.strip())
        elif isinstance(item, dict):
            value = str(item.get("topic") or item.get("name") or "").strip()
            if value:
                topics.append(value)
        elif isinstance(item, (list, tuple)) and item:
            value = str(item[0]).strip()
            if value:
                topics.append(value)
    return topics


def select_story_niche():
    recent = load_recent_topics()
    trending = [x for x in load_trending_topics() if not topic_is_recent(x, recent)]
    regular = [x for x in STORY_NICHES if not topic_is_recent(x, recent)]

    if trending and random.random() < 0.75:
        niche = random.choice(trending)
        mode = "trend"
    else:
        niche = random.choice(regular or STORY_NICHES)
        mode = "original"

    print(f"Topic selection: {mode}")
    remember_topic(niche)
    return niche


def build_prompt(niche, word_target):
    min_words = max(45, int(word_target * 0.90))
    max_words = max(min_words + 12, int(word_target * 1.10))
    notes = load_style_notes()
    performance = load_performance_notes()
    performance_section = (
        "\nLESSONS FROM OUR OWN VIDEOS' VIEWS (follow these; they come from what our audience actually watched):\n"
        f"{performance[:1600]}\n"
    ) if performance else ""

    return f"""
Write ONE completely original first-person story for short-form text-to-speech narration.

TOPIC:
{niche}

LENGTH:
- Aim for about {word_target} words.
- Stay between about {min_words} and {max_words} words.
- Do not pad the ending just to reach the word count.

NARRATION FORMAT:
- Output the entire finished story as ONE continuous paragraph.
- Write for speech, not like an essay or formal prose.
- It should sound like a real person naturally telling a friend what happened from memory.
- Use commas often so connected thoughts flow naturally.
- Use ... only for genuine hesitation, suspense, remembering something, or a pause before important information.
- Use an em dash — for an interruption, sudden change of thought, or sharp reveal.
- Use full stops sparingly; prefer connected spoken rhythm when it sounds natural.
- Keep dialogue inside the same paragraph.
- Natural spoken connectors are encouraged where they fit, including phrases such as "and then", "so I'm like", "but here's the thing", "that's when", "he goes", "and at this point", and "which obviously".
- Do not mechanically add ... or — everywhere. Punctuation must follow the emotion and meaning.
- Occasional CAPITAL words are allowed for strong emphasis, but use them rarely.
- Avoid audiobook language, essay transitions, formal narration, and overly polished written sentences.

THE HOOK (most important - viewers decide in under 2 seconds whether to scroll):
- The TITLE is shown on screen and read aloud before the story. Write it like a viral Reddit post title, 6-14 words, first person.
- The title must open a curiosity gap: a concrete, slightly shocking situation with the outcome withheld.
  Good shapes: "AITA for ...", "My [person] did X at Y, so I did Z", "I found out why my ... and now ...".
- No vague clickbait ("you won't believe", "crazy story", "storytime"). Be specific.
- The FIRST sentence of the story must drop the viewer straight into tension (a line of dialogue, a discovery, or a consequence). No background or scene-setting first.

RETENTION:
- Every 2-3 sentences, add a new question, complication or small reveal so there's always a reason to keep watching.
- Hold the biggest reveal until the final 15% of the story.
- The very last sentence must land the twist hard or end on a sharp unresolved line that makes people comment. Never end on a moral, a summary or "anyway".

STORY QUALITY:
- Establish the central problem quickly.
- Escalate through concrete actions and consequences.
- Plant 2-4 ordinary-looking details that matter later.
- Major reveals must connect to something established earlier.
- A twist should reframe an earlier detail instead of appearing randomly.
- Keep the narrator believable, casual and immediate.
- Avoid repeated information, generic moral lessons, hashtags, calls to follow, and fake engagement bait.
- End with either a satisfying payoff or a deliberate natural cliffhanger.

ORIGINALITY:
- Create new characters, setting, motives, clues, conflict, dialogue and outcome.
- Do not copy, paraphrase, modernise, or reconstruct any reference story or creator wording.

OPTIONAL STYLE NOTES:
{notes[:3000]}
{performance_section}
OUTPUT FORMAT (exactly this, nothing else):
TITLE: <the hook title>
STORY: <the finished one-paragraph narration, not repeating the title>
""".strip()


def retry_delay(attempt):
    return min(3 * (2 ** (attempt - 1)) + random.uniform(0.2, 1.0), 15)


def extract_gemini_text(data):
    candidates = data.get("candidates") or []
    if not candidates:
        return ""
    parts = candidates[0].get("content", {}).get("parts", [])
    return "".join(str(part.get("text", "")) for part in parts).strip()


def generate_with_gemini(api_key, prompt):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    last_error = "unknown error"
    for attempt in range(1, GEMINI_RETRIES + 1):
        try:
            response = requests.post(
                url,
                params={"key": api_key},
                headers={"Content-Type": "application/json"},
                json={
                    "system_instruction": {"parts": [{"text": "Write original, conversational short-form stories with clear causality and earned reveals. Return only the story."}]},
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.95, "topP": 0.95, "maxOutputTokens": 2200},
                },
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as exc:
            last_error = str(exc)
            if attempt < GEMINI_RETRIES:
                time.sleep(retry_delay(attempt))
                continue
            break

        if response.status_code == 200:
            text = extract_gemini_text(response.json())
            if text:
                return text
            last_error = "empty response"
        else:
            last_error = f"HTTP {response.status_code}: {response.text[:400]}"

        if response.status_code in RETRYABLE_STATUS and attempt < GEMINI_RETRIES:
            time.sleep(retry_delay(attempt))
            continue
        break

    raise RuntimeError(f"Gemini failed: {last_error}")


def extract_groq_text(data):
    choices = data.get("choices") or []
    if not choices:
        return ""
    content = (choices[0].get("message") or {}).get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "".join(str(x.get("text") or x.get("content") or "") if isinstance(x, dict) else str(x) for x in content).strip()
    return ""


def generate_with_groq_model(api_key, prompt, model):
    last_error = "unknown error"
    for attempt in range(1, GROQ_RETRIES + 1):
        try:
            response = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": "Write original, conversational short-form stories. Return only the story."},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.95,
                    "max_tokens": 3000,
                    "reasoning_effort": "low",
                    "stream": False,
                },
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as exc:
            last_error = str(exc)
            if attempt < GROQ_RETRIES:
                time.sleep(retry_delay(attempt))
                continue
            break

        if response.status_code == 200:
            text = extract_groq_text(response.json())
            if text:
                return text
            last_error = "empty response"
        else:
            last_error = f"HTTP {response.status_code}: {response.text[:400]}"

        if response.status_code in RETRYABLE_STATUS and attempt < GROQ_RETRIES:
            time.sleep(retry_delay(attempt))
            continue
        break

    raise RuntimeError(f"Groq {model} failed: {last_error}")


def generate_story(prompt):
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    errors = []

    for provider in PROVIDER_ORDER:
        if provider == "groq" and groq_key:
            for model in [GROQ_MODEL, GROQ_FALLBACK_MODEL]:
                try:
                    print(f"Generating story with Groq ({model})...")
                    return generate_with_groq_model(groq_key, prompt, model)
                except Exception as exc:
                    errors.append(str(exc))
                    print(f"Groq generation failed: {exc}")
        elif provider == "gemini" and gemini_key:
            try:
                print(f"Generating story with Gemini ({GEMINI_MODEL})...")
                return generate_with_gemini(gemini_key, prompt)
            except Exception as exc:
                errors.append(str(exc))
                print(f"Gemini generation failed: {exc}")

    raise RuntimeError("All story generation providers failed: " + " | ".join(errors))


def clean_story(text):
    text = text.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.strip("`").strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return " ".join(lines)


def parse_story_output(text):
    """Split model output into (title, story). Falls back gracefully if the
    model ignores the format."""
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").strip()
    title, story = "", text
    upper = text.upper()
    if "TITLE:" in upper and "STORY:" in upper:
        t_start = upper.index("TITLE:") + len("TITLE:")
        s_start = upper.index("STORY:")
        title = text[t_start:s_start].strip()
        story = text[s_start + len("STORY:"):].strip()
    story = clean_story(story)
    title = " ".join(title.split()).strip(' "*')
    if not title:
        # Fallback: first sentence becomes the hook.
        first = story.split(". ")[0]
        title = " ".join(first.split()[:14]).rstrip(",.;:") + "..."
    return title, story


def main():
    word_target = int(os.environ.get("STORY_WORD_TARGET", "205"))
    niche = select_story_niche()
    prompt = build_prompt(niche, word_target)
    title, story = parse_story_output(generate_story(prompt))

    if not story:
        raise RuntimeError("Story generation returned no text")

    with open(STORY_OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(story + "\n")
    with open("title.txt", "w", encoding="utf-8") as f:
        f.write(title + "\n")

    print(f"Story generated: {len(story.split())} words")


if __name__ == "__main__":
    main()
