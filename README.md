# podskip

Skips podcast ads on Spotify. Runs on your PC and controls playback on whatever device is playing, phone included.

## How it works
1. Reads what's playing via the Spotify Web API.
2. Finds the show's public RSS feed (iTunes Search API) and downloads the same episode's MP3.
3. Transcribes it locally with faster-whisper (CPU, ~10–13 min per hour of audio).
4. An LLM labels the ad segments (host-read, inserted, self-promo) → `cache/<episode_id>/ads.json`. By default this is a free model running locally in Ollama (`qwen3.6:27b`), which reads the transcript in 15-minute parts; Claude is an optional paid alternative.
5. The watcher polls Spotify every 1.5 s and seeks past each ad.

**Alignment check:** Spotify's audio and the RSS audio can contain different dynamically inserted ads. If their lengths differ by more than 10 s, the timestamps are marked as not aligned and the watcher won't skip in that episode (override with `--allow-drift`).

## One-time setup

**1. Spotify app (free, ~2 min)**
- Go to https://developer.spotify.com/dashboard → *Create app*.
- Redirect URI: `http://127.0.0.1:8888/callback`. API: *Web API*.
- Copy the Client ID and Client Secret, then in PowerShell:
  ```powershell
  setx SPOTIPY_CLIENT_ID "your-client-id"
  setx SPOTIPY_CLIENT_SECRET "your-client-secret"
  ```
  (Open a new terminal afterwards so the variables take effect.)

**2. The ad-finding model**

*Free, local (default):* install Ollama (https://ollama.com), keep it running, and download the model once:
```powershell
ollama pull qwen3.6:27b
```
It runs on your CPU: expect several minutes per 15-minute part, so roughly 15–30+ min per hour of audio, on top of transcription. It needs about 20 GB of free RAM while it runs.

*Claude (optional, paid):* billed separately from a Claude.ai subscription, about $0.10–0.20 per hour of audio, but much faster and more precise.
- `ant auth login` (browser sign-in to a Claude Console account), or `setx ANTHROPIC_API_KEY "sk-ant-..."` from https://platform.claude.com
- then `setx PODSKIP_LLM claude`

**Settings** (environment variables, all optional)
| Variable | Default | Meaning |
|---|---|---|
| `PODSKIP_LLM` | `ollama` | `ollama` (free, local) or `claude` (paid API) |
| `PODSKIP_OLLAMA_MODEL` | `qwen3.6:27b` | any Ollama model; a smaller one (8–14B) is faster but less accurate |
| `PODSKIP_OLLAMA_THINK` | `0` | `1` lets the model reason before answering: maybe more accurate, much slower |
| `OLLAMA_HOST` | `http://127.0.0.1:11434` | where Ollama is running |
| `PODSKIP_WHISPER_MODEL` | `small` | transcription model size |

## Run
```powershell
cd C:\Users\hecto\podskip
.\.venv\Scripts\python podskip.py analyze   # analyze the episode playing now, print its ads
.\.venv\Scripts\python podskip.py watch     # leave running: analyzes new episodes, skips ads
.\.venv\Scripts\python podskip.py show <episode_id>
```
The first Spotify call opens a browser to authorize the app; the token is saved in `.spotify_token`.

## Known limits
- Spotify-exclusive shows have no public RSS feed, so podskip can't analyze them.
- The first time an episode plays, analysis takes a while (~10–15 min with Claude, longer with the local model), so early ads in it get through.
- Results are cached per episode. To re-analyze with a different model, delete `cache/<episode_id>/ads.json` (the transcript is kept, so only the ad-finding step reruns).
- Ads inserted by Spotify itself (not in the RSS audio) won't be detected.
