# podskip

Skips podcast ads on Spotify. Runs on your PC and controls playback on whatever device is playing, phone included.

## How it works
1. Reads what's playing via the Spotify Web API.
2. Finds the show's public RSS feed (iTunes Search API) and downloads the same episode's MP3.
3. Transcribes it locally with faster-whisper (CPU, ~10–13 min per hour of audio).
4. Claude labels the ad segments (host-read, inserted, self-promo) → `cache/<episode_id>/ads.json`.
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

**2. Claude API access** (billed separately from a Claude.ai subscription; about $0.05–0.10 per episode)
- `ant auth login` (browser sign-in to a Claude Console account), or
- `setx ANTHROPIC_API_KEY "sk-ant-..."` from https://platform.claude.com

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
- The first time an episode plays, analysis takes ~10–15 min, so early ads in it get through.
- Ads inserted by Spotify itself (not in the RSS audio) won't be detected.
