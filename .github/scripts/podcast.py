#!/usr/bin/env python3
"""Build podcast mp3s for one chat room from its script JSON.

Reads audio-request.json -> {"room": "<id>"} and audio-scripts/<room>.json
-> {"room","parts","pause","messages":[{"sp","t"}]}, then synthesizes each
message with a per-speaker neural voice and concatenates the parts into
audio/<room>-<n>.mp3.
"""
import asyncio, json, subprocess, sys, tempfile
from pathlib import Path

VOICES = {
    "الحكم": "ar-SA-ZariyahNeural",
    "الباحث المسلم": "ar-SA-HamedNeural",
    "الباحث المسيحي": "ar-JO-TaimNeural",
}
FALLBACK_VOICE = "ar-SA-HamedNeural"

def log(*a):
    print(*a, flush=True)

def dur(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except Exception:
        return 0.0

async def synth(text, voice, out, tries=4):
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
        await asyncio.sleep(2 + 2 * i)
    log("  ! synth failed:", last)
    return False

def silence(path, seconds):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", "anullsrc=r=24000:cl=mono", "-t", str(seconds),
                    "-c:a", "libmp3lame", "-b:a", "48k", str(path)], check=True)

def concat(parts, out):
    listing = out.with_suffix(".txt")
    listing.write_text("".join("file '%s'\n" % p for p in parts))
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
                    "-i", str(listing), "-c:a", "libmp3lame", "-b:a", "48k",
                    "-ar", "24000", "-ac", "1", str(out)], check=True)
    listing.unlink()

def split(messages, parts):
    total = sum(len(m["t"]) for m in messages)
    target = total / parts
    chunks, cur, acc = [], [], 0
    for m in messages:
        cur.append(m)
        acc += len(m["t"])
        if acc >= target and len(chunks) < parts - 1:
            chunks.append(cur); cur, acc = [], 0
    if cur:
        chunks.append(cur)
    return chunks

async def main():
    req = json.loads(Path("audio-request.json").read_text())
    room = req["room"]
    spec = json.loads(Path("audio-scripts/%s.json" % room).read_text())
    messages = [m for m in spec["messages"] if m.get("t", "").strip()]
    parts = int(spec.get("parts", 3))
    pause = float(spec.get("pause", 0.8))
    log("room %s: %d messages, %d chars, %d parts" %
        (room, len(messages), sum(len(m["t"]) for m in messages), parts))

    outdir = Path("audio"); outdir.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        sil = td / "sil.mp3"; silence(sil, pause)
        for n, chunk in enumerate(split(messages, parts), 1):
            pieces = []
            for i, m in enumerate(chunk):
                voice = VOICES.get(m["sp"].strip(), FALLBACK_VOICE)
                f = td / ("m%03d.mp3" % i)
                if await synth(m["t"], voice, f):
                    pieces.append(f)
                if i < len(chunk) - 1:
                    pieces.append(sil)
            if not pieces:
                log("part %d: nothing synthesized" % n); return 1
            out = outdir / ("%s-%d.mp3" % (room, n))
            concat(pieces, out)
            log("part %d: %d messages, %.1f min, %.1f MB" %
                (n, len(chunk), dur(out) / 60, out.stat().st_size / 1048576))
    return 0

if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
