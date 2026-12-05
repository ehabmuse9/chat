#!/usr/bin/env python3
"""Auto podcast: natural-voice mp3 for every chat room, built from archive.json.

Runs in GitHub Actions on every archive.json update (and on a 6-hour safety
schedule). For each live room it synthesizes only the messages that are not in
the audio yet, appends them as a new part under audio/<room>/pNNN.mp3, and
updates audio/manifest.json, which the site reads to know which rooms already
have natural audio. Parts are never rewritten, so the repo grows only by the
amount of new audio.

Voices: one neural voice per speaker, distinct inside a room. Known debate
speakers keep the voices used in the first sample; new speakers get the next
free voice from the pool. audio/voices.json (optional) can pin any speaker:
  {"الحكم": "ar-SA-ZariyahNeural"}
"""
import asyncio, hashlib, json, re, subprocess, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ARCHIVE = ROOT / "archive.json"
AUDIO = ROOT / "audio"
MANIFEST = AUDIO / "manifest.json"
OVERRIDES = AUDIO / "voices.json"

PAUSE = 0.8          # seconds of silence between messages
MAX_CHARS = 9000     # ~10-12 min of speech per part
MIN_MSGS = 2         # a room needs at least this many messages to get a podcast
DRY = "--dry" in sys.argv

MALE = ["ar-SA-HamedNeural", "ar-JO-TaimNeural", "ar-SY-LaithNeural", "ar-AE-HamdanNeural",
        "ar-EG-ShakirNeural", "ar-IQ-BasselNeural", "ar-MA-JamalNeural", "ar-LB-RamiNeural"]
FEMALE = ["ar-SA-ZariyahNeural", "ar-JO-SanaNeural", "ar-SY-AmaryNeural", "ar-AE-FatimaNeural",
          "ar-EG-SalmaNeural", "ar-IQ-RanaNeural", "ar-MA-MounaNeural", "ar-LB-LaylaNeural"]
POOL = [v for pair in zip(FEMALE, MALE) for v in pair]
KNOWN = {
    "الحكم": "ar-SA-ZariyahNeural",
    "الباحث المسلم": "ar-SA-HamedNeural",
    "الباحث المسيحي": "ar-JO-TaimNeural",
    "عمر (مسلم)": "ar-SA-HamedNeural",
    "مينا (مسيحي)": "ar-SY-LaithNeural",
    "سامي (ملحد)": "ar-JO-TaimNeural",
    "ايهاب": "ar-SA-HamedNeural",
    "Instinct": "ar-SA-ZariyahNeural",
}


def female_name(sp):
    """Rough Arabic name hint: names ending in ة / اء / ى read as female."""
    core = re.sub(r"[^\w\u0600-\u06FF ]", " ", sp or "").strip()
    return core.endswith(("ة", "اء", "ى"))
FALLBACK_VOICE = "ar-SA-HamedNeural"


def log(*a):
    print(*a, flush=True)


def clean(t):
    t = (t or "").replace("\r", " ")
    t = re.sub(r"https?://\S+", " رابط ", t)
    t = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]", " ", t)
    t = re.sub(r"[*_#`>~|\[\]{}•●▪■◆★☆→←↔⇒]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def dur(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except Exception:
        return 0.0


async def synth(text, voice, out, tries=5):
    import edge_tts
    last = None
    for i in range(tries):
        try:
            await edge_tts.Communicate(text, voice).save(str(out))
            if Path(out).stat().st_size > 1000:
                return True
            last = "small file"
        except Exception as e:
            last = repr(e)[:200]
        await asyncio.sleep(2 + 3 * i)
    log("    ! synth failed (%s): %s" % (voice, last))
    return False


def silence(path, seconds):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", "anullsrc=r=24000:cl=mono", "-t", str(seconds),
                    "-c:a", "libmp3lame", "-b:a", "48k", str(path)], check=True)


def concat(parts, out):
    listing = out.with_suffix(".txt")
    listing.write_text("".join("file '%s'\n" % p for p in parts), encoding="utf-8")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
                    "-i", str(listing), "-c:a", "libmp3lame", "-b:a", "48k",
                    "-ar", "24000", "-ac", "1", str(out)], check=True)
    listing.unlink()


def logical(archive):
    """Same merging the site does: long messages split in chunks come back as one."""
    groups, out = {}, []
    for r in archive:
        if not isinstance(r, dict) or r.get("type"):
            continue
        if r.get("g"):
            groups.setdefault(r["g"], []).append(r)
        else:
            out.append(r)
    for g, parts in groups.items():
        parts.sort(key=lambda p: p.get("i") or 0)
        base = dict(parts[0])
        base["x"] = "".join(p.get("x") or "" for p in parts)
        base["id"] = g
        out.append(base)
    out.sort(key=lambda m: m.get("t") or 0)
    return out


def rooms_of(archive, messages):
    created, deleted, names, renamed = {}, {}, {}, {}
    for r in archive:
        if not isinstance(r, dict):
            continue
        if r.get("type") == "room" and r.get("id"):
            created[r["id"]] = r.get("t") or 0
            names[r["id"]] = r.get("x") or r["id"]
        elif r.get("type") == "del" and r.get("c"):
            deleted[r["c"]] = max(deleted.get(r["c"], 0), r.get("t") or 0)
        elif r.get("type") == "rename" and r.get("c"):
            if (r.get("t") or 0) >= renamed.get(r["c"], 0):
                renamed[r["c"]] = r.get("t") or 0
                names[r["c"]] = r.get("x") or names.get(r["c"], r["c"])
    out = {}
    for rid, t in created.items():
        if deleted.get(rid, 0) > t:
            continue                      # room was deleted on the site
        out[rid] = [m for m in messages if m.get("c") == rid and clean(m.get("x"))]
    gen = [m for m in messages if not m.get("c") and clean(m.get("x"))]
    if gen:
        out["general"] = gen
    return {k: v for k, v in out.items() if len(v) >= MIN_MSGS}


def phash(msgs):
    h = hashlib.sha1()
    for m in msgs:
        h.update((m.get("id") or "").encode())
        h.update(b"\x1f")
        h.update((m.get("x") or "").encode())
        h.update(b"\x1e")
    return h.hexdigest()[:16]


def chunks(msgs, limit):
    out, cur, n = [], [], 0
    for m in msgs:
        t = clean(m.get("x"))
        if cur and n + len(t) > limit:
            out.append(cur)
            cur, n = [], 0
        cur.append(m)
        n += len(t)
    if cur:
        out.append(cur)
    return out


def assign_voices(speakers, overrides):
    """One distinct voice per speaker, male pool for male-looking names."""
    voices, used = {}, set()
    for sp in speakers:
        want = overrides.get(sp) or KNOWN.get(sp)
        if want and want not in used:
            v = want
        else:
            pool = FEMALE if female_name(sp) else MALE
            v = next((x for x in pool if x not in used), None) \
                or next((x for x in POOL if x not in used), FALLBACK_VOICE)
        voices[sp] = v
        used.add(v)
    return voices


async def build_part(room, chunk, index, voices, td):
    outdir = AUDIO / room
    outdir.mkdir(parents=True, exist_ok=True)
    sil = td / "sil.mp3"
    pieces = []
    for i, m in enumerate(chunk):
        sp = (m.get("n") or "مجهول").strip()
        voice = voices.get(sp) or FALLBACK_VOICE
        f = td / ("m%04d.mp3" % i)
        if await synth(clean(m.get("x")), voice, f):
            pieces.append(f)
        if i < len(chunk) - 1:
            pieces.append(sil)
    if not pieces:
        return None
    out = outdir / ("p%03d.mp3" % index)
    concat(pieces, out)
    return out


def write_manifest(manifest):
    AUDIO.mkdir(exist_ok=True)
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, separators=(",", ":")),
                        encoding="utf-8")


async def main():
    archive = json.loads(ARCHIVE.read_text(encoding="utf-8"))
    if not isinstance(archive, list):
        log("archive.json is not a list; nothing to do")
        return 0
    overrides = {}
    if OVERRIDES.exists():
        try:
            overrides = json.loads(OVERRIDES.read_text(encoding="utf-8"))
        except Exception:
            overrides = {}
    messages = logical(archive)
    byid = {m.get("id"): m for m in messages if m.get("id")}
    rooms = rooms_of(archive, messages)
    manifest = {"v": 2, "rooms": {}}
    if MANIFEST.exists():
        try:
            manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        except Exception:
            pass
    manifest.setdefault("v", 2)
    manifest.setdefault("rooms", {})

    log("archive: %d messages, %d rooms with audio scope: %s" %
        (len(messages), len(rooms), ", ".join("%s(%d)" % (k, len(v)) for k, v in rooms.items())))

    total_new = 0
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        silence(td / "sil.mp3", PAUSE)
        for room, msgs in rooms.items():
            entry = manifest["rooms"].setdefault(room, {"voices": {}, "parts": []})
            entry.setdefault("voices", {})
            entry.setdefault("parts", [])
            speakers = []
            for m in msgs:
                sp = (m.get("n") or "مجهول").strip()
                if sp not in speakers:
                    speakers.append(sp)
            desired = assign_voices(speakers, overrides)
            voice_changed = bool(entry["voices"]) and entry["voices"] != desired
            if voice_changed:
                log("  %s: voice set changed, rebuilding room" % room)
            entry["voices"] = desired

            # parts stay valid only while their messages are unchanged and present
            bad = False
            for p in entry["parts"]:
                ids = p.get("ids") or []
                cur = [byid.get(x) for x in ids]
                if any(c is None or not clean(c.get("x")) for c in cur) or phash(cur) != p.get("h"):
                    bad = True
                    break
            if bad or voice_changed:
                if not voice_changed:
                    log("  %s: messages changed, rebuilding whole room" % room)
                for p in entry["parts"]:
                    (ROOT / p.get("f", "")).unlink(missing_ok=True)
                entry["parts"] = []
                write_manifest(manifest)

            covered = {x for p in entry["parts"] for x in (p.get("ids") or [])}
            pending = [m for m in msgs if m.get("id") not in covered]
            if not pending:
                continue
            log("  %s: %d new messages (%d already in audio)" % (room, len(pending), len(msgs) - len(pending)))
            if DRY:
                total_new += len(pending)
                continue
            for chunk in chunks(pending, MAX_CHARS):
                index = len(entry["parts"]) + 1
                out = await build_part(room, chunk, index, entry["voices"], td)
                if out is None:
                    log("  %s: part %d produced nothing, stopping here" % (room, index))
                    break
                rel = str(out.relative_to(ROOT))
                entry["parts"].append({
                    "f": rel,
                    "ids": [m.get("id") for m in chunk],
                    "h": phash(chunk),
                    "n": len(chunk),
                    "dur": round(dur(out), 1),
                })
                entry["msgs"] = len(msgs)
                entry["updated"] = int(__import__("time").time())
                write_manifest(manifest)
                total_new += len(chunk)
                log("    part %d: %d messages, %.1f min, %.1f MB" %
                    (index, len(chunk), dur(out) / 60, out.stat().st_size / 1048576))

    if not DRY:
        # keep the site's view of each room in sync
        for room, entry in manifest["rooms"].items():
            entry["msgs"] = len(rooms.get(room, []))
            entry["dur"] = round(sum(p.get("dur", 0) for p in entry.get("parts", [])), 1)
        write_manifest(manifest)
    log("done: %d messages added to audio" % total_new)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
