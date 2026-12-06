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
  AUTO_INSTAGRAM  true to also post the Short as a Reel (needs the IG secrets)
  AUTO_EVERY_HOURS  how often to post, default 2 (each time: 1 Short + 1 video)
  AUTO_KINDS      "short,video" (default), or just "short" / "video"
  MAIL_TO         where to send the email (default: MAIL_USERNAME)
Secrets for the email: MAIL_USERNAME (your Gmail) and MAIL_APP_PASSWORD
(a Gmail app password).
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


def pick_topics(candidates, posted, niche, language, count, log=print):
    """Gemini picks `count` DIFFERENT trends (first = Short, second = video)."""
    import pipeline
    listing = "\n".join(f"{i + 1}. {c['topic']} ({c['traffic']} searches) — news: {' | '.join(c['news'][:2])}"
                        for i, c in enumerate(candidates))
    prompt = f"""You run a YouTube channel for an Indian audience, in {language}.
Preferred subjects: {niche or "anything broadly interesting"}.
Already posted recently (don't repeat these or very similar stories): {", ".join(posted[-40:]) or "nothing yet"}

Today's trending searches in India:
{listing}

Pick up to {count} DIFFERENT trends (different stories, not two angles of one story).
The first is for a 40-second Short, the second for a 2-minute explainer video.
Each must be interesting to a wide audience, explainable with general stock footage, and safe. Never pick:
deaths, crime, violence, disasters, politics or elections, religion or caste disputes, health claims,
rumours about real people, gambling or lottery, anything involving minors, or adult content.
Prefer tech, gadgets, sports, films and releases, festivals, science, space, travel, weather,
money tips, government schemes explained neutrally.

Return ONLY JSON (no markdown): {{"picks": [{{"number": <1-{len(candidates)}>, "topic": "<clear topic in English>",
"angle": "<the hook: what viewers will learn>"}}]}} — an empty list if nothing is suitable."""
    data = json.loads(pipeline._strip_fences(pipeline.call_gemini_with_retry(prompt, log).text))
    picks, used = [], set()
    for p in data.get("picks") or []:
        n = int(p.get("number") or 0)
        if 1 <= n <= len(candidates) and n not in used:
            used.add(n)
            picks.append({**candidates[n - 1], "title_en": p.get("topic") or candidates[n - 1]["topic"],
                          "angle": p.get("angle", "")})
    return picks[:count]


def write_script(choice, language_code, kind="short", log=print):
    import pipeline
    language = pipeline.LANGUAGES[language_code]["label"]
    prompt = f"""Search the web for the latest facts about "{choice['title_en']}" (trending in India today;
headlines: {" | ".join(choice["news"][:3])}). Then write a {"viral YouTube Shorts script" if kind == "short" else "YouTube explainer video script"} about it.

Angle: {choice['angle']}
Rules:
- Only state facts you found in the search results. If something is unconfirmed, say so or leave it out.
- Neutral tone, no opinions on people, no speculation.
- Entire script in natural, everyday spoken {language}; short sentences; strong hook in the first line;
  {"30-45 seconds" if kind == "short" else "about 2 minutes (roughly 300 words); explain the background, what happened and why it matters"} read aloud;
  end with a call to {"follow" if kind == "short" else "subscribe"} for more.
- Return ONLY the script text: no headings, no labels, no markdown, no sources list."""
    script = ask_with_search(prompt, log)
    script = re.sub(r"\[\d+(,\s*\d+)*\]", "", script).strip()  # drop citation marks like [1]
    if len(script) < 80:
        log("Search-backed writing unavailable, writing without search")
        script = pipeline.generate_script(f"{choice['title_en']}: {choice['angle']}", language_code, log=log)
        if kind == "video":
            script += "\n" + pipeline.generate_script(f"background and why it matters: {choice['title_en']}",
                                                     language_code, log=log)
    return script


# ---------------------------------------------------------------- email
def send_email(subject, html):
    import smtplib
    from email.mime.text import MIMEText
    user, password = setting("MAIL_USERNAME", ""), setting("MAIL_APP_PASSWORD", "").replace(" ", "")
    if not user or not password:
        print("Email not set up (MAIL_USERNAME / MAIL_APP_PASSWORD secrets), skipping it.")
        return
    msg = MIMEText(html, "html", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = subject, user, setting("MAIL_TO", user)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
            smtp.login(user, password)
            smtp.send_message(msg)
        print("Email sent.")
    except Exception as e:
        print(f"Email failed: {e}")


# ---------------------------------------------------------------- main
def make_and_post(kind, choice, language, log):
    import pipeline
    import yt_common
    pipeline.set_frame("reel" if kind == "short" else "video")
    script = write_script(choice, language, kind, log)
    log(f"== {kind.upper()} SCRIPT ==\n" + script)
    result = pipeline.build_video(uuid.uuid4().hex[:12], choice["title_en"], language,
                                  setting("AUTO_VOICE", "female"), script,
                                  style=setting("AUTO_STYLE", "footage"), log=log,
                                  step=lambda s: log(f"== {kind}: {s} =="),
                                  max_scenes=None if kind == "short" else 14)
    video = pipeline.VIDEOS_DIR / result["video"]
    out = Path("out")
    out.mkdir(exist_ok=True)
    shutil.copy(video, out / f"{kind}.mp4")
    item = {"kind": kind, "topic": choice["title_en"], "trend": choice["topic"], "title": result["title"],
            "duration": result["duration"], "links": []}
    if setting("POST", "true") != "true":
        return item
    tags = result["hashtags"]
    desc = "\n\n".join(p for p in (result.get("description", ""), " ".join(f"#{t}" for t in tags)) if p)
    url = yt_common.upload_short(video, result["title"], desc, tags, setting("AUTO_PRIVACY", "public"),
                                 setting("AUTO_CHANNEL", "S"), log=lambda _m: None, shorts=(kind == "short"))
    if kind == "video":
        url = url.replace("/shorts/", "/watch?v=")
    item["links"].append(("YouTube", url))
    if kind == "short" and setting("AUTO_INSTAGRAM", "false") == "true":
        import insta
        if insta.is_configured():
            try:
                item["links"].append(("Instagram", insta.publish_reel(video, f"{result['title']}\n\n{desc}",
                                                                      log=lambda _m: None)))
            except Exception as e:
                log(f"Instagram failed: {e}")
    return item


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
    kinds = [k.strip() for k in setting("AUTO_KINDS", "short,video").split(",") if k.strip() in ("short", "video")]
    posted = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else []
    done_topics = [x.lower() for p in posted for x in (p.get("topic", ""), p.get("trend", "")) if x]

    forced = setting("TOPIC_OVERRIDE", "")
    if forced:
        picks = [{"topic": forced, "title_en": forced, "angle": "", "news": [], "traffic": "manual"}] * len(kinds)
    else:
        trends = fetch_trends(setting("AUTO_GEO", "IN"))
        candidates = [t for t in trends if safe(t) and t["topic"].lower() not in done_topics]
        candidates.sort(key=lambda t: traffic_number(t["traffic"]), reverse=True)
        log(f"{len(trends)} trending searches, {len(candidates)} new and safe")
        picks = pick_topics(candidates[:25], done_topics, setting("AUTO_NICHE", ""), language, len(kinds), log) \
            if candidates else []
    if not picks:
        log("No suitable new trending topic right now. Skipping this run.")
        return summary("Skipped", "No suitable new trending topic right now.")

    made, errors = [], []
    for kind, choice in zip(kinds, picks):
        log(f"{kind}: {choice['title_en']} ({choice['traffic']} searches)")
        try:
            made.append(make_and_post(kind, choice, language, log))
        except Exception as e:
            errors.append(f"{kind} about {choice['title_en']}: {str(e)[:300]}")
            log(f"{kind} failed: {e}")

    now = datetime.now(timezone.utc).isoformat(timespec="minutes")
    if setting("POST", "true") == "true":
        for m in made:
            posted.append({"date": now, "kind": m["kind"], "topic": m["topic"], "trend": m["trend"], "title": m["title"]})
        if made:
            STATE.parent.mkdir(exist_ok=True)
            STATE.write_text(json.dumps(posted[-300:], ensure_ascii=False, indent=1), encoding="utf-8")

    rows = "".join(f"<li><b>{'Short' if m['kind'] == 'short' else 'Video'}:</b> {m['title']} "
                   f"<i>({m['topic']}, {m['duration']:.0f}s)</i><br>"
                   + ("".join(f'{n}: <a href="{u}">{u}</a><br>' for n, u in m["links"]) or "Not posted (test run)")
                   + "</li>" for m in made)
    errs = "".join(f"<li style='color:#c00'>{e}</li>" for e in errors)
    run_url = f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{os.environ.get('GITHUB_REPOSITORY', '')}" \
              f"/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"
    status = "posted" if made and setting("POST", "true") == "true" else "made (test)" if made else "failed"
    send_email(f"Shorts Studio: {len(made)} video(s) {status}" + (f", {len(errors)} failed" if errors else ""),
               f"<ul>{rows}{errs}</ul><p>Privacy: {setting('AUTO_PRIVACY', 'public')}, channel "
               f"{setting('AUTO_CHANNEL', 'S')}.<br>Run details: <a href='{run_url}'>{run_url}</a></p>")
    summary(f"{len(made)} made, {len(errors)} failed",
            "".join(f"- {m['kind']}: {m['title']}\n" for m in made) + "".join(f"- FAILED {e}\n" for e in errors))
    if errors and not made:
        raise RuntimeError("; ".join(errors))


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
        send_email("Shorts Studio: auto-post FAILED", f"<p>{e}</p>")
        raise
