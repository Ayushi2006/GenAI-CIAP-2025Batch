# Speakwell: English Communication and Presentation Practice Assistant
A web app that helps you practise speaking English. Built with Python (Flask) and the Gemini AI.

## What it does
- Checks your speech or text and fixes grammar, with a better rewrite
- Counts your speaking speed and filler words like "um" and "like"
- Reviews your presentation outline and suggests slides and timing
- Asks practice questions (like interviews) and scores your answers
- Keeps a history of your sessions
- Lets other apps use it through an API key and sends them updates (webhooks)

## How to run
1. Install the needed packages: `pip install -r requirements.txt`
2. Copy `.env.example` to `.env`, then add your Gemini key and a secret `ADMIN_TOKEN`
   (get a free key at https://aistudio.google.com/apikey)
3. Start the app: `python app.py`
4. Open http://localhost:5000 in Chrome or Edge

Full API details are on the "API reference" page inside the app.