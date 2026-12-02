import asyncio
import json
from typing import Dict
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from manhunt_server import Coordonnees, PartieManhunt

app = FastAPI()

CENTRE_DEFAUT = Coordonnees(48.2973, 4.0744)
POINTS_VALIDES = [
    Coordonnees(48.2975, 4.0748),
    Coordonnees(48.2969, 4.0740),
    Coordonnees(48.2971, 4.0742),
    Coordonnees(48.2980, 4.0750),
]

partie = PartieManhunt(centre_initial=CENTRE_DEFAUT, points_valides_carte=POINTS_VALIDES)
connexions_actives: Dict[str, WebSocket] = {}
admin_verrouille = False


async def boucle_serveur():
    while True:
        partie.tick()
        for id_joueur, ws in list(connexions_actives.items()):
            if id_joueur in partie.joueurs:
                try:
                    etat = partie.obtenir_etat_interface_joueur(id_joueur)
                    payload = json.dumps(etat, default=lambda o: o.__dict__)
                    await ws.send_text(payload)
                except Exception:
                    pass
        await asyncio.sleep(1)


@app.on_event("startup")
async def demarrage():
    asyncio.create_task(boucle_serveur())


@app.get("/")
async def accueil_joueurs():
    with open("index.html", "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/chef")
async def accueil_admin():
    with open("index.html", "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/info-partie-chef")
async def info_partie_chef():
    return {
        "id_partie": partie.id_partie,
        "code_participation": partie.code_participation,
        "joueurs_inscrits": len(partie.joueurs),
    }


@app.websocket("/ws/{id_joueur}")
async def websocket_endpoint(websocket: WebSocket, id_joueur: str):
    await websocket.accept()
    connexions_actives[id_joueur] = websocket
    partie.gerer_reconnexion(id_joueur)

    try:
        while True:
            data = json.loads(await websocket.receive_text())
            action = data.get("action")

            if action == "rejoindre":
                global admin_verrouille
                try:
                    demande_admin = bool(data.get("is_admin"))
                    est_admin = demande_admin and not admin_verrouille

                    if len(partie.joueurs) == 0 and not est_admin:
                        raise PermissionError("Attends que l'administrateur ouvre le salon.")

                    msg = partie.rejoindre_salon(
                        id_joueur=id_joueur,
                        nom=data["nom"],
                        code_saisi=data["code"],
                        consentement_gps=True,
                    )
                    if est_admin:
                        partie.organisateur_id = id_joueur
                        admin_verrouille = True

                    await websocket.send_text(json.dumps({"info": msg, "is_admin": est_admin}))
                except Exception as e:
                    await websocket.send_text(json.dumps({"info": f"Erreur : {e}"}))

            elif action == "gps":
                partie.recevoir_position_gps(
                    id_joueur=id_joueur,
                    coords=Coordonnees(data["lat"], data["lon"]),
                    precision_m=data.get("precision", 10.0),
                )

            elif action == "lancer":
                try:
                    partie.constituer_equipes()
                    partie.lancer_partie(id_joueur)
                except Exception as e:
                    await websocket.send_text(json.dumps({"info": f"Impossible de lancer : {e}"}))

            elif action == "sos":
                partie.declencher_sos(id_joueur, data.get("message", "Urgence"))

            elif action == "abandon":
                partie.abandonner_partie(id_joueur)

    except WebSocketDisconnect:
        connexions_actives.pop(id_joueur, None)
        partie.gerer_deconnexion(id_joueur)
