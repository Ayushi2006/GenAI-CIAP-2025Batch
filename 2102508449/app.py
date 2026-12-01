import os, io, re, html, json, time, hmac, base64, hashlib, secrets, sqlite3, tempfile, threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse
import requests
from flask import Flask, request, jsonify, render_template, redirect, url_for, session
from authlib.integrations.flask_client import OAuth
from authlib.integrations.base_client.errors import OAuthError
from werkzeug.exceptions import HTTPException
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
app = Flask(__name__)
app.secret_key = os.getenv("SESSION_SECRET")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE", "1").lower() not in ("0", "false", "no"),
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    SESSION_REFRESH_EACH_REQUEST=False,
    MAX_CONTENT_LENGTH=4_400_000,
)
oauth = OAuth(app)
github = None
if os.getenv("GITHUB_CLIENT_ID") and os.getenv("GITHUB_CLIENT_SECRET"):
    github = oauth.register(
        name="github",
        client_id=os.getenv("GITHUB_CLIENT_ID"),
        client_secret=os.getenv("GITHUB_CLIENT_SECRET"),
        access_token_url="https://github.com/login/oauth/access_token",
        authorize_url="https://github.com/login/oauth/authorize",
        api_base_url="https://api.github.com/",
        client_kwargs={"scope": "read:user"},
    )
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DB_PATH = os.getenv("DB_PATH", os.path.join(tempfile.gettempdir(), "speakwell.db"))
MODEL = (os.getenv("GEMINI_MODEL") or "").strip().removeprefix("models/")
API = "https://generativelanguage.googleapis.com/v1beta"
RATE_LIMIT = int(os.getenv("RATE_LIMIT_PER_MIN", "30"))
EVENTS = {
    "analysis.completed",
    "presentation.completed",
    "question.generated",
    "evaluation.completed",
}
FILLERS = [
    "um",
    "uh",
    "er",
    "ah",
    "like",
    "you know",
    "basically",
    "actually",
    "literally",
    "sort of",
    "kind of",
    "i mean",
]
LOGIN_IDIOMS = [
    ("Piece of cake", "Something very easy to do.", "That first grammar quiz was a piece of cake!"),
    ("Break the ice", "To make people feel more relaxed when meeting.", "A friendly joke helped break the ice at the new class."),
    ("Under the weather", "Feeling a little sick or unwell.", "I stayed home because I was feeling under the weather."),
    ("A blessing in disguise", "Something that seems bad at first but turns out well.", "Missing the bus was a blessing in disguise; I met an old friend while waiting."),
    ("Once in a blue moon", "Very rarely.", "We eat dessert for breakfast once in a blue moon."),
    ("Hit the books", "To begin studying seriously.", "I have an exam tomorrow, so it is time to hit the books."),
    ("Spill the beans", "To reveal a secret or surprise.", "Don't spill the beans about the birthday party!"),
    ("Cost an arm and a leg", "To be extremely expensive.", "That designer bag costs an arm and a leg."),
]


class ApiError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message


def db():
    if DATABASE_URL:
        import psycopg
        from psycopg.rows import dict_row
        return PostgresDB(psycopg.connect(DATABASE_URL, row_factory=dict_row))
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    return c


class PostgresDB:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type:
                self.connection.rollback()
            else:
                self.connection.commit()
        finally:
            self.connection.close()

    def execute(self, query, params=()):
        return self.connection.execute(query.replace("?", "%s"), params)


def init_db():
    if DATABASE_URL:
        with db() as c:
            c.execute("CREATE TABLE IF NOT EXISTS keys(id BIGSERIAL PRIMARY KEY, name TEXT, prefix TEXT, hash TEXT UNIQUE, created TEXT, revoked INTEGER DEFAULT 0, requests INTEGER DEFAULT 0)")
            c.execute("CREATE TABLE IF NOT EXISTS hooks(id TEXT PRIMARY KEY, key_id BIGINT, url TEXT, events TEXT, secret TEXT, created TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS deliveries(id BIGSERIAL PRIMARY KEY, hook_id TEXT, event TEXT, status INTEGER, created TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS history(id BIGSERIAL PRIMARY KEY, key_id BIGINT, user_id TEXT, kind TEXT, summary TEXT, score DOUBLE PRECISION, result TEXT, created TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS learning_progress(user_id TEXT PRIMARY KEY, points INTEGER NOT NULL DEFAULT 0, streak INTEGER NOT NULL DEFAULT 0, last_day TEXT, completed TEXT NOT NULL DEFAULT '[]', badges TEXT NOT NULL DEFAULT '[]', updated TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS login_idioms(user_id TEXT PRIMARY KEY, idiom TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS users(id BIGSERIAL PRIMARY KEY, email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, created TEXT)")
            c.execute("ALTER TABLE history ADD COLUMN IF NOT EXISTS user_id TEXT")
        return
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS keys(id INTEGER PRIMARY KEY, name TEXT, prefix TEXT, hash TEXT UNIQUE, created TEXT, revoked INTEGER DEFAULT 0, requests INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS hooks(id TEXT PRIMARY KEY, key_id INTEGER, url TEXT, events TEXT, secret TEXT, created TEXT);
        CREATE TABLE IF NOT EXISTS deliveries(id INTEGER PRIMARY KEY, hook_id TEXT, event TEXT, status INTEGER, created TEXT);
        CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY, key_id INTEGER, user_id TEXT, kind TEXT, summary TEXT, score REAL, result TEXT, created TEXT);
        CREATE TABLE IF NOT EXISTS learning_progress(user_id TEXT PRIMARY KEY, points INTEGER NOT NULL DEFAULT 0, streak INTEGER NOT NULL DEFAULT 0, last_day TEXT, completed TEXT NOT NULL DEFAULT '[]', badges TEXT NOT NULL DEFAULT '[]', updated TEXT);
        CREATE TABLE IF NOT EXISTS login_idioms(user_id TEXT PRIMARY KEY, idiom TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, created TEXT);
        """)
        cols = {r[1] for r in c.execute("PRAGMA table_info(history)")}
        if "user_id" not in cols:
            c.execute("ALTER TABLE history ADD COLUMN user_id TEXT")


init_db()
now = lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
sha = lambda s: hashlib.sha256(s.encode()).hexdigest()


def _call(model, key, prompt, timeout=15, audio=None):
    parts = [{"text": prompt}]
    if audio:
        parts.append({"inline_data": {"mime_type": audio[0], "data": base64.b64encode(audio[1]).decode()}})
    return requests.post(
        f"{API}/models/{model}:generateContent",
        headers={"x-goog-api-key": key},
        timeout=timeout,
        json={
            "contents": [{"parts": parts}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "temperature": 0.4,
            },
        },
    )


_model_cache = {}
_model_cache_lock = threading.Lock()


def _pick_model(key):
    fingerprint = sha(key)
    with _model_cache_lock:
        cached = _model_cache.get(fingerprint)
        if cached and time.monotonic() - cached[0] < 600:
            return list(cached[1])
    try:
        names = []
        page_token = None
        seen_tokens = set()
        while True:
            params = {"pageSize": 1000}
            if page_token:
                params["pageToken"] = page_token
            r = requests.get(
                f"{API}/models", params=params,
                headers={"x-goog-api-key": key}, timeout=4
            )
            r.raise_for_status()
            payload = r.json()
            if not isinstance(payload, dict):
                break
            page_models = payload.get("models", [])
            if isinstance(page_models, list):
                names.extend(
                    m["name"].removeprefix("models/")
                    for m in page_models
                    if isinstance(m, dict)
                    and isinstance(m.get("name"), str)
                    and isinstance(m.get("supportedGenerationMethods"), list)
                    and "generateContent" in m["supportedGenerationMethods"]
                )
            page_token = payload.get("nextPageToken")
            if not isinstance(page_token, str) or not page_token or page_token in seen_tokens:
                break
            seen_tokens.add(page_token)
    except (requests.RequestException, ValueError, KeyError):
        return []

    eligible = []
    for name in names:
        n = name.lower()
        if any(part in n for part in ("image", "tts", "live", "audio", "embedding", "robotics")):
            continue
        if "preview" in n or "exp" in n or "thinking" in n:
            continue
        if n not in ("gemini-flash-lite-latest", "gemini-flash-latest") and not re.match(
            r"^gemini-(?:[0-9]+(?:\.[0-9]+)?)-(?:pro|flash|flash-lite)(?:-|$)", n
        ):
            continue
        eligible.append(name)

    def rank(name):
        n = name.lower()
        version = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
        version_score = float(version.group(1)) if version else 0
        family_score = 3 if "flash-lite" in n else (2 if "-flash" in n else 1)
        return (family_score, version_score, name)

    aliases = ["gemini-flash-lite-latest", "gemini-flash-latest"]
    models = list(dict.fromkeys([*aliases, *sorted(set(eligible), key=rank, reverse=True)]))
    with _model_cache_lock:
        _model_cache[fingerprint] = (time.monotonic(), tuple(models))
    return models


def _parse_result(r, list_key=None):
    try:
        parts = r.json()["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
        result = json.loads(re.sub(r"^```(?:json)?|```$", "", text.strip()).strip())
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None
    if isinstance(result, list) and list_key:
        result = {list_key: result}
    return result if isinstance(result, dict) else None


def gemini(prompt, audio=None, list_key=None):
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        raise ApiError(
            503, "gemini_not_configured", "The analysis service is not configured on the server."
        )
    deadline = time.monotonic() + 49
    discovered = _pick_model(key)
    models = list(dict.fromkeys([*discovered, *([MODEL] if MODEL else [])]))
    if not models:
        raise ApiError(503, "models_unavailable", "The analysis service is unavailable right now. Please retry shortly.")
    r = None
    response_model = None
    last_error = None
    saw_busy = False
    last_attempt_was_network_error = False
    for model in models:
        if time.monotonic() >= deadline:
            break
        remaining = deadline - time.monotonic()
        if remaining < 1:
            break
        try:
            r = _call(model, key, prompt, timeout=min(25 if audio else 10, remaining), audio=audio)
            response_model = model
            last_attempt_was_network_error = False
        except requests.RequestException as exc:
            last_error = exc
            last_attempt_was_network_error = True
            continue
        if r.status_code == 200:
            parsed = _parse_result(r, list_key)
            if parsed is not None:
                return parsed
            app.logger.warning("Gemini model %s returned an unreadable body; trying the next available model.", model)
            r = None
            continue
        if r.status_code in (408, 425, 429, 500, 502, 503, 504):
            saw_busy = True
            app.logger.warning("Gemini model %s returned %s; trying the next available model.", model, r.status_code)
            continue
        if r.status_code in (403, 404):
            continue
        break
    if r is None:
        raise ApiError(
            503,
            "gemini_temporarily_unavailable",
            "The analysis service did not respond. Please retry shortly; your work is safe.",
        ) from last_error
    if last_attempt_was_network_error:
        raise ApiError(
            503,
            "gemini_temporarily_unavailable",
            "The analysis service did not respond. Please retry shortly; your work is safe.",
        ) from last_error
    if r.status_code in (408, 425, 429, 500, 502, 503, 504) or (saw_busy and r.status_code != 200):
        raise ApiError(
            503, "model_busy", "The analysis service is busy right now. Please try again in a minute."
        )
    if r.status_code != 200:
        try:
            payload = r.json()
            detail = payload.get("error", {}).get("message", "") if isinstance(payload, dict) and isinstance(payload.get("error"), dict) else ""
        except ValueError:
            detail = ""
        app.logger.warning("Gemini model %s returned %s: %s", response_model, r.status_code, re.sub(r"\s+", " ", str(detail)).strip()[:240])
        raise ApiError(
            502,
            "upstream_error",
            f"The analysis service returned status {r.status_code}.",
        )


ROLE = "You are an expert English communication coach for non-native and native speakers. Respond with JSON only, no commentary. Scores are integers 0-100."


def p_analyze(d):
    return f"""{ROLE}
Context: {d['context']}. Evaluate the user's text.
Return JSON: {{"scores":{{"grammar":int,"vocabulary":int,"clarity":int,"fluency":int,"tone":int,"overall":int}},
"summary":"2 sentence assessment","corrections":[{{"original":"","corrected":"","explanation":""}}],
"improved_version":"full rewritten text, same meaning","strengths":["..."],"improvements":["..."],"vocabulary_upgrades":[{{"word":"","better":"","example":""}}]}}
Limit corrections to the 8 most important.
TEXT:
\"\"\"{d['text']}\"\"\""""


def p_analyze_audio(d):
    return (
        p_analyze({**d, "text": "(The speech to evaluate is in the attached audio recording. Transcribe it faithfully, then evaluate the transcript.)"})
        + '\nAlso include a top-level "transcript" field with the verbatim transcript of the audio (empty string if there is no speech).'
    )


def p_presentation(d):
    return f"""{ROLE}
Review this presentation plan. Topic: {d['topic']}. Audience: {d['audience']}. Time: {d['duration_minutes']} minutes.
Return JSON: {{"scores":{{"structure":int,"audience_fit":int,"clarity":int,"engagement":int,"overall":int}},
"summary":"2 sentence assessment","opening_suggestion":"a stronger opening line","slide_plan":[{{"slide":int,"title":"","key_point":"","suggested_minutes":number}}],
"transitions":["phrases to link sections"],"closing_suggestion":"","delivery_tips":["..."],"likely_audience_questions":["..."]}}
OUTLINE OR SCRIPT:
\"\"\"{d['outline']}\"\"\""""


def p_question(d):
    return f"""{ROLE}
Generate {d['count']} realistic practice questions for the scenario "{d['scenario']}" at {d['level']} English level.
Topic focus: {d['topic'] or 'general'}.
Return JSON: {{"questions":[{{"question":"","purpose":"what this tests","tip":"how to approach it","sample_phrases":["useful phrases"]}}]}}"""


def p_evaluate(d):
    return f"""{ROLE}
Evaluate the answer to this practice question as a coach. Question: "{d['question']}"
Return JSON: {{"scores":{{"relevance":int,"structure":int,"grammar":int,"confidence":int,"overall":int}},
"feedback":"3 sentence assessment","strengths":["..."],"improvements":["..."],"model_answer":"a strong sample answer of similar length"}}
ANSWER:
\"\"\"{d['answer']}\"\"\""""


def metrics(text, seconds):
    words = re.findall(r"[A-Za-z']+", text)
    sents = [s for s in re.split(r"[.!?]+", text) if s.strip()]
    low = " " + " ".join(w.lower() for w in words) + " "
    fill = {f: low.count(f" {f} ") for f in FILLERS if low.count(f" {f} ")}
    m = {
        "word_count": len(words),
        "sentence_count": len(sents),
        "avg_sentence_length": round(len(words) / max(len(sents), 1), 1),
        "unique_word_ratio": round(
            len({w.lower() for w in words}) / max(len(words), 1), 2
        ),
        "filler_words": fill,
        "filler_total": sum(fill.values()),
    }
    if seconds:
        m["words_per_minute"] = round(len(words) / (seconds / 60))
    return m


def s(d, k, lo=1, hi=8000, default=None):
    v = d.get(k, default)
    if not isinstance(v, str):
        raise ApiError(
            400, "invalid_request", f"'{k}' is required and must be a string."
        )
    v = v.strip()
    if not lo <= len(v) <= hi:
        raise ApiError(
            400, "invalid_request", f"'{k}' must be between {lo} and {hi} characters."
        )
    return v


def num(d, k, default, lo, hi):
    try:
        v = float(d.get(k, default) or default)
    except (TypeError, ValueError):
        raise ApiError(400, "invalid_request", f"'{k}' must be a number.")
    if not lo <= v <= hi:
        raise ApiError(400, "invalid_request", f"'{k}' must be between {lo} and {hi}.")
    return v


def v_analyze(d):
    ctx = d.get("context", "speech")
    if ctx not in ("speech", "presentation", "interview", "email", "conversation"):
        raise ApiError(
            400,
            "invalid_request",
            "'context' must be speech, presentation, interview, email or conversation.",
        )
    return {
        "text": s(d, "text", 20, 8000),
        "context": ctx,
        "duration_seconds": num(d, "duration_seconds", 0, 0, 7200),
    }


def v_presentation(d):
    return {
        "topic": s(d, "topic", 3, 200),
        "audience": s(d, "audience", 2, 200, "General audience"),
        "duration_minutes": num(d, "duration_minutes", 5, 1, 120),
        "outline": s(d, "outline", 30, 8000),
    }


def v_question(d):
    sc = d.get("scenario", "job interview")
    if sc not in (
        "job interview",
        "presentation Q&A",
        "group discussion",
        "client meeting",
        "academic viva",
    ):
        raise ApiError(400, "invalid_request", "Unsupported 'scenario'.")
    lv = d.get("level", "intermediate")
    if lv not in ("beginner", "intermediate", "advanced"):
        raise ApiError(
            400,
            "invalid_request",
            "'level' must be beginner, intermediate or advanced.",
        )
    return {
        "scenario": sc,
        "level": lv,
        "count": int(num(d, "count", 3, 1, 5)),
        "topic": str(d.get("topic", ""))[:200],
    }


def v_evaluate(d):
    return {"question": s(d, "question", 5, 500), "answer": s(d, "answer", 10, 6000)}


KINDS = {
    "analyze": (v_analyze, p_analyze, "analysis.completed"),
    "presentation": (v_presentation, p_presentation, "presentation.completed"),
    "question": (v_question, p_question, "question.generated"),
    "evaluate": (v_evaluate, p_evaluate, "evaluation.completed"),
}


def deliver(hook, event, payload):
    body = json.dumps({"event": event, "created": now(), "data": payload})
    sig = hmac.new(hook["secret"].encode(), body.encode(), hashlib.sha256).hexdigest()
    try:
        status = requests.post(
            hook["url"],
            data=body,
            timeout=5,
            headers={
                "Content-Type": "application/json",
                "X-Speakwell-Event": event,
                "X-Speakwell-Signature": f"sha256={sig}",
            },
        ).status_code
    except requests.RequestException:
        status = 0
    with db() as c:
        c.execute(
            "INSERT INTO deliveries(hook_id,event,status,created) VALUES(?,?,?,?)",
            (hook["id"], event, status, now()),
        )


def fire(key_id, event, payload):
    if not key_id:
        return
    with db() as c:
        hooks = [
            dict(h)
            for h in c.execute("SELECT * FROM hooks WHERE key_id=?", (key_id,))
            if event in h["events"].split(",")
        ]
    threads = [
        threading.Thread(target=deliver, args=(h, event, payload)) for h in hooks
    ]
    [t.start() for t in threads]
    [
        t.join(timeout=6) for t in threads
    ]


def run(kind, data, key_id=None, user_id=None):
    validate, prompt, event = KINDS[kind]
    clean = validate(data or {})
    result = gemini(prompt(clean), list_key="questions" if kind == "question" else None)
    if kind == "question":
        items = result.get("questions")
        result["questions"] = [q for q in items if isinstance(q, dict) and isinstance(q.get("question"), str)] if isinstance(items, list) else []
        if not result["questions"]:
            raise ApiError(502, "bad_upstream_response", "The analysis service returned an unreadable response.")
    if kind == "analyze":
        result["metrics"] = metrics(clean["text"], clean["duration_seconds"])
    summary = (
        clean.get("text")
        or clean.get("outline")
        or clean.get("answer")
        or clean.get("scenario")
    )
    return record(kind, event, summary, result, key_id, user_id)


def record(kind, event, summary, result, key_id, user_id):
    score = (result.get("scores") or {}).get("overall")
    summary = summary[:120]
    with db() as c:
        cur = c.execute(
            "INSERT INTO history(key_id,user_id,kind,summary,score,result,created) VALUES(?,?,?,?,?,?,?) RETURNING id",
            (key_id, user_id, kind, summary, score, json.dumps(result), now()),
        )
        result["id"] = cur.fetchone()["id"]
    if user_id:
        touch_daily_activity(user_id)
    fire(key_id, event, {"id": result["id"], "kind": kind, "result": result})
    return result


def history(key_id, user_id=None):
    with db() as c:
        if DATABASE_URL:
            rows = c.execute("SELECT id,kind,summary,score,created FROM history WHERE key_id IS NOT DISTINCT FROM ? AND user_id IS NOT DISTINCT FROM ? ORDER BY id DESC LIMIT 50", (key_id, user_id)).fetchall()
        else:
            rows = c.execute("SELECT id,kind,summary,score,created FROM history WHERE ((key_id=? ) OR (key_id IS NULL AND ? IS NULL)) AND ((user_id=? ) OR (user_id IS NULL AND ? IS NULL)) ORDER BY id DESC LIMIT 50", (key_id, key_id, user_id, user_id)).fetchall()
    items = [dict(r) for r in rows]
    scores = [i["score"] for i in items if i["score"] is not None]
    return {
        "items": items,
        "count": len(items),
        "average_score": round(sum(scores) / len(scores), 1) if scores else None,
    }


_hits = {}


def authenticate():
    raw = (
        request.headers.get("X-API-Key")
        or request.headers.get("Authorization", "").replace("Bearer ", "", 1).strip()
    )
    if not raw:
        raise ApiError(
            401, "missing_api_key", "Provide your key in the X-API-Key header."
        )
    with db() as c:
        k = c.execute("SELECT * FROM keys WHERE hash=?", (sha(raw),)).fetchone()
        if not k:
            raise ApiError(401, "invalid_api_key", "The API key is not valid.")
        if k["revoked"]:
            raise ApiError(403, "revoked_api_key", "This API key has been revoked.")
        c.execute("UPDATE keys SET requests=requests+1 WHERE id=?", (k["id"],))
    window = [t for t in _hits.get(k["id"], []) if time.time() - t < 60]
    if len(window) >= RATE_LIMIT:
        raise ApiError(
            429, "rate_limited", f"Limit is {RATE_LIMIT} requests per minute."
        )
    _hits[k["id"]] = window + [time.time()]
    return k["id"]


def admin_only():
    token = os.getenv("ADMIN_TOKEN")
    if not token:
        raise ApiError(
            403, "admin_disabled", "ADMIN_TOKEN is not configured on the server."
        )
    if not hmac.compare_digest(request.headers.get("X-Admin-Token", ""), token):
        raise ApiError(401, "invalid_admin_token", "Admin token is incorrect.")


@app.errorhandler(ApiError)
def on_api_error(e):
    return jsonify(error={"code": e.code, "message": e.message}), e.status


@app.errorhandler(404)
def nf(_):
    return jsonify(error={"code": "not_found", "message": "Resource not found."}), 404


@app.errorhandler(413)
def too_large(_):
    return jsonify(error={"code": "file_too_large", "message": "This file is too large. The limit is 4 MB."}), 413


@app.errorhandler(405)
def na(_):
    return (
        jsonify(error={"code": "method_not_allowed", "message": "Method not allowed."}),
        405,
    )


@app.errorhandler(Exception)
def on_err(e):
    if isinstance(e, HTTPException):
        return (
            jsonify(
                error={
                    "code": (e.name or "error").lower().replace(" ", "_"),
                    "message": e.description,
                }
            ),
            e.code,
        )
    app.logger.exception(e)
    return (
        jsonify(
            error={"code": "internal_error", "message": "Unexpected server error."}
        ),
        500,
    )


def body():
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        raise ApiError(400, "invalid_json", "Request body must be a JSON object.")
    return d


def current_user():
    user_id = session.get("user_id")
    if not user_id:
        user_id = session.setdefault("guest_id", "guest:" + secrets.token_urlsafe(24))
    return user_id


def touch_daily_activity(user_id):
    day = datetime.now(timezone.utc).date()
    today, yesterday = day.isoformat(), (day - timedelta(days=1)).isoformat()
    with db() as c:
        row = c.execute("SELECT streak,last_day FROM learning_progress WHERE user_id=?", (user_id,)).fetchone()
        streak = row["streak"] if row else 0
        last = row["last_day"] if row else None
        if last != today:
            streak = streak + 1 if last == yesterday else 1
        c.execute("INSERT INTO learning_progress(user_id,streak,last_day,updated) VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET streak=excluded.streak,last_day=excluded.last_day,updated=excluded.updated", (user_id, streak, today, now()))


def save_user_activity(user_id, kind, summary, result):
    with db() as c:
        cur = c.execute("INSERT INTO history(key_id,user_id,kind,summary,score,result,created) VALUES(NULL,?,?,?,NULL,?,?) RETURNING id", (user_id, kind, summary[:120], json.dumps(result), now()))
        activity_id = cur.fetchone()["id"]
    touch_daily_activity(user_id)
    return activity_id


EMAIL_RE = re.compile(r"[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,}")
DUMMY_HASH = generate_password_hash("placeholder-password")
_auth_hits = {}


def require_csrf():
    expected, supplied = session.get("csrf_token"), request.headers.get("X-CSRF-Token")
    if not expected or not supplied or not hmac.compare_digest(supplied, expected):
        raise ApiError(403, "csrf_failed", "Refresh the page and try again.")


def throttle(*keys, limit=10):
    stamp = time.time()
    for key in keys:
        window = [t for t in _auth_hits.get(key, []) if stamp - t < 60]
        if len(window) >= limit:
            raise ApiError(429, "too_many_attempts", "Too many attempts. Please wait a minute and try again.")
        _auth_hits[key] = window + [stamp]


def start_session(user_id):
    session.clear()
    session.permanent = True
    with db() as c:
        previous = c.execute("SELECT idiom FROM login_idioms WHERE user_id=?", (user_id,)).fetchone()
        choices = [item for item in LOGIN_IDIOMS if not previous or item[0] != previous["idiom"]]
        idiom = secrets.choice(choices or LOGIN_IDIOMS)
        c.execute("INSERT INTO login_idioms(user_id,idiom) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET idiom=excluded.idiom", (user_id, idiom[0]))
    session["user_id"] = user_id
    session["csrf_token"] = secrets.token_urlsafe(32)
    session["login_idiom"] = {"phrase": idiom[0], "meaning": idiom[1], "example": idiom[2]}


def credentials():
    data = body()
    email, password = data.get("email"), data.get("password")
    if not isinstance(email, str) or not isinstance(password, str):
        raise ApiError(400, "invalid_request", "Email and password are required.")
    return email.strip().lower(), password


@app.get("/login")
def login_page():
    if not session.get("csrf_token"):
        session["csrf_token"] = secrets.token_urlsafe(32)
    return render_template("login.html", configured=bool(github and app.secret_key), csrf_token=session["csrf_token"])


@app.post("/auth/register")
def auth_register():
    if not app.secret_key:
        raise ApiError(503, "auth_not_configured", "Sign-in is not configured on the server.")
    require_csrf()
    email, password = credentials()
    if len(email) > 254 or not EMAIL_RE.fullmatch(email):
        raise ApiError(400, "invalid_email", "Enter a valid email address.")
    if not 8 <= len(password) <= 128:
        raise ApiError(400, "invalid_password", "Password must be between 8 and 128 characters.")
    throttle("reg:" + (request.remote_addr or ""))
    with db() as c:
        row = c.execute("INSERT INTO users(email,password_hash,created) VALUES(?,?,?) ON CONFLICT(email) DO NOTHING RETURNING id", (email, generate_password_hash(password), now())).fetchone()
    if not row:
        raise ApiError(409, "email_taken", "An account with this email already exists. Try signing in.")
    start_session("local:" + str(row["id"]))
    return jsonify(ok=True)


@app.post("/auth/signin")
def auth_signin():
    if not app.secret_key:
        raise ApiError(503, "auth_not_configured", "Sign-in is not configured on the server.")
    require_csrf()
    email, password = credentials()
    throttle("login:" + email, "login-ip:" + (request.remote_addr or ""))
    with db() as c:
        row = c.execute("SELECT id,password_hash FROM users WHERE email=?", (email,)).fetchone()
    valid = check_password_hash(row["password_hash"] if row else DUMMY_HASH, password)
    if not row or not valid:
        raise ApiError(401, "invalid_credentials", "Incorrect email or password.")
    start_session("local:" + str(row["id"]))
    return jsonify(ok=True)


@app.get("/guest")
def guest_login():
    session.clear()
    session.permanent = True
    session["guest_id"] = "guest:" + secrets.token_urlsafe(24)
    session["csrf_token"] = secrets.token_urlsafe(32)
    return redirect(url_for("index"))


@app.get("/auth/login")
def auth_login():
    if not github or not app.secret_key:
        return render_template("login.html", configured=False), 503
    redirect_uri = os.getenv("AUTH_REDIRECT_URI") or url_for("auth_callback", _external=True)
    return github.authorize_redirect(redirect_uri)


@app.get("/auth/callback")
def auth_callback():
    if not github or not app.secret_key:
        return render_template("login.html", configured=False), 503
    try:
        github.authorize_access_token()
        profile_response = github.get("user")
        profile_response.raise_for_status()
        profile = profile_response.json()
    except (OAuthError, requests.RequestException, ValueError):
        return render_template("login.html", configured=True, error="GitHub sign-in did not complete. Please try again."), 400
    if not isinstance(profile, dict) or not profile.get("id"):
        raise ApiError(403, "invalid_account", "GitHub did not return a valid account.")
    start_session("github:" + str(profile["id"]))
    return redirect(url_for("index"))


@app.post("/auth/logout")
def auth_logout():
    expected = session.get("csrf_token")
    supplied = request.headers.get("X-CSRF-Token")
    if expected and (not supplied or not hmac.compare_digest(supplied, expected)):
        raise ApiError(403, "csrf_failed", "Refresh the page and try again.")
    session.clear()
    return jsonify(ok=True)


@app.get("/")
def index():
    if not session.get("user_id") and not session.get("guest_id"):
        session.permanent = True
        session["guest_id"] = "guest:" + secrets.token_urlsafe(24)
        session["csrf_token"] = secrets.token_urlsafe(32)
    idiom = session.pop("login_idiom", None)
    return render_template("index.html", rate=RATE_LIMIT, csrf_token=session["csrf_token"], login_idiom=idiom)


@app.get("/ui/learn/progress")
def learn_progress():
    user_id = current_user()
    with db() as c:
        row = c.execute("SELECT * FROM learning_progress WHERE user_id=?", (user_id,)).fetchone()
        if not row:
            c.execute("INSERT INTO learning_progress(user_id,updated) VALUES(?,?)", (user_id, now()))
            row = c.execute("SELECT * FROM learning_progress WHERE user_id=?", (user_id,)).fetchone()
    return jsonify(points=row["points"], streak=row["streak"], completed=json.loads(row["completed"]), badges=json.loads(row["badges"]))


@app.post("/ui/learn/complete")
def learn_complete():
    user_id = current_user()
    expected, supplied = session.get("csrf_token"), request.headers.get("X-CSRF-Token")
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        raise ApiError(403, "csrf_failed", "Refresh the page and try again.")
    data = body()
    level, lesson = data.get("level"), data.get("lesson")
    if level not in ("Beginner", "Intermediate", "Advanced") or lesson not in ("0", "1", "2"):
        raise ApiError(400, "invalid_lesson", "Choose a valid learning level and lesson.")
    day = datetime.now(timezone.utc).date().isoformat()
    with db() as c:
        row = c.execute("SELECT * FROM learning_progress WHERE user_id=?", (user_id,)).fetchone()
        points = row["points"] if row else 0
        streak = row["streak"] if row else 0
        last = row["last_day"] if row else None
        completed = json.loads(row["completed"]) if row else []
        badges = json.loads(row["badges"]) if row else []
        key = level + ":" + lesson
        if key in completed:
            return jsonify(points=points, streak=streak, completed=completed, badges=badges, earned=0, already_completed=True)
        lesson_index = int(lesson)
        if lesson_index and level + ":" + str(lesson_index - 1) not in completed:
            raise ApiError(403, "lesson_locked", "Complete the previous lesson first.")
        level_order = ("Beginner", "Intermediate", "Advanced")
        level_index = level_order.index(level)
        if level_index and sum(1 for item in completed if item.startswith(level_order[level_index - 1] + ":")) < 3:
            raise ApiError(403, "level_locked", "Complete the previous level first.")
        yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
        streak = streak if last == day else (streak + 1 if last == yesterday else 1)
        earned = 50 + (25 if level == "Intermediate" else 50 if level == "Advanced" else 0)
        points += earned
        completed.append(key)
        if len(completed) >= 1 and "First steps" not in badges: badges.append("First steps")
        if streak >= 3 and "On a roll" not in badges: badges.append("On a roll")
        if points >= 500 and "Word wizard" not in badges: badges.append("Word wizard")
        c.execute("INSERT INTO learning_progress(user_id,points,streak,last_day,completed,badges,updated) VALUES(?,?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET points=excluded.points,streak=excluded.streak,last_day=excluded.last_day,completed=excluded.completed,badges=excluded.badges,updated=excluded.updated", (user_id, points, streak, day, json.dumps(completed), json.dumps(badges), now()))
    return jsonify(points=points, streak=streak, completed=completed, badges=badges, earned=earned, already_completed=False)


NOT_RECOGNIZED = "This word isn’t recognized in standard English"
VALID_PHRASE = re.compile(r"[A-Za-z][A-Za-z'-]*(?:\s+[A-Za-z][A-Za-z'-]*){0,5}")


def gemini_dictionary(phrase):
    prompt = (
        ROLE + f"""
You are a strict English dictionary. Decide whether "{phrase}" is a genuine English word, inflected form, idiom or common phrase.
Return JSON: {{"valid":bool,"phonetic":"IPA or empty string","definitions":[{{"part":"noun, verb, adjective, idiom...","definition":"","example":""}}]}}
Give at most 4 definitions. If it is random letters, a misspelling, or not English, set valid to false and definitions to []."""
    )
    try:
        result = gemini(prompt)
    except ApiError as exc:
        app.logger.warning("Gemini dictionary fallback failed for %s: %s", phrase, exc.code)
        return None
    items = result.get("definitions")
    if result.get("valid") is not True or not isinstance(items, list):
        return {"word": phrase, "error": NOT_RECOGNIZED}
    definitions = [
        {"part": str(i.get("part") or ""), "definition": str(i["definition"]), "example": str(i.get("example") or "")}
        for i in items if isinstance(i, dict) and isinstance(i.get("definition"), str) and i["definition"].strip()
    ]
    if not definitions:
        return {"word": phrase, "error": NOT_RECOGNIZED}
    return {"word": phrase, "phonetic": str(result.get("phonetic") or ""), "audio": "", "definitions": definitions[:6]}


def dictionary_entry(phrase):
    if len(phrase) > 60 or not VALID_PHRASE.fullmatch(phrase):
        return {"word": phrase[:60], "error": NOT_RECOGNIZED}
    provider_unavailable = False
    try:
        response = requests.get("https://api.dictionaryapi.dev/api/v2/entries/en/" + requests.utils.quote(phrase, safe=""), timeout=8)
        if response.status_code == 404:
            entries = []
        else:
            response.raise_for_status()
            entries = response.json()
            if not isinstance(entries, list):
                provider_unavailable = True
                entries = []
        if isinstance(entries, list) and entries and isinstance(entries[0], dict):
            entry = entries[0]
            definitions = [{"part": meaning.get("partOfSpeech", ""), "definition": item.get("definition", ""), "example": item.get("example", "")} for meaning in entry.get("meanings", []) if isinstance(meaning, dict) for item in meaning.get("definitions", []) if isinstance(item, dict) and item.get("definition")]
            if definitions:
                phonetics = entry.get("phonetics", [])
                phonetic = next((p.get("text") for p in phonetics if isinstance(p, dict) and p.get("text")), entry.get("phonetic", ""))
                audio = next((p.get("audio") for p in phonetics if isinstance(p, dict) and p.get("audio")), "")
                return {"word": phrase, "phonetic": phonetic, "audio": audio, "definitions": definitions[:8]}
    except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
        provider_unavailable = True
        app.logger.warning("Dictionary lookup failed for %s: %s", phrase, exc)
    try:
        fallback = requests.get("https://api.datamuse.com/words", params={"sp": phrase, "md": "d", "max": 5}, timeout=8)
        fallback.raise_for_status()
        matches = fallback.json()
        exact = [match for match in matches if match.get("word", "").lower() == phrase.lower()]
        definitions = []
        for match in exact:
            for definition in match.get("defs", []):
                part, separator, meaning = definition.partition("\t")
                if not separator:
                    part, meaning = "", definition
                definitions.append({"part": {"n": "noun", "v": "verb", "adj": "adjective", "adv": "adverb", "u": ""}.get(part, part), "definition": meaning.strip(), "example": ""})
        if definitions:
            return {"word": phrase, "phonetic": "", "audio": "", "definitions": definitions[:8]}
    except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
        provider_unavailable = True
        app.logger.warning("Fallback dictionary lookup failed for %s: %s", phrase, exc)
    verdict = gemini_dictionary(phrase)
    if verdict:
        return verdict if "error" not in verdict else {"word": phrase, "error": verdict["error"]}
    error = "Dictionary search is temporarily unavailable. Please try again." if provider_unavailable else NOT_RECOGNIZED
    return {"word": phrase, "error": error}


@app.get("/ui/learn/dictionary")
def learn_dictionary():
    user_id = current_user()
    query = (request.args.get("word") or "").strip()
    phrases = [part.strip() for part in query.split(",") if part.strip()]
    if not phrases or len(phrases) > 8:
        raise ApiError(400, "invalid_word", "Enter up to eight English words or phrases, separated by commas.")
    with ThreadPoolExecutor(max_workers=min(len(phrases), 8)) as pool:
        entries = list(pool.map(dictionary_entry, phrases))
    if any("temporarily unavailable" in entry.get("error", "") for entry in entries) and all("error" in entry for entry in entries):
        raise ApiError(503, "dictionary_unavailable", "Dictionary search is temporarily unavailable. Please try again.")
    save_user_activity(user_id, "dictionary", ", ".join(phrases), {"entries": entries})
    return jsonify(entries=entries)


@app.post("/ui/learn/translate")
def learn_translate():
    user_id = current_user()
    data = body()
    expected, supplied = session.get("csrf_token"), request.headers.get("X-CSRF-Token")
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        raise ApiError(403, "csrf_failed", "Refresh the page and try again.")
    text = data.get("text", "")
    native_languages = {"bn", "hi", "kn", "de"}
    source, target = data.get("source"), data.get("target")
    if not isinstance(text, str) or not text.strip() or len(text) > 4500 or source not in native_languages or target != "en":
        raise ApiError(400, "invalid_translation", "Speak or enter text in Bengali, Hindi, Kannada, or German and translate it into English.")
    chunks, current = [], ""
    for word in text.strip().split():
        candidate = f"{current} {word}" if current else word
        if len(candidate.encode("utf-8")) > 450 and current:
            chunks.append(current)
            current = word
        else:
            current = candidate
        if len(current.encode("utf-8")) > 450:
            raise ApiError(400, "invalid_translation", "A single word is too long to translate. Please try a shorter phrase.")
    if current:
        chunks.append(current)

    translated_text = None
    try:
        translations = []
        for chunk in chunks:
            response = requests.get("https://api.mymemory.translated.net/get", params={"q": chunk, "langpair": source + "|" + target}, timeout=12)
            response.raise_for_status()
            result = response.json()
            translated = result.get("responseData", {}).get("translatedText")
            if str(result.get("responseStatus")) != "200" or not isinstance(translated, str) or not translated.strip() or "MYMEMORY WARNING" in translated.upper():
                raise ValueError("Translation provider returned no translation")
            translations.append(html.unescape(translated).strip())
        translated_text = " ".join(translations)
    except (requests.RequestException, ValueError, AttributeError) as exc:
        app.logger.warning("MyMemory translation failed: %s", exc)
    if translated_text is None:
        try:
            names = {"bn": "Bengali", "hi": "Hindi", "kn": "Kannada", "de": "German"}
            result = gemini(ROLE + f"""
Translate this {names[source]} text into natural English. Return JSON: {{"translation":"English text only"}}
TEXT:
\"\"\"{text.strip()}\"\"\"""")
            candidate = result.get("translation")
            if isinstance(candidate, str) and candidate.strip():
                translated_text = candidate.strip()
        except ApiError as exc:
            app.logger.warning("Gemini translation fallback failed: %s", exc.code)
    if translated_text is None:
        raise ApiError(503, "translation_unavailable", "Translation is temporarily unavailable. Please try again.")
    save_user_activity(user_id, "translate", text.strip(), {"source": source, "translation": translated_text})
    return jsonify(translation=translated_text)


UPLOAD_LIMIT = 4_000_000
UPLOAD_TEXT_LIMIT = 30000
TEXT_TYPES = {".txt", ".md", ".pdf", ".docx"}
AUDIO_TYPES = {".mp3": "audio/mp3", ".wav": "audio/wav", ".m4a": "audio/mp4", ".ogg": "audio/ogg", ".flac": "audio/flac", ".aac": "audio/aac", ".webm": "audio/webm"}
CONTEXTS = ("speech", "presentation", "interview", "email", "conversation")


def extract_text(ext, data):
    try:
        if ext in (".txt", ".md"):
            text = data.decode("utf-8-sig", errors="replace")
        elif ext == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted:
                raise ApiError(400, "unreadable_file", "Password-protected PDFs are not supported.")
            text = "\n".join((page.extract_text() or "") for page in reader.pages[:60])
        else:
            from docx import Document
            doc = Document(io.BytesIO(data))
            cells = [cell.text for table in doc.tables for row in table.rows for cell in row.cells]
            text = "\n".join([p.text for p in doc.paragraphs] + cells)
    except ApiError:
        raise
    except Exception:
        raise ApiError(400, "unreadable_file", "This file could not be read. Check that it is a valid document.")
    text = re.sub(r"\n\s*\n+", "\n\n", text.replace("\x00", "")).strip()
    if len(text) < 20:
        raise ApiError(422, "no_text", "No readable text was found in this file. Scanned documents are not supported.")
    return text[:UPLOAD_TEXT_LIMIT]


@app.post("/ui/upload")
def ui_upload():
    user_id = current_user()
    require_csrf()
    upload = request.files.get("file")
    if not upload or not upload.filename:
        raise ApiError(400, "invalid_request", "Choose a file to upload.")
    name = os.path.basename(upload.filename.replace("\\", "/"))[:120]
    ext = os.path.splitext(name)[1].lower()
    if ext not in TEXT_TYPES and ext not in AUDIO_TYPES:
        raise ApiError(400, "unsupported_file", "Upload a .txt, .md, .pdf or .docx transcript, or a .mp3, .wav, .m4a, .ogg, .flac, .aac or .webm recording.")
    data = upload.read(UPLOAD_LIMIT + 1)
    if not data:
        raise ApiError(400, "invalid_request", "This file is empty.")
    if len(data) > UPLOAD_LIMIT:
        raise ApiError(413, "file_too_large", "This file is too large. The limit is 4 MB.")
    context = request.form.get("context", "speech")
    if context not in CONTEXTS:
        raise ApiError(400, "invalid_request", "'context' must be speech, presentation, interview, email or conversation.")
    duration = num(request.form, "duration_seconds", 0, 0, 7200)
    clean = {"context": context, "duration_seconds": duration}
    if ext in AUDIO_TYPES:
        result = gemini(p_analyze_audio({**clean, "text": ""}), (AUDIO_TYPES[ext], data))
        transcript = str(result.get("transcript") or "").strip()
        if len(transcript) < 20:
            raise ApiError(422, "no_speech", "No clear speech was found in this recording.")
        result["transcript"] = transcript[:UPLOAD_TEXT_LIMIT]
    else:
        transcript = extract_text(ext, data)
        result = gemini(p_analyze({**clean, "text": transcript}))
    result["metrics"] = metrics(transcript, duration)
    result["source"] = name
    return jsonify(record("analyze", "analysis.completed", name + ": " + transcript, result, None, user_id))


@app.post("/ui/<kind>")
def ui_run(kind):
    user_id = current_user()
    expected = session.get("csrf_token")
    supplied = request.headers.get("X-CSRF-Token")
    if not expected or not supplied or not hmac.compare_digest(supplied, expected):
        raise ApiError(403, "csrf_failed", "Refresh the page and try again.")
    if kind not in KINDS:
        raise ApiError(404, "not_found", "Unknown operation.")
    return jsonify(run(kind, body(), user_id=user_id))


@app.get("/ui/history")
def ui_history():
    return jsonify(history(None, current_user()))


@app.get("/ui/history/<int:hid>")
def ui_history_item(hid):
    user_id = current_user()
    with db() as c:
        r = c.execute(
            "SELECT * FROM history WHERE id=? AND key_id IS NULL AND user_id=?", (hid, user_id)
        ).fetchone()
    if not r:
        raise ApiError(404, "not_found", "Session not found.")
    return jsonify(
        {
            "id": r["id"],
            "kind": r["kind"],
            "summary": r["summary"],
            "created": r["created"],
            "result": json.loads(r["result"]),
        }
    )


@app.get("/api/v1/health")
def health():
    return jsonify(
        status="ok",
        model=MODEL or "automatic (best available)",
        gemini_configured=bool(os.getenv("GEMINI_API_KEY")),
        time=now(),
    )


@app.post("/api/v1/keys")
def create_key():
    admin_only()
    name = s(body(), "name", 2, 80)
    raw = "sk_sw_" + secrets.token_urlsafe(32)
    with db() as c:
        cur = c.execute(
            "INSERT INTO keys(name,prefix,hash,created) VALUES(?,?,?,?) RETURNING id",
            (name, raw[:12], sha(raw), now()),
        )
        key_id = cur.fetchone()["id"]
    return (
        jsonify(
            id=key_id,
            name=name,
            api_key=raw,
            note="Store this key now. It cannot be shown again.",
        ),
        201,
    )


@app.get("/api/v1/keys")
def list_keys():
    admin_only()
    with db() as c:
        rows = c.execute(
            "SELECT id,name,prefix,created,revoked,requests FROM keys ORDER BY id DESC"
        ).fetchall()
    return jsonify(keys=[dict(r) for r in rows])


@app.delete("/api/v1/keys/<int:kid>")
def revoke_key(kid):
    admin_only()
    with db() as c:
        n = c.execute("UPDATE keys SET revoked=1 WHERE id=?", (kid,)).rowcount
    if not n:
        raise ApiError(404, "not_found", "Key not found.")
    return "", 204


@app.post("/api/v1/<kind>")
def api_run(kind):
    if kind not in KINDS:
        raise ApiError(404, "not_found", "Unknown operation.")
    kid = authenticate()
    return jsonify(run(kind, body(), kid))


@app.get("/api/v1/history")
def api_history():
    return jsonify(history(authenticate()))


@app.post("/api/v1/webhooks")
def add_hook():
    kid = authenticate()
    d = body()
    url = s(d, "url", 8, 500)
    u = urlparse(url)
    if u.scheme not in ("https", "http") or not u.netloc:
        raise ApiError(400, "invalid_request", "'url' must be a valid http(s) URL.")
    events = d.get("events") or sorted(EVENTS)
    if not isinstance(events, list) or not set(events) <= EVENTS:
        raise ApiError(
            400, "invalid_request", f"'events' must be a subset of {sorted(EVENTS)}."
        )
    hid, secret = "wh_" + secrets.token_hex(6), "whsec_" + secrets.token_urlsafe(24)
    with db() as c:
        c.execute(
            "INSERT INTO hooks VALUES(?,?,?,?,?,?)",
            (hid, kid, url, ",".join(events), secret, now()),
        )
    return jsonify(id=hid, url=url, events=events, secret=secret), 201


@app.get("/api/v1/webhooks")
def list_hooks():
    kid = authenticate()
    with db() as c:
        rows = c.execute(
            "SELECT id,url,events,created FROM hooks WHERE key_id=?", (kid,)
        ).fetchall()
    return jsonify(
        webhooks=[{**dict(r), "events": r["events"].split(",")} for r in rows]
    )


@app.delete("/api/v1/webhooks/<hid>")
def del_hook(hid):
    kid = authenticate()
    with db() as c:
        n = c.execute("DELETE FROM hooks WHERE id=? AND key_id=?", (hid, kid)).rowcount
    if not n:
        raise ApiError(404, "not_found", "Webhook not found.")
    return "", 204


@app.get("/api/v1/webhooks/deliveries")
def deliveries():
    kid = authenticate()
    with db() as c:
        rows = c.execute(
            "SELECT d.hook_id,d.event,d.status,d.created FROM deliveries d JOIN hooks h ON h.id=d.hook_id WHERE h.key_id=? ORDER BY d.id DESC LIMIT 50",
            (kid,),
        ).fetchall()
    return jsonify(deliveries=[dict(r) for r in rows])


@app.post("/api/v1/webhooks/<hid>/test")
def test_hook(hid):
    kid = authenticate()
    with db() as c:
        h = c.execute(
            "SELECT * FROM hooks WHERE id=? AND key_id=?", (hid, kid)
        ).fetchone()
    if not h:
        raise ApiError(404, "not_found", "Webhook not found.")
    deliver(dict(h), "webhook.test", {"message": "Test delivery from Speakwell"})
    with db() as c:
        st = c.execute(
            "SELECT status FROM deliveries WHERE hook_id=? ORDER BY id DESC LIMIT 1",
            (hid,),
        ).fetchone()["status"]
    return jsonify(delivered=200 <= st < 300, remote_status=st)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", "5000")), debug=False)
