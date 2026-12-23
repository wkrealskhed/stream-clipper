# Stream Clipper

Finds the best moments in Twitch recordings, turns them into vertical 9:16 clips with subtitles, and lets me review and approve them from my phone through a Telegram bot.

I built it for my own short-form video workflow. It runs on a Windows laptop with an NVIDIA GPU.

![Stream recording on the left, finished vertical clip on the right](docs/demo.gif)

*Webcam and gameplay are cropped and stacked automatically, subtitles come from speech recognition. Footage: Twitch streamer l1nkerw, used with permission.*

## How it works

```mermaid
flowchart LR
    A[Twitch VOD] --> B[Chat spike detection]
    A --> C[Speech to text and dialogue search]
    B --> D[Cut]
    C --> D
    D --> E[9:16 layout: webcam + gameplay]
    E --> F[Subtitles and hook text]
    F --> G[AI check]
    G --> H[Telegram bot]
    H --> I[Manual review and posting]
```

1. **Moment detection.** Chat is grouped into 5-second bins. Each bin is scored by message count plus weighted laughter and hype words, then compared with the median and MAD of the surrounding ±150 s. This makes a spike in a small chat comparable with one in a huge chat.
2. **Dialogue search.** Chat misses many good conversations, so the audio is also transcribed with Whisper and the text is searched by LLMs. Several models vote independently, and a moment chosen by more than one gets a higher score.
3. **Vertical layout.** FFmpeg crops the webcam and the gameplay and stacks them into 1080×1920, using NVENC when available.
4. **Two-streamer clips.** When two teammates stream the same match, their recordings are aligned by sound: cross-correlation (FFT) of loudness changes per frequency band every 20 ms, so the same speech matches even though the game audio differs.
5. **Subtitles.** Word timestamps from Whisper become animated word-by-word captions with profanity masking.
6. **AI check.** Gemini scores the clip and checks it against the rules of the current project profile.
7. **Telegram bot.** Preview, trim, change the hook text, approve or reject. Heavy jobs run in a background queue, so buttons answer immediately.

Nothing is posted automatically. A person watches every clip first.

## Files

| File | Purpose |
|---|---|
| `clipper.py` | moment detection, cutting, layout, audio sync, subtitles |
| `dialog.py` | transcription and dialogue search in long recordings |
| `workers.py` | sends transcripts to several LLM APIs and merges their votes |
| `live.py` | watches live chats and creates Twitch clips on spikes |
| `review.py`, `verify.py` | AI scoring, trimming, rule checks |
| `punch.py` | shortens a clip to its strongest part |
| `bot.py`, `tg.py` | Telegram interface and job queue |
| `stats.py` | view statistics per clip |
| `day.py` | collects the best unposted clips for the day |
| `campaign.py` | loads the active project profile |
| `cleanup.py` | removes old working files |
| `menu.py` | console menu for all actions |

## Setup

Requires Python 3.10+, Windows, and optionally an NVIDIA GPU.

1. `pip install -r requirements.txt`
2. Put `ffmpeg.exe`, `ffprobe.exe` and [TwitchDownloaderCLI](https://github.com/lay295/TwitchDownloader) into `tools/`, and the Anton and Oswald fonts into `tools/fonts/`.
3. Copy `tools/config.example.json` to `tools/config.json` and set webcam positions.
4. Put your own Gemini key into `tools/gemini_key.txt`, optionally add DeepSeek, Mistral, Groq or OpenRouter keys to `tools/ai_keys.txt` (`name=key`, one per line), then run `python tools/tg.py setup` and `python tools/live.py login`.
5. Edit `tools/campaigns/example.json` and start `python tools/menu.py`.

Keys and tokens stay in local files excluded by `.gitignore`.

## Tests

```
pip install -r requirements-dev.txt
pytest
```

## Limitations

- Webcam positions are set by hand for streamers that automatic detection misses.
- The interface and code comments are in Ukrainian.
- Tests cover the pure functions only, not FFmpeg output or API calls.
- Only clip streams you have permission to use.

## About AI assistance

Most of the code was written with Claude, an AI assistant. I defined the workflow and requirements, tested it on real streams, reviewed the results and decided what to change.
