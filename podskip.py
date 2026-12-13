"""podskip: skip podcast ads on Spotify by analyzing the episode's public RSS audio.

Pipeline for an episode:
  Spotify "now playing"  ->  find the show's RSS feed (iTunes Search API)
  -> download the matching episode MP3  ->  transcribe locally (faster-whisper)
  -> an LLM labels ad segments  ->  cache/<episode_id>/ads.json

The LLM is a free local model through Ollama by default (PODSKIP_LLM=ollama), or
Claude through the Anthropic API (PODSKIP_LLM=claude).

The watcher polls Spotify and seeks past cached ad ranges on whatever device is
playing (your phone included: Spotify Connect lets the Web API control it).

Usage:
  python podskip.py analyze            # analyze the episode playing right now
  python podskip.py watch              # keep running: analyze new episodes + skip ads
  python podskip.py show <episode_id>  # print cached ad ranges
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

import requests

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "cache"
USER_AGENT = "podskip/0.1"
DRIFT_TOLERANCE_S = 10.0  # max |RSS duration - Spotify duration| to trust timestamps
SKIP_MIN_CONFIDENCE = 0.6
POLL_SECONDS = 1.5

# Ad-detection backend: "ollama" (free, local) or "claude" (Anthropic API, paid).
LLM_BACKEND = os.environ.get("PODSKIP_LLM", "ollama").lower()
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
if not OLLAMA_HOST.startswith("http"):
    OLLAMA_HOST = "http://" + OLLAMA_HOST
OLLAMA_MODEL = os.environ.get("PODSKIP_OLLAMA_MODEL", "qwen3.6:27b")
OLLAMA_THINK = os.environ.get("PODSKIP_OLLAMA_THINK", "0") == "1"  # thinking is slow on CPU
OLLAMA_NUM_CTX = 16384     # context window per request; a 15-min chunk is ~6k tokens
CHUNK_SECONDS = 15 * 60    # the local model reads the transcript in windows this long...
CHUNK_OVERLAP_S = 2 * 60   # ...overlapping by this much, so an ad at a boundary is seen whole
MERGE_GAP_S = 5.0          # detections closer than this (across chunks) are one ad break


def log(msg: str) -> None:
    print(time.strftime("[%H:%M:%S] ") + msg, flush=True)


def fmt(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


# --------------------------------------------------------------------------- Spotify

def spotify_client():
    import spotipy
    from spotipy.oauth2 import SpotifyOAuth

    for var in ("SPOTIPY_CLIENT_ID", "SPOTIPY_CLIENT_SECRET"):
        if not os.environ.get(var):
            sys.exit(f"Missing {var}. See README.md, 'Spotify setup'.")
    auth = SpotifyOAuth(
        scope="user-read-playback-state user-modify-playback-state",
        redirect_uri=os.environ.get("SPOTIPY_REDIRECT_URI", "http://127.0.0.1:8888/callback"),
        cache_path=str(ROOT / ".spotify_token"),
        open_browser=True,
    )
    return spotipy.Spotify(auth_manager=auth, requests_timeout=10, retries=3)


def now_playing_episode(sp) -> dict | None:
    """Return {'id','name','show','duration_s','release_date','progress_s','is_playing'} or None."""
    pb = sp.current_playback(additional_types="episode")
    if not pb or not pb.get("item") or pb["item"].get("type") != "episode":
        return None
    item = pb["item"]
    return {
        "id": item["id"],
        "name": item["name"],
        "show": item["show"]["name"],
        "duration_s": item["duration_ms"] / 1000,
        "release_date": item.get("release_date", ""),
        "progress_s": (pb.get("progress_ms") or 0) / 1000,
        "is_playing": pb.get("is_playing", False),
    }


# --------------------------------------------------------------------------- RSS lookup

def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", s.lower()).strip()


def find_feed_url(show_name: str) -> str | None:
    r = requests.get(
        "https://itunes.apple.com/search",
        params={"term": show_name, "media": "podcast", "entity": "podcast", "limit": 10},
        headers={"User-Agent": USER_AGENT},
        timeout=15,
    )
    r.raise_for_status()
    best, best_score = None, 0.0
    for res in r.json().get("results", []):
        if not res.get("feedUrl"):
            continue
        score = difflib.SequenceMatcher(None, _norm(show_name), _norm(res.get("collectionName", ""))).ratio()
        if score > best_score:
            best, best_score = res["feedUrl"], score
    return best if best_score >= 0.75 else None


def find_episode_audio(feed_url: str, episode_name: str, release_date: str) -> tuple[str, str] | None:
    """Return (audio_url, rss_title) for the feed entry that best matches the Spotify episode."""
    import feedparser

    feed = feedparser.parse(feed_url, agent=USER_AGENT)
    best, best_score = None, 0.0
    for entry in feed.entries:
        audio = next((e.get("href") for e in entry.get("enclosures", []) if "audio" in e.get("type", "audio")), None)
        if not audio:
            continue
        score = difflib.SequenceMatcher(None, _norm(episode_name), _norm(entry.get("title", ""))).ratio()
        published = entry.get("published_parsed")
        if release_date and published and time.strftime("%Y-%m-%d", published) == release_date:
            score += 0.15
        if score > best_score:
            best, best_score = (audio, entry.get("title", "")), score
    return best if best_score >= 0.6 else None


def download(url: str, dest: Path) -> None:
    tmp = dest.with_suffix(".part")
    with requests.get(url, stream=True, headers={"User-Agent": USER_AGENT}, timeout=30) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 16):
                f.write(chunk)
    tmp.replace(dest)


# --------------------------------------------------------------------------- Transcription

_whisper = None
_whisper_lock = threading.Lock()


def transcribe(audio: Path) -> dict:
    global _whisper
    from faster_whisper import WhisperModel

    with _whisper_lock:  # one transcription at a time; the CPU is the bottleneck
        if _whisper is None:
            size = os.environ.get("PODSKIP_WHISPER_MODEL", "small")
            log(f"Loading Whisper model '{size}' (first run downloads it)...")
            _whisper = WhisperModel(size, device="cpu", compute_type="int8")
        segments, info = _whisper.transcribe(str(audio), beam_size=1, vad_filter=True)
        out, last_report = [], 0.0
        for seg in segments:
            out.append({"start": round(seg.start, 1), "end": round(seg.end, 1), "text": seg.text.strip()})
            if seg.end - last_report > 300:
                log(f"  transcribed {fmt(seg.end)} / {fmt(info.duration)}")
                last_report = seg.end
    return {"duration_s": info.duration, "segments": out}


# --------------------------------------------------------------------------- Ad detection

AD_SCHEMA = {
    "type": "object",
    "properties": {
        "ads": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "start": {"type": "number", "description": "seconds"},
                    "end": {"type": "number", "description": "seconds"},
                    "kind": {"type": "string", "enum": ["host_read", "inserted", "self_promo"]},
                    "sponsor": {"type": "string"},
                    "confidence": {"type": "number"},
                },
                "required": ["start", "end", "kind", "sponsor", "confidence"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["ads"],
    "additionalProperties": False,
}

AD_PROMPT = """Below is a timestamped podcast transcript. Each line is "[start-end] text", times in seconds.

Find every advertisement segment:
- host_read: the host reads a sponsor message ("this episode is brought to you by...", promo codes, "go to example.com/show").
- inserted: a separate pre-produced ad, often a different voice and topic, dropped into the episode.
- self_promo: plugs for the show's own merch, Patreon, live tours, or other podcasts from the network.

Rules:
- start = start time of the first line of the ad; end = end time of the last line of the ad, so playback resumes right where the show's content resumes.
- Merge back-to-back ads into one segment (list sponsors comma-separated).
- Include short transition lines that belong to the ad break ("we'll be right back", "and now back to the show") inside the segment.
- Do NOT flag a guest discussing their own work as part of the conversation, or brief passing mentions.
- Do NOT flag the hosts talking ABOUT advertising, sponsors, or brand deals as a topic (e.g. discussing
  a sponsorship that happened, or how ads work). An ad is a message delivered TO the listener that
  pitches a product or service: it typically names it, says why to buy it, and gives a URL, promo
  code, or call to action. Conversation that merely mentions a brand is not an ad.
- confidence: 0-1, how sure you are this whole span is ad content.
- If there are no ads, return an empty list.
{scope}
Show: {show}
Episode: {episode}

Transcript:
{transcript}"""

CHUNK_SCOPE = """- This is only part of the episode, {start} to {end} seconds. An ad may be cut off at the
  first or last line; still report the part of it that is in this excerpt.
"""


def _transcript_lines(segments: list[dict]) -> str:
    return "\n".join(f"[{s['start']}-{s['end']}] {s['text']}" for s in segments)


def detect_ads(transcript: dict, show: str, episode: str) -> list[dict]:
    if LLM_BACKEND == "claude":
        return detect_ads_claude(transcript, show, episode)
    if LLM_BACKEND == "ollama":
        return detect_ads_ollama(transcript, show, episode)
    raise RuntimeError(f"Unknown PODSKIP_LLM={LLM_BACKEND!r}; use 'ollama' or 'claude'.")


def detector_name() -> str:
    return "claude-opus-5-5" if LLM_BACKEND == "claude" else f"ollama:{OLLAMA_MODEL}"


def detect_ads_claude(transcript: dict, show: str, episode: str) -> list[dict]:
    import anthropic

    lines = _transcript_lines(transcript["segments"])
    client = anthropic.Anthropic()
    with client.beta.messages.stream(
        model="claude-opus-5-5",
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": AD_SCHEMA}},
        messages=[{"role": "user", "content": AD_PROMPT.format(scope="", show=show, episode=episode, transcript=lines)}],
    ) as stream:
        msg = stream.get_final_message()
    if msg.stop_reason == "refusal":
        raise RuntimeError("Claude declined to analyze this transcript.")
    if msg.stop_reason == "max_tokens":
        raise RuntimeError("Ad-detection output was cut off (max_tokens).")
    text = next(b.text for b in msg.content if b.type == "text")
    ads = json.loads(text)["ads"]
    return sorted(ads, key=lambda a: a["start"])


def _chunks(segments: list[dict]) -> list[list[dict]]:
    """Split transcript segments into overlapping windows of ~CHUNK_SECONDS."""
    if not segments:
        return []
    out, start, last_end = [], 0.0, segments[-1]["end"]
    while True:
        end = start + CHUNK_SECONDS
        chunk = [s for s in segments if s["end"] > start and s["start"] < end]
        if chunk:
            out.append(chunk)
        if end >= last_end:
            return out
        start = end - CHUNK_OVERLAP_S


def _ollama_ads(prompt: str) -> list[dict]:
    """One request to the local model; returns its raw 'ads' list."""
    body = {
        "model": OLLAMA_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "format": AD_SCHEMA,
        "think": OLLAMA_THINK,
        "options": {"num_ctx": OLLAMA_NUM_CTX, "temperature": 0.2},
    }
    try:
        r = requests.post(f"{OLLAMA_HOST}/api/chat", json=body, timeout=3600)
    except requests.ConnectionError:
        raise RuntimeError(f"Can't reach Ollama at {OLLAMA_HOST}. Is it running? (start the Ollama app)")
    if r.status_code != 200:
        raise RuntimeError(f"Ollama error {r.status_code}: {r.text[:300]}")
    data = r.json()
    if data.get("done_reason") == "length":
        raise RuntimeError("Local model output was cut off (context or length limit).")
    return json.loads(data["message"]["content"])["ads"]


def _clean(ads: list[dict], lo: float, hi: float) -> list[dict]:
    """Drop or fix malformed entries a local model may produce; clamp to the chunk's time span."""
    out = []
    for a in ads:
        try:
            start, end = max(float(a["start"]), lo), min(float(a["end"]), hi)
            conf = min(max(float(a["confidence"]), 0.0), 1.0)
        except (KeyError, TypeError, ValueError):
            continue
        if end - start < 2:  # nothing useful to skip
            continue
        kind = a.get("kind") if a.get("kind") in ("host_read", "inserted", "self_promo") else "inserted"
        out.append({"start": round(start, 1), "end": round(end, 1), "kind": kind,
                    "sponsor": str(a.get("sponsor", "")).strip(), "confidence": round(conf, 2)})
    return out


def _merge(ads: list[dict]) -> list[dict]:
    """Merge overlapping or back-to-back detections (e.g. the same ad seen in two chunks)."""
    merged: list[dict] = []
    for a in sorted(ads, key=lambda a: a["start"]):
        if merged and a["start"] <= merged[-1]["end"] + MERGE_GAP_S:
            m = merged[-1]
            if a["end"] - a["start"] > m["end"] - m["start"]:
                m["kind"] = a["kind"]
            m["end"] = max(m["end"], a["end"])
            m["confidence"] = max(m["confidence"], a["confidence"])
            names = [n.strip() for n in (m["sponsor"] + "," + a["sponsor"]).split(",") if n.strip()]
            m["sponsor"] = ", ".join(dict.fromkeys(names))
        else:
            merged.append(dict(a))
    return merged


def detect_ads_ollama(transcript: dict, show: str, episode: str) -> list[dict]:
    chunks = _chunks(transcript["segments"])
    found: list[dict] = []
    for i, chunk in enumerate(chunks, 1):
        lo, hi = chunk[0]["start"], chunk[-1]["end"]
        log(f"  [{OLLAMA_MODEL}] part {i}/{len(chunks)} ({fmt(lo)} -> {fmt(hi)})...")
        prompt = AD_PROMPT.format(
            scope=CHUNK_SCOPE.format(start=lo, end=hi), show=show, episode=episode,
            transcript=_transcript_lines(chunk),
        )
        t0 = time.time()
        try:
            raw = _ollama_ads(prompt)
        except (json.JSONDecodeError, KeyError):  # malformed JSON: try once more
            raw = _ollama_ads(prompt)
        ads = _clean(raw, lo, hi)
        log(f"    {len(ads)} ad(s) in {time.time() - t0:.0f}s")
        found.extend(ads)
    return _merge(found)


# --------------------------------------------------------------------------- Analysis pipeline

def analyze(ep: dict) -> dict | None:
    """Run (or resume) the full pipeline for a Spotify episode; returns the ads.json payload."""
    folder = CACHE / ep["id"]
    folder.mkdir(parents=True, exist_ok=True)
    ads_file = folder / "ads.json"
    if ads_file.exists():
        return json.loads(ads_file.read_text(encoding="utf-8"))

    log(f"Analyzing: {ep['show']} - {ep['name']}")
    feed = find_feed_url(ep["show"])
    if not feed:
        log("  No public RSS feed found (likely a Spotify exclusive). Can't analyze this one.")
        return None
    match = find_episode_audio(feed, ep["name"], ep["release_date"])
    if not match:
        log(f"  Feed found ({feed}) but no matching episode in it.")
        return None
    audio_url, rss_title = match
    log(f"  RSS audio: {audio_url}")

    audio = folder / "audio.mp3"
    if not audio.exists():
        log(f"  Downloading: {rss_title}")
        download(audio_url, audio)

    tfile = folder / "transcript.json"
    if tfile.exists():
        transcript = json.loads(tfile.read_text(encoding="utf-8"))
    else:
        log("  Transcribing (CPU; roughly 5-15 min per hour of audio)...")
        transcript = transcribe(audio)
        tfile.write_text(json.dumps(transcript, indent=1), encoding="utf-8")

    log(f"  Finding the ads with {detector_name()}...")
    ads = detect_ads(transcript, ep["show"], ep["name"])
    drift = transcript["duration_s"] - ep["duration_s"]
    result = {
        "episode_id": ep["id"],
        "detector": detector_name(),
        "show": ep["show"],
        "episode": ep["name"],
        "rss_title": rss_title,
        "rss_audio_url": audio_url,
        "rss_duration_s": transcript["duration_s"],
        "spotify_duration_s": ep["duration_s"],
        "drift_s": round(drift, 1),
        "aligned": abs(drift) <= DRIFT_TOLERANCE_S,
        "ads": ads,
    }
    ads_file.write_text(json.dumps(result, indent=2), encoding="utf-8")
    audio.unlink(missing_ok=True)  # transcript is cached; the MP3 isn't needed anymore
    print_ads(result)
    return result


def print_ads(result: dict) -> None:
    status = "aligned" if result["aligned"] else f"NOT aligned (RSS vs Spotify differ by {result['drift_s']}s)"
    log(f"{result['show']} - {result['episode']}: {len(result['ads'])} ad segment(s), timestamps {status}")
    for a in result["ads"]:
        print(f"    {fmt(a['start'])} -> {fmt(a['end'])}  {a['kind']:<10} conf {a['confidence']:.2f}  {a['sponsor']}")


# --------------------------------------------------------------------------- Watcher

def watch(sp, allow_drift: bool) -> None:
    results: dict[str, dict | None] = {}
    in_progress: set[str] = set()
    skipped: dict[str, set[int]] = {}

    def worker(ep: dict) -> None:
        try:
            results[ep["id"]] = analyze(ep)
        except Exception as e:  # keep the watcher alive whatever happens to one episode
            log(f"  Analysis failed: {e}")
            results[ep["id"]] = None
        finally:
            in_progress.discard(ep["id"])

    log("Watching Spotify. Play a podcast episode on any device. Ctrl+C to stop.")
    last_id = None
    while True:
        try:
            ep = now_playing_episode(sp)
        except Exception as e:
            log(f"Spotify poll failed: {e}")
            time.sleep(5)
            continue

        if ep and ep["id"] != last_id:
            last_id = ep["id"]
            log(f"Now playing: {ep['show']} - {ep['name']}")
            if ep["id"] not in results and ep["id"] not in in_progress:
                in_progress.add(ep["id"])
                threading.Thread(target=worker, args=(ep,), daemon=True).start()

        result = results.get(ep["id"]) if ep else None
        if ep and ep["is_playing"] and result and (result["aligned"] or allow_drift):
            done = skipped.setdefault(ep["id"], set())
            for i, ad in enumerate(result["ads"]):
                if i in done or ad["confidence"] < SKIP_MIN_CONFIDENCE:
                    continue
                # inside the ad, with at least 3s of it left to be worth a seek
                if ad["start"] - 1 <= ep["progress_s"] < ad["end"] - 3:
                    sp.seek_track(int(ad["end"] * 1000))
                    done.add(i)  # skip each ad once: if you scrub back into it, you meant to
                    log(f"  Skipped {ad['sponsor']} ({fmt(ad['start'])} -> {fmt(ad['end'])})")
                    break
        time.sleep(POLL_SECONDS)


# --------------------------------------------------------------------------- CLI

def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("analyze", help="analyze the episode playing on Spotify now")
    w = sub.add_parser("watch", help="analyze new episodes and skip their ads")
    w.add_argument("--allow-drift", action="store_true",
                   help="skip even when the RSS audio and Spotify's audio differ in length (may misfire)")
    s = sub.add_parser("show", help="print cached ad ranges for an episode id")
    s.add_argument("episode_id")
    args = p.parse_args()

    if args.cmd == "show":
        print_ads(json.loads((CACHE / args.episode_id / "ads.json").read_text(encoding="utf-8")))
        return
    sp = spotify_client()
    if args.cmd == "analyze":
        ep = now_playing_episode(sp)
        if not ep:
            sys.exit("Nothing playing, or what's playing isn't a podcast episode.")
        analyze(ep)
    else:
        try:
            watch(sp, args.allow_drift)
        except KeyboardInterrupt:
            log("Stopped.")


if __name__ == "__main__":
    main()
