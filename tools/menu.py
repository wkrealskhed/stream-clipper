"""Головне меню кліпів: усі дії в одному вікні."""
import subprocess
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
PY = sys.executable


def run(*args):
    subprocess.run([PY, *args], cwd=str(TOOLS))


def ask(q, default=""):
    a = input(q + (f" (Enter = {default})" if default else "") + ": ").strip()
    return a or default


def camp_name():
    try:
        sys.path.insert(0, str(TOOLS))
        import campaign
        return campaign.load().get("name", campaign.name())
    except SystemExit:
        return "не вибрана"


ACTIONS = [
    ("ЩОДНЯ", None),
    ("Записи стрімів — нарізати на ніч", lambda: run("live.py", "vods")),
    ("Перевірити й розкласти готові кліпи", lambda: run("review.py")),
    ("Зібрати кліпи на день", lambda: run("day.py", ask("Скільки кліпів", "6"))),
    ("Надіслати в Telegram усі готові", lambda: run("tg.py", "all")),
    ("LIVE-бот (поки стрімлять)", lambda: run("live.py", "watch", "all")),
    ("Пошук діалогів і підколок у записах (довго, на ніч)", lambda: run("dialog.py")),
    ("ВИПРАВИТИ КЛІП", None),
    ("Перевшити субтитри й написи (після правки hook.txt / subtitles.srt)", lambda: run("clipper.py", "burn")),
    ("Обрізати кліп вручну", lambda: run("review.py", "trim", ask("Папка (напр. clip12)"), ask("З якої секунди"), ask("До якої секунди"))),
    ("Перерізати кліп довшим (лише кліпи LIVE-бота)", lambda: run("live.py", "redo", ask("Папка (напр. clip3)"), ask("Секунд додати ДО", "15"), ask("Секунд додати ПІСЛЯ", "20"))),
    ("Доробити кліпи, що чекали вебку", lambda: run("live.py", "pending")),
    ("ВРУЧНУ", None),
    ("Вирізати шматок запису стріму (від-до)", lambda: run("clipper.py", "range", ask("Посилання на запис (twitch.tv/videos/...)"), ask("З якого часу (01:53:00)"), ask("До якого часу (01:57:30)"), ask("Логін стрімера (напр. streamer1)"))),
    ("Нарізати один запис стріму повністю", lambda: (lambda v, f: run("clipper.py", "auto", v, *(["--from", f] if f else [])))(ask("Посилання на запис"), ask("З якого часу, або Enter"))),
    ("НАЛАШТУВАННЯ", None),
    ("Вибрати кампанію", lambda: run("campaign.py")),
    ("Прискорити розшифровку (бібліотеки NVIDIA, один раз)", lambda: subprocess.run([PY, "-m", "pip", "install", "--upgrade", "nvidia-cublas-cu12", "nvidia-cudnn-cu12==9.*"])),
]


def main():
    while True:
        print("\n" + "=" * 60)
        print(f"  КЛІПИ   |   кампанія: {camp_name()}")
        print("=" * 60)
        items = []
        for title, fn in ACTIONS:
            if fn is None:
                print(f"\n {title}")
            else:
                items.append(fn)
                print(f"  {len(items):>2}. {title}")
        print("\n   0. Вийти")
        c = input("\nНомер: ").strip()
        if c == "0":
            return
        if c.isdigit() and 1 <= int(c) <= len(items):
            try:
                items[int(c) - 1]()
            except KeyboardInterrupt:
                print("\nЗупинено.")
            input("\nНатисни Enter, щоб повернутись у меню…")


if __name__ == "__main__":
    main()
