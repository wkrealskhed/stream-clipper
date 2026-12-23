"""Активна кампанія: tools/campaign.txt містить назву файлу з tools/campaigns/ (без .json)."""
import json
import os
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
DIR = TOOLS / "campaigns"
ACTIVE = TOOLS / "campaign.txt"


def name() -> str:
    if os.environ.get("CLIP_CAMP"):  # разова нарізка для іншої кампанії
        return os.environ["CLIP_CAMP"]
    return ACTIVE.read_text(encoding="utf-8").strip() if ACTIVE.exists() else "example"


def of(d) -> str:
    """Кампанія конкретного кліпу (файл .camp у його папці): у ready можуть лежати кліпи різних кампаній."""
    f = Path(d) / ".camp"
    return f.read_text(encoding="utf-8").strip() if f.exists() else "example"


def short(which: str) -> str:
    try:
        c = load(which)
        return c.get("short") or c["name"]
    except (SystemExit, KeyError):
        return which


def load(which: str = None) -> dict:
    p = DIR / f"{which or name()}.json"
    if not p.exists():
        raise SystemExit(f"Немає профілю кампанії {p}. Обери кампанію: «0 Вибрати кампанію».")
    c = json.loads(p.read_text(encoding="utf-8"))
    c.setdefault("game", "")
    c.setdefault("top", [])
    c.setdefault("min_score", 6)
    c.setdefault("min_score_other", c["min_score"])
    c["channels"] = [x.lower() for x in c.get("channels", [])]
    c["top"] = [x.lower() for x in c["top"]]
    return c


def choose() -> None:
    names = sorted(p.stem for p in DIR.glob("*.json") if not p.stem.startswith("_"))
    print("Кампанії:")
    for i, n in enumerate(names, 1):
        c = json.loads((DIR / f"{n}.json").read_text(encoding="utf-8"))
        mark = "  <- зараз" if n == name() else ""
        print(f"  {i}. {n}: {c.get('name', '')} ({len(c.get('channels', []))} каналів){mark}")
    s = input("Номер кампанії (Enter — лишити як є): ").strip()
    if s.isdigit() and 1 <= int(s) <= len(names):
        ACTIVE.write_text(names[int(s) - 1], encoding="utf-8")
        print("Активна кампанія:", names[int(s) - 1])


if __name__ == "__main__":
    choose()
