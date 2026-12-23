"""
punch.py — сильний початок: лишає в кліпі тільки пік (крик, жарт, сварку, реакцію) і починає за мить до нього.
Дивиться на відео, слова з часом і гучність. Стару версію зберігає, у Telegram є кнопка «повернути».

  python punch.py <папка>
"""
import base64
import json
import os
import re
import shutil
import sys
from pathlib import Path

import clipper
import review
import tg
import verify

WORK = tg.WORK
BACK = WORK / "punch_backup"

ASK = """You are the best short-form editor for gaming clips. Cut this clip so that a stranger scrolling TikTok does not swipe away in the first 2 seconds.
Length now: {dur:.1f} s. All times are plain seconds from the start of the video.

WORDS WITH TIMES:
{words}

LOUDNESS per second above the clip's usual level, in dB (peaks often mean shouting, laughing or action):
{loud}

Find the single strongest moment (shout, roast, joke, absurd line, clutch kill, win, strong reaction) and choose start and end:
- start: right before the line or action that grabs attention. No greetings, silence, looting, running or plain callouts before it. If the payoff needs a set-up
  line to make sense, start at that set-up line.
- the very first frame should show the streamer's face clearly (not an empty chair, a blur or a back of the head) whenever the clip has a webcam.
- end: right after the payoff and the first reaction. No trailing talk about something else.
- aim for {lo}-16 s (our viewers finish 12 s clips best); up to 25 s only when the joke really needs it, up to 35 s only for one continuous strong scene.
- the first second decides: something must already be happening or being said in it.
Answer ONLY JSON: {{"start": s, "end": s, "peak": s, "why_uk": "one short Ukrainian sentence: what the viewer sees first and what the payoff is"}}"""


def loudness(audio):
    import numpy as np
    n = len(audio) // 16000
    db = np.array([20 * np.log10(np.sqrt((audio[i * 16000:(i + 1) * 16000] ** 2).mean()) + 1e-5) for i in range(n)])
    return db - np.median(db) if n else db


def snap(s, e, subs, dur, lo):
    """Не ріжемо посеред слова: початок трохи перед фразою, кінець одразу після неї."""
    s, e = max(0.0, s), min(dur, e)
    for a, b, _ in subs:
        if a < s < b:  # потрапили всередину фрази
            s = a if s - a < 1.2 else b
        if a < e < b:
            e = b
    near = [a for a, _, _ in subs if s <= a <= s + 0.8]
    if near:
        s = near[0]
    prev = max([b for _, b, _ in subs if b <= s + 0.01], default=0.0)
    s = max(prev, s - 0.35, 0.0)
    nxt = min([a for a, _, _ in subs if a >= e - 0.01], default=dur)
    e = min(e + 0.7, max(nxt - 0.05, e), dur)
    if e - s < lo:
        e = min(dur, s + lo)
        s = max(0.0, e - lo)
    return round(s, 2), round(e, 2)


def punch(d: Path):
    """Повертає (початок, кінець, чому) або None, якщо кліп і так добрий."""
    src = tg.source(d)
    clean, srt = WORK / "clean" / f"{src}.mp4", d / "subtitles.srt"
    if not clean.exists():
        raise RuntimeError("немає чистої версії цього кліпу")
    dur, lo = review.duration(clean), 8
    subs = review.parse_srt(srt.read_text(encoding="utf-8")) if srt.exists() else []
    r = verify.ask([{"inline_data": {"mime_type": "video/mp4", "data": base64.b64encode(review.proxy(clean)).decode()}},
                    {"text": ASK.format(dur=dur, lo=lo, words="\n".join(f"{a:.1f}-{b:.1f} {t}" for a, b, t in subs) or "(no speech)",
                                        loud=" ".join(f"{i}:{x:+.0f}" for i, x in enumerate(loudness(clipper.load_audio(clean)))))}])
    s, e = float(r["start"]), float(r["end"])
    if not 0 <= s < e <= dur + 2:
        raise RuntimeError(f"дивні межі {s}-{e}")
    s, e = snap(s, e, subs, dur, lo)
    why = str(r.get("why_uk", ""))
    with (WORK / "punch_log.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"clip": d.name, "src": src, "dur": round(dur, 1), "start": s, "end": e, "peak": r.get("peak"), "why": why}, ensure_ascii=False) + "\n")
    if e - s > dur - 3:  # виграш менший за 3 секунди — не чіпаємо
        (d / ".punched").write_text("", encoding="utf-8")
        return None
    BACK.mkdir(exist_ok=True)
    shutil.copy2(clean, BACK / clean.name)
    solo = WORK / "clean_solo" / clean.name
    if solo.exists():
        shutil.copy2(solo, BACK / f"{src}_solo.mp4")
    if srt.exists():
        shutil.copy2(srt, BACK / f"{src}.srt")
    (BACK / f"{src}.json").write_text(json.dumps({"trimmed": (d / ".trimmed").read_text() if (d / ".trimmed").exists() else "",
                                                 "duo": (d / ".duo").read_text(encoding="utf-8") if (d / ".duo").exists() else ""}), encoding="utf-8")
    review.trim(d, s, e, manual=True)
    if abs(review.duration(clean) - (e - s)) > 1:
        raise RuntimeError("обрізка не вдалась")
    (d / ".punched").write_text(f"{dur:.0f} → {e - s:.0f} с. {why}", encoding="utf-8")
    (d / "hooks.json").unlink(missing_ok=True)  # варіанти напису були під довгу версію
    return s, e, why


def undo(d: Path):
    src = tg.source(d)
    old, srt = BACK / f"{src}.mp4", BACK / f"{src}.srt"
    if not old.exists():
        raise RuntimeError("старої версії вже немає")
    was = json.loads((BACK / f"{src}.json").read_text(encoding="utf-8"))
    clean = WORK / "clean" / f"{src}.mp4"
    os.replace(old, clean)
    if (BACK / f"{src}_solo.mp4").exists():
        os.replace(BACK / f"{src}_solo.mp4", WORK / "clean_solo" / clean.name)
    if srt.exists():
        os.replace(srt, d / "subtitles.srt")
    for name, val in ((".trimmed", was["trimmed"]), (".duo", was["duo"])):
        if val:
            (d / name).write_text(val, encoding="utf-8")
        else:
            (d / name).unlink(missing_ok=True)
    (d / ".punched").write_text("", encoding="utf-8")
    (d / "hooks.json").unlink(missing_ok=True)
    s = d / "subtitles.srt"
    clipper.burn(clean, s if s.exists() else None, d / "clip.mp4")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    x = Path(sys.argv[1]) if Path(sys.argv[1]).exists() else tg.READY / sys.argv[1]
    try:
        r = punch(x)
        print(f"  {x.name}: " + (f"сильний початок, {r[0]:.1f}–{r[1]:.1f} с. {r[2]}" if r else "обрізати нічого"))
    except (Exception, SystemExit) as e:
        print(f"  {x.name}: сильний початок не вийшов — {str(e)[:150]}")
