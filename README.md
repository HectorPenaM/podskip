# podskip

Skips podcast ads on Spotify. It runs on your computer and controls playback on whichever device your Spotify account is playing on: the desktop app, the web player, or your phone.

## How it works
1. Reads what's playing through the Spotify Web API.
2. Finds the show's public RSS feed (iTunes Search API) and downloads the same episode's MP3.
3. Transcribes it on your computer with faster-whisper.
4. A language model labels the ad segments (host-read, inserted, self-promo) and saves them to `cache/<episode_id>/ads.json`. By default this is a free model running locally in [Ollama](https://ollama.com), which reads the transcript in 15-minute parts. Claude, through the Anthropic API, is an optional paid alternative.
5. The watcher checks Spotify every 1.5 s and jumps past each ad.

**Alignment check:** Spotify's audio and the public RSS audio can contain different, dynamically inserted ads, which shifts every timestamp. If the two versions' lengths differ by more than 10 s, the episode is marked *not aligned* and the watcher won't skip anything in it. See [Episodes marked "NOT aligned"](#episodes-marked-not-aligned).

## Requirements
- **Python 3.10 or newer.**
- **Spotify Premium.** Spotify only lets apps control playback (including seeking) on Premium accounts. On a free account podskip can still find the ads, but it can't skip them.
- **For the free local model:** [Ollama](https://ollama.com) and enough memory for the model you pick (see [step 3](#3-choose-the-ad-finding-model)). No GPU is needed, but one makes it much faster.
- **For Claude instead:** a Claude Console account with API credit.
- About 2 GB of disk space for Python packages and the transcription model, plus whatever model you use in Ollama.

Works on Windows, macOS and Linux. Commands below show Windows (PowerShell) and macOS/Linux side by side where they differ.

## Setup

### 1. Get the code and install
Clone or copy this folder, then from inside it:

**Windows (PowerShell)**
```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
```

**macOS / Linux**
```bash
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
```

### 2. Create a Spotify app (free, ~2 min)
Each person running podskip creates their own Spotify app:
- Go to https://developer.spotify.com/dashboard and click *Create app*.
- App name and description: anything. Website: leave blank.
- **Redirect URI:** `http://127.0.0.1:8888/callback`, typed exactly like that, then click *Add*.
- **APIs used:** check *Web API*.
- Accept the terms and save. Open the app's *Settings* to copy the **Client ID** and **Client Secret**.

Save them as environment variables:

**Windows (PowerShell)**
```powershell
setx SPOTIPY_CLIENT_ID "your-client-id"
setx SPOTIPY_CLIENT_SECRET "your-client-secret"
```
`setx` only affects programs started afterwards. Open a new terminal; if you use VS Code's terminal, fully quit and reopen VS Code.

**macOS / Linux** (add these lines to `~/.zshrc` or `~/.bashrc`, then open a new terminal)
```bash
export SPOTIPY_CLIENT_ID="your-client-id"
export SPOTIPY_CLIENT_SECRET="your-client-secret"
```

New Spotify apps are in *Development mode*, which is fine for your own account. If Spotify says your account isn't allowed, add your Spotify email under the app's *User Management*.

### 3. Choose the ad-finding model

**Option A: free, local (default).** Install Ollama from https://ollama.com, make sure it's running, and download a model:
```bash
ollama pull qwen3.6:27b
```
Pick a model size that fits your computer (approximate figures):

| Model | Memory needed | Notes |
|---|---|---|
| `qwen3.6:27b` (default) | ~20 GB RAM, or a GPU with 24 GB | Best accuracy of these; slow on CPU only |
| an 8–14B model, e.g. `qwen3:8b` | ~6–12 GB | Several times faster, less accurate |

To use a model other than the default, set `PODSKIP_OLLAMA_MODEL` (see [Settings](#settings)).

**Option B: Claude (paid).** Much faster and more accurate. It costs roughly $0.10–0.20 per hour of audio, billed through a Claude Console account (separate from a Claude.ai subscription).
- Sign in with `ant auth login`, or create an API key at https://platform.claude.com and save it as `ANTHROPIC_API_KEY`.
- Set `PODSKIP_LLM` to `claude`.

## Run
**Windows (PowerShell)**
```powershell
.\.venv\Scripts\python podskip.py analyze             # analyze the episode playing now and print its ads
.\.venv\Scripts\python podskip.py watch               # keep running: analyze new episodes, skip their ads
.\.venv\Scripts\python podskip.py show <episode_id>   # print saved ads for an episode
```

**macOS / Linux:** the same commands with `./.venv/bin/python` instead of `.\.venv\Scripts\python`.

- The first run opens a browser to authorize the app with Spotify. The login is saved in `.spotify_token`. Keep that file private; `.gitignore` already excludes it.
- The first run also downloads the transcription model.
- Stop `watch` with **Ctrl+C**.

**How long it takes:** on one test laptop (8-core CPU, no dedicated GPU), a 59-minute episode took about 5 min to download and transcribe, plus about 27 min to find the ads with `qwen3.6:27b`. With Claude, the ad-finding step should take a minute or two instead. Each episode is analyzed only once; replays use the saved results. So for long analyses, run `analyze` before you listen, then use `watch` while you listen.

## Settings
All optional, set as environment variables the same way as the Spotify keys.

| Variable | Default | Meaning |
|---|---|---|
| `PODSKIP_LLM` | `ollama` | `ollama` (free, local) or `claude` (paid API) |
| `PODSKIP_OLLAMA_MODEL` | `qwen3.6:27b` | Which Ollama model to use |
| `PODSKIP_OLLAMA_THINK` | `0` | `1` lets the model reason before answering: maybe more accurate, much slower |
| `OLLAMA_HOST` | `http://127.0.0.1:11434` | Where Ollama is running, e.g. another computer on your network |
| `PODSKIP_WHISPER_MODEL` | `small` | Transcription model size (`base`, `small`, `medium`, ...). Bigger is more accurate and slower |
| `SPOTIPY_REDIRECT_URI` | `http://127.0.0.1:8888/callback` | Must match the redirect URI in your Spotify app |

## Episodes marked "NOT aligned"
`analyze` prints whether an episode's timestamps are aligned. When they're not, the public MP3 and Spotify's version contain different ads somewhere, so the saved times may point to the wrong place on Spotify.

- **Check by ear.** The `analyze` log prints the MP3 link, and `ads.json` saves it as `rss_audio_url`. Compare it with Spotify at a few points. If they match up to and around the ads you care about, open `cache/<episode_id>/ads.json` and set `"aligned": true`. Ads past the end of Spotify's version are never reached, so they're harmless.
- **Or force it for a whole session** with `watch --allow-drift`. This affects every episode, so skips may land in the wrong place.

**Removing a false ad:** if a skip cuts into the actual show, delete that entry from the episode's `ads.json`.

**Re-analyzing an episode:** delete `cache/<episode_id>/ads.json`. The transcript is kept, so only the ad-finding step runs again.

## Troubleshooting
- **`Missing SPOTIPY_CLIENT_ID`:** the terminal was opened before the variable was saved. Open a new terminal; on Windows with VS Code, restart VS Code.
- **`Can't reach Ollama`:** start the Ollama app, or check `OLLAMA_HOST`.
- **`No public RSS feed found`:** the show is probably a Spotify exclusive; see below.
- **Skipping fails with a Spotify error:** the account probably isn't Premium.

## Known limits
- Spotify-exclusive shows have no public RSS feed, so podskip can't analyze them.
- The first time an episode plays, analysis takes a while, so ads early in it still play.
- Shows that insert ads dynamically often serve different ads on Spotify and in the RSS feed. Those episodes are usually marked not aligned.
- Ads that Spotify inserts itself (not in the RSS audio) aren't detected.
- Transcription always runs on the CPU.
- Language models make mistakes. Hosts talking *about* sponsors can occasionally be flagged as an ad, especially with smaller local models.
