"""
engine.py - the encoding queue behind Shrinker.

Re-encodes big H.264 / MPEG-2 / VC-1 movies and episodes to HEVC, one file at a time,
inside a nightly time window. Each result is checked before it replaces the original:
the runtime and stream counts must match, a test decode at three points must be clean,
and the new file must be at least 20% smaller. The original then goes to
_shrink_trash (or is deleted, if you pick that in the settings).

What gets picked (thresholds and ceilings are adjustable on the page):
  * 4K and anything HDR / Dolby Vision is left alone, and so are interlaced files
  * HEVC, AV1 and VP9 files are left alone
  * 1080p: only files with more than 12 Mbps of video. 720p: more than 6 Mbps
How it encodes:
  1. Constant quality (CQ 23 on NVIDIA). Audio and subtitles are copied as they are.
  2. If the result is over the ceiling (10 GB per 2 hours at 1080p, 4 GB per 2 hours
     at 720p, scaled to the runtime), lossless audio tracks become 640 kbps E-AC3.
  3. If it's still over, the video is encoded again at the bitrate that fits.
"""
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
import traceback

WORK_DIR = "_shrink_work"
GiB = 1024 ** 3
EFFICIENT = {"hevc", "av1", "vp9"}
MKV_SUBS = {"subrip", "ass", "ssa", "hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "webvtt"}
TEXT_SUBS = {"mov_text", "text"}            # MKV can't hold these as they are -> converted to SRT
STAT_TAGS = ("BPS", "NUMBER_OF_FRAMES", "NUMBER_OF_BYTES", "DURATION", "_STATISTICS")
MIN_SAVING = 0.20                           # keep the original unless the new file is 20% smaller

DEFAULTS = {
    "cq": 23,                  # quality: lower = better and bigger
    "min_mbps_1080": 12,       # only touch 1080p files above this much video bitrate
    "min_mbps_720": 6,
    "ceiling_gb_1080": 10,     # size ceiling per 2 hours of runtime
    "ceiling_gb_720": 4,
    "eac3_kbps": 640,          # lossless audio becomes this, only when a file is over its ceiling
    "schedule_on": True,
    "start_hour": 1,
    "end_hour": 6,
    "originals": "trash",      # "trash" or "delete"
    "min_free_gb": 100,        # never let the pool get fuller than this
    "encoder": "auto",         # "auto", "nvenc" or "x265"
    "paused": False,
    "auto_queue": False,       # add new matching files to the queue after every scan
    "plex_url": "",            # e.g. http://192.168.1.10:32400
    "plex_token": "",
    "plex_pause_transcode": True,   # pause while Plex is transcoding video (it needs the GPU)
    "plex_wait_playing": True,      # postpone files someone is watching; never swap one mid-movie
    "plex_scan": True,              # ask Plex to rescan the folder after a swap
}
STRS = {"plex_url", "plex_token"}
LIMITS = {"cq": (15, 35), "min_mbps_1080": (1, 100), "min_mbps_720": (1, 100),
          "ceiling_gb_1080": (1, 100), "ceiling_gb_720": (1, 100), "eac3_kbps": (256, 1024),
          "start_hour": (0, 23), "end_hour": (0, 23), "min_free_gb": (10, 5000)}
CHOICES = {"originals": ("trash", "delete"), "encoder": ("auto", "nvenc", "x265")}


class Skip(Exception):
    """The file doesn't need (or can't safely get) a re-encode. The original stays."""


class Cancelled(Exception):
    pass


def clean_settings(new, old=None):
    s = dict(DEFAULTS, **(old or {}))
    for k, v in (new or {}).items():
        if k not in DEFAULTS:
            continue
        if k in LIMITS:
            try:
                lo, hi = LIMITS[k]
                s[k] = min(hi, max(lo, int(float(v))))
            except (TypeError, ValueError):
                pass
        elif k in CHOICES:
            if v in CHOICES[k]:
                s[k] = v
        elif k in STRS:
            s[k] = str(v or "").strip()[:500]
        else:
            s[k] = bool(v)
    return s


def rule_check(info, s, res_class):
    """None if the file should be re-encoded, else the reason it's left alone."""
    if not info or info.get("kind") != "video" or not info.get("w"):
        return "couldn't read the video info"
    if info.get("hdr"):
        return f"{info['hdr']} - left alone so the HDR isn't damaged"
    rc, _ = res_class(info.get("w"), info.get("h"))
    if rc >= 4:
        return "4K - left alone"
    if rc <= 1:
        return "SD - left alone"
    codec = info.get("vcodec") or ""
    if codec in EFFICIENT:
        return f"already {codec.upper()}"
    vbr = info.get("vbr") or info.get("br") or 0
    need = s["min_mbps_1080"] if rc == 3 else s["min_mbps_720"]
    if vbr < need * 1e6:
        return f"already compressed ({vbr / 1e6:.1f} Mbps, rule is over {need} Mbps)"
    return None


def in_window(s, now=None):
    if not s["schedule_on"] or s["start_hour"] == s["end_hour"]:
        return True
    h, a, b = time.localtime(now).tm_hour, s["start_hour"], s["end_hour"]
    return a <= h < b if a < b else (h >= a or h < b)


def fmt_time(sec):
    sec = int(sec or 0)
    return f"{sec // 3600}:{sec // 60 % 60:02d}:{sec % 60:02d}"


def _gb(n):
    return f"{n / GiB:.1f} GB" if n >= GiB else f"{n / 1024 ** 2:.0f} MB"


# ---------------------------------------------------------------- encoders

def detect_encoders(ffmpeg):
    """Find out what this machine can do, by encoding two seconds of a test pattern."""
    out = {"nvenc": None, "x265": None, "gpu": None, "nvenc_error": None}
    if not ffmpeg:
        return out
    src = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=24:d=2"]
    sink = ["-f", "null", "-"]

    def works(args):
        try:
            r = subprocess.run(src + args + sink, capture_output=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, str(e)
        return r.returncode == 0, r.stderr.decode(errors="replace").strip()[-300:]

    base = ["-c:v", "hevc_nvenc", "-preset", "p7", "-tune", "hq", "-rc", "vbr",
            "-spatial-aq", "1", "-aq-strength", "8", "-rc-lookahead", "32"]
    depths = (["-profile:v", "main10", "-pix_fmt", "p010le"], ["-profile:v", "main", "-pix_fmt", "yuv420p"])
    # B-frames help a lot, but Pascal cards (GTX 10xx, Quadro P400...) can't do them for HEVC
    bframes = (["-bf", "3", "-b_ref_mode", "middle"], ["-bf", "3"], ["-bf", "0"])
    for depth in depths:
        for bf in bframes:
            ok, err = works(base + depth + bf + ["-cq", "23", "-b:v", "0"])
            if ok:
                out["nvenc"] = {"args": base + depth + bf, "bframes": bf[1] != "0", "tenbit": "main10" in depth}
                break
            out["nvenc_error"] = err
        if out["nvenc"]:
            break
    for depth in (["-profile:v", "main10", "-pix_fmt", "yuv420p10le"], ["-pix_fmt", "yuv420p"]):
        args = ["-c:v", "libx265", "-preset", "medium", "-x265-params", "log-level=error"] + depth
        if works(args + ["-crf", "21"])[0]:
            out["x265"] = {"args": args, "tenbit": "main10" in depth}
            break
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            r = subprocess.run([smi, "--query-gpu=name", "--format=csv,noheader"], capture_output=True, timeout=20)
            out["gpu"] = r.stdout.decode(errors="replace").strip().splitlines()[0] or None
        except (OSError, subprocess.TimeoutExpired, IndexError):
            pass
    return out


def rate_args(name, cq, bitrate=None):
    """Constant quality (bitrate None) or a capped bitrate, for hevc_nvenc or libx265."""
    if bitrate:
        return ["-b:v", str(bitrate), "-maxrate", str(bitrate * 2), "-bufsize", str(bitrate * 4)]
    return ["-cq", str(cq), "-b:v", "0"] if name == "nvenc" else ["-crf", str(cq - 2)]


def ffprobe_json(ffprobe, path):
    r = subprocess.run([ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
                       capture_output=True, timeout=180)
    if r.returncode:
        raise RuntimeError("ffprobe couldn't read " + os.path.basename(path))
    return json.loads(r.stdout or b"{}")


def main_video(streams):
    return next((s for s in streams if s.get("codec_type") == "video"
                 and not (s.get("disposition") or {}).get("attached_pic")), None)


# ---------------------------------------------------------------- the queue

class Shrinker:
    def __init__(self, helpers, roots, data_dir, on_replaced=None):
        self.df = helpers                  # dupfinder module: probe, res_class, trash_base, ...
        self.roots = [os.path.realpath(r) for r in roots]
        self.on_replaced = on_replaced or (lambda old, new: None)
        self.settings_path = os.path.join(data_dir, "shrink_settings.json")
        self.settings = clean_settings(self._read_settings())
        self.db = sqlite3.connect(os.path.join(data_dir, "shrink.sqlite"), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, path TEXT, root TEXT,"
                        " status TEXT, added REAL, started REAL, finished REAL, before INTEGER,"
                        " after INTEGER, newpath TEXT, msg TEXT)")
        self.db.execute("UPDATE jobs SET status='queued', started=NULL WHERE status='running'")
        self.db.commit()
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.enc = None                    # detect_encoders() result, filled in by the worker
        self.cur = None                    # the job being encoded right now
        self.proc = None
        self.cancel_flag = False
        self.waiting = "Starting up…"
        self.hwdec = True                  # decode on the GPU too, until it fails once
        self.plex = None                   # plex.Plex, set by the app
        self.suspended = False             # ffmpeg is frozen while Plex transcodes
        self.resumed_at = 0
        threading.Thread(target=self._loop, daemon=True).start()
        threading.Thread(target=self._gpu_guard, daemon=True).start()

    # ------------------------------------------------ settings & API

    def _read_settings(self):
        try:
            with open(self.settings_path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def save_settings(self, new):
        with self.lock:
            redetect = "encoder" in (new or {})
            if new and not new.get("plex_token"):
                new = {k: v for k, v in new.items() if k != "plex_token"}       # blank field = keep the saved token
            self.settings = clean_settings(new, self.settings)
            tmp = self.settings_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.settings, f, indent=1)
            os.replace(tmp, self.settings_path)
        if redetect:
            self.enc = None                # look for the GPU again (e.g. after fixing the compose file)
        self.wake.set()
        return self.settings

    def encoder(self):
        """(name, info) of the encoder to use, or (None, reason)."""
        e, want = self.enc, self.settings["encoder"]
        if e is None:
            return None, "Checking which encoders work…"
        if want in ("auto", "nvenc") and e["nvenc"]:
            return "nvenc", e["nvenc"]
        if want == "nvenc":
            return None, "NVIDIA encoder not found. Check the GPU lines in the compose file and that " \
                         "NVIDIA drivers are installed in Apps > Configuration > Settings."
        if e["x265"]:
            return "x265", e["x265"]
        return None, "No HEVC encoder found in this ffmpeg."

    def root_for(self, path):
        rp = os.path.realpath(path)
        best = None
        for r in self.roots:
            if rp.startswith(r.rstrip(os.sep) + os.sep) and (best is None or len(r) > len(best)):
                best = r
        return best

    def add(self, paths):
        added, skipped = 0, []
        with self.lock:
            active = {r[0] for r in self.db.execute("SELECT path FROM jobs WHERE status IN ('queued','running')")}
            for p in paths:
                root = self.root_for(p)
                if not root or not os.path.isfile(p) or self.df.ext(p) not in self.df.VIDEO_EXTS:
                    skipped.append(p)
                    continue
                if p in active:
                    continue
                self.db.execute("INSERT INTO jobs (path, root, status, added, before) VALUES (?,?,?,?,?)",
                                (p, root, "queued", time.time(), os.path.getsize(p)))
                active.add(p)
                added += 1
            self.db.commit()
        self.wake.set()
        return {"added": added, "skipped": skipped}

    def known_paths(self):
        with self.lock:
            return {r[0] for r in self.db.execute("SELECT path FROM jobs")}

    def remove(self, ids):
        with self.lock:
            q = ",".join("?" * len(ids))
            n = self.db.execute(f"DELETE FROM jobs WHERE status != 'running' AND id IN ({q})", ids).rowcount \
                if ids else 0
            self.db.commit()
        return {"removed": n}

    def retry(self, ids):
        with self.lock:
            q = ",".join("?" * len(ids))
            n = self.db.execute(f"UPDATE jobs SET status='queued', msg=NULL, started=NULL, finished=NULL"
                                f" WHERE status IN ('failed','skipped','cancelled') AND id IN ({q})", ids).rowcount \
                if ids else 0
            self.db.commit()
        self.wake.set()
        return {"queued": n}

    def clear(self, which):
        states = {"done": ("done",), "other": ("failed", "skipped", "cancelled"), "queued": ("queued",)}.get(which, ())
        with self.lock:
            q = ",".join("?" * len(states))
            n = self.db.execute(f"DELETE FROM jobs WHERE status IN ({q})", states).rowcount if states else 0
            self.db.commit()
        return {"removed": n}

    def cancel_current(self):
        with self.lock:
            if not self.cur:
                return {"ok": False}
            self.cancel_flag = True
            if self.proc and self.proc.poll() is None:
                self.proc.kill()
                if self.suspended:
                    try:
                        os.kill(self.proc.pid, signal.SIGCONT)
                    except OSError:
                        pass
        return {"ok": True}

    def snapshot(self):
        with self.lock:
            jobs = [dict(r) for r in self.db.execute("SELECT * FROM jobs ORDER BY id")]
            cur = dict(self.cur) if self.cur else None
        done = [j for j in jobs if j["status"] == "done"]
        name, info = self.encoder()
        e = self.enc or {}
        if name == "nvenc":
            enc = f"NVIDIA {e.get('gpu') or 'GPU'} (hevc_nvenc, {'10-bit' if info['tenbit'] else '8-bit'}" + \
                  (", B-frames" if info["bframes"] else ", no B-frames on this card") + ")"
        elif name == "x265":
            enc = "CPU x265 (slow: expect several hours per movie)"
        else:
            enc = info
        settings = dict(self.settings, plex_token="", plex_token_set=bool(self.settings["plex_token"]))
        return {"settings": settings, "jobs": jobs, "suspended": self.suspended,
                "plex": self.plex.snapshot() if self.plex else {"configured": False}, "current": cur, "waiting": self.waiting,
                "encoder": enc, "encoder_ok": bool(name),
                "nvenc_error": e.get("nvenc_error") if name != "nvenc" else None,
                "saved": sum((j["before"] or 0) - (j["after"] or 0) for j in done), "done": len(done),
                "now": time.strftime("%H:%M"), "tz": time.strftime("%Z")}

    # ------------------------------------------------ worker

    def _loop(self):
        self.enc = detect_encoders(shutil.which("ffmpeg"))
        self._clean_work_dirs()
        while True:
            try:
                if self.enc is None:
                    self.waiting = "Checking which encoders work…"
                    self.enc = detect_encoders(shutil.which("ffmpeg"))
                job = self._next_job()
                if job:
                    self._run(job)
                    continue
            except Exception:
                traceback.print_exc()
            self.wake.wait(20)
            self.wake.clear()

    def _clean_work_dirs(self):
        """Leftovers from an encode that was interrupted by a restart."""
        for root in self.roots:
            base = root.count(os.sep)
            for dirpath, dirnames, _ in os.walk(root):
                if WORK_DIR in dirnames:
                    shutil.rmtree(os.path.join(dirpath, WORK_DIR), ignore_errors=True)
                dirnames[:] = [] if dirpath.count(os.sep) - base >= 2 else \
                    [d for d in dirnames if d not in self.df.SKIP_DIRS and not d.startswith(".")]

    def _next_job(self):
        s = self.settings
        if s["paused"]:
            self.waiting = "Paused"
            return None
        name, why = self.encoder()
        if not name:
            self.waiting = why
            return None
        if not in_window(s):
            self.waiting = f"Waiting for the {s['start_hour']}:00–{s['end_hour']}:00 window " \
                           f"(it's {time.strftime('%H:%M')} on the NAS)"
            return None
        plex = self.plex if self.plex and self.plex.configured() else None
        if plex and s["plex_pause_transcode"] and plex.busy_transcoding():
            self.waiting = "Waiting: Plex is transcoding for " + ", ".join(plex.busy_transcoding())
            return None
        with self.lock:
            jobs = [dict(r) for r in self.db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY before DESC")]
        if not jobs:
            self.waiting = "Queue is empty"
            return None
        if plex and s["plex_wait_playing"]:
            watched = [j for j in jobs if plex.watcher(j["path"])]
            jobs = [j for j in jobs if not plex.watcher(j["path"])]
            if not jobs:
                self.waiting = f"Waiting: {plex.watcher(watched[0]['path'])} is watching the next file"
                return None
        short = None
        for j in jobs:                                  # biggest file first, if there's room for it
            try:
                free = shutil.disk_usage(os.path.dirname(j["path"])).free
            except OSError:
                return j                                # missing folder: let the job fail with a message
            need = (j["before"] or 0) + s["min_free_gb"] * GiB
            if free >= need:
                return j
            short = short or (free, need)
        self.waiting = f"Waiting for space: {_gb(short[0])} free, the next file needs {_gb(short[1])} " \
                       f"(including the {s['min_free_gb']} GB safety margin). Empty the trash (button at the top of the page)."
        return None

    def _set(self, jid, **kw):
        with self.lock:
            cols = ", ".join(f"{k}=?" for k in kw)
            self.db.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*kw.values(), jid))
            self.db.commit()

    def _run(self, job):
        jid = job["id"]
        self.cancel_flag = False
        with self.lock:
            self.cur = {"id": jid, "path": job["path"], "phase": "Starting", "pct": 0, "fps": None,
                        "speed": None, "eta": None, "started": time.time()}
        self._set(jid, status="running", started=time.time(), msg=None)
        self.waiting = "Encoding"
        print(f"  shrink: start {job['path']}", flush=True)
        tmp = []
        try:
            new, after, msg = self._process(job, tmp)
            self._set(jid, status="done", finished=time.time(), after=after, newpath=new, msg=msg)
            print(f"  shrink: done  {job['path']} -> {_gb(after)} ({msg})", flush=True)
            try:
                self.on_replaced(job["path"], new)
            except Exception:
                traceback.print_exc()
        except Skip as e:
            self._set(jid, status="skipped", finished=time.time(), msg=str(e))
            print(f"  shrink: skip  {job['path']}: {e}", flush=True)
        except Cancelled:
            self._set(jid, status="cancelled", finished=time.time(), msg="stopped by you - the original is untouched")
        except Exception as e:
            self._set(jid, status="failed", finished=time.time(), msg=str(e) or e.__class__.__name__)
            print(f"  shrink: FAIL  {job['path']}: {e}", flush=True)
            traceback.print_exc()
        finally:
            for p in tmp:
                try:
                    os.remove(p)
                except OSError:
                    pass
            with self.lock:
                self.cur = None
                self.proc = None

    def _phase(self, phase, pct=0):
        with self.lock:
            if self.cur:
                self.cur.update(phase=phase, pct=pct, fps=None, speed=None, eta=None)

    # ------------------------------------------------ one file

    def _process(self, job, tmp):
        s = dict(self.settings)
        src, df = job["path"], self.df
        try:
            st = os.stat(src)
        except FileNotFoundError:
            raise RuntimeError("the file is gone (moved, renamed or removed since it was queued)")
        if st.st_nlink > 1:
            raise Skip("it's hard-linked to another file (maybe still seeding), so replacing it wouldn't free any space")
        if not os.access(os.path.dirname(src), os.W_OK):
            raise Skip("the app isn't allowed to write in this folder (read-only mount or permissions)")
        self._phase("Reading the file")
        why = rule_check(df.probe({"path": src}), s, df.res_class)
        if why:
            raise Skip(why)
        d = ffprobe_json(df.FFPROBE, src)
        streams = d.get("streams", [])
        vs = main_video(streams)
        fo = vs.get("field_order")
        if fo and fo not in ("progressive", "unknown"):
            raise Skip("interlaced video - left alone (it would need deinterlacing)")
        dur = float(d.get("format", {}).get("duration") or 0)
        if dur < 60:
            raise Skip("couldn't read the runtime")
        rc, rlabel = df.res_class(vs.get("width"), vs.get("height"))

        audio, subs = [], []
        for x in streams:
            if x.get("codec_type") == "audio":
                prof = x.get("profile") or ""
                lossless = df.is_lossless(x.get("codec_name")) or "DTS-HD MA" in prof or "Master" in prof
                audio.append({"index": x["index"], "ch": x.get("channels") or 2, "lossless": lossless,
                              "tags": list((x.get("tags") or {}).keys())})
            elif x.get("codec_type") == "subtitle":
                c = x.get("codec_name")
                if c in MKV_SUBS or c in TEXT_SUBS:
                    subs.append({"index": x["index"], "to_srt": c in TEXT_SUBS,
                                 "forced": bool((x.get("disposition") or {}).get("forced"))})
        root = job["root"] or self.root_for(src)
        base = df.trash_base(src, root)
        work = os.path.join(base, WORK_DIR)
        os.makedirs(work, exist_ok=True)
        df.hide_from_media_servers(work)
        tag = hashlib.sha1(src.encode()).hexdigest()[:12]
        vtmp, otmp = os.path.join(work, tag + ".video.mkv"), os.path.join(work, tag + ".new.mkv")
        tmp += [vtmp, otmp]

        name, enc = self.encoder()
        if not name:
            raise RuntimeError(enc)
        notes = [f"CQ {s['cq']}"]
        self._encode(src, vs, vtmp, name, enc, dur, s, None, f"Encoding {rlabel} to HEVC (CQ {s['cq']})")
        self._mux(vtmp, src, vs, audio, subs, False, otmp, dur, s, "Putting the audio and subtitles back")

        ceiling = (s["ceiling_gb_1080"] if rc == 3 else s["ceiling_gb_720"]) * GiB * dur / 7200
        size, converted = os.path.getsize(otmp), False
        if size > ceiling and any(a["lossless"] for a in audio):
            converted = True
            self._mux(vtmp, src, vs, audio, subs, True, otmp, dur, s,
                      f"Over the {_gb(ceiling)} ceiling: converting lossless audio to E-AC3")
            notes.append(f"lossless audio → {s['eac3_kbps']} kbps E-AC3")
            size = os.path.getsize(otmp)
        if size > ceiling:
            other = size - os.path.getsize(vtmp)
            br = int(max(3e6 if rc == 3 else 1.5e6, (ceiling * 0.97 - other) * 8 / dur))
            self._encode(src, vs, vtmp, name, enc, dur, s, br,
                         f"Still over {_gb(ceiling)}: encoding again at {br / 1e6:.1f} Mbps to fit")
            self._mux(vtmp, src, vs, audio, subs, converted, otmp, dur, s, "Putting the audio and subtitles back")
            notes.append(f"video {br / 1e6:.1f} Mbps to fit {_gb(ceiling)}")
        os.remove(vtmp)

        self._verify(otmp, st.st_size, dur, len(audio), len(subs))
        after = os.path.getsize(otmp)
        self._wait_not_playing(src, s)
        new = self._replace(src, otmp, st, base, s)
        if self.plex and s["plex_scan"] and self.plex.scan_folder(new):
            notes.append("Plex updated")
        return new, after, ", ".join(notes)

    def _wait_not_playing(self, src, s):
        """Never swap a file while someone is watching it (up to 8 hours, then go ahead)."""
        t0 = time.time()
        while self.plex and s["plex_wait_playing"] and time.time() - t0 < 8 * 3600:
            who = self.plex.watcher(src)
            if not who:
                return
            self._phase(f"Done and checked - waiting for {who} to finish watching before swapping")
            for _ in range(15):
                if self.cancel_flag:
                    raise Cancelled()
                time.sleep(2)

    def _gpu_guard(self):
        """Freeze ffmpeg while Plex is transcoding video, and thaw it when Plex is done."""
        while True:
            time.sleep(5)
            try:
                proc = self.proc
                plex = self.plex
                want = bool(proc and proc.poll() is None and plex and plex.configured()
                            and self.settings["plex_pause_transcode"] and plex.busy_transcoding())
                if want and not self.suspended:
                    os.kill(proc.pid, signal.SIGSTOP)
                    self.suspended = True
                    with self.lock:
                        if self.cur:
                            self.cur["paused_for"] = ", ".join(plex.busy_transcoding())
                    print("  shrink: paused - Plex is transcoding", flush=True)
                elif self.suspended and not want:
                    if proc and proc.poll() is None:
                        os.kill(proc.pid, signal.SIGCONT)
                    self.suspended, self.resumed_at = False, time.time()
                    with self.lock:
                        if self.cur:
                            self.cur.pop("paused_for", None)
                    print("  shrink: resumed", flush=True)
            except ProcessLookupError:
                self.suspended = False
            except Exception:
                traceback.print_exc()

    def _encode(self, src, vs, out, name, enc, dur, s, bitrate, phase):
        rate = rate_args(name, s["cq"], bitrate)
        for hw in ([True, False] if name == "nvenc" and self.hwdec else [False]):
            cmd = ["-i", src, "-map", f"0:{vs['index']}", "-an", "-sn", "-dn", "-map_metadata", "-1",
                   "-map_chapters", "-1"] + enc["args"] + rate + ["-max_muxing_queue_size", "4096", out]
            if hw:
                cmd = ["-hwaccel", "cuda"] + cmd
            try:
                return self._ffmpeg(cmd, dur, phase)
            except RuntimeError as e:
                if not hw:
                    raise
                print(f"  shrink: GPU decoding failed ({e}), using the CPU to decode from now on", flush=True)
                self.hwdec = False

    def _mux(self, video, src, vs, audio, subs, convert, out, dur, s, phase):
        src_tags = vs.get("tags") or {}
        cmd = ["-i", video, "-i", src, "-map", "0:v:0"]
        cmd += [x for a in audio for x in ("-map", f"1:{a['index']}")]
        cmd += [x for t in subs for x in ("-map", f"1:{t['index']}")]
        cmd += ["-map", "1:t?", "-map_metadata", "1", "-map_chapters", "1", "-c", "copy"]
        for k in ("language", "title"):                 # keep the video track's name, not its old statistics
            if src_tags.get(k):
                cmd += ["-metadata:s:v:0", f"{k}={src_tags[k]}"]
        for i, a in enumerate(audio):
            if convert and a["lossless"]:
                cmd += [f"-c:a:{i}", "eac3", f"-b:a:{i}", f"{s['eac3_kbps'] if a['ch'] > 2 else 256}k"]
                if a["ch"] > 6:
                    cmd += [f"-ac:a:{i}", "6"]          # E-AC3 tops out at 5.1
                cmd += [x for k in a["tags"] if k.upper().startswith(STAT_TAGS)
                        for x in (f"-metadata:s:a:{i}", f"{k}=")]
        cmd += ["-disposition:v:0", "default"]
        for i, t in enumerate(subs):
            if t["to_srt"]:                             # MP4 marks every track "default"; don't force subtitles on
                cmd += [f"-c:s:{i}", "srt", f"-disposition:s:{i}", "forced" if t["forced"] else "0"]
        cmd += ["-max_muxing_queue_size", "4096", out]
        self._ffmpeg(cmd, dur, phase)

    def _ffmpeg(self, args, dur, phase):
        """Run ffmpeg, keeping the progress shown on the page up to date."""
        if self.cancel_flag:
            raise Cancelled()
        self._phase(phase)
        cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error", "-progress", "pipe:1", "-nostats"] + args
        if shutil.which("nice"):
            cmd = ["nice", "-n", "10"] + cmd
        err_path = args[-1] + ".log"
        with open(err_path, "w+b") as err:
            with self.lock:
                self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err)
            proc, last, t0 = self.proc, time.time(), time.time()
            watchdog = threading.Thread(target=self._watchdog, args=(proc, lambda: max(last, self.resumed_at)),
                                        daemon=True)
            watchdog.start()
            prog = {}
            for line in proc.stdout:
                k, _, v = line.decode(errors="replace").strip().partition("=")
                prog[k] = v
                if k != "progress":
                    continue
                last = time.time()
                done = (int(prog.get("out_time_us") or 0) if prog.get("out_time_us", "N/A") != "N/A" else 0) / 1e6
                pct = max(0.0, min(100.0, done / dur * 100)) if dur else 0
                spent = time.time() - t0
                with self.lock:
                    if self.cur:
                        self.cur.update(pct=round(pct, 1), fps=prog.get("fps"), speed=prog.get("speed"),
                                        eta=round(spent / pct * (100 - pct)) if pct > 0.5 else None)
            proc.wait()
            err.seek(0)
            msg = err.read().decode(errors="replace").strip()
        try:
            os.remove(err_path)
        except OSError:
            pass
        if self.cancel_flag:
            raise Cancelled()
        if proc.returncode:
            raise RuntimeError("ffmpeg: " + (msg.splitlines()[-1] if msg else f"exit code {proc.returncode}"))

    def _watchdog(self, proc, last):
        while proc.poll() is None:
            if not self.suspended and time.time() - last() > 900:   # no progress for 15 minutes: it's stuck
                proc.kill()
                return
            time.sleep(30)

    def _verify(self, out, src_size, dur, n_audio, n_subs):
        self._phase("Checking the new file")
        d = ffprobe_json(self.df.FFPROBE, out)
        st = d.get("streams", [])
        vids = [x for x in st if x.get("codec_type") == "video" and not (x.get("disposition") or {}).get("attached_pic")]
        if len(vids) != 1 or vids[0].get("codec_name") != "hevc":
            raise RuntimeError("check failed: the new file doesn't have one HEVC video track")
        odur = float(d.get("format", {}).get("duration") or 0)
        if abs(odur - dur) > max(2.0, dur * 0.005):
            raise RuntimeError(f"check failed: runtime {fmt_time(odur)} doesn't match the original {fmt_time(dur)}")
        na = sum(1 for x in st if x.get("codec_type") == "audio")
        ns = sum(1 for x in st if x.get("codec_type") == "subtitle")
        if na != n_audio or ns != n_subs:
            raise RuntimeError(f"check failed: expected {n_audio} audio / {n_subs} subtitle tracks, got {na} / {ns}")
        size = os.path.getsize(out)
        if size > src_size * (1 - MIN_SAVING):
            raise Skip(f"only {100 - size * 100 // src_size}% smaller ({_gb(src_size)} → {_gb(size)}), "
                       f"so the original was kept")
        for i, at in enumerate((0.1, 0.5, 0.9)):
            self._phase("Test-playing the new file", round(33.3 * i))
            t = max(0.0, dur * at - 5)
            r = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{t:.2f}", "-i", out,
                                "-t", "5", "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-"],
                               capture_output=True, timeout=600)
            lines = [x for x in r.stderr.decode(errors="replace").splitlines() if x.strip()]
            if r.returncode or len(lines) > 5:
                raise RuntimeError(f"check failed: test playback at {fmt_time(t)} hit errors"
                                   + (f" ({lines[-1]})" if lines else ""))

    def _replace(self, src, new_tmp, st0, base, s):
        """Swap the new file in. The original goes to the trash folder or is deleted."""
        try:
            st = os.stat(src)
        except FileNotFoundError:
            raise RuntimeError("the original disappeared during the encode - nothing replaced")
        if st.st_size != st0.st_size or st.st_mtime != st0.st_mtime:
            raise RuntimeError("the original changed during the encode - nothing replaced")
        df = self.df
        dest = os.path.splitext(src)[0] + ".mkv"
        trash = None
        if s["originals"] == "trash":
            tdir = os.path.join(base, df.TRASH_DIR)
            trash = df.unique_dest(os.path.join(tdir, os.path.relpath(src, base)))
            os.makedirs(os.path.dirname(trash), exist_ok=True)
            df.hide_from_media_servers(tdir)
        if dest == src:                                 # .mkv -> .mkv: same name, swapped in one step
            if trash:
                try:
                    os.link(src, trash)                 # keep the original in the trash...
                except OSError:
                    shutil.move(src, trash)
            os.replace(new_tmp, dest)                   # ...and put the new file in its place
        else:                                           # .mp4/.m2ts/... -> .mkv next to it
            if os.path.exists(dest):
                dest = df.unique_dest(dest)
            os.rename(new_tmp, dest)
            if trash:
                shutil.move(src, trash)
            else:
                os.remove(src)
        try:
            os.chmod(dest, st.st_mode & 0o777)
        except OSError:
            pass
        return dest
