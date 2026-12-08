"""Postování TOGI reelů z GitHubu — Mac nemusí být zapnutý.

Klipy vyrábí ClipForge na Macu (YouTube stahování z cloudu blokuje) a
nahraje je sem: video jako asset releasu `klipy`, popis do queue.json,
pravidla do rules.json. Tenhle skript v GitHub Actions:

  1. počká na čas z plánu (rules.json: 15:00 / 18:30 / 22:00 Praha),
  2. vezme nejlépe hodnocený klip, který ještě nevyšel,
  3. vystaví video přes KLAPKU (/media) — jen tak Instagram připojí hudbu
     z knihovny (u nahrání souboru ji tiše zahodí, ověřeno 10. 11. 2026),
  4. zveřejní Reel s hudbou, zapíše ho do posted.json (hned commit),
  5. propíše stav do KLAPKY (Airtable): klip „venku“ + nový plán.

Proč čeká uvnitř běhu: GitHub pouští naplánované běhy jen jednou za
několik hodin, ať je cron jakýkoli. Běh proto čeká na okna sám a když
další okno připadne až za jeho konec, spustí další běh (viz workflow).
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent
GRAPH = "https://graph.facebook.com/v26.0"
AIRTABLE = "https://api.airtable.com/v0"
UA = {"User-Agent": "ClipForge/1.0 (KLAPKA autoclipping)"}

# Airtable — tabulky a pole KLAPKY (base autoclippingu)
T_CLIPS, T_SETTINGS = "tbltIcs134lco0QB7", "tblcYY4LXKPFEHeoc"
F = {"stage": "fld3C6ZuxKzd4LFeE", "url": "fld5zhNU1qjBAG7y2", "published": "fldYnFT2LkXXEyPdH",
     "platform": "fldhSpE5DN1LH9zvq", "account": "fldFR4CaswZUbLKcs"}
F_SET_KEY, F_SET_VAL, F_SET_AT = "fld0Qr7YclciePaxM", "fldPb8fy7pqsdBBs1", "fldzGa2AZJHyyakW8"
T_ACCOUNTS = "tbl13UIOw9q07Od7H"
F_METRIC = {"views": "fldHkXs7nmukhKe81", "likes": "fldFgDCEXB3HuAJF9",
            "comments": "fldf4Sj8xKm8scHkc", "shares": "fldxdJ9PM6uLhZacj"}
F_FOLLOWERS = "fldDCRPWlLqsKgFP6"
F_CATEGORY = "fldMamMhz9aN8PFev"
METRICS_EVERY_H = 6      # měření na Instagramu (zdarma) → posted.json a plan.json na GitHubu
# Airtable free = 1 000 volání/měsíc na celý workspace (leady, Naturizz, kampaně, KLAPKA).
# V listopadu ho poster spálil sám (~37 volání denně) a 18. 11. došel → 13 dní bez postů.
# Proto: plán jde do repa (plan.json, KLAPKA ho čte z GitHubu), do Airtable jen málo a zřídka.
METRICS_DB_EVERY_H = 24  # čísla reelů do řádků Klipy v KLAPCE jednou denně
SONGS_EVERY_S = 6 * 3600  # úpravy Galerie písniček z KLAPKY: přečíst nejvýš jednou za 6 h

# ── Validace (KLAPKA → Autoclipping → Validace) ──────────────
# Simon 2. 12.: „postuj normálně dalších 10 vybraných videí a pro zbytek…
# sekci validate… vpravo přijmout, vlevo odmítnout“. Když je v rules.json
# `validace.on`, smí ven jen klip, který Simon přijal (nebo je v seznamu
# `predschvaleno`). Odmítnutý nevyjde nikdy. Rozhodnutí leží v Nastavení
# KLAPKY pod klíčem `validace.klic`; poster je čte stejným voláním Airtable
# jako Galerii písniček, nejvýš jednou na každý čas postu (≤ 3 volání denně),
# a kopii drží ve validace.json (vidí ji tým agentů na Macu a slouží jako
# záloha, když Airtable neodpoví).
VAL: dict = {}               # {"d": {clip_id: {"d": "ok"|"ne", "at": …, "by": …}}, "at": …}


def log(msg: str) -> None:
    print(f"[{dt.datetime.now(dt.timezone.utc):%H:%M:%S}] {msg}", flush=True)


def load(name: str, default):
    p = ROOT / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def save(name: str, data) -> None:
    (ROOT / name).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def parse(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def git_commit(msg: str) -> None:
    """Každý post hned do repozitáře — souběžný běh ho pak uvidí."""
    if os.environ.get("POSTER_GIT_COMMIT") != "1":
        return
    run = lambda *a: subprocess.run(["git", *a], cwd=ROOT, check=False, capture_output=True, text=True)
    run("add", *[f for f in ("posted.json", "state.json", "plan.json", "validace.json") if (ROOT / f).exists()])
    if run("diff", "--cached", "--quiet").returncode == 0:
        return
    run("commit", "-m", msg)
    run("pull", "--rebase", "--autostash", "origin", os.environ.get("GITHUB_REF_NAME", "main"))
    r = run("push", "origin", f"HEAD:{os.environ.get('GITHUB_REF_NAME', 'main')}")
    log("commit " + ("✓" if r.returncode == 0 else f"selhal: {r.stderr[:160]}"))


def git_pull() -> None:
    """--autostash: po HOLD je state.json změněný a neuložený — bez toho git pull
    tiše selhal a běh nikdy nenačetl nová pravidla (13. 11. večer čekal 3 h
    se starým nastavením hudby, i když oprava už byla na GitHubu)."""
    if os.environ.get("POSTER_GIT_COMMIT") == "1":
        r = subprocess.run(["git", "pull", "--rebase", "--autostash", "origin",
                            os.environ.get("GITHUB_REF_NAME", "main")],
                           cwd=ROOT, check=False, capture_output=True, text=True)
        if r.returncode != 0:
            log(f"git pull selhal: {(r.stderr or r.stdout)[:160]}")


# ── pravidla a výběr ─────────────────────────────────────────
class Rules:
    def __init__(self, d: dict):
        self.on = bool(d.get("on"))
        self.tz = ZoneInfo(d.get("tz", "Europe/Prague"))
        self.slots = list(d.get("slots") or [])
        self.min_gap = int(d.get("min_gap_minutes", 120))
        self.min_score = int(d.get("min_ai_score", 55))
        self.music = d.get("music") or {}
        self.account = d.get("account", "")
        self.account_rec = d.get("account_rec", "")
        self.attribution = d.get("attribution", "")
        self.banned = {str(b).lower().lstrip("#") for b in d.get("banned_tags") or []}
        self.plan_rec = d.get("plan_rec", "")      # řádek plánu v Nastavení (založil ho Mac)
        val = d.get("validace") or {}
        self.val_on = bool(val.get("on"))
        self.val_key = str(val.get("klic") or "clipforge.validace.togi")
        self.preapproved = set(val.get("predschvaleno") or [])

    def slots_on(self, day: dt.date) -> list[dt.datetime]:
        out = []
        for hhmm in self.slots:
            h, m = (int(x) for x in hhmm.split(":"))
            out.append(dt.datetime.combine(day, dt.time(h, m), tzinfo=self.tz))
        return sorted(out)


def verdict(clip_id: str, rules: Rules) -> str:
    """Simonovo rozhodnutí ve Validaci: "ok", "ne", nebo "" (ještě neviděl)."""
    d = ((VAL.get("d") or {}).get(clip_id) or {}).get("d", "")
    if d in ("ok", "ne"):
        return d
    return "ok" if clip_id in rules.preapproved else ""


def candidates(queue: list[dict], posted: list[dict], rules: Rules) -> list[dict]:
    """Všechno, co by šlo ven, kdyby nebylo Validace (nejlepší první)."""
    done = {p["id"] for p in posted}
    # Přestřih už zveřejněného momentu má nové ID, ale stejný nadpis — ven podruhé nesmí.
    titles = {(p.get("title") or "").strip().lower() for p in posted} - {""}
    # `simon`: klip, který AI nepustila nebo ještě nehodnotila — hranice skóre pro něj
    # neplatí, rozhoduje Simon ve Validaci (Simon 8. 12.: „všechny zbylé klipy“).
    items = [c for c in queue if c["id"] not in done
             and (int(c.get("score") or 0) >= rules.min_score or c.get("simon"))
             and c.get("ok", True) and (c.get("header") or "").strip().lower() not in titles]
    # schválené AI první, klipy jen pro Simona za nimi (stejné pořadí ukazuje KLAPKA)
    return sorted(items, key=lambda c: (not c.get("simon"), int(c.get("score") or 0), c.get("created", "")),
                  reverse=True)


def pool(queue: list[dict], posted: list[dict], rules: Rules) -> list[dict]:
    """Co smí ven: odmítnuté nikdy, a když je Validace zapnutá, jen přijaté.
    Klip jen pro Simona (`simon`) jen po jeho ✓, i s vypnutou Validací."""
    out = []
    for c in candidates(queue, posted, rules):
        v = verdict(c["id"], rules)
        if v == "ne" or ((rules.val_on or c.get("simon")) and v != "ok"):
            continue
        out.append(c)
    return out


def waiting(queue: list[dict], posted: list[dict], rules: Rules) -> list[dict]:
    """Klipy, které čekají, až je Simon ve Validaci přijme nebo odmítne."""
    return [c for c in candidates(queue, posted, rules)
            if (rules.val_on or c.get("simon")) and not verdict(c["id"], rules)]


def last_post_time(posted: list[dict], ig_last: dt.datetime | None) -> dt.datetime | None:
    times = [parse(p["at"]) for p in posted] + ([ig_last] if ig_last else [])
    return max(times) if times else None


def due(rules: Rules, posted: list[dict], ig_last: dt.datetime | None, now: dt.datetime) -> str:
    """Prázdný řetězec = teď se smí postovat, jinak důvod."""
    if not rules.on:
        return "vypnuto"
    local = now.astimezone(rules.tz)
    today = [p for p in posted if parse(p["at"]).astimezone(rules.tz).date() == local.date()]
    slots = rules.slots_on(local.date())
    if len(today) >= len([s for s in slots if s <= local]):
        return "žádný čas teď nenastal"
    last = last_post_time(posted, ig_last)
    if last and (now - last).total_seconds() < rules.min_gap * 60:
        return f"rozestup: od posledního postu {int((now - last).total_seconds() // 60)} min"
    return ""


def next_slot(rules: Rules, posted: list[dict], now: dt.datetime) -> dt.datetime | None:
    """Nejbližší dnešní čas, na který ještě nic nevyšlo."""
    local = now.astimezone(rules.tz)
    today = [p for p in posted if parse(p["at"]).astimezone(rules.tz).date() == local.date()]
    future = [s for s in rules.slots_on(local.date())[len(today):] if s > local]
    return future[0] if future else None


BLOCK = ("phonk", "orchestra", "philharmonic", "sibelius", "etude", "suicid", "lullaby", "meditation",
         "sleep", "christmas", "xmas", "santa", "noel", "jingle", "snow", "winter", "lullaby", "holiday",
         "navidad", "weihnacht", "vánoc", "december", "silent night")
_SONG_CACHE: dict = {}


def _norm(s: str | None) -> str:
    return " ".join("".join(ch if ch.isalnum() else " " for ch in (s or "").lower()).split())


def niche_list(rules: Rules) -> list[dict]:
    """Schválené niche písničky z configu: „Název — Interpret“ nebo {title, artist, audio_id}."""
    out = []
    for t in rules.music.get("tracks") or []:
        if isinstance(t, dict):
            w = {"title": str(t.get("title") or ""), "artist": str(t.get("artist") or ""),
                 "audio_id": str(t.get("audio_id") or "")}
        else:
            title, _, artist = str(t).replace(" – ", " — ").partition(" — ")
            w = {"title": title.strip(), "artist": artist.strip(), "audio_id": ""}
        if w["title"] or w["audio_id"]:
            out.append(w)
    return out


def fits(a: dict, w: dict) -> bool:
    """Skladba z katalogu IG = schválená písnička (ID, nebo název + interpret)."""
    if w["audio_id"] and str(a.get("audio_id")) == w["audio_id"]:
        return True
    if not w["title"] or not _norm(a.get("title")).startswith(_norm(w["title"])):
        return False
    return not w["artist"] or _norm(w["artist"]) in _norm(a.get("display_artist"))


def song_pool(ig: "IG", rules: Rules) -> list[dict]:
    """Katalog se drží hodinu (poster se budí každých 20 min); změna seznamu v rules.json platí hned."""
    key = json.dumps(rules.music, sort_keys=True, ensure_ascii=False)
    hit = _SONG_CACHE.get(key)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    pool = _song_pool(ig, rules)
    _SONG_CACHE.clear()
    _SONG_CACHE[key] = (time.time(), pool)
    return pool


def named_twin(ig: "IG", rules: Rules, aid: str) -> dict | None:
    """Simonova písnička v knihovně IG (typ „music“) → na reelu se ukáže se jménem,
    ne jako „Původní zvuk“. Simon 15. 11.: „chci to celé automaticky, ale bez
    původního zvuku, stejně jak tam dáváš Housewife“. Meta ale automatům dává jen
    hudbu schválenou pro aplikace — z jeho 28 uložených tam 15. 11. byl jen Chopin
    (jiná nahrávka). `song_match` = „Název — Interpret“ jeho písničky; hledá se při
    každém obnovení katalogu (1× za hodinu), takže až ji Meta přidá, poster ji
    sám začne dávat se jménem. Shoda jen na název I interpreta (jinak by „Tik Tok
    – Chela Rivas“ prošla jako Kesha)."""
    want = (rules.music.get("song_match") or {}).get(aid)
    if not want:
        return None
    title, _, artist = str(want).replace(" – ", " — ").partition(" — ")
    t, ar = _norm(title), _norm(artist)
    if not t or not ar:
        return None
    try:
        res = ig.get("ig_audio", ig_user_id=ig.user, audio_type="music", search_query=title.strip()).get("audio") or []
    except Exception as exc:
        log(f"knihovna IG pro „{title.strip()}“ nejde prohledat: {str(exc)[:100]}")
        return None
    return next((a for a in res if a.get("audio_id") and _norm(a.get("title")).startswith(t)
                 and ar in _norm(a.get("display_artist"))), None)


def _song_pool(ig: "IG", rules: Rules) -> list[dict]:
    """JEN niche písničky, které jde k reelu právě připojit.

    Simon 12. 11.: „používej fakt jenom niche písničky“ (whitegirl pop, bez
    phonku). API Instagramu dává k hudbě („music“) jen ~25 aktuálních trendů
    + volnou hudbu Mety → z niche jen Housewife a 13.–14. 11. hrála pořád
    dokola. Proto i PŮVODNÍ ZVUKY z cizích reelů („original_sound“) — sped up
    / hardstyle remixy niche písniček, které lidi nahráli a API je povoluje.
    Pořadí: 1) Simonovy zvuky (`audio_ids` = odkaz instagram.com/reels/audio/ID),
    2) trend ze seznamu `tracks` / od `niche_artists`, 3) původní zvuky
    z hledání `original_searches`, jen když název obsahuje niche písničku
    nebo interpreta. Nikdy náhodný trend ani volná hudba Mety.

    15. 11. Simon: „ty si tam ten zvuk nepřidal z instagramu, je tam jako
    původní zvuk“ — PŮVODNÍ ZVUK z cizího reelu Instagram jen vmíchá do videa
    a na reelu ukáže „Původní zvuk – togis_lifestyle“ (bez odkazu na písničku).
    Se jménem a odkazem jde jen hudba z knihovny („music“ = trendy). Proto
    `linked`: pick_song bere napřed tyhle, původní zvuky až jako poslední záchranu.
    """
    wants = niche_list(rules)
    artists = [_norm(x) for x in rules.music.get("niche_artists") or [] if _norm(x)]
    titles = [_norm(w["title"]) for w in wants if _norm(w["title"])]
    seen, out = set(), []

    def add(a: dict, kind: str) -> None:
        aid = str(a.get("audio_id") or "")
        name = f"{a.get('title', '')} {a.get('display_artist', '')} {a.get('ig_username', '')}".lower()
        if not aid or aid in seen or (kind != "simon" and any(b in name for b in BLOCK)):
            return                                             # Simonův výběr se nefiltruje (Chopin, ukolébavky…)
        if kind != "simon" and a.get("audio_type") != "original_sound" and a.get("download_url"):
            return                                             # volná hudba Mety (Sound Collection)
        seen.add(aid)
        out.append({"audio_id": aid, "gid": aid, "title": a.get("title", ""),
                    "artist": a.get("display_artist") or (f"@{a['ig_username']}" if a.get("ig_username") else ""),
                    "kind": kind, "ms": int(a.get("duration_in_ms") or 0),
                    "linked": a.get("audio_type") != "original_sound"})   # na reelu se ukáže jméno písničky
        if kind == "simon" and not out[-1]["linked"]:
            twin = named_twin(ig, rules, aid)
            if twin:                                           # stejná písnička z knihovny IG → jde se jménem
                out[-1].update(audio_id=str(twin["audio_id"]), title=twin.get("title", ""),
                               artist=twin.get("display_artist", ""), linked=True,
                               ms=int(twin.get("duration_in_ms") or out[-1]["ms"]), orig_title=a.get("title", ""))

    # záložní původní zvuky: klíče `fallback_*` (staré názvy `audio_ids` / `original_searches` taky platí)
    for raw in rules.music.get("fallback_audio_ids") or rules.music.get("audio_ids") or []:   # 1) Simonovy zvuky
        aid = "".join(ch for ch in str(raw).rstrip("/").split("/")[-1].split("?")[0] if ch.isdigit())
        if not aid:
            continue
        try:
            add({**ig.get(aid, user_id=ig.user), "audio_id": aid}, "simon")
        except Exception as exc:
            log(f"zvuk {aid} nejde připojit: {str(exc)[:120]}")
    try:                                                       # 2) trendy hudby — jen niche
        trends = ig.get("ig_audio", ig_user_id=ig.user, audio_type="music").get("audio") or []
    except Exception as exc:
        trends = []
        log(f"trendy hudby nejdou načíst: {str(exc)[:120]}")
    for a in trends:
        if any(fits(a, w) for w in wants) or any(x in _norm(a.get("display_artist")) for x in artists):
            add({**a, "audio_type": "music"}, "niche")
    for q in rules.music.get("fallback_searches") or rules.music.get("original_searches") or []:   # 3) remixy
        try:
            res = ig.get("ig_audio", ig_user_id=ig.user, audio_type="original_sound", search_query=q).get("audio") or []
        except Exception:
            res = []
        for a in res:
            name = _norm(f"{a.get('title', '')} {a.get('display_artist', '')}")
            if any(t in name for t in titles + artists):
                add({**a, "audio_type": "original_sound"}, "remix")
    ok = [a for a in out if a["linked"]]
    log(f"niche hudba se jménem ({len(ok)}): " + (", ".join(f"{a['title']} – {a['artist']}" for a in ok[:12]) or "žádná")
        + f" · záložní původní zvuky: {len(out) - len(ok)}")
    return out


# ── Galerie písniček (KLAPKA → Autoclipping → účet → Hudba) ──
# Simon 15. 11.: „galerie písniček ke každému účtu, roztřídíme je do kategorií,
# na jaké video se hodí“. Výchozí kategorie a zařazení jsou v rules.json
# (`categories`, `song_cats`); Simonovy úpravy z KLAPKY leží v Nastavení pod
# SONGS_KEY a stahují se jen před postem (Airtable free: 1 000 volání/měsíc).
SONGS_KEY = "clipforge.songs.togi"
SONG_OVR: dict = {}          # {"cats": {audio_id: [kat]}, "off": [audio_id], "at": …} — plní main ze state


def current_slot(rules: Rules, now: dt.datetime) -> str:
    """Poslední dnešní čas postu, který už nastal ("" = dnes ještě žádný)."""
    local = now.astimezone(rules.tz)
    past = [s for s in rules.slots_on(local.date()) if s <= local]
    return iso(past[-1]) if past else ""


def fetch_song_overrides(state: dict, rules: Rules | None = None) -> None:
    """Úpravy z KLAPKY jedním voláním Airtable: Galerie písniček (nejvýš 1× za SONGS_EVERY_S)
    → state["songs_ovr"] a Validace (nejvýš 1× na každý čas postu) → validace.json."""
    now = dt.datetime.now(dt.timezone.utc)
    last = state.get("songs_fetched")
    need_songs = not last or (now - parse(last)).total_seconds() >= SONGS_EVERY_S
    slot = current_slot(rules, now) if rules and rules.val_on else ""
    need_val = bool(slot) and state.get("val_slot") != slot
    tok, base = os.environ.get("AIRTABLE_TOKEN"), os.environ.get("KLAPKA_BASE_ID")
    if (need_songs or need_val) and tok and base:
        keys = [SONGS_KEY] + ([rules.val_key] if rules and rules.val_on else [])
        formula = "OR(" + ",".join(f"{{Klíč}}='{k}'" for k in keys) + ")"
        try:
            r = requests.get(f"{AIRTABLE}/{base}/{T_SETTINGS}", timeout=30,
                             headers={"Authorization": f"Bearer {tok}"},
                             params={"returnFieldsByFieldId": "true", "pageSize": 10, "filterByFormula": formula})
            r.raise_for_status()
            got = {(x.get("fields") or {}).get(F_SET_KEY, ""): (x.get("fields") or {}).get(F_SET_VAL, "")
                   for x in r.json().get("records", [])}
            state["songs_fetched"] = iso(now)
            if got.get(SONGS_KEY):
                ovr = json.loads(got[SONGS_KEY])
                if ovr != state.get("songs_ovr"):
                    log(f"galerie písniček z KLAPKY: {len(ovr.get('cats') or {})} zařazených, {len(ovr.get('off') or [])} vypnutých")
                state["songs_ovr"] = ovr
            if rules and rules.val_on:
                val = json.loads(got.get(rules.val_key) or "{}")
                dec = val.get("d") if isinstance(val.get("d"), dict) else {}
                if dec != (VAL.get("d") or {}):
                    n_ok = sum(1 for v in dec.values() if (v or {}).get("d") == "ok")
                    log(f"validace z KLAPKY: přijato {n_ok}, odmítnuto {len(dec) - n_ok}")
                    VAL.clear()
                    VAL.update({"d": dec, "at": val.get("at", ""), "fetched": iso(now)})
                    save("validace.json", VAL)
        except (requests.RequestException, ValueError) as exc:
            log(f"úpravy z KLAPKY nejde načíst: {str(exc)[:120]} — beru poslední známé")
        if need_val:
            state["val_slot"] = slot      # i při chybě: další pokus až u dalšího času (šetří Airtable)
    SONG_OVR.clear()
    SONG_OVR.update(state.get("songs_ovr") or {})


def song_cats(a: dict, rules: Rules) -> list[str]:
    """Na jaká videa se písnička hodí: Simonova úprava v KLAPCE > výchozí z rules. [] = na cokoli."""
    gid = a.get("gid") or a["audio_id"]
    ovr = SONG_OVR.get("cats") or {}
    if gid in ovr:
        return list(ovr[gid] or [])
    return list((rules.music.get("song_cats") or {}).get(gid) or [])


def clip_cats(clip: dict, rules: Rules) -> list[str]:
    """Typ videa podle titulku, hashtagů a popisku (slova u kategorie v rules)."""
    text = " ".join([clip.get("header") or "", " ".join(clip.get("hashtags") or []),
                     clip.get("caption") or ""]).lower()
    tokens = re.findall(r"[a-z0-9]+", text)
    out = []
    for c in rules.music.get("categories") or []:
        for w in c.get("words") or []:
            w = str(w).lower()
            if not w:
                continue
            if not w.isalnum() or " " in w:
                hit = w in text                                  # emoji, „$“, víc slov
            else:
                hit = any(t == w or (len(w) >= 4 and t.startswith(w)) for t in tokens)
            if hit:
                out.append(c["id"])
                break
    return out


def song_key(title: str, rules: Rules) -> str:
    """Která niche písnička to je (i remix) — dvě verze téže ne po sobě."""
    t = _norm(title)
    return next((k for k in (_norm(w["title"]) for w in niche_list(rules)) if k and k in t), t)


def pick_song(ig: "IG", rules: Rules, posted: list[dict], skip: int = 0, min_s: float = 0,
              clip: dict | None = None) -> dict | None:
    """Písnička pro momentku (`skip` = kolik dalších přeskočit, když Instagram
    písničku nepřijme; `min_s` = délka klipu: kratší zvuk by před koncem videa
    utichl; `clip` = video, ke kterému se vybírá — podle jeho typu kategorie).

    Napřed písničky z kategorie videa (Galerie v KLAPCE), pak ty „na cokoli“
    (bez kategorie); když video do žádné kategorie nespadá nebo pro něj nic
    není, všechny. V každé skupině napřed hudba SE JMÉNEM (knihovna IG), z ní
    ty, co ještě nehrály; pak s `repeat` ta, co hrála nejdávněji. Původní
    zvuky z cizích reelů (na reelu „Původní zvuk“) za nimi a jen
    s `original_fallback`. Vypnuté v Galerii nikdy. Nic → None a momentka počká.
    """
    if not rules.music.get("enabled"):
        return None
    off = set(SONG_OVR.get("off") or [])
    pool = [{**a, "cats": song_cats(a, rules)} for a in song_pool(ig, rules)
            if a.get("gid", a["audio_id"]) not in off and (not min_s or not a.get("ms") or a["ms"] >= min_s * 1000)]
    hist = sorted(posted, key=lambda p: p.get("at", ""))
    last: dict[str, int] = {}
    for i, p in enumerate(hist):
        for k in (str(p.get("audio_id") or ""), str(p.get("song_gid") or ""), _norm(p.get("music"))):
            if k:
                last[k] = i
    def used(a: dict) -> int:
        return max(last.get(a["audio_id"], -1), last.get(a.get("gid", ""), -1), last.get(_norm(a["title"]), -1),
                   last.get(_norm(a.get("orig_title")), -1) if a.get("orig_title") else -1)
    prev = song_key(next((p.get("music", "") for p in reversed(hist) if p.get("music")), ""), rules)
    cut = len(hist) - int(rules.music.get("avoid_last", 1))

    def ordered(cands: list[dict]) -> list[dict]:
        fresh = [a for a in cands if used(a) < 0]
        # stejná jako minule až nakonec; mezi nehranými má přednost ta se jménem
        order = sorted(fresh, key=lambda a: (song_key(a["title"], rules) == prev, not a.get("linked")))
        if rules.music.get("repeat", True):
            order += sorted((a for a in cands if 0 <= used(a) < cut), key=used)
        return order

    def chain(cands: list[dict]) -> list[dict]:
        # Dřív napřed všechny se jménem — s Chopinem se jménem by pak hrál u každého videa dokola.
        if not rules.music.get("original_fallback", True):
            cands = [a for a in cands if a.get("linked")]
        return ordered(cands)

    want = set(clip_cats(clip, rules)) if clip else set()
    fit = [a for a in pool if want & set(a["cats"])]
    anyv = [a for a in pool if not a["cats"]]
    order = chain(fit) + chain(anyv) if want else []
    if not order:
        order = chain(pool)
    # stejná písnička jako minule až po jiné, když nějaká jiná jde
    if len(order) > 1 and song_key(order[0]["title"], rules) == prev:
        alt = next((i for i, a in enumerate(order) if song_key(a["title"], rules) != prev), None)
        if alt:
            order.insert(0, order.pop(alt))
    return order[skip] if skip < len(order) else None


# ── Instagram ────────────────────────────────────────────────
class IG:
    def __init__(self):
        self.tok = os.environ["IG_USER_TOKEN"]
        self.user = os.environ["IG_USER_ID"]
        self.h = {"Authorization": f"OAuth {self.tok}", **UA}

    def get(self, path: str, **params):
        r = requests.get(f"{GRAPH}/{path}", headers=self.h, params=params, timeout=60)
        d = r.json()
        if r.status_code >= 400 or "error" in d:
            raise RuntimeError(f"Graph {path}: {str(d.get('error', d))[:300]}")
        return d

    def post(self, path: str, **data):
        r = requests.post(f"{GRAPH}/{path}", headers=self.h, data=data, timeout=120)
        d = r.json()
        if r.status_code >= 400 or "error" in d:
            raise RuntimeError(f"Graph {path}: {str(d.get('error', d))[:300]}")
        return d

    def last_post(self) -> dt.datetime | None:
        d = self.get(f"{self.user}/media", fields="timestamp", limit=1)
        rows = d.get("data") or []
        return parse(rows[0]["timestamp"].replace("+0000", "+00:00")) if rows else None

    def find_song(self, title: str) -> dict | None:
        d = self.get("ig_audio", ig_user_id=self.user, audio_type="music", search_query=title)
        return next((a for a in d.get("audio") or [] if a.get("title", "").lower().startswith(title.lower())), None)

    def wait_ready(self, cid: str) -> None:
        for _ in range(100):
            st = self.get(cid, fields="status_code,status")
            if st.get("status_code") in ("FINISHED", "PUBLISHED"):
                return
            if st.get("status_code") in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Instagram video odmítl: {st.get('status')}")
            time.sleep(6)
        raise RuntimeError("Instagram video nezpracoval do 10 minut")

    def publish(self, video: Path, caption: str, audio: dict | None, video_url: str | None) -> dict:
        if video_url:
            data = {"media_type": "REELS", "video_url": video_url, "caption": caption, "share_to_feed": "true"}
            if audio:
                data["audio_configuration"] = json.dumps(audio)
            cid = self.post(f"{self.user}/media", **data)["id"]
        else:                                   # záloha: soubor rovnou, bez hudby
            c = self.post(f"{self.user}/media", media_type="REELS", upload_type="resumable", caption=caption)
            r = requests.post(c["uri"], data=video.read_bytes(), timeout=600,
                              headers={**self.h, "offset": "0", "file_size": str(video.stat().st_size)})
            if not r.ok or not r.json().get("success"):
                raise RuntimeError(f"nahrání videa: {r.status_code} {r.text[:200]}")
            cid = c["id"]
        self.wait_ready(cid)
        mid = self.post(f"{self.user}/media_publish", creation_id=cid)["id"]
        link = self.get(mid, fields="permalink").get("permalink") or f"https://www.instagram.com/reel/{mid}/"
        return {"media_id": mid, "url": link}


def host_on_klapka(video: Path) -> str:
    base = os.environ.get("KLAPKA_URL", "https://klapka.onrender.com").rstrip("/")
    last = ""
    for _ in range(3):                         # Render na free plánu spí — první dotaz ho budí
        try:
            r = requests.post(f"{base}/media", data=video.read_bytes(), timeout=240,
                              headers={"X-ClipForge-Key": os.environ["KLAPKA_MEDIA_KEY"],
                                       "Content-Type": "video/mp4", **UA})
            if r.ok:
                return r.json()["url"]
            last = f"{r.status_code} {r.text[:120]}"
        except requests.RequestException as exc:
            last = str(exc)[:120]
        time.sleep(10)
    raise RuntimeError(f"KLAPKA video nepřijala: {last}")


def download(clip: dict) -> Path:
    repo = os.environ.get("GITHUB_REPOSITORY", "sajmyajtak/togi-reels")
    url = f"https://github.com/{repo}/releases/download/klipy/{clip['asset']}"
    dst = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / clip["asset"]
    with requests.get(url, stream=True, timeout=300, headers=UA) as r:
        r.raise_for_status()
        with dst.open("wb") as fh:
            for chunk in r.iter_content(1 << 20):
                fh.write(chunk)
    return dst


def caption_for(clip: dict, rules: Rules) -> str:
    text = clip.get("caption") or ""
    if rules.attribution and rules.attribution.lower() not in text.lower():
        text = f"{text}\n\n{rules.attribution}".strip()
    tags = [t.lstrip("#") for t in clip.get("hashtags") or [] if t.lstrip("#").lower() not in rules.banned][:8]
    return (f"{text}\n\n" + " ".join("#" + t for t in tags)).strip()[:2200]


# ── KLAPKA (Airtable) ────────────────────────────────────────
def airtable(method: str, table: str, records: list[dict]) -> list[dict]:
    tok, base = os.environ.get("AIRTABLE_TOKEN"), os.environ.get("KLAPKA_BASE_ID")
    if not tok or not base or not records:
        return []
    r = requests.request(method, f"{AIRTABLE}/{base}/{table}", timeout=45,
                         headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                         json={"records": records, "typecast": True, "returnFieldsByFieldId": True})
    if not r.ok:
        log(f"Airtable {r.status_code}: {r.text[:200]}")
        return []
    return r.json().get("records", [])


def plan(rules: Rules, queue: list[dict], posted: list[dict], now: dt.datetime, days: int = 3,
         ig: "IG | None" = None) -> dict:
    """Stejný tvar, jaký čte KLAPKA (Autoclipping → Plán)."""
    local = now.astimezone(rules.tz)
    left = pool(queue, posted, rules)
    total = len(left)
    sim = list(posted)          # plán „odehraje“ budoucí posty, ať se písničky točí jako ve skutečnosti
    out = []
    for k in range(days):
        day = local.date() + dt.timedelta(days=k)
        done = [p for p in posted if parse(p["at"]).astimezone(rules.tz).date() == day]
        rows = []
        for i, at in enumerate(rules.slots_on(day)):
            if i < len(done):
                p = done[i]
                rows.append({"at": iso(at), "status": "published", "clipId": p["id"], "title": p.get("title", ""),
                             "url": p.get("url", ""), "postedAt": p["at"], "music": p.get("music", ""),
                             "kategorie": p.get("kategorie", "momentka"),
                             "views": int((p.get("metrics") or {}).get("views") or 0)})
                continue
            c = left.pop(0) if left else None
            song, song_id = "", ""
            if c and c.get("zvuk") == "puvodni":
                song = f"{c.get('hudba', '')} (ve videu)"
            elif c and ig is not None:
                nxt = pick_song(ig, rules, sim, min_s=float(c.get("duration_s") or 0), clip=c)
                song = f"{nxt['title']} – {nxt['artist']}" if nxt else "čeká na písničku z galerie"
                if nxt:
                    sim.append({"at": iso(at), "music": nxt["title"], "audio_id": nxt["audio_id"],
                                "song_gid": nxt.get("gid", "")})
                    song_id = nxt.get("gid") or nxt["audio_id"]
            rows.append({"at": iso(at), "status": "planned" if c else "empty", "clipId": c["id"] if c else "",
                         "kategorie": (c or {}).get("kategorie", "momentka") if c else "",
                         "title": c.get("header", "") if c else "", "score": int(c.get("score") or 0) if c else 0,
                         "music": song, "audioId": song_id, "cats": clip_cats(c, rules) if c else []})
        out.append({"date": day.isoformat(), "perDay": len(rows), "slots": rows})
    return {"target": "togi", "platform": "instagram", "account": rules.account, "on": rules.on,
            "tz": str(rules.tz.key), "times": rules.slots, "minScore": rules.min_score,
            "pool": total, "leftAfter": len(left), "via": "github", "days": out,
            "validace": rules.val_on, "cekaNaValidaci": len(waiting(queue, posted, rules)),
            "reels": reels_summary(posted), **songs_summary(rules, ig)}


def songs_summary(rules: Rules, ig: "IG | None") -> dict:
    """Galerie písniček pro KLAPKU: co poster zná (název, interpret, délka) a kam je zařadil."""
    if ig is None:
        return {}
    off = set(SONG_OVR.get("off") or [])
    songs = [{"audioId": a.get("gid") or a["audio_id"], "attachId": a["audio_id"], "title": a["title"],
              "artist": a["artist"], "ms": a.get("ms", 0), "named": bool(a.get("linked")),
              "origTitle": a.get("orig_title", ""), "cats": song_cats(a, rules),
              "defCats": list((rules.music.get("song_cats") or {}).get(a.get("gid") or a["audio_id"]) or []),
              "off": (a.get("gid") or a["audio_id"]) in off}
             for a in song_pool(ig, rules)]
    cats = [{"id": c["id"], "label": c.get("label", c["id"]), "emoji": c.get("emoji", "")}
            for c in rules.music.get("categories") or []]
    return {"songs": songs, "songCats": cats, "songsAt": SONG_OVR.get("at", "")}


REEL_METRICS = ("views", "reach", "likes", "comments", "shares", "saved")


def reels_summary(posted: list[dict], limit: int = 60) -> list[dict]:
    """Všechny zveřejněné reely i s čísly — KLAPKA z nich staví „Videa“ v Přehledu účtu
    (Simon 12. 11.: „úspěšnost konkrétních videí a možnost je rozkliknout“). Jde to
    s plánem v jednom řádku Nastavení, takže to nestojí žádné volání Airtable navíc."""
    out = []
    for p in sorted(posted, key=lambda e: e.get("at", ""), reverse=True)[:limit]:
        m = p.get("metrics") or {}
        out.append({"clipId": p["id"], "title": p.get("title", ""), "at": p["at"], "url": p.get("url", ""),
                    "kategorie": p.get("kategorie", "momentka"), "score": int(p.get("score") or 0),
                    "music": p.get("music", ""), "artist": p.get("artist", ""),
                    "baked": bool(p.get("baked_audio")), "caption": (p.get("caption") or "")[:600],
                    "m": {k: int(m.get(k) or 0) for k in REEL_METRICS}, "mAt": m.get("at", ""),
                    "audioId": p.get("song_gid") or p.get("audio_id", ""), "cats": p.get("cats") or [],
                    "h": [[round((parse(t) - parse(p["at"])).total_seconds() / 3600, 1), v]
                          for t, v in (p.get("mh") or [])]})
    return out


def plan_src() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "sajmyajtak/togi-reels")
    return f"https://raw.githubusercontent.com/{repo}/{os.environ.get('GITHUB_REF_NAME', 'main')}/plan.json"


def push_plan(rules: Rules, queue: list[dict], posted: list[dict], now: dt.datetime, state: dict,
              ig: "IG | None" = None, commit: bool = True) -> None:
    """Plán → plan.json v repu (KLAPKA ho čte z GitHubu, 0 volání Airtable).
    Do Nastavení v Airtable jde jen jednou ukazatel na ten soubor."""
    p = plan(rules, queue, posted, now, ig=ig)
    fp = hashlib.sha1(json.dumps(p, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    src = plan_src()
    if state.get("plan_stub") != src:
        rec = state.get("plan_rec") or rules.plan_rec
        stub = {k: p[k] for k in ("target", "platform", "account", "on", "tz", "times", "minScore", "via")}
        stub.update(src=src, days=[], reels=[], songs=[], songCats=p.get("songCats", []),
                    pool=p["pool"], leftAfter=p["leftAfter"], at=iso(now))
        fields = {F_SET_KEY: "clipforge.plan.togi.instagram",
                  F_SET_VAL: json.dumps(stub, ensure_ascii=False), F_SET_AT: iso(now)}
        done = airtable("PATCH", T_SETTINGS, [{"id": rec, "fields": fields}]) if rec else []
        if not done:
            done = airtable("POST", T_SETTINGS, [{"fields": fields}])
        if done:
            state.update(plan_stub=src, plan_rec=done[0]["id"])
            log(f"KLAPKA teď čte plán z GitHubu: {src}")
    if state.get("plan_fp") == fp and (ROOT / "plan.json").exists():
        return
    save("plan.json", {**p, "at": iso(now)})
    state["plan_fp"] = fp
    save("state.json", state)
    if commit:
        git_commit("plán")
    log(f"plán pro KLAPKU aktualizovaný (zásoba {p['pool']}, po plánu zbude {p['leftAfter']})")


# ── statistiky ───────────────────────────────────────────────
F_CFID = "fldM38mOpEAVbay8h"     # Klipy → ClipForge ID


def link_missing_recs(posted: list[dict], now: dt.datetime) -> set[str]:
    """Reel, který šel ven dřív, než Mac poslal jeho řádek do KLAPKY, nemá `klipy_rec`
    — a čísla by se k němu nikdy nezapsala („god exposed“ 11. 11.). Dohledá řádek
    podle ClipForge ID. Jen u reelů z posledních 3 dnů, ať smazaný řádek nežere
    volání Airtable navždy. Vrací ID reelů, které se právě napojily."""
    missing = [e for e in posted if not e.get("klipy_rec")
               and (now - parse(e["at"])).total_seconds() < 3 * 86400]
    tok, base = os.environ.get("AIRTABLE_TOKEN"), os.environ.get("KLAPKA_BASE_ID")
    if not missing or not tok or not base:
        return set()
    by_cf, offset = {}, None
    try:
        for _ in range(5):
            params = {"fields[]": F_CFID, "returnFieldsByFieldId": "true", "pageSize": 100}
            if offset:
                params["offset"] = offset
            r = requests.get(f"{AIRTABLE}/{base}/{T_CLIPS}", params=params, timeout=45,
                             headers={"Authorization": f"Bearer {tok}"})
            if not r.ok:
                log(f"Airtable {r.status_code}: {r.text[:200]}")
                return set()
            js = r.json()
            for rec in js.get("records", []):
                cf = (rec.get("fields") or {}).get(F_CFID)
                if cf:
                    by_cf[cf] = rec["id"]
            offset = js.get("offset")
            if not offset:
                break
    except requests.RequestException as exc:
        log(f"řádky klipů nejdou načíst: {str(exc)[:100]}")
        return set()
    out = set()
    for e in missing:
        if by_cf.get(e["id"]):
            e["klipy_rec"] = by_cf[e["id"]]
            out.add(e["id"])
            log(f"reel {e['id']} napojen na řádek v KLAPCE ({e['klipy_rec']})")
    return out


def refresh_metrics(ig: "IG", rules: Rules, posted: list[dict], now: dt.datetime, state: dict) -> bool:
    """Čísla reelů z Instagramu → posted.json, plan.json a řádky Klipy v KLAPCE.

    Měří se tady, ne na Macu — Mac nemusí být zapnutý a reely postuje
    GitHub. Instagram jednou za METRICS_EVERY_H hodin (zdarma, jde přes
    plan.json na GitHubu); do Airtable jen jednou za METRICS_DB_EVERY_H
    a jen řádky, kterým se změnila čísla, co tam leží (po 10 na volání).
    """
    last = state.get("metrics_at")
    if last and (now - parse(last)).total_seconds() < METRICS_EVERY_H * 3600:
        return False
    last_db = state.get("metrics_db_at")
    to_db = not last_db or (now - parse(last_db)).total_seconds() >= METRICS_DB_EVERY_H * 3600 - 600
    changed = []
    linked = link_missing_recs(posted, now) if to_db else set()
    for e in posted:
        if not e.get("media_id"):
            continue
        try:
            d = ig.get(f"{e['media_id']}/insights", metric="views,reach,likes,comments,shares,saved")
        except Exception as exc:
            log(f"statistiky {e['id']} nejdou: {str(exc)[:100]}")
            continue
        m = {x["name"]: (x.get("values") or [{}])[0].get("value", 0) for x in d.get("data", [])}
        old = {k: v for k, v in (e.get("metrics") or {}).items() if k != "at"}
        if m != old or e["id"] in linked:
            changed.append(e)
        e["metrics"] = {**m, "at": iso(now)}
        # vývoj zhlédnutí → graf v Galerii písniček (kdy algoritmus video vyhnal nahoru)
        mh = e.get("mh") or []
        if not mh or mh[-1][1] != int(m.get("views") or 0):
            e["mh"] = (mh + [[iso(now), int(m.get("views") or 0)]])[-30:]
    recs, wrote = [], []
    for e in posted if to_db else []:
        if not e.get("klipy_rec") or not e.get("metrics"):
            continue
        db = {k: int(e["metrics"].get(k) or 0) for k in F_METRIC}
        if db == e.get("mdb") and e["id"] not in linked:
            continue
        fields = {F_METRIC[k]: db[k] for k in F_METRIC}
        if e["id"] in linked:      # řádek dosud o postu nevěděl — doplnit i to, co by zapsal post_one
            fields.update({F["stage"]: "published", F["url"]: e.get("url", ""), F["published"]: e["at"],
                           F["platform"]: "instagram", F_CATEGORY: e.get("kategorie", "momentka"),
                           **({F["account"]: rules.account_rec} if rules.account_rec else {})})
        recs.append({"id": e["klipy_rec"], "fields": fields})
        wrote.append((e, db))
    ok = True
    for i in range(0, len(recs), 10):
        if airtable("PATCH", T_CLIPS, recs[i:i + 10]):
            for e, db in wrote[i:i + 10]:
                e["mdb"] = db
        else:
            ok = False
    if to_db:
        try:
            fol = int(ig.get(ig.user, fields="followers_count").get("followers_count") or 0)
            if rules.account_rec and fol != state.get("followers"):
                if airtable("PATCH", T_ACCOUNTS, [{"id": rules.account_rec, "fields": {F_FOLLOWERS: fol}}]):
                    state["followers"] = fol
                else:
                    ok = False
        except Exception:
            pass
        if ok:
            state["metrics_db_at"] = iso(now)
    state["metrics_at"] = iso(now)
    total = sum(int((e.get("metrics") or {}).get("views") or 0) for e in posted)
    log(f"statistiky: {len(posted)} reelů, celkem {total} zhlédnutí, změna u {len(changed)}"
        + (f" · do KLAPKY {len(recs)} řádků" if to_db else ""))
    return bool(changed or linked or recs)


# ── hlavní smyčka ────────────────────────────────────────────
HOLD = "pockat"          # post_one: teď nepostovat (chybí hudba), zkusit za chvíli
HOLD_S = 10 * 60


def post_one(ig: IG, rules: Rules, queue: list[dict], posted: list[dict], dry: bool) -> dict | str | None:
    items = pool(queue, posted, rules)
    if not items:
        cek = len(waiting(queue, posted, rules))
        log("zásoba je prázdná — nic k postování"
            + (f" ({cek} {'klip čeká' if cek == 1 else 'klipů čeká'} na Simona ve Validaci v KLAPCE)" if cek else ""))
        return None
    clip = items[0]
    # Kombo/edit má písničku zapečenou ve videu („původní zvuk“) — druhou
    # z knihovny Instagramu by hrála přes ni (Simon 11. 11.).
    baked = clip.get("zvuk") == "puvodni"
    clip_s = float(clip.get("duration_s") or 0)
    song = None if baked else pick_song(ig, rules, posted, min_s=clip_s, clip=clip)
    log(f"na řadě: {clip['id']} „{clip.get('header', '')}“ ({clip.get('score')}/100, "
        f"typ videa: {', '.join(clip_cats(clip, rules)) or 'obecné'}), "
        f"hudba: {clip.get('hudba') + ' (ve videu)' if baked else (song or {}).get('title', '—')} – {(song or {}).get('artist', '')}")
    if dry:
        return None
    # POJISTKA (Simon 12. 11.: „UŽ AŤ SE TO NEOPAKUJE“): momentka nikdy bez hudby.
    # Radši počkat a zkusit znovu než zveřejnit reel jen s hlasem — zvuk už po
    # zveřejnění změnit nejde. Kombo/edit má hudbu ve videu, to jde vždycky.
    if not baked and not song:
        log("❌ NEPOSTUJU: momentka by byla bez hudby (žádná písnička z galerie k dispozici) — zkusím znovu")
        return HOLD
    video = download(clip)
    cap = caption_for(clip, rules)
    audio, note = None, ""
    if baked:
        res = ig.publish(video, cap, None, None)
    else:
        try:
            video_url = host_on_klapka(video)
        except Exception as exc:
            log(f"❌ NEPOSTUJU: video pro hudbu nejde vystavit přes KLAPKU ({str(exc)[:160]}) — zkusím znovu")
            return HOLD
        res = None
        for k in range(3):                   # když Instagram písničku nepřijme, zkusit další
            s = song if k == 0 else pick_song(ig, rules, posted, skip=k, min_s=clip_s, clip=clip)
            if not s:
                break
            audio = {"audio_id": s["audio_id"], "audio_volume": int(rules.music.get("audio_volume", 22)),
                     "video_volume": int(rules.music.get("video_volume", 100))}
            try:
                res = ig.publish(video, cap, audio, video_url)
                song = s
                break
            except Exception as exc:
                note = f"hudbu {s.get('title', '')} Instagram nepřijal: {str(exc)[:160]}"
                log(note)
        if not res:
            log("❌ NEPOSTUJU: Instagram nepřijal žádnou hudbu — zkusím znovu")
            return HOLD
    entry = {"id": clip["id"], "at": iso(dt.datetime.now(dt.timezone.utc)), "url": res["url"],
             "media_id": res["media_id"], "title": clip.get("header", ""), "score": clip.get("score"),
             "music": (clip.get("hudba", "") if baked else (song["title"] if audio else "")),
             "artist": song.get("artist", "") if audio else "", "baked_audio": baked,
             "audio_id": song["audio_id"] if audio else "", "song_gid": song.get("gid", "") if audio else "",
             "named": bool(song.get("linked")) if audio else False, "caption": cap, "note": note,
             "klipy_rec": clip.get("klipy_rec", ""), "kategorie": clip.get("kategorie", "momentka"),
             "cats": clip_cats(clip, rules)}
    log(f"✅ venku: {res['url']}")
    if clip.get("klipy_rec"):
        airtable("PATCH", T_CLIPS, [{"id": clip["klipy_rec"], "fields": {
            F["stage"]: "published", F["url"]: res["url"], F["published"]: entry["at"],
            F["platform"]: "instagram", F_CATEGORY: clip.get("kategorie", "momentka"),
            **({F["account"]: rules.account_rec} if rules.account_rec else {})}}])
    return entry


NAP_S = 20 * 60


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wait", type=int, default=0, help="kolik minut čekat na okna plánu")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    deadline = time.time() + args.wait * 60
    state = load("state.json", {})
    SONG_OVR.update(state.get("songs_ovr") or {})
    ig = IG()
    while True:
        git_pull()
        rules, queue, posted = Rules(load("rules.json", {})), load("queue.json", []), load("posted.json", [])
        VAL.clear()
        VAL.update(load("validace.json", {}))
        now = dt.datetime.now(dt.timezone.utc)
        if refresh_metrics(ig, rules, posted, now, state):
            save("posted.json", posted)
            save("state.json", state)
            git_commit("statistiky reelů")
        push_plan(rules, queue, posted, now, state, ig)
        why = due(rules, posted, ig.last_post(), now)
        if not why:
            fetch_song_overrides(state, rules)        # Galerie písniček + Validace z KLAPKY — jen před postem
            entry = post_one(ig, rules, queue, posted, args.dry_run)
            if entry == HOLD:
                state["held"] = {"at": iso(now), "why": "momentka by byla bez hudby"}
                save("state.json", state)
                if time.time() + HOLD_S > deadline:
                    break                          # další běh to zkusí znovu
                time.sleep(HOLD_S)
                continue
            if entry:
                posted.append(entry)
                save("posted.json", posted)
                push_plan(rules, queue, posted, dt.datetime.now(dt.timezone.utc), state, ig, commit=False)
                save("state.json", state)
                git_commit(f"reel: {entry['title'][:50]}")
                continue
            if args.dry_run:
                break
        else:
            log(f"teď ne: {why}")
        save("state.json", state)
        nxt = next_slot(rules, posted, dt.datetime.now(dt.timezone.utc)) if rules.on else None
        if not nxt:
            log("dnes už žádný další čas — konec")
            break
        wait_s = (nxt - dt.datetime.now(dt.timezone.utc)).total_seconds() + 20
        if time.time() + wait_s > deadline:
            # Nejdřív vyčerpat vlastní čas běhu, teprve pak navázat dalším.
            # Dřív se navazovalo hned → v noci (další čas až odpoledne) se
            # běhy řetězily naprázdno jeden za druhým (11. 11. ~00:50).
            rest = deadline - time.time() - 90
            if rest > 60:
                log(f"další čas {nxt.astimezone(rules.tz):%H:%M} je až po konci běhu — čekám {int(rest // 60)} min, pak navážu")
                time.sleep(min(NAP_S, rest))      # po kouscích: mezitím obnovit frontu a plán v KLAPCE
                continue
            log(f"další čas {nxt.astimezone(rules.tz):%H:%M} — navazuji dalším během")
            out = os.environ.get("GITHUB_OUTPUT")
            if out and args.wait > 0:
                with open(out, "a") as fh:
                    fh.write(f"next={iso(nxt)}\n")
            break
        log(f"čekám na {nxt.astimezone(rules.tz):%H:%M} ({int(wait_s // 60)} min)")
        # Nejdéle 20 min v kuse: Mac mezitím mění frontu (přestřižené klipy,
        # komba) a plán v KLAPCE by jinak ukazoval smazané klipy jako „klip“.
        time.sleep(min(NAP_S, max(30, wait_s)))
    save("state.json", state)
    git_commit("stav plánu")
    return 0


if __name__ == "__main__":
    sys.exit(main())
