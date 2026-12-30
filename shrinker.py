#!/usr/bin/env python3
"""
shrinker.py - re-encode the big movies and TV episodes on your NAS to HEVC, overnight,
on an NVIDIA card (or the CPU), and swap each new file in only after it passes its checks.

  * finds files worth shrinking (high-bitrate H.264 / MPEG-2 / VC-1, never 4K or HDR)
  * encodes them one at a time in a nightly window with ffmpeg
  * checks every result (tracks, runtime, test playback, at least 20% smaller)
  * puts the original in a _shrink_trash folder (or deletes it, if you choose)

Docker / NAS:   see README.md - open http://<nas-ip>:8766
On a computer:  python3 shrinker.py /path/to/Movies /path/to/TV      (needs ffmpeg)
"""
import argparse
import base64
import hmac
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import engine
import plex as plexmod
import tester

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".mpg", ".mpeg",
              ".ts", ".m2ts", ".webm", ".flv", ".divx"}
LOSSLESS = {"flac", "alac", "ape", "wavpack", "tta", "truehd", "mlp"}
SKIP_DIRS = {"@eaDir", "#recycle", "#snapshot", "@Recycle", "@Recently-Snapshot",
             ".Trash", ".Trashes", "$RECYCLE.BIN", "System Volume Information",
             ".AppleDouble", ".Spotlight-V100", "ix-applications", "ix-apps",
             "_duplicates_trash", "_shrink_trash", engine.WORK_DIR}
TRASH_DIR = "_shrink_trash"
CHUNK = 1024 * 1024
FFPROBE = shutil.which("ffprobe")

# live scan status, shown in the web page while a scan runs
STATUS = {"running": False, "msg": "", "error": None}


def ext(path):
    return os.path.splitext(path)[1].lower()


def progress(msg):
    STATUS["msg"] = msg.strip()
    if sys.stdout.isatty():
        sys.stdout.write("\r\033[K" + msg)
    elif msg.endswith("\n"):
        sys.stdout.write(msg)
    sys.stdout.flush()


# ---------------------------------------------------------------- borrowed from Duplicate Finder
# (file listing, media-info cache, ffprobe parsing, TV-episode detection, trash folders)

class Cache:
    """Remembers hashes / media info / fingerprints per file (path+size+mtime)."""

    COLS = {"info"}

    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, size INTEGER,"
                        " mtime REAL, phash TEXT, fhash TEXT, info TEXT, fp BLOB)")
        self.lock = threading.Lock()
        self.pending = 0

    def get(self, f, col):
        assert col in self.COLS
        with self.lock:
            r = self.db.execute(f"SELECT {col} FROM files WHERE path=? AND size=? AND mtime=?",
                                (f["path"], f["size"], f["mtime"])).fetchone()
        return r[0] if r else None

    def put(self, f, col, val):
        assert col in self.COLS
        with self.lock:
            cur = self.db.execute(f"UPDATE files SET {col}=? WHERE path=? AND size=? AND mtime=?",
                                  (val, f["path"], f["size"], f["mtime"]))
            if cur.rowcount == 0:   # new file, or it changed -> forget old values
                self.db.execute(f"INSERT OR REPLACE INTO files (path, size, mtime, {col}) VALUES (?,?,?,?)",
                                (f["path"], f["size"], f["mtime"], val))
            self.pending += 1
            if self.pending >= 200:
                self.db.commit()
                self.pending = 0

    def close(self):
        with self.lock:
            self.db.commit()
            self.db.close()


def compute(files, col, fn, label, cache, workers, encode=lambda v: v, decode=lambda v: v,
            fresh=lambda v: True):
    """Run fn on each file in parallel, using/updating the cache. Returns {path: value}."""
    results, todo = {}, []
    for f in files:
        v = cache.get(f, col)
        v = decode(v) if v is not None else None
        if v is not None and fresh(v):
            results[f["path"]] = v
        else:
            todo.append(f)
    hits = len(results)
    if not todo:
        if files:
            progress(f"{label}: {hits} files, all from cache\n")
        return results
    errors = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fn, f): f for f in todo}
        for i, fut in enumerate(as_completed(futs), 1):
            f = futs[fut]
            try:
                v = fut.result()
            except Exception as e:          # unreadable right now - try again next scan
                errors.append(f"{f['path']} ({e})")
                continue
            results[f["path"]] = v
            cache.put(f, col, encode(v))
            if i % 5 == 0 or i == len(todo):
                progress(f"{label}: {i}/{len(todo)} new" + (f", {hits} cached" if hits else ""))
    progress(STATUS["msg"] + "\n")
    for e in errors[:20]:
        print("  ! couldn't read:", e)
    if len(errors) > 20:
        print(f"  ! ...and {len(errors) - 20} more")
    return results


def list_files(roots, exts):
    files, seen, n = [], set(), 0
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            for name in filenames:
                if name.startswith("."):
                    continue
                if exts and ext(name) not in exts:
                    continue
                path = os.path.join(dirpath, name)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if st.st_size == 0:
                    continue
                if st.st_ino:                       # skip hard links to the same file
                    key = (st.st_dev, st.st_ino)
                    if key in seen:
                        continue
                    seen.add(key)
                files.append({"root": root, "path": path, "size": st.st_size, "mtime": st.st_mtime})
                n += 1
                if n % 200 == 0:
                    progress(f"Listing files: {n}")
    progress(f"Listing files: {n}\n")
    return files


def _int(x):
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return None


INFO_VERSION = 3


def _stream_bitrate(st):
    br = _int(st.get("bit_rate"))
    if not br:                                      # MKV files keep it in a "BPS" tag
        for k, v in (st.get("tags") or {}).items():
            if k.upper().startswith("BPS"):
                br = _int(v)
                break
    return br


def _hdr(vs):
    side = [d.get("side_data_type", "") for d in vs.get("side_data_list") or []]
    if any("DOVI" in t or "Dolby Vision" in t for t in side) or \
            vs.get("codec_tag_string") in ("dvh1", "dvhe", "dva1", "dvav"):
        return "Dolby Vision"
    t = vs.get("color_transfer")
    if t == "smpte2084":
        return "HDR10"
    if t == "arib-std-b67":
        return "HLG"
    return None


def _audio_desc(st):
    codec, prof = st.get("codec_name") or "", st.get("profile") or ""
    lossless = is_lossless(codec) or "DTS-HD MA" in prof or "DTS-HD Master" in prof
    atmos = "Atmos" in prof or "DTS:X" in prof
    return {"acodec": codec, "aprofile": prof or None, "ch": st.get("channels"),
            "sr": _int(st.get("sample_rate")),
            "bits": _int(st.get("bits_per_raw_sample")) or _int(st.get("bits_per_sample")) or None,
            "lossless": lossless, "atmos": atmos, "abr": _stream_bitrate(st)}


def audio_guess(a):
    """Typical bitrate of an audio track when the file doesn't say."""
    ch = a.get("ch") or 2
    if a.get("lossless"):
        return 4_500_000 if ch >= 7 else 3_000_000 if ch >= 6 else 1_500_000
    c = a.get("acodec")
    if c == "dts":
        return 1_500_000
    if c in ("eac3", "ac3"):
        return 768_000 if a.get("atmos") else 640_000 if ch >= 6 else 256_000
    return 96_000 * max(2, ch)


AUDIO_CODEC_PTS = {"eac3": 4, "dts": 5, "ac3": 3, "aac": 2, "opus": 3, "vorbis": 2, "mp3": 1}


def audio_score(a):
    """0-99: lossless and Atmos/DTS:X count most, then channels, then codec."""
    if not a or not a.get("acodec"):
        return 0
    return (40 if a.get("lossless") else 0) + (20 if a.get("atmos") else 0) + \
        min(a.get("ch") or 2, 8) * 3 + AUDIO_CODEC_PTS.get(a["acodec"], 0)


def probe(f):
    r = subprocess.run([FFPROBE, "-v", "error", "-print_format", "json", "-show_format",
                        "-show_streams", f["path"]], capture_output=True, timeout=120)
    if r.returncode:
        return {"v": INFO_VERSION}
    d = json.loads(r.stdout or b"{}")
    fmt, streams = d.get("format", {}), d.get("streams", [])
    vs = next((s for s in streams if s.get("codec_type") == "video"
               and not s.get("disposition", {}).get("attached_pic")), None)
    auds = [_audio_desc(s) for s in streams if s.get("codec_type") == "audio"]
    au = max(auds, key=audio_score) if auds else None          # best audio track
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    if auds and not tags:
        first = next(s for s in streams if s.get("codec_type") == "audio")
        tags = {k.lower(): v for k, v in (first.get("tags") or {}).items()}
    info = {"v": INFO_VERSION, "dur": float(fmt["duration"]) if fmt.get("duration") else None,
            "br": _int(fmt.get("bit_rate"))}
    if vs:
        vbr = _stream_bitrate(vs)
        if not vbr and info["br"]:                  # total minus the audio tracks (measured or typical)
            known = sum(a["abr"] or 0 for a in auds)
            audio = known if known else sum(audio_guess(a) for a in auds)
            vbr = int(max(info["br"] - audio, info["br"] * 0.3))
        info["ab"] = max(0, (info["br"] or 0) - (vbr or 0)) if info["br"] and vbr else None
        info.update(kind="video", w=vs.get("width"), h=vs.get("height"), vcodec=vs.get("codec_name"),
                    vbr=vbr, hdr=_hdr(vs), atracks=len(auds))
    elif au:
        info["kind"] = "audio"
    if au:
        info.update({k: v for k, v in au.items() if k != "abr"})
    info["tags"] = {k: tags[k] for k in ("artist", "title", "album") if tags.get(k)}
    return info


def is_lossless(codec):
    return bool(codec) and (codec in LOSSLESS or codec.startswith("pcm_") or codec.startswith("dsd"))


SOURCES = [("remux", 7, "Remux"), ("bluray", 6, "BluRay"), ("blu ray", 6, "BluRay"), ("bdrip", 6, "BluRay"),
           ("brrip", 6, "BluRay"), ("web dl", 5, "WEB-DL"), ("webdl", 5, "WEB-DL"), ("webrip", 4, "WEBRip"),
           ("web", 5, "WEB"), ("hdtv", 3, "HDTV"), ("dvdrip", 2, "DVD"), ("dvd", 2, "DVD"),
           ("telesync", 1, "Telesync"), ("hdcam", 1, "Cam"), ("cam", 1, "Cam")]


def source_tag(path):
    """(rank, label) from release words in the file name; unknown sits in the middle."""
    name = re.sub(r"[._\-\[\]()]+", " ", os.path.basename(path).lower())
    for word, rank, label in SOURCES:
        if re.search(r"\b" + word + r"\b", name):
            return rank, label
    return 4, None


def res_class(w, h):
    w, h = w or 0, h or 0                    # go by width so letterboxed 1920x800 still counts as 1080p
    if w >= 3200 or h >= 2000:
        return 4, "4K"
    if w >= 1800 or h >= 1000:
        return 3, "1080p"
    if w >= 1200 or h >= 700:
        return 2, "720p"
    return (1, "SD") if w else (0, "")


def audio_label(a):
    ch = a.get("ch") or 0
    chl = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(ch, f"{ch}ch" if ch else "")
    names = {"truehd": "TrueHD", "eac3": "E-AC3", "ac3": "AC3", "dts": "DTS", "aac": "AAC", "flac": "FLAC",
             "opus": "Opus", "mp3": "MP3", "alac": "ALAC", "vorbis": "Vorbis"}
    c = names.get(a.get("acodec"), (a.get("acodec") or "").upper())
    prof = a.get("aprofile") or ""
    if a.get("acodec") == "dts" and ("MA" in prof or "Master" in prof):
        c = "DTS-HD MA"
    if "DTS:X" in prof:
        c += " DTS:X"
    elif a.get("atmos"):
        c += " Atmos"
    return " ".join(x for x in (chl, c) if x)


EPISODE = re.compile(r"\bs(\d{1,2})[ ._-]?e(\d{1,3})\b", re.IGNORECASE)


EPISODE_X = re.compile(r"\b(\d{1,2})x(\d{2,3})\b")


AIRDATE = re.compile(r"\b((?:19|20)\d\d)[ ._-](\d\d)[ ._-](\d\d)\b")


SEASON_DIR = re.compile(r"^(season|series|staffel|saison|temporada)[ ._-]*\d+$|^specials$", re.IGNORECASE)


def episode_tag(stem):
    """('s02e05', where the show name ends) for an episode file name, else None."""
    m = EPISODE.search(stem) or EPISODE_X.search(stem)
    if m:
        return f"s{int(m.group(1)):02d}e{int(m.group(2)):02d}", m.start()
    m = AIRDATE.search(stem)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}", m.start()
    return None


def is_episode(path):
    return episode_tag(re.sub(r"[._]", " ", os.path.splitext(os.path.basename(path))[0])) is not None


def show_name(path):
    """Show folder for a TV episode ('Show (2005)/Season 01/x.mkv' -> 'Show (2005)'), else None."""
    if not is_episode(path):
        return None
    parent = os.path.basename(os.path.dirname(path))
    return os.path.basename(os.path.dirname(os.path.dirname(path))) if SEASON_DIR.match(parent) else parent


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def unique_dest(dest):
    if not os.path.exists(dest):
        return dest
    base, e = os.path.splitext(dest)
    i = 1
    while os.path.exists(f"{base}.{i}{e}"):
        i += 1
    return f"{base}.{i}{e}"


def trash_base(path, root):
    """Where to put _duplicates_trash: on the same disk/dataset as the file, so the move is
    instant and never copies data somewhere else (e.g. into a container's own filesystem)."""
    dev = os.stat(path).st_dev
    if os.stat(root).st_dev == dev:
        return root
    d = os.path.dirname(path)          # climb to the top folder of the file's own mount
    while True:
        parent = os.path.dirname(d)
        if parent == d or os.stat(parent).st_dev != dev:
            return d
        d = parent


def find_trash(roots, max_depth=3):
    """The app's own _duplicates_trash folders under the scanned folders."""
    found = []
    for root in roots:
        base_depth = root.rstrip(os.sep).count(os.sep)
        for dirpath, dirnames, _ in os.walk(root):
            if TRASH_DIR in dirnames:
                t = os.path.join(dirpath, TRASH_DIR)
                if not os.path.islink(t):
                    found.append(t)
            if dirpath.count(os.sep) - base_depth >= max_depth - 1:
                dirnames[:] = []
            else:
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
    return sorted(set(found))


def trash_info(roots):
    dirs = []
    for t in find_trash(roots):
        files = size = 0
        for dirpath, _, filenames in os.walk(t):
            for n in filenames:
                if n in (".plexignore", ".ignore"):
                    continue
                try:
                    size += os.lstat(os.path.join(dirpath, n)).st_size
                    files += 1
                except OSError:
                    pass
        dirs.append({"path": t, "files": files, "bytes": size})
    return {"dirs": dirs, "files": sum(d["files"] for d in dirs), "bytes": sum(d["bytes"] for d in dirs)}


def empty_trash(roots):
    info = trash_info(roots)
    real_roots = [os.path.realpath(r) for r in roots]
    errors = []
    for d in info["dirs"]:
        t = d["path"]
        rt = os.path.realpath(t)
        # paranoid checks: only our own folder name, never a link, always inside a scanned folder
        if os.path.basename(t) != TRASH_DIR or os.path.islink(t) or \
                not any(rt.startswith(r.rstrip(os.sep) + os.sep) for r in real_roots):
            errors.append(f"skipped {t}")
            continue
        shutil.rmtree(t, onerror=lambda fn, path, exc: errors.append(f"{path}: {exc[1]}"))
        print(f"  emptied trash {t} ({human(d['bytes'])})", flush=True)
    left = trash_info(roots)
    return {"freed": info["bytes"] - left["bytes"], "files": info["files"] - left["files"],
            "errors": errors[:50]}


def hide_from_media_servers(trash):
    """Stop Plex (.plexignore) and Jellyfin/Emby (.ignore) from adding trashed files back."""
    for name, text in ((".plexignore", "*\n*/*\n*/*/*\n*/*/*/*\n"), (".ignore", "")):
        p = os.path.join(trash, name)
        if not os.path.exists(p):
            try:
                with open(p, "w") as f:
                    f.write(text)
            except OSError:
                pass


# ---------------------------------------------------------------- library

def library_entry(f, info):
    """Compact per-video record for the page."""
    return {"p": f["path"], "s": f["size"], "d": info.get("dur"), "w": info.get("w"), "h": info.get("h"),
            "c": info.get("vcodec"), "vb": info.get("vbr") or info.get("br"), "ab": info.get("ab"),
            "hdr": info.get("hdr"), "a": audio_label(info) if info.get("acodec") else "",
            "src": source_tag(f["path"])[1], "show": show_name(f["path"])}


def run_scan(roots, a):
    t0 = time.time()
    cache = Cache(os.path.join(a.out, "shrinker_cache.sqlite"))
    try:
        files = list_files(roots, VIDEO_EXTS)
        infos = compute(files, "info", probe, "Media info   ", cache, a.workers * 2,
                        encode=json.dumps, decode=json.loads,
                        fresh=lambda v: isinstance(v, dict) and v.get("v") == INFO_VERSION) if FFPROBE else {}
    finally:
        cache.close()
    library = [library_entry(f, infos.get(f["path"]) or {}) for f in files]
    progress(f"Done in {time.time() - t0:.0f}s - {len(library)} videos\n")
    return {"scanned": time.strftime("%Y-%m-%d %H:%M"), "scanned_ts": time.time(), "library": library}, infos


def save(state, path):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {"library": [], "scanned": None}
    state["library"] = [x for x in state.get("library", []) if os.path.exists(x["p"])]
    return state


# ---------------------------------------------------------------- web UI

PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Shrinker</title>
<style>
 :root{--bg:#f6f7f9;--card:#fff;--ink:#1d2330;--dim:#6b7280;--line:#e5e7eb;--accent:#2563eb;--red:#dc2626;--green:#047857}
 *{box-sizing:border-box} body{margin:0;font:14px/1.45 -apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--ink)}
 header{position:sticky;top:0;z-index:5;background:var(--card);border-bottom:1px solid var(--line);padding:14px 22px}
 h1{font-size:18px;margin:0} .top{display:flex;align-items:center;gap:14px;flex-wrap:wrap} .stats{color:var(--dim)}
 .scan{margin-left:auto;display:flex;align-items:center;gap:10px;font-size:13px;color:var(--dim)} #scaninfo.run{color:var(--accent);font-weight:600}
 .spin{display:inline-block;width:10px;height:10px;border:2px solid var(--accent);border-right-color:transparent;border-radius:50%;animation:sp .8s linear infinite;margin-right:6px;vertical-align:-1px} @keyframes sp{to{transform:rotate(360deg)}}
 .bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
 button,select{font:inherit;padding:6px 11px;border-radius:7px;border:1px solid var(--line);background:#fff;cursor:pointer;color:var(--ink)}
 button:hover{border-color:#c7cbd3} button:disabled{opacity:.5;cursor:default} button.primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
 input[type=search]{font:inherit;padding:6px 10px;border:1px solid var(--line);border-radius:7px;min-width:240px}
 .chip{border-radius:999px;padding:5px 12px} .chip.on{background:var(--ink);color:#fff;border-color:var(--ink)} .lbl{color:var(--dim);font-size:13px}
 main{padding:18px 22px;max-width:1350px}
 .card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:12px}
 .sub{color:var(--dim);font-size:13px;margin-top:4px} .warn{color:#92400e}
 .srow{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;flex-wrap:wrap} .sbtns{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
 .big2{font-size:17px;font-weight:700} .pbar{height:8px;border-radius:4px;background:#eee;overflow:hidden;margin:10px 0 4px} .pbar span{display:block;height:100%;background:var(--accent);transition:width .5s}
 .sgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px 22px;margin:12px 0}
 .sgrid label{display:block;font-size:13px} .sgrid .h{font-weight:600;margin-bottom:4px} .sgrid .d{color:var(--dim);font-size:12px;margin-top:3px}
 .sgrid input[type=number]{font:inherit;width:70px;padding:4px 6px;border:1px solid var(--line);border-radius:6px}
 .ltab{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
 .lrow{display:grid;grid-template-columns:1fr 110px 110px 130px;gap:10px;padding:8px 14px;border-top:1px solid #f1f2f4;align-items:center}
 .lrow.head{border-top:0;background:#fafbfc;font-size:12px;color:var(--dim);font-weight:600} .num{text-align:right;font-size:13px}
 .qrow{display:grid;grid-template-columns:1fr 210px 150px;gap:10px;padding:8px 14px;border-top:1px solid #f1f2f4;align-items:center}
 .name{font-weight:600;word-break:break-all} .dir{color:var(--dim);font-size:12px;word-break:break-all} .info{font-size:12px;color:#374151;margin-top:2px}
 .muted{color:var(--dim)} .save{color:var(--green);font-weight:700}
 .st{font-size:11px;font-weight:600;padding:2px 8px;border-radius:999px;margin-left:6px}
 .st-queued{background:#f3f4f6;color:#374151} .st-running{background:#dbeafe;color:#1e40af} .st-done{background:#d1fae5;color:#065f46}
 .st-failed{background:#fee2e2;color:#991b1b} .st-skipped,.st-cancelled{background:#fef3c7;color:#92400e} .msg{font-size:12px;color:var(--dim);margin-top:2px}
 .small{padding:3px 9px;font-size:12px} h3{font-size:14px;margin:18px 0 8px} .empty{padding:50px;text-align:center;color:var(--dim)}
 #trash{border-color:#fca5a5;color:var(--red)} #trash:hover{background:#fef2f2}
 .tcard{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:12px}
 .frames{display:grid;grid-template-columns:repeat(auto-fill,minmax(520px,1fr));gap:12px;margin-top:12px}
 .pair{display:grid;grid-template-columns:1fr 1fr;gap:4px;cursor:zoom-in} .pair figure{margin:0;position:relative}
 .pair img{width:100%;display:block;border-radius:4px;background:#000;aspect-ratio:16/9;object-fit:contain}
 .pair figcaption{position:absolute;left:6px;top:6px;background:rgba(0,0,0,.65);color:#fff;font-size:11px;padding:1px 6px;border-radius:4px}
 .good{color:var(--green);font-weight:700} .meh{color:#92400e;font-weight:700} .bad{color:var(--red);font-weight:700}
 #viewer{position:fixed;inset:0;background:rgba(0,0,0,.92);z-index:20;display:none;flex-direction:column}
 #viewer .vbar{display:flex;gap:8px;align-items:center;padding:10px 14px;color:#fff;flex-wrap:wrap} #viewer .vbar .lbl{color:#cbd5e1}
 #viewer .vbar button{background:#1f2937;color:#fff;border-color:#374151} #viewer .vbar button.on{background:var(--accent);border-color:var(--accent)}
 #viewer .vimg{flex:1;overflow:auto;display:flex;align-items:center;justify-content:center} #viewer img{max-width:100%;max-height:100%}
 #viewer.actual .vimg{display:block} #viewer.actual img{max-width:none;max-height:none}
 .plexres{font-size:12px;margin-top:6px;white-space:pre-wrap}
 #log{white-space:pre-wrap;font:12px ui-monospace,Menlo,monospace;background:#111827;color:#d1d5db;padding:10px 14px;border-radius:8px;display:none;margin-bottom:12px}
 @media (max-width:720px){.lrow{grid-template-columns:1fr 80px 70px}.lrow>:nth-child(3){display:none}.qrow{grid-template-columns:1fr 110px}.qrow>:nth-child(2){display:none}}
</style></head><body>
<header><div class="top"><h1>Shrinker</h1><div class="stats" id="stats">Loading…</div>
 <div class="scan"><span id="scaninfo"></span><button id="trash" onclick="emptyTrash()" style="display:none"></button><button id="scanbtn" onclick="scan()">Scan now</button></div></div></header>
<main>
 <div id="log"></div>
 <div id="sh-status" class="card"><div class="empty">Loading…</div></div>
 <div id="sh-settings" class="card" style="display:none"></div>
 <div id="tests"></div>
 <div id="sh-queue"></div>
 <h3 id="sh-ctitle">Files that match your rules</h3>
 <div class="bar" style="margin-bottom:10px">
  <select id="sht" onchange="renderCands(true)"><option value="all">Movies + TV</option><option value="movie">Movies only</option><option value="tv">TV only</option></select>
  <input type="search" id="shf" placeholder="Filter by name or folder…" oninput="renderCands(true)">
  <button id="sh-addall" onclick="addAll()">Add all to queue</button>
  <span class="lbl" id="sh-csub"></span>
 </div>
 <div id="sh-cands"></div>
</main>
<div id="viewer"><div class="vbar"><b id="vtitle"></b><button id="vb-o" onclick="flip('o')">Original</button><button id="vb-n" onclick="flip('n')">New</button>
 <span class="lbl">Space or ←/→ flips · click the picture for actual size</span><span style="flex:1"></span><button onclick="vstep(-1)">‹ Prev</button><button onclick="vstep(1)">Next ›</button><button onclick="closeV()">✕ Close</button></div>
 <div class="vimg" onclick="$('viewer').classList.toggle('actual')"><img id="vimg"></div></div>
<script>
const $=id=>document.getElementById(id);
const human=n=>{const u=["B","KB","MB","GB","TB"];let i=0;n=n||0;while(n>=1024&&i<4){n/=1024;i++}return (i?n.toFixed(1):n)+" "+u[i]};
const esc=s=>String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const CODEC={h264:"H.264",hevc:"HEVC",av1:"AV1",vp9:"VP9",mpeg4:"MPEG-4",mpeg2video:"MPEG-2",vc1:"VC-1"};
const codec=c=>c?(CODEC[c]||c.toUpperCase()):"";
const dur=s=>{s=Math.round(s);const h=Math.floor(s/3600),m=Math.floor(s/60)%60,x=String(s%60).padStart(2,"0");return h?`${h}h ${String(m).padStart(2,"0")}m`:`${m}:${x}`};
const br=b=>b>=1e6?(b/1e6).toFixed(1)+" Mbps":Math.round(b/1000)+" kbps";
const bn=p=>p.slice(Math.max(p.lastIndexOf("/"),p.lastIndexOf("\\"))+1),dn=p=>p.slice(0,Math.max(p.lastIndexOf("/"),p.lastIndexOf("\\")));
const post=async(u,b)=>(await fetch(u,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(b||{})})).json();
const GiB=1073741824,TARGET={4:16e6,3:6e6,2:3e6,1:1.5e6},RESL={4:"4K",3:"1080p",2:"720p",1:"SD",0:"?"};
const resc=(w,h)=>{w=w||0;h=h||0;return w>=3200||h>=2000?4:w>=1800||h>=1000?3:w>=1200||h>=700?2:w?1:0};

let tests=[],sh=null,lib=null,showSet=false,qf="queued",candKey="",shDone=-1,scanned=null,cands=[],trash={files:0,bytes:0,dirs:[]};
async function load(){try{sh=await (await fetch("/api/shrink")).json();tests=await (await fetch("/api/tests")).json()}catch(e){return}
 const sc=sh.scan;if(sh.done!==shDone||sc.scanned!==scanned){if(shDone>=0||scanned!==null)lib=null;if(sh.done!==shDone)loadTrash();shDone=sh.done;scanned=sc.scanned}
 if(!lib&&!sc.running)lib=await (await fetch("/api/library")).json();
 const i=$("scaninfo");i.className=sc.running?"run":"";
 i.innerHTML=sc.running?`<span class="spin"></span>Scanning… ${esc(sc.msg||"")}`:sc.error?"Scan failed: "+esc(sc.error):sc.scanned?"Last scan "+esc(sc.scanned):"Not scanned yet";
 $("scanbtn").disabled=!!sc.running;
 render()}
async function scan(){await post("/api/scan");load()}
async function loadTrash(){try{trash=await (await fetch("/api/trash")).json()}catch(e){return}
 const b=$("trash");b.style.display=trash.files?"":"none";b.textContent=`🗑 Empty trash (${trash.files} files · ${human(trash.bytes)})`}
async function emptyTrash(){
 if(!confirm(`Permanently delete the ${trash.files} replaced originals (${human(trash.bytes)}) in:\n${trash.dirs.map(d=>"  "+d.path).join("\n")}\n\nThis can't be undone. Watch a few of the new files first if you haven't.`))return;
 const b=$("trash");b.disabled=true;b.textContent="Emptying…";const r=await post("/api/trash/empty",{confirm:true});b.disabled=false;
 const log=$("log");log.style.display="block";
 log.textContent=`Trash emptied: ${r.files} files, ${human(r.freed)} freed.`+(r.errors&&r.errors.length?"\n"+r.errors.join("\n"):"")+"\n(If the dataset has ZFS snapshots, the space comes back as those snapshots expire.)";
 loadTrash()}

function whyNot(x,s){const rc=resc(x.w,x.h);if(!rc||!x.vb)return "no info";if(x.hdr)return x.hdr;if(rc==4)return "4K";if(rc==1)return "SD";
 if(["hevc","av1","vp9"].includes(x.c))return "already "+codec(x.c);if(x.vb<(rc==3?s.min_mbps_1080:s.min_mbps_720)*1e6)return "low bitrate";return null}
function estimate(x,s){const rc=resc(x.w,x.h),d=x.d||0,ceil=(rc==3?s.ceiling_gb_1080:s.ceiling_gb_720)*GiB*d/7200;
 const guess=(TARGET[rc]*Math.pow(1.12,23-s.cq)+(x.ab||0))*d/8,after=Math.min(ceil,guess);return {after,save:Math.max(0,x.s-after)}}

function render(){if(!sh)return;
 const s=sh.settings,c=sh.current,jobs=sh.jobs,n={queued:0};
 jobs.forEach(j=>{if(j.status=="queued"||j.status=="running")n.queued++});
 $("stats").textContent=(lib?`${lib.length} videos · ${human(lib.reduce((t,x)=>t+x.s,0))} · `:"")+`${n.queued} queued · ${human(sh.saved)} saved`;
 let h='<div class="srow"><div>';
 if(c)h+=`<div class="big2">${esc(c.phase)}</div><div class="name" style="margin-top:4px">${esc(bn(c.path))}</div>`;
 else h+=`<div class="big2 ${sh.encoder_ok?"":"warn"}">${esc(sh.waiting)}</div>`;
 h+=`</div><div class="sbtns"><button onclick="setPause(${!s.paused})">${s.paused?"▶ Resume":"⏸ Pause"}</button>`+
  (c?'<button onclick="stopCur()">Stop this file</button>':"")+`<button onclick="toggleSet()">⚙ Settings</button></div></div>`;
 if(c)h+=`<div class="pbar"><span style="width:${c.pct}%"></span></div><div class="sub">${c.pct}%`+(c.fps&&c.fps!="0.00"?` · ${esc(c.fps)} fps`:"")+
  (c.paused_for?` · <b class="meh">paused while Plex transcodes for ${esc(c.paused_for)}</b>`:"")+(c.speed&&c.speed!="N/A"&&!c.paused_for?` · ${esc(c.speed)} realtime`:"")+(c.eta?` · about ${dur(c.eta)} left in this step`:"")+` · started ${new Date(c.started*1000).toLocaleTimeString([],{hour:"numeric",minute:"2-digit"})}</div>`;
 h+=`<div class="sub" style="margin-top:8px">Encoder: ${esc(sh.encoder)} · ${s.schedule_on&&s.start_hour!=s.end_hour?`runs ${s.start_hour}:00–${s.end_hour}:00`:"runs any time"} (NAS clock: ${esc(sh.now)} ${esc(sh.tz)})`+
  `${s.auto_queue?" · new matching files are queued automatically":""} · originals ${s.originals=="trash"?"go to _shrink_trash":"are deleted"} · saved so far: <b>${human(sh.saved)}</b> on ${sh.done} files</div>`;
 const px=sh.plex||{};
 h+=`<div class="sub">Plex: `+(!px.configured?`not connected (add it in ⚙ Settings so files being watched are left alone)`:!px.ok?`<span class="warn">${esc(px.error||"not reachable")}</span> — encoding carries on without it`:
  `connected to ${esc(px.name)} · `+(px.playing.length?`watching now: ${px.playing.map(esc).join(", ")}`:"nobody watching")+(px.transcoding.length?` · <b class="meh">transcoding</b>`:"")+
  (px.maps&&px.maps.length?"":` · <span class="warn">couldn't match Plex's paths to the library yet</span>`))+`</div>`;
 if(sh.nvenc_error&&s.encoder!="x265")h+=`<div class="sub warn">NVIDIA encoder not available: ${esc(sh.nvenc_error)}</div>`;
 $("sh-status").innerHTML=h;
 renderTests();renderQueue();renderCands(false)}
async function setPause(p){await post("/api/shrink/settings",{settings:{paused:p}});load()}
async function stopCur(){if(!confirm("Stop encoding this file? The original stays as it is."))return;await post("/api/shrink/cancel");load()}

const SETF=[["cq","Quality (CQ)","Lower is better and bigger. 22–23 looks like the Blu-ray; 24–26 saves more but softens grain."],
 ["min_mbps_1080","Only re-encode 1080p above (Mbps)","Video bitrate. Files below this are already compressed and stay as they are."],
 ["min_mbps_720","Only re-encode 720p above (Mbps)",""],
 ["ceiling_gb_1080","1080p size ceiling (GB per 2 hours)","Scaled to the runtime, so a 45-minute episode gets 3.75 GB. Over it: lossless audio becomes E-AC3, then the video is squeezed to fit."],
 ["ceiling_gb_720","720p size ceiling (GB per 2 hours)",""],
 ["eac3_kbps","E-AC3 bitrate for converted audio (kbps)","Only used for files over their ceiling. 640 sounds great for 5.1."],
 ["min_free_gb","Always keep this much free on the pool (GB)","The queue waits instead of filling the pool."]];
function toggleSet(){showSet=!showSet;const el=$("sh-settings");el.style.display=showSet?"":"none";if(!showSet)return;const s=sh.settings;
 el.innerHTML=`<div class="big2">Settings</div><div class="sgrid">`+SETF.map(([k,l,d])=>`<label><div class="h">${l}</div><input type="number" id="set-${k}" value="${s[k]}">${d?`<div class="d">${d}</div>`:""}</label>`).join("")+
  `<label><div class="h"><input type="checkbox" id="set-schedule_on" ${s.schedule_on?"checked":""}> Only run between</div><input type="number" id="set-start_hour" min="0" max="23" value="${s.start_hour}">:00 and <input type="number" id="set-end_hour" min="0" max="23" value="${s.end_hour}">:00<div class="d">Uses the NAS clock (${esc(sh.now)} ${esc(sh.tz)} now). A file that's still encoding when the window closes is finished first.</div></label>`+
  `<label><div class="h"><input type="checkbox" id="set-auto_queue" ${s.auto_queue?"checked":""}> Queue new matching files automatically</div><div class="d">After every scan (twice a day), files that match the rules join the queue by themselves. Files that were kept or failed before aren't added again.</div></label>`+
  `<label><div class="h">After a successful re-encode, the original</div><select id="set-originals"><option value="trash">goes to _shrink_trash (safe)</option><option value="delete">is deleted</option></select><div class="d">Trash keeps using space until you empty it (button at the top).</div></label>`+
  `<label><div class="h">Encoder</div><select id="set-encoder"><option value="auto">Auto (NVIDIA if it works, else CPU)</option><option value="nvenc">NVIDIA GPU only</option><option value="x265">CPU (x265, slow but smallest files)</option></select><div class="d">Saving this also re-checks the GPU.</div></label>`+
  `</div><div class="big2" style="margin-top:6px">Plex</div><div class="sgrid">`+
  `<label><div class="h">Plex address</div><input type="search" id="set-plex_url" style="min-width:260px" placeholder="http://192.168.1.10:32400" value="${esc(s.plex_url||"")}"><div class="d">Your NAS's IP and port 32400.</div></label>`+
  `<label><div class="h">Plex token</div><input type="password" id="set-plex_token" style="font:inherit;padding:6px 10px;border:1px solid var(--line);border-radius:7px;min-width:260px" placeholder="${s.plex_token_set?"saved — leave blank to keep":"paste your token"}">`+
  `<div class="d">In Plex Web: open any movie › ⋯ › Get Info › View XML. The token is the part after <code>X-Plex-Token=</code> in the address bar.</div></label>`+
  `<label><div class="h"><input type="checkbox" id="set-plex_wait_playing" ${s.plex_wait_playing?"checked":""}> Leave files alone while someone watches them</div><div class="d">They're postponed, and a finished file is only swapped in once playback stops.</div></label>`+
  `<label><div class="h"><input type="checkbox" id="set-plex_pause_transcode" ${s.plex_pause_transcode?"checked":""}> Pause while Plex is transcoding video</div><div class="d">Frees the GPU for Plex. The encode resumes where it left off.</div></label>`+
  `<label><div class="h"><input type="checkbox" id="set-plex_scan" ${s.plex_scan?"checked":""}> Tell Plex to rescan the folder after each swap</div><div class="d">The new file shows up in Plex right away.</div></label>`+
  `<div><button onclick="plexTest()">Test Plex connection</button><div class="plexres" id="plexres"></div></div>`+
  `</div><button class="primary" onclick="saveSet()">Save settings</button> <button onclick="toggleSet()">Close</button> <span class="lbl" id="set-msg"></span>`;
 $("set-originals").value=s.originals;$("set-encoder").value=s.encoder}
async function plexTest(){const r=$("plexres");r.textContent="Connecting…";
 const res=await post("/api/plex/test",{url:$("set-plex_url").value,token:$("set-plex_token").value});
 if(!res.ok){r.innerHTML=`<span class="bad">✗ ${esc(res.error)}</span>`;return}
 r.innerHTML=`<span class="good">✓ Connected to ${esc(res.name)}</span> (Plex ${esc(res.version||"")})\n`+res.libraries.map(l=>`${esc(l.title)}: ${l.locations.map(esc).join(", ")}`).join("\n")+"\n"+
  (res.maps.length?"Path matching: "+res.maps.map(m=>`${esc(m.plex)} ↔ ${esc(m.ours)}`).join(", "):`<span class="warn">Couldn't match Plex's files to the library yet. Run a scan first; if it still fails, the two apps may be looking at different folders.</span>`)+
  "\nSave settings to start using it."}
async function saveSet(){const n={schedule_on:$("set-schedule_on").checked,auto_queue:$("set-auto_queue").checked,
 plex_url:$("set-plex_url").value,plex_token:$("set-plex_token").value,plex_wait_playing:$("set-plex_wait_playing").checked,
 plex_pause_transcode:$("set-plex_pause_transcode").checked,plex_scan:$("set-plex_scan").checked,originals:$("set-originals").value,encoder:$("set-encoder").value};
 for(const k of [...SETF.map(f=>f[0]),"start_hour","end_hour"])n[k]=$("set-"+k).value;
 sh.settings=await post("/api/shrink/settings",{settings:n});$("set-msg").textContent="Saved.";candKey="";load()}

const STL={queued:"queued",running:"encoding",done:"done",failed:"failed",skipped:"kept original",cancelled:"stopped"};
function renderQueue(){const jobs=sh.jobs,grp=j=>j.status=="queued"||j.status=="running"?"queued":j.status=="done"?"done":"other";
 const n={queued:0,done:0,other:0};jobs.forEach(j=>n[grp(j)]++);
 if(!jobs.length){$("sh-queue").innerHTML="";return}
 const list=jobs.filter(j=>grp(j)==qf);
 list.sort(qf=="queued"?(a,b)=>(b.status=="running")-(a.status=="running")||b.before-a.before:(a,b)=>(b.finished||0)-(a.finished||0));
 const L={queued:"Queue",done:"Done",other:"Kept / failed"};
 let h=`<div class="bar" style="margin-bottom:8px">${Object.keys(L).map(k=>`<button class="chip ${qf==k?"on":""}" onclick="qf='${k}';renderQueue()">${L[k]} · ${n[k]}</button>`).join("")}`+
  (list.some(j=>j.status!="running")?`<button class="small" onclick="clearQ('${qf}')">${qf=="queued"?"Empty the queue":"Clear this list"}</button>`:"")+
  (qf=="other"&&list.some(j=>j.status=="failed"||j.status=="cancelled")?`<button class="small" onclick="retryAll()">Retry failed</button>`:"")+`</div>`;
 h+=`<div class="ltab">`+list.slice(0,500).map(j=>{const p=j.newpath||j.path;
  const sz=j.after?`${human(j.before)} → <b>${human(j.after)}</b> <span class="save">−${human(j.before-j.after)}</span>`:human(j.before||0);
  const act=j.status=="queued"?`<button class="small" onclick='testFile(${JSON.stringify(j.path).replace(/'/g,"&#39;")})'>Test</button> <button class="small" onclick="rmJob(${j.id})">Remove</button>`:j.status=="running"?"":
   (j.status!="done"?`<button class="small" onclick="retryJob(${j.id})">Retry</button> `:"")+`<button class="small" onclick="rmJob(${j.id})">✕</button>`;
  return `<div class="qrow"><div><span class="name">${esc(bn(p))}</span><span class="st st-${j.status}">${STL[j.status]||j.status}</span><div class="dir">${esc(dn(p))}</div>${j.msg?`<div class="msg">${esc(j.msg)}</div>`:""}</div>`+
   `<div class="num">${sz}</div><div class="num">${act}</div></div>`}).join("")+
  (list.length>500?`<div class="empty">Showing 500 of ${list.length}.</div>`:"")+(list.length?"":`<div class="empty">Nothing here.</div>`)+`</div>`;
 $("sh-queue").innerHTML=h}
async function rmJob(id){await post("/api/shrink/remove",{ids:[id]});load()}
async function retryJob(id){await post("/api/shrink/retry",{ids:[id]});load()}
async function retryAll(){await post("/api/shrink/retry",{ids:sh.jobs.filter(j=>["failed","cancelled"].includes(j.status)).map(j=>j.id)});load()}
async function clearQ(w){if(w=="queued"&&!confirm("Remove every waiting file from the queue?"))return;await post("/api/shrink/clear",{which:w});load()}

function renderCands(force){if(!sh)return;const s=sh.settings;
 if(!lib){$("sh-cands").innerHTML=`<div class="ltab"><div class="empty">${sh.scan.running?"Scanning your library — the list appears when it's done.":"Loading…"}</div></div>`;return}
 const key=JSON.stringify([s,sh.jobs.length,sh.done,lib.length,$("sht").value,$("shf").value]);if(!force&&key==candKey)return;candKey=key;
 const used=new Set(sh.jobs.map(j=>j.path)),t=$("sht").value,q=$("shf").value.toLowerCase();
 cands=lib.filter(x=>!used.has(x.p)&&!whyNot(x,s)&&(t=="all"||(t=="tv")==!!x.show)&&(!q||x.p.toLowerCase().includes(q)))
  .map(x=>Object.assign({},x,{e:estimate(x,s)})).sort((a,b)=>b.s-a.s);
 const save=cands.reduce((n,x)=>n+x.e.save,0);
 $("sh-ctitle").textContent=`Files that match your rules · ${cands.length}`;
 $("sh-csub").textContent=cands.length?`≈ ${human(save)} could be saved (rough guess)`:"";
 $("sh-addall").disabled=!cands.length;$("sh-addall").textContent=`Add ${cands.length>1?"all "+cands.length:cands.length?"it":"all"} to queue`;
 $("sh-cands").innerHTML=`<div class="ltab"><div class="lrow head"><div>File (biggest first, the order they'll run)</div><div class="num">Size</div><div class="num">Guess after</div><div class="num"></div></div>`+
  cands.slice(0,300).map((x,i)=>{const rc=resc(x.w,x.h);
   const info=[`<b>${RESL[rc]}</b>`,codec(x.c),x.vb?br(x.vb):"",x.d?dur(x.d):"",esc(x.a||""),esc(x.src||"")].filter(Boolean).join(" · ");
   return `<div class="lrow"><div><div class="name">${esc(bn(x.p))}</div><div class="dir">${esc(dn(x.p))}</div><div class="info">${info}</div></div>`+
    `<div class="num">${human(x.s)}</div><div class="num muted">${human(x.e.after)}</div><div class="num"><button class="small" onclick="testFile(cands[${i}].p)">Test</button> <button class="small" onclick="addOne(${i})">Add</button></div></div>`}).join("")+
  (cands.length>300?`<div class="empty">Showing the 300 biggest — "Add all" adds all ${cands.length}.</div>`:"")+
  (cands.length?"":`<div class="empty">${lib.length?"Nothing left that matches the rules.":"No videos found yet — check the folders in the compose file, then Scan now."}</div>`)+`</div>`}
async function addOne(i){await post("/api/shrink/add",{paths:[cands[i].p]});load()}
async function addAll(){const s=sh.settings;
 if(!confirm(`Add ${cands.length} files to the queue?\n\nThey run one at a time, biggest first`+(s.schedule_on&&s.start_hour!=s.end_hour?`, between ${s.start_hour}:00 and ${s.end_hour}:00.`:".")+
  `\nEach new file is checked before it replaces the original, and originals ${s.originals=="trash"?"go to _shrink_trash":"are deleted"}.`))return;
 await post("/api/shrink/add",{paths:cands.map(x=>x.p)});load()}

// ------------------------------------------------------------ test encodes
async function testFile(p){const cq=prompt(`Test a 90-second sample of\n${bn(p)}\n\nQuality (CQ) to try — lower is better and bigger:`,sh.settings.cq);if(cq===null)return;
 await post("/api/test",{path:p,cq:+cq||sh.settings.cq});load();window.scrollTo({top:0,behavior:"smooth"})}
async function delTest(id){await post("/api/test/delete",{id});load()}
async function addTested(p){await post("/api/shrink/add",{paths:[p]});load()}
const tclock=s=>{s=Math.round(s);return `${Math.floor(s/3600)}:${String(Math.floor(s/60)%60).padStart(2,"0")}:${String(s%60).padStart(2,"0")}`};
let testKey="";
function renderTests(){const el=$("tests");const key=JSON.stringify([tests,sh.jobs.map(j=>j.path+j.status)]);if(key==testKey)return;testKey=key;
 if(!tests.length){el.innerHTML="";return}
 el.innerHTML=`<h3 style="margin-top:4px">Test encodes</h3>`+tests.map(t=>{
  let h=`<div class="tcard"><div class="srow"><div><span class="name">${esc(bn(t.path))}</span> <span class="lbl">· CQ ${t.cq}${t.encoder?" · "+(t.encoder=="nvenc"?"NVIDIA":"CPU x265"):""}</span></div><div class="sbtns">`+
   (t.status=="done"?`<a href="/tests/${t.id}/orig.mkv"><button class="small">⬇ Original clip</button></a><a href="/tests/${t.id}/new.mkv"><button class="small">⬇ New clip</button></a>`+
    (sh.jobs.some(j=>j.path==t.path&&j.status!="failed")?"":`<button class="small" onclick='addTested(${JSON.stringify(t.path).replace(/'/g,"&#39;")})'>Add to queue</button>`):"")+
   (t.status!="running"?`<button class="small" onclick="delTest('${t.id}')">✕</button>`:"")+`</div></div>`;
  if(t.status=="queued"||t.status=="running")h+=`<div class="pbar"><span style="width:${t.pct||0}%"></span></div><div class="sub">${esc(t.phase||"Waiting")} · ${t.pct||0}%</div>`;
  if(t.status=="failed")h+=`<div class="sub bad">Test failed: ${esc(t.error||"")}</div>`;
  if(t.status=="done"){const cls=t.score==null?"":t.verdict=="looks the same"||t.verdict=="very close"?"good":t.verdict.startsWith("close")?"meh":"bad";
   h+=`<div class="sub">Sample: ${Math.round(t.clip)} s from ${tclock(t.start)} · video ${br(t.vbr_orig)} → <b>${br(t.vbr_new)}</b>`+
    ` · whole file ≈ ${human(t.size)} → <b>${human(t.projected)}</b>`+(t.ceiling?(t.projected>t.ceiling?` <span class="meh">(over the ${human(t.ceiling)} ceiling, so the real run would squeeze it to fit)</span>`:` (under the ${human(t.ceiling)} ceiling)`):"")+
    (t.score!=null?` · ${t.metric} <span class="${cls}">${t.metric=="VMAF"?t.score.toFixed(1):t.score.toFixed(4)} — ${esc(t.verdict)}</span>`:"")+`</div>`+
    `<div class="frames">`+(t.frames||[]).map((f,i)=>`<div class="pair" onclick="openV('${t.id}',${i})"><figure><img loading="lazy" src="/tests/${t.id}/${f.o}"><figcaption>Original · ${tclock(f.at)}</figcaption></figure>`+
     `<figure><img loading="lazy" src="/tests/${t.id}/${f.n}"><figcaption>New</figcaption></figure></div>`).join("")+`</div>`}
  return h+`</div>`}).join("")}
let V={t:null,i:0,k:"o"};
function openV(id,i){V={t:tests.find(t=>t.id==id),i,k:"o"};$("viewer").style.display="flex";$("viewer").classList.remove("actual");showV()}
function showV(){const f=V.t.frames[V.i];$("vimg").src=`/tests/${V.t.id}/${f[V.k]}`;$("vtitle").textContent=`${bn(V.t.path)} · ${tclock(f.at)} · ${V.k=="o"?"ORIGINAL":"NEW (CQ "+V.t.cq+")"}`;
 $("vb-o").classList.toggle("on",V.k=="o");$("vb-n").classList.toggle("on",V.k=="n")}
function flip(k){V.k=k||(V.k=="o"?"n":"o");showV()}
function vstep(d){V.i=(V.i+d+V.t.frames.length)%V.t.frames.length;showV()}
function closeV(){$("viewer").style.display="none"}
document.addEventListener("keydown",e=>{if($("viewer").style.display!="flex")return;
 if(e.key==" "||e.key=="ArrowLeft"||e.key=="ArrowRight"){e.preventDefault();flip()}else if(e.key=="Escape")closeV();else if(e.key=="ArrowDown")vstep(1);else if(e.key=="ArrowUp")vstep(-1)});

load();loadTrash();setInterval(load,3000);
</script></body></html>"""


def serve(state, a, roots):
    lock = threading.Lock()
    state_path = os.path.join(a.out, "library.json")

    def replaced(old, new):
        """A job swapped in a new file: update the library list."""
        try:
            st = os.stat(new)
        except OSError:
            return
        f = {"path": new, "size": st.st_size, "mtime": st.st_mtime}
        info = probe(f) if FFPROBE else {}
        with lock:
            lib = state.get("library") or []
            state["library"] = [x for x in lib if x["p"] not in (old, new)] + [library_entry(f, info)]
            save(state, state_path)

    shrinker = engine.Shrinker(sys.modules[__name__], roots, a.out, replaced)

    def library_paths():
        with lock:
            return [x["p"] for x in state.get("library", [])]

    plex = plexmod.Plex(lambda: shrinker.settings, library_paths)
    shrinker.plex = plex
    tests = tester.Tester(shrinker, a.out)

    def start_scan():
        if STATUS["running"]:
            return False
        STATUS.update(running=True, error=None, msg="starting")

        def job():
            try:
                new, infos = run_scan(roots, a)
                with lock:
                    state.clear()
                    state.update(new)
                    save(state, state_path)
                s = shrinker.settings
                if s["auto_queue"]:
                    known = shrinker.known_paths()
                    paths = [p for p, i in sorted(infos.items()) if p not in known
                             and not engine.rule_check(i, s, res_class)]
                    if paths:
                        print(f"  auto-queue: {shrinker.add(paths)['added']} new files", flush=True)
            except Exception as e:
                STATUS["error"] = str(e)
                traceback.print_exc()
            finally:
                STATUS["running"] = False

        threading.Thread(target=job, daemon=True).start()
        return True

    def rescans():
        """Rescan twice a day, so new downloads show up (and get queued, if auto-queue is on)."""
        while True:
            if time.time() - (state.get("scanned_ts") or 0) > 12 * 3600:
                start_scan()
            time.sleep(600)

    def status():
        return dict(STATUS, scanned=state.get("scanned"))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, code, body, ctype="application/json"):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def authed(self):
            if not a.password:
                return True
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                try:
                    user, given = base64.b64decode(h[6:]).decode().split(":", 1)
                    if hmac.compare_digest(given, a.password) and \
                            (not a.username or hmac.compare_digest(user, a.username)):
                        return True
                except Exception:
                    pass
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Shrinker"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def do_GET(self):
            if not self.authed():
                return
            path = self.path.split("?")[0]
            if path == "/":
                self.send(200, PAGE, "text/html")
            elif path == "/api/shrink":
                self.send(200, json.dumps(dict(shrinker.snapshot(), scan=status())))
            elif path == "/api/library":
                with lock:
                    self.send(200, json.dumps(state.get("library", [])))
            elif path == "/api/trash":
                self.send(200, json.dumps(trash_info(roots)))
            elif path == "/api/tests":
                self.send(200, json.dumps(tests.list()))
            elif path.startswith("/tests/"):
                parts = path.split("/")
                f = tests.file(parts[2], parts[3]) if len(parts) == 4 else None
                if not f:
                    return self.send(404, "{}")
                self.send_file(f)
            else:
                self.send(404, "{}")

        def send_file(self, f):
            size = os.path.getsize(f)
            self.send_response(200)
            if f.endswith(".jpg"):
                self.send_header("Content-Type", "image/jpeg")
            else:
                self.send_header("Content-Type", "video/x-matroska")
                self.send_header("Content-Disposition", f'attachment; filename="{os.path.basename(f)}"')
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "max-age=3600")
            self.end_headers()
            with open(f, "rb") as fh:
                shutil.copyfileobj(fh, self.wfile, 1024 * 1024)

        def do_POST(self):
            if not self.authed():
                return
            path = self.path.split("?")[0]
            n = int(self.headers.get("Content-Length", 0) or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if path == "/api/scan":
                return self.send(200, json.dumps({"started": start_scan(), "status": status()}))
            if path == "/api/trash/empty":
                if not body.get("confirm"):
                    return self.send(400, json.dumps({"error": "not confirmed"}))
                return self.send(200, json.dumps(empty_trash(roots)))
            if path == "/api/test":
                return self.send(200, json.dumps(tests.start(body.get("path", ""), body.get("cq"))))
            if path == "/api/test/delete":
                return self.send(200, json.dumps(tests.delete(body.get("id", ""))))
            if path == "/api/plex/test":
                tok = body.get("token") or shrinker.settings["plex_token"]
                return self.send(200, json.dumps(plex.check(body.get("url") or shrinker.settings["plex_url"], tok)))
            if path.startswith("/api/shrink/"):
                act, ids = path.rsplit("/", 1)[1], [int(i) for i in body.get("ids", [])]
                res = {"add": lambda: shrinker.add(list(body.get("paths", []))),
                       "remove": lambda: shrinker.remove(ids),
                       "retry": lambda: shrinker.retry(ids),
                       "clear": lambda: shrinker.clear(body.get("which")),
                       "cancel": lambda: shrinker.cancel_current(),
                       "settings": lambda: shrinker.save_settings(body.get("settings") or {})}.get(act)
                return self.send(200, json.dumps(res())) if res else self.send(404, "{}")
            self.send(404, "{}")

    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    url = f"http://{'localhost' if a.host in ('127.0.0.1', '0.0.0.0') else a.host}:{a.port}"
    print(f"\nShrinker is running at {url}   (Ctrl+C to quit)", flush=True)
    if a.host == "0.0.0.0":
        print("  Listening on your network" + (" - password protected." if a.password else
              " - anyone on it can open this page. Set SHRINKER_PASSWORD to require a password."), flush=True)
    threading.Thread(target=rescans, daemon=True).start()
    if not a.no_browser and a.host == "127.0.0.1":
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nBye.")


# ---------------------------------------------------------------- main

def main():
    env = os.environ.get
    ap = argparse.ArgumentParser(description="Re-encode big movies and TV episodes to HEVC, overnight.")
    ap.add_argument("folders", nargs="+", help="folders with your movies and TV shows")
    ap.add_argument("--out", default=env("SHRINKER_OUT", "."), help="where to keep the queue, settings and cache")
    ap.add_argument("--workers", type=int, default=int(env("SHRINKER_WORKERS", "4")),
                    help="parallel media-info reads while scanning (default 4)")
    ap.add_argument("--host", default=env("SHRINKER_HOST", "127.0.0.1"),
                    help="use 0.0.0.0 to reach the page from other computers")
    ap.add_argument("--port", type=int, default=int(env("SHRINKER_PORT", "8766")))
    ap.add_argument("--password", default=env("SHRINKER_PASSWORD"),
                    help="require this password to open the page (or set SHRINKER_PASSWORD)")
    ap.add_argument("--username", default=env("SHRINKER_USERNAME"),
                    help="optional username to go with the password (or set SHRINKER_USERNAME)")
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser")
    a = ap.parse_args()

    os.makedirs(a.out, exist_ok=True)
    roots = [os.path.abspath(p) for p in a.folders]
    for r in roots:
        if not os.path.isdir(r):
            ap.error(f"not a folder: {r}")
    if not FFPROBE or not shutil.which("ffmpeg"):
        ap.error("ffmpeg (with ffprobe) is needed - install it first")
    print("Folders: " + ", ".join(roots), flush=True)
    serve(load_state(os.path.join(a.out, "library.json")), a, roots)


if __name__ == "__main__":
    main()
