"""
day.py — збирає кліпи на сьогодні: N найкращих неопублікованих папок з ready
копіює в папку «ДЕНЬ <дата>» (1.mp4, 2.mp4 …) разом із файлом-шпаргалкою.

  python day.py 6
"""
import re
import shutil
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
READY = ROOT / "ready"


def score(d: Path) -> int:
    info = d / "info.txt"
    m = re.search(r"Оцінка: (\d+)", info.read_text(encoding="utf-8")) if info.exists() else None
    return int(m[1]) if m else 0


def main(n: int) -> None:
    dirs = [d for d in READY.iterdir() if d.is_dir() and "POSTED" not in d.name and (d / "clip.mp4").exists()
            and not any((d / f).exists() for f in (".in_day", ".posted", ".dropped"))]
    dirs.sort(key=lambda d: (-score(d), d.name))
    pick = dirs[:n]
    if not pick:
        print("Немає нових готових кліпів.")
        return
    out = ROOT / f"ДЕНЬ {date.today():%Y-%m-%d}"
    out.mkdir(exist_ok=True)
    start = len(list(out.glob("*.mp4"))) + 1
    notes = []
    for i, d in enumerate(pick, start):
        shutil.copy2(d / "clip.mp4", out / f"{i}.mp4")
        (d / ".in_day").write_text(out.name, encoding="utf-8")
        info = (d / "info.txt").read_text(encoding="utf-8") if (d / "info.txt").exists() else ""
        what = (re.search(r"Що відбувається:\s*(.+)", info) or [None, ""])[1].strip()
        hook = (d / "hook.txt").read_text(encoding="utf-8").replace("*", "").strip() if (d / "hook.txt").exists() else "(напису немає)"
        notes.append(f"{i}. папка {d.name}, оцінка {score(d)}/10\n   Що там: {what}\n   Напис: {hook}\n")
    with (out / "шпаргалка.txt").open("a", encoding="utf-8") as f:
        f.write("\n".join(notes))
    print(f"Готово: {len(pick)} кліпів у «{out.name}». Публікуй по одному раз на годину, подавай протягом 30 хв.")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 6)
