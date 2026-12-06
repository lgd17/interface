
import os
from datetime import datetime
from flask import Flask, jsonify, render_template, request, Response
import requests

app = Flask(__name__)

BASE = os.getenv(
    "SPORTS_API_BASE_URL",
    "https://v2.football.sportsapipro.com"
).rstrip("/")

KEY = os.getenv("SPORTS_API_KEY", "")
TIMEOUT = int(os.getenv("SPORTS_API_TIMEOUT", "20"))


def upstream(path, params=None):
    if not KEY:
        return None, ("SPORTS_API_KEY n'est pas configurée sur Render.", 503)

    try:
        r = requests.get(
            BASE + path,
            headers={
                "x-api-key": KEY,
                "Accept": "application/json"
            },
            params=params,
            timeout=TIMEOUT
        )
    except requests.Timeout:
        return None, ("Délai dépassé lors de l'appel API.", 504)
    except requests.RequestException:
        app.logger.exception("Erreur SportsAPI")
        return None, ("Impossible de joindre SportsAPI Pro.", 502)

    try:
        data = r.json()
    except ValueError:
        data = {
            "upstream_status": r.status_code,
            "response_preview": r.text[:1500]
        }
        if not r.ok:
            return data, (f"Erreur HTTP fournisseur : {r.status_code}", 502)

    if not r.ok:
        return data, (f"Erreur HTTP fournisseur : {r.status_code}", 502)

    return data, None


@app.get("/")
def home():
    return render_template("index.html")


@app.get("/health")
def health():
    return jsonify(
        status="ok",
        service="Interface Pari Demo",
        api_key_configured=bool(KEY)
    )


@app.get("/api/team-search")
def team_search():
    q = (request.args.get("q") or "").strip()

    if not q or len(q) > 100:
        return jsonify(
            error="Indique un nom d'équipe valide dans le paramètre q."
        ), 400

    data, error = upstream("/api/search", {"q": q})

    if error:
        message, status = error
        return jsonify(error=message, details=data), status

    return jsonify(data)


@app.get("/api/schedule/<date_value>")

import os
import time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from flask import Flask, jsonify, render_template, request, Response

app = Flask(__name__)

BASE = os.getenv(
    "SPORTS_API_BASE_URL",
    "https://v2.football.sportsapipro.com"
).rstrip("/")

KEY = os.getenv("SPORTS_API_KEY", "")
TIMEOUT = int(os.getenv("SPORTS_API_TIMEOUT", "20"))

# Cache temporaire en mémoire
CACHE = {}
CACHE_TTL = 60


def cache_get(key):
    item = CACHE.get(key)

    if not item:
        return None

    if time.time() - item["time"] > CACHE_TTL:
        CACHE.pop(key, None)
        return None

    return item["data"]


def cache_set(key, data):
    CACHE[key] = {
        "time": time.time(),
        "data": data
    }


def upstream(path, params=None):
    if not KEY:
        return None, {
            "message": "SPORTS_API_KEY n'est pas configurée.",
            "status": 503
        }

    try:
        r = requests.get(
            BASE + path,
            headers={
                "x-api-key": KEY,
                "Accept": "application/json"
            },
            params=params,
            timeout=TIMEOUT
        )

        try:
            data = r.json()
        except ValueError:
            data = {
                "response_preview": r.text[:1500]
            }

        if not r.ok:
            return None, {
                "message": "Erreur retournée par SportsAPI Pro.",
                "status": r.status_code,
                "details": data
            }

        return data, None

    except requests.Timeout:
        return None, {
            "message": "Délai dépassé lors de l'appel API.",
            "status": 504
        }

    except requests.RequestException as exc:
        app.logger.exception("Erreur SportsAPI")
        return None, {
            "message": "Impossible de joindre SportsAPI Pro.",
            "status": 502,
            "details": str(exc)
        }


def api_response(data, error):
    if error:
        return jsonify(error=error["message"],
                       details=error.get("details")), error["status"]

    return jsonify(data)


@app.get("/")
def home():
    return render_template("index.html")


@app.get("/health")
def health():
    return jsonify(
        status="ok",
        service="Interface Pari Demo",
        api_key_configured=bool(KEY)
    )


@app.get("/api/team-search")
def team_search():
    q = (request.args.get("q") or "").strip()

    if not q or len(q) > 100:
        return jsonify(error="Nom d'équipe invalide."), 400

    data, error = upstream("/api/search", {"q": q})
    return api_response(data, error)


@app.get("/api/schedule/<date_value>")
def schedule(date_value):
    try:
        datetime.strptime(date_value, "%Y-%m-%d")
    except ValueError:
        return jsonify(
            error="Date attendue au format YYYY-MM-DD."
        ), 400

    data, error = upstream("/api/schedule/" + date_value)
    return api_response(data, error)


@app.get("/api/match/<int:match_id>/dashboard")
def match_dashboard(match_id):

    cache_key = f"match-dashboard-{match_id}"
    cached = cache_get(cache_key)

    if cached:
        return jsonify(cached)

    # Endpoints de données du match
    endpoints = {
        "match": f"/api/match/{match_id}",
        "statistics": f"/api/match/{match_id}/statistics",
        "lineups": f"/api/match/{match_id}/lineups",
        "incidents": f"/api/match/{match_id}/incidents",
        "h2h": f"/api/match/{match_id}/h2h",
        "shotmap": f"/api/match/{match_id}/shotmap"
    }

    results = {}

    # Appels parallèles pour réduire le temps de chargement
    with ThreadPoolExecutor(max_workers=6) as executor:

        futures = {
            executor.submit(upstream, path): name
            for name, path in endpoints.items()
        }

        for future in as_completed(futures):
            name = futures[future]

            try:
                data, error = future.result()

                if error:
                    results[name] = {
                        "available": False,
                        "status": error["status"],
                        "error": error["message"],
                        "details": error.get("details")
                    }
                else:
                    results[name] = {
                        "available": True,
                        "data": data
                    }

            except Exception as exc:
                app.logger.exception(
                    "Erreur section match : %s", name
                )

                results[name] = {
                    "available": False,
                    "error": str(exc)
                }

    dashboard = {
        "success": results.get("match", {}).get("available", False),
        "match_id": match_id,
        "source": "SportsAPI Pro",
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "sections": results
    }

    cache_set(cache_key, dashboard)

    return jsonify(dashboard)


@app.get("/api/team-logo/<int:team_id>")
def team_logo(team_id):
    if not KEY:
        return jsonify(
            error="SPORTS_API_KEY n'est pas configurée."
        ), 503


import os
import time
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from flask import Flask, jsonify, render_template, request, Response

app = Flask(__name__)

BASE = os.getenv(
    "SPORTS_API_BASE_URL",
    "https://v2.football.sportsapipro.com"
).rstrip("/")

KEY = os.getenv("SPORTS_API_KEY", "")
TIMEOUT = int(os.getenv("SPORTS_API_TIMEOUT", "20"))

# Cache temporaire
CACHE = {}
CACHE_TTL = 60


# -----------------------------
# CACHE
# -----------------------------

def cache_get(key):
    item = CACHE.get(key)

    if not item:
        return None

    if time.time() - item["time"] > CACHE_TTL:
        CACHE.pop(key, None)
        return None

    return item["data"]


def cache_set(key, data):
    CACHE[key] = {
        "time": time.time(),
        "data": data
    }


# -----------------------------
# APPEL SPORTSAPI
# -----------------------------

def upstream(path, params=None):

    if not KEY:
        return None, {
            "message": "SPORTS_API_KEY n'est pas configurée sur Render.",
            "status": 503
        }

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

        if not response.ok:
            return None, {
                "message": "Erreur retournée par SportsAPI Pro.",
                "status": 502,
                "upstream_status": response.status_code,
                "details": data
            }

        return data, None

    except requests.Timeout:
        return None, {
            "message": "Délai dépassé lors de l'appel API.",
            "status": 504
        }

    except requests.RequestException as exc:
        app.logger.exception("Erreur SportsAPI")

        return None, {
            "message": "Impossible de joindre SportsAPI Pro.",
            "status": 502,
            "details": str(exc)
        }


def api_response(data, error):

    if error:
        return jsonify(
            error=error["message"],
            details=error.get("details")
        ), error["status"]

    return jsonify(data)


# -----------------------------
# PAGE PRINCIPALE
# -----------------------------

@app.get("/")
def home():
    return render_template("index.html")


# -----------------------------
# ÉTAT DU SERVEUR
# -----------------------------

@app.get("/health")
def health():
    return jsonify(
        status="ok",
        service="Golsinyali AI",
        api_key_configured=bool(KEY)
    )


# -----------------------------
# RECHERCHE ÉQUIPE
# -----------------------------

@app.get("/api/team-search")
def team_search():

    q = (request.args.get("q") or "").strip()

    if not q or len(q) > 100:
        return jsonify(
            error="Indique un nom d'équipe valide."
        ), 400

    data, error = upstream(
        "/api/search",
        {"q": q}
    )

    return api_response(data, error)


# -----------------------------
# PROGRAMME DES MATCHS
# -----------------------------

@app.get("/api/schedule/<date_value>")
def schedule(date_value):

    try:
        datetime.strptime(date_value, "%Y-%m-%d")
    except ValueError:
        return jsonify(
            error="Date attendue au format YYYY-MM-DD."
        ), 400

    data, error = upstream(
        "/api/schedule/" + date_value
    )

    return api_response(data, error)


# -----------------------------
# TABLEAU DE DONNÉES DU MATCH
# -----------------------------

@app.get("/api/match/<int:match_id>/dashboard")
def match_dashboard(match_id):

    cache_key = f"match-dashboard-{match_id}"

    cached = cache_get(cache_key)

    if cached is not None:
        return jsonify(cached)

    # Routes à tester auprès du fournisseur.
    endpoints = {
        "match": f"/api/match/{match_id}",
        "statistics": f"/api/match/{match_id}/statistics",
        "lineups": f"/api/match/{match_id}/lineups",
        "incidents": f"/api/match/{match_id}/incidents",
        "h2h": f"/api/match/{match_id}/h2h",
        "shotmap": f"/api/match/{match_id}/shotmap"
    }

    results = {}

    with ThreadPoolExecutor(max_workers=6) as executor:

        futures = {
            executor.submit(upstream, path): name
            for name, path in endpoints.items()
        }

        for future in as_completed(futures):

            name = futures[future]

            try:
                data, error = future.result()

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
                        "data": data
                    }

            except Exception:
                app.logger.exception(
                    "Erreur section match : %s",
                    name
                )

                results[name] = {
                    "available": False,
                    "error": "Erreur interne pendant le traitement."
                }

    dashboard = {
        "success": results.get(
            "match", {}
        ).get("available", False),

        "match_id": match_id,

        "source": "SportsAPI Pro",

        "generated_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "sections": results
    }

    cache_set(cache_key, dashboard)

    return jsonify(dashboard)


# -----------------------------
# LOGO DES ÉQUIPES
# -----------------------------

@app.get("/api/team-logo/<int:team_id>")
def team_logo(team_id):

    if not KEY:
        return jsonify(
            error="SPORTS_API_KEY n'est pas configurée."
        ), 503

    try:
        response = requests.get(
            f"{BASE}/images/teams/{team_id}",
            headers={
                "x-api-key": KEY
            },
            timeout=TIMEOUT

import os
import time
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from flask import Flask, jsonify, render_template, request, Response

app = Flask(__name__)

BASE = os.getenv(
    "SPORTS_API_BASE_URL",
    "https://v2.football.sportsapipro.com"
).rstrip("/")

KEY = os.getenv("SPORTS_API_KEY", "")
TIMEOUT = int(os.getenv("SPORTS_API_TIMEOUT", "20"))

# Cache temporaire
CACHE = {}
CACHE_TTL = 60


# -----------------------------
# CACHE
# -----------------------------

def cache_get(key):
    item = CACHE.get(key)

    if not item:
        return None

    if time.time() - item["time"] > CACHE_TTL:
        CACHE.pop(key, None)
        return None

    return item["data"]


def cache_set(key, data):
    CACHE[key] = {
        "time": time.time(),
        "data": data
    }


# -----------------------------
# APPEL SPORTSAPI
# -----------------------------

def upstream(path, params=None):

    if not KEY:
        return None, {
            "message": "SPORTS_API_KEY n'est pas configurée sur Render.",
            "status": 503
        }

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

        if not response.ok:
            return None, {
                "message": "Erreur retournée par SportsAPI Pro.",
                "status": 502,
                "upstream_status": response.status_code,
                "details": data
            }

        return data, None

    except requests.Timeout:
        return None, {
            "message": "Délai dépassé lors de l'appel API.",
            "status": 504
        }

    except requests.RequestException as exc:
        app.logger.exception("Erreur SportsAPI")

        return None, {
            "message": "Impossible de joindre SportsAPI Pro.",
            "status": 502,
            "details": str(exc)
        }


def api_response(data, error):

    if error:
        return jsonify(
            error=error["message"],
            details=error.get("details")
        ), error["status"]

    return jsonify(data)


# -----------------------------
# PAGE PRINCIPALE
# -----------------------------

@app.get("/")
def home():
    return render_template("index.html")


# -----------------------------
# ÉTAT DU SERVEUR
# -----------------------------

@app.get("/health")
def health():
    return jsonify(
        status="ok",
        service="Golsinyali AI",
        api_key_configured=bool(KEY)
    )


# -----------------------------
# RECHERCHE ÉQUIPE
# -----------------------------

@app.get("/api/team-search")
def team_search():

    q = (request.args.get("q") or "").strip()

    if not q or len(q) > 100:
        return jsonify(
            error="Indique un nom d'équipe valide."
        ), 400

    data, error = upstream(
        "/api/search",
        {"q": q}
    )

    return api_response(data, error)


# -----------------------------
# PROGRAMME DES MATCHS
# -----------------------------

@app.get("/api/schedule/<date_value>")
def schedule(date_value):

    try:
        datetime.strptime(date_value, "%Y-%m-%d")
    except ValueError:
        return jsonify(
            error="Date attendue au format YYYY-MM-DD."
        ), 400

    data, error = upstream(
        "/api/schedule/" + date_value
    )

    return api_response(data, error)


# -----------------------------
# TABLEAU DE DONNÉES DU MATCH
# -----------------------------

@app.get("/api/match/<int:match_id>/dashboard")
def match_dashboard(match_id):

import os
import time
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from flask import Flask, jsonify, render_template, request, Response

app = Flask(__name__)

BASE = os.getenv(
    "SPORTS_API_BASE_URL",
    "https://v2.football.sportsapipro.com"
).rstrip("/")

KEY = os.getenv("SPORTS_API_KEY", "")
TIMEOUT = int(os.getenv("SPORTS_API_TIMEOUT", "20"))

# Cache temporaire
CACHE = {}
CACHE_TTL = 60


# -----------------------------
# CACHE
# -----------------------------

def cache_get(key):
    item = CACHE.get(key)

    if not item:
        return None

    if time.time() - item["time"] > CACHE_TTL:
        CACHE.pop(key, None)
        return None

    return item["data"]


def cache_set(key, data):
    CACHE[key] = {
        "time": time.time(),
        "data": data
    }


# -----------------------------
# APPEL SPORTSAPI
# -----------------------------

def upstream(path, params=None):

    if not KEY:
        return None, {
            "message": "SPORTS_API_KEY n'est pas configurée sur Render.",
            "status": 503
        }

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

        if not response.ok:
            return None, {
                "message": "Erreur retournée par SportsAPI Pro.",
                "status": 502,
                "upstream_status": response.status_code,
                "details": data
            }

        return data, None

    except requests.Timeout:
        return None, {
            "message": "Délai dépassé lors de l'appel API.",
            "status": 504
        }

    except requests.RequestException as exc:
        app.logger.exception("Erreur SportsAPI")

        return None, {
            "message": "Impossible de joindre SportsAPI Pro.",
            "status": 502,
            "details": str(exc)
        }


def api_response(data, error):

    if error:
        return jsonify(
            error=error["message"],
            details=error.get("details")
        ), error["status"]

    return jsonify(data)


# -----------------------------
# PAGE PRINCIPALE
# -----------------------------

@app.get("/")
def home():
    return render_template("index.html")


# -----------------------------
# ÉTAT DU SERVEUR
# -----------------------------

@app.get("/health")
def health():
    return jsonify(
        status="ok",
        service="Golsinyali AI",
        api_key_configured=bool(KEY)
    )


# -----------------------------
# RECHERCHE ÉQUIPE
# -----------------------------

@app.get("/api/team-search")
def team_search():

    q = (request.args.get("q") or "").strip()

    if not q or len(q) > 100:
        return jsonify(
            error="Indique un nom d'équipe valide."
        ), 400

    data, error = upstream(
        "/api/search",
        {"q": q}
    )

    return api_response(data, error)


# -----------------------------
# PROGRAMME DES MATCHS
# -----------------------------

@app.get("/api/schedule/<date_value>")
def schedule(date_value):

    try:
        datetime.strptime(date_value, "%Y-%m-%d")
    except ValueError:
        return jsonify(
            error="Date attendue au format YYYY-MM-DD."
        ), 400

    data, error = upstream(
        "/api/schedule/" + date_value
    )

    return api_response(data, error)


# -----------------------------
# TABLEAU DE DONNÉES DU MATCH
# -----------------------------

@app.get("/api/match/<int:match_id>/dashboard")
def match_dashboard(match_id):

    cache_key = f"match-dashboard-{match_id}"

    cached = cache_get(cache_key)

    if cached is not None:
        return jsonify(cached)

    # Routes à tester auprès du fournisseur.
    endpoints = {
        "match": f"/api/match/{match_id}",
        "statistics": f"/api/match/{match_id}/statistics",
        "lineups": f"/api/match/{match_id}/lineups",
        "incidents": f"/api/match/{match_id}/incidents",
        "h2h": f"/api/match/{match_id}/h2h",
        "shotmap": f"/api/match/{match_id}/shotmap"
    }

    results = {}

    with ThreadPoolExecutor(max_workers=6) as executor:

        futures = {
            executor.submit(upstream, path): name
            for name, path in endpoints.items()
        }

        for future in as_completed(futures):

            name = futures[future]

            try:
                data, error = future.result()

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
                        "data": data
                    }

            except Exception:
                app.logger.exception(
                    "Erreur section match : %s",
                    name
                )

                results[name] = {
                    "available": False,
                    "error": "Erreur interne pendant le traitement."
                }

    dashboard = {
        "success": results.get(
            "match", {}
        ).get("available", False),

        "match_id": match_id,

        "source": "SportsAPI Pro",

        "generated_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "sections": results
    }

    cache_set(cache_key, dashboard)

    return jsonify(dashboard)


# -----------------------------
# LOGO DES ÉQUIPES
# -----------------------------

@app.get("/api/team-logo/<int:team_id>")
def team_logo(team_id):

    if not KEY:
        return jsonify(
            error="SPORTS_API_KEY n'est pas configurée."
        ), 503

    try:
        response = requests.get(
            f"{BASE}/images/teams/{team_id}",
            headers={
                "x-api-key": KEY
            },
            timeout=TIMEOUT
        )

        if response.status_code != 200:
            return jsonify(
                error="Logo indisponible",
                upstream_status=response.status_code
            ), 502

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

        return jsonify(
            error="Service des images indisponible."
        ), 502


# -----------------------------
# DÉMARRAGE
# -----------------------------

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000"))
    )


    cache_key = f"match-dashboard-{match_id}"

    cached = cache_get(cache_key)

    if cached is not None:
        return jsonify(cached)

    # Routes à tester auprès du fournisseur.
    endpoints = {
        "match": f"/api/match/{match_id}",
        "statistics": f"/api/match/{match_id}/statistics",
        "lineups": f"/api/match/{match_id}/lineups",
        "incidents": f"/api/match/{match_id}/incidents",
        "h2h": f"/api/match/{match_id}/h2h",
        "shotmap": f"/api/match/{match_id}/shotmap"
    }

    results = {}

    with ThreadPoolExecutor(max_workers=6) as executor:

        futures = {
            executor.submit(upstream, path): name
            for name, path in endpoints.items()

import os
import time
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from flask import Flask, jsonify, render_template, request, Response

app = Flask(__name__)

BASE = os.getenv(
    "SPORTS_API_BASE_URL",
    "https://v2.football.sportsapipro.com"
).rstrip("/")

KEY = os.getenv("SPORTS_API_KEY", "")
TIMEOUT = int(os.getenv("SPORTS_API_TIMEOUT", "20"))

# Cache temporaire
CACHE = {}
CACHE_TTL = 60


# -----------------------------
# CACHE
# -----------------------------

def cache_get(key):
    item = CACHE.get(key)

    if not item:
        return None

    if time.time() - item["time"] > CACHE_TTL:
        CACHE.pop(key, None)
        return None

    return item["data"]


def cache_set(key, data):
    CACHE[key] = {
        "time": time.time(),
        "data": data
    }


# -----------------------------
# APPEL SPORTSAPI
# -----------------------------

def upstream(path, params=None):

    if not KEY:
        return None, {
            "message": "SPORTS_API_KEY n'est pas configurée sur Render.",
            "status": 503
        }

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

        if not response.ok:
            return None, {
                "message": "Erreur retournée par SportsAPI Pro.",
                "status": 502,
                "upstream_status": response.status_code,
                "details": data
            }

        return data, None

    except requests.Timeout:
        return None, {
            "message": "Délai dépassé lors de l'appel API.",
            "status": 504
        }

    except requests.RequestException as exc:
        app.logger.exception("Erreur SportsAPI")

        return None, {
            "message": "Impossible de joindre SportsAPI Pro.",
            "status": 502,
            "details": str(exc)
        }


def api_response(data, error):

    if error:
        return jsonify(
            error=error["message"],
            details=error.get("details")
        ), error["status"]

    return jsonify(data)


# -----------------------------
# PAGE PRINCIPALE
# -----------------------------

@app.get("/")
def home():
    return render_template("index.html")


# -----------------------------
# ÉTAT DU SERVEUR
# -----------------------------

@app.get("/health")
def health():
    return jsonify(
        status="ok",
        service="Golsinyali AI",
        api_key_configured=bool(KEY)
    )


# -----------------------------
# RECHERCHE ÉQUIPE
# -----------------------------

@app.get("/api/team-search")
def team_search():

    q = (request.args.get("q") or "").strip()

    if not q or len(q) > 100:
        return jsonify(
            error="Indique un nom d'équipe valide."
        ), 400

    data, error = upstream(
        "/api/search",
        {"q": q}
    )

    return api_response(data, error)


# -----------------------------
# PROGRAMME DES MATCHS
# -----------------------------

@app.get("/api/schedule/<date_value>")
def schedule(date_value):

    try:
        datetime.strptime(date_value, "%Y-%m-%d")
    except ValueError:
        return jsonify(
            error="Date attendue au format YYYY-MM-DD."
        ), 400

    data, error = upstream(
        "/api/schedule/" + date_value
    )

    return api_response(data, error)


# -----------------------------
# TABLEAU DE DONNÉES DU MATCH
# -----------------------------

@app.get("/api/match/<int:match_id>/dashboard")
def match_dashboard(match_id):

    cache_key = f"match-dashboard-{match_id}"

    cached = cache_get(cache_key)

    if cached is not None:
        return jsonify(cached)

    # Routes à tester auprès du fournisseur.
    endpoints = {
        "match": f"/api/match/{match_id}",
        "statistics": f"/api/match/{match_id}/statistics",
        "lineups": f"/api/match/{match_id}/lineups",
        "incidents": f"/api/match/{match_id}/incidents",
        "h2h": f"/api/match/{match_id}/h2h",
        "shotmap": f"/api/match/{match_id}/shotmap"
    }

    results = {}

    with ThreadPoolExecutor(max_workers=6) as executor:

        futures = {
            executor.submit(upstream, path): name
            for name, path in endpoints.items()
        }

        for future in as_completed(futures):

            name = futures[future]

            try:
                data, error = future.result()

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
                        "data": data
                    }

            except Exception:
                app.logger.exception(
                    "Erreur section match : %s",
                    name
                )

                results[name] = {
                    "available": False,
                    "error": "Erreur interne pendant le traitement."
                }

    dashboard = {
        "success": results.get(
            "match", {}
        ).get("available", False),

        "match_id": match_id,

        "source": "SportsAPI Pro",

        "generated_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "sections": results
    }

    cache_set(cache_key, dashboard)

    return jsonify(dashboard)



import os
import time
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from flask import Flask, jsonify, render_template, request, Response

app = Flask(__name__)

BASE = os.getenv(
    "SPORTS_API_BASE_URL",
    "https://v2.football.sportsapipro.com"
).rstrip("/")

KEY = os.getenv("SPORTS_API_KEY", "")
TIMEOUT = int(os.getenv("SPORTS_API_TIMEOUT", "20"))

# Cache temporaire
CACHE = {}
CACHE_TTL = 60


# -----------------------------
# CACHE
# -----------------------------

def cache_get(key):
    item = CACHE.get(key)

    if not item:
        return None

    if time.time() - item["time"] > CACHE_TTL:
        CACHE.pop(key, None)
        return None

    return item["data"]


def cache_set(key, data):
    CACHE[key] = {
        "time": time.time(),
        "data": data
    }


# -----------------------------
# APPEL SPORTSAPI
# -----------------------------

def upstream(path, params=None):

    if not KEY:
        return None, {
            "message": "SPORTS_API_KEY n'est pas configurée sur Render.",
            "status": 503
        }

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

        if not response.ok:
            return None, {
                "message": "Erreur retournée par SportsAPI Pro.",
                "status": 502,
                "upstream_status": response.status_code,
                "details": data
            }

        return data, None

    except requests.Timeout:
        return None, {
            "message": "Délai dépassé lors de l'appel API.",
            "status": 504
        }

    except requests.RequestException as exc:
        app.logger.exception("Erreur SportsAPI")

        return None, {
            "message": "Impossible de joindre SportsAPI Pro.",
            "status": 502,
            "details": str(exc)
        }


def api_response(data, error):

    if error:
        return jsonify(
            error=error["message"],
            details=error.get("details")
        ), error["status"]

    return jsonify(data)


# -----------------------------
# PAGE PRINCIPALE
# -----------------------------

@app.get("/")
def home():
    return render_template("index.html")


# -----------------------------
# ÉTAT DU SERVEUR
# -----------------------------

@app.get("/health")
def health():
    return jsonify(
        status="ok",
        service="Golsinyali AI",
        api_key_configured=bool(KEY)
    )


# -----------------------------
# RECHERCHE ÉQUIPE
# -----------------------------

@app.get("/api/team-search")
def team_search():

    q = (request.args.get("q") or "").strip()

    if not q or len(q) > 100:
        return jsonify(
            error="Indique un nom d'équipe valide."
        ), 400

    data, error = upstream(
        "/api/search",
        {"q": q}
    )

    return api_response(data, error)


# -----------------------------
# PROGRAMME DES MATCHS
# -----------------------------

@app.get("/api/schedule/<date_value>")
def schedule(date_value):

    try:
        datetime.strptime(date_value, "%Y-%m-%d")
    except ValueError:
        return jsonify(
            error="Date attendue au format YYYY-MM-DD."
        ), 400

    data, error = upstream(
        "/api/schedule/" + date_value
    )

    return api_response(data, error)


# -----------------------------
# TABLEAU DE DONNÉES DU MATCH
# -----------------------------

@app.get("/api/match/<int:match_id>/dashboard")
def match_dashboard(match_id):

    cache_key = f"match-dashboard-{match_id}"

    cached = cache_get(cache_key)

    if cached is not None:
        return jsonify(cached)

    # Routes à tester auprès du fournisseur.
    endpoints = {
        "match": f"/api/match/{match_id}",
        "statistics": f"/api/match/{match_id}/statistics",
        "lineups": f"/api/match/{match_id}/lineups",
        "incidents": f"/api/match/{match_id}/incidents",
        "h2h": f"/api/match/{match_id}/h2h",
        "shotmap": f"/api/match/{match_id}/shotmap"
    }

    results = {}

    with ThreadPoolExecutor(max_workers=6) as executor:

        futures = {
            executor.submit(upstream, path): name
            for name, path in endpoints.items()
        }

        for future in as_completed(futures):

            name = futures[future]

            try:
                data, error = future.result()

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
                        "data": data
                    }

            except Exception:
                app.logger.exception(
                    "Erreur section match : %s",
                    name
                )

                results[name] = {
                    "available": False,
                    "error": "Erreur interne pendant le traitement."
                }

    dashboard = {
        "success": results.get(
            "match", {}
        ).get("available", False),

        "match_id": match_id,

        "source": "SportsAPI Pro",

        "generated_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "sections": results
    }

    cache_set(cache_key, dashboard)

    return jsonify(dashboard)


# -----------------------------
# LOGO DES ÉQUIPES
# -----------------------------

@app.get("/api/team-logo/<int:team_id>")
def team_logo(team_id):

    if not KEY:
        return jsonify(
            error="SPORTS_API_KEY n'est pas configurée."
        ), 503

    try:
        response = requests.get(
            f"{BASE}/images/teams/{team_id}",
            headers={
                "x-api-key": KEY
            },
            timeout=TIMEOUT
        )

        if response.status_code != 200:
            return jsonify(
                error="Logo indisponible",
                upstream_status=response.status_code
            ), 502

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

        return jsonify(
            error="Service des images indisponible."
        ), 502


# -----------------------------
# DÉMARRAGE
# -----------------------------

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000"))
    )

       app.logger.exception("Erreur récupération logo")

        return jsonify(
            error="Service des images indisponible."
        ), 502


# -----------------------------
# DÉMARRAGE
# -----------------------------

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000"))
    )

