# Viral Pipeline

> Automated short-form content engine: scrape, narrate, compile, publish.

## Server

| | |
|---|---|
| **SSH** | `viral-pipeline` (alias) or `ssh ubuntu@149.130.186.177` |
| **Platform** | Oracle Cloud Free Tier, ARM (aarch64), Ubuntu 22.04 |
| **Pipeline** | `/home/ubuntu/pipeline/` |
| **Scripts** | `/home/ubuntu/pipeline/scripts/` |
| **Env file** | `/home/ubuntu/pipeline/.env` |
| **n8n** | Docker container, port 5678 |

## Pipeline Flow

```
n8n (Docker, schedule) ──▶ pipeline.py ──▶ manifest.json
                                              │
Cron watchers (host, */5) ────────────────────┘
  ├── tiktok_watcher.sh ──▶ TikTok Content Posting API
  ├── instagram_watcher.sh ──▶ Instagram Graph API v21.0
  └── YouTube ──▶ via n8n OAuth2 node (no watcher)
```

**Schedule:** 7:00 AM + 4:00 PM Colombia time, 3 shorts per run (6/day).

## Key Scripts

| Script | Purpose |
|--------|---------|
| `pipeline.py` | Master orchestrator — scrape, download, narrate, compile, output manifest |
| `story_pipeline.py` | Current orchestrator ("Reddit Stories Edition") — Reddit/Groq stories → TTS → AI images → shorts |
| `fetch_visuals.py` | AI image generation (Cloudflare → HF → Pollinations) + Ken Burns |
| `scrape_viral.py` | Finds trending clips (YouTube, Reddit via yt-dlp) |
| `download_clips.py` | Downloads raw video clips |
| `generate_narration.py` | Groq API (Llama 3.3 70B) for script + Edge TTS for voice |
| `compile_video.py` | FFmpeg assembly — long video + vertical shorts |
| `upload_tiktok.py` | TikTok upload + token management (`--auth`, `--refresh`) |
| `upload_instagram.py` | Instagram Reels upload (`--auth`, `--refresh`) |
| `tiktok_watcher.sh` | Cron watcher — polls for `tiktok_manifest.json` |
| `instagram_watcher.sh` | Cron watcher — polls for `instagram_manifest.json` |

## Clipping Campaigns (clip_campaign.py)

Cuts paid clips for clipping marketplaces (Content Rewards). One config per campaign
in `config/campaigns/*.json` (sources, brief, hashtags, caption text, on-screen text,
`dynamic_cuts`, `transcript_fixes`).

```
yt-dlp source -> Groq Whisper (word timestamps) -> Groq LLM picks highlights
  -> ffmpeg 9:16 (blur-fit or fill, punch-in re-framing every cut) + ASS captions
  -> /pipeline/output/campaigns/<campaign>/<timestamp>/{clip_N.mp4, manifest.json}
```

```bash
# inside the n8n container
python3 clip_campaign.py /pipeline/config/campaigns/fundingpips.json --count 3
python3 clip_campaign.py CAMPAIGN.json --source URL --window 0:30:00-1:30:00
python3 clip_campaign.py CAMPAIGN.json --rerender .../manifest.json   # after editing hooks
```

### Daily automation (Telegram approval)

```
host cron 13:00 + 21:00 UTC (8 AM + 4 PM COT) ─▶ campaign_daily.sh fundingpips 1
   └─ docker exec: clip_campaign.py --daily  (next unused moment, rotates sources[];
                                              state in output/campaigns/<c>/state.json)
   └─ campaign_bot.py notify ─▶ Telegram video + [✅ Aprobar y publicar] [❌ Descartar]
host cron every minute ─▶ campaign_bot.sh ─▶ campaign_bot.py poll
   └─ on Approve: upload_tiktok.py --post (campaign account) ─▶ Telegram: link + deadline
```

- Bot env in `/home/ubuntu/pipeline/.env`: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
  (`campaign_bot.py chat-id` prints it). Bot state: `/home/ubuntu/pipeline/campaign_bot_state.json`.
- Campaign TikTok account: `@trader.mindset.clips`, tokens in
  `scripts/tiktok_tokens_fundingpips.json` (config `tiktok.tokens_file`; `TIKTOK_TOKENS_FILE`
  selects the account in `upload_tiktok.py`). Posted with `is_aigc: false` (real footage).
- The bot only takes button presses from `TELEGRAM_CHAT_ID`.
- Logs: `/home/ubuntu/pipeline/campaigns.log`.
- **The last step stays manual.** Content Rewards requires the post link to be submitted
  within 30 min of posting and has no submission API. The 30 min starts when you tap Approve.
- **Read each campaign's rules first.** Most ban AI/automated clipping (SypherPK/Reach,
  Daniel Curto, Eneba…); FundingPips does not. A Reach strike bans you from all their campaigns.
- YouTube blocks yt-dlp from the server IP; Twitch, Google Drive and direct mp4 work.
- **Google Drive sources hit "Quota exceeded"** for hours at a time (every clipper downloads
  the same shared files). An hourly cron (`clip_campaign.py --prefetch`) downloads any source
  not cached yet into `output/campaigns/<c>/work/<src>/source.mp4`, and the daily run reuses it.
  **Never delete `source.mp4`:** without it every daily run goes back to Drive (this blocked
  all clips from 2026-11-20 to 2026-12-03). Work dirs belong to the container user: write
  there via `docker exec n8n`, not as `ubuntu`.
- Whisper free tier: ~2h of audio per hour, so keep `--window` to ~1h for long VODs.

### Pilot status (update as it progresses)

- **2026-11-19:** FundingPips pilot deployed, cron active, nothing posted yet.
  TikTok `@trader.mindset.clips` is warming up (watch trading videos ~10 min/day)
  until **~2026-11-22**. Rename its display name "Clips" after 2026-11-25.
- Three clips are already waiting in Telegram with buttons (the buttons don't expire):
  "Debt collectors were at his door" (post first), "Her first trade was just £20",
  "He was $22K in debt. Here is what changed".
- **2026-12-09: zero engagement after 6 posts.** Causes found: same shared footage as every
  other clipper, blur-fit frame with the speaker in a thin middle strip, weak or
  contradictory hooks opening mid-sentence, posting gaps. Changed: interview source
  renders 4:5 (`crop_aspect` 0.8, `focus_x` 0.33) instead of a 16:9 strip, highlight prompt v2
  (opening line must stop the scroll, no promo/giveaway moments, no "From $X to $Y" hooks),
  leading filler words skipped, livestream source paused (multi-cam grid, giveaway clips),
  2 clips/day. **Review on 2026-12-11:** if posts still sit under ~300 views, switch to
  the ForgeGUI campaign.
- **After the warm-up:** approve **one clip per day** in Telegram, then submit the TikTok
  link on Content Rewards within 30 min. On the first Approve, check `campaigns.log`
  and `campaign_bot_state.json` on the server to confirm it posted publicly.
- **Open items:**
  - YouTube upload automation for the trading channel (phase 2; needs Google OAuth
    for that brand channel). The channel bio must carry the campaign's bio link.
  - **Rules changed (seen 2026-12-09):** required on-screen overlay
    "Get 20% using Code FPMOVEMENT @fundingpips"; required caption text
    "Get 20% on FundingPips funded accounts using Code FPMOVEMENT"; bio link
    (Instagram + YouTube) `app.fundingpips.com/register?ref=FPMOVEMENT` (no longer AF527550);
    pay $5/1K views, min 2,000 organic views, cap $100/video. Clips posted before
    2026-12-10 carry the old texts. Re-read the rules doc before each review.
  - After a week: review approvals, rejections and views on Content Rewards, and tune
    the hooks or prompt.
- Campaign: https://contentrewards.com/c/campaigns/c0c37381-e244-4643-98bd-edbff4bc1465 ·
  Rules: https://docs.google.com/document/d/1Ui7LF0DxGT-9LwuSoLjLIzp-8upJhvjI8gGUz2V4Lkg
- Other campaigns ruled out: SypherPK/Reach, Daniel Curto, Eneba, Lyrical Lemonade,
  META-KLAGE and Daise ban AI clipping; It's Personal needs 3k followers and a 60-day-old account.
  ForgeGUI "Showcase" (Roblox, TikTok/IG only) allows AI and is the fallback.

## AI Image Generation (fetch_visuals.py)

Provider chain (first success wins), all outputs normalized to 1080x1920 via ffmpeg:

1. **Cloudflare Workers AI** — primary, free 10,000 neurons/day.
   `@cf/black-forest-labs/flux-2-klein-4b` at 832x1472 (~160 neurons/img), then
   `@cf/black-forest-labs/flux-1-schnell` at 1024x1024 (~100 neurons/img).
   Env: `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN` (token template "Workers AI").
2. **HuggingFace router** — `stabilityai/stable-diffusion-3-medium-diffusers` on
   `router.huggingface.co/hf-inference`. FLUX.1-schnell was removed from hf-inference
   in Jul 2026 (HTTP 410). Free accounts get tiny monthly credits → 402 when depleted.
3. **Pollinations** (`gen.pollinations.ai`) — pay-per-image "pollen" balance; 402 when empty.

Env vars for the pipeline live in `/home/ubuntu/n8n-docker/docker-compose.yml`
(the pipeline runs inside the n8n container), NOT in `/home/ubuntu/pipeline/.env`.
After editing compose: `cd /home/ubuntu/n8n-docker && docker compose up -d`.

## TikTok Integration

- **Production Client Key:** `awxtj46z4b0gfvsg`
- **Production Client Secret:** `adyCTCYdnm7BeG8lIcOqia01IqeHpTxQ`
- **Sandbox Client Key:** `sbawxa5zsa7ap3bt7l`
- **Redirect URI:** `https://avarajar.github.io/viral-shorts/`
- **Tokens file:** `/home/ubuntu/pipeline/scripts/tiktok_tokens.json`
- **Runs via cron on the host, NOT inside Docker**
- Access tokens auto-refresh 5 min before expiry; 401s trigger automatic retry with refresh
- First-time auth: `python3 upload_tiktok.py --auth`

## Instagram Reels Integration

- **API:** Instagram Graph API v21.0 (Content Publishing)
- **Tokens file:** `/home/ubuntu/pipeline/scripts/instagram_tokens.json`
- **Video serving:** nginx serves `/pipeline/output/shorts/` at `http://149.130.186.177/shorts/`
- **Nginx config:** `config/nginx-shorts.conf` → `/etc/nginx/sites-enabled/`
- **Runs via cron on the host, NOT inside Docker**
- Long-lived tokens last **exactly 60 days** and do NOT auto-renew on their own — a
  refresh cron MUST exist or the account silently stops posting once the token expires.
  The refresh cron is versioned in `config/crontab.host` (`upload_instagram.py --refresh`
  every 50 days). **Without it the token dies after 60 days** (this is what took the
  account offline Apr–Jun 2026).
- First-time / recovery auth: `python3 upload_instagram.py --auth [TOKEN]`. Paste the token
  from the Meta dashboard (**App → Instagram → API setup → Generate token**). `--auth`
  auto-detects whether the token is short-lived (OAuth redirect → `ig_exchange_token`) or
  already long-lived (dashboard button → `ig_refresh_token`) and handles both.
- Env vars: `INSTAGRAM_APP_ID`, `INSTAGRAM_APP_SECRET`, `INSTAGRAM_ACCESS_TOKEN`, `INSTAGRAM_USER_ID`, `INSTAGRAM_VIDEO_BASE_URL`

## YouTube

- **Channel:** `UCMvzfQUpxbx9SvztFdGJixg`
- **Upload:** Handled by n8n YouTube node (OAuth2 managed inside n8n)

## GitHub & Deploy

- **Repo:** https://github.com/avarajar/viral-shorts
- **GitHub Pages:** https://avarajar.github.io/viral-shorts/ (TikTok OAuth redirect page)
- **CI/CD:** GitHub Actions auto-deploys on push to `main` (only changed components)

### Manual Deploy

```bash
# Scripts
scp scripts/*.py scripts/*.sh viral-pipeline:/home/ubuntu/pipeline/scripts/

# Nginx
scp config/nginx-shorts.conf viral-pipeline:/tmp/ && \
  ssh viral-pipeline "sudo cp /tmp/nginx-shorts.conf /etc/nginx/sites-enabled/shorts.conf && sudo nginx -t && sudo systemctl reload nginx"

# Crontab (watchers + Instagram token refresh) — review before installing,
# the host crontab may contain entries for other projects (e.g. kanjeo).
scp config/crontab.host viral-pipeline:/tmp/ && \
  ssh viral-pipeline "crontab -l"   # then merge /tmp/crontab.host entries manually
```

## Conventions

- All Python scripts use only stdlib (`urllib`, `json`, `subprocess`) — no `requests` or heavy deps
- FFmpeg and yt-dlp are the external workhorses
- AI: Groq free tier with `openai/gpt-oss-120b` for script generation (Llama 3.3 70B was decommissioned Aug 2026; free tier caps at 8000 TPM, so `max_tokens` must stay well under it)
- TTS: Microsoft Edge TTS (free, no API key needed)
- Docker paths start with `/pipeline/` — map to `/home/ubuntu/pipeline/` on host
- Token files (`.json`) are gitignored — never commit secrets
- Logs: `tiktok_upload.log`, `instagram_upload.log` in pipeline root
