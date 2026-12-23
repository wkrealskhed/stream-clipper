"""
review.py — Gemini переглядає готові кліпи в ..\\ready і відсіює слабкі.

  python review.py                 перевірити всі ще не перевірені кліпи в ready
  python review.py <файл.mp4>      перевірити один кліп

Слабкі кліпи переносяться в ..\\rejected (щоб можна було перевірити, чи фільтр не помиляється).
Результат дописується в <назва>.txt поруч із кліпом.
"""
import base64
import json
import re
import subprocess
import time
import sys
import urllib.error
import urllib.request
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
READY = ROOT / "ready"
REJECTED = ROOT / "rejected"
WORK = ROOT / ".work"
FFMPEG = TOOLS / "ffmpeg.exe"
KEY_FILE = TOOLS / "gemini_key.txt"
MODEL_FILE = TOOLS / "gemini_model.txt"
DEAD_FILE = TOOLS / "gemini_dead.txt"     # моделі, недоступні для цього ключа (заповнюється сам)   # можна вписати модель вручну
API = "https://generativelanguage.googleapis.com/v1beta"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import campaign  # noqa: E402

CAMP = campaign.load()
MIN_SCORE = CAMP["min_score"]              # для топ-стрімерів кампанії
MIN_SCORE_OTHER = CAMP["min_score_other"]  # для всіх інших
TOP = set(CAMP["top"])
RULES = CAMP["rules"]

PROMPT = """You review a vertical short-form clip cut from a Twitch stream. {rules}

Extra context:
{context}

Watch the whole video and listen to the audio. Answer ONLY with JSON:
{{"keep": true/false, "score": 1-10, "tournament_footage": true/false, "negative_risk": true/false,
"what_happens_uk": "2-3 sentences in Ukrainian: what happens and why it is (or is not) funny/exciting",
"reason_uk": "1 sentence in Ukrainian: why keep or reject",
"best_start": seconds, "best_end": seconds}}  (plain seconds from the start of the video, e.g. 12.5, never minutes)
best_start/best_end = the tightest part worth posting (at least 10 s, so the viewer gets the context): start 0.5-1 s before the action or line that hooks the viewer
(skip slow setup, looting, silence), end right after the payoff and the streamer's reaction. Usually 8-25 s long.
Here "tournament_footage" means: the footage is ELIGIBLE under the campaign rules above (true/false).
Do NOT write any post caption or on-screen text suggestions."""


class BrokenVideo(Exception):
    pass


def key() -> str:
    k = KEY_FILE.read_text(encoding="utf-8").strip() if KEY_FILE.exists() else ""
    if not k:
        sys.exit("Порожній gemini_key.txt")
    return k


def call(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"x-goog-api-key": key(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode(errors='ignore')[:300]}")


_models = None
busy = {}  # скільки разів поспіль модель була перевантажена


def models() -> list:
    """Список моделей Flash від найновішої; якщо одна перевантажена — беремо наступну."""
    global _models
    if _models is None:
        manual = MODEL_FILE.read_text().strip() if MODEL_FILE.exists() else ""
        d = call("GET", f"{API}/models?pageSize=200")
        names = [m["name"] for m in d.get("models", [])
                 if "generateContent" in m.get("supportedGenerationMethods", [])]

        def ver(n):
            return [int(x) for x in re.search(r"gemini-([\d.]+)-flash", n).group(1).split(".") if x.isdigit()]
        full = sorted([n for n in names if re.fullmatch(r"models/gemini-[\d.]+-flash", n)], key=ver, reverse=True)
        lite = sorted([n for n in names if re.fullmatch(r"models/gemini-[\d.]+-flash-lite", n)], key=ver, reverse=True)
        flash = full + lite  # lite — лише як останній запасний варіант, вона гірше оцінює
        dead = set(DEAD_FILE.read_text().split()) if DEAD_FILE.exists() else set()
        _models = [n for n in ([manual] if manual else []) + [n for n in flash if n != manual] if n not in dead]
        if not _models:
            sys.exit("Не знайшов модель Gemini Flash. Впиши назву вручну в gemini_model.txt")
        print("Моделі: " + ", ".join(m.split("/")[-1] for m in _models[:4]))
    return _models


def proxy(src: Path) -> bytes:
    WORK.mkdir(exist_ok=True)
    tmp = WORK / f"review_proxy_{__import__('os').getpid()}.mp4"
    r = subprocess.run([str(FFMPEG), "-v", "error", "-xerror", "-y", "-i", str(src), "-vf", "scale=360:-2,fps=15",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "32", "-c:a", "aac", "-b:a", "64k",
                        str(tmp)], capture_output=True)
    if r.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise BrokenVideo(src.name)
    data = tmp.read_bytes()
    tmp.unlink()
    return data


def review(mp4: Path) -> dict:
    txt = mp4.with_suffix(".txt")
    context = txt.read_text(encoding="utf-8") if txt.exists() else "(none)"
    body = {
        "contents": [{"parts": [
            {"inline_data": {"mime_type": "video/mp4", "data": base64.b64encode(proxy(mp4)).decode()}},
            {"text": PROMPT.format(rules=RULES, context=context[:4000])},
        ]}],
        "generationConfig": {"response_mime_type": "application/json", "temperature": 0.2},
    }
    last = None
    global _models
    for m in list(models()):
        if busy.get(m, 0) >= 2:
            continue  # двічі поспіль перевантажена — у цьому запуску більше не пробуємо
        for wait in (0, 5):
            time.sleep(wait)
            try:
                d = call("POST", f"{API}/{m}:generateContent", body)
                text = d["candidates"][0]["content"]["parts"][0]["text"]
                busy[m] = 0
                if _models[0] != m and "lite" not in m:  # запам'ятати модель, яка відповідає (не lite)
                    _models = [m] + [x for x in _models if x != m]
                    MODEL_FILE.write_text(m)
                out = json.loads(text)
                if isinstance(out, list):  # інколи Gemini загортає відповідь у список
                    out = next((x for x in out if isinstance(x, dict)), {})
                return out
            except RuntimeError as e:
                last = e
                if re.search(r"HTTP (403|404)", str(e)) or "no longer available" in str(e):
                    with DEAD_FILE.open("a") as f:  # модель недоступна — більше її не пробуємо
                        f.write(m + "\n")
                    print(f"    {m}: недоступна для твого ключа — пропускаю")
                    break
                if not re.search(r"HTTP (429|500|503)", str(e)):
                    raise
                print(f"    {m}: перевантажено, чекаю…")
                if wait:
                    busy[m] = busy.get(m, 0) + 1
    raise RuntimeError(f"усі моделі зайняті: {last}")


def to_folder(mp4: Path) -> Path:
    """Переносить кліп у власну папку ready/clipN: clip.mp4 + info.txt + subtitles.srt."""
    last = ROOT / ".work" / "last_clip.txt"  # номери не повторюються: clip13 завжди той самий кліп
    n = int(last.read_text()) + 1 if last.exists() else 1
    while True:
        d = READY / f"clip{n}"
        if any(READY.glob(f"clip{n} *")):  # номер уже зайнятий опублікованим кліпом («clip6 - POSTED»)
            n += 1
            continue
        try:
            d.mkdir()
            break
        except FileExistsError:
            n += 1
    last.write_text(str(n))
    for src, name in ((mp4, "clip.mp4"), (mp4.with_suffix(".txt"), "info.txt"), (mp4.with_suffix(".srt"), "subtitles.srt")):
        if src.exists():
            src.replace(d / name)
    (d / ".source").write_text(mp4.stem, encoding="utf-8")
    (d / ".camp").write_text(campaign.name(), encoding="utf-8")
    return d


def parse_srt(text: str) -> list:
    out = []
    for block in text.strip().split("\n\n"):
        lines = block.strip().splitlines()
        if len(lines) >= 3 and "-->" in lines[1]:
            a, b = [x.strip() for x in lines[1].split("-->")]
            t = lambda x: int(x[:2]) * 3600 + int(x[3:5]) * 60 + int(x[6:8]) + int(x[9:12]) / 1000
            out.append((t(a), t(b), "\n".join(lines[2:])))
    return out


def srt_ts(t: float) -> str:
    ms = int(round(max(t, 0) * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def duration(p: Path) -> float:
    r = subprocess.run([str(FFMPEG), "-i", str(p)], capture_output=True, text=True, encoding="utf-8", errors="ignore")
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0


def trim(d: Path, best_start, best_end, manual: bool = False) -> None:
    """Обрізає кліп у папці d до найкращого шматка від Gemini (з невеликим запасом)."""
    if ((d / ".trimmed").exists() or (d / ".punched").exists()) and not manual:
        return
    try:
        bs, be = float(best_start), float(best_end)
    except (TypeError, ValueError):
        return
    clean = WORK / "clean" / f"{(d / '.source').read_text(encoding='utf-8').strip()}.mp4"
    if not clean.exists():
        return
    total = duration(clean)
    if not manual and be < 2 and total > 10:  # Gemini інколи пише 0.41 замість 41 с (хв.сек)
        bs, be = bs * 100, be * 100
    s, e = (max(0.0, bs), min(total, be)) if manual else (max(0.0, bs - 0.5), min(total, be + 1.5))
    if e - s < 3 or (not manual and (e - s < 10 or (s < 2 and total - e < 2))):
        return  # шматок закороткий або різати майже нічого
    sys.path.insert(0, str(TOOLS))
    import clipper
    tmp = clean.with_name(clean.stem + "_cut.mp4")
    r = subprocess.run([str(FFMPEG), "-v", "error", "-y", "-ss", f"{s:.2f}", "-i", str(clean), "-t", f"{e - s:.2f}",
                        *clipper.enc(False), "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", str(tmp)])
    if r.returncode != 0 or not tmp.exists():
        return
    solo = WORK / "clean_solo" / clean.name  # версію з однією вебкою ріжемо так само, щоб можна було повернутись
    if solo.exists() and abs(duration(solo) - total) < 0.3:
        cut = solo.with_name(solo.stem + "_cut.mp4")
        if subprocess.run([str(FFMPEG), "-v", "error", "-y", "-ss", f"{s:.2f}", "-i", str(solo), "-t", f"{e - s:.2f}", *clipper.enc(False),
                           "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", str(cut)]).returncode == 0:
            cut.replace(solo)
    tmp.replace(clean)
    srt = d / "subtitles.srt"
    if srt.exists():
        subs = [(a - s, b - s, t) for a, b, t in parse_srt(srt.read_text(encoding="utf-8")) if b > s and a < e]
        srt.write_text("".join(f"{i}\n{srt_ts(a)} --> {srt_ts(min(b, e - s))}\n{t}\n\n"
                               for i, (a, b, t) in enumerate(subs, 1)), encoding="utf-8")
    clipper.burn(clean, srt if srt.exists() else None, d / "clip.mp4")
    m = re.match(r"([\d.]+)-", (d / ".trimmed").read_text(encoding="utf-8")) if (d / ".trimmed").exists() else None
    base = float(m[1]) if m else 0.0  # рахуємо від початку вихідного шматка, навіть якщо ріжемо вдруге
    (d / ".trimmed").write_text(f"{base + s:.1f}-{base + e:.1f}", encoding="utf-8")
    print(f"    обрізано до {s:.1f}–{e:.1f} с ({e - s:.0f} с замість {total:.0f})")


def trim_all() -> None:
    """Обрізає вже розкладені папки clipN за «Найкращий шматок» з info.txt."""
    for d in sorted(x for x in READY.iterdir() if x.is_dir() and x.name.startswith("clip")):
        info = d / "info.txt"
        m = re.search(r"Найкращий шматок: ([\d.]+)\D+([\d.]+) с", info.read_text(encoding="utf-8")) if info.exists() else None
        if m and (d / ".source").exists():
            print(f"  {d.name}:")
            trim(d, m[1], m[2])


def handle(mp4: Path, fresh_ok: bool = False) -> None:
    txt = mp4.with_suffix(".txt")
    if txt.exists() and "=== Gemini ===" in txt.read_text(encoding="utf-8"):
        if "ЗАЛИШИТИ" in txt.read_text(encoding="utf-8"):
            to_folder(mp4)
        return
    if not fresh_ok and time.time() - mp4.stat().st_mtime < 90:
        return  # файл ще може дописуватись іншим процесом
    manual = CAMP.get("by_claude")  # моменти вибрані й перевірені без Gemini
    try:
        r = {"score": 8, "keep": True, "tournament_footage": True, "negative_risk": False, "what_happens_uk": "",
             "reason_uk": "момент вибрано за текстом розмови", "best_start": None, "best_end": None} if manual else review(mp4)
    except BrokenVideo:
        REJECTED.mkdir(exist_ok=True)
        for f in (mp4, txt, mp4.with_suffix(".srt")):
            if f.exists():
                f.replace(REJECTED / f"BROKEN_{f.name}")
        print(f"  {mp4.name}: пошкоджене відео → rejected")
        return
    except Exception as e:
        print(f"  {mp4.name}: помилка Gemini — {str(e)[:200]}")
        return
    chan = mp4.name.split("_")[0].lower()
    need = MIN_SCORE if chan in TOP else MIN_SCORE_OTHER
    keep = bool(r.get("keep")) and r.get("score", 0) >= need and r.get("tournament_footage", True) \
        and not r.get("negative_risk", False)
    note = (f"\n=== Gemini ===\nОцінка: {r.get('score')}/10 → {'ЗАЛИШИТИ' if keep else 'ВІДСІЯНО'}\n"
            f"Турнір: {r.get('tournament_footage')}, ризик негативу: {r.get('negative_risk')}\n"
            f"Що відбувається: {r.get('what_happens_uk')}\nЧому: {r.get('reason_uk')}\n"
            f"Найкращий шматок: {r.get('best_start')}–{r.get('best_end')} с\n"
            f"Кампанія: {CAMP.get('name', '')}, хештег: {CAMP.get('hashtag', '')}\n")
    with txt.open("a", encoding="utf-8") as f:
        f.write(note)
    if not keep:
        REJECTED.mkdir(exist_ok=True)
        for f in (mp4, txt, mp4.with_suffix(".srt")):
            if f.exists():
                f.replace(REJECTED / f.name)
        extra = "" if chan in TOP else f" (не топ-стрімер, потрібно {need}+)"
        print(f"  {mp4.name}: {r.get('score')}/10 → відсіяно{extra}")
    else:
        d = to_folder(mp4)
        print(f"  {mp4.name}: {r.get('score')}/10 → {d.name}")
        if not manual:
            subprocess.run([sys.executable, str(TOOLS / "punch.py"), str(d)])  # сильний початок
        trim(d, r.get("best_start"), r.get("best_end"))  # запасний варіант, якщо попередній крок не вийшов
        subprocess.run([sys.executable, str(TOOLS / "verify.py"), str(d)])  # чи справді підходить кампанії
        if (TOOLS / "telegram.json").exists():  # одразу на телефон
            subprocess.run([sys.executable, str(TOOLS / "tg.py"), "send", str(d)])


if __name__ == "__main__":
    if sys.argv[1:] == ["trim"]:
        trim_all()
        sys.exit()
    if len(sys.argv) == 5 and sys.argv[1] == "trim":  # review.py trim clip6 17 30 — обрізати вручну
        trim(READY / sys.argv[2], sys.argv[3], sys.argv[4], manual=True)
        sys.exit()
    files = [Path(a) for a in sys.argv[1:]] or sorted(READY.glob("*.mp4"))
    files = [f for f in files if f.exists() and f.parent == READY]
    explicit = bool(sys.argv[1:])
    for f in files:
        handle(f, fresh_ok=explicit)
    if not explicit:
        trim_all()  # заодно обрізати розкладені кліпи, які ще не обрізані
