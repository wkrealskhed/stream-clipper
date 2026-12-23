"""
workers.py — додаткові ШІ-помічники для роботи з текстом (DeepSeek, Mistral, Groq, OpenRouter).
Кожен окремо шукає моменти в розшифровці, потім голоси додаються до вибору Gemini, який лишається головним.
Ключі: tools/ai_keys.txt, рядки «назва=ключ» (секрет, нікому не показувати).

  python workers.py      хто підключений і чи відповідає
"""
import json
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

KEYS = Path(__file__).resolve().parent / "ai_keys.txt"
WHO = {  # адреса, моделі по черзі, скільки символів тексту за раз (0 = без поділу)
    "deepseek": ("https://api.deepseek.com", ["deepseek-v4-pro", "deepseek-flash"], 0),
    "mistral": ("https://api.mistral.ai/v1", ["mistral-medium-latest", "mistral-small-latest"], 0),
    "groq": ("https://api.groq.com/openai/v1", ["openai/gpt-oss-120b", "openai/gpt-oss-20b"], 16000),
    "openrouter": ("https://openrouter.ai/api/v1", ["openrouter/free"], 0),
}


def keys() -> dict:
    out = {}
    for line in KEYS.read_text(encoding="utf-8-sig").splitlines() if KEYS.exists() else []:
        k, _, v = line.partition("=")
        if k.strip().lower() in WHO and v.strip():
            out[k.strip().lower()] = v.strip()
    return out


def chat(who: str, prompt: str) -> str:
    url, names, _ = WHO[who]
    last = "немає ключа"
    for m in names:
        for wait in (0, 20):
            time.sleep(wait)
            req = urllib.request.Request(f"{url}/chat/completions", method="POST", headers={
                "Authorization": f"Bearer {keys().get(who, '')}", "Content-Type": "application/json", "User-Agent": "stream-clipper/1.0"},
                data=json.dumps({"model": m, "temperature": 0.3, "messages": [{"role": "user", "content": prompt}]}).encode())
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    return json.loads(r.read().decode())["choices"][0]["message"]["content"] or ""
            except urllib.error.HTTPError as e:
                last = f"HTTP {e.code}: {e.read().decode(errors='ignore')[:150]}"
                if e.code not in (429, 500, 502, 503):
                    break
            except (OSError, KeyError, IndexError, ValueError) as e:
                last = f"{type(e).__name__}: {str(e)[:100]}"
    raise RuntimeError(last)


def as_list(text: str) -> list:
    """Список моментів із відповіді, навіть якщо довкола є пояснення чи ```."""
    a, b = text.find("["), text.rfind("]")
    data = json.loads(text[a:b + 1]) if 0 <= a < b else []
    return [x for x in data if isinstance(x, dict)]


def good(m: dict, lines: list) -> bool:
    try:
        s, e, q = float(m["start"]), float(m["end"]), float(m["score"])
    except (KeyError, TypeError, ValueError):
        return False
    return lines[0][0] - 5 <= s < e <= lines[-1][0] + 60 and 1 <= q <= 10


def one(who: str, lines: list, prompt) -> list:
    size, parts, cur, n = WHO[who][2], [], [], 0
    for x in lines:
        if size and cur and n + len(x[1]) + 8 > size:
            parts.append(cur)
            cur, n = [], 0
        cur.append(x)
        n += len(x[1]) + 8
    parts.append(cur)
    out = []
    for i, p in enumerate(parts):
        if i:
            time.sleep(62)  # ліміт символів за хвилину
        out += [m for m in as_list(chat(who, prompt("\n".join(f"{t} {s}" for t, s in p)))) if good(m, lines)]
    return out


def merge(votes: dict) -> list:
    """Той самий момент від кількох: середня оцінка і +1 за кожен додатковий голос."""
    groups = []
    for who, found in votes.items():
        for m in found:
            s, e = float(m["start"]), float(m["end"])
            g = next((g for g in groups if who not in g["by"] and s < g["end"] and e > g["start"]), None)
            if g:
                g["by"].append(who)
                g["marks"].append(float(m["score"]))
            else:
                groups.append({"start": s, "end": e, "why_uk": str(m.get("why_uk", "")), "by": [who], "marks": [float(m["score"])]})
    for g in groups:
        marks = g.pop("marks")
        g["score"] = round(min(10, sum(marks) / len(marks) + len(marks) - 1), 1)
        g["why_uk"] += f" [{', '.join(g['by'])}]"
    return sorted(groups, key=lambda g: -g["score"])


def find(lines: list, prompt) -> dict:
    """prompt(текст) → запит. Повертає {хто: моменти}; порожньо, якщо немає ключів або ніхто не відповів."""
    team = list(keys())
    if not team or not lines:
        return {}

    def go(who):
        try:
            return who, one(who, lines, prompt)
        except Exception as e:
            print(f"    {who}: {str(e)[:160]}")
            return who, None
    with ThreadPoolExecutor(len(team)) as ex:
        votes = {w: r for w, r in ex.map(go, team) if r is not None}
    if votes:
        print("    " + ", ".join(f"{w}: {len(r)}" for w, r in votes.items()))
    return votes


def status() -> str:
    out = []
    for who in WHO:
        if who not in keys():
            out.append(f"{who}: ключа немає")
            continue
        try:
            out.append(f"{who}: " + ("працює" if re.search("ok", chat(who, "Answer with one word: OK"), re.I) else "дивна відповідь"))
        except Exception as e:
            out.append(f"{who}: {str(e)[:160]}")
    return " | ".join(out)


if __name__ == "__main__":
    print(status())
