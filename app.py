
import os
import json
import sqlite3
from datetime import datetime, timezone, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify, render_template, request, Response

app = Flask(__name__)

BASE = os.getenv(
    "SPORTS_API_BASE_URL",
    "https://v2.football.sportsapipro.com"
).rstrip("/")

KEY = os.getenv("SPORTS_API_KEY", "")
TIMEOUT = int(os.getenv("SPORTS_API_TIMEOUT", "20"))

DAILY_LIMIT = 100

# Sur Render, utiliser /var/data si un disque persistant est configuré.
DB_PATH = os.getenv(
    "GOLSINYALI_DB_PATH",
    "/tmp/golsinyali.sqlite3"
)

MATCH_SECTIONS = {
    "statistics": 60,
    "lineups": 21600,
    "incidents": 30,
    "h2h": 86400,
    "shotmap": 60
}

DEFAULT_CACHE_TTL = 300


# --------------------------------
# BASE DE DONNÉES SQLITE
# --------------------------------

def db():

    connection = sqlite3.connect(
        DB_PATH,
        timeout=20
    )

    connection.row_factory = sqlite3.Row

    return connection


def init_db():

    folder = os.path.dirname(DB_PATH)

    if folder:
        os.makedirs(folder, exist_ok=True)

    with db() as con:

        con.execute("""
            CREATE TABLE IF NOT EXISTS api_cache (
                cache_key TEXT PRIMARY KEY,
                response TEXT NOT NULL,
                expires_at REAL NOT NULL,
                saved_at REAL NOT NULL
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS daily_usage (
                day TEXT PRIMARY KEY,
                calls INTEGER NOT NULL DEFAULT 0
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS quota_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                blocked_until TEXT
            )
        """)

        con.execute("""
            INSERT OR IGNORE INTO quota_state (id, blocked_until)
            VALUES (1, NULL)
        """)


init_db()


# --------------------------------
# TEMPS ET QUOTA
# --------------------------------

def utc_now():
    return datetime.now(timezone.utc)


def current_day():
    return utc_now().strftime("%Y-%m-%d")


def next_midnight():
    now = utc_now()

    tomorrow = (
        now.replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0
        ) + timedelta(days=1)
    )

    return tomorrow.isoformat()


def get_usage():

    with db() as con:

        row = con.execute(
            "SELECT calls FROM daily_usage WHERE day = ?",
            (current_day(),)
        ).fetchone()

        state = con.execute(
            "SELECT blocked_until FROM quota_state WHERE id = 1"
        ).fetchone()

    calls = row["calls"] if row else 0

    blocked_until = (
        state["blocked_until"] if state else None
    )

    return calls, blocked_until


def reserve_call():

    now = utc_now()

    with db() as con:

        con.execute("BEGIN IMMEDIATE")

        state = con.execute(
            "SELECT blocked_until FROM quota_state WHERE id = 1"
        ).fetchone()

        blocked_until = (
            state["blocked_until"] if state else None
        )

        if blocked_until:

            try:
                reset_time = datetime.fromisoformat(
                    blocked_until
                )

                if now < reset_time:
                    con.commit()

                    return False, {
                        "message": "Quota API temporairement bloqué.",
                        "status": 429,
                        "reset_at": blocked_until
                    }

            except ValueError:
                pass

            con.execute("""
                UPDATE quota_state
                SET blocked_until = NULL
                WHERE id = 1
            """)

        day = current_day()

        row = con.execute(
            "SELECT calls FROM daily_usage WHERE day = ?",
            (day,)
        ).fetchone()

        calls = row["calls"] if row else 0

        if calls >= DAILY_LIMIT:

            con.commit()

            return False, {
                "message": "Limite quotidienne locale atteinte.",
                "status": 429,
                "reset_at": next_midnight()
            }

        con.execute("""
            INSERT INTO daily_usage (day, calls)
            VALUES (?, 1)
            ON CONFLICT(day)
            DO UPDATE SET calls = calls + 1
        """, (day,))

        con.commit()

    return True, None


def block_until(reset_at=None):

    if not reset_at:
        reset_at = next_midnight()

    with db() as con:

        con.execute("""
            UPDATE quota_state
            SET blocked_until = ?
            WHERE id = 1
        """, (reset_at,))


# --------------------------------
# CACHE
# --------------------------------

def make_cache_key(path, params=None):

    query = urlencode(
        sorted((params or {}).items()),
        doseq=True
    )

    return path + ("?" + query if query else "")


def read_cache(key):

    with db() as con:

        row = con.execute("""
            SELECT response, expires_at, saved_at
            FROM api_cache
            WHERE cache_key = ?
        """, (key,)).fetchone()

    if not row:
        return None

    try:
        data = json.loads(row["response"])
    except ValueError:
        return None

    return {
        "data": data,
        "expires_at": row["expires_at"],
        "saved_at": row["saved_at"],
        "fresh": utc_now().timestamp() < row["expires_at"]
    }


def save_cache(key, data, ttl):

    now = utc_now().timestamp()

    serialized = json.dumps(
        data,
        ensure_ascii=False
    )

    with db() as con:

        con.execute("""
            INSERT INTO api_cache (
                cache_key,
                response,
                expires_at,
                saved_at
            )
            VALUES (?, ?, ?, ?)

            ON CONFLICT(cache_key)
            DO UPDATE SET
                response = excluded.response,
                expires_at = excluded.expires_at,
                saved_at = excluded.saved_at
        """, (
            key,
            serialized,
            now + ttl,
            now
        ))


# --------------------------------
# APPEL SPORTSAPI PRO
# --------------------------------

def upstream(path, params=None, ttl=DEFAULT_CACHE_TTL):

    if not KEY:

        return None, {
            "message": "SPORTS_API_KEY n'est pas configurée.",
            "status": 503
        }, {}

    cache_key = make_cache_key(path, params)

    cached = read_cache(cache_key)

    # Réponse en cache encore valide : aucun appel API.
    if cached and cached["fresh"]:

        return cached["data"], None, {
            "cached": True,
            "stale": False
        }

    # Réserver une requête avant de contacter le fournisseur.
    allowed, quota_error = reserve_call()

    if not allowed:

        if cached:

            return cached["data"], None, {
                "cached": True,
                "stale": True,
                "quota_blocked": True
            }

        return None, quota_error, {}

    try:

        response = requests.get(
            BASE + path,
            headers={
                "x-api-key": KEY,
                "Accept": "application/json"
            },
            params=params,
            timeout=TIMEOUT
        )

        try:
            data = response.json()

        except ValueError:
            data = {
                "response_preview": response.text[:1500]
            }

        if response.status_code == 429:

            details = data if isinstance(data, dict) else {}

            reset_at = details.get("reset_at")

            block_until(reset_at)

            error = {
                "message": "Limite SportsAPI Pro atteinte.",
                "status": 429,
                "upstream_status": 429,
                "details": data
            }

            if cached:

                return cached["data"], None, {
                    "cached": True,
                    "stale": True,
                    "quota_blocked": True
                }

            return None, error, {}

        if not response.ok:

            if cached:

                return cached["data"], None, {
                    "cached": True,
                    "stale": True
                }

            return None, {
                "message": "Erreur SportsAPI Pro.",
                "status": 502,
                "upstream_status": response.status_code,
                "details": data
            }, {}

        save_cache(cache_key, data, ttl)

        return data, None, {
            "cached": False,
            "stale": False
        }

    except requests.Timeout:

        if cached:

            return cached["data"], None, {
                "cached": True,
                "stale": True
            }

        return None, {
            "message": "Délai dépassé.",
            "status": 504
        }, {}

    except requests.RequestException:

        app.logger.exception("Erreur SportsAPI Pro")

        if cached:

            return cached["data"], None, {
                "cached": True,
                "stale": True
            }

        return None, {
            "message": "Impossible de joindre SportsAPI Pro.",
            "status": 502
        }, {}


# --------------------------------
# RÉPONSE API
# --------------------------------

def api_response(data, error, meta=None):

    if error:

        return jsonify({
            "success": False,
            "error": error["message"],
            "details": error.get("details"),
            "upstream_status": error.get("upstream_status"),
            "reset_at": error.get("reset_at")
        }), error["status"]

    response = jsonify(data)

    meta = meta or {}

    response.headers["X-Golsinyali-Cache"] = (
        "HIT" if meta.get("cached") else "MISS"
    )

    response.headers["X-Golsinyali-Stale"] = str(
        meta.get("stale", False)
    ).lower()

    return response


# --------------------------------
# PAGE PRINCIPALE
# --------------------------------

@app.get("/")
def home():

    return render_template("index.html")


# --------------------------------
# SANTÉ
# --------------------------------

@app.get("/health")
def health():

    return jsonify({
        "status": "ok",
        "service": "Golsinyali AI",
        "api_key_configured": bool(KEY)
    })


# --------------------------------
# COMPTEUR QUOTIDIEN
# --------------------------------

@app.get("/api/quota")
def quota():

    calls, blocked_until = get_usage()

    return jsonify({
        "success": True,
        "limit": DAILY_LIMIT,
        "used": calls,
        "remaining": max(0, DAILY_LIMIT - calls),
        "percentage": round(
            calls / DAILY_LIMIT * 100,
            1
        ),
        "blocked_until": blocked_until,
        "timezone": "UTC"
    })


# --------------------------------
# RECHERCHE ÉQUIPE
# --------------------------------

@app.get("/api/team-search")
def team_search():

    q = (request.args.get("q") or "").strip()

    if not q or len(q) > 100:

        return jsonify({
            "error": "Nom d'équipe invalide."
        }), 400

    data, error, meta = upstream(
        "/api/search",
        {"q": q},
        ttl=86400
    )

    return api_response(data, error, meta)


# --------------------------------
# CALENDRIER
# --------------------------------

@app.get("/api/schedule/<date_value>")
def schedule(date_value):

    try:
        datetime.strptime(date_value, "%Y-%m-%d")

    except ValueError:

        return jsonify({
            "error": "Date attendue au format YYYY-MM-DD."
        }), 400

    data, error, meta = upstream(
        "/api/schedule/" + date_value,
        ttl=1800
    )

    return api_response(data, error, meta)


# --------------------------------
# CALENDRIER PAR JOUR (COUPON HTML)
# --------------------------------

LOME_TZ = ZoneInfo("Africa/Lome")

def date_in_lome(offset_days=0):
    """Retourne la date locale de Lomé avec un décalage en jours."""
    from datetime import datetime, timedelta
    return (datetime.now(LOME_TZ).date() + timedelta(days=offset_days)).isoformat()


def matches_for_date(date_value):
    """Réutilise la route calendrier existante et son cache."""
    try:
        datetime.strptime(date_value, "%Y-%m-%d")
    except ValueError:
        return jsonify({
            "success": False,
            "error": "Date attendue au format YYYY-MM-DD."
        }), 400

    data, error, meta = upstream(
        "/api/schedule/" + date_value,
        ttl=1800
    )
    return api_response(data, error, meta)


@app.get("/api/matches/day/yesterday")
def matches_yesterday():
    return matches_for_date(date_in_lome(-1))


@app.get("/api/matches/day/today")
def matches_today():
    return matches_for_date(date_in_lome(0))


@app.get("/api/matches/day/tomorrow")
def matches_tomorrow():
    return matches_for_date(date_in_lome(1))


@app.get("/api/matches/date/<date_value>")
def matches_custom_date(date_value):
    return matches_for_date(date_value)


@app.get("/api/matches")
def matches_by_query_date():
    date_value = (request.args.get("date") or "").strip()
    if not date_value:
        return jsonify({
            "success": False,
            "error": "Paramètre date requis : /api/matches?date=YYYY-MM-DD"
        }), 400
    return matches_for_date(date_value)


# --------------------------------
# DÉTAILS DU MATCH
# --------------------------------

@app.get("/api/match/<int:match_id>")
def match_details(match_id):

    data, error, meta = upstream(
        f"/api/match/{match_id}",
        ttl=3600
    )

    return api_response(data, error, meta)


# --------------------------------
# ENDPOINTS INDIVIDUELS DU MATCH
# --------------------------------

@app.get("/api/match/<int:match_id>/<section>")
def match_section(match_id, section):

    if section not in MATCH_SECTIONS:

        return jsonify({
            "error": "Section inconnue."
        }), 404

    data, error, meta = upstream(
        f"/api/match/{match_id}/{section}",
        ttl=MATCH_SECTIONS[section]
    )

    return api_response(data, error, meta)


# --------------------------------
# TABLEAU DE BORD COMPLET
# --------------------------------

@app.get("/api/match/<int:match_id>/dashboard")
def match_dashboard(match_id):

    endpoints = {
        "match": (
            f"/api/match/{match_id}",
            3600
        ),
        "statistics": (
            f"/api/match/{match_id}/statistics",
            MATCH_SECTIONS["statistics"]
        ),
        "lineups": (
            f"/api/match/{match_id}/lineups",
            MATCH_SECTIONS["lineups"]
        ),
        "incidents": (
            f"/api/match/{match_id}/incidents",
            MATCH_SECTIONS["incidents"]
        ),
        "h2h": (
            f"/api/match/{match_id}/h2h",
            MATCH_SECTIONS["h2h"]
        ),
        "shotmap": (
            f"/api/match/{match_id}/shotmap",
            MATCH_SECTIONS["shotmap"]
        )
    }

    results = {}

    for name, (path, ttl) in endpoints.items():

        data, error, meta = upstream(
            path,
            ttl=ttl
        )

        if error:

            results[name] = {
                "available": False,
                "error": error["message"],
                "status": error["status"],
                "upstream_status": error.get(
                    "upstream_status"
                ),
                "details": error.get("details")
            }

        else:

            results[name] = {
                "available": True,
                "data": data,
                "cached": meta.get("cached", False),
                "stale": meta.get("stale", False)
            }

    return jsonify({
        "success": results["match"]["available"],
        "match_id": match_id,
        "source": "SportsAPI Pro",
        "sections": results
    })


# --------------------------------
# LOGOS DES ÉQUIPES
# --------------------------------

@app.get("/api/team-logo/<int:team_id>")
def team_logo(team_id):

    if not KEY:

        return jsonify({
            "error": "SPORTS_API_KEY n'est pas configurée."
        }), 503

    allowed, quota_error = reserve_call()

    if not allowed:

        return jsonify({
            "error": quota_error["message"],
            "reset_at": quota_error.get("reset_at")
        }), 429

    try:

        response = requests.get(
            f"{BASE}/images/teams/{team_id}",
            headers={
                "x-api-key": KEY
            },
            timeout=TIMEOUT
        )

        if response.status_code == 429:

            block_until()

            return jsonify({
                "error": "Limite SportsAPI Pro atteinte."
            }), 429

        if response.status_code != 200:

            return jsonify({
                "error": "Logo indisponible",
                "upstream_status": response.status_code
            }), 502

        return Response(
            response.content,
            content_type=response.headers.get(
                "Content-Type",
                "image/png"
            ),
            headers={
                "Cache-Control": "public, max-age=86400"
            }
        )

    except requests.RequestException:

        app.logger.exception("Erreur récupération logo")

        return jsonify({
            "error": "Service des images indisponible."
        }), 502


# --------------------------------
# DÉMARRAGE
# --------------------------------

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000"))
    )
    
