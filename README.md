# Shrinker

Re-encodes the big movies and TV episodes on your NAS to HEVC, overnight, and swaps each new file in only after checking it. ffmpeg does the encoding on your NVIDIA card (or the CPU if there isn't one). Open `http://<nas-ip>:8766`.

It's a companion to Duplicate Finder and works the same way: GitHub builds the image, TrueNAS downloads it, and everything is done from a web browser.

| File | What it is |
|---|---|
| `shrinker.py` | The app: library scan, web page |
| `engine.py` | The encoding queue: picks settings, runs ffmpeg, checks and swaps files |
| `tester.py` | Test encodes: a 90-second sample with side-by-side frames and a quality score |
| `plex.py` | Talks to Plex: who's watching, transcodes, folder rescans |
| `Dockerfile` | Recipe for the image (Python + ffmpeg) |
| `.github/workflows/build.yml` | Tells GitHub to build and publish the image |
| `docker-compose.yml` | The app config you paste into TrueNAS |

## What it does

**What it picks** (adjustable under ⚙ Settings):
- 1080p files with more than 12 Mbps of video, and 720p files with more than 6 Mbps. Anything lower is already compressed, and re-encoding it would only make it look worse.
- Never 4K, HDR, Dolby Vision or interlaced files, and never files that are already HEVC, AV1 or VP9.
- Hard-linked files (for example still seeding in a download client) are skipped, because replacing them wouldn't free any space.

**How it encodes:**
1. Constant quality: CQ 23, 10-bit. Audio and subtitles are copied as they are.
2. If the result is over the size ceiling (10 GB per 2 hours of runtime at 1080p, 4 GB at 720p), lossless audio tracks (TrueHD, DTS-HD MA, FLAC) become 640 kbps E-AC3. Atmos and 7.1 are lost on those tracks.
3. If it's still over, the video is encoded again at the bitrate that fits.

**Checks before anything is replaced:** one HEVC video track, the same number of audio and subtitle tracks, a runtime within 2 seconds, clean test playback at three points, and at least 20% smaller than the original. If any check fails, the original stays. A replaced original goes to `_shrink_trash` (or is deleted, if you pick that), and `.mp4`/`.m2ts` files become `.mkv` next to where they were.

**Scheduling:** files are encoded one at a time, biggest first, between 1:00 and 6:00 on the NAS clock. A file still encoding when the window closes is finished first. The library is rescanned every 12 hours; turn on **Queue new matching files automatically** to have new downloads join the queue on their own.

**Safety:** the queue waits whenever the pool would drop below 100 GB free, so trashed originals can never fill it. Empty the trash (button at the top of the page) after you've watched a few of the new files. Duplicate Finder ignores `_shrink_trash`, so trashed originals never show up as duplicates.

## Test encodes

Click **Test** next to any file to try the settings on a 90-second sample from about a third of the way in. Nothing in the library is touched. You get:
- four matching frames from the original and the new sample, side by side. Click one to open the flip viewer: Space or the arrow keys flip between original and new, and clicking the picture shows it at actual size.
- a quality score: VMAF if the ffmpeg build has it (95+ looks the same), otherwise SSIM (0.98+ is very close)
- the projected size of the whole file, and whether it would hit the ceiling
- both clips to download, so you can watch them in VLC or Plex

You can try a different quality (CQ) for each test, so a few tests side by side show how much each step saves and costs. The last 4 tests are kept.

## Plex

Under ⚙ Settings, enter your Plex address (`http://<nas-ip>:32400`) and token, click **Test Plex connection**, and save. To find the token: in Plex Web open any movie, click ⋯ > **Get Info** > **View XML**, and copy the part after `X-Plex-Token=` in the address bar.

With Plex connected, Shrinker:
- **leaves files alone while someone watches them.** They're postponed, and a finished file is only swapped in once playback stops.
- **pauses while Plex transcodes video**, so Plex gets the GPU. The encode is frozen, not restarted, and carries on from the same spot.
- **asks Plex to rescan just that folder** after each swap, so the new file shows up right away.

Plex and Shrinker usually see the same files under different paths. The mapping is worked out automatically, and the connection test shows it (for example `/movies ↔ /media/Movies`). If Plex can't be reached, encoding carries on without it.

## Part 1 – Publish the image on GitHub (from any browser)

1. On github.com click **New repository**, name it `shrinker`, choose **Public**, and click **Create repository**.
2. Click **uploading an existing file**, drag in `Dockerfile`, all the `.py` files, `docker-compose.yml` and `README.md`, then click **Commit changes**.
3. Click **Add file > Create new file**, type `.github/workflows/build.yml` as the name, paste in the contents of `build.yml`, and click **Commit changes**.
4. Open the **Actions** tab and wait for the green check mark (about 3–5 minutes).
5. Make the image public: profile picture > **Your profile** > **Packages** > **shrinker** > **Package settings** > **Change visibility** > **Public**.

**Updating later:** change a file on GitHub and it rebuilds. In TrueNAS, **Stop** and **Start** the app to get the new version.

## Part 2 – Install on TrueNAS

1. **NVIDIA drivers:** go to **Apps > Configuration > Settings**, tick **Install NVIDIA Drivers**, and save. (Skip this if you have no NVIDIA card.)
2. Go to **Apps > Discover Apps**, click the three-dot menu, choose **Install via YAML**, name it `shrinker`, and paste in `docker-compose.yml` after changing the lines marked `CHANGE`:
   - the `user:` line: use the same UID:GID as Duplicate Finder, so it can replace files
   - a password
   - `TZ:` your time zone
   - your Movies and TV paths (under **Datasets**, starting with `/mnt/`). They must be writable: no `:ro`.
3. Click **Save**. The first library scan starts by itself.

## Using it

1. Open `http://<nas-ip>:8766`. The top card shows what it's doing and which encoder it found, e.g. "NVIDIA Quadro P400 (hevc_nvenc, 10-bit, no B-frames on this card)". If it says CPU x265, the GPU isn't reaching the app: re-check the NVIDIA steps, then save the settings to look for it again.
2. **Turn off Tdarr** (or its library schedules) so the two don't work on the same files.
3. The **Files that match your rules** list shows everything worth shrinking, biggest first. Click **Test** on a couple of movies and look at the frames. Then, for the first night, click **Add** on two or three movies and watch them in Plex the next day.
4. Happy with them? Click **Add all to queue**, or turn on automatic queueing in ⚙ Settings.

Plex can share the card. A Quadro has no limit on simultaneous encodes, and the overnight window keeps Shrinker out of the way of evening viewing.

## Good to know

- **Snapshots still hold the space.** If the dataset has ZFS snapshots, emptied originals keep using space until those snapshots expire.
- **Speed:** a Quadro P400 does very roughly 1–2 movies an hour at 1080p. The CPU (x265) is much slower: often several hours per movie.
- **Running it on a computer instead:** `python3 shrinker.py /path/to/Movies /path/to/TV` (needs ffmpeg).
