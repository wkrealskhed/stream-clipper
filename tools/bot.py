"""
bot.py — Telegram-пульт. Розділи: Нові → Без напису → Готові → Опубліковані.
Кнопки відповідають одразу, а вшивання, обрізка й завантаження йдуть у фоні. Слухає лише твій чат.
"""
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timedelta

import tg

ROOT, READY, WORK = tg.ROOT, tg.READY, tg.WORK
REMIND, STATE, LOG = WORK / "tg_remind.json", WORK / "tg_state.json", WORK / "bot.log"
S = tg.SECTIONS
KEYS = {"keyboard": [[{"text": S["new"]}, {"text": S["hook"]}], [{"text": S["ready"]}, {"text": "📋 Меню"}],
                     [{"text": "📊 Статистика"}]],
        "resize_keyboard": True, "is_persistent": True}
HINT = {"new": "", "hook": "\n\n✏️ Просто напиши текст англійською, і я вшию його в цей кліп та покажу наступний.",
        "ready": "\n\n📤 Виклав на всі платформи? Натисни «Опублікував»."}
HELP = ("Розділи внизу екрана:\n"
        "📥 Нові: береш або викидаєш.\n"
        "✏️ Без напису: пишеш текст англійською, він вшивається у фоні, а я показую наступний кліп.\n"
        "🚀 Готові: зберігаєш відео, публікуєш, тиснеш «Опублікував».\n\n"
        "Напис: кожен рядок окремо, до 3. *Слово в зірочках* зелене, останній рядок жовтий.\n"
        "«clip13» або «13» одразу відкриває цей кліп.\n"
        "«обріж 5 20» лишає в показаному кліпі секунди з 5-ї по 20-ту.")
class Jobs(queue.PriorityQueue):
    """Твої дії (напис, обрізка) йдуть поперед завантажень і перевірок."""
    n = 0

    def put(self, job):
        Jobs.n += 1
        super().put(({"burn": 0, "trim": 0, "upload": 1, "relayout": 1, "hooks": 0, "punch": 0, "unpunch": 0, "duo": 0, "mix": 0, "stats": 0, "shot": 0, "yt": 0}.get(job[0], 2), Jobs.n, job))

    def get(self):
        return super().get()[2]


jobs = Jobs()
lock = threading.RLock()


def log(*a):
    line = f"{datetime.now():%m-%d %H:%M:%S} " + " ".join(str(x) for x in a)
    print(line)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def why(e):
    if isinstance(e, urllib.error.HTTPError):
        try:
            return json.loads(e.read().decode())["description"]
        except Exception:
            return f"HTTP {e.code}"
    return f"{type(e).__name__}: {e}"


def say(text, markup=None, reply_to=None):
    p = {"chat_id": tg.conf()["chat_id"], "text": text}
    if markup:
        p["reply_markup"] = json.dumps(markup)
    if reply_to:
        p["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
    return tg.api("sendMessage", p)["result"]["message_id"]


def load(f, default):
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def state(**kw):
    st = load(STATE, {})
    if kw:
        st.update(kw)
        STATE.write_text(json.dumps(st), encoding="utf-8")
    return st


def folder(src):
    for d in READY.iterdir():
        if d.is_dir() and src and tg.source(d) == src and not (d / ".dropped").exists():
            return d
    return None


# ---------------- розділи й картка кліпу ----------------
def camp():
    """Кампанія, кліпи якої зараз показуємо в боті."""
    return state().get("camp") or "example"


def mine(sec, which=None):
    import campaign
    c = which or camp()
    return [d for d in tg.clips(sec) if campaign.of(d) == c]


def camps():
    """Кампанії, для яких є хоч один кліп у роботі, плюс та, що зараз відкрита."""
    import campaign
    have = {campaign.of(d) for s in ("new", "hook", "ready") for d in tg.clips(s)}
    return sorted(have | {camp(), campaign.name()})


def menu():
    import campaign
    n = {k: len(mine(k)) for k in S}
    w = sum((d / ".wait").exists() for d in mine("ready"))
    tabs = [{"text": ("✅ " if c == camp() else "") + f"{campaign.short(c)} ({sum(len(mine(s, c)) for s in ('new', 'hook', 'ready'))})", "callback_data": f"c:{c}"} for c in camps()]
    say(f"🎯 {campaign.short(camp())}\n" + "\n".join(f"{S[k]}: {n[k]}" for k in S) + (f"\n⏳ Зараз вшивається: {w}" if w else ""),
        {"inline_keyboard": [tabs[i:i + 2] for i in range(0, len(tabs), 2)] + [[{"text": f"{S[k]} ({n[k]})", "callback_data": f"s:{k}"}] for k in S]
         + [[{"text": "♻️ Почати відбір з нуля", "callback_data": "reset?"}]]})


def posted():
    ds = sorted(mine("posted"), key=lambda d: (d / ".posted").read_text(encoding="utf-8"), reverse=True)
    rows = [f"{(d / '.posted').read_text(encoding='utf-8') or 'раніше'} · {d.name}"
            + (": " + " ".join((d / "hook.txt").read_text(encoding="utf-8").replace("*", "").split()) if (d / "hook.txt").exists() else "") for d in ds]
    say(("✅ Опубліковані\n" + "\n".join(rows))[:4000] if rows else "Ще нічого не опубліковано.")


def ai_hooks(d):
    import campaign
    return bool(campaign.load(campaign.of(d)).get("ai_hooks"))


def ideas(d):
    return load(d / "hooks.json", [])


def want_hooks(d):
    if ai_hooks(d) and not ideas(d):
        jobs.put(("hooks", tg.source(d), None))


def buttons(sec, many, d=None):
    drop = {"text": "🗑 Викинути", "callback_data": "drop"}
    rows = {"new": [[{"text": "✅ Беру", "callback_data": "keep"}, drop]],
            "hook": [[{"text": "Лишити без напису", "callback_data": "nohook"}, drop]],
            "ready": [[{"text": "📤 Опублікував", "callback_data": "post"}], [{"text": "✏️ Змінити напис", "callback_data": "rehook"}, drop]]}[sec]
    if d and sec == "ready" and tg.post_text(d):  # натиснув — текст уже в буфері телефона
        rows = [[{"text": "📋 Скопіювати опис", "copy_text": {"text": tg.post_text(d)[:256]}}]] + rows
    if d and sec == "hook" and ideas(d):
        rows = [[{"text": f"{i + 1}", "callback_data": f"h:{i}"} for i in range(len(ideas(d)))] + [{"text": "🔄 Інші", "callback_data": "h:new"}]] + rows
    import clipper
    found = list(load(d / "mates.json", {}).get("found", {})) if d else []
    import campaign
    if found and campaign.load(campaign.of(d)).get("teams"):
        on = (d / ".duo").read_text(encoding="utf-8").split() if (d / ".duo").exists() else []
        row = [{"text": ("✅ " if n in on else "➕ ") + n, "callback_data": f"m:{n}"} for n in found]
        rows = rows + [row[k:k + 2] for k in range(0, len(row), 2)]
    elif d and clipper.can_duo(d) and not (d / "mates.json").exists():
        rows = rows + [[{"text": "👥 Вебки тімейтів", "callback_data": "duo"}]]
    if d and (d / ".punched").exists() and (d / ".punched").read_text(encoding="utf-8").strip():
        rows = rows + [[{"text": "↩️ Повернути довшу версію", "callback_data": "unpunch"}]]
    elif d and sec != "posted":
        rows = rows + [[{"text": "✂️ Сильний початок", "callback_data": "punch"}]]
    if many:
        rows = rows + [[{"text": "◀️", "callback_data": "nav:-1"}, {"text": "▶️", "callback_data": "nav:1"}]]
    return {"inline_keyboard": rows}


def show(sec, pos=0):
    """Одна картка на весь чат: стару прибираємо, нову показуємо внизу."""
    with lock:
        if sec == "posted":
            return posted()
        old = state().get("card")
        ds = mine(sec)
        if old:
            tg.delete(old)
        if not ds:
            after = {"new": "hook", "hook": "ready"}.get(sec)
            mk = {"inline_keyboard": [[{"text": f"{S[after]} ({len(mine(after))})", "callback_data": f"s:{after}"}]]} if after else None
            state(card=say(f"{__import__('campaign').short(camp())} · {S[sec]}: порожньо 👌", mk), src="", sec=sec, pos=0, pending=False)
            return
        pos %= len(ds)
        d = ds[pos]
        tail = HINT[sec]
        if sec == "hook" and ideas(d):
            tail = "\n\n" + "\n".join(f"{i + 1}. {x['text'].replace('*', '').replace(chr(10), ' / ')}\n    {x['uk']}" for i, x in enumerate(ideas(d))) \
                + "\n\nВибери номер або напиши свій. Перевір, що це правда для цього кліпу."
        elif sec == "hook" and ai_hooks(d):
            tail += "\n💡 Варіанти готуються, з'являться самі."
            want_hooks(d)
        import campaign
        head = f"🎯 {campaign.short(camp())} · {S[sec]} · {pos + 1} з {len(ds)}\n"
        text = head + tg.caption(d)[:1000 - len(head) - len(tail)] + tail
        p = {"chat_id": tg.conf()["chat_id"], "reply_markup": json.dumps(buttons(sec, len(ds) > 1, d))}
        mid, f = None, d / ".tg_file"
        pending = False
        if (d / ".wait").exists():
            text += "\n\n⏳ Це відео ще обробляється. З'явиться тут саме."
        elif f.exists():
            try:
                mid = tg.api("sendDocument", {**p, "document": f.read_text(encoding="utf-8").strip(), "caption": text[:1024]})["result"]["message_id"]
            except urllib.error.HTTPError as e:
                log(d.name, "file_id не прийнято:", why(e))
                f.unlink(missing_ok=True)
        if mid is None:
            pending = True
            if not (d / ".wait").exists():
                text += "\n\n⏳ Відео завантажується. З'явиться тут саме."
                jobs.put(("upload", tg.source(d), None))
            mid = tg.api("sendMessage", {**p, "text": text})["result"]["message_id"]
        tg.remember(mid, tg.source(d))
        state(card=mid, src=tg.source(d), sec=sec, pos=pos, pending=pending)


def refresh(src):
    """Показаний зараз кліп змінився у фоні: оновлюємо картку."""
    with lock:
        st = state()
        d = folder(src)
        if d and st.get("pending") and st.get("src") == src and tg.section(d) == st.get("sec"):
            show(st["sec"], [tg.source(x) for x in mine(st["sec"])].index(src))


# ---------------- важка робота у фоні ----------------
def do_stats(kind, arg):
    import stats
    if kind == "yt":
        say("▶️ YouTube підключено: " + stats.set_youtube(arg))
        stats.youtube()
    elif kind == "stats":
        note = ""
        try:
            if not stats.youtube():
                note = "\n\n▶️ YouTube ще не підключено: надішли мені посилання на свій канал."
        except Exception as e:
            log("youtube:", why(e))
            note = "\n\n▶️ YouTube зараз не відповів, показую старі цифри."
        say(stats.report() + note + ("\n\n📸 Кинь скрін профілю TikTok, щоб оновити цифри." if arg == "daily" else ""))
    else:
        fid, cap = arg
        path = tg.api("getFile", {"file_id": fid})["result"]["file_path"]
        with urllib.request.urlopen(f"https://api.telegram.org/file/bot{tg.conf()['token']}/{path}", timeout=60) as r:
            data = r.read()
        batch, text = stats.screenshot(data, cap)
        say(text, {"inline_keyboard": [[{"text": "📊 Показати все", "callback_data": "st:show"}, {"text": "❌ Прочитав неправильно", "callback_data": f"st:{batch}"}]]} if batch else None)


def do_job(kind, src, arg):
    if kind in ("stats", "shot", "yt"):
        return do_stats(kind, arg)
    if kind == "test":
        import verify
        verify.selftest()
        return
    if kind == "find":  # стримери наживо: src = гра, arg = [мова, від глядачів, до глядачів] -> .work/find.json
        import live
        g = live.helix("GET", "games", {"name": src})[1].get("data") or []
        rows, cur = [], ""
        for _ in range(15):
            if not g:
                break
            p = {"game_id": g[0]["id"], "language": arg[0], "first": 100, **({"after": cur} if cur else {})}
            d = live.helix("GET", "streams", p)[1]
            rows += d.get("data", [])
            cur = (d.get("pagination") or {}).get("cursor", "")
            if not cur or not d.get("data") or d["data"][-1]["viewer_count"] < arg[1]:
                break
        out = []
        for x in [x for x in rows if arg[1] <= x["viewer_count"] <= arg[2]][:40]:
            i = x["user_id"]
            u = (live.helix("GET", "users", {"id": i})[1].get("data") or [{}])[0]
            v = live.helix("GET", "videos", {"user_id": i, "type": "archive", "first": 10})[1].get("data", [])
            f = live.helix("GET", "channels/followers", {"broadcaster_id": i})[1].get("total")
            out.append({"login": x["user_login"], "viewers": x["viewer_count"], "title": x["title"], "tags": x.get("tags"), "type": u.get("broadcaster_type"),
                        "about": u.get("description"), "followers": f, "vods": [[y["created_at"][:10], y["duration"], y["view_count"]] for y in v]})
        (WORK / "find.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        return
    if kind == "vods":  # записи каналу: .work/vods_<канал>.json
        import live
        u = live.helix("GET", "users", {"login": src})[1].get("data") or []
        out = {"user": u[0] if u else None, "channel": {}, "videos": [], "clips": []}
        if u:
            i = u[0]["id"]
            out["channel"] = (live.helix("GET", "channels", {"broadcaster_id": i})[1].get("data") or [{}])[0]
            out["videos"] = live.helix("GET", "videos", {"user_id": i, "first": 20})[1].get("data", [])
            out["clips"] = live.helix("GET", "clips", {"broadcaster_id": i, "first": 20})[1].get("data", [])
        (WORK / f"vods_{src}.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        return
    if kind == "workers":  # перевірка безкоштовних ШІ-помічників
        import workers
        if not arg:
            log("помічники", workers.status())
            return
        # проба на готовій розшифровці: arg = [файл у .work, профіль] → .work/votes.json
        r = subprocess.run([sys.executable, str(WORK.parent / "tools" / "dialog.py"), "vote", src, str(WORK / arg[0])],
                           env={**os.environ, "CLIP_CAMP": arg[1], "PYTHONIOENCODING": "utf-8"}, capture_output=True, text=True, encoding="utf-8", errors="ignore")
        log("голоси", src, r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()[-600:].replace("\n", " | "))
        return
    if kind == "listen":  # src = канал, arg = [запис, від, до (секунди), профіль]
        r = subprocess.run([sys.executable, str(WORK.parent / "tools" / "dialog.py"), "listen", src, arg[0], str(arg[1]), str(arg[2])],
                           env={**os.environ, "CLIP_CAMP": arg[3], "PYTHONIOENCODING": "utf-8"}, capture_output=True, text=True, encoding="utf-8", errors="ignore")
        log("розшифровано", src, arg, r.returncode, (r.stdout or "").strip()[-400:].replace("\n", " | "), (r.stderr or "")[-300:] if r.returncode else "")
        return
    if kind == "range":  # src = канал, arg = [запис, від, до, кампанія]
        r = subprocess.run([sys.executable, str(WORK.parent / "tools" / "clipper.py"), "range", f"https://www.twitch.tv/videos/{arg[0]}",
                            arg[1], arg[2], src], env={**os.environ, "CLIP_CAMP": arg[3]}, capture_output=True, text=True,
                           encoding="utf-8", errors="ignore")
        log("нарізано", src, arg, r.returncode, (r.stdout or "").strip()[-300:].replace("\n", " | "), (r.stderr or "")[-200:] if r.returncode else "")
        return
    d = folder(src)
    if not d:
        return
    if kind == "upload" and (d / ".tg_file").exists():
        return
    if kind == "check":
        import verify
        if not (d / "check.txt").exists():
            verify.run(d)
        return
    if kind == "hooks":
        import verify
        if arg is None and ideas(d):
            return
        verify.hooks(d, arg or ())
        with lock:
            if state().get("src") == src and state().get("sec") == "hook":
                state(pending=True)
                refresh(src)
        return
    if kind == "text":
        import verify
        import campaign
        bad = verify.check_text(arg, campaign.of(d))
        if bad:
            say(f"✏️ {d.name}, перевір напис: {bad}\nЯкщо треба, відкрий кліп у «Готових» і напиши новий текст.")
        return
    clean = WORK / "clean" / f"{src}.mp4"
    if kind != "upload" and not clean.exists():
        raise RuntimeError("немає чистої версії цього кліпу")
    if kind == "burn":
        import clipper
        srt = d / "subtitles.srt"
        clipper.burn(clean, srt if srt.exists() else None, d / "clip.mp4")
    elif kind == "trim":
        import review
        before = (d / "clip.mp4").stat().st_mtime
        review.trim(d, *arg, manual=True)
        if (d / "clip.mp4").stat().st_mtime == before:
            raise RuntimeError("секунди поза межами відео або шматок закороткий")
    elif kind == "duo":
        import clipper
        log("вебки", d.name, clipper.mates(d))
        data = load(d / "mates.json", {})
        found = list(data.get("found", {}))
        if arg:
            clipper.compose(d, arg)
        elif found:
            on = (d / ".duo").read_text(encoding="utf-8").split() if (d / ".duo").exists() else []
            clipper.compose(d, on or found[:1])
        say(f"👥 {d.name}\n" + "\n".join(("✅ " if x.split(":")[0] in found else "➖ ") + re.sub(r" \(.*", "", x) for x in data.get("log", []))
            + ("\nНа картці кнопки: вмикай і вимикай, кого показати (до трьох тімейтів, разом 4 вебки)." if len(found) > 1 else ""))
        if not found:
            return
    elif kind == "mix":
        import clipper
        clipper.compose(d, arg)
    elif kind == "punch":
        import punch
        r = punch.punch(d)
        log("сильний початок", d.name, r)
        if r is None:
            say(f"✂️ {d.name}: кліп і так починається з головного, різати нічого.")
            return
    elif kind == "unpunch":
        import punch
        punch.undo(d)
    elif kind == "relayout":
        import clipper
        if not clipper.needs_relayout(d) or tg.section(d) == "posted":
            return
        try:
            clipper.relayout(d)
        except (Exception, SystemExit):
            (d / ".relayout_failed").touch()
            raise
    if not folder(src):
        return
    (d / ".tg_file").unlink(missing_ok=True)
    tg.upload(d)
    if kind == "relayout" and state().get("src") == src:
        with lock:
            state(pending=True)
            refresh(src)


def worker():
    while True:
        kind, src, arg = jobs.get()
        log("роблю", kind, src)
        err = None
        for attempt in (1, 2):
            try:
                do_job(kind, src, arg)
                err = None
                break
            except (Exception, SystemExit) as e:
                err = why(e)
                log("помилка", kind, src, err)
                if kind not in ("burn", "upload"):
                    break
                time.sleep(3)
        try:
            d = folder(src) if kind in ("burn", "trim", "upload", "duo", "mix", "punch", "unpunch") else None
            if d:
                (d / ".wait").unlink(missing_ok=True)
                if err:
                    if kind == "burn" and (d / "hook.txt").exists():
                        os.replace(d / "hook.txt", d / "hook_failed.txt")
                    say(f"⚠️ {d.name}: не вийшло ({err[:200]})")
                else:
                    refresh(src)
            elif err and kind in ("stats", "shot", "yt"):
                say(f"⚠️ Не вийшло ({err[:200]})")
        except Exception as e:
            log("після роботи:", why(e))
        jobs.task_done()


def enqueue(kind, d, arg=None):
    (d / ".wait").touch()
    jobs.put((kind, tg.source(d), arg))


def reset():
    """Відбір з нуля: викинуті повертаються, взяті знову стають новими. Опубліковані й написи не чіпаємо."""
    n = 0
    for d in list((ROOT / "rejected").iterdir()) if (ROOT / "rejected").exists() else []:
        if not (d.is_dir() and (d / ".dropped").exists() and (d / "clip.mp4").exists()) or folder(tg.source(d)) \
                or __import__("campaign").of(d) != camp():
            continue
        old = re.match(r"clip(\d+)", d.name)  # повертаємо під своїм номером, якщо він вільний
        k = int(old[1]) if old else 1
        while (READY / f"clip{k}").exists() or any(READY.glob(f"clip{k} *")):
            k += 1
        (d / ".dropped").unlink(missing_ok=True)
        os.rename(d, READY / f"clip{k}")
        n += 1
    for sec in ("hook", "ready", "new"):
        for d in mine(sec):
            for f in (".taken", ".nohook", "note.txt"):
                (d / f).unlink(missing_ok=True)
    log("відбір з нуля, повернуто:", n)
    recheck()
    return n


def sweep():
    """Викинуті папки їдуть у rejected; якщо файл ще зайнятий, пробуємо пізніше."""
    for d in list(READY.iterdir()):
        if (d / ".dropped").exists():
            dst = ROOT / "rejected" / f"{d.name}_{tg.source(d)}"
            dst.parent.mkdir(exist_ok=True)
            if dst.exists():
                dst = dst.with_name(f"{dst.name}_{int(time.time())}")
            try:
                os.rename(d, dst)
                log("викинуто", d.name)
            except OSError as e:
                if not getattr(sweep, "told", False):
                    log("папка зайнята, спробую пізніше:", d.name, e)
                    sweep.told = True


# ---------------- повідомлення й кнопки ----------------
def clean_hook(text):
    """Лишає те, що вміє намалювати шрифт. Повертає (текст, чи прибрали емодзі)."""
    text = re.sub(r"\s+/\s+", "\n", text)  # « / » у варіантах означає новий рядок
    ok = "".join(c for c in text if c not in "{}\\" and unicodedata.category(c) not in ("So", "Cs", "Cf", "Mn", "Sk", "Co", "Cn"))
    lines = [x for x in (" ".join(x.split()) for x in ok.splitlines()) if x][:3]
    return "\n".join(lines), any(unicodedata.category(c) == "So" for c in text)


def find_clip(n, mid):
    """«clip13» або «13»: одразу показуємо цей кліп, у якій би кампанії й розділі він не був."""
    import campaign
    name = f"clip{n}"
    d = next((x for x in READY.iterdir() if x.is_dir() and x.name.split(" ")[0] == name and tg.section(x)), None)
    if not d:
        gone = any(x.is_dir() and x.name.startswith(name + "_") for x in (ROOT / "rejected").iterdir()) if (ROOT / "rejected").exists() else False
        return say(f"{name}: " + ("викинутий." if gone else "такого кліпу немає."), None, mid)
    sec = tg.section(d)
    if sec == "posted":
        when = (d / ".posted").read_text(encoding="utf-8").strip()
        return say(f"{name}: уже опублікований" + (f" ({when})." if when else "."), None, mid)
    tg.delete(mid)
    if campaign.of(d) != camp():
        state(camp=campaign.of(d))
    show(sec, [x.name for x in mine(sec)].index(d.name))


def on_text(m):
    text, mid = (m.get("text") or "").strip(), m["message_id"]
    pic = (m.get("photo") or [None])[-1] or (m.get("document") if (m.get("document") or {}).get("mime_type", "").startswith("image/") else None)
    if pic:
        jobs.put(("shot", "", (pic["file_id"], (m.get("caption") or "")[:200])))
        return say("📸 Читаю цифри…", None, mid)
    if not text:
        return
    for k, name in S.items():
        if text == name:
            tg.delete(mid)
            return show(k)
    if text in ("📊 Статистика", "/stats"):
        tg.delete(mid)
        return jobs.put(("stats", "", None))
    if re.match(r"(https?://)?(www\.|m\.)?youtube\.com/", text):
        jobs.put(("yt", "", text))
        return say("Підключаю YouTube…", None, mid)
    if text in ("📋 Меню", "/menu", "/list"):
        tg.delete(mid)
        return menu()
    num = re.fullmatch(r"(clip|кліп|клип)?\s*#?(\d{1,4})", text, re.I)
    if num:
        cur = folder(state().get("src"))
        if not num[1] and int(num[2]) <= 4 and cur and tg.section(cur) == "hook" and ideas(cur):
            return say(f"Щоб вибрати напис, натисни кнопку {num[2]} під кліпом. Щоб відкрити кліп, напиши clip{num[2]}.", None, mid)
        return find_clip(int(num[2]), mid)
    if text.startswith("/"):
        say(HELP, KEYS)
        return menu()
    rep, st = m.get("reply_to_message"), state()
    src = tg.source_of(rep["message_id"]) if rep else st.get("src")
    d = folder(src)
    if not d:
        return say("Спершу відкрий кліп кнопкою внизу, а потім пиши текст.", KEYS, mid)
    cut = re.fullmatch(r"(?:обріж|обрізати|cut|trim)\s+(\d+(?:[.,]\d+)?)\s*[-– ]\s*(\d+(?:[.,]\d+)?)", text, re.I)
    import campaign
    if not cut and re.search(r"[а-яіїєґё]", text, re.I) and not campaign.load(campaign.of(d)).get("client"):
        return say("Напис має бути англійською. Обрізка: «обріж 5 20».", None, mid)
    if tg.section(d) == "posted":
        return say("Цей кліп уже опублікований, його не змінюю.", None, mid)
    if (d / ".wait").exists():
        return say("Цей кліп ще обробляється, спробуй за хвилину.", None, mid)
    if cut:
        a, b = (float(x.replace(",", ".")) for x in cut.groups())
        if b - a < 3:
            return say("Занадто коротко: треба хоча б 3 секунди.", None, mid)
        enqueue("trim", d, (a, b))
        return show(st["sec"], st["pos"]) if st.get("src") == src else None
    hook, emoji = clean_hook(text)
    if not hook:
        return say("Тут немає тексту, який я можу вшити.", None, mid)
    (d / "hook.txt").write_text(hook + "\n", encoding="utf-8")
    (d / ".nohook").unlink(missing_ok=True)
    (d / ".taken").touch()
    enqueue("burn", d)
    jobs.put(("text", src, hook))
    if emoji:
        say("Емодзі прибрав: шрифт їх не малює, додай їх в опис.")
    if st.get("src") == src:
        show(st["sec"], st["pos"])


def remind_file(rows):
    REMIND.write_text(json.dumps(rows), encoding="utf-8")


def on_button(q):
    mid, data = q["message"]["message_id"], q["data"]

    def answer(t=""):  # відповідаємо першим ділом, щоб кнопка не «крутилась»
        try:
            tg.api("answerCallbackQuery", {"callback_query_id": q["id"], "text": t})
        except Exception as e:
            log("answer:", why(e))
    if data.startswith("c:"):
        answer()
        tg.delete(mid)
        state(camp=data[2:], src="", pos=0)
        return menu()
    if data.startswith("s:"):
        answer()
        sec, _, c = data[2:].partition(":")
        if c:
            state(camp=c)
        if mid != state().get("card"):
            tg.delete(mid)
        return show(sec)
    if data == "reset?":
        answer()
        return say("Повернути всі викинуті кліпи й відібрати наново? Взяті знову стануть новими, написи й опубліковані не зміняться.",
                   {"inline_keyboard": [[{"text": "Так, з нуля", "callback_data": "reset!"}, {"text": "Ні", "callback_data": "close"}]]})
    if data in ("reset!", "close"):
        answer()
        tg.delete(mid)
        if data == "reset!":
            say(f"♻️ Повернув викинутих: {reset()}. Перевіряю їх у фоні.")
            show("new")
        return
    if data.startswith("st:"):
        answer()
        if data == "st:show":
            return jobs.put(("stats", "", None))
        import stats
        with stats.LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"undo": data[3:]}) + "\n")
        return say("Прибрав цей замір. Спробуй скрін чіткіший або весь екран профілю.", None, mid)
    if data.startswith("done:"):
        answer("Супер, нагадування знято")
        remind_file([r for r in load(REMIND, []) if r["id"] != data[5:]])
        return tg.delete(mid)
    if data.startswith("undo:"):
        answer("Повернув у «Готові»")
        d = folder(tg.source_of(mid))
        if d:
            (d / ".posted").unlink(missing_ok=True)
        remind_file([r for r in load(REMIND, []) if r["id"] != data[5:]])
        tg.delete(mid)
        return show("ready")
    st = state()
    if data.startswith("nav:"):
        answer()
        return show(st.get("sec", "new"), st.get("pos", 0) + int(data[4:]))
    d = folder(tg.source_of(mid))
    if not d:
        answer("Цього кліпу вже немає")
        return tg.delete(mid)
    if tg.section(d) == "posted" or (mid != st.get("card") and data == "keep" and (d / ".taken").exists()):
        answer("Уже зроблено")
        return tg.delete(mid)
    if data.startswith("h:"):
        if (d / ".wait").exists():
            return answer("Кліп ще обробляється")
        opts = ideas(d)
        if data == "h:new":
            answer("Думаю над іншими, до хвилини")
            return jobs.put(("hooks", tg.source(d), [x["text"] for x in opts]))
        n = int(data[2:])
        if n >= len(opts):
            return answer("Варіанти оновились, відкрий кліп ще раз")
        answer("Вшиваю")
        (d / "hook.txt").write_text(clean_hook(opts[n]["text"])[0] + "\n", encoding="utf-8")
        (d / ".taken").touch()
        enqueue("burn", d)
        jobs.put(("text", tg.source(d), opts[n]["text"]))  # варіанти теж перевіряємо на правила кампанії
        return show(st["sec"], st["pos"]) if mid == st.get("card") else tg.delete(mid)
    if data == "rehook":
        answer()
        if ai_hooks(d):  # назад у «Без напису»: там варіанти й поле для свого
            if (d / "hook.txt").exists():
                os.replace(d / "hook.txt", d / "hook_old.txt")
            (d / ".nohook").unlink(missing_ok=True)
            src = tg.source(d)
            return show("hook", [tg.source(x) for x in mine("hook")].index(src))
        return say("✏️ Напиши новий текст англійською, і я перевшию.")
    if data.startswith("m:"):
        if (d / ".wait").exists():
            return answer("Ще обробляється")
        on = (d / ".duo").read_text(encoding="utf-8").split() if (d / ".duo").exists() else []
        n = data[2:]
        on = [x for x in on if x != n] if n in on else (on + [n])[-3:]
        answer("Складаю: " + (", ".join(on) or "одна вебка"))
        enqueue("mix", d, on)
    elif data in ("duo", "punch", "unpunch"):
        if (d / ".wait").exists():
            return answer("Ще обробляється")
        answer("Роблю, до 5 хвилин" if data == "duo" else "Роблю, до 2 хвилин")
        enqueue(data, d)
    elif data == "keep":
        answer("Взято")
        (d / ".taken").touch()
        want_hooks(d)
    elif data == "nohook":
        answer("Лишаю без напису")
        (d / ".nohook").touch()
    elif data == "drop":
        answer("Викинуто")
        (d / ".dropped").touch()
        sweep()
    elif data == "post":
        answer("Записав")
        (d / ".taken").touch()
        (d / ".in_day").touch()
        (d / ".posted").write_text(f"{datetime.now():%Y-%m-%d %H:%M}", encoding="utf-8")
        rid = str(int(time.time()))
        remind_file(load(REMIND, []) + [{"id": rid, "at": time.time() + 1200, "name": d.name}])
        note = say(f"📤 {d.name}: подай усі посилання в {__import__('campaign').short(__import__('campaign').of(d))} до {datetime.now() + timedelta(minutes=30):%H:%M}.",
            {"inline_keyboard": [[{"text": "✅ Подав усі", "callback_data": f"done:{rid}"},
                                  {"text": "↩️ Помилково", "callback_data": f"undo:{rid}"}]]})
        tg.remember(note, tg.source(d))
    if mid == st.get("card"):
        show(st["sec"], st["pos"])
    else:
        tg.delete(mid)


def check_reminders():
    rows = load(REMIND, [])
    keep = [r for r in rows if time.time() < r["at"]]
    if len(keep) != len(rows):
        remind_file(keep)
        for r in rows:
            if r not in keep:
                say(f"⏰ {r['name']}: лишилось 10 хвилин, щоб подати посилання в Content Rewards!")


def handle(u):
    chat = tg.conf()["chat_id"]
    q, m = u.get("callback_query"), u.get("message")
    if ((q.get("message") if q else m) or {}).get("chat", {}).get("id") != chat:
        return  # чужі чати ігноруємо
    log("кнопка" if q else "текст", q["data"] if q else "")
    try:
        with lock:
            on_button(q) if q else on_text(m)
    except (Exception, SystemExit) as e:
        log("помилка:", why(e))
        say("⚠️ Не вийшло, спробуй ще раз. Подробиці в bot.log.")


def versions():
    return [(tg.TOOLS / f).stat().st_mtime for f in ("bot.py", "tg.py", "clipper.py", "review.py", "verify.py", "stats.py")]


def recheck():
    import clipper
    for sec in ("hook", "ready", "new"):
        for d in tg.clips(sec):
            if clipper.needs_relayout(d):
                jobs.put(("relayout", tg.source(d), None))
    """Неперевірені кліпи (ліміт Gemini, збій) — раз на пів години ще одна спроба."""
    for sec in ("ready", "hook", "new"):
        for d in tg.clips(sec):
            if not (d / "check.txt").exists():
                jobs.put(("check", tg.source(d), None))
    t = WORK / "verify_test.json"  # самоперевірка: повторюємо, поки не пройде без збоїв
    if not t.exists() or '"ERR"' in t.read_text(encoding="utf-8"):
        jobs.put(("test", "", None))


def clipper_ready(d):
    import clipper
    return clipper.can_duo(d)


def orders():
    """Команди від Claude з файлу .work/do_now.json: [[дія, .source кліпу, аргумент], ...]."""
    f = WORK / "do_now.json"
    if not f.exists():
        return
    todo = load(f, [])
    os.replace(f, WORK / "do_done.json")
    for kind, src, arg in todo:
        d = folder(src)
        log("від Claude:", kind, src, arg or "")
        if kind == "say":
            say(arg)
        elif kind in ("range", "vods", "find", "listen", "workers"):
            jobs.put((kind, src, arg))
        elif not d or tg.section(d) == "posted":
            continue
        elif kind == "take":
            (d / ".taken").touch()
        elif kind == "drop":
            (d / ".dropped").touch()
        elif kind == "hook":
            (d / "hook.txt").write_text(clean_hook(arg)[0] + "\n", encoding="utf-8")
            (d / ".taken").touch()
            (d / "note.txt").unlink(missing_ok=True)
            enqueue("burn", d)
            jobs.put(("text", src, arg))
        elif kind == "unhook":
            if (d / "hook.txt").exists():
                os.replace(d / "hook.txt", d / "hook_old.txt")
        elif kind == "note":
            (d / "note.txt").write_text(arg, encoding="utf-8")
        elif kind == "post":  # опис під відео
            (d / "post.txt").write_text(arg.strip()[:256], encoding="utf-8")
        elif kind == "hooks":
            (d / "hooks.json").unlink(missing_ok=True)
            jobs.put(("hooks", src, None))
        elif kind in ("duo", "mix", "punch", "unpunch", "burn", "trim"):
            enqueue(kind, d, arg)
    sweep()


def start():
    """Після запуску: доробити незавершене, підготувати кліпи й прибрати старі повідомлення."""
    for d in tg.clips("ready") + tg.clips("hook") + tg.clips("new"):
        if (d / ".wait").exists():
            jobs.put(("burn", tg.source(d), None))
        elif not (d / ".tg_file").exists():
            jobs.put(("upload", tg.source(d), None))
    recheck()
    if not state().get("v3"):
        state(v3=True)
        say("📊 Нова кнопка «Статистика». Кидай сюди скріни профілю TikTok, Instagram чи X, а посилання на YouTube-канал надішли один раз.", KEYS)
    ask_hooks = WORK / "hooks_now"
    if ask_hooks.exists():
        for x in ask_hooks.read_text(encoding="utf-8").split():
            jobs.put(("hooks", x, None))
        os.remove(ask_hooks)
    ask_punch = WORK / "punch_now"
    if ask_punch.exists():  # разово: пройти вже готові кліпи без напису
        import review
        for d in tg.clips("hook") + tg.clips("new"):
            if not (d / ".punched").exists() and review.duration(d / "clip.mp4") > 16:
                enqueue("punch", d)
        os.remove(ask_punch)
    ask_duo = WORK / "duo_now"
    if ask_duo.exists():
        for s in ask_duo.read_text(encoding="utf-8").split():
            if folder(s) and clipper_ready(folder(s)):
                enqueue("duo", folder(s))
        os.remove(ask_duo)
    if not state().get("v2"):
        for line in (tg.MAP.read_text(encoding="utf-8").splitlines() if tg.MAP.exists() else []):
            tg.delete(json.loads(line)[0])
        say("Оновився. " + HELP, KEYS)
        menu()
        state(v2=True)
    if (WORK / "reset_now").exists():
        os.remove(WORK / "reset_now")
        say(f"♻️ Відбір з нуля: повернув викинутих {reset()}. Перевіряю й переробляю на 50/50 у фоні, картки оновляться самі.")
        show("new")
    threading.Thread(target=worker, daemon=True).start()


def main():
    port = socket.socket()
    try:
        port.bind(("127.0.0.1", 47613))  # лише один бот одночасно
    except OSError:
        return
    if not tg.conf().get("chat_id"):
        print("Telegram не налаштований: python tg.py setup")
        time.sleep(10)
        return
    if os.name == "nt":  # клік мишкою у вікні ставить програму на паузу — вимикаємо це
        import ctypes
        k = ctypes.windll.kernel32
        k.GetStdHandle.restype = ctypes.c_void_p
        k.SetConsoleMode(ctypes.c_void_p(k.GetStdHandle(-10)), 0x0080)
    off, ver, ready, last = 0, versions(), False, time.time()
    print("Бот-пульт працює. Це вікно можна згорнути, але не закривати.")
    while True:
        try:
            if not ready:
                start()
                ready = True
            for u in tg.api("getUpdates", {"timeout": 25, "offset": off,
                                           "allowed_updates": '["message","callback_query"]'}, timeout=40)["result"]:
                off = u["update_id"] + 1
                handle(u)
            check_reminders()
            orders()
            sweep()
            if time.time() - last > 1800:
                last = time.time()
                if not jobs.unfinished_tasks:
                    recheck()
            today = f"{datetime.now():%Y-%m-%d}"
            if datetime.now().hour >= 20 and state().get("stats_day") != today and tg.clips("posted"):
                state(stats_day=today)
                jobs.put(("stats", "", "daily"))
            if state().get("clean_day") != today and not jobs.unfinished_tasks:  # раз на день: непотрібні робочі файли
                state(clean_day=today)
                import cleanup
                gb = cleanup.main() / 1e9
                log("прибирання: звільнено", round(gb, 1), "ГБ")
                if gb >= 1:
                    say(f"🧹 Прибрав старі робочі файли: звільнено {gb:.1f} ГБ.")
            if versions() != ver and not jobs.unfinished_tasks:  # скрипти оновились: перезапускаємось самі
                if off:
                    tg.api("getUpdates", {"timeout": 0, "offset": off})
                port.close()
                log("оновлення, перезапуск")
                subprocess.run([sys.executable, str(tg.TOOLS / "bot.py")])
                return
        except KeyboardInterrupt:
            return
        except Exception as e:
            log("зв'язок:", type(e).__name__)  # без тексту: в URL може бути токен
            time.sleep(5)


if __name__ == "__main__":
    main()
