
import os
from datetime import datetime

import requests
from flask import Flask, jsonify, render_template, request, Response

app = Flask(__name__)

BASE = os.getenv(
    "SPORTS_API_BASE_URL",
    "https://v2.football.sportsapipro.com"
).rstrip("/")

KEY = os.getenv("SPORTS_API_KEY", "")
TIMEOUT = int(os.getenv("SPORTS_API_TIMEOUT", "20"))


# --------------------------------
# APPEL API
# --------------------------------

def upstream(path, params=None):

    if not KEY:
        return None, {
            "message": "SPORTS_API_KEY n'est pas configurée.",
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
                "message": "Erreur SportsAPI Pro.",
                "status": 502,
                "upstream_status": response.status_code,
                "details": data
            }

        return data, None

    except requests.Timeout:
        return None, {
            "message": "Délai dépassé.",
            "status": 504
        }

    except requests.RequestException:
        app.logger.exception("Erreur SportsAPI")

        return None, {
            "message": "Impossible de joindre SportsAPI Pro.",
            "status": 502
        }


def api_response(data, error):

    if error:
        return jsonify(
            error=error["message"],
            details=error.get("details"),
            upstream_status=error.get("upstream_status")
        ), error["status"]

    return jsonify(data)


# --------------------------------
# PAGE PRINCIPALE
# --------------------------------

@app.get("/")
def home():
    return render_template("index.html")


# --------------------------------
# SANTÉ DU SERVEUR
# --------------------------------

@app.get("/health")
def health():

    return jsonify(
        status="ok",
        service="Golsinyali AI",
        api_key_configured=bool(KEY)
    )


# --------------------------------
# RECHERCHE ÉQUIPE
# --------------------------------

@app.get("/api/team-search")
def team_search():

    q = (request.args.get("q") or "").strip()

    if not q or len(q) > 100:
        return jsonify(
            error="Nom d'équipe invalide."
        ), 400

    data, error = upstream(
        "/api/search",
        {"q": q}
    )

    return api_response(data, error)


# --------------------------------
# PROGRAMME DES MATCHS
# --------------------------------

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


# --------------------------------
# DONNÉES PRINCIPALES DU MATCH
# --------------------------------

@app.get("/api/match/<int:match_id>")
def match_details(match_id):

    data, error = upstream(
        f"/api/match/{match_id}"
    )

    return api_response(data, error)


# --------------------------------
# DIAGNOSTIC DU MATCH
# --------------------------------

@app.get("/api/match/<int:match_id>/dashboard")
def match_dashboard(match_id):

    endpoints = {
        "match": f"/api/match/{match_id}",
        "statistics": f"/api/match/{match_id}/statistics",
        "lineups": f"/api/match/{match_id}/lineups",
        "incidents": f"/api/match/{match_id}/incidents",
        "h2h": f"/api/match/{match_id}/h2h",
        "shotmap": f"/api/match/{match_id}/shotmap"
    }

    results = {}

    for name, path in endpoints.items():

        data, error = upstream(path)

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

    return jsonify({
        "success": results["match"]["available"],
        "match_id": match_id,
        "source": "SportsAPI Pro",
        "sections": results
    })


# --------------------------------
# LOGO DES ÉQUIPES
# --------------------------------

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


# --------------------------------
# DÉMARRAGE
# --------------------------------

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000"))
)
