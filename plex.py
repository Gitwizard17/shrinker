"""
plex.py - lets Shrinker stay out of Plex's way.

  * knows which files are being watched right now (so they're postponed, and never
    swapped mid-movie)
  * knows when Plex is transcoding video (so Shrinker can pause and leave the GPU to Plex)
  * asks Plex to rescan just the folder of a file that was replaced

Plex and Shrinker usually see the same files under different paths (Plex might call a
movie /movies/Heat (1995)/Heat.mkv while Shrinker sees /media/Movies/Heat (1995)/Heat.mkv).
The mapping between the two is worked out automatically by asking Plex for a few of its
files and finding the same ones in Shrinker's library.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


def norm_url(url):
    url = (url or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "http://" + url
    if url and url.count(":") == 1:          # no port given
        url += ":32400"
    return url


def _parts(path):
    return [p for p in path.replace("\\", "/").split("/") if p]


def _join(parts):
    return "/" + "/".join(parts)


class Plex:
    POLL = 15                                  # seconds between checks while configured

    def __init__(self, get_settings, library_paths):
        self.get_settings = get_settings       # () -> settings dict (plex_url, plex_token)
        self.library_paths = library_paths     # () -> list of Shrinker's video paths
        self.lock = threading.Lock()
        self.state = {"configured": False}
        self.playing = {}                      # Shrinker path -> "who is watching"
        self.transcoding = []                  # descriptions of video transcodes in progress
        self.maps = []                         # [{section, title, plex, ours}]
        self.tails = {}                        # (parent folder, file name) -> Shrinker path
        self._maps_at = 0
        self._lib_n = -1
        self._name = None
        threading.Thread(target=self._loop, daemon=True).start()

    # ------------------------------------------------ requests

    def _get(self, path, params=None, url=None, token=None, timeout=10):
        s = self.get_settings()
        url = norm_url(url or s.get("plex_url"))
        token = token if token is not None else s.get("plex_token", "")
        q = dict(params or {})
        q["X-Plex-Token"] = token
        req = urllib.request.Request(f"{url}{path}?{urllib.parse.urlencode(q)}",
                                     headers={"Accept": "application/json",
                                              "X-Plex-Product": "Shrinker", "X-Plex-Client-Identifier": "shrinker"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
        return (json.loads(body) if body.strip() else {}).get("MediaContainer", {})

    @staticmethod
    def _explain(e):
        if isinstance(e, urllib.error.HTTPError):
            return "Plex refused the token (check it's copied in full)" if e.code == 401 else f"Plex said HTTP {e.code}"
        if isinstance(e, urllib.error.URLError):
            return f"can't reach Plex at that address ({getattr(e, 'reason', e)})"
        return str(e) or e.__class__.__name__

    # ------------------------------------------------ path mapping

    def _rebuild_tails(self):
        tails = {}
        for p in self.library_paths():
            parts = _parts(p)
            if len(parts) >= 2:
                tails.setdefault((parts[-2], parts[-1]), p)
        self.tails = tails

    def _detect_maps(self, sections, url=None, token=None):
        """For each library, find a few Plex files in Shrinker's library and derive the path prefixes."""
        maps = []
        for sec in sections:
            kind = {"movie": 1, "show": 4}.get(sec.get("type"))
            if not kind:
                continue
            try:
                items = self._get(f"/library/sections/{sec['key']}/all",
                                  {"type": kind, "X-Plex-Container-Start": 0, "X-Plex-Container-Size": 40},
                                  url, token).get("Metadata", [])
            except Exception:
                continue
            for it in items:
                for media in it.get("Media", []):
                    for part in media.get("Part", []):
                        pp = _parts(part.get("file", ""))
                        ours = self.tails.get(tuple(pp[-2:])) if len(pp) >= 2 else None
                        if not ours:
                            continue
                        op = _parts(ours)
                        k = 0                                  # how many trailing folders match
                        while k < min(len(pp), len(op)) and pp[-1 - k] == op[-1 - k]:
                            k += 1
                        m = {"section": sec["key"], "title": sec.get("title", ""),
                             "plex": _join(pp[:-k]) if k < len(pp) else "/",
                             "ours": _join(op[:-k]) if k < len(op) else "/"}
                        if not any(x["plex"] == m["plex"] and x["ours"] == m["ours"] for x in maps):
                            maps.append(m)
        maps.sort(key=lambda m: -len(m["ours"]))
        return maps

    def to_ours(self, plex_path):
        for m in self.maps:
            if plex_path.startswith(m["plex"].rstrip("/") + "/"):
                cand = m["ours"].rstrip("/") + plex_path[len(m["plex"].rstrip("/")):]
                return cand
        pp = _parts(plex_path)                                  # fallback: same folder + file name
        return self.tails.get(tuple(pp[-2:])) if len(pp) >= 2 else None

    def to_plex(self, our_path):
        for m in self.maps:
            if our_path.startswith(m["ours"].rstrip("/") + "/"):
                return m["section"], m["plex"].rstrip("/") + our_path[len(m["ours"].rstrip("/")):]
        return None, None

    # ------------------------------------------------ public

    def configured(self):
        s = self.get_settings()
        return bool(s.get("plex_url") and s.get("plex_token"))

    def check(self, url=None, token=None):
        """Test a connection (from the settings form). Returns what the page shows."""
        try:
            root = self._get("/", url=url, token=token)
            sections = self._get("/library/sections", url=url, token=token).get("Directory", [])
            self._rebuild_tails()
            maps = self._detect_maps(sections, url, token)
            libs = [{"title": d.get("title"), "type": d.get("type"),
                     "locations": [l.get("path") for l in d.get("Location", [])]} for d in sections]
            return {"ok": True, "name": root.get("friendlyName") or "Plex", "version": root.get("version"),
                    "libraries": libs, "maps": maps}
        except Exception as e:
            return {"ok": False, "error": self._explain(e)}

    def scan_folder(self, our_path):
        """Ask Plex to rescan the folder a replaced file is in. True if Plex accepted."""
        if not self.configured():
            return False
        sec, plex_path = self.to_plex(our_path)
        if not sec:
            return False
        try:
            self._get(f"/library/sections/{sec}/refresh", {"path": os.path.dirname(plex_path)})
            return True
        except Exception as e:
            print(f"  plex: rescan failed: {self._explain(e)}", flush=True)
            return False

    def watcher(self, path):
        with self.lock:
            return self.playing.get(path)

    def busy_transcoding(self):
        with self.lock:
            return list(self.transcoding)

    def snapshot(self):
        with self.lock:
            return dict(self.state, playing=sorted(set(self.playing.values())), transcoding=list(self.transcoding),
                        maps=self.maps)

    # ------------------------------------------------ polling

    def _loop(self):
        while True:
            try:
                self._poll()
            except Exception as e:
                print(f"  plex: {e}", flush=True)
            time.sleep(self.POLL)

    def _poll(self):
        if not self.configured():
            with self.lock:
                self.state, self.playing, self.transcoding = {"configured": False}, {}, []
            return
        try:
            n = len(self.library_paths())
            if n != self._lib_n or time.time() - self._maps_at > 1800 or not self.maps:
                self._rebuild_tails()
                root = self._get("/")
                self._name = root.get("friendlyName") or "Plex"
                self.maps = self._detect_maps(self._get("/library/sections").get("Directory", []))
                self._lib_n, self._maps_at = n, time.time()
            items = self._get("/status/sessions").get("Metadata", [])
        except Exception as e:
            with self.lock:
                self.state = {"configured": True, "ok": False, "error": self._explain(e)}
                self.playing, self.transcoding = {}, []         # never let a Plex outage block encoding
            return
        playing, trans = {}, []
        for it in items:
            title = it.get("title", "?")
            if it.get("grandparentTitle"):
                title = f"{it['grandparentTitle']} – {title}"
            who = (it.get("User") or {}).get("title") or "someone"
            desc = f"{who} ({title})"
            for media in it.get("Media", []):
                for part in media.get("Part", []):
                    ours = self.to_ours(part.get("file", ""))
                    if ours:
                        playing[ours] = desc
            ts = it.get("TranscodeSession") or {}
            if ts.get("videoDecision") == "transcode":
                trans.append(desc)
        with self.lock:
            self.state = {"configured": True, "ok": True, "name": self._name, "sessions": len(items)}
            self.playing, self.transcoding = playing, trans
