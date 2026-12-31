
import os
import re
import json
import psycopg2
from psycopg2 import Binary
from psycopg2.extras import RealDictCursor
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify, render_template, request, Response, abort, send_from_directory

app = Flask(__name__)

BASE = os.getenv(
    "SPORTS_API_BASE_URL",
    "https://v2.football.sportsapipro.com"
).rstrip("/")

KEY = os.getenv("SPORTS_API_KEY", "")
TIMEOUT = int(os.getenv("SPORTS_API_TIMEOUT", "20"))

DAILY_LIMIT = 100

# Base PostgreSQL externe (Supabase). Ne jamais mettre cette URL dans le HTML.
DATABASE_URL = os.getenv("SUPABASE_DB_URL") or os.getenv("DATABASE_URL", "")

MATCH_SECTIONS = {
    "statistics": 60,
    "lineups": 21600,
    "incidents": 30,
    "h2h": 86400,
    "shotmap": 60
}

DEFAULT_CACHE_TTL = 300

# Une même liste de rencontres est réutilisée pendant 24 heures.
# Les appels répétés au calendrier pendant cette période ne consomment
# donc pas de nouvelle requête SportsAPIPro.
SCHEDULE_CACHE_TTL = 86400  # 24 heures


# --------------------------------
# BASE DE DONNÉES POSTGRESQL EXTERNE
# --------------------------------


class DBConnection:
    """Petit adaptateur pour conserver la syntaxe con.execute(...) du Flask existant."""

    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, params=None):
        # Les requêtes de ce fichier utilisent ? comme marqueur.
        query = query.replace("?", "%s")
        cursor = self.connection.cursor()
        cursor.execute(query, params or ())
        return cursor

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type is None:
                self.connection.commit()
            else:
                self.connection.rollback()
        finally:
            self.connection.close()


def db():
    if not DATABASE_URL:
        raise RuntimeError(
            "SUPABASE_DB_URL manquante. Configure la chaîne PostgreSQL "
            "Supabase dans les variables d'environnement Render."
        )

    connection = psycopg2.connect(
        DATABASE_URL,
        sslmode="require",
        connect_timeout=10,
        cursor_factory=RealDictCursor
    )
    return DBConnection(connection)


def init_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS api_cache (
                cache_key TEXT PRIMARY KEY,
                response TEXT NOT NULL,
                expires_at DOUBLE PRECISION NOT NULL,
                saved_at DOUBLE PRECISION NOT NULL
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
            INSERT INTO quota_state (id, blocked_until)
            VALUES (1, NULL)
            ON CONFLICT (id) DO NOTHING
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS saved_favorites (
                id BIGSERIAL PRIMARY KEY,
                client_id TEXT NOT NULL,
                item_type TEXT NOT NULL CHECK(item_type IN ('match', 'team')),
                item_id TEXT NOT NULL,
                item_data TEXT NOT NULL,
                saved_at TEXT NOT NULL,
                UNIQUE(client_id, item_type, item_id)
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS team_logo_cache (
                team_id BIGINT PRIMARY KEY,
                image_data BYTEA NOT NULL,
                content_type TEXT NOT NULL,
                saved_at TEXT NOT NULL
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS team_logo_locks (
                team_id BIGINT PRIMARY KEY,
                locked_at DOUBLE PRECISION NOT NULL
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS tournament_logo_cache (
                tournament_id BIGINT PRIMARY KEY,
                image_data BYTEA NOT NULL,
                content_type TEXT NOT NULL,
                saved_at TEXT NOT NULL
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS tournament_logo_locks (
                tournament_id BIGINT PRIMARY KEY,
                locked_at DOUBLE PRECISION NOT NULL
            )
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

        con.execute("BEGIN")

        state = con.execute(
            "SELECT blocked_until FROM quota_state WHERE id = 1 FOR UPDATE"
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
            DO UPDATE SET calls = daily_usage.calls + 1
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

PAGES_DIR = os.path.join(app.root_path, "templates")
HOME_PAGE = "application-paris"      # interface affichée sur https://interface-ga3z.onrender.com


def serve_page(name):
    """Sert templates/<name>.html tel quel (sans Jinja) et jamais en cache,
    pour que chaque mise à jour du fichier soit visible immédiatement."""

    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        abort(404)

    filename = name + ".html"

    if not os.path.isfile(os.path.join(PAGES_DIR, filename)):
        abort(404)

    response = send_from_directory(PAGES_DIR, filename)
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/")
def home():

    # L'interface (barre de navigation + Historique + Détails + Statistiques).
    # Elle charge elle-même les autres fichiers dans ses onglets :
    #   Populaire -> /index.html
    return serve_page(HOME_PAGE)


@app.get("/<name>.html")
def html_page(name):

    # Tous les fichiers de templates/ sont accessibles ainsi :
    #   /index.html, /application-paris.html, et les futures pages
    #   (favoris.html, coupon.html, menu.html ...) sans rien ajouter ici.
    return serve_page(name)


# --------------------------------
# SANTÉ
# --------------------------------

@app.get("/health")
def health():

    return jsonify({
        "status": "ok",
        "service": "Football Coupon API",
        "api_key_configured": bool(KEY)
    })


@app.get("/api/storage-status")
def storage_status():
    """Diagnostic sans exposer l'URL, le mot de passe ou les clés."""
    try:
        with db() as con:
            counts = {}
            for table in (
                "api_cache", "daily_usage", "saved_favorites",
                "team_logo_cache", "team_logo_locks",
                "tournament_logo_cache", "tournament_logo_locks"
            ):
                row = con.execute(
                    f"SELECT COUNT(*) AS total FROM {table}"
                ).fetchone()
                counts[table] = row["total"]

            size_row = con.execute("""
                SELECT
                    pg_database_size(current_database()) AS database_bytes,
                    pg_size_pretty(pg_database_size(current_database())) AS database_size
            """).fetchone()

        return jsonify({
            "success": True,
            "storage": "PostgreSQL externe",
            "provider": "Supabase",
            "connected": True,
            "records": counts,
            "database": {
                "used_bytes": size_row["database_bytes"],
                "used_pretty": size_row["database_size"]
            }
        })
    except Exception:
        app.logger.exception("Diagnostic PostgreSQL impossible")
        return jsonify({
            "success": False,
            "storage": "PostgreSQL externe",
            "connected": False,
            "message": "Base externe inaccessible ou configuration incorrecte."
        }), 503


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
        "timezone": "UTC",
        "schedule_cache_ttl_seconds": SCHEDULE_CACHE_TTL,
        "note": "Les listes de matchs en cache ne consomment pas de nouvel appel SportsAPIPro."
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
        ttl=SCHEDULE_CACHE_TTL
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
        ttl=SCHEDULE_CACHE_TTL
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

    # 30 s : le score et le temps écoulé d'un match en direct restent à jour
    # (chaque match consulté coûte au plus ~2 requêtes par minute à l'API)
    data, error, meta = upstream(
        f"/api/match/{match_id}",
        ttl=30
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

def read_team_logo(team_id):
    """Retourne le logo enregistré, ou None s'il n'existe pas."""
    with db() as con:
        return con.execute(
            "SELECT image_data, content_type FROM team_logo_cache WHERE team_id = ?",
            (team_id,)
        ).fetchone()


def acquire_team_logo_lock(team_id):
    """
    Verrou PostgreSQL partagé entre les workers.
    Un seul worker peut réserver le téléchargement d'un logo donné.
    """
    deadline = time.monotonic() + TIMEOUT + 10
    stale_after = TIMEOUT + 30

    while time.monotonic() < deadline:
        with db() as con:
            cached_logo = con.execute(
                "SELECT image_data, content_type FROM team_logo_cache WHERE team_id = ?",
                (team_id,)
            ).fetchone()

            if cached_logo:
                return "cached", cached_logo

            con.execute(
                "DELETE FROM team_logo_locks WHERE locked_at < ?",
                (time.time() - stale_after,)
            )

            lock_row = con.execute("""
                INSERT INTO team_logo_locks (team_id, locked_at)
                VALUES (?, ?)
                ON CONFLICT (team_id) DO NOTHING
                RETURNING team_id
            """, (team_id, time.time())).fetchone()

            if lock_row:
                return "locked", None

        time.sleep(0.2)

    return "timeout", None

def release_team_logo_lock(team_id):
    with db() as con:
        con.execute(
            "DELETE FROM team_logo_locks WHERE team_id = ?",
            (team_id,)
        )


@app.get("/api/team-logo/<int:team_id>")
def team_logo(team_id):
    # Cache rapide : aucun quota consommé si le logo est déjà enregistré.
    cached_logo = read_team_logo(team_id)
    if cached_logo:
        return Response(
            cached_logo["image_data"],
            content_type=cached_logo["content_type"],
            headers={"Cache-Control": "public, max-age=2592000"}
        )

    if not KEY:
        return jsonify({"error": "SPORTS_API_KEY n'est pas configurée."}), 503

    # Un seul worker peut télécharger un même team_id à la fois.
    lock_status, cached_logo = acquire_team_logo_lock(team_id)

    if lock_status == "cached":
        return Response(
            cached_logo["image_data"],
            content_type=cached_logo["content_type"],
            headers={"Cache-Control": "public, max-age=2592000"}
        )

    if lock_status == "timeout":
        return jsonify({
            "error": "Le téléchargement de ce logo est déjà en cours. Réessayez dans quelques instants."
        }), 503

    try:
        # Le quota est réservé uniquement après acquisition du verrou.
        allowed, quota_error = reserve_call()
        if not allowed:
            return jsonify({
                "error": quota_error["message"],
                "reset_at": quota_error.get("reset_at")
            }), 429

        response = requests.get(
            f"{BASE}/images/teams/{team_id}",
            headers={"x-api-key": KEY, "Accept": "image/*"},
            timeout=TIMEOUT
        )

        if response.status_code == 429:
            block_until()
            return jsonify({"error": "Limite SportsAPI Pro atteinte."}), 429

        if response.status_code != 200 or not response.content:
            return jsonify({
                "error": "Logo indisponible",
                "upstream_status": response.status_code
            }), 502

        content_type = response.headers.get("Content-Type", "image/png")
        if not content_type.lower().startswith("image/"):
            return jsonify({
                "error": "La source n'a pas retourné une image.",
                "content_type": content_type
            }), 502

        with db() as con:
            con.execute("""
                INSERT INTO team_logo_cache (team_id, image_data, content_type, saved_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(team_id) DO UPDATE SET
                    image_data=excluded.image_data,
                    content_type=excluded.content_type,
                    saved_at=excluded.saved_at
            """, (
                team_id,
                Binary(response.content),
                content_type,
                datetime.now(timezone.utc).isoformat()
            ))

        return Response(
            response.content,
            content_type=content_type,
            headers={"Cache-Control": "public, max-age=2592000"}
        )

    except requests.RequestException:
        app.logger.exception("Erreur récupération logo")
        return jsonify({"error": "Service des images indisponible."}), 502

    finally:
        release_team_logo_lock(team_id)


# --------------------------------
# LOGOS DES COMPÉTITIONS
# --------------------------------

def read_tournament_logo(tournament_id):
    """Retourne le logo de compétition enregistré dans PostgreSQL."""
    with db() as con:
        return con.execute(
            """SELECT image_data, content_type
               FROM tournament_logo_cache
               WHERE tournament_id = ?""",
            (tournament_id,)
        ).fetchone()


def acquire_tournament_logo_lock(tournament_id):
    """Évite plusieurs téléchargements simultanés du même logo."""
    deadline = time.monotonic() + TIMEOUT + 10
    stale_after = TIMEOUT + 30

    while time.monotonic() < deadline:
        with db() as con:
            cached_logo = con.execute(
                """SELECT image_data, content_type
                   FROM tournament_logo_cache
                   WHERE tournament_id = ?""",
                (tournament_id,)
            ).fetchone()

            if cached_logo:
                return "cached", cached_logo

            con.execute(
                "DELETE FROM tournament_logo_locks WHERE locked_at < ?",
                (time.time() - stale_after,)
            )

            lock_row = con.execute("""
                INSERT INTO tournament_logo_locks (tournament_id, locked_at)
                VALUES (?, ?)
                ON CONFLICT (tournament_id) DO NOTHING
                RETURNING tournament_id
            """, (tournament_id, time.time())).fetchone()

            if lock_row:
                return "locked", None

        time.sleep(0.2)

    return "timeout", None


def release_tournament_logo_lock(tournament_id):
    with db() as con:
        con.execute(
            "DELETE FROM tournament_logo_locks WHERE tournament_id = ?",
            (tournament_id,)
        )


@app.get("/api/tournament-logo/<int:tournament_id>")
def tournament_logo(tournament_id):
    # Le navigateur et le serveur réutilisent le logo déjà enregistré.
    cached_logo = read_tournament_logo(tournament_id)
    if cached_logo:
        return Response(
            cached_logo["image_data"],
            content_type=cached_logo["content_type"],
            headers={"Cache-Control": "public, max-age=2592000"}
        )

    if not KEY:
        return jsonify({"error": "SPORTS_API_KEY n'est pas configurée."}), 503

    lock_status, cached_logo = acquire_tournament_logo_lock(tournament_id)

    if lock_status == "cached":
        return Response(
            cached_logo["image_data"],
            content_type=cached_logo["content_type"],
            headers={"Cache-Control": "public, max-age=2592000"}
        )

    if lock_status == "timeout":
        return jsonify({
            "error": "Le téléchargement de ce logo est déjà en cours. Réessayez."
        }), 503

    try:
        allowed, quota_error = reserve_call()
        if not allowed:
            return jsonify({
                "error": quota_error["message"],
                "reset_at": quota_error.get("reset_at")
            }), 429

        # Route officielle SportsAPIPro V2 pour les logos de compétitions.
        response = requests.get(
            f"{BASE}/images/tournaments/{tournament_id}",
            headers={"x-api-key": KEY, "Accept": "image/*"},
            timeout=TIMEOUT
        )

        if response.status_code == 429:
            block_until()
            return jsonify({"error": "Limite SportsAPI Pro atteinte."}), 429

        if response.status_code != 200 or not response.content:
            return jsonify({
                "error": "Logo de compétition indisponible.",
                "upstream_status": response.status_code
            }), 502

        content_type = response.headers.get("Content-Type", "image/png")
        if not content_type.lower().startswith("image/"):
            return jsonify({
                "error": "La source n'a pas retourné une image.",
                "content_type": content_type
            }), 502

        with db() as con:
            con.execute("""
                INSERT INTO tournament_logo_cache
                    (tournament_id, image_data, content_type, saved_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(tournament_id) DO UPDATE SET
                    image_data=excluded.image_data,
                    content_type=excluded.content_type,
                    saved_at=excluded.saved_at
            """, (
                tournament_id,
                Binary(response.content),
                content_type,
                datetime.now(timezone.utc).isoformat()
            ))

        return Response(
            response.content,
            content_type=content_type,
            headers={"Cache-Control": "public, max-age=2592000"}
        )

    except requests.RequestException:
        app.logger.exception("Erreur récupération logo de compétition")
        return jsonify({"error": "Service des images indisponible."}), 502

    finally:
        release_tournament_logo_lock(tournament_id)


# --------------------------------
# FAVORIS : MATCHS ET ÉQUIPES
# --------------------------------

def valid_favorite_payload(payload):
    if not isinstance(payload, dict):
        return None, (jsonify({"error": "Le corps JSON est obligatoire."}), 400)

    client_id = str(payload.get("client_id", "")).strip()
    item_type = str(payload.get("type", "")).strip().lower()
    item_id = str(payload.get("item_id", "")).strip()
    item_data = payload.get("data", {})

    if not client_id or len(client_id) > 120:
        return None, (jsonify({"error": "client_id manquant ou invalide."}), 400)
    if item_type not in ("match", "team"):
        return None, (jsonify({"error": "type doit être 'match' ou 'team'."}), 400)
    if not item_id or len(item_id) > 160:
        return None, (jsonify({"error": "item_id manquant ou invalide."}), 400)
    if not isinstance(item_data, dict):
        return None, (jsonify({"error": "data doit être un objet JSON."}), 400)

    return {
        "client_id": client_id,
        "type": item_type,
        "item_id": item_id,
        "data": item_data
    }, None


@app.route("/api/favorites", methods=["GET"])
def list_favorites():
    client_id = request.args.get("client_id", "").strip()
    item_type = request.args.get("type", "").strip().lower()

    if not client_id or len(client_id) > 120:
        return jsonify({"error": "client_id manquant ou invalide."}), 400
    if item_type and item_type not in ("match", "team"):
        return jsonify({"error": "type doit être 'match' ou 'team'."}), 400

    with db() as con:
        if item_type:
            rows = con.execute(
                "SELECT item_type, item_id, item_data, saved_at FROM saved_favorites WHERE client_id=? AND item_type=? ORDER BY id DESC",
                (client_id, item_type)
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT item_type, item_id, item_data, saved_at FROM saved_favorites WHERE client_id=? ORDER BY id DESC",
                (client_id,)
            ).fetchall()

    return jsonify({
        "success": True,
        "count": len(rows),
        "favorites": [
            {"type": row["item_type"], "item_id": row["item_id"],
             "data": json.loads(row["item_data"]), "saved_at": row["saved_at"]}
            for row in rows
        ]
    })


@app.route("/api/favorites", methods=["POST"])
def save_favorite():
    payload, error = valid_favorite_payload(request.get_json(silent=True))
    if error:
        return error

    saved_at = datetime.now(timezone.utc).isoformat()
    with db() as con:
        con.execute("""
            INSERT INTO saved_favorites (client_id, item_type, item_id, item_data, saved_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(client_id, item_type, item_id)
            DO UPDATE SET item_data=excluded.item_data, saved_at=excluded.saved_at
        """, (payload["client_id"], payload["type"], payload["item_id"],
              json.dumps(payload["data"], ensure_ascii=False), saved_at))

    return jsonify({"success": True, "message": "Favori enregistré.",
                    "type": payload["type"], "item_id": payload["item_id"]}), 201


@app.route("/api/favorites", methods=["DELETE"])
def delete_favorite():
    client_id = request.args.get("client_id", "").strip()
    item_type = request.args.get("type", "").strip().lower()
    item_id = request.args.get("item_id", "").strip()

    if not client_id or not item_id or item_type not in ("match", "team"):
        return jsonify({"error": "client_id, type et item_id sont obligatoires."}), 400

    with db() as con:
        cursor = con.execute(
            "DELETE FROM saved_favorites WHERE client_id=? AND item_type=? AND item_id=?",
            (client_id, item_type, item_id)
        )

    return jsonify({"success": True, "deleted": cursor.rowcount})


# --------------------------------
# DÉMARRAGE
# --------------------------------

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000"))
    )
    
