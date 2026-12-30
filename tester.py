"""
tester.py - try the encode settings on a short sample before committing a whole library.

Encodes 90 seconds from about a third of the way into a file, with the same encoder and
quality as the real thing. Then it saves four matching frames from the original and the
new sample, scores the result (VMAF if this ffmpeg has it, otherwise SSIM), and projects
the size of the whole file. Both clips can be downloaded to watch in VLC or Plex.
Nothing in the library is touched.
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
import uuid

import engine

CLIP = 90                     # seconds
KEEP = 4                      # finished tests kept on disk (clips are a few hundred MB)
FILES = {f"{k}{i}.jpg" for k in "on" for i in range(1, 5)} | {"orig.mkv", "new.mkv"}


def has_filter(name):
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, timeout=30)
        return re.search(rf"^\s*\S+\s+{name}\s", r.stdout.decode(errors="replace"), re.M) is not None
    except (OSError, subprocess.TimeoutExpired):
        return False


def verdict(metric, v):
    if metric == "VMAF":
        return "looks the same" if v >= 95 else "very close" if v >= 93 else \
            "close, slightly softer" if v >= 90 else "visible quality loss"
    return "very close" if v >= 0.98 else "close" if v >= 0.97 else "visible quality loss"


class Tester:
    def __init__(self, shrinker, data_dir):
        self.sh = shrinker
        self.dir = os.path.join(data_dir, "tests")
        os.makedirs(self.dir, exist_ok=True)
        self.index = os.path.join(self.dir, "index.json")
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.vmaf = None
        try:
            with open(self.index) as f:
                self.tests = json.load(f)
        except (OSError, ValueError):
            self.tests = []
        for t in self.tests:
            if t["status"] in ("queued", "running"):
                t.update(status="failed", error="interrupted by a restart")
        threading.Thread(target=self._loop, daemon=True).start()

    # ------------------------------------------------ API

    def start(self, path, cq):
        if not self.sh.root_for(path) or not os.path.isfile(path):
            return {"error": "not a file in your library"}
        try:
            cq = min(35, max(15, int(cq)))
        except (TypeError, ValueError):
            cq = self.sh.settings["cq"]
        t = {"id": uuid.uuid4().hex[:10], "path": path, "cq": cq, "status": "queued", "phase": "Waiting",
             "pct": 0, "created": time.time()}
        with self.lock:
            self.tests.insert(0, t)
            self._save()
        self.wake.set()
        return t

    def list(self):
        with self.lock:
            return [dict(t) for t in self.tests]

    def delete(self, tid):
        with self.lock:
            t = next((t for t in self.tests if t["id"] == tid and t["status"] != "running"), None)
            if not t:
                return {"ok": False}
            self.tests.remove(t)
            self._save()
        shutil.rmtree(os.path.join(self.dir, tid), ignore_errors=True)
        return {"ok": True}

    def file(self, tid, name):
        if name not in FILES or not re.fullmatch(r"[0-9a-f]{10}", tid or ""):
            return None
        p = os.path.join(self.dir, tid, name)
        return p if os.path.isfile(p) else None

    # ------------------------------------------------ worker

    def _save(self):
        tmp = self.index + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.tests, f)
        os.replace(tmp, self.index)

    def _update(self, t, **kw):
        with self.lock:
            t.update(kw)
            self._save()

    def _loop(self):
        while True:
            with self.lock:
                t = next((t for t in reversed(self.tests) if t["status"] == "queued"), None)
            if not t:
                self.wake.wait(30)
                self.wake.clear()
                continue
            self._update(t, status="running", phase="Starting")
            try:
                self._run(t)
                self._update(t, status="done", phase="Done", pct=100)
            except Exception as e:
                traceback.print_exc()
                self._update(t, status="failed", error=str(e) or e.__class__.__name__)
            self._prune()

    def _prune(self):
        with self.lock:
            done = [t for t in self.tests if t["status"] in ("done", "failed")]
            old = done[KEEP:]
            for t in old:
                self.tests.remove(t)
            self._save()
        for t in old:
            shutil.rmtree(os.path.join(self.dir, t["id"]), ignore_errors=True)

    def _ff(self, t, args, phase, lo, hi, dur):
        """Run ffmpeg, mapping its progress onto lo..hi percent of the whole test."""
        self._update(t, phase=phase, pct=lo)
        cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-progress", "pipe:1", "-nostats"] + args
        if shutil.which("nice"):
            cmd = ["nice", "-n", "10"] + cmd
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        err = []
        threading.Thread(target=lambda: err.extend(proc.stderr.read().decode(errors="replace").splitlines()),
                         daemon=True).start()
        for line in proc.stdout:
            k, _, v = line.decode(errors="replace").strip().partition("=")
            if k == "out_time_us" and v.isdigit() and dur:
                with self.lock:
                    t["pct"] = round(lo + (hi - lo) * min(1, int(v) / 1e6 / dur), 1)
        proc.wait()
        time.sleep(0.2)
        if proc.returncode:
            raise RuntimeError("ffmpeg: " + next((x for x in reversed(err) if x.strip()), f"exit {proc.returncode}"))
        return err

    def _run(self, t):
        sh, df, src = self.sh, self.sh.df, t["path"]
        for _ in range(120):                         # the encoder check may still be running (startup, settings saved)
            if sh.enc is not None:
                break
            self._update(t, phase="Checking which encoders work")
            time.sleep(1)
        name, enc = sh.encoder()
        if not name:
            raise RuntimeError(enc)
        info = df.probe({"path": src})
        d = engine.ffprobe_json(df.FFPROBE, src)
        vs = engine.main_video(d.get("streams", []))
        dur = float(d.get("format", {}).get("duration") or 0)
        if not vs or dur < 20:
            raise RuntimeError("couldn't read the video")
        clip = min(CLIP, dur * 0.5)
        start = max(0.0, min(dur * 0.3, dur - clip - 1))
        out = os.path.join(self.dir, t["id"])
        os.makedirs(out, exist_ok=True)
        vnew, orig, new = (os.path.join(out, n) for n in ("v.mkv", "orig.mkv", "new.mkv"))
        self._update(t, start=start, clip=clip, encoder=name, full_dur=dur)

        hw = ["-hwaccel", "cuda"] if name == "nvenc" and sh.hwdec else []
        cut = ["-ss", f"{start:.3f}", "-i", src, "-t", f"{clip:.3f}"]
        enc_args = cut + ["-map", f"0:{vs['index']}", "-an", "-sn", "-dn", "-map_metadata", "-1",
                          "-map_chapters", "-1"] + enc["args"] + engine.rate_args(name, t["cq"]) + [vnew]
        try:
            self._ff(t, hw + enc_args, f"Encoding a {int(clip)}-second sample at CQ {t['cq']}", 0, 65, clip)
        except RuntimeError:
            if not hw:
                raise
            self._ff(t, enc_args, f"Encoding a {int(clip)}-second sample at CQ {t['cq']}", 0, 65, clip)
        vbytes = os.path.getsize(vnew)
        # clips to download: the original cut (no re-encode) and the new video with the first audio track
        self._ff(t, cut + ["-map", f"0:{vs['index']}", "-map", "0:a:0?", "-c", "copy", orig], "Saving the clips", 65, 68, 0)
        self._ff(t, ["-i", vnew, "-ss", f"{start:.3f}", "-i", src, "-t", f"{clip:.3f}", "-map", "0:v:0",
                     "-map", "1:a:0?", "-c", "copy", new], "Saving the clips", 68, 70, 0)
        os.remove(vnew)

        # the same frame numbers from the cut the encoder saw and from the new sample: an exact match
        num, _, den = (vs.get("avg_frame_rate") or "24/1").partition("/")
        fps = float(num) / float(den or 1) if float(num or 0) else 24.0
        picks = [int(clip * f * fps) for f in (0.15, 0.4, 0.65, 0.9)]
        sel = "select='" + "+".join(f"eq(n,{n})" for n in picks) + "'"
        self._update(t, phase="Grabbing matching frames", pct=70)
        for args, key in ((cut + ["-map", f"0:{vs['index']}"], "o"), (["-i", new, "-map", "0:v:0"], "n")):
            r = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error"] + args +
                               ["-vf", sel, "-fps_mode", "passthrough", "-frames:v", "4", "-q:v", "2",
                                os.path.join(out, key + "%d.jpg")], capture_output=True, timeout=900)
            if r.returncode:
                raise RuntimeError("couldn't grab frames: " + r.stderr.decode(errors="replace").strip()[-200:])
        frames = [{"at": start + n / fps, "o": f"o{i}.jpg", "n": f"n{i}.jpg"} for i, n in enumerate(picks, 1)]
        self._update(t, frames=frames)

        if self.vmaf is None:
            self.vmaf = has_filter("libvmaf")
        metric = "VMAF" if self.vmaf else "SSIM"
        ref, dis = f"[0:{vs['index']}]format=yuv420p,setpts=PTS-STARTPTS[r]", "[1:v:0]format=yuv420p,setpts=PTS-STARTPTS[d]"
        flt = f"{ref};{dis};[d][r]libvmaf=n_subsample=3:n_threads=4" if self.vmaf else f"{ref};{dis};[r][d]ssim"
        err = self._ff(t, ["-ss", f"{start:.3f}", "-t", f"{clip:.3f}", "-i", src, "-i", new, "-lavfi", flt,
                           "-f", "null", "-"], f"Scoring the quality ({metric})", 82, 100, clip)
        text = "\n".join(err)
        m = re.search(r"VMAF score[:=]\s*([\d.]+)", text) if self.vmaf else re.search(r"SSIM .*All:([\d.]+)", text)
        score = float(m.group(1)) if m else None

        rc, _ = df.res_class(vs.get("width"), vs.get("height"))
        vbr_orig = info.get("vbr") or info.get("br") or 0
        audio = max(0, os.path.getsize(src) - vbr_orig * dur / 8) if vbr_orig else 0
        projected = vbytes * dur / clip + audio
        s = sh.settings
        ceiling = (s["ceiling_gb_1080"] if rc == 3 else s["ceiling_gb_720"]) * engine.GiB * dur / 7200 if rc in (2, 3) else None
        self._update(t, size=os.path.getsize(src), vbr_orig=vbr_orig, vbr_new=vbytes * 8 / clip, projected=projected,
                     ceiling=ceiling, metric=metric, score=score, verdict=verdict(metric, score) if score else None)
