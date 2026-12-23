"""
cleanup.py — прибирає робочі файли, які вже не потрібні. Бот запускає це сам раз на день.

Не чіпає: кліпи в роботі, усе викинуте або опубліковане за останні KEEP_DAYS днів, папку ready.
  python cleanup.py        показати, що видалилось би
  python cleanup.py go     видалити
"""
import shutil
import sys
import time
from pathlib import Path

import tg

ROOT = Path(__file__).resolve().parent.parent
WORK, READY, REJ = ROOT / ".work", ROOT / "ready", ROOT / "rejected"
KEEP_DAYS = 3   # скільки днів можна повернути викинутий кліп
CHAT_DAYS = 7   # чат стрімів, розшифровки
DAY = 86400


def age(p: Path) -> float:
    return (time.time() - p.stat().st_mtime) / DAY


def size(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.is_dir() else p.stat().st_size


def plan() -> list:
    need, out = set(), []
    for d in READY.iterdir():
        if d.is_dir() and (d / ".source").exists():
            done = d / ".posted"
            if not done.exists() or age(done) < KEEP_DAYS:
                need.add(tg.source(d).lower())
    for p in REJ.iterdir() if REJ.exists() else []:
        if age(p) >= KEEP_DAYS:
            out.append(p)
        else:
            src = p / ".source"
            need.add((src.read_text(encoding="utf-8").strip() if src.exists() else p.stem).lower())
    need = tuple(x for x in need if x)
    for sub in ("clean", "clean_solo", "punch_backup", "mates"):
        for f in (WORK / sub).iterdir() if (WORK / sub).exists() else []:
            if not f.name.lower().startswith(need) and age(f) > 1:
                out.append(f)
    out += [f for f in WORK.glob("tg_send*.mp4") if age(f) > 1]
    out += [f for m in ("chat_*.json", "dialog_*.json") for f in WORK.glob(m) if age(f) > CHAT_DAYS]
    return out


def main(go: bool = True) -> int:
    """Повертає, скільки байтів звільнено (або звільнилось би)."""
    freed = 0
    for p in plan():
        try:
            n = size(p)
            if go:
                shutil.rmtree(p) if p.is_dir() else p.unlink()
            freed += n
        except OSError:
            pass  # файл зайнятий — наступного разу
    return freed


if __name__ == "__main__":
    go = sys.argv[1:] == ["go"]
    print(("Звільнено" if go else "Можна звільнити"), round(main(go) / 1e9, 1), "ГБ")
