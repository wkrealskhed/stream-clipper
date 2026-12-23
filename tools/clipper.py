"""
clipper.py — пошук моментів у Twitch VOD за сплесками чату і нарізка під Reels/Shorts.

Команди (запускати з папки Clips\\tools):
  python clipper.py moments <посилання_на_VOD> [--from 00:30:00] [--to 05:00:00] [--top 10]
  python clipper.py cut <посилання_на_VOD> [--top 10]
  python clipper.py layout

Структура папок (поруч із tools):
  .work/   чат, таблиці моментів, кадри для налаштування камери
  raw/     сирі шматки VOD (16:9)
  ready/   готові вертикальні кліпи 1080x1920
"""
import argparse
import csv
import json
import os
import re
import statistics
import subprocess
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
WORK = ROOT / ".work"
RAW = ROOT / "raw"
READY = ROOT / "ready"
TDL = TOOLS / "TwitchDownloaderCLI.exe"
FFMPEG = TOOLS / "ffmpeg.exe"
FFPROBE = TOOLS / "ffprobe.exe"
CONFIG = TOOLS / "config.json"
CLEAN = WORK / "clean"   # версії без субтитрів (для перевшивання після правки)

BIN = 5            # секунд у кошику
BEFORE = 30        # скільки секунд брати до піку чату (чат реагує із запізненням)
AFTER = 12         # скільки секунд після піку
MIN_GAP = 75       # мінімальна відстань між моментами, с

LAUGH = re.compile(
    r"\b(lmao+|lmfao+|lul|lulw|kekw?|kekl|omegalul|icant|lol+|ha(ha)+|xd+|dead|crying)\b|😂|🤣|💀",
    re.I)
NOISE = re.compile(r"gifted a tier|gifted \d+ |subscribed (at|with)|is gifting|cheer\d+|converted from a follower", re.I)
BOTS = {"nightbot", "streamelements", "moobot", "fossabot", "streamlabs", "sery_bot", "wizebot", "botrixoficial"}
HYPE = re.compile(
    r"\b(pog+|poggers|pogu|w+|holy|omg|insane|WTF+|clip ?it|clipped|no way|no shot|nahh+|sheesh|goat)\b|🔥|😱",
    re.I)


def vod_id(url: str) -> str:
    m = re.search(r"videos/(\d+)", url)
    if m:
        return m.group(1)
    if url.isdigit():
        return url
    sys.exit("Не бачу ID у посиланні. Потрібне посилання виду https://www.twitch.tv/videos/123456789")


def hms(sec: float) -> str:
    sec = int(max(sec, 0))
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def parse_time(t: str | None) -> float | None:
    if not t:
        return None
    parts = [float(p) for p in t.split(":")]
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return sec


def run(cmd: list) -> None:
    print("  >", " ".join(str(c) for c in cmd))
    r = subprocess.run([str(c) for c in cmd])
    if r.returncode != 0:
        sys.exit(f"Команда завершилась з помилкою (код {r.returncode}).")


def check_tools(need_ffmpeg: bool) -> None:
    if not TDL.exists():
        sys.exit(f"Немає {TDL.name} у {TOOLS}. Поклади його туди.")
    if need_ffmpeg and not FFMPEG.exists():
        sys.exit(f"Немає ffmpeg.exe у {TOOLS}. Виконай у цій папці: .\\TwitchDownloaderCLI.exe ffmpeg --download")


# ---------------- moments ----------------
def cmd_moments(a) -> None:
    check_tools(False)
    vid = vod_id(a.vod)
    WORK.mkdir(exist_ok=True)
    chat = WORK / f"chat_{vid}.json"
    if not chat.exists() or a.refresh:
        run([TDL, "chatdownload", "--id", vid, "-o", chat, "--compression", "None", "--collision", "Overwrite"])
    data = json.loads(chat.read_text(encoding="utf-8"))
    streamer = (data.get("streamer") or {}).get("name") or "streamer"
    comments = data.get("comments", [])
    if not comments:
        sys.exit("Чат порожній — можливо, VOD ще без повтору чату.")

    t0 = parse_time(a.frm) or 0
    t1 = parse_time(a.to) or float("inf")
    end = max(c["content_offset_seconds"] for c in comments)
    nbins = int(end // BIN) + 1
    msgs = [0] * nbins
    laughs = [0] * nbins
    hypes = [0] * nbins
    samples = [[] for _ in range(nbins)]
    for c in comments:
        t = c["content_offset_seconds"]
        b = int(t // BIN)
        body = (c.get("message") or {}).get("body", "") or ""
        user = ((c.get("commenter") or {}).get("name") or "").lower()
        if user in BOTS or NOISE.search(body):
            continue
        msgs[b] += 1
        if LAUGH.search(body):
            laughs[b] += 1
        if HYPE.search(body):
            hypes[b] += 1
        if len(samples[b]) < 6:
            samples[b].append(body[:40])

    score = [msgs[i] + 2.0 * laughs[i] + 1.5 * hypes[i] for i in range(nbins)]
    half = 30  # ±150 с для фону
    ranked = []
    for i in range(nbins):
        t = i * BIN
        if t < t0 or t > t1 or msgs[i] < 5:
            continue
        win = score[max(0, i - half): i + half + 1]
        med = statistics.median(win)
        mad = statistics.median([abs(x - med) for x in win]) or 1.0
        z = (score[i] - med) / (mad + 1.0)
        ranked.append((z, i))
    ranked.sort(reverse=True)

    skip = [float(x) for x in (getattr(a, "skip", None) or "").split(",") if x.strip()]
    picked = []
    for z, i in ranked:
        if z < a.min_z:
            break
        t = i * BIN
        if any(abs(t - s_) < 90 for s_ in skip):
            continue  # цей момент уже зловив LIVE-бот
        if all(abs(t - p[1] * BIN) >= MIN_GAP for p in picked):
            picked.append((z, i))
        if len(picked) >= a.top:
            break
    picked.sort(key=lambda p: p[1])

    out = WORK / f"moments_{vid}.csv"
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["rank_by_score", "peak", "start", "end", "z", "msgs", "laughs", "hype", "streamer", "sample"])
        order = {i: r + 1 for r, (_, i) in enumerate(sorted(picked, reverse=True))}
        for z, i in picked:
            t = i * BIN
            w.writerow([order[i], hms(t), hms(t - BEFORE), hms(t + AFTER), round(z, 1),
                        msgs[i], laughs[i], hypes[i], streamer, " | ".join(samples[i])])
    print(f"\n{streamer}: знайдено {len(picked)} моментів → {out.name}")
    for z, i in picked:
        t = i * BIN
        print(f"  #{order[i]:>2}  {hms(t)}  z={z:5.1f}  msgs={msgs[i]:4d}  laugh={laughs[i]:3d}  hype={hypes[i]:3d}")


# ---------------- cut ----------------
def cmd_cut(a) -> None:
    check_tools(True)
    vid = vod_id(a.vod)
    table = WORK / f"moments_{vid}.csv"
    if not table.exists():
        sys.exit("Спершу запусти: python clipper.py moments <посилання>")
    rows = list(csv.DictReader(table.open(encoding="utf-8")))
    rows = sorted(rows, key=lambda r: int(r["rank_by_score"]))[: a.top]
    RAW.mkdir(exist_ok=True)
    (WORK / "frames").mkdir(parents=True, exist_ok=True)
    got = []
    for r in rows:
        name = f"{r['streamer']}_{vid}_{r['peak'].replace(':', '')}"
        dst = RAW / f"{name}.mp4"
        done_file = WORK / "done.txt"
        done = set(done_file.read_text(encoding="utf-8").split()) if done_file.exists() else set()
        def secs(n):
            t = n.rsplit("_", 1)[1]
            return int(t[:2]) * 3600 + int(t[2:4]) * 60 + int(t[4:6])
        near = any(d.rsplit("_", 1)[0] == name.rsplit("_", 1)[0] and abs(secs(d) - secs(name)) < 60
                   for d in done if d.count("_") >= 2 and d.rsplit("_", 1)[1].isdigit() and len(d.rsplit("_", 1)[1]) == 6)
        if name in done or near:
            if dst.exists():  # скачано раніше, але не змонтовано — доробимо
                got.append(dst.name)
            else:
                print(f"  {name}: вже оброблявся — пропускаю")
            continue
        with done_file.open("a", encoding="utf-8") as f:
            f.write(name + "\n")
        if not dst.exists():
            run([TDL, "videodownload", "--id", vid, "-b", r["start"], "-e", r["end"],
                 "-q", a.quality, "-o", dst, "--ffmpeg-path", FFMPEG, "--collision", "Overwrite"])
        frame = WORK / "frames" / f"{r['streamer']}.jpg"
        if not frame.exists():
            run([FFMPEG, "-v", "error", "-y", "-ss", "10", "-i", dst, "-frames:v", "1", frame])
        got.append(dst.name)
    print(f"\nГотово: {len(got)} шматків у {RAW}")
    return got


# ---------------- subtitles ----------------
# Схоже на субтитри Twitch: звичайний регістр, біла жирна літера на напівпрозорій темній плашці,
# фіксовано внизу по центру, фрази до ~6 слів
# Як у Twitch: білий жирний текст з тонкою чорною обводкою і тінню, без плашки, один рядок внизу
SUB_STYLE = ("FontName=Arial,FontSize=10,Bold=1,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
             "BackColour=&H80000000,BorderStyle=1,Outline=1.5,Shadow=1,Alignment=2,MarginV=42")


BAD = re.compile(r"\b(mother)?(fuck|shit|bitch|dick|pussy|cunt|nigg|fag|retard)(\w*)", re.I)


BAD_RU = re.compile(r"\b(?:(?:за|на|вы|от|у|про|до|подъ|разъ|съ|объ|о|по|пере)?[её]б[аиулнёеоы]|долбо[её]б|(?:о|на|по|до|ни|от)?ху[йеёяиюї]|(?:за|на|вы|от|с|рас|по|до)?п[иі]зд|бля|сук[аиуоі]|муда[кч]|п[иі]д[оа]?р|гандон|залуп)\w*", re.I)


def censor(text: str) -> str:
    """Мати в субтитрах: fucking -> f***ing, motherfucker -> motherf***er, shit -> s***."""
    def rep(m):
        root = m.group(2)
        return (m.group(1) or "") + root[0] + "*" * (len(root) - 1) + m.group(3)
    text = BAD_RU.sub(lambda m: m[0][0] + "*" * max(len(m[0]) - 2, 1) + m[0][-1], text)
    return BAD.sub(rep, text)


def srt_time(t: float) -> str:
    ms = int(round(max(t, 0) * 1000))
    return f"{ms // 3600000:02d}:{ms % 3600000 // 60000:02d}:{ms % 60000 // 1000:02d},{ms % 1000:03d}"


def make_srt(words: list, max_words: int = 4, max_chars: int = 24, max_gap: float = 0.5) -> str:
    """Фрази до 4 слів / 24 символів (один рядок), розрив на паузах і розділових знаках."""
    chunks, cur = [], []
    for w in words:
        text_len = len(" ".join(x[2] for x in cur + [w]))
        if cur and (len(cur) >= max_words or text_len > max_chars or w[0] - cur[-1][1] > max_gap
                    or cur[-1][2].endswith((".", "?", "!")) or (len(cur[-1]) > 3 and cur[-1][3])):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    out = []
    for i, c in enumerate(chunks, 1):
        end = c[-1][1] + 0.15
        if i < len(chunks):
            end = min(end, chunks[i][0][0])  # не накладати на наступну фразу
        out.append(f"{i}\n{srt_time(c[0][0])} --> {srt_time(end)}\n{censor(' '.join(x[2] for x in c))}\n")
    return "\n".join(out)


def words_from_lines(lines: list) -> list:
    """З рядків розшифровки «0.0- 7.7  текст» робить слова з рівномірно розкиданим часом."""
    words = []
    for ln in lines:
        m = re.match(r"\s*([\d.]+)-\s*([\d.]+)\s+(.*)", ln)
        if not m:
            continue
        a, b, txt = float(m.group(1)), float(m.group(2)), m.group(3).split()
        step = (b - a) / max(len(txt), 1)
        words += [(a + k * step, a + (k + 1) * step, t, k == len(txt) - 1) for k, t in enumerate(txt)]
    return words


def cmd_resub(a) -> None:
    """Перебудовує субтитри в новому стилі для вже готових кліпів (з info.txt / .txt)."""
    check_tools(True)
    targets = []
    for d in sorted(p for p in READY.iterdir() if p.is_dir()):
        if (d / ".source").exists() and (d / "info.txt").exists():
            targets.append((CLEAN / f"{(d / '.source').read_text(encoding='utf-8').strip()}.mp4",
                            d / "info.txt", d / "subtitles.srt", d / "clip.mp4"))
    for mp4 in sorted(READY.glob("*.mp4")):
        targets.append((CLEAN / mp4.name, mp4.with_suffix(".txt"), mp4.with_suffix(".srt"), mp4))
    for clean, info, srt, out in targets:
        if not clean.exists():
            continue
        _, words = transcribe_file(clean)  # точний час кожного слова
        if not words:
            continue
        srt.write_text(make_srt(words), encoding="utf-8")
        burn(clean, srt, out)
        print(f"  {out.parent.name if out.name == 'clip.mp4' else out.name}: нові субтитри")


_nvenc = None


def has_nvenc() -> bool:
    """Чи можна кодувати на відеокарті NVIDIA (перевіряємо один раз коротким тестом)."""
    global _nvenc
    if _nvenc is None:
        try:
            r = subprocess.run([str(FFMPEG), "-v", "error", "-f", "lavfi", "-i", "color=s=256x256:d=0.2",
                                "-c:v", "h264_nvenc", "-f", "null", "-"], capture_output=True, timeout=30)
            _nvenc = r.returncode == 0
        except Exception:
            _nvenc = False
    return _nvenc


def enc(final: bool) -> list:
    """Параметри кодування. Проміжні версії — майже без втрат, фінальна — висока якість для соцмереж."""
    if has_nvenc():
        if final:
            return ["-c:v", "h264_nvenc", "-preset", "p7", "-tune", "hq", "-rc", "vbr", "-cq", "19",
                    "-b:v", "14M", "-maxrate", "20M", "-bufsize", "28M", "-spatial-aq", "1", "-temporal-aq", "1",
                    "-profile:v", "high", "-bf", "3", "-pix_fmt", "yuv420p"]
        return ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "14", "-b:v", "0", "-pix_fmt", "yuv420p"]
    if final:
        return ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-profile:v", "high", "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p"]


FONTS = TOOLS / "fonts"
WORD_COLORS = ["&H00FFFFFF", "&H0000F0FF", "&H00FFFFFF", "&H00FFF000"]  # білий, жовтий, білий, бірюзовий
HOOK_YELLOW, HOOK_GREEN = "&H0000F0FF", "&H0033FF33"


def seam_y(stem: str):
    """Де стик вебки й гри (px від верху), щоб поставити напис і слова біля нього."""
    f = CLEAN / f"{stem}.seam"
    if f.exists():
        return int(f.read_text()) or None
    cfg = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
    cam = (cfg.get(stem.split("_")[0].lower()) or {}).get("cam")
    return even(1080 * cam[3] / cam[2]) if cam else None


def ass_time(t: float) -> str:
    cs = int(round(max(t, 0) * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def parse_srt_text(text: str) -> list:
    out = []
    for block in text.strip().split("\n\n"):
        lines = block.strip().splitlines()
        if len(lines) >= 3 and "-->" in lines[1]:
            a, b = [x.strip() for x in lines[1].split("-->")]
            t = lambda x: int(x[:2]) * 3600 + int(x[3:5]) * 60 + int(x[6:8]) + int(x[9:12]) / 1000
            out.append((t(a), t(b), " ".join(lines[2:])))
    return out


def make_ass(srt_text: str, seam, hook: str = "") -> str:
    cyr = bool(re.search("[а-яіїєґё]", srt_text + hook, re.I))  # Anton не має кирилиці
    font, wide = ("Oswald Heavy", 0.42) if cyr else ("Anton", 0.40)
    """Субтитри по одному слову з «вистрибуванням» + великий напис-хук на стику вебки й гри."""
    word_y = (seam + 190) if seam else 1180
    ev = []
    k = 0
    for a, b, text in parse_srt_text(srt_text):
        words = text.split()
        total = sum(len(w) for w in words) or 1
        t = a
        for w in words:
            d = (b - a) * len(w) / total
            col = WORD_COLORS[k % len(WORD_COLORS)]
            k += 1
            ev.append(f"Dialogue: 1,{ass_time(t)},{ass_time(t + d)},Word,,0,0,0,,"
                      f"{{\\move(620,{word_y},540,{word_y},0,90)\\fscx60\\fscy60\\t(0,90,\\fscx115\\fscy115)"
                      f"\\t(90,170,\\fscx100\\fscy100)\\c{col}&}}{w.upper().strip('.,!?;:')}")
            t += d
    lines = [l.strip() for l in hook.strip().splitlines() if l.strip()][:3]
    if lines:
        base = seam if seam else 420
        top = base - 20 - 118 * (len(lines) - 1)
        for i, line in enumerate(lines):
            plain = line.replace("*", "")
            size = min(125, int(1010 / (wide * max(len(plain), 1))))
            col = "&H00FFFFFF" if i < len(lines) - 1 else HOOK_YELLOW
            txt = re.sub(r"\*(.+?)\*", lambda m: f"{{\\c{HOOK_GREEN}&}}{m.group(1)}{{\\c{col}&}}", line.upper())
            ev.append(f"Dialogue: 2,0:00:00.00,9:00:00.00,Hook,,0,0,0,,{{\\an2\\pos(540,{top + 118 * i + 50})"
                      f"\\fs{size}\\c{col}&}}{txt}")
    head = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Word,Anton,128,&H00FFFFFF,&H00FFFFFF,&H00000000,&H99000000,0,-1,0,0,100,100,2,0,1,9,5,5,40,40,0,1
Style: Hook,Anton,100,&H00FFFFFF,&H00FFFFFF,&H00000000,&H99000000,0,0,0,0,100,100,1,0,1,8,4,2,20,20,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    return head.replace(",Anton,", f",{font},") + "\n".join(ev) + "\n"


def burn(clean: Path, srt, dst: Path) -> None:
    """Фінальне кодування: слова-субтитри + напис-хук (hook.txt у папці кліпу, якщо є)."""
    tmp = WORK / f"sub_{os.getpid()}.ass"  # своє ім'я: бот і нарізка можуть кодувати одночасно
    hook_file = dst.parent / "hook.txt" if dst.name == "clip.mp4" else dst.with_suffix(".hook.txt")
    hook = hook_file.read_text(encoding="utf-8") if hook_file.exists() else ""
    srt_text = Path(srt).read_text(encoding="utf-8") if srt and Path(srt).exists() else ""
    vf = []
    if srt_text.strip() or hook.strip():
        tmp.write_text(make_ass(srt_text, seam_y(clean.stem), hook), encoding="utf-8")
        fonts = os.path.relpath(FONTS, WORK).replace("\\", "/")
        vf = ["-vf", f"subtitles={tmp.name}:fontsdir={fonts}"]
    r = subprocess.run([str(FFMPEG), "-v", "error", "-y", "-i", str(clean), *vf, "-map", "0:v:0", "-map", "0:a?",
                        "-dn", *enc(True), "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dst)],
                       cwd=str(WORK))
    tmp.unlink(missing_ok=True)
    if r.returncode != 0:
        sys.exit("Не вдалося закодувати фінальне відео.")


def cmd_burn(a) -> None:
    """Після правки ready/clipN/subtitles.srt — перевшиває субтитри в ready/clipN/clip.mp4."""
    check_tools(True)
    dirs = [READY / a.name] if a.name else sorted(d for d in READY.iterdir() if d.is_dir())
    for d in dirs:
        src_file, srt = d / ".source", d / "subtitles.srt"
        if not src_file.exists() or not srt.exists():
            continue
        clean = CLEAN / f"{src_file.read_text(encoding='utf-8').strip()}.mp4"
        if not clean.exists():
            print(f"  {d.name}: немає чистої версії — пропускаю")
            continue
        hook = d / "hook.txt"
        newest = max(srt.stat().st_mtime, hook.stat().st_mtime if hook.exists() else 0)
        if (d / "clip.mp4").stat().st_mtime >= newest and not getattr(a, "all", False):
            continue  # ні субтитри, ні напис не змінювались
        burn(clean, srt, d / "clip.mp4")
        print(f"  {d.name}: субтитри оновлено")


# ---------------- layout ----------------
def probe_size(p: Path) -> tuple[int, int]:
    err = subprocess.run([str(FFMPEG), "-hide_banner", "-i", str(p)],
                         capture_output=True, text=True, encoding="utf-8", errors="ignore").stderr
    m = re.search(r"Video:.*?(\d{3,5})x(\d{3,5})", err)
    if not m:
        sys.exit(f"Не вдалося визначити розмір відео {p.name}")
    return int(m.group(1)), int(m.group(2))


def even(x: float) -> int:
    return max(2, int(round(x / 2)) * 2)


def layout_vf(conf: dict, W: int, H: int, share: float):
    """Фільтр вертикального кадру і висота стику вебки з грою. share — частка кадру під вебку (0 = уся вебка без обрізки)."""
    cam = conf.get("cam")  # [x, y, w, h] вебки у пікселях кадру
    X0, Y0, GW, GH = conf.get("game") or [0, 0, W, H]  # де на екрані сама гра
    if not cam:
        gw = even(min(GW, GH * 9 / 16))
        gh = even(min(GH, gw * 16 / 9))
        return (f"[0:v]crop={gw}:{gh}:{even(X0 + (GW - gw) / 2)}:{even(Y0 + (GH - gh) / 2)},"
                f"scale=1080:1920:flags=lanczos,fps=60[v]"), None
    cx, cy, cw, ch = cam
    cam_h = even(1920 * share) if share else even(1080 * ch / cw)
    game_h = 1920 - cam_h
    if share:  # вирізаємо з вебки потрібну пропорцію довкола обличчя (face — де воно по ширині, 0..1)
        nw, nh = min(cw, ch * 1080 / cam_h), min(ch, cw * cam_h / 1080)
        cx = even(min(max(cx + cw * conf.get("face", 0.5) - nw / 2, cx), cx + cw - nw))
        cy, cw, ch = even(cy + (ch - nh) / 2), even(nw), even(nh)
    gw = min(GW, GH * 1080 / game_h)
    if share:  # по центру, але так, щоб у кадр гри не влізла друга вебка
        mid, x, w = X0 + GW / 2, cam[0], cam[2]
        free = x - mid if x >= mid else mid - (x + w) if x + w <= mid else 0
        free = max(free - 24, 0)  # запас на рамку довкола вебки
        gw = max(min(gw, 2 * free), min(gw, 760)) if free > 0 else gw
    gw = even(gw)
    gh = even(min(GH, gw * game_h / 1080))
    gx, gy = even(X0 + (GW - gw) / 2), even(Y0 + (GH - gh) / 2)
    return (f"[0:v]crop={cw}:{ch}:{cx}:{cy},scale=1080:{cam_h}:flags=lanczos,setsar=1[c];"
            f"[0:v]crop={gw}:{gh}:{gx}:{gy},scale=1080:{game_h}:flags=lanczos,setsar=1[g];"
            f"[c][g]vstack=inputs=2,fps=60[v]"), cam_h


def needs_relayout(d: Path) -> bool:
    """Чи є сенс переробити кліп під нову розкладку: є вебка, є запис на Twitch, розкладка стара."""
    src = (d / ".source").read_text(encoding="utf-8").strip() if (d / ".source").exists() else ""
    cfg = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
    clean = CLEAN / f"{src}.mp4"
    return bool(re.fullmatch(r".+_\d{8,}_\d{6}", src) and cfg.get("_cam_share")
                and clean.exists() and not clean.with_suffix(".seam").exists() and not (d / ".relayout_failed").exists())


def find_audio(old, new):
    """Де у new починається old: (секунда, схожість 0..1). Звук той самий, тож збіг точний."""
    import numpy as np
    step = 4
    a, b = old[::step] - old.mean(), new[::step] - new.mean()
    n = 1 << (len(a) + len(b)).bit_length()
    c = np.fft.irfft(np.fft.rfft(b, n) * np.conj(np.fft.rfft(a, n)), n)[:max(1, len(b) - len(a) // 2)]
    k = int(c.argmax())
    part = b[k:k + len(a)]
    return k * step / 16000, float(c[k] / (np.linalg.norm(a[:len(part)]) * np.linalg.norm(part) + 1e-9))


def relayout(d: Path) -> None:
    """Качає той самий шматок запису ще раз і збирає кліп у новій розкладці; межі, субтитри й напис ті самі."""
    src = (d / ".source").read_text(encoding="utf-8").strip()
    streamer, vid, t = src.rsplit("_", 2)
    clean = CLEAN / f"{src}.mp4"
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    old = load_audio(clean)
    dur = len(old) / 16000
    m = re.match(r"([\d.]+)-", (d / ".trimmed").read_text()) if (d / ".trimmed").exists() else None
    start = int(t[:2]) * 3600 + int(t[2:4]) * 60 + int(t[4:]) + (float(m[1]) if m else 0)
    # у назві — час піку моменту, сам шматок починається раніше, тому беремо із запасом і шукаємо місце за звуком
    hms = lambda x: f"{int(x) // 3600:02d}:{int(x) // 60 % 60:02d}:{int(x) % 60:02d}"
    tmp, out = WORK / f"relayout_{os.getpid()}.mp4", CLEAN / f"{src}_new.mp4"
    try:
        subprocess.run([str(TDL), "videodownload", "--id", vid, "-b", hms(max(0, start - 60)), "-e", hms(start + dur + 10), "-q", "1080p60",
                        "-o", str(tmp), "--ffmpeg-path", str(FFMPEG), "--collision", "Overwrite"], capture_output=True, timeout=600)
        if not tmp.exists():
            raise RuntimeError("не вдалося скачати запис")
        s, sim = find_audio(old, load_audio(tmp))
        if sim < 0.6:
            raise RuntimeError(f"не знайшов те саме місце в записі ({sim:.2f})")
        conf = find_cam(tmp, cfg.get(streamer.lower()) or {}, s)
        clean.with_suffix(".cam").write_text(json.dumps(conf))
        vf, seam = layout_vf(conf, *probe_size(tmp), cfg.get("_cam_share", 0))
        r = subprocess.run([str(FFMPEG), "-v", "error", "-y", "-ss", f"{s:.3f}", "-i", str(tmp), "-t", f"{dur:.3f}", "-filter_complex", vf,
                            "-map", "[v]", "-map", "0:a?", *enc(False), "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", str(out)])
        if r.returncode != 0:
            raise RuntimeError("ffmpeg не зібрав нову розкладку")
        os.replace(out, clean)
        clean.with_suffix(".seam").write_text(str(seam or 0))
    finally:
        tmp.unlink(missing_ok=True)
        out.unlink(missing_ok=True)
    srt = d / "subtitles.srt"
    burn(clean, srt if srt.exists() else None, d / "clip.mp4")


CAM_ASK = """Screenshot(s) of one Twitch stream, a few seconds apart. Find the STREAMER'S OWN live webcam overlay: the rectangle with the real person playing.
Ignore game characters, animated avatars, and small videos of OTHER streamers inside a browser window; if several webcams are visible, take the one that belongs to
the owner of this stream (usually an overlay on top of everything). Box = only the camera picture, without decorative frame, text or sub goals.
Answer ONLY JSON: {"box": [ymin, xmin, ymax, xmax] or null, "face": [y, x] or null}  (integers 0-1000 relative to the whole image; face = center of the person's face)"""


def find_cam(video: Path, conf: dict, at=None) -> dict:
    """Де на екрані вебка саме в цьому кліпі (сцени міняються). Не вийшло спитати Gemini — беремо координати з config.json."""
    try:
        import base64
        import verify
        dur = len(load_audio(video)) / 16000
        times = [at + 2, at + 9] if at is not None else [dur * .3, dur * .7]
        parts = []
        for t in times:
            r = subprocess.run([str(FFMPEG), "-v", "error", "-ss", f"{min(t, dur - 1):.2f}", "-i", str(video), "-frames:v", "1", "-vf", "scale=1280:-2",
                                "-q:v", "3", "-f", "image2pipe", "-c:v", "mjpeg", "-"], capture_output=True)
            parts.append({"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(r.stdout).decode()}})
        a = verify.ask(parts + [{"text": CAM_ASK}])
        W, H = probe_size(video)
        if not a.get("box"):
            return {**conf, "cam": None}
        y0, x0, y1, x1 = [float(q) / 1000 for q in a["box"]]
        x, y, w, h = even(x0 * W), even(y0 * H), even((x1 - x0) * W), even((y1 - y0) * H)
        if w < 120 or h < 90 or x + w > W + 2 or y + h > H + 2:
            raise ValueError(f"дивна рамка {a['box']}")
        pad = 4  # щоб не зачепити край рамки
        cam = [x + pad, y + pad, w - 2 * pad, h - 2 * pad]
        face = min(max((float(a["face"][1]) / 1000 * W - cam[0]) / cam[2], .15), .85) if a.get("face") else conf.get("face", .5)
        print(f"  вебка: {cam}, обличчя {face:.2f}")
        old = conf.get("cam")
        same = old and sum(abs(p - q) for p, q in zip(old, cam)) < 60  # сцена та сама: точні координати з config кращі
        return {**conf, "cam": old, "face": face} if same else {"cam": cam, "face": face}
    except (Exception, SystemExit) as e:
        print("  вебку автоматично не знайшов, беру з config.json:", type(e).__name__, str(e)[:80])
        return conf


def partners(streamer: str, camp: str = None) -> list:
    """Тімейти зі складів кампанії; спершу ті, чию вебку вже знаємо."""
    import campaign
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    s = streamer.lower()
    mates = [x for t in campaign.load(camp).get("teams", []) if s in t for x in t if x != s]
    return sorted(mates, key=lambda x: not (cfg.get(x) or {}).get("cam"))


def can_duo(d: Path) -> bool:
    src = (d / ".source").read_text(encoding="utf-8").strip()
    seam = CLEAN / f"{src}.seam"
    return seam.exists() and seam.read_text().strip() == "960" and re.fullmatch(r".+_\d{8,}_\d{6}", src) is not None \
        and bool(partners(src.split("_")[0], __import__("campaign").of(d)))


def voice_print(x):
    """Зміна гучності по частотах кожні 20 мс: однакова мова в двох стрімах дає однаковий малюнок, хоч гра звучить по-різному."""
    import numpy as np
    n, hop = 1024, 320
    fr = np.lib.stride_tricks.sliding_window_view(np.pad(x, (0, n)), n)[::hop] * np.hanning(n)
    sp = np.abs(np.fft.rfft(fr, axis=1)).astype("f4")
    edges = np.unique(np.geomspace(8, 260, 33).astype(int))  # 125-4000 Гц — діапазон голосу
    e = np.log(np.add.reduceat(sp, edges, axis=1)[:, :-1] + 1e-2)
    k = np.ones(50) / 50
    e = e - np.stack([np.convolve(e[:, i], k, "same") for i in range(e.shape[1])], 1)
    return e / (e.std(0) + 1e-6)


def match_voice(clip, wide):
    """Секунда у wide, де звучить clip, і наскільки пік вищий за будь-яке інше місце (1.0 = не знайдено)."""
    import numpy as np
    a, b = voice_print(clip), voice_print(wide)
    n = 1 << (len(a) + len(b)).bit_length()
    c = np.fft.irfft((np.fft.rfft(b, n, axis=0) * np.conj(np.fft.rfft(a, n, axis=0))).sum(1), n)[:max(1, len(b) - len(a))]
    k = int(c.argmax())
    rest = np.concatenate([c[:max(0, k - 25)], c[k + 25:]])
    return k * 0.02, float(c[k] / max(rest.max(), 1e-6)) if len(rest) else 0.0


def solo_base(src: str) -> Path:
    """Версія з однією вебкою (основа для будь-якого складання)."""
    clean, old = CLEAN / f"{src}.mp4", WORK / "clean_solo" / f"{src}.mp4"
    if not old.exists():
        return clean
    if abs(media_dur(old) - media_dur(clean)) > 0.3:
        raise RuntimeError("кліп обрізали після двох вебок, вихідної версії вже немає")
    return old


def media_dur(p: Path) -> float:
    import review
    review.FFMPEG = FFMPEG
    return review.duration(p)


def mates(d: Path) -> str:
    """Шукає вебки ВСІХ тімейтів у ту саму мить (синхронізація за голосами) і складає їх у .work/mates/<кліп>/<нік>.mp4."""
    import live
    from datetime import datetime, timedelta
    src = (d / ".source").read_text(encoding="utf-8").strip()
    streamer, vid, t = src.rsplit("_", 2)
    base, cfg = solo_base(src), json.loads(CONFIG.read_text(encoding="utf-8"))
    st, v = live.helix("GET", "videos", {"id": vid})
    if st != 200 or not v.get("data"):
        raise RuntimeError("запису стріму вже немає")
    cut = lambda txt: float((re.match(r"([\d.]+)-", txt or "") or [0, 0])[1])
    now = cut((d / ".trimmed").read_text(encoding="utf-8") if (d / ".trimmed").exists() else "")
    dur, voice, lead = media_dur(base), load_audio(base), 0.0
    old = WORK / "punch_backup" / f"{src}.mp4"
    if old.exists() and media_dur(old) > dur + 2:  # довша версія дає надійніший збіг голосів
        long, was = load_audio(old), cut(json.loads(old.with_suffix(".json").read_text(encoding="utf-8")).get("trimmed"))
        lead, sim = find_audio(voice, long)
        if sim > 0.6:
            voice, now = long, was
        else:
            lead = 0.0
    long_dur = len(voice) / 16000
    start = datetime.fromisoformat(v["data"][0]["created_at"].replace("Z", "+00:00")) + timedelta(
        seconds=int(t[:2]) * 3600 + int(t[2:4]) * 60 + int(t[4:]) - 30 + now)
    hms = lambda x: f"{int(x) // 3600:02d}:{int(x) // 60 % 60:02d}:{int(x) % 60:02d}"
    box, tmp, found, tried = WORK / "mates" / src, WORK / f"mates_{os.getpid()}.mp4", {}, []
    box.mkdir(parents=True, exist_ok=True)
    try:
        for p in partners(streamer, __import__("campaign").of(d)):
            bid = live.broadcaster_id(p)
            st, v = live.helix("GET", "videos", {"user_id": bid, "type": "archive", "first": 40}) if bid else (0, {})
            why = "у цей час не стрімив або запису немає"
            for x in v.get("data", []) if st == 200 else []:
                off = (start - datetime.fromisoformat(x["created_at"].replace("Z", "+00:00"))).total_seconds()
                total = sum(int((re.search(rf"(\d+){u}", x["duration"]) or [0, 0])[1]) * k for u, k in (("h", 3600), ("m", 60), ("s", 1)))
                if off < 0 or off > total:
                    continue
                tmp.unlink(missing_ok=True)
                a = max(0, int(off) - 40)
                subprocess.run([str(TDL), "videodownload", "--id", x["id"], "-b", hms(a), "-e", hms(off + long_dur + 45), "-q", "1080p60",
                                "-o", str(tmp), "--ffmpeg-path", str(FFMPEG), "--collision", "Overwrite"], capture_output=True, timeout=600)
                if not tmp.exists():
                    why = "запис не скачався"
                    continue
                s, sure = match_voice(voice, load_audio(tmp))
                shift = s + a - off
                why = f"голоси не збіглися ({sure:.2f}, зсув {shift:+.1f} с)"
                if sure < 1.35 and not (sure > 1.1 and abs(shift) < 8):  # слабший збіг приймаємо, лише якщо він там, де й має бути
                    continue
                he = find_cam(tmp, cfg.get(p) or {}, s + lead)
                if not he.get("cam"):
                    why = "стрімив, але без вебки"
                    continue
                hx, hy, hw, hh = he["cam"]
                hw, hh = even(hw), even(hh)
                r = subprocess.run([str(FFMPEG), "-v", "error", "-y", "-ss", f"{s + lead:.3f}", "-i", str(tmp), "-t", f"{dur:.3f}", "-an",
                                    "-vf", f"fps=60,crop={hw}:{hh}:{even(hx)}:{even(hy)},setsar=1", *enc(False), str(box / f"{p}.mp4")])
                if r.returncode == 0:
                    found[p] = {"w": hw, "h": hh, "face": he.get("face", .5)}
                    why = f"є ({sure:.2f}, зсув {shift:+.1f} с)"
                break
            tried.append(f"{p}: {why}")
    finally:
        tmp.unlink(missing_ok=True)
    (d / "mates.json").write_text(json.dumps({"dur": dur, "found": found, "log": tried}, ensure_ascii=False), encoding="utf-8")
    return "; ".join(tried)


def compose(d: Path, names: list) -> None:
    """Складає верх кліпу: 1 тімейт — дві вебки поруч, 2 тімейти — велика зліва й дві одна над одною справа, 3 — сітка 2×2."""
    src = (d / ".source").read_text(encoding="utf-8").strip()
    clean, base = CLEAN / f"{src}.mp4", solo_base(src)
    data = json.loads((d / "mates.json").read_text(encoding="utf-8")) if (d / "mates.json").exists() else {"found": {}}
    names = [n for n in names if n in data["found"]][:3]
    keep, out = WORK / "clean_solo" / clean.name, CLEAN / f"{src}_duo.mp4"
    keep.parent.mkdir(exist_ok=True)
    if names:
        if abs(data["dur"] - media_dur(base)) > 0.3:
            raise RuntimeError("кліп змінився, натисни «Вебки тімейтів» ще раз")
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        f = clean.with_suffix(".cam")
        me = json.loads(f.read_text()) if f.exists() else cfg.get(src.split("_")[0].lower()) or {}
        mine = 270
        if me.get("cam"):
            cx, cy, cw, ch = me["cam"]
            nw = min(cw, ch * 1080 / 960)  # як у layout_vf: яка частина вебки вже стоїть угорі
            x0 = min(max(cx + cw * me.get("face", .5) - nw / 2, cx), cx + cw - nw)
            mine = even(min(max((cx + cw * me.get("face", .5) - x0) / nw * 1080 - 270, 0), 540))
        grid = len(names) == 3
        H = 960 if len(names) == 1 else 480
        fc = f"[0:v]split[a][g0];[a]" + ("crop=1080:960:0:0,scale=540:480:flags=lanczos" if grid else f"crop=540:960:{mine}:0") + f",setsar=1[l];[g0]crop=1080:960:0:960,setsar=1[g];"
        ins = []
        for i, n in enumerate(names, 1):
            m = data["found"][n]
            pw = min(m["w"], m["h"] * 540 / H)
            ph = min(m["h"], pw * H / 540)
            px = min(max(m["w"] * m["face"] - pw / 2, 0), m["w"] - pw)
            fc += f"[{i}:v]crop={even(pw)}:{even(ph)}:{even(px)}:{even((m['h'] - ph) / 2)},scale=540:{H}:flags=lanczos,setsar=1,tpad=stop=-1:stop_mode=clone[r{i}];"
            ins += ["-i", str(WORK / "mates" / src / f"{n}.mp4")]
        if grid:
            fc += "[l][r1]hstack=inputs=2:shortest=1[t];[r2][r3]hstack=inputs=2[b];[t][b]vstack=inputs=2:shortest=1[c];"
        else:
            fc += ("[r1][r2]vstack=inputs=2[r];" if len(names) == 2 else "[r1]null[r];") + "[l][r]hstack=inputs=2:shortest=1[c];"
        fc += "[c][g]vstack=inputs=2:shortest=1[v]"
        r = subprocess.run([str(FFMPEG), "-v", "error", "-y", "-i", str(base), *ins, "-filter_complex", fc, "-map", "[v]", "-map", "0:a?",
                            "-t", f"{media_dur(base):.3f}", *enc(False), "-c:a", "copy", "-movflags", "+faststart", str(out)])
        if r.returncode != 0:
            out.unlink(missing_ok=True)
            raise RuntimeError("ffmpeg не зібрав вебки")
        if base == clean:
            os.replace(clean, keep)
        os.replace(out, clean)
        (d / ".duo").write_text(" ".join(names), encoding="utf-8")
    else:
        if base != clean:
            os.replace(base, clean)
        (d / ".duo").unlink(missing_ok=True)
    srt = d / "subtitles.srt"
    burn(clean, srt if srt.exists() else None, d / "clip.mp4")


def cmd_layout(a) -> None:
    check_tools(True)
    cfg = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
    READY.mkdir(exist_ok=True)
    done = 0
    only = getattr(a, "only", None)
    for src in sorted(RAW.glob("*.mp4")):
        if only and src.name not in only:
            continue
        dst = READY / src.name
        if dst.exists():
            continue
        streamer = src.name.split("_")[0].lower()
        conf = cfg.get(streamer) or {}
        conf = find_cam(src, conf)
        vf, seam = layout_vf(conf, *probe_size(src), cfg.get("_cam_share", 0))
        CLEAN.mkdir(parents=True, exist_ok=True)
        clean = CLEAN / src.name
        clean.with_suffix(".seam").write_text(str(seam or 0))
        clean.with_suffix(".cam").write_text(json.dumps(conf))
        run([FFMPEG, "-v", "error", "-y", "-i", src, "-filter_complex", vf, "-map", "[v]", "-map", "0:a?",
             *enc(False), "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", clean])
        srt = WORK / "transcripts" / f"{src.stem}.srt"
        if srt.exists() and srt.read_text(encoding="utf-8").strip():
            (READY / srt.name).write_text(srt.read_text(encoding="utf-8"), encoding="utf-8")
            srt.unlink()
            burn(clean, READY / srt.name, dst)
        else:
            burn(clean, None, dst)
        tr = WORK / "transcripts" / f"{src.stem}.txt"
        info = READY / f"{src.stem}.txt"
        if tr.exists() and not info.exists():
            info.write_text(f"Джерело: {src.stem}\n\nЩо кажуть у кліпі:\n{tr.read_text(encoding='utf-8')}\n",
                            encoding="utf-8")
        if dst.exists() and dst.stat().st_size > 0:
            src.unlink(missing_ok=True)  # вхідний шматок більше не потрібен
        done += 1
    print(f"\nГотово: {done} вертикальних кліпів у {READY}")


# ---------------- transcribe ----------------
def load_audio(p: Path):
    """Декодує звук через наш ffmpeg.exe у 16 кГц моно float32 (обходить PyAV)."""
    import numpy as np
    raw = subprocess.run([str(FFMPEG), "-v", "error", "-i", str(p), "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
                         capture_output=True).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0


_whisper = None


def _cuda_dlls() -> None:
    """Бібліотеки CUDA з pip-пакетів nvidia-cublas-cu12 / nvidia-cudnn-cu12 (якщо встановлені) — додаємо в пошук DLL."""
    try:
        import importlib.util
        spec = importlib.util.find_spec("nvidia")
        if not spec or not spec.submodule_search_locations:
            return
        for base in spec.submodule_search_locations:
            for b in Path(base).glob("*/bin"):
                os.add_dll_directory(str(b))
                os.environ["PATH"] = str(b) + os.pathsep + os.environ.get("PATH", "")
    except Exception:
        pass


def speech() -> tuple:
    """Мова й модель розшифровки: беруться з профілю кампанії чи клієнта, інакше англійська."""
    import campaign
    c = campaign.load()
    return c.get("lang", "en"), c.get("whisper") or ("small.en" if c.get("lang", "en") == "en" else "large-v3-turbo")


def whisper(model_name: str = ""):
    """Whisper на відеокарті, якщо є бібліотеки CUDA (див. «Прискорити розшифровку»), інакше на процесорі."""
    global _whisper
    model_name = model_name or speech()[1]
    if _whisper is None:
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            sys.exit("Встанови: python -m pip install faster-whisper")
        _cuda_dlls()
        try:
            m = WhisperModel(model_name, device="cuda", compute_type="float16")
            import numpy as np
            list(m.transcribe(np.zeros(16000, dtype=np.float32), language="en")[0])  # перевірка, що CUDA реально працює
            _whisper = m
            print("  Whisper: відеокарта")
        except Exception:
            _whisper = WhisperModel(model_name, device="cpu", compute_type="int8")
    return _whisper


def transcribe_file(path: Path):
    segs = list(whisper().transcribe(load_audio(path), language=speech()[0], vad_filter=True, word_timestamps=True)[0])
    lines = [f"{s.start:5.1f}-{s.end:5.1f}  {s.text.strip()}" for s in segs]
    words = [(w.start, w.end, w.word.strip(), k == len(s.words) - 1)
             for s in segs for k, w in enumerate(s.words or []) if w.word.strip()]
    return lines, words


def cmd_transcribe(a) -> None:
    check_tools(True)
    out_dir = WORK / "transcripts"
    out_dir.mkdir(parents=True, exist_ok=True)
    only = getattr(a, "only", None)
    for src in sorted(RAW.glob("*.mp4")):
        if only and src.name not in only:
            continue
        dst = out_dir / f"{src.stem}.txt"
        if dst.exists() and (out_dir / f"{src.stem}.srt").exists():
            continue
        lines, words = transcribe_file(src)
        (out_dir / f"{src.stem}.srt").write_text(make_srt(words), encoding="utf-8")
        dst.write_text("\n".join(lines), encoding="utf-8")
        print(f"  {src.name}: {len(lines)} фраз")


# ---------------- auto ----------------
def cmd_auto(a) -> None:
    """Повний цикл для запису стріму: моменти → шматки → розшифровка → монтаж → Gemini."""
    cmd_moments(argparse.Namespace(vod=a.vod, frm=a.frm, to=a.to, top=a.top, min_z=a.min_z, refresh=True,
                                   skip=getattr(a, "skip", None)))
    names = cmd_cut(argparse.Namespace(vod=a.vod, top=a.top, quality="1080p60"))
    if not names:
        print("Нових моментів немає.")
        return
    cmd_transcribe(argparse.Namespace(model="small.en", only=names))
    cmd_layout(argparse.Namespace(only=names))
    key = TOOLS / "gemini_key.txt"
    outs = [str(READY / n) for n in names if (READY / n).exists()]
    if outs and key.exists() and key.read_text().strip():
        subprocess.run([sys.executable, str(TOOLS / "review.py"), *outs])
    print("\nВсе готово — дивись папку ready.")


def cmd_range(a) -> None:
    """Вирізати конкретний шматок запису стріму (від-до) і провести через увесь цикл."""
    check_tools(True)
    vid = vod_id(a.vod)
    RAW.mkdir(exist_ok=True)
    name = f"{a.streamer.lower()}_{vid}_{a.frm.replace(':', '')}"
    dst = RAW / f"{name}.mp4"
    run([TDL, "videodownload", "--id", vid, "-b", a.frm, "-e", a.to, "-q", "1080p60", "-o", dst,
         "--ffmpeg-path", FFMPEG, "--collision", "Overwrite"])
    names = [dst.name]
    cmd_transcribe(argparse.Namespace(model="small.en", only=names))
    cmd_layout(argparse.Namespace(only=names))
    out = READY / dst.name
    key = TOOLS / "gemini_key.txt"
    if out.exists() and key.exists() and key.read_text().strip():
        subprocess.run([sys.executable, str(TOOLS / "review.py"), str(out)])
    print("\nГотово — дивись папку ready.")


def main() -> None:
    p = argparse.ArgumentParser(description="Пошук моментів у Twitch VOD за чатом і нарізка 9:16")
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("moments")
    m.add_argument("vod")
    m.add_argument("--from", dest="frm")
    m.add_argument("--to")
    m.add_argument("--top", type=int, default=10)
    m.add_argument("--min-z", dest="min_z", type=float, default=4.0, help="поріг сили сплеску")
    m.add_argument("--refresh", action="store_true", help="заново скачати чат (для VOD, що ще йде)")
    c = sub.add_parser("cut")
    c.add_argument("vod")
    c.add_argument("--top", type=int, default=10)
    c.add_argument("--quality", default="1080p60")
    lay = sub.add_parser("layout")
    lay.add_argument("--only", nargs="*")
    au = sub.add_parser("auto")
    au.add_argument("vod")
    au.add_argument("--from", dest="frm")
    au.add_argument("--to")
    au.add_argument("--top", type=int, default=8)
    au.add_argument("--min-z", dest="min_z", type=float, default=4.0)
    au.add_argument("--skip", help="секунди запису через кому, які вже кліпнуто (пропустити ±90 с)")
    rg = sub.add_parser("range")
    rg.add_argument("vod")
    rg.add_argument("frm")
    rg.add_argument("to")
    rg.add_argument("streamer")
    sub.add_parser("resub")
    b = sub.add_parser("burn")
    b.add_argument("name", nargs="?")
    b.add_argument("--all", action="store_true", help="перевшити всі кліпи (новий стиль)")
    t = sub.add_parser("transcribe")
    t.add_argument("--model", default="small.en")
    t.add_argument("--only", nargs="*")
    a = p.parse_args()
    {"moments": cmd_moments, "cut": cmd_cut, "layout": cmd_layout, "transcribe": cmd_transcribe, "burn": cmd_burn, "auto": cmd_auto, "resub": cmd_resub, "range": cmd_range}[a.cmd](a)


if __name__ == "__main__":
    main()
