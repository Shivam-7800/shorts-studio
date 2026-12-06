"""
Auto-poster (runs on GitHub on a schedule, see .github/workflows/auto-post.yml):
1. reads what India is searching for right now (Google Trends),
2. drops risky topics (deaths, crime, politics, health scares ...),
3. Gemini picks the best one and writes a script using fresh Google Search facts,
4. builds the Short and posts it to YouTube (and Instagram if set up).

Settings come from repository Variables (Settings → Secrets and variables →
Actions → Variables). All are optional:
  AUTO_LANGUAGE   hi-IN (default) / en-IN / ta-IN ...
  AUTO_CHANNEL    S (default) or B
  AUTO_PRIVACY    public (default) / unlisted / private
  AUTO_VOICE      female (default) / male
  AUTO_STYLE      footage (default) / cartoon / anime
  AUTO_NICHE      e.g. "tech, cricket, Bengaluru" — preferred subjects
  AUTO_INSTAGRAM  true to also post a Reel (needs the IG secrets)
"""
import json
import os
import re
import shutil
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
STATE = Path("state/posted.json")

# Topics that are never auto-posted: too easy to get wrong or hurt someone.
BLOCK = re.compile(
    r"\b(death|dead|dies|died|killed|kill|murder|rape|suicide|accident|crash|blast|terror|bomb|"
    r"riot|arrest|police|court|verdict|bail|election|vote|poll|bjp|congress|minister|"
    r"war|army|missile|earthquake|flood victims|cancer|virus|outbreak|stampede|scam|leak|"
    r"mms|viral video|obituary|funeral|rip|lottery|sambad|satta|matka|betting|bet|casino|rummy|gambling)\b", re.I)


def setting(name, default):
    return (os.environ.get(name) or "").strip() or default


# ---------------------------------------------------------------- trends
def fetch_trends(geo="IN"):
    r = requests.get("https://trends.google.com/trending/rss", params={"geo": geo}, timeout=30)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    tag = lambda el: el.tag.split("}")[-1]
    trends = []
    for item in root.iter("item"):
        t = {"topic": "", "traffic": "", "news": []}
        for el in item:
            if tag(el) == "title":
                t["topic"] = (el.text or "").strip()
            elif tag(el) == "approx_traffic":
                t["traffic"] = (el.text or "").strip()
            elif tag(el) == "news_item":
                for sub in el:
                    if tag(sub) == "news_item_title" and sub.text:
                        t["news"].append(sub.text.strip())
        if t["topic"]:
            trends.append(t)
    return trends


def traffic_number(s):
    m = re.match(r"([\d,]+)", s or "")
    return int(m.group(1).replace(",", "")) if m else 0


def safe(t):
    return not BLOCK.search(" ".join([t["topic"]] + t["news"]))


# ---------------------------------------------------------------- gemini
def ask_with_search(prompt, log=print):
    """Gemini with live Google Search, so facts about today's news are current."""
    import pipeline
    from google.genai import types
    client = pipeline._gemini()
    cfg = types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())])
    for model in pipeline.GEMINI_MODEL_FALLBACKS:
        try:
            text = (client.models.generate_content(model=model, contents=prompt, config=cfg).text or "").strip()
            if text:
                return text
        except Exception as e:
            log(f"{model}: {str(e)[:120]}")
    return ""


def pick_topic(candidates, posted, niche, language, log=print):
    import pipeline
    listing = "\n".join(f"{i + 1}. {c['topic']} ({c['traffic']} searches) — news: {' | '.join(c['news'][:2])}"
                        for i, c in enumerate(candidates))
    prompt = f"""You run a YouTube Shorts channel for an Indian audience, in {language}.
Preferred subjects: {niche or "anything broadly interesting"}.
Already posted recently (don't repeat): {", ".join(posted[-30:]) or "nothing yet"}

Today's trending searches in India:
{listing}

Pick the ONE trend that makes the best 40-second explainer Short: interesting to a wide audience,
explainable with general stock footage, and safe. Never pick: deaths, crime, violence, disasters,
politics or elections, religion or caste disputes, health claims, rumours about real people,
anything involving minors, or adult content. Prefer tech, gadgets, sports results, films and
releases, festivals, science, space, travel, weather, money tips, government schemes explained neutrally.

Return ONLY JSON (no markdown): {{"number": <1-{len(candidates)} or 0 if none is suitable>,
"topic": "<clear topic in English>", "angle": "<the hook: what viewers will learn>"}}"""
    data = json.loads(pipeline._strip_fences(pipeline.call_gemini_with_retry(prompt, log).text))
    n = int(data.get("number") or 0)
    if not 1 <= n <= len(candidates):
        return None
    return {**candidates[n - 1], "title_en": data.get("topic") or candidates[n - 1]["topic"],
            "angle": data.get("angle", "")}


def write_script(choice, language_code, log=print):
    import pipeline
    language = pipeline.LANGUAGES[language_code]["label"]
    prompt = f"""Search the web for the latest facts about "{choice['title_en']}" (trending in India today;
headlines: {" | ".join(choice["news"][:3])}). Then write a viral YouTube Shorts script about it.

Angle: {choice['angle']}
Rules:
- Only state facts you found in the search results. If something is unconfirmed, say so or leave it out.
- Neutral tone, no opinions on people, no speculation.
- Entire script in natural, everyday spoken {language}; short sentences; strong hook in the first line;
  30-45 seconds read aloud; end with a call to follow for more.
- Return ONLY the script text: no headings, no labels, no markdown, no sources list."""
    script = ask_with_search(prompt, log)
    script = re.sub(r"\[\d+(,\s*\d+)*\]", "", script).strip()  # drop citation marks like [1]
    if len(script) < 80:
        log("Search-backed writing unavailable, writing without search")
        script = pipeline.generate_script(f"{choice['title_en']}: {choice['angle']}", language_code, log=log)
    return script


# ---------------------------------------------------------------- main
def main():
    log = print
    for env_name, file_name in (("CLIENT_SECRET_JSON", "client_secret.json"),
                                ("YT_TOKEN_S", "token_S.json"), ("YT_TOKEN_B", "token_B.json")):
        if os.environ.get(env_name):
            (BASE / file_name).write_text(os.environ[env_name], encoding="utf-8")

    import pipeline
    language = setting("AUTO_LANGUAGE", "hi-IN")
    if language not in pipeline.LANGUAGES:
        language = "hi-IN"
    posted = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else []
    done_topics = [x.lower() for p in posted for x in (p.get("topic", ""), p.get("trend", "")) if x]

    forced = setting("TOPIC_OVERRIDE", "")
    if forced:
        choice = {"topic": forced, "title_en": forced, "angle": "", "news": [], "traffic": "manual"}
    else:
        trends = fetch_trends(setting("AUTO_GEO", "IN"))
        log(f"{len(trends)} trending searches found")
        candidates = [t for t in trends if safe(t) and t["topic"].lower() not in done_topics]
        candidates.sort(key=lambda t: traffic_number(t["traffic"]), reverse=True)
        candidates = candidates[:20]
        log(f"{len(candidates)} pass the safety filter")
        if not candidates:
            log("Nothing suitable right now. Skipping this run.")
            return summary("Skipped", "No safe trending topic right now.")
        choice = pick_topic(candidates, done_topics, setting("AUTO_NICHE", ""), language, log)
        if not choice:
            log("Gemini found no suitable topic. Skipping this run.")
            return summary("Skipped", "No suitable trending topic right now.")
    log(f"Topic: {choice['title_en']} ({choice['traffic']} searches)")

    script = write_script(choice, language, log)
    log("== SCRIPT ==\n" + script)
    result = pipeline.build_video(uuid.uuid4().hex[:12], choice["title_en"], language,
                                  setting("AUTO_VOICE", "female"), script,
                                  style=setting("AUTO_STYLE", "footage"), log=log,
                                  step=lambda s: log(f"== {s} =="))
    video = pipeline.VIDEOS_DIR / result["video"]
    out = Path("out")
    out.mkdir(exist_ok=True)
    shutil.copy(video, out / "short.mp4")
    (out / "result.json").write_text(json.dumps({**result, "script": script, "topic": choice["title_en"]},
                                                ensure_ascii=False, indent=2), encoding="utf-8")

    where = []
    if setting("POST", "true") == "true":
        import yt_common
        tags = result["hashtags"]
        desc = "\n\n".join(p for p in (result.get("description", ""), " ".join(f"#{t}" for t in tags)) if p)
        yt_common.upload_short(video, result["title"], desc, tags, setting("AUTO_PRIVACY", "public"),
                               setting("AUTO_CHANNEL", "S"), log=lambda _m: None)
        where.append(f"YouTube channel {setting('AUTO_CHANNEL', 'S')} ({setting('AUTO_PRIVACY', 'public')})")
        if setting("AUTO_INSTAGRAM", "false") == "true":
            import insta
            if insta.is_configured():
                try:
                    insta.publish_reel(video, f"{result['title']}\n\n{desc}", log=lambda _m: None)
                    where.append("Instagram")
                except Exception as e:
                    log(f"Instagram failed: {e}")
        posted.append({"date": datetime.now(timezone.utc).isoformat(timespec="minutes"),
                       "topic": choice["title_en"], "trend": choice["topic"], "title": result["title"]})
        STATE.parent.mkdir(exist_ok=True)
        STATE.write_text(json.dumps(posted[-200:], ensure_ascii=False, indent=1), encoding="utf-8")
    summary(result["title"], f"Topic: {choice['title_en']}<br>Posted to: {', '.join(where) or 'not posted (test run)'}"
                             f"<br>Length: {result['duration']} s")


def summary(title, body):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"### {title}\n\n{body}\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("::error title=Why it stopped::" + str(e).replace("\n", " ")[:500])
        raise
