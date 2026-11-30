# Speakwell: English Communication and Presentation Practice Assistant
A web app that helps you practise speaking English. Built with Python (Flask) and the Gemini AI.

Live : https://speakwell-2102508449.vercel.app/

## What it does
- Checks your speech or text and fixes grammar, with a better rewrite
- Counts your speaking speed and filler words like "um" and "like"
- Reviews your presentation outline and suggests slides and timing
- Asks practice questions (like interviews) and scores your answers
- Keeps a history of your sessions
- Lets other apps use it through an API key and sends them updates (webhooks)
- Adds a dictionary with pronunciations and multiple definitions for words and phrases
- Translates spoken Hindi, German, Kannada and Bengali into English
- Teaches grammar through short quizzes and sentence fixes across three progressive levels
- Saves learning points, streaks, badges and lesson unlocks to the signed-in account
- Celebrates each completed level with a full-screen animation and confetti
- Lets you register with an email and password, or sign in with GitHub
- Analyzes uploaded meeting transcripts (TXT, MD, PDF, DOCX) and speech recordings (MP3, WAV, M4A, OGG, FLAC, AAC, WEBM) up to 4 MB

Dictionary lookup shows pronunciation and multiple definitions using the Free Dictionary API, with Datamuse as a definitions fallback. Pronunciation uses provider audio when available and browser speech synthesis otherwise. The speaking translator uses the browser's speech recognition, then MyMemory to provide an English meaning for recognized Hindi, German, Kannada or Bengali speech. Speech recognition requires microphone permission in a supported browser.

## How to run
1. Install the needed packages: `pip install -r requirements.txt`
2. Copy `.env.example` to `.env`. Set the Gemini key, `ADMIN_TOKEN`, `SESSION_SECRET`, and GitHub OAuth client ID/secret. For persistent data on serverless deployments, set `DATABASE_URL` to a PostgreSQL database; local development defaults to SQLite. Get a Gemini key at https://aistudio.google.com/apikey.
3. Start the app: `python app.py`
4. Open http://localhost:5000 in Chrome or Edge

Full API details are on the "API reference" page inside the app.

## GitHub sign-in
Create a GitHub OAuth App and set its callback URL to `https://YOUR-VERCEL-DOMAIN/auth/callback`. Configure `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, `SESSION_SECRET` (at least 32 random bytes), `AUTH_REDIRECT_URI`, and a persistent PostgreSQL `DATABASE_URL` in Vercel. Set `SESSION_COOKIE_SECURE=1` in production. Signed-in practice, lesson progress, dictionary lookups, translations, and daily streaks are stored by GitHub account ID. Email and password accounts are stored in the `users` table with hashed passwords and are identified as `local:<id>`. Guests can use the app with an isolated browser session; guest records are not merged into an account. Session rows with no account owner from before sign-in was enabled are not exposed to new accounts.
