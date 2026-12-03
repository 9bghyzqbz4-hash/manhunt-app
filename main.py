import asyncio
import json
import math
import os
from typing import Dict
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from manhunt_server import Coordonnees, PartieManhunt

app = FastAPI()

CODE_PIN_ADMIN = os.environ.get("CODE_PIN_ADMIN")

CENTRE_DEFAUT = Coordonnees(48.2973, 4.0744)
POINTS_VALIDES = [
    Coordonnees(48.2975, 4.0748),
    Coordonnees(48.2969, 4.0740),
    Coordonnees(48.2971, 4.0742),
    Coordonnees(48.2980, 4.0750),
]


def en_json(obj):
    return obj.__dict__


def creer_nouvelle_partie() -> PartieManhunt:
    return PartieManhunt(centre_initial=CENTRE_DEFAUT, points_valides_carte=POINTS_VALIDES)


partie = creer_nouvelle_partie()
connexions_actives: Dict[str, WebSocket] = {}


async def boucle_serveur():
    while True:
        partie.tick()
        for id_joueur, ws in list(connexions_actives.items()):
            if id_joueur in partie.joueurs:
                try:
                    etat = partie.obtenir_etat_interface_joueur(id_joueur)
                    notifs, prochain_index = partie.recuperer_notifications(id_joueur)
                    etat["notifications"] = notifs
                    await ws.send_text(json.dumps(etat, default=en_json))
                    partie.marquer_notifications_envoyees(id_joueur, prochain_index)
                except Exception:
                    pass
        await asyncio.sleep(1)


@app.on_event("startup")
async def demarrage():
    asyncio.create_task(boucle_serveur())


@app.get("/")
async def accueil():
    with open("index.html", "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/info-partie")
async def info_partie(pin: str = ""):
    if not CODE_PIN_ADMIN or pin.strip() != CODE_PIN_ADMIN.strip():
        return {"erreur": "Code PIN admin incorrect"}
    return {
        "id_partie": partie.id_partie,
        "code_participation": partie.code_participation,
        "joueurs_inscrits": len(partie.joueurs),
    }


@app.websocket("/ws/{id_joueur}")
async def websocket_endpoint(websocket: WebSocket, id_joueur: str):
    global partie
    await websocket.accept()
    connexions_actives[id_joueur] = websocket
    partie.gerer_reconnexion(id_joueur)

    try:
        while True:
            data = json.loads(await websocket.receive_text())
            action = data.get("action")

            if action == "rejoindre":
                try:
                    nom = str(data.get("nom", "")).strip()
                    pin_saisi = str(data.get("pin_admin", "")).strip()
                    est_admin = bool(CODE_PIN_ADMIN) and (pin_saisi == CODE_PIN_ADMIN.strip())
                    code_saisi = str(data.get("code", "")).strip().upper()
                    code_a_utiliser = partie.code_participation if est_admin else code_saisi

                    if code_a_utiliser != partie.code_participation:
                        raise ValueError("Code de partie invalide.")

                    joueur_existant = partie.joueurs.get(id_joueur)
                    if not joueur_existant:
                        for ancien_id, j in list(partie.joueurs.items()):
                            if j.nom.lower() == nom.lower():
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
                            else f"Bon retour dans la partie, {nom} !"
                        )
                        await websocket.send_text(json.dumps({
                            "info": msg,
                            "is_admin": (id_joueur == partie.organisateur_id),
                            "code_partie": partie.code_participation,
                        }))
                        continue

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
                        "is_admin": est_admin,
                        "code_partie": partie.code_participation,
                    }))
                except Exception as e:
                    await websocket.send_text(json.dumps({"info": f"Erreur : {e}"}))

            elif action == "gps":
                try:
                    lat = float(data.get("lat"))
                    lon = float(data.get("lon"))
                    precision = float(data.get("precision", 999.0))
                except (TypeError, ValueError):
                    continue

                if not all(math.isfinite(v) for v in (lat, lon, precision)):
                    continue
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    continue
                if not (0 < precision <= partie.config.seuil_precision_gps_max_m):
                    continue

                partie.recevoir_position_gps(
                    id_joueur=id_joueur,
                    coords=Coordonnees(lat, lon),
                    precision_m=precision,
                )

            elif action == "pret":
                partie.basculer_pret(id_joueur)

            elif action == "changer_equipe":
                partie.changer_equipe_joueur(id_joueur, data.get("id_cible", ""))

            elif action == "melanger":
                partie.melanger_equipes(id_joueur)

            elif action == "lancer":
                try:
                    partie.lancer_partie(id_joueur)
                except Exception as e:
                    await websocket.send_text(json.dumps({"info": f"Impossible de lancer : {e}"}))

            elif action == "demander_capture":
                try:
                    partie.demander_capture(id_joueur, data.get("id_fugitif", ""))
                except Exception as e:
                    await websocket.send_text(json.dumps({"info": f"Capture impossible : {e}"}))

            elif action == "confirmer_capture":
                partie.confirmer_capture(id_joueur, automatique=False)

            elif action == "reset":
                if id_joueur == partie.organisateur_id:
                    partie = creer_nouvelle_partie()
                    for ws in list(connexions_actives.values()):
                        try:
                            await ws.send_text(json.dumps({"reset": True}))
                        except Exception:
                            pass

            elif action == "sos":
                partie.declencher_sos(id_joueur, data.get("message", "Urgence"))

            elif action == "abandon":
                partie.abandonner_partie(id_joueur)

    except WebSocketDisconnect:
        connexions_actives.pop(id_joueur, None)
        partie.gerer_deconnexion(id_joueur)
