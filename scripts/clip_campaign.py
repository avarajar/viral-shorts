#!/usr/bin/env python3
"""
Clipping-campaign mode (Content Rewards and similar marketplaces).

Takes a long source video supplied by a campaign (stream VOD, podcast,
interview), finds the strongest moments from its transcript and renders
vertical 1080x1920 clips with burned-in word captions, ready to post.

    download (yt-dlp) -> audio chunks -> Groq Whisper (word timestamps)
      -> Groq LLM picks highlights -> ffmpeg: blur-fit/fill layout + ASS captions
      -> manifest.json (clip paths + ready-to-paste captions)

Posting is NOT automatic on purpose: Content Rewards requires the post link to
be submitted within 30 minutes of publishing and has no submission API, so a
human posts and submits each clip.

Usage:
    python3 clip_campaign.py CAMPAIGN.json [--source URL] [--window 0:30:00-1:30:00]
                             [--count N] [--out DIR]

Env: GROQ_API_KEY
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime

GROQ_MODEL = "openai/gpt-oss-120b"
WHISPER_MODEL = "whisper-large-v3-turbo"
GROQ_BASE = "https://api.groq.com/openai/v1"
UA = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

OUTPUT_ROOT = "/pipeline/output/campaigns"
COOKIES_FILE = "/pipeline/config/cookies.txt"
MAX_HEIGHT = 1080
W, H = 1080, 1920

AUDIO_CHUNK_SEC = 600        # 10 min of 16kHz mono @32kbps ~ 2.4MB (Groq limit 25MB)
TRANSCRIPT_WINDOW_SEC = 600  # transcript slice sent per highlight-picking call
# Groq free tier caps at 8000 TPM; each highlight call is ~3-4k tokens.
LLM_CALL_GAP_SEC = 35
MAX_RETRIES = 3
# Bump when the highlight prompt changes: cached candidates from an older
# prompt are ignored (kept on disk as candidates.json / candidates_vN.json).
PICK_VERSION = 2
# Words a clip must not open on: they mean it starts mid-thought.
WEAK_OPENERS = {"and", "so", "but", "or", "because", "yeah", "yes", "um", "uh", "like",
                "then", "which", "that", "also", "right", "okay", "ok"}


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def run(cmd, timeout=600):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=True)


# ── Download ────────────────────────────────────────────────────────────────

def parse_hms(s: str) -> float:
    parts = [float(p) for p in s.split(":")]
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return sec


def _is_video(path: str) -> bool:
    """True if ffprobe reads a positive duration (Drive can hand back an HTML error page)."""
    try:
        return duration_of(path) > 0
    except (subprocess.CalledProcessError, ValueError):
        return False


def _check_download(path: str):
    if _is_video(path):
        return
    with open(path, "rb") as f:
        head = f.read(600).decode("utf-8", "replace")
    os.remove(path)
    title = re.search(r"<title>(.*?)</title>", head, re.I | re.S)
    reason = title.group(1).strip() if title else head[:120].strip()
    raise RuntimeError(f"download is not a video ({reason})")


def download_source(url: str, work: str, window: str | None) -> str:
    path = os.path.join(work, "source.mp4")
    if os.path.exists(path):
        if _is_video(path):
            log(f"  [SKIP] source already downloaded")
            return path
        log("  [WARN] cached source is not a video, downloading it again")
        os.remove(path)
    drive = re.search(r"drive\.google\.com/file/d/([A-Za-z0-9_-]+)", url)
    if drive:
        # yt-dlp's Drive extractor fails on big files (virus-scan interstitial);
        # the direct usercontent endpoint with confirm=t streams them fine.
        direct = f"https://drive.usercontent.google.com/download?id={drive.group(1)}&export=download&confirm=t"
        log(f"  [DL] Google Drive file {drive.group(1)}")
        tmp = path + ".part"
        run(["curl", "-sSfL", "--retry", "3", "-o", tmp, direct], timeout=3600)
        _check_download(tmp)
        if window:
            start, end = (parse_hms(x) for x in window.split("-"))
            run(["ffmpeg", "-y", "-v", "error", "-ss", str(start), "-to", str(end), "-i", tmp,
                 "-c", "copy", path], timeout=1800)
            os.remove(tmp)
        else:
            os.replace(tmp, path)
        return path
    cmd = [
        "yt-dlp", "--no-warnings", "--no-playlist",
        "-f", f"bv*[height<={MAX_HEIGHT}]+ba/b[height<={MAX_HEIGHT}]/b",
        "--merge-output-format", "mp4",
        "-o", path, "--socket-timeout", "30", "--retries", "3",
        "--js-runtimes", "node", "--remote-components", "ejs:github",
    ]
    if window:
        # Stream copy (no re-encode): cuts land on keyframes, a few seconds off is fine
        cmd += ["--download-sections", f"*{window}"]
    if os.path.exists(COOKIES_FILE):
        cmd += ["--cookies", COOKIES_FILE]
    cmd.append(url)
    log(f"  [DL] {url} {('(' + window + ')') if window else ''}")
    run(cmd, timeout=3600)
    _check_download(path)
    return path


def duration_of(path: str) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "default=nw=1:nk=1", path]).stdout.strip()
    return float(out)


# ── Transcription (Groq Whisper) ────────────────────────────────────────────

def _multipart(fields: list, file_field: str, file_path: str):
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in fields:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    with open(file_path, "rb") as f:
        data = f.read()
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
        f'filename="{os.path.basename(file_path)}"\r\nContent-Type: audio/mpeg\r\n\r\n'.encode()
        + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _whisper(api_key: str, audio_path: str, language: str | None) -> dict:
    fields = [("model", WHISPER_MODEL), ("response_format", "verbose_json"),
              ("timestamp_granularities[]", "word"), ("timestamp_granularities[]", "segment"),
              ("temperature", "0")]
    if language:
        fields.append(("language", language))
    body, ctype = _multipart(fields, "file", audio_path)
    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(f"{GROQ_BASE}/audio/transcriptions", data=body, headers={
            "Authorization": f"Bearer {api_key}", "Content-Type": ctype, "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            log(f"  [WARN] Whisper attempt {attempt}: HTTP {e.code} {detail}")
            if e.code == 400:
                break  # bad request won't fix itself on retry
            wait = float(e.headers.get("retry-after") or 30) if e.code == 429 else 10
            if attempt < MAX_RETRIES:
                time.sleep(min(wait, 120))
        except Exception as e:
            log(f"  [WARN] Whisper attempt {attempt}: {e}")
            if attempt < MAX_RETRIES:
                time.sleep(10)
    raise RuntimeError(f"Whisper failed for {audio_path}")


def transcribe(api_key: str, video: str, work: str, language: str | None) -> dict:
    """Returns {"segments": [{start,end,text}], "words": [{start,end,word}]} in source time."""
    cache = os.path.join(work, "transcript.json")
    if os.path.exists(cache):
        log("  [SKIP] transcript cached")
        with open(cache) as f:
            return json.load(f)

    total = duration_of(video)
    segments, words = [], []
    offset = 0.0
    idx = 0
    # Skip a trailing sliver (keyframe-aligned downloads run a hair long): Whisper
    # rejects near-empty audio with HTTP 400.
    while total - offset > 2:
        chunk = os.path.join(work, f"audio_{idx:03d}.mp3")
        chunk_cache = os.path.join(work, f"asr_{idx:03d}.json")
        if os.path.exists(chunk_cache):
            with open(chunk_cache) as f:
                res = json.load(f)
        else:
            run(["ffmpeg", "-y", "-v", "error", "-ss", str(offset), "-t", str(AUDIO_CHUNK_SEC),
                 "-i", video, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", chunk])
            log(f"  [ASR] chunk {idx} @ {offset:.0f}s / {total:.0f}s")
            res = _whisper(api_key, chunk, language)
            os.remove(chunk)
            with open(chunk_cache, "w") as f:
                json.dump(res, f)
        for s in res.get("segments", []):
            segments.append({"start": s["start"] + offset, "end": s["end"] + offset,
                             "text": s["text"].strip()})
        for w in res.get("words", []):
            words.append({"start": w["start"] + offset, "end": w["end"] + offset,
                          "word": w["word"].strip()})
        offset += AUDIO_CHUNK_SEC
        idx += 1

    data = {"segments": segments, "words": words}
    with open(cache, "w") as f:
        json.dump(data, f)
    return data


# ── Highlight picking (Groq LLM) ────────────────────────────────────────────

def _call_llm(api_key: str, prompt: str) -> dict | None:
    body = json.dumps({
        "model": GROQ_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.4,
        "max_tokens": 2000,
        "response_format": {"type": "json_object"},
    }).encode()
    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(f"{GROQ_BASE}/chat/completions", data=body, headers={
            "Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
            "User-Agent": UA, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return json.loads(json.loads(resp.read().decode())["choices"][0]["message"]["content"])
        except Exception as e:
            log(f"  [WARN] LLM attempt {attempt}: {e}")
            if attempt < MAX_RETRIES:
                time.sleep(LLM_CALL_GAP_SEC)
    return None


def pick_highlights(api_key: str, transcript: dict, campaign: dict) -> list:
    segs = transcript["segments"]
    if not segs:
        return []
    min_len, max_len = campaign.get("clip_seconds", [20, 60])
    brief = campaign.get("brief", "")
    lang = campaign.get("caption_language", "English")
    candidates = []
    t0, t_end = segs[0]["start"], segs[-1]["end"]
    win_start = t0
    first = True
    while win_start < t_end:
        win = [s for s in segs if win_start <= s["start"] < win_start + TRANSCRIPT_WINDOW_SEC]
        win_start += TRANSCRIPT_WINDOW_SEC
        if len(" ".join(s["text"] for s in win).split()) < 80:
            continue
        lines = "\n".join(f"[{s['start']:.1f}] {s['text']}" for s in win)
        prompt = f"""You are an expert short-form video editor clipping a long video for TikTok/Reels/Shorts.

Campaign: {campaign.get('name', '')}
Brief / what the campaign wants: {brief}

Below is a transcript slice; each line starts with its start time in seconds.
Pick up to 2 moments that would work as standalone viral clips for people who
have never heard of this brand. Each clip must be {min_len}-{max_len} seconds.

The FIRST SENTENCE decides everything: viewers swipe away in 1-2 seconds.
- "start" must be the start of a sentence that works as an opener on its own:
  a bold claim, a confession, a number with stakes, a question, a conflict.
- Never start on setup or mid-thought ("and then...", "so yeah...", "which was...",
  "I started with..."). If the strong line comes after setup, start AT the strong line.
- The clip needs a payoff: a lesson, a turn, a confession, a hot take, a real number.
- "end" lands right after the payoff, before the interviewer's next question.
- No context needed: a stranger must follow it without the rest of the video.
- Score honestly. 9-10 only if the opening line alone would stop a scroll.

Skip (return an empty list) rather than pick weak moments. Never pick: giveaways,
prizes, contests, discount codes, promos, greetings, stream logistics, sponsor
talk, product feature lists, people reading chat.

The "hook" is the on-screen title, shown from second 0. Rules:
- One clear idea, max 7 words, {lang}, no emojis.
- Aggressive and specific: tension, a mistake, a loss, a secret, a contrarian claim.
- It must match what is said; never contradict the clip (e.g. not "crash" when he won).
- Avoid the overused "From $X to $Y" template.
  Bad:  "From $300 to $900: My Ego Crash"   (confusing, templated)
  Bad:  "Win a Dubai Drift Trip 🎉"          (promo, nobody cares)
  Good: "His ego blew up his account"
  Good: "Debt collectors were at his door"
No false claims or misleading clickbait: the clip must deliver what the hook promises.

Return JSON: {{"clips": [{{"start": <sec>, "end": <sec>, "score": <1-10 virality>,
"hook": "<on-screen title>", "why": "<one line: what the first sentence is and why it stops a scroll>"}}]}}

TRANSCRIPT:
{lines}"""
        if not first:
            time.sleep(LLM_CALL_GAP_SEC)
        first = False
        res = _call_llm(api_key, prompt) or {}
        for c in res.get("clips", []):
            try:
                c["start"], c["end"], c["score"] = float(c["start"]), float(c["end"]), float(c.get("score", 0))
                candidates.append(c)
            except (KeyError, TypeError, ValueError):
                continue
        log(f"  [LLM] window done, {len(candidates)} candidates so far")
    return candidates


def _clean_start(transcript: dict, t: float, max_skip: int = 5) -> float:
    """Snap `t` to its segment start, then skip leading filler/connective words
    ("Yeah. And yeah, and when I won..." -> "when I won...") so the clip opens
    on real content, not mid-thought."""
    segs = transcript["segments"]
    idx = [s["start"] for s in segs if s["start"] <= t + 0.5]
    start = idx[-1] if idx else t
    all_words = [w for w in transcript.get("words", []) if w["word"]]
    first = next((i for i, w in enumerate(all_words) if w["start"] >= start - 0.05), None)
    if first is None:
        return start

    def bare(w):
        return re.sub(r"[^a-z']", "", w["word"].lower())

    i = first
    while i < min(first + max_skip, len(all_words)) and bare(all_words[i]) in WEAK_OPENERS:
        i += 1
    if i >= len(all_words) or bare(all_words[i]) in WEAK_OPENERS:
        return start
    # Segment split mid-sentence ("...there | is no trader"): pull back the words
    # since the last sentence end, unless they are filler.
    for _ in range(3):
        if i == 0 or all_words[i]["word"].strip()[:1].isupper():
            break
        prev = all_words[i - 1]
        if re.search(r"[.?!,]$", prev["word"].strip()) or bare(prev) in WEAK_OPENERS:
            break
        i -= 1
    return round(all_words[i]["start"], 2)


def snap_and_select(candidates: list, transcript: dict, campaign: dict, count: int,
                    taken: list | None = None) -> list:
    """Snap to sentence boundaries, enforce length, drop overlaps, keep top `count`."""
    segs = transcript["segments"]
    min_len, max_len = campaign.get("clip_seconds", [20, 60])
    chosen = []
    for c in sorted(candidates, key=lambda c: -c["score"]):
        start = _clean_start(transcript, c["start"])
        ends = [s["end"] for s in segs if s["end"] >= c["end"] - 0.5]
        end = min(ends) if ends else c["end"]
        if end - start > max_len:
            end = start + max_len
        if end - start < min_len:
            continue
        if any(start < o["end"] and end > o["start"] for o in chosen + (taken or [])):
            continue
        chosen.append({**c, "start": round(start, 2), "end": round(end, 2)})
        if len(chosen) >= count:
            break
    return sorted(chosen, key=lambda c: c["start"])


# ── Rendering ───────────────────────────────────────────────────────────────

def _ass_time(t: float) -> str:
    t = max(t, 0)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _ass_text(s: str) -> str:
    # The server font has no emoji glyphs (they render as boxes), so drop them
    # from burned-in text; the post caption keeps them.
    s = re.sub(r"[\U0001F000-\U0001FFFF☀-➿️‍]", "", s)
    return re.sub(r"[{}\\]", "", s).replace("\n", " ").strip()


def apply_fixes(words: list, fixes: dict) -> list:
    """Replace mis-transcribed phrases (1-3 words, case-insensitive) in a word list.

    fixes: {"funding tips": "FundingPips", "emi": "EMI"}. Matching ignores
    punctuation; the replacement keeps the first word's start and last word's end.
    """
    if not fixes:
        return words
    norm = lambda x: re.sub(r"[^a-z0-9$£%']", "", x.lower())
    table = {tuple(k.lower().split()): v for k, v in fixes.items()}
    out, i = [], 0
    while i < len(words):
        for n in (3, 2, 1):
            key = tuple(norm(w["word"]) for w in words[i:i + n])
            if len(key) == n and key in table:
                trail = re.sub(r"^.*?([.,!?]*)$", r"\1", words[i + n - 1]["word"])
                out.append({"start": words[i]["start"], "end": words[i + n - 1]["end"],
                            "word": table[key] + trail})
                i += n
                break
        else:
            out.append(words[i])
            i += 1
    return out


def build_ass(clip: dict, words: list, campaign: dict, path: str):
    start, end = clip["start"], clip["end"]
    dur = end - start
    group = campaign.get("caption_words_per_line", 3)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,DejaVu Sans,86,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,6,2,2,60,60,520,1
Style: Hook,DejaVu Sans,72,&H0000E5FF,&H0000E5FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,6,2,8,60,60,330,1
Style: Disc,DejaVu Sans,44,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,3,1,8,60,60,120,1
Style: Pin,DejaVu Sans,44,&H00FFFFFF,&H00FFFFFF,&H00000000,&HB4000000,-1,0,0,0,100,100,0,0,3,14,0,2,60,60,250,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []
    hook = clip.get("hook", "")
    if hook:
        events.append(f"Dialogue: 1,{_ass_time(0)},{_ass_time(dur)},Hook,,0,0,0,,{_ass_text(hook.upper())}")
    pinned = campaign.get("on_screen_persistent")  # e.g. a required discount code
    if pinned:
        events.append(f"Dialogue: 1,{_ass_time(0)},{_ass_time(dur)},Pin,,0,0,0,,{_ass_text(pinned)}")
    disclosure = campaign.get("on_screen_disclosure")
    if disclosure:
        events.append(f"Dialogue: 1,{_ass_time(0)},{_ass_time(min(3, dur))},Disc,,0,0,0,,{_ass_text(disclosure)}")

    clip_words = [w for w in words if w["start"] >= start - 0.05 and w["end"] <= end + 0.05 and w["word"]]
    clip_words = apply_fixes(clip_words, campaign.get("transcript_fixes"))
    for i in range(0, len(clip_words), group):
        g = clip_words[i:i + group]
        g_start = g[0]["start"] - start
        nxt = clip_words[i + group]["start"] - start if i + group < len(clip_words) else g[-1]["end"] - start
        g_end = max(nxt, g[-1]["end"] - start)
        text = " ".join(_ass_text(w["word"]).upper() for w in g)
        events.append(f"Dialogue: 0,{_ass_time(g_start)},{_ass_time(min(g_end, dur))},Cap,,0,0,0,,{text}")

    with open(path, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(events) + "\n")


def video_size(path: str) -> tuple:
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
               "stream=width,height", "-of", "csv=p=0:s=x", path]).stdout.strip()
    w, h = out.split("x")[:2]
    return int(w), int(h)


# Punch-in presets cycled on every cut: (zoom, horizontal focus 0=left..1=right)
CUT_PRESETS = [(1.0, 0.5), (1.22, 0.5), (1.12, 0.35), (1.3, 0.55), (1.08, 0.65)]


def _even(x: float) -> int:
    return max(2, int(round(x / 2)) * 2)


def _foreground(src_w: int, src_h: int, dur: float, campaign: dict) -> tuple:
    """Filter chain [fgsrc] -> [fg] plus the box the foreground fills.

    layout "blur": full-width source centered over a blurred copy (16:9 sources).
      crop_aspect (w/h, e.g. 0.8 for 4:5) first crops the source narrower, so
      the speaker fills more of the frame and less of it is blur.
    layout "fill": source cropped to fill the whole 9:16 frame (vertical sources).
    focus_x (0..1, default 0.5): horizontal centre of the crop in the source,
      i.e. where the speaker sits.
    dynamic_cuts: re-frame (zoom/pan) every cut_seconds, the "active editing"
    many campaigns require instead of a static re-upload.
    """
    if campaign.get("layout", "blur") == "fill":
        box_w, box_h = W, H
        if src_w / src_h > W / H:   # wider than 9:16: crop the sides
            bh, bw = src_h, src_h * W / H
        else:                       # taller: crop top/bottom
            bw, bh = src_w, src_w * H / W
    else:
        aspect = campaign.get("crop_aspect")
        bw = min(src_w, src_h * aspect) if aspect else src_w
        bh = src_h
        box_w, box_h = W, min(H, _even(W * bh / bw))
    focus = float(campaign.get("focus_x", 0.5))
    bx = min(max(focus * src_w - bw / 2, 0), src_w - bw)
    by = (src_h - bh) / 2

    def crop(z: float, xf: float) -> str:
        cw, ch = _even(bw / z), _even(bh / z)
        x = int(bx + (bw - cw) * xf)
        y = int(by + (bh - ch) / 2)
        return f"crop={cw}:{ch}:{x}:{y},scale={box_w}:{box_h},setsar=1"

    if not campaign.get("dynamic_cuts"):
        return f"[fgsrc]{crop(1.0, 0.5)}[fg]", box_w, box_h

    step = float(campaign.get("cut_seconds", 2.2))
    bounds = []
    t = 0.0
    while t < dur - 0.05:
        bounds.append((t, min(t + step, dur)))
        t += step
    n = len(bounds)
    parts = [f"[fgsrc]split={n}" + "".join(f"[c{i}]" for i in range(n))]
    for i, (a, b) in enumerate(bounds):
        z, xf = CUT_PRESETS[i % len(CUT_PRESETS)]
        parts.append(f"[c{i}]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS,{crop(z, xf)}[s{i}]")
    parts.append("".join(f"[s{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[fg]")
    return ";".join(parts), box_w, box_h


def render_clip(source: str, clip: dict, ass_path: str, out_path: str, campaign: dict | None = None):
    """Vertical 1080x1920 render with burned-in captions (see _foreground for layouts)."""
    campaign = campaign or {}
    ass_escaped = ass_path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    src_w, src_h = video_size(source)
    fg_chain, box_w, box_h = _foreground(src_w, src_h, clip["end"] - clip["start"], campaign)
    if box_h >= H:
        vf = f"[0:v]fps=30,setpts=PTS-STARTPTS[fgsrc];{fg_chain};[fg]ass='{ass_escaped}'[v]"
    else:
        vf = (
            f"[0:v]fps=30,setpts=PTS-STARTPTS,split=2[bg][fgsrc];"
            f"[bg]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=25:2,eq=brightness=-0.08[bgb];"
            f"{fg_chain};"
            f"[bgb][fg]overlay=(W-w)/2:(H-h)/2,ass='{ass_escaped}'[v]"
        )
    run([
        "ffmpeg", "-y", "-v", "error",
        "-ss", str(clip["start"]), "-to", str(clip["end"]), "-i", source,
        "-filter_complex", vf, "-map", "[v]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out_path,
    ], timeout=900)


def compose_caption(clip: dict, campaign: dict) -> str:
    parts = [clip.get("hook", "")]
    if campaign.get("caption_suffix"):
        parts.append(campaign["caption_suffix"])
    tags = " ".join(campaign.get("mentions", []) + campaign.get("hashtags", []))
    if tags:
        parts.append(tags)
    if campaign.get("caption_disclosure"):
        parts.append(campaign["caption_disclosure"])
    return " ".join(p for p in parts if p).strip()


# ── Main ────────────────────────────────────────────────────────────────────

def rerender(manifest_path: str, campaign: dict):
    """Re-render a manifest's clips in place, using its (possibly hand-edited) hooks."""
    with open(manifest_path) as f:
        manifest = json.load(f)
    work = manifest.get("work_dir")
    if not work:
        sys.exit("manifest has no work_dir (made by an older version); re-run the campaign instead")
    with open(os.path.join(work, "transcript.json")) as f:
        transcript = json.load(f)
    source = os.path.join(work, "source.mp4")
    campaign = _for_source(campaign, manifest.get("source"))
    for i, clip in enumerate(manifest["clips"], 1):
        ass = os.path.join(work, f"clip_{i}.ass")
        build_ass(clip, transcript["words"], campaign, ass)
        render_clip(source, clip, ass, clip["file"], campaign)
        clip["caption"] = compose_caption(clip, campaign)
        log(f"  [OK] {clip['file']} {clip.get('hook', '')}")
    with open(manifest_path, "w") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    print(json.dumps(manifest, indent=2, ensure_ascii=False))


def _sources(campaign: dict, include_paused: bool = False) -> list:
    """Normalize sources[] (URL strings or {"url", "window", ...} dicts) to dicts.

    A source with "paused": true is skipped by the daily rotation.
    """
    out = []
    for src in campaign.get("sources") or []:
        src = src if isinstance(src, dict) else {"url": src}
        if include_paused or not src.get("paused"):
            out.append(src)
    return out


# Per-source keys that override the campaign's render settings.
SOURCE_OVERRIDES = ("layout", "crop_aspect", "focus_x", "dynamic_cuts", "cut_seconds")


def _for_source(campaign: dict, source_url: str | None) -> dict:
    """Campaign settings with that source's render overrides applied."""
    for src in _sources(campaign, include_paused=True):
        if src["url"] == source_url:
            return {**campaign, **{k: src[k] for k in SOURCE_OVERRIDES if k in src}}
    return campaign


def _slug(campaign: dict) -> str:
    return re.sub(r"[^a-z0-9]+", "-", campaign.get("name", "campaign").lower()).strip("-")


def _work_dir(campaign: dict, source_url: str, window: str | None, out_root: str) -> str:
    src_id = re.sub(r"[^A-Za-z0-9]+", "_", source_url)[-40:] + (("_" + window.replace(":", "")) if window else "")
    work = os.path.join(out_root, _slug(campaign), "work", src_id)
    os.makedirs(work, exist_ok=True)
    return work


def prefetch(campaign: dict, out_root: str) -> bool:
    """Download every source not cached yet. True when all of them are cached.

    Shared Drive files often hit Google's download quota ("Quota exceeded") for
    hours at a time; an hourly cron with this retries until each one lands.
    Once cached, source.mp4 is reused forever, so the daily run never needs Drive.
    """
    ok = True
    for src in _sources(campaign, include_paused=True):
        work = _work_dir(campaign, src["url"], src.get("window"), out_root)
        path = os.path.join(work, "source.mp4")
        if os.path.exists(path) and _is_video(path):
            continue
        try:
            download_source(src["url"], work, src.get("window"))
            log(f"  [OK] cached {src['url']}")
        except Exception as e:
            detail = getattr(e, "stderr", None) or e
            log(f"  [WAIT] {src['url']}: {str(detail).strip()[-200:]} (retrying next hour)")
            ok = False
    return ok


def run_source(api_key: str, campaign: dict, source_url: str, window: str | None, count: int,
               out_root: str, exclude: list | None = None) -> dict | None:
    """Download/transcribe/pick/render clips from one source. Returns the manifest or None.

    Highlight candidates are cached per source (candidates.json), so later runs
    (e.g. --daily) only re-select and render, without spending LLM quota again.
    `exclude` holds [start, end] ranges already used, which are never re-clipped.
    """
    work = _work_dir(campaign, source_url, window, out_root)
    campaign = _for_source(campaign, source_url)

    log(f"[1/4] Download {source_url}")
    source = download_source(source_url, work, window)
    log("[2/4] Transcribe")
    transcript = transcribe(api_key, source, work, campaign.get("source_language"))

    cand_path = os.path.join(work, f"candidates_v{PICK_VERSION}.json")
    if os.path.exists(cand_path):
        with open(cand_path) as f:
            candidates = json.load(f)
        log(f"[3/4] {len(candidates)} cached highlight candidates")
    else:
        log(f"[3/4] Pick highlights ({len(transcript['segments'])} segments)")
        candidates = pick_highlights(api_key, transcript, campaign)
        with open(cand_path, "w") as f:
            json.dump(candidates, f, indent=2, ensure_ascii=False)

    used = [{"start": a, "end": b} for a, b in (exclude or [])]
    clips = snap_and_select(candidates, transcript, campaign, count, taken=used)
    if not clips:
        log("No unused highlights left in this source")
        return None

    out_dir = os.path.join(out_root, _slug(campaign), datetime.now().strftime("%Y%m%d_%H%M%S"))
    os.makedirs(out_dir, exist_ok=True)
    log(f"[4/4] Render {len(clips)} clips")
    results = []
    for i, clip in enumerate(clips, 1):
        ass = os.path.join(work, f"clip_{i}.ass")
        mp4 = os.path.join(out_dir, f"clip_{i}.mp4")
        build_ass(clip, transcript["words"], campaign, ass)
        try:
            render_clip(source, clip, ass, mp4, campaign)
        except subprocess.CalledProcessError as e:
            log(f"  [ERR] clip {i}: {e.stderr[-400:]}")
            continue
        results.append({"file": mp4, "start": clip["start"], "end": clip["end"],
                        "score": clip["score"], "hook": clip.get("hook", ""), "why": clip.get("why", ""),
                        "caption": compose_caption(clip, campaign)})
        log(f"  [OK] {mp4} ({clip['end'] - clip['start']:.0f}s, score {clip['score']:.0f}) {clip.get('hook', '')}")
    if not results:
        return None

    manifest = {"campaign": campaign.get("name"), "source": source_url, "window": window,
                "work_dir": work, "out_dir": out_dir,
                "created": datetime.now().isoformat(timespec="seconds"), "clips": results}
    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    return manifest


def run_daily(api_key: str, campaign: dict, count: int, out_root: str) -> dict | None:
    """Next unused clip(s), rotating through sources[]; remembers what was used.

    State lives in <out_root>/<campaign>/state.json:
      {"source_index": i, "used": {source_url: [[start, end], ...]}}
    """
    sources = _sources(campaign)
    if not sources:
        sys.exit("campaign has no sources[]")
    state_path = os.path.join(out_root, _slug(campaign), "state.json")
    state = {"source_index": 0, "used": {}}
    if os.path.exists(state_path):
        with open(state_path) as f:
            state = json.load(f)

    for step in range(len(sources)):
        idx = (state.get("source_index", 0) + step) % len(sources)
        src = sources[idx]
        used = state["used"].get(src["url"], [])
        try:
            manifest = run_source(api_key, campaign, src["url"], src.get("window"), count, out_root, used)
        except Exception as e:   # one broken source (Drive quota, dead link) must not stop the day
            detail = getattr(e, "stderr", None) or e
            log(f"  [ERR] source {idx} failed, trying the next one: {str(detail).strip()[-300:]}")
            continue
        if manifest:
            state["used"][src["url"]] = used + [[c["start"], c["end"]] for c in manifest["clips"]]
            state["source_index"] = (idx + 1) % len(sources)   # vary the source day to day
            os.makedirs(os.path.dirname(state_path), exist_ok=True)
            with open(state_path, "w") as f:
                json.dump(state, f, indent=2)
            return manifest
    log("No source produced a clip (all failed or used up): check the errors above, "
        "or add more sources[] to the campaign config")
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("campaign", help="campaign config JSON")
    ap.add_argument("--source", help="override source URL (default: first in config)")
    ap.add_argument("--window", help="only this part of the source, e.g. 0:30:00-1:30:00")
    ap.add_argument("--count", type=int, help="clips to render (default from config)")
    ap.add_argument("--out", default=OUTPUT_ROOT)
    ap.add_argument("--daily", action="store_true",
                    help="render the next unused clip(s), rotating sources and skipping "
                         "moments already used (for the scheduled run)")
    ap.add_argument("--rerender", metavar="MANIFEST",
                    help="re-render the clips of an existing manifest (after editing hooks "
                         "or transcript_fixes); skips download, transcription and picking")
    ap.add_argument("--prefetch", action="store_true",
                    help="only download sources[] not cached yet (hourly cron; works "
                         "around Google Drive's 'Quota exceeded'); exit 3 if any is pending")
    args = ap.parse_args()

    if args.prefetch:
        with open(args.campaign) as f:
            sys.exit(0 if prefetch(json.load(f), args.out) else 3)

    api_key = os.environ.get("GROQ_API_KEY", "")
    if not api_key:
        log("GROQ_API_KEY not set")
        sys.exit(1)
    with open(args.campaign) as f:
        campaign = json.load(f)
    if args.rerender:
        rerender(args.rerender, campaign)
        return

    count = args.count or campaign.get("clips_per_run", 3)
    if args.daily:
        manifest = run_daily(api_key, campaign, count, args.out)
    else:
        first = (_sources(campaign) or [{}])[0]
        source_url = args.source or first.get("url")
        window = args.window or (None if args.source else first.get("window"))
        if not source_url:
            sys.exit("No source URL: pass --source or set sources[] in the campaign config")
        manifest = run_source(api_key, campaign, source_url, window, count, args.out)
    if not manifest:
        sys.exit(2)
    print(json.dumps(manifest, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
