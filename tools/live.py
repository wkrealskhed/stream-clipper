"""
live.py — стежить за чатом кількох стрімів наживо, на сплесках сміху/хайпу
сам створює Twitch-кліп (з субтитрами Twitch) і скачує його в ..\\raw.

Перший запуск:  python live.py login          (один раз прив'язати свій Twitch)
Робота:         python live.py watch streamer1 streamer2
Зупинити:       Ctrl+C
"""
import collections
import csv
import json
import re
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import campaign  # noqa: E402

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
RAW = ROOT / "raw"
WORK = ROOT / ".work"
TDL = TOOLS / "TwitchDownloaderCLI.exe"
FFMPEG = TOOLS / "ffmpeg.exe"
APP = TOOLS / "twitch_app.json"      # {"client_id": "..."}
TOKEN = TOOLS / "twitch_token.json"  # створюється автоматично
LOG = WORK / "live_log.csv"

BIN = 5          # с у кошику
HISTORY = 60     # кошиків фону (5 хв)
Z_TRIGGER = 6.0  # сила сплеску для кліпу
MIN_MSGS = 8     # мінімум повідомлень у кошику
COOLDOWN = 90    # с між кліпами одного каналу
CLIP_WAIT = 20   # с, поки Twitch обробить кліп
REACT_WAIT = 10  # с після сплеску чату, щоб у кліп увійшла реакція стрімера
CLIP_LEN = 45    # с, бажана довжина кліпу (якщо Twitch не прийме — буде стандартні 30)

LAUGH = re.compile(r"\b(lmao+|lmfao+|lul|lulw|kekw?|kekl|omegalul|icant|lol+|ha(ha)+|xd+|dead)\b|😂|🤣|💀", re.I)
HYPE = re.compile(r"\b(pog+|poggers|pogu|holy|omg|insane|clip ?it|no way|nahh+|sheesh|goat|w+)\b|🔥|😱", re.I)
NOISE = re.compile(r"gifted a tier|subscribed|cheer\d+", re.I)
BOTS = {"nightbot", "streamelements", "moobot", "fossabot", "streamlabs", "sery_bot", "wizebot"}

lock = threading.Lock()

# Канали й гра — з активної кампанії (tools/campaigns/*.json)
APPROVED = campaign.load()["channels"]
GAME = campaign.load()["game"].lower()  # "" — будь-яка гра
live_now = set()


def say(msg: str) -> None:
    with lock:
        print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


# ---------------- HTTP / auth ----------------
def http(method, url, data=None, headers=None):
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            txt = r.read().decode()
            return r.status, (json.loads(txt) if txt else {})
    except urllib.error.HTTPError as e:
        txt = e.read().decode(errors="ignore")
        try:
            return e.code, json.loads(txt)
        except Exception:
            return e.code, {"message": txt}


def client_id() -> str:
    if not APP.exists():
        sys.exit(f'Створи {APP.name} з вмістом {{"client_id": "ТВІЙ_CLIENT_ID"}}')
    return json.loads(APP.read_text())["client_id"]


def login() -> None:
    cid = client_id()
    st, d = http("POST", "https://id.twitch.tv/oauth2/device", {"client_id": cid, "scopes": "clips:edit"})
    if st != 200:
        sys.exit(f"Помилка device flow: {d}")
    print(f"\nВідкрий {d['verification_uri']} і підтверди вхід (код: {d['user_code']})\n")
    while True:
        time.sleep(d.get("interval", 5))
        st, t = http("POST", "https://id.twitch.tv/oauth2/token", {
            "client_id": cid, "device_code": d["device_code"], "scopes": "clips:edit",
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        if st == 200:
            TOKEN.write_text(json.dumps(t))
            print("Готово, Twitch прив'язаний.")
            return
        if t.get("message") not in ("authorization_pending",):
            sys.exit(f"Помилка входу: {t}")


_tok = {"v": None, "t": 0.0}


def token() -> str:
    if _tok["v"] and time.time() - _tok["t"] < 600:
        return _tok["v"]
    _tok["v"], _tok["t"] = _token(), time.time()
    return _tok["v"]


def _token() -> str:
    if not TOKEN.exists():
        sys.exit("Спершу: python live.py login")
    t = json.loads(TOKEN.read_text())
    st, _ = http("GET", "https://id.twitch.tv/oauth2/validate", headers={"Authorization": f"OAuth {t['access_token']}"})
    if st == 200:
        return t["access_token"]
    st, n = http("POST", "https://id.twitch.tv/oauth2/token", {
        "client_id": client_id(), "grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
    if st != 200:
        sys.exit("Токен прострочений, зроби ще раз: python live.py login")
    TOKEN.write_text(json.dumps(n))
    return n["access_token"]


def helix(method, path, params):
    url = "https://api.twitch.tv/helix/" + path + "?" + urllib.parse.urlencode(params)
    return http(method, url, headers={"Client-Id": client_id(), "Authorization": f"Bearer {token()}"})


_ids = {}


def broadcaster_id(login_name: str):
    if login_name not in _ids:
        st, d = helix("GET", "users", {"login": login_name})
        _ids[login_name] = d["data"][0]["id"] if st == 200 and d.get("data") else None
    return _ids[login_name]


# ---------------- clip ----------------
def log_row(row: list) -> None:
    WORK.mkdir(exist_ok=True)
    new = not LOG.exists()
    with lock, LOG.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "channel", "z", "msgs", "laughs", "hype", "clip_id", "status", "sample"])
        w.writerow(row)


def make_clip(chan: str, z: float, msgs: int, laughs: int, hype: int, sample: str) -> None:
    now = datetime.now()
    bid = broadcaster_id(chan)
    if not bid:
        say(f"{chan}: не знайшов канал")
        return
    time.sleep(REACT_WAIT)  # чат реагує вже після моменту — даємо реакції потрапити в кліп
    st, d = helix("POST", "clips", {"broadcaster_id": bid, "duration": CLIP_LEN})
    if st == 400:  # параметр довжини не підтримується — стандартний кліп
        st, d = helix("POST", "clips", {"broadcaster_id": bid})
    if st not in (200, 202) or not d.get("data"):
        say(f"{chan}: кліп не створено ({st}: {d.get('message', '')[:80]})")
        log_row([f"{now:%H:%M:%S}", chan, round(z, 1), msgs, laughs, hype, "", f"error {st}", sample])
        return
    cid = d["data"][0]["id"]
    say(f"{chan}: кліп {cid} (z={z:.1f}, msgs={msgs}, laugh={laughs}) — чекаю обробку")
    time.sleep(CLIP_WAIT)
    RAW.mkdir(exist_ok=True)
    dst = RAW / f"{chan}_{now:%H%M%S}_{cid[:20]}.mp4"
    for attempt in range(3):
        r = subprocess.run([str(TDL), "clipdownload", "--id", cid, "-o", str(dst), "-q", "1080p60",
                            "--ffmpeg-path", str(FFMPEG), "--collision", "Overwrite"],
                           capture_output=True, text=True)
        if r.returncode == 0 and dst.exists():
            say(f"{chan}: збережено {dst.name}")
            log_row([f"{now:%H:%M:%S}", chan, round(z, 1), msgs, laughs, hype, cid, "saved", sample])
            process(dst, chan, now, z, msgs, laughs, sample)
            return
        time.sleep(15)
    say(f"{chan}: не вдалося скачати {cid}")
    log_row([f"{now:%H:%M:%S}", chan, round(z, 1), msgs, laughs, hype, cid, "download failed", sample])


proc_lock = threading.Lock()

# Канали й гра — з активної кампанії (tools/campaigns/*.json)
APPROVED = campaign.load()["channels"]
GAME = campaign.load()["game"].lower()  # "" — будь-яка гра
live_now = set()


def process(src: Path, chan: str, when, z, msgs, laughs, sample, force: bool = False) -> None:
    """Розшифровка → вертикальний монтаж → ready/<назва>.mp4 + ready/<назва>.txt"""
    cfg_file = TOOLS / "config.json"
    cfg = json.loads(cfg_file.read_text(encoding="utf-8")) if cfg_file.exists() else {}
    if chan not in cfg and not force:
        # вебку для цього стрімера ще не налаштовано — кліп чекає в raw
        frames = WORK / "frames"
        frames.mkdir(parents=True, exist_ok=True)
        fr = frames / f"{chan}.jpg"
        if not fr.exists():
            subprocess.run([str(FFMPEG), "-v", "error", "-y", "-ss", "10", "-i", str(src), "-frames:v", "1", str(fr)])
        pend = WORK / "pending"
        pend.mkdir(exist_ok=True)
        (pend / f"{src.stem}.json").write_text(json.dumps(
            {"src": src.name, "chan": chan, "when": f"{when:%Y-%m-%d %H:%M:%S}", "z": z, "msgs": msgs,
             "laughs": laughs, "sample": sample}, ensure_ascii=False), encoding="utf-8")
        say(f"{chan}: вебку ще не налаштовано — кліп чекає в raw (потім «6 Доробити кліпи, що чекають»)")
        return
    with proc_lock:  # по одному кліпу, щоб не перевантажити ПК
        py = sys.executable
        r1 = subprocess.run([py, str(TOOLS / "clipper.py"), "transcribe", "--only", src.name], capture_output=True, text=True,
                            encoding="utf-8", errors="ignore")
        tr = WORK / "transcripts" / f"{src.stem}.txt"
        text = tr.read_text(encoding="utf-8") if tr.exists() else f"(розшифровка не вдалася)\n{r1.stderr[-300:]}"
        r2 = subprocess.run([py, str(TOOLS / "clipper.py"), "layout", "--only", src.name], capture_output=True, text=True,
                            encoding="utf-8", errors="ignore")
        out = ROOT / "ready" / src.name
        if not out.exists():
            say(f"{chan}: монтаж не вдався — {r2.stdout[-200:]}{r2.stderr[-200:]}")
            return
        (ROOT / "ready" / f"{src.stem}.txt").write_text(
            f"Канал: {chan}\nЧас: {when:%Y-%m-%d %H:%M:%S}\nСила сплеску: z={z:.1f}, повідомлень за 5 с: {msgs}, сміх: {laughs}\n"
            f"Чат: {sample}\n\nЩо кажуть у кліпі:\n{text}\n", encoding="utf-8")
        if tr.exists():
            tr.unlink()
        if (TOOLS / "gemini_key.txt").exists() and (TOOLS / "gemini_key.txt").read_text().strip():
            r3 = subprocess.run([py, str(TOOLS / "review.py"), str(out)], capture_output=True, text=True,
                                encoding="utf-8", errors="ignore")
            say(f"{chan}: Gemini → {(r3.stdout or r3.stderr).strip()[-200:]}")
        else:
            say(f"{chan}: ГОТОВО → ready\\{src.name}")


def refresh_live(channels: list) -> None:
    """Раз на 2 хв питає Twitch, хто з каналів зараз в ефірі у Fortnite."""
    global live_now
    while True:
        try:
            found = set()
            for i in range(0, len(channels), 100):
                q = urllib.parse.urlencode([("user_login", c) for c in channels[i:i + 100]] + [("first", 100)])
                st, d = http("GET", "https://api.twitch.tv/helix/streams?" + q,
                             headers={"Client-Id": client_id(), "Authorization": f"Bearer {token()}"})
                for s_ in d.get("data", []) if st == 200 else []:
                    if GAME in (s_.get("game_name") or "").lower():
                        found.add(s_["user_login"].lower())
            if found != live_now:
                say("В ефірі у Fortnite: " + (", ".join(sorted(found)) or "нікого"))
            live_now = found
        except Exception as e:
            say(f"Не вдалося оновити список ефірів: {e}")
        time.sleep(120)


# ---------------- chat ----------------
class Chan:
    def __init__(self):
        self.msgs = self.laughs = self.hype = 0
        self.sample = []
        self.hist = collections.deque(maxlen=HISTORY)
        self.last_clip = 0.0


def watch(channels: list) -> None:
    channels = [c for c in channels if broadcaster_id(c) or say(f"Канал '{c}' не знайдено — пропускаю")]
    state = {c: Chan() for c in channels}
    threading.Thread(target=refresh_live, args=(channels,), daemon=True).start()
    threading.Thread(target=pending_loop, daemon=True).start()
    say(f"Стежу за {len(channels)} каналами. Ctrl+C — зупинити.")
    next_tick = time.time() + BIN
    while True:
        try:
            s = socket.create_connection(("irc.chat.twitch.tv", 6667), timeout=10)
            s.sendall(b"NICK justinfan%d\r\n" % (int(time.time()) % 100000))
            s.sendall(("JOIN " + ",".join("#" + c for c in channels) + "\r\n").encode())
            s.settimeout(1.0)
            buf = ""
            while True:
                try:
                    data = s.recv(65536).decode("utf-8", errors="ignore")
                    if not data:
                        raise ConnectionError("chat closed")
                    buf += data
                    *lines, buf = buf.split("\r\n")
                    for ln in lines:
                        if ln.startswith("PING"):
                            s.sendall(b"PONG :tmi.twitch.tv\r\n")
                            continue
                        m = re.match(r":(\w+)!\S+ PRIVMSG #(\w+) :(.*)", ln)
                        if not m:
                            continue
                        user, ch, text = m.group(1).lower(), m.group(2).lower(), m.group(3)
                        if ch not in state or user in BOTS or NOISE.search(text):
                            continue
                        c = state[ch]
                        c.msgs += 1
                        c.laughs += bool(LAUGH.search(text))
                        c.hype += bool(HYPE.search(text))
                        if len(c.sample) < 6:
                            c.sample.append(text[:30])
                except socket.timeout:
                    pass
                if time.time() >= next_tick:
                    next_tick += BIN
                    for name, c in state.items():
                        score = c.msgs + 2.0 * c.laughs + 1.5 * c.hype
                        if len(c.hist) >= 12:
                            med = statistics.median(c.hist)
                            mad = statistics.median([abs(x - med) for x in c.hist]) or 1.0
                            z = (score - med) / (mad + 1.0)
                            if z >= Z_TRIGGER and c.msgs >= MIN_MSGS and name in live_now \
                                    and time.time() - c.last_clip >= COOLDOWN:
                                c.last_clip = time.time()
                                threading.Thread(target=make_clip, daemon=True,
                                                 args=(name, z, c.msgs, c.laughs, c.hype, " | ".join(c.sample))).start()
                        c.hist.append(score)
                        c.msgs = c.laughs = c.hype = 0
                        c.sample = []
        except KeyboardInterrupt:
            say("Зупинено.")
            return
        except Exception as e:
            say(f"Чат відпав ({e}), перепідключаюсь через 5 с")
            time.sleep(5)


def redo(cid: str, before: int, after: int) -> None:
    """Перерізає готовий Twitch-кліп із запису стріму довшим: before с до і after с після кліпу."""
    st, d = helix("GET", "clips", {"id": cid})
    if st != 200 or not d.get("data"):
        sys.exit(f"Кліп {cid} не знайдено ({st})")
    c = d["data"][0]
    if not c.get("video_id") or c.get("vod_offset") is None:
        # Twitch не дав зв'язку — рахуємо самі: час кліпу мінус початок запису стріму
        st2, v = helix("GET", "videos", {"user_id": c["broadcaster_id"], "type": "archive", "first": 5})
        made = datetime.fromisoformat(c["created_at"].replace("Z", "+00:00"))
        vid = None
        for x in v.get("data", []) if st2 == 200 else []:
            began = datetime.fromisoformat(x["created_at"].replace("Z", "+00:00"))
            if began <= made:
                vid = x
                break
        if not vid:
            sys.exit("Не знайшов запису цього стріму (можливо, стрімер вимкнув записи).")
        dur = int(round(c.get("duration") or 30))
        c["video_id"] = vid["id"]
        c["vod_offset"] = max(0, int((made - began).total_seconds()) - dur)
        say(f"Знайшов запис {vid['id']}, кліп ≈ з {c['vod_offset']} с")
    chan = c["broadcaster_name"].lower()
    start = max(0, int(c["vod_offset"]) - before)
    end = int(c["vod_offset"]) + int(round(c.get("duration") or 30)) + after
    RAW.mkdir(exist_ok=True)
    now = datetime.now()
    dst = RAW / f"{chan}_{now:%H%M%S}_redo_{cid[:14]}.mp4"
    say(f"{chan}: качаю запис {start}–{end} с (відео {c['video_id']})")
    r = subprocess.run([str(TDL), "videodownload", "--id", c["video_id"], "-b", str(start), "-e", str(end),
                        "-q", "1080p60", "-o", str(dst), "--ffmpeg-path", str(FFMPEG), "--collision", "Overwrite"])
    if r.returncode != 0 or not dst.exists():
        sys.exit("Не вдалося скачати запис.")
    process(dst, chan, now, 0.0, 0, 0, f"перерізано з кліпу {cid}")




def live_clip_times() -> dict:
    """Час (UTC) кожного кліпу LIVE-бота з live_log.csv: {канал: [datetime, ...]}."""
    from datetime import timedelta, timezone
    out, day, prev = {}, datetime(2026, 12, 20), None
    if not LOG.exists():
        return out
    for r in csv.reader(LOG.open(encoding="utf-8")):
        if len(r) < 8 or r[0] == "time" or r[7] != "saved":
            continue
        t = datetime.strptime(r[0], "%H:%M:%S").time()
        if prev and t < prev:
            day += timedelta(days=1)  # перейшли через північ
        prev = t
        local = datetime.combine(day.date(), t)
        out.setdefault(r[1].lower(), []).append((local - timedelta(hours=1)).replace(tzinfo=timezone.utc))
    return out


def vods(top_n: int = 8) -> None:
    """Сам знаходить записи стрімів турнірного дня у топ-стрімерів і ріже кожен (без дублів із LIVE-кліпами)."""
    from datetime import timezone
    camp = campaign.load()
    TOP = camp["channels"] if camp.get("vod_channels") == "all" else (camp["top"] or camp["channels"])
    top_set = set(camp["top"])
    w0, w1 = camp.get("vod_window_utc") or ["2000-01-01T00:00:00", "2100-01-01T00:00:00"]
    day0 = datetime.fromisoformat(w0).replace(tzinfo=timezone.utc)  # які записи стрімів брати
    day1 = datetime.fromisoformat(w1).replace(tzinfo=timezone.utc)
    done_file = WORK / "vods_done.txt"
    say("Спершу доробляю кліпи, що чекали налаштування вебки…")
    run_pending()
    while True:
        done = set(done_file.read_text(encoding="utf-8").split()) if done_file.exists() else set()
        q = urllib.parse.urlencode([("user_login", c) for c in TOP])
        st, d = http("GET", "https://api.twitch.tv/helix/streams?" + q,
                     headers={"Client-Id": client_id(), "Authorization": f"Bearer {token()}"})
        live_ids = {x["user_id"] for x in d.get("data", [])} if st == 200 else set()
        clips = live_clip_times()
        waiting = []
        for chan in sorted(TOP, key=lambda c: (c not in top_set, c)):  # спершу топ-стрімери
            bid = broadcaster_id(chan)
            if not bid:
                continue
            st, v = helix("GET", "videos", {"user_id": bid, "type": "archive", "first": 40})
            items = v.get("data", []) if st == 200 else []
            for k, x in enumerate(items):
                made = datetime.fromisoformat(x["created_at"].replace("Z", "+00:00"))
                h, m_, s_ = (int((re.search(rf"(\d+){u}", x.get("duration", "")) or [0, 0])[1]) for u in "hms")
                ended = made.timestamp() + h * 3600 + m_ * 60 + s_
                if made >= day1 or ended <= day0.timestamp() or x["id"] in done:
                    continue  # запис не перетинається з періодом кампанії
                now = datetime.now(timezone.utc)
                if bid in live_ids and k == 0 and now < day1:
                    waiting.append(chan)  # стрім ще йде, період кампанії не скінчився — запис неповний
                    continue
                skip = [str(int((t - made).total_seconds())) for t in clips.get(chan, []) if t >= made]
                say(f"{chan}: ріжу запис {x['id']} ({x.get('duration')}), пропускаю {len(skip)} моментів, уже кліпнутих наживо")
                cmd = [sys.executable, str(TOOLS / "clipper.py"), "auto", f"https://www.twitch.tv/videos/{x['id']}",
                       "--top", str(camp.get("vod_top_n", top_n) if chan in top_set
                                    else camp.get("vod_top_n_other", 4))]
                lim = int((day1 - made).total_seconds())  # лише до кінця періоду кампанії
                cmd += ["--to", f"{lim // 3600:02d}:{lim // 60 % 60:02d}:{lim % 60:02d}"]
                beg = int((day0 - made).total_seconds())  # стрім почався раніше — беремо з початку періоду
                if beg > 0:
                    cmd += ["--from", f"{beg // 3600:02d}:{beg // 60 % 60:02d}:{beg % 60:02d}"]
                if skip:
                    cmd += ["--skip", ",".join(skip)]
                r = subprocess.run(cmd)
                if r.returncode == 0:
                    with done_file.open("a", encoding="utf-8") as f:
                        f.write(x["id"] + "\n")
                else:
                    say(f"{chan}: запис {x['id']} не вдалося обробити — спробую наступного разу")
        subprocess.run([sys.executable, str(TOOLS / "review.py")])  # дооцінити все, що лишилось у ready
        if not waiting:
            say("Усі записи за період кампанії оброблено. Дивись папку ready.")
            return
        say(f"Ще стрімлять: {', '.join(waiting)}. Перевірю знову через 30 хв.")
        time.sleep(1800)


def pending_loop() -> None:
    """Раз на 10 хв доробляє кліпи, для яких уже налаштовано вебку в config.json."""
    while True:
        time.sleep(600)
        try:
            run_pending()
            with proc_lock:  # заодно розкласти/обрізати все, що лежить у ready (як «3 Перевірити й розкласти»)
                subprocess.run([sys.executable, str(TOOLS / "review.py")], capture_output=True)
        except Exception as e:
            say(f"Доробка кліпів, що чекають: помилка {e}")


def run_pending() -> None:
    """Доробляє кліпи, що чекали налаштування вебки (тих, для кого вона вже є в config.json)."""
    cfg = json.loads((TOOLS / "config.json").read_text(encoding="utf-8"))
    for j in sorted((WORK / "pending").glob("*.json")):
        p = json.loads(j.read_text(encoding="utf-8"))
        src = RAW / p["src"]
        if not src.exists():
            j.unlink()
            continue
        if p["chan"] not in cfg:
            continue
        say(f"{p['chan']}: доробляю {src.name}")
        process(src, p["chan"], datetime.strptime(p["when"], "%Y-%m-%d %H:%M:%S"), p["z"], p["msgs"], p["laughs"],
                p["sample"], force=True)
        j.unlink()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "login":
        login()
    elif len(sys.argv) >= 2 and sys.argv[1] == "vods":
        vods()
    elif len(sys.argv) >= 2 and sys.argv[1] == "pending":
        run_pending()
    elif len(sys.argv) >= 3 and sys.argv[1] == "redo":
        b = int(sys.argv[3]) if len(sys.argv) > 3 else 15
        e = int(sys.argv[4]) if len(sys.argv) > 4 else 20
        arg = sys.argv[2].strip().rstrip("/").split("/")[-1]
        folder = ROOT / "ready" / arg
        if arg.lower().startswith("clip") and folder.is_dir():  # передали назву папки, напр. clip3
            part = (folder / ".source").read_text(encoding="utf-8").strip().split("_", 2)[-1]
            rows = list(csv.reader(LOG.open(encoding="utf-8"))) if LOG.exists() else []
            ids = [r[6] for r in rows if len(r) > 6 and r[6].startswith(part)]
            if not ids:
                sys.exit(f"{arg}: не знайшов його Twitch-кліп (перерізати можна лише кліпи від LIVE-бота)")
            redo(ids[-1], b, e)
            old = ROOT / "rejected" / f"REPLACED_{arg}"
            old.parent.mkdir(exist_ok=True)
            folder.rename(old)
            say(f"Стару версію {arg} перенесено в rejected\\{old.name}")
        else:
            redo(arg, b, e)
    elif len(sys.argv) >= 3 and sys.argv[1] == "watch":
        args = [c.lower().lstrip("#") for c in sys.argv[2:]]
        watch(APPROVED if args == ["all"] else args)
    else:
        print(__doc__)
