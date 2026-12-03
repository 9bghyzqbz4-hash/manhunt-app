import asyncio
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from enum import Enum
from pathlib import Path
from typing import Dict, List

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse

from manhunt_server import Coordonnees, PartieManhunt

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("manhunt")

CODE_PIN_ADMIN = (os.environ.get("CODE_PIN_ADMIN") or "").strip()
INDEX_PATH = Path(__file__).parent / "index.html"

CENTRE_DEFAUT = Coordonnees(48.2973, 4.0744)
POINTS_VALIDES = [
    Coordonnees(48.2975, 4.0748),
    Coordonnees(48.2969, 4.0740),
    Coordonnees(48.2971, 4.0742),
    Coordonnees(48.2980, 4.0750),
]


def creer_nouvelle_partie() -> PartieManhunt:
    return PartieManhunt(centre_initial=CENTRE_DEFAUT, points_valides_carte=POINTS_VALIDES)


partie = creer_nouvelle_partie()
connexions_actives: Dict[str, WebSocket] = {}

# --------------------------------------------------------------------------
# Protection basique contre le brute-force du PIN admin
# --------------------------------------------------------------------------
MAX_ECHECS_PIN = 8
FENETRE_ECHECS_SEC = 60
_echecs_pin: Dict[str, List[float]] = {}


def verifier_pin(pin: str, ip: str) -> bool:
    pin = (pin or "").strip()
    if not CODE_PIN_ADMIN or not pin:
        return False
    now = time.time()
    recents = [t for t in _echecs_pin.get(ip, []) if now - t < FENETRE_ECHECS_SEC]
    _echecs_pin[ip] = recents
    if len(recents) >= MAX_ECHECS_PIN:
        return False
    ok = secrets.compare_digest(pin.encode("utf-8"), CODE_PIN_ADMIN.encode("utf-8"))
    if not ok:
        recents.append(now)
    return ok


def en_json(o):
    if isinstance(o, Enum):
        return o.value
    if hasattr(o, "__dict__"):
        return o.__dict__
    raise TypeError(f"Non sérialisable : {type(o)}")


# --------------------------------------------------------------------------
# Boucle serveur (1 Hz)
# --------------------------------------------------------------------------
async def boucle_serveur():
    while True:
        try:
            partie.tick()
            for id_joueur, ws in list(connexions_actives.items()):
                if id_joueur not in partie.joueurs:
                    continue
                try:
                    etat = partie.obtenir_etat_interface_joueur(id_joueur)
                    etat["bas_ecran"]["est_admin"] = (id_joueur == partie.organisateur_id)
                    etat["bas_ecran"]["code_partie"] = partie.code_participation
                    notifs, total = partie.recuperer_notifications(id_joueur)
                    etat["notifications"] = notifs
                    await ws.send_text(json.dumps(etat, default=en_json))
                    partie.marquer_notifications_envoyees(id_joueur, total)
                except Exception:
                    logger.exception("Erreur d'envoi à %s", id_joueur)
        except Exception:
            # Sans ça, une seule erreur tue la boucle pour toujours
            logger.exception("Erreur dans la boucle serveur")
        await asyncio.sleep(1)


@asynccontextmanager
async def lifespan(app: FastAPI):
    tache = asyncio.create_task(boucle_serveur())
    yield
    tache.cancel()


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def accueil():
    return HTMLResponse(INDEX_PATH.read_text(encoding="utf-8"))


@app.get("/info-partie")
async def info_partie(request: Request, pin: str = ""):
    ip = request.client.host if request.client else "?"
    if not verifier_pin(pin, ip):
        return JSONResponse({"erreur": "Code PIN admin incorrect"}, status_code=403)
    return {
        "id_partie": partie.id_partie,
        "code_participation": partie.code_participation,
        "joueurs_inscrits": len(partie.joueurs),
    }


# --------------------------------------------------------------------------
# Inscription / reconnexion
# --------------------------------------------------------------------------
async def traiter_rejoindre(websocket: WebSocket, id_joueur: str, data: dict, ip: str):
    nom = str(data.get("nom", "")).strip()[:20]
    if not nom:
        raise ValueError("Pseudo requis.")

    est_admin = verifier_pin(str(data.get("pin_admin", "")), ip)
    code_saisi = str(data.get("code", "")).strip().upper()
    code_a_utiliser = partie.code_participation if est_admin else code_saisi

    if code_a_utiliser != partie.code_participation:
        raise ValueError("Code de partie invalide.")

    # 1. Reconnexion si le joueur existait déjà (même ID ou même pseudo)
    joueur_existant = partie.joueurs.get(id_joueur)
    if not joueur_existant:
        for ancien_id, j in list(partie.joueurs.items()):
            if j.nom.lower() == nom.lower():
                # On ne peut reprendre un pseudo que si son ancien propriétaire n'est plus connecté
                if ancien_id in connexions_actives:
                    raise ValueError("Ce pseudo est déjà utilisé par un joueur connecté.")
                partie.joueurs[id_joueur] = partie.joueurs.pop(ancien_id)
                j.id_joueur = id_joueur
                if partie.organisateur_id == ancien_id:
                    partie.organisateur_id = id_joueur
                joueur_existant = j
                break

    if joueur_existant:
        partie.gerer_reconnexion(id_joueur)
        if est_admin:
            partie.organisateur_id = id_joueur
        msg = (
            f"Reconnexion réussie ! Code joueurs : {partie.code_participation}"
            if est_admin
            else f"Bon retour dans la partie, {joueur_existant.nom} !"
        )
        await websocket.send_text(json.dumps({
            "info": msg,
            "rejoint": True,
            "is_admin": (id_joueur == partie.organisateur_id),
            "code_partie": partie.code_participation,
        }))
        return

    # 2. Nouvelle inscription
    if len(partie.joueurs) == 0 and not est_admin:
        raise PermissionError("Attends que l'administrateur ouvre le salon.")

    msg = partie.rejoindre_salon(
        id_joueur=id_joueur,
        nom=nom,
        code_saisi=code_a_utiliser,
        consentement_gps=True,
    )
    if est_admin:
        partie.organisateur_id = id_joueur
        msg = f"Salon ouvert ! Code à donner aux joueurs : {partie.code_participation}"

    await websocket.send_text(json.dumps({
        "info": msg,
        "rejoint": True,
        "is_admin": est_admin,
        "code_partie": partie.code_participation,
    }))


# --------------------------------------------------------------------------
# WebSocket
# --------------------------------------------------------------------------
@app.websocket("/ws/{id_joueur}")
async def websocket_endpoint(websocket: WebSocket, id_joueur: str):
    global partie
    await websocket.accept()
    connexions_actives[id_joueur] = websocket
    partie.gerer_reconnexion(id_joueur)
    ip = websocket.client.host if websocket.client else "?"

    try:
        while True:
            brut = await websocket.receive_text()
            try:
                data = json.loads(brut)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            action = data.get("action")

            try:
                if action == "rejoindre":
                    try:
                        await traiter_rejoindre(websocket, id_joueur, data, ip)
                    except WebSocketDisconnect:
                        raise
                    except Exception as e:
                        await websocket.send_text(json.dumps({"info": f"Erreur : {e}", "rejoint": False}))

                elif action == "gps":
                    try:
                        lat = float(data["lat"])
                        lon = float(data["lon"])
                        precision = float(data.get("precision", 10.0))
                    except (KeyError, TypeError, ValueError):
                        continue
                    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                        continue
                    partie.recevoir_position_gps(
                        id_joueur=id_joueur,
                        coords=Coordonnees(lat, lon),
                        precision_m=precision,
                    )

                elif action == "lancer":
                    # Plus de constituer_equipes() ici : n'importe qui pouvait le déclencher avant la vérif admin
                    partie.lancer_partie(id_joueur)

                elif action == "pause":
                    partie.basculer_pause(id_joueur)

                elif action == "capture":
                    msg = partie.capturer_plus_proche(id_joueur)
                    await websocket.send_text(json.dumps({"info": msg}))
                    
                elif action == "trahir":
                    msg = partie.trahir(id_joueur)
                    await websocket.send_text(json.dumps({"info": msg}))

                elif action == "confirmer_capture":
                    partie.confirmer_capture_fugitif(
                        str(data.get("id_demande", "")),
                        id_joueur,
                        bool(data.get("accepte")),
                    )

                elif action == "reset":
                    if id_joueur == partie.organisateur_id:
                        partie = creer_nouvelle_partie()
                        for ws in list(connexions_actives.values()):
                            try:
                                await ws.send_text(json.dumps({"reset": True}))
                            except Exception:
                                pass

                elif action == "sos":
                    partie.declencher_sos(id_joueur, str(data.get("message", "Urgence"))[:100])

                elif action == "abandon":
                    partie.abandonner_partie(id_joueur)

            except WebSocketDisconnect:
                raise
            except Exception as e:
                await websocket.send_text(json.dumps({"info": f"Erreur : {e}"}))

    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("Erreur websocket (%s)", id_joueur)
    finally:
        # Si le joueur a rechargé la page, la nouvelle connexion a déjà remplacé celle-ci :
        # on ne doit surtout pas le marquer déconnecté.
        if connexions_actives.get(id_joueur) is websocket:
            connexions_actives.pop(id_joueur, None)
            partie.gerer_deconnexion(id_joueur)
