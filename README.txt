METADATA CLEANER TELEGRAM BOT — RENDER WEB SERVICE

Files:
- main.py: Telegram bot using webhooks (not polling)
- requirements.txt: Python dependencies
- Dockerfile: installs FFmpeg and starts the bot

GITHUB
1. Replace the existing main.py with this main.py.
2. Replace requirements.txt with this requirements.txt.
3. Add the Dockerfile at the repository root.
4. Commit the changes.
5. Do not upload your Telegram token or WEBHOOK_SECRET to GitHub.

RENDER
1. Create a New Web Service and connect this GitHub repository.
2. Choose Docker as the runtime if Render asks.
3. Leave Dockerfile Path as ./Dockerfile.
4. Add these Environment Variables:
   BOT_TOKEN = the token from BotFather
   WEBHOOK_SECRET = a private random string using only letters, numbers, _ or - (at least 32 characters)
5. Render supplies RENDER_EXTERNAL_URL and PORT automatically.
6. Deploy.

START COMMAND
The Dockerfile already starts the bot. Do not enter gunicorn or a polling command.

NOTES
- Incoming image/video limit: 10 MiB.
- Cleaned output limit: 10 MiB.
- Videos are transcoded to MP4; audio is kept where present.
- Re-encoding can reduce visual/audio quality. Some long videos cannot fit under 10 MiB and will be rejected.
- Images are re-encoded to remove embedded metadata; output may differ slightly in quality.
- Metadata removal does not remove visible text or watermarks.
