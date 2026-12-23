"""
stats.py — статистика переглядів. YouTube: публічна стрічка каналу. TikTok, Instagram, X: числа зі скрінів, які користувач кидає боту.
Дані: .work/stats.jsonl (заміри), .work/posts.json (опубліковані кліпи та їхній формат), tools/accounts.json (канал YouTube).
"""
import base64
import json
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime

import review
import tg
import verify

WORK, READY = tg.WORK, tg.READY
LOG, POSTS, ACC = WORK / "stats.jsonl", WORK / "posts.json", tg.TOOLS / "accounts.json"
NAMES = {"tiktok": "TikTok", "youtube": "YouTube", "instagram": "Instagram", "x": "X"}

ASK = """Screenshot from a clipper's own phone or computer: a profile grid, one video, video analytics or a campaign dashboard.
Read the statistics that are really visible. His published clips (id: on-screen hook text, time published):
{posts}
Match each video in the screenshot to an id by the text on the thumbnail/title. If you cannot match with confidence use clip null and give the visible title.
"1.2K" means 1200. Platform cues: YouTube has a red logo, "Shorts", "subscribers", "views" words; TikTok has a play triangle with a number on thumbnails, "Following / Followers / Likes"; Instagram has "posts", "followers", Reels tab. Do not guess hidden numbers. "2,2" style numbers may use a comma as decimal separator.
Answer ONLY JSON: {{"platform": "tiktok" | "youtube" | "instagram" | "x" | null, "followers": int or null, "items": [
{{"clip": "id or null", "title": "visible text or null", "views": int or null, "likes": int or null, "avg_watch_s": number or null, "watched_full_pct": number or null}}]}}"""


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "ignore")


def load(f, default):
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def posts() -> dict:
    """Усі опубліковані кліпи: напис, коли, скільки вебок, довжина. Поповнюється з папок ready."""
    p = load(POSTS, {})
    here = {tg.source(d): d for d in tg.clips("posted")}
    for src, d in here.items():
        if src in p:
            continue
        when = (d / ".posted").read_text(encoding="utf-8").strip()
        hook = (d / "hook.txt").read_text(encoding="utf-8").replace("*", "") if (d / "hook.txt").exists() else ""
        cam = (WORK / "clean" / f"{src}.seam")
        one = 1 if cam.exists() and cam.read_text().strip() not in ("", "0") else 0
        p[src] = {"name": d.name, "hook": " ".join(hook.split()), "t": when,
                  "cams": len((d / ".duo").read_text(encoding="utf-8").split()) + 1 if (d / ".duo").exists() else one,
                  "new": cam.exists(), "dur": round(review.duration(d / "clip.mp4"))}
    for src in list(p):  # натиснули «Помилково» — прибираємо
        if src not in here and any(x.is_dir() and tg.source(x) == src for x in READY.iterdir()):
            del p[src]
    POSTS.write_text(json.dumps(p, ensure_ascii=False, indent=1), encoding="utf-8")
    return p


def save(rows, batch):
    with LOG.open("a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps({"t": int(time.time()), "batch": batch, **r}, ensure_ascii=False) + "\n")


def rows():
    out = []
    if LOG.exists():
        for line in LOG.read_text(encoding="utf-8").splitlines():
            out.append(json.loads(line))
    bad = {r["undo"] for r in out if "undo" in r}
    return [r for r in out if "undo" not in r and r.get("batch") not in bad]


# ---------------- YouTube ----------------
def set_youtube(link: str) -> str:
    """Запам'ятовує канал за посиланням. Повертає його назву."""
    m = re.search(r"channel/(UC[\w-]{22})", link)
    cid = m[1] if m else None
    if not cid:
        h = re.search(r"youtube\.com/(@[\w.\-%]+|c/[\w.\-%]+|user/[\w.\-%]+)", link)
        if not h:
            raise RuntimeError("це не посилання на канал YouTube")
        page = get("https://www.youtube.com/" + h[1])
        m = re.search(r'channel_id=(UC[\w-]{22})', page) or re.search(r'"externalId":"(UC[\w-]{22})"', page) or re.search(r'/channel/(UC[\w-]{22})', page)
        if not m:
            raise RuntimeError("не знайшов канал за цим посиланням")
        cid = m[1]
    title, vids = feed(cid)
    ACC.write_text(json.dumps({**load(ACC, {}), "youtube": cid}), encoding="utf-8")
    return f"{title} ({len(vids)} відео)"


def feed(cid):
    root = ET.fromstring(get("https://www.youtube.com/feeds/videos.xml?" + urllib.parse.urlencode({"channel_id": cid})))
    ns = {"a": "http://www.w3.org/2005/Atom", "m": "http://search.yahoo.com/mrss/", "y": "http://www.youtube.com/xml/schemas/2015"}
    out = []
    for e in root.findall("a:entry", ns):
        v, s = e.find(".//m:statistics", ns), e.find(".//m:starRating", ns)
        out.append({"id": e.findtext("y:videoId", "", ns), "title": e.findtext("a:title", "", ns),
                    "t": datetime.fromisoformat(e.findtext("a:published", "", ns).replace("Z", "+00:00")).timestamp(),
                    "views": int(v.get("views")) if v is not None and v.get("views") else None,
                    "likes": int(s.get("count")) if s is not None and s.get("count") else None})
    return root.findtext("a:title", "", ns), out


def youtube():
    cid = load(ACC, {}).get("youtube")
    if not cid:
        return False
    _, vids = feed(cid)
    ps, link = posts(), load(WORK / "yt_map.json", {})
    for v in vids:  # яке відео — який кліп: за часом публікації (±2 год)
        if v["id"] in link:
            continue
        near = []
        for src, p in ps.items():
            if p["t"] and src not in link.values():
                gap = abs(datetime.strptime(p["t"], "%Y-%m-%d %H:%M").timestamp() - v["t"])
                near.append((gap, src))
        if near and min(near)[0] < 7200:
            link[v["id"]] = min(near)[1]
    (WORK / "yt_map.json").write_text(json.dumps(link), encoding="utf-8")
    save([{"platform": "youtube", "clip": link.get(v["id"]), "title": v["title"], "views": v["views"], "likes": v["likes"]}
          for v in vids if v["views"] is not None], f"yt{int(time.time())}")
    return True


# ---------------- скріни ----------------
def screenshot(data: bytes, note: str = ""):
    """Читає числа зі скріна. Повертає (номер партії, текст для чату)."""
    ps = posts()
    listing = "\n".join(f"{s}: {p['hook'] or p['name']} ({p['t'] or 'earlier'})" for s, p in ps.items()) or "(none)"
    r = verify.ask([{"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(data).decode()}},
                    {"text": ASK.format(posts=listing) + (f"\nHis comment to the screenshot: {note}" if note else "")}])
    plat = r.get("platform") if r.get("platform") in NAMES else None
    items = [x for x in r.get("items") or [] if isinstance(x, dict) and any(x.get(k) is not None for k in ("views", "avg_watch_s", "watched_full_pct"))]
    if not items:
        return None, "На скріні не бачу переглядів. Потрібен профіль із цифрами під відео або аналітика одного відео."
    if not plat:
        return None, "Не зрозумів, яка це платформа. Надішли ще раз і в підписі напиши: tiktok, instagram, youtube або x."
    yt = {}
    for x in rows():
        if x["platform"] == "youtube" and x.get("batch", "").startswith("yt"):
            yt[x.get("clip") or x["title"]] = x["views"]
    near = lambda v: any(abs(v - q) <= max(2, q * .06) for q in yt.values())
    got = [x["views"] for x in items if x.get("views") is not None]
    if plat != "youtube" and len(got) >= 5 and len(yt) >= 5 and max(got) > 50 and sum(near(v) for v in got) >= len(got) * .8:
        plat = "youtube"  # числа збігаються з тими, що дав сам YouTube: це його скрін
    if plat == "youtube" and yt:
        return None, "Це скрін YouTube, його цифри я беру сам. Кидай TikTok, Instagram або X."
    batch, out = f"s{int(time.time() * 1000)}", []
    for x in items:
        x["clip"] = x.get("clip") if x.get("clip") in ps else None
        out.append({"platform": plat, **{k: x.get(k) for k in ("clip", "title", "views", "likes", "avg_watch_s", "watched_full_pct")}})
    if r.get("followers") is not None:
        out.append({"platform": plat, "followers": r["followers"]})
    save(out, batch)
    text = [f"📸 {NAMES[plat]}, записав:"]
    for x in out:
        if "followers" in x:
            text.append(f"Підписників: {x['followers']}")
            continue
        extra = [f"{x['views']} переглядів" if x["views"] is not None else "", f"дивляться {x['avg_watch_s']:g} с" if x["avg_watch_s"] is not None else "",
                 f"до кінця {x['watched_full_pct']:g}%" if x["watched_full_pct"] is not None else ""]
        text.append(f"• {title(x, ps)}: " + ", ".join(e for e in extra if e))
    return batch, "\n".join(text)[:4000]


# ---------------- звіт ----------------
def title(r, ps):
    p = ps.get(r.get("clip") or "")
    return ((p["hook"] or p["name"]) if p else (r.get("title") or "без назви"))[:45]


def report() -> str:
    ps, table = posts(), {}
    all_rows = rows()
    for r in all_rows:
        if r.get("views") is None and r.get("avg_watch_s") is None and r.get("watched_full_pct") is None:
            continue
        table.setdefault((r.get("clip") or r.get("title") or "?", r["platform"]), []).append(r)
    if not table:
        return "Цифр ще немає. Кинь мені скрін профілю TikTok (сторінка, де видно перегляди під відео)."
    clips, day = {}, time.time() - 86400
    for (k, plat), rs in table.items():
        seen = [r for r in rs if r.get("views") is not None]
        c = clips.setdefault(k, {"title": title(rs[-1], ps), "clip": rs[-1].get("clip"), "p": {}, "sum": 0, "watch": None, "full": None})
        if seen:
            old = [r for r in seen if r["t"] <= day]
            c["p"][plat] = (seen[-1]["views"], seen[-1]["views"] - old[-1]["views"] if old else None)
            c["sum"] += seen[-1]["views"]
        for r in rs:
            c["watch"] = r.get("avg_watch_s") if r.get("avg_watch_s") is not None else c["watch"]
            c["full"] = r.get("watched_full_pct") if r.get("watched_full_pct") is not None else c["full"]
    out = ["📊 Перегляди (останній замір, у дужках приріст за добу)"]
    best = sorted(clips.values(), key=lambda c: -c["sum"])
    for c in best[:15]:
        line = " · ".join(f"{NAMES[k]} {v}" + (f" (+{g})" if g else "") for k, (v, g) in sorted(c["p"].items()))
        tail = [f"дивляться {c['watch']:g} с" if c["watch"] is not None else "", f"до кінця {c['full']:g}%" if c["full"] is not None else ""]
        out.append(f"\n{c['title']}\n   " + " · ".join(x for x in [line, *tail] if x))
    top = [v for c in clips.values() for v, _ in c["p"].values()]
    if top:
        out.append(f"\nНайближче до порогу 10 000: {max(top)}")
    kinds = {}
    for c in clips.values():
        p = ps.get(c["clip"] or "")
        if p and "tiktok" in c["p"]:
            n = p["cams"]
            kinds.setdefault({0: "без вебки", 1: "1 вебка"}.get(n, f"{n} вебки") if p.get("new") else "старий вигляд", []).append(c["p"]["tiktok"][0])
    if len(kinds) > 1:
        out.append("\nTikTok за форматом (посередині):")
        for k, v in sorted(kinds.items(), key=lambda x: -sorted(x[1])[len(x[1]) // 2]):
            out.append(f"   {k}: {sorted(v)[len(v) // 2]} ({len(v)} кліп.)")
        if min(len(v) for v in kinds.values()) < 4:
            out.append("   Кліпів ще мало, висновки робити рано.")
    last = {}
    for r in all_rows:
        last[r["platform"]] = r["t"]
    out.append("\nОновлено: " + ", ".join(f"{NAMES[k]} {datetime.fromtimestamp(t):%d.%m %H:%M}" for k, t in last.items()))
    return "\n".join(out)[:4000]
