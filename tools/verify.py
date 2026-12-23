"""
verify.py — окрема перевірка «чи цей кліп справді підходить кампанії».
1) час моменту проти вікна кампанії (без ШІ);  2) великі кадри з оригінального запису + приклади → Gemini.
Результат: check.txt у папці кліпу (🟢 / 🟡 / 🔴 + причина), його видно на картці в Telegram.

  python verify.py <папка>     перевірити один кліп
  python verify.py all         усі ще не перевірені
  python verify.py test        перевірити себе на кліпах із відомою відповіддю
"""
import base64
import csv
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import campaign
import review
import tg

TOOLS, WORK, READY, FFMPEG = tg.TOOLS, tg.WORK, tg.READY, review.FFMPEG
ICON = {"yes": "🟢", "unsure": "🟡", "no": "🔴"}

ASK = """You are a strict compliance checker for a paid clipping campaign. Submitting ineligible footage gets the creator banned.
CAMPAIGN RULES:
{rules}

VISUAL SIGNS:
{signs}

The images come in two groups: reference strips with a known answer (if any), then numbered FRAMES in time order from the footage to check
(from about {before} s before the clip until its end). Moment recorded at: {when}.
What is said in the clip:
{speech}

First read all small text on screen (mode name, team list, kill feed, banners, lobby settings), then decide.
Judge the clip itself; frames before it are only context. "yes" needs positive evidence, not just absence of problems. If evidence is missing, answer "unsure".
Answer ONLY with JSON:
{{"seen_text": "short list of the relevant on-screen text", "scene": "match / lobby / other", "verdict": "yes" | "unsure" | "no",
"reason_uk": "one short sentence in Ukrainian naming the concrete evidence", "risk_uk": "other rule problem in one short Ukrainian sentence, or empty"}}"""


def moment(src):
    """Коли це знято (UTC) і де це у записі: (час, id запису, секунда) — що не знаємо, те None."""
    import live
    m = re.fullmatch(r"(.+)_(\d{8,})_(\d{2})(\d{2})(\d{2})", src)
    if m:
        off = int(m[3]) * 3600 + int(m[4]) * 60 + int(m[5])
        st, d = live.helix("GET", "videos", {"id": m[2]})
        if st == 200 and d.get("data"):
            return datetime.fromisoformat(d["data"][0]["created_at"].replace("Z", "+00:00")) + timedelta(seconds=off), m[2], off
        return None, m[2], off
    slug = src.rsplit("_", 1)[-1]
    log = WORK / "live_log.csv"
    if log.exists():
        for row in csv.DictReader(log.open(encoding="utf-8", errors="ignore")):
            if (row.get("clip_id") or "").startswith(slug):
                st, d = live.helix("GET", "clips", {"id": row["clip_id"]})
                if st == 200 and d.get("data"):
                    c = d["data"][0]
                    return datetime.fromisoformat(c["created_at"].replace("Z", "+00:00")), c.get("video_id") or None, c.get("vod_offset")
    return None, None, None


def grab(video, n, width):
    dur = review.duration(video)
    out = []
    for i in range(n):
        r = subprocess.run([str(FFMPEG), "-v", "error", "-ss", f"{dur * (i + .5) / n:.2f}", "-i", str(video), "-frames:v", "1",
                            "-vf", f"scale={width}:-2", "-q:v", "3", "-f", "image2pipe", "-c:v", "mjpeg", "-"], capture_output=True)
        if r.stdout:
            out.append(r.stdout)
    return out


def frames(d, src, vid, off):
    """Кадри повного екрана з запису Twitch; якщо запису немає — з вертикального кліпу."""
    clean = WORK / "clean" / f"{src}.mp4"
    video = clean if clean.exists() else d / "clip.mp4"
    if vid and off is not None:
        tmp = WORK / f"verify_{os.getpid()}.mp4"
        hms = lambda t: f"{int(t) // 3600:02d}:{int(t) // 60 % 60:02d}:{int(t) % 60:02d}"
        a, b = max(0, off - 30), off + 60
        try:
            subprocess.run([str(TOOLS / "TwitchDownloaderCLI.exe"), "videodownload", "--id", str(vid), "-b", hms(a), "-e", hms(b), "-q", "720p60",
                            "-o", str(tmp), "--ffmpeg-path", str(FFMPEG), "--collision", "Overwrite"], capture_output=True, timeout=400)
            if tmp.exists():
                got = grab(tmp, 9, 1280)
                if got:
                    return got + grab(video, 3, 720), 30
        except subprocess.TimeoutExpired:
            pass
        finally:
            tmp.unlink(missing_ok=True)
    return grab(video, 8, 1080), 0


def ask(parts, many=False, temperature=0):
    """Лише повноцінні моделі: lite тут помиляється, краще чесне «не перевірено»."""
    last = "немає доступної моделі"
    for m in [x for x in review.models() if "lite" not in x]:
        for wait in (0, 20):
            time.sleep(wait)
            try:
                d = review.call("POST", f"{review.API}/{m}:generateContent", {
                    "contents": [{"parts": parts}], "generationConfig": {"response_mime_type": "application/json", "temperature": temperature}})
                r = json.loads(d["candidates"][0]["content"]["parts"][0]["text"])
                if many:
                    return r if isinstance(r, list) else next((v for v in r.values() if isinstance(v, list)), [r])
                r = r[0] if isinstance(r, list) else r
                r["model"], r["tokens"] = m.split("/")[-1], d.get("usageMetadata", {})
                return r
            except Exception as e:
                last = str(e)
                if not re.search(r"HTTP (429|500|503)", last):
                    break
    raise RuntimeError(last[:200])


def check(d, by_time=True):
    camp, src = campaign.load(campaign.of(d)), tg.source(d)
    if camp.get("client"):
        return {"verdict": "yes", "reason_uk": "кліп для клієнта, правил кампанії немає", "model": "-"}
    if camp.get("by_claude"):
        return {"verdict": "unsure", "reason_uk": "ще не переглянуто", "model": "-"}
    when, vid, off = moment(src)
    local = f"{when.astimezone():%d.%m %H:%M}" if when else ""
    win = camp.get("vod_window_utc")
    if by_time and when and win:
        a, b = (datetime.fromisoformat(x).replace(tzinfo=timezone.utc) for x in win)
        if not a - timedelta(minutes=5) <= when <= b + timedelta(minutes=5):
            return {"verdict": "no", "reason_uk": f"знято {local}, поза часом кампанії", "model": "час"}
    img = lambda x: {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(x).decode()}}
    parts = []
    ex = TOOLS / "campaigns" / f"{campaign.of(d)}_examples"
    for f in sorted(ex.glob("*.jpg")) if ex.exists() else []:
        parts += [{"text": f"REFERENCE, correct answer: {f.stem.split('_')[0]}"}, img(f.read_bytes())]
    fr, before = frames(d, src, vid, off)
    for i, x in enumerate(fr, 1):
        parts += [{"text": f"FRAME {i}"}, img(x)]
    info = (d / "info.txt").read_text(encoding="utf-8") if (d / "info.txt").exists() else ""
    speech = info.split("=== Gemini ===")[0][-2500:]
    parts.append({"text": ASK.format(rules=camp["rules"], signs=camp.get("signs", "(none)"), before=before,
                                     when=f"{local} (Bratislava time)" if local else "unknown", speech=speech)})
    r = ask(parts)
    if r.get("verdict") not in ICON:
        r["verdict"] = "unsure"
    return r


def run(d):
    """Записує check.txt. Якщо Gemini недоступний — файлу немає, і бот спробує пізніше."""
    r = check(d)
    text = f"{ICON[r['verdict']]} {r.get('reason_uk', '')}" + (f"\n⚠️ {r['risk_uk']}" if r.get("risk_uk") else "")
    (d / "check.txt").write_text(text, encoding="utf-8")
    with (WORK / "verify_log.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"clip": d.name, "src": tg.source(d), **r}, ensure_ascii=False) + "\n")
    print(f"  {d.name}: {text}")
    return r


def check_text(text, camp_name=None):
    """Одруківки й порушення правил у написі користувача. Лише попереджає, текст не змінює."""
    camp = campaign.load(camp_name)
    r = ask([{"text": "A clipper wrote this on-screen text for a gaming clip himself. Do NOT rewrite it or suggest better wording.\n"
              f"TEXT:\n{text}\n\nTEXT RULES:\n{camp.get('text_rules', 'English only.')}\n\n"
              "Informal style, slang, caps, repeated dots, missing punctuation and *asterisks* (colour markup) are fine. "
              "Report only real spelling mistakes and clear rule violations.\n"
              'Answer ONLY JSON: {"typos": ["WRONG -> RIGHT"], "rule_problem_uk": "one short Ukrainian sentence or empty"}'}])
    out = [f"помилка в слові: {t}" for t in r.get("typos") or []]
    if r.get("rule_problem_uk"):
        out.append(r["rule_problem_uk"])
    return "; ".join(out)


HOOKS = """Watch and listen to this short gaming clip. Suggest 4 different on-screen hook texts that stay on the video from the first second.
Goal: a stranger scrolling TikTok understands in one second WHO did WHAT and wants to see how it ends.
- Say the concrete funny or surprising thing that really happens in THIS clip, like a tiny story: name + unexpected action. Never generic ("crazy moment", "insane play").
- Strictly true: only what is really seen or said. If you are not sure who speaks, do not attribute the line to a named person.
- Our viewers also come from search: at least 2 of the 4 must contain the names of BOTH creators involved (only if you are sure who they are).
- Make the 4 clearly different: a story, a short censored quote of a line really said, a reaction, a teaser that does not spoil the ending.
- Simple spoken American English, playful. No emoji, no hashtags. 1 or 2 lines, each line at most 26 characters, UPPERCASE.
- Censor swear words with "!" (SH!T, F!CK), never with an asterisk. A won match is just one match: never connect it with the $100K, money or winning the tournament. Do not call a match a final, or claim placements, prizes or records, unless it is shown on screen.
- Put *asterisks* around the 1-2 most important words of the first line only.
Streamer whose view this is: {who}. {duo}Known teammates: {mates}. {note}
Notes from an earlier automatic review (may contain mistakes, the video is the truth): {notes}
TEXT RULES OF THE CAMPAIGN: {rules}
Do not repeat or closely imitate these already used texts: {used}
Answer ONLY JSON: [{{"text": "LINE ONE\\nLINE TWO", "uk": "natural Ukrainian translation"}}]"""


def hooks(d, avoid=()):
    """4 варіанти напису на вибір (лише якщо кампанія це дозволяє). Остаточний вибір і правки за користувачем."""
    camp, src = campaign.load(campaign.of(d)), tg.source(d)
    who = src.split("_")[0]
    mates = next((t for t in camp.get("teams", []) if who.lower() in t), [])
    used = [x.read_text(encoding="utf-8").strip().replace("\n", " / ") for x in READY.glob("*/hook.txt")] + list(avoid)
    partner = (d / ".duo").read_text(encoding="utf-8") if (d / ".duo").exists() else ""
    clean = WORK / "clean" / f"{src}.mp4"
    r = ask([{"inline_data": {"mime_type": "video/mp4", "data": base64.b64encode(review.proxy(clean if clean.exists() else d / "clip.mp4")).decode()}},
             {"text": HOOKS.format(who=who, duo=f"Webcams on screen: {who} (top left or left), then {partner}. " if partner else "",
                                   mates="none" if camp.get("mates_note") else ", ".join(x for x in mates if x != who.lower()) or "unknown", notes=tg.info(d, "Що відбувається"), note=camp.get("mates_note", ""),
                                   rules=camp.get("text_rules", ""), used="; ".join(used) or "none")}], many=True, temperature=0.9)
    out = [{"text": str(x["text"]).replace("\\n", "\n").strip(), "uk": str(x.get("uk", "")).strip()} for x in r if isinstance(x, dict) and x.get("text")][:4]
    for x in out:  # зірочка всередині слова збила б кольори
        x["text"] = re.sub(r"(?<=[A-Za-z])\*(?=[A-Za-z])", "!", x["text"])
    if not out:
        raise RuntimeError("Gemini не дав варіантів напису")
    (d / "hooks.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")


def selftest():
    if not (TOOLS / "campaigns" / f"_{campaign.name()}_test.json").exists():
        return []
    known = json.loads((TOOLS / "campaigns" / f"_{campaign.name()}_test.json").read_text(encoding="utf-8"))
    out = []
    for src, want in known.items():
        d = next((x for x in READY.iterdir() if x.is_dir() and tg.source(x) == src), None)
        if not d:
            continue
        for by_time in (True, False):  # як у житті й окремо самі очі ШІ, без підказки часом
            try:
                r = check(d, by_time)
            except Exception as e:
                r = {"verdict": "ERR", "reason_uk": str(e)}
            out.append({"clip": d.name, "want": want, "by_time": by_time, **r})
            (WORK / "verify_test.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
            if r.get("model") != "час":
                break
    return out


if __name__ == "__main__":
    a = sys.argv[1:]
    if a == ["test"]:
        for r in selftest():
            print(r["clip"], "треба:", r["want"], "→", r["verdict"], r.get("reason_uk"))
    elif a == ["all"]:
        for s in ("new", "hook", "ready"):
            for d in tg.clips(s):
                if not (d / "check.txt").exists():
                    try:
                        run(d)
                    except Exception as e:
                        print(f"  {d.name}: {str(e)[:150]}")
    elif a:
        run(Path(a[0]) if Path(a[0]).exists() else READY / a[0])
    else:
        print(__doc__)
