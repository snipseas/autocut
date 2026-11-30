"""Find public IP addresses on screen and blur them out of a recording.

    python redact.py RAW.mp4 SCAN.json OUT.mp4

Reads the screen with tesseract twice a second, finds public IPv4 addresses (a server's
address in the panel, a player's home IP in a console log), and writes a copy of the recording
with each one pixelated for as long as it is on screen. Private addresses (192.168.x.x, 10.x,
127.0.0.1, 0.0.0.0) are left readable: tutorials show those on purpose.

Prints the file to edit from: OUT.mp4 if anything was blurred, else RAW.mp4 unchanged.
The scan is cached in SCAN.json (redone when the recording is newer).
"""
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

FPS = 2              # screen reads per second
PAD = 0.6            # s blurred before the first and after the last read that saw it
JOIN = 3.0           # s: reads of the same spot this close are one stretch (OCR misses frames)
MARGIN = 6           # px around the text
IP = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(?![\d.]*\d)")
FORMAT = 2


def public_ips(text):
    out = []
    for m in IP.finditer(text):
        try:
            ip = ipaddress.ip_address(m.group(1))
        except ValueError:
            continue
        if ip.is_global:
            out.append(str(ip))
    return out


TILE = (720, 420)    # px: tesseract reads small UI text in a crop that it skips in a whole screen
STEP = (480, 340)    # tiles overlap so an address on a seam is whole in one of them
CHANGED = 20         # pixels that must change in a tile before it is read again


def _tiles(W, H):
    tw, th = min(TILE[0], W), min(TILE[1], H)
    xs = list(range(0, W - tw + 1, STEP[0]))
    ys = list(range(0, H - th + 1, STEP[1]))
    if xs[-1] + tw < W:
        xs.append(W - tw)
    if ys[-1] + th < H:
        ys.append(H - th)
    return [(x, y, tw, th) for y in ys for x in xs]


def _read(gray, x, y):
    """Public IPs in one grayscale tile, with boxes in screen pixels."""
    h, w = gray.shape
    pgm = f"P5 {w} {h} 255\n".encode() + gray.tobytes()
    tsv = subprocess.run(["tesseract", "stdin", "-", "--psm", "11", "tsv"], input=pgm, capture_output=True,
                         env=dict(os.environ, OMP_THREAD_LIMIT="1")).stdout.decode("utf-8", "replace")
    hits = []
    for line in tsv.splitlines()[1:]:
        f = line.split("\t")
        if len(f) == 12 and f[11].strip():
            for ip in public_ips(f[11]):
                hits.append({"ip": ip, "box": [int(f[6]) + x, int(f[7]) + y, int(f[8]), int(f[9])]})
    return hits


def scan(video):
    """[{t, ip, box}] for every read that saw a public IP.

    The screen is read FPS times a second in overlapping tiles. A tile is only read again when its
    pixels changed, so a still screen costs nothing and a new console line is always read."""
    import numpy as np
    W, H = map(int, subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                    "stream=width,height", "-of", "csv=p=0", video],
                                   capture_output=True, text=True, check=True).stdout.strip().split(","))
    tiles = _tiles(W, H)
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", "-i", video, "-vf", f"fps={FPS},format=gray",
                             "-f", "rawvideo", "-"], stdout=subprocess.PIPE)
    last = {}            # tile -> (pixels when last read, future of that read)
    seen = []            # (t, future)
    with ThreadPoolExecutor(os.cpu_count() or 4) as ex:
        n = 0
        while True:
            buf = proc.stdout.read(W * H)
            if len(buf) < W * H:
                break
            frame = np.frombuffer(buf, np.uint8).reshape(H, W)
            t = round((n + 0.5) / FPS, 2)       # frame n of fps=2 shows [n/2, n/2 + 0.5)
            for tile in tiles:
                x, y, tw, th = tile
                px = frame[y:y + th, x:x + tw].copy()
                prev = last.get(tile)
                if prev is None or np.count_nonzero(np.abs(px.astype(np.int16) - prev[0]) > 12) > CHANGED:
                    prev = last[tile] = (px.astype(np.int16), ex.submit(_read, px, x, y))
                seen.append((t, prev[1]))
            n += 1
        proc.wait()
        return [dict(h, t=t) for t, fut in seen for h in fut.result()]


def _overlap(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


def stretches(hits):
    """Group reads of the same spot into [{ips, box, start, end}]."""
    out = []
    for h in sorted(hits, key=lambda h: h["t"]):
        s = next((s for s in out if h["t"] - s["end"] <= JOIN and _overlap(s["box"], h["box"])), None)
        if s is None:
            out.append({"ips": {h["ip"]}, "box": list(h["box"]), "start": h["t"], "end": h["t"]})
            continue
        x0, y0 = min(s["box"][0], h["box"][0]), min(s["box"][1], h["box"][1])
        x1 = max(s["box"][0] + s["box"][2], h["box"][0] + h["box"][2])
        y1 = max(s["box"][1] + s["box"][3], h["box"][1] + h["box"][3])
        s["box"] = [x0, y0, x1 - x0, y1 - y0]
        s["ips"].add(h["ip"])
        s["end"] = h["t"]
    for s in out:
        s["start"] = max(0.0, s["start"] - PAD)
        s["end"] = s["end"] + PAD
    return out


def blur(video, spots, out):
    """Pixelate each spot for its stretch; audio is copied untouched."""
    W, H = map(int, subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                    "stream=width,height", "-of", "csv=p=0", video],
                                   capture_output=True, text=True, check=True).stdout.strip().split(","))
    chain, last = [f"[0:v]split={len(spots) + 1}[base]" + "".join(f"[s{i}]" for i in range(len(spots)))], "base"
    for i, s in enumerate(spots):
        x, y, w, h = s["box"]
        x, y = max(0, x - MARGIN), max(0, y - MARGIN)
        w, h = min(W - x, w + 2 * MARGIN), min(H - y, h + 2 * MARGIN)
        w, h = w - w % 2, h - h % 2
        chain.append(f"[s{i}]crop={w}:{h}:{x}:{y},scale=iw/12:ih/12:flags=area,scale={w}:{h}:flags=neighbor[p{i}]")
        chain.append(f"[{last}][p{i}]overlay={x}:{y}:enable='between(t,{s['start']:.2f},{s['end']:.2f})'[o{i}]")
        last = f"o{i}"
    part = out + ".part.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", video, "-filter_complex", ";".join(chain),
                    "-map", f"[{last}]", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "14",
                    "-pix_fmt", "yuv420p", "-c:a", "copy", part], check=True)
    os.replace(part, out)


def main():
    raw, scan_json, out = sys.argv[1:4]
    if shutil.which("tesseract") is None:
        print("blur: tesseract not installed, nothing blurred (see autocut --check)", file=sys.stderr)
        print(raw)
        return
    cached = None
    if os.path.exists(scan_json) and os.path.getmtime(scan_json) >= os.path.getmtime(raw):
        cached = json.load(open(scan_json))
        if cached.get("format") != FORMAT:
            cached = None
    if cached is None:
        cached = {"format": FORMAT, "hits": scan(raw)}
        json.dump(cached, open(scan_json, "w"))
    spots = stretches(cached["hits"])
    if not spots:
        print(raw)
        return
    for line in dict.fromkeys(f"blur {', '.join(sorted(s['ips']))} at {s['start']:.1f}-{s['end']:.1f}s" for s in spots):
        print(line, file=sys.stderr)
    if not (os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(scan_json)):
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        blur(raw, spots, out)
    print(out)


if __name__ == "__main__":
    main()
