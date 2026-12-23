"""
dialog.py — шукає в записах стрімів діалоги, підколки й суперечки (те, що сплески чату пропускають).
Записи беруться за період активної кампанії. Година за годиною: звук → розшифровка → Gemini читає текст → нарізка.

  python dialog.py              канали з dialog_channels у профілі кампанії
  python dialog.py streamer1 streamer2  конкретні канали
"""
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import campaign
import clipper
import live
import review

WORK, TOOLS = clipper.WORK, clipper.TOOLS
HOUR = 3600

ASK = """Below is an automatic transcript of a Twitch stream by "{chan}". Each line: seconds from the start of the stream, then text.
Several people talk in one voice chat; the transcript does not say who. Names may be misspelled.
Campaign rules for clips:
{rules}

Find up to 6 moments that would make the best short clips because of what people SAY to each other: roasts, playful arguments,
funny misunderstandings, absurd lines, a strong reaction to a teammate. Ignore plain callouts ("he is low", "push"), silence and small talk.
The clip must be understandable without context, 12-45 seconds, start right before the first funny line and end after the reaction.
Skip anything clearly about another game mode or not the tournament. If nothing is good, return [].
Answer ONLY with a JSON list:
[{{"start": seconds, "end": seconds, "score": 1-10, "why_uk": "one sentence in Ukrainian: what is said and why it is funny"}}]

TRANSCRIPT
{text}"""


def hms(t):
    t = int(max(t, 0))
    return f"{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}"


def secs(name):
    x = name.rsplit("_", 1)[1]
    return int(x[:2]) * 3600 + int(x[2:4]) * 60 + int(x[4:6])


def night_run_active():
    """Чи працює зараз нарізка записів (live.py vods): вдвох вони заважали б одне одному."""
    r = subprocess.run(["powershell", "-NoProfile", "-Command",
                        "(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'live\\.py.*\\bvods' "
                        "-and $_.Name -like 'py*' } | Measure-Object).Count"], capture_output=True, text=True)
    return r.stdout.strip() not in ("", "0")


def download(vid, a, b, dst):
    """Шматок запису в найменшій якості. Якщо Twitch віддав важке відео — пробуємо іншу назву якості."""
    r = subprocess.run([str(clipper.TDL), "videodownload", "--id", vid, "-b", hms(a), "-e", hms(b), "-q", quality(vid, a),
                        "-o", str(dst), "--ffmpeg-path", str(clipper.FFMPEG), "--collision", "Overwrite"])
    return r.returncode == 0 and dst.exists()


_q = {}


def quality(vid, at):
    if vid not in _q:
        _q[vid] = "160p"
        probe = WORK / "dialog_probe.mp4"
        for q in ("160p", "160p30", "worst", "360p", "480p"):
            probe.unlink(missing_ok=True)
            subprocess.run([str(clipper.TDL), "videodownload", "--id", vid, "-b", hms(at), "-e", hms(at + 10), "-q", q,
                            "-o", str(probe), "--ffmpeg-path", str(clipper.FFMPEG), "--collision", "Overwrite"], capture_output=True)
            if probe.exists():
                e = subprocess.run([str(clipper.FFMPEG), "-i", str(probe)], capture_output=True, text=True,
                                   encoding="utf-8", errors="ignore").stderr
                m = re.search(r"Video:.*?(\d{2,4})x(\d{2,4})", e)
                if m and int(m[2]) <= 500:
                    _q[vid] = q
                    break
        probe.unlink(missing_ok=True)
    return _q[vid]


def transcript(chan, vid, a, b):
    """Рядки [початок, текст] для години запису; готове зберігається, щоб не робити двічі."""
    cache = WORK / f"dialog_{vid}_{int(a)}.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    tmp = WORK / "dialog_part.mp4"
    if not download(vid, a, b, tmp):
        return None
    audio = clipper.load_audio(tmp)
    tmp.unlink(missing_ok=True)
    import numpy as np  # гучність щосекунди, дБ: крики й сміх видно навіть без чату
    n = len(audio) // 16000
    db = 20 * np.log10(np.sqrt((audio[:n * 16000].reshape(n, 16000) ** 2).mean(1)) + 1e-5) if n else []
    (WORK / f"loud_{vid}_{int(a)}.json").write_text(json.dumps([round(float(x), 1) for x in db]), encoding="utf-8")
    segs = clipper.whisper().transcribe(audio, language=clipper.speech()[0], vad_filter=True, condition_on_previous_text=False)[0]
    lines = [[round(a + s.start), s.text.strip()] for s in segs if s.text.strip()]
    cache.write_text(json.dumps(lines, ensure_ascii=False), encoding="utf-8")
    return lines


MAIN = {"gemini", "deepseek"}  # на перевіреній вручну годині разом знайшли всі 5 моментів із 5


def ask(chan, lines):
    """Вибирають Gemini і DeepSeek. Решта (якщо є ключі) лише додають голоси; без головних момент беремо, коли згодні двоє."""
    camp = campaign.load()
    prompt = lambda t: ASK.format(chan=chan, rules=camp["rules"], text=t)
    votes = {}
    if not camp.get("client"):  # безкоштовні сервіси можуть вчитись на тексті, тому розмови клієнтів їм не даємо
        import workers
        votes = workers.find(lines, prompt)
    try:
        main_votes = gemini(prompt("\n".join(f"{t} {s}" for t, s in lines)))
    except RuntimeError as e:
        if not votes:
            raise
        print(f"    {e}; рахую голоси помічників")
        return workers.merge(votes)
    if not votes:
        return main_votes
    both = workers.merge({"gemini": [m for m in main_votes if isinstance(m, dict) and workers.good(m, lines)], **votes})
    return [m for m in both if MAIN & set(m["by"]) or len(m["by"]) > 1]


def gemini(text):
    body = {"contents": [{"parts": [{"text": text}]}],
            "generationConfig": {"response_mime_type": "application/json", "temperature": 0.3}}
    last = None
    for m in list(review.models()):
        for wait in (0, 15):
            time.sleep(wait)
            try:
                d = review.call("POST", f"{review.API}/{m}:generateContent", body)
                out = json.loads(d["candidates"][0]["content"]["parts"][0]["text"])
                return out if isinstance(out, list) else out.get("moments", [])
            except Exception as e:
                last = e
                if not re.search(r"HTTP (429|500|503)", str(e)):
                    break
    raise RuntimeError(f"Gemini не відповів: {str(last)[:150]}")


def pick(found, a, b, done):
    """Найкращі моменти без дублів між собою і з уже нарізаним."""
    out = []
    for m in sorted(found, key=lambda x: -float(x.get("score", 0))):
        try:
            s, e = float(m["start"]), float(m["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if float(m.get("score", 0)) < 7 or e <= s or s < a - 5 or e > b + 60:
            continue
        e = min(max(e, s + 12), s + 50)
        if any(s < y + 20 and e > x - 20 for x, y in done) or any(s < y and e > x for x, y, _ in out):
            continue
        out.append((max(s - 4, 0), e + 4, m))
    return out


def main(chans):
    camp = campaign.load()
    chans = chans or camp.get("dialog_channels") or camp["top"][:3]
    w0, w1 = (datetime.fromisoformat(x).replace(tzinfo=timezone.utc) for x in camp["vod_window_utc"])
    told = False
    while night_run_active():
        if not told:
            print("Зараз іде нарізка записів. Почну сам, щойно вона закінчиться. Вікно не закривай.")
            told = True
        time.sleep(120)
    total = 0
    for chan in chans:
        bid = live.broadcaster_id(chan)
        st, v = live.helix("GET", "videos", {"user_id": bid, "type": "archive", "first": 40}) if bid else (0, {})
        for x in v.get("data", []) if st == 200 else []:
            made = datetime.fromisoformat(x["created_at"].replace("Z", "+00:00"))
            dur = sum(int((re.search(rf"(\d+){u}", x["duration"]) or [0, 0])[1]) * k for u, k in (("h", 3600), ("m", 60), ("s", 1)))
            a, b = max(0, (w0 - made).total_seconds()), min(dur, (w1 - made).total_seconds())
            if b - a < 60:
                continue
            vid, found = x["id"], []
            print(f"\n{chan}: слухаю запис {vid}, {hms(a)}–{hms(b)}")
            t = a
            while t < b - 30:
                end = min(t + HOUR, b)
                try:
                    lines = transcript(chan, vid, t, end)
                    if lines is None:
                        print(f"  {hms(t)}: не вдалося скачати")
                    elif lines:
                        got = ask(chan, lines)
                        found += got
                        print(f"  {hms(t)}–{hms(end)}: {len(lines)} фраз, моментів: {len(got)}")
                except Exception as e:
                    print(f"  {hms(t)}: {e}")
                t = end
            dfile = WORK / "done.txt"
            names = dfile.read_text(encoding="utf-8").split() if dfile.exists() else []
            done = [(secs(n) - 30, secs(n) + 12) for n in names if re.search(rf"_{vid}_\d{{6}}$", n)]
            for s, e, m in pick(found, a, b, done)[:camp.get("dialog_top_n", 6)]:
                print(f"\n  {hms(s)}–{hms(e)} [{m.get('score')}/10] {m.get('why_uk', '')}")
                r = subprocess.run([sys.executable, str(TOOLS / "clipper.py"), "range", f"https://www.twitch.tv/videos/{vid}",
                                    hms(s), hms(e), chan])
                if r.returncode == 0:
                    total += 1
                    with dfile.open("a", encoding="utf-8") as f:
                        f.write(f"{chan}_{vid}_{hms(s).replace(':', '')}\n")
    print(f"\nГотово: нарізано {total} діалогів. Хороші прийшли в Telegram і лежать у ready.")


def listen(chan, vid, a, b):
    """Лише розшифровка й гучність шматка запису (без Gemini): .work/dialog_<запис>_<секунда>.json, loud_..."""
    t = a
    while t < b - 30:
        end = min(t + HOUR, b)
        lines = transcript(chan, vid, t, end)
        print(f"  {hms(t)}-{hms(end)}: {'не скачалось' if lines is None else f'{len(lines)} фраз'}")
        t = end


if __name__ == "__main__" and sys.argv[1:2] == ["listen"]:
    listen(sys.argv[2], sys.argv[3], float(sys.argv[4]), float(sys.argv[5]))
elif __name__ == "__main__" and sys.argv[1:2] == ["vote"]:  # порівняти помічників і Gemini на готовій розшифровці
    import workers
    talk = json.loads(open(sys.argv[3], encoding="utf-8").read())
    q = lambda t: ASK.format(chan=sys.argv[2], rules=campaign.load()["rules"], text=t)
    res = workers.find(talk, q)
    res["gemini"] = gemini(q("\n".join(f"{t} {s}" for t, s in talk)))
    (WORK / "votes.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
elif __name__ == "__main__":
    main([c.lower() for c in sys.argv[1:]])
