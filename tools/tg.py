"""
tg.py — надсилає готові кліпи тобі в Telegram (на телефон), щоб публікувати прямо з нього.

Налаштування (один раз):  python tg.py setup
Надіслати одну папку:     python tg.py send "..\\ready\\clip12"
Надіслати всі ненадіслані: python tg.py all
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
READY = ROOT / "ready"
WORK = ROOT / ".work"
FFMPEG = TOOLS / "ffmpeg.exe"
CONF = TOOLS / "telegram.json"   # {"token": "...", "chat_id": 123} — секрет, нікому не показувати
LIMIT = 49 * 1024 * 1024          # бот може надсилати файли до 50 МБ


def conf() -> dict:
    return json.loads(CONF.read_text(encoding="utf-8")) if CONF.exists() else {}


def api(method: str, data: dict = None, timeout: int = 60) -> dict:
    url = f"https://api.telegram.org/bot{conf()['token']}/{method}"
    body = urllib.parse.urlencode(data).encode() if data else None
    with urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=timeout) as r:
        return json.loads(r.read().decode())


def setup() -> None:
    print("1) У Telegram відкрий @BotFather, напиши /newbot, дай боту будь-яке ім'я.")
    print("2) BotFather дасть токен (довгий рядок з двокрапкою). Встав його сюди.")
    print("   Токен — це пароль від бота: нікому його не надсилай, навіть Claude.\n")
    token = input("Токен: ").strip()
    CONF.write_text(json.dumps({"token": token}), encoding="utf-8")
    me = api("getMe")
    name = me["result"]["username"]
    print(f"\n3) Тепер відкрий у Telegram @{name} і натисни Start (або напиши йому будь-що).")
    for _ in range(60):
        upd = api("getUpdates", {"timeout": 5}, timeout=15).get("result", [])
        chats = [u["message"]["chat"]["id"] for u in upd if "message" in u]
        if chats:
            CONF.write_text(json.dumps({"token": token, "chat_id": chats[-1]}), encoding="utf-8")
            api("sendMessage", {"chat_id": chats[-1], "text": "Готово! Сюди приходитимуть готові кліпи."})
            print("Готово — бот прив'язаний, перевір Telegram.")
            return
        time.sleep(2)
    print("Не дочекався повідомлення боту. Запусти налаштування ще раз.")


def tg_copy(clip: Path) -> Path:
    """Якщо кліп більший за ліміт Telegram — робимо копію з меншим бітрейтом (та сама роздільність)."""
    if clip.stat().st_size <= LIMIT:
        return clip
    r = subprocess.run([str(FFMPEG), "-i", str(clip)], capture_output=True, text=True, encoding="utf-8", errors="ignore")
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    dur = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 30
    kbps = max(1500, int(45 * 8 * 1024 / dur) - 300)
    out = WORK / f"tg_send_{os.getpid()}.mp4"
    subprocess.run([str(FFMPEG), "-v", "error", "-y", "-i", str(clip), "-c:v", "libx264", "-preset", "slow", "-pix_fmt", "yuv420p",
                    "-b:v", f"{kbps}k", "-maxrate", f"{kbps * 3 // 2}k", "-bufsize", f"{2 * kbps}k", "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart", str(out)], check=True)
    return out


def thumb(clip: Path) -> bytes:
    """Мініатюра для файлу в чаті (Telegram приймає до 320 px)."""
    r = subprocess.run([str(FFMPEG), "-v", "error", "-ss", "1", "-i", str(clip), "-frames:v", "1", "-vf", "scale=180:320,setsar=1",
                        "-f", "image2pipe", "-c:v", "mjpeg", "-"], capture_output=True)
    return r.stdout if r.returncode == 0 else b""


def info(d: Path, k: str) -> str:
    t = (d / "info.txt").read_text(encoding="utf-8") if (d / "info.txt").exists() else ""
    m = re.search(rf"{k}:\s*(.+)", t)
    return m[1].strip() if m else ""


def score(d: Path) -> int:
    m = re.match(r"\d+", info(d, "Оцінка"))
    return int(m[0]) if m else 0


def source(d: Path) -> str:
    return (d / ".source").read_text(encoding="utf-8").strip() if (d / ".source").exists() else ""


SECTIONS = {"new": "📥 Нові", "hook": "✏️ Без напису", "ready": "🚀 Готові", "posted": "✅ Опубліковані"}


def section(d: Path) -> str:
    """У якому розділі меню зараз кліп."""
    has = lambda f: (d / f).exists()
    if has(".dropped") or not has(".source") or not has("clip.mp4"):
        return ""
    if has(".posted"):
        return "posted"
    if not has(".taken"):
        return "new"
    return "ready" if has("hook.txt") or has(".nohook") else "hook"


def clips(sec: str) -> list:
    return sorted((d for d in READY.iterdir() if d.is_dir() and section(d) == sec), key=lambda d: (rank(d), -score(d), d.name))


def rank(d: Path) -> int:
    """Спершу перевірені (🟢), потім сумнівні й неперевірені, наприкінці 🔴."""
    t = (d / "check.txt").read_text(encoding="utf-8")[:1] if (d / "check.txt").exists() else ""
    return {"🟢": 0, "🔴": 2}.get(t, 1)


def post_text(d: Path) -> str:
    """Готовий опис під відео (post.txt), а якщо його ще немає — лише хештеги кампанії."""
    if (d / "post.txt").exists():
        return (d / "post.txt").read_text(encoding="utf-8").strip()
    import campaign
    return campaign.load(campaign.of(d)).get("hashtag", "")


def caption(d: Path) -> str:
    hook = (d / "hook.txt").read_text(encoding="utf-8").strip().replace("*", "") if (d / "hook.txt").exists() else ""
    note = (d / "note.txt").read_text(encoding="utf-8").strip() if (d / "note.txt").exists() else ""
    check = (d / "check.txt").read_text(encoding="utf-8").strip() if (d / "check.txt").exists() else "⚪ Кампанію ще не перевірено"
    duo = f"👥 {source(d).split('_')[0]} + {(d / '.duo').read_text(encoding='utf-8').replace(' ', ' + ')}" if (d / ".duo").exists() else ""
    cut = (d / ".punched").read_text(encoding="utf-8").strip() if (d / ".punched").exists() else ""
    parts = [f"📁 {d.name}   ⭐ {score(d)}/10", check, duo, f"✂️ {cut}" if cut else "", f"⚠️ {note}" if note else "", f"🎬 {info(d, 'Що відбувається')}",
             f"🔤 Напис: {hook}" if hook else "", f"📝 Опис: {post_text(d)}" if hook and post_text(d) else "", f"#️⃣ {info(d, 'Кампанія')}" if info(d, "Кампанія") else ""]
    return "\n".join(p for p in parts if p)[:900]


MAP = WORK / "tg_map.json"  # id повідомлення -> який це кліп (.source)
NOTICE = WORK / "tg_notice.txt"


def remember(message_id: int, src: str) -> None:
    """Дописуємо рядок у журнал: так два процеси не затирають записи одне одного."""
    with MAP.open("a", encoding="utf-8") as f:
        f.write(json.dumps([message_id, src]) + "\n")


def source_of(message_id: int):
    found = None
    if MAP.exists():
        for line in MAP.read_text(encoding="utf-8").splitlines():
            m, src = json.loads(line)
            if m == message_id:
                found = src
    return found


def delete(message_id) -> bool:
    try:
        api("deleteMessage", {"chat_id": conf()["chat_id"], "message_id": message_id})
        return True
    except Exception:
        return False


def upload(d: Path) -> None:
    """Вантажить кліп у Telegram, запам'ятовує file_id і прибирає повідомлення: далі кліп показується миттєво."""
    c, clip = conf(), d / "clip.mp4"
    f = tg_copy(clip)
    try:
        boundary = uuid.uuid4().hex
        fields = {"chat_id": str(c["chat_id"]), "disable_notification": "true",
                  "disable_content_type_detection": "true"}  # файлом: Telegram нічого не перетискає
        body = b"".join(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode() for k, v in fields.items())
        for field, name, mime, data in (("document", f"{d.name}.mp4", "video/mp4", f.read_bytes()), ("thumbnail", "t.jpg", "image/jpeg", thumb(clip))):
            if data:
                body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{name}\"\r\n"
                         f"Content-Type: {mime}\r\n\r\n").encode() + data + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{c['token']}/sendDocument", data=body,
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=300) as r:
            m = json.loads(r.read().decode())["result"]
    finally:
        if f != clip:
            f.unlink(missing_ok=True)
    media = m.get("document") or m.get("video") or m.get("animation")
    (d / ".tg_file").write_text(media["file_id"], encoding="utf-8")
    (d / ".sent_tg").write_text(time.strftime("%Y-%m-%d %H:%M"), encoding="utf-8")
    delete(m["message_id"])


def notice() -> None:
    """Одне повідомлення «є нові кліпи» замість окремого на кожен."""
    import campaign
    n = {}
    for d in clips("new"):
        n[campaign.of(d)] = n.get(campaign.of(d), 0) + 1
    if not n:
        return
    if NOTICE.exists():
        delete(NOTICE.read_text().strip())
    m = api("sendMessage", {"chat_id": conf()["chat_id"], "text": "📥 Нові кліпи: " + ", ".join(f"{campaign.short(c)} {k}" for c, k in n.items()),
                            "reply_markup": json.dumps({"inline_keyboard": [[{"text": f"Дивитись {campaign.short(c)}", "callback_data": f"s:new:{c}"}] for c in n]})})
    NOTICE.write_text(str(m["result"]["message_id"]))


def send(d: Path) -> bool:
    if not conf().get("chat_id"):
        print("Telegram не налаштований: python tg.py setup")
        return False
    if not (d / "clip.mp4").exists():
        return False
    try:
        upload(d)
        notice()
    except Exception as e:
        print(f"  {d.name}: не вдалося надіслати в Telegram — {type(e).__name__}")
        return False
    print(f"  {d.name}: надіслано в Telegram")
    return True


if __name__ == "__main__":
    if sys.argv[1:2] == ["setup"]:
        setup()
    elif sys.argv[1:2] == ["send"] and len(sys.argv) > 2:
        send(Path(sys.argv[2]))
    elif sys.argv[1:2] == ["all"]:
        for d in clips("new") + clips("hook") + clips("ready"):
            if (d / ".tg_file").exists():
                continue
            send(d)
    else:
        print(__doc__)
