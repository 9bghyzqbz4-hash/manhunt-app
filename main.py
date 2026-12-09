"""
MANHUNT — serveur web (FastAPI + WebSocket).

Lancement :   uvicorn main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips="*"
Variable d'environnement conseillée :  CODE_PIN_ADMIN  (6 chiffres ou plus)
"""
import asyncio
import json
import logging
import math
import os
import re
import secrets
import struct
import zlib
import tempfile
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Deque, Dict, List
from urllib.parse import urlparse

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response

try:
    import segno
except ImportError:  # le QR code est un confort : sans la bibliothèque, on affiche seulement le lien et le code
    segno = None

from manhunt_server import ConfigJeu, Coordonnees, PartieManhunt, nettoyer_texte

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("manhunt")

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
CODE_PIN_ADMIN = (os.environ.get("CODE_PIN_ADMIN") or "").strip()
if not CODE_PIN_ADMIN:
    CODE_PIN_ADMIN = "".join(secrets.choice("0123456789") for _ in range(6))
    logger.warning("CODE_PIN_ADMIN non défini : PIN temporaire généré pour ce démarrage = %s", CODE_PIN_ADMIN)
elif len(CODE_PIN_ADMIN) < 6:
    logger.warning("CODE_PIN_ADMIN fait moins de 6 caractères : choisis-en un plus long.")

# Si renseigné (ex. "monjeu.onrender.com"), seules ces origines peuvent ouvrir le WebSocket.
ORIGINES_AUTORISEES = {o.strip().lower() for o in (os.environ.get("MANHUNT_ORIGINES") or "").split(",") if o.strip()}

_dossier = Path(__file__).parent
INDEX_PATH = next((p for p in (_dossier / "index.html", _dossier / "Index.html") if p.exists()), _dossier / "index.html")

CENTRE_DEFAUT = Coordonnees(48.2973, 4.0744)
POINTS_VALIDES = [
    Coordonnees(48.2975, 4.0748), Coordonnees(48.2969, 4.0740),
    Coordonnees(48.2971, 4.0742), Coordonnees(48.2980, 4.0750),
]

# Sauvegarde de la partie sur disque (contient positions et rôles : à ne JAMAIS publier sur GitHub)
SAVE_PATH = Path(os.environ.get("MANHUNT_SAVE_PATH") or (_dossier / "manhunt_save.json"))
INTERVALLE_SAUVEGARDE_SEC = 5

ID_JOUEUR_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
TAILLE_MAX_MESSAGE = 2048
MESSAGES_MAX_PAR_FENETRE = 80
FENETRE_MESSAGES_SEC = 10.0


def _env_float(nom: str, defaut: float) -> float:
    try:
        return float(os.environ[nom])
    except (KeyError, ValueError):
        return defaut


def creer_config() -> ConfigJeu:
    """Les durées peuvent être raccourcies par variables d'environnement (utile pour tester)."""
    cfg = ConfigJeu()
    cfg.duree_avance_sec = _env_float("MANHUNT_AVANCE_SEC", cfg.duree_avance_sec)
    cfg.duree_chasse_sec = _env_float("MANHUNT_CHASSE_SEC", cfg.duree_chasse_sec)
    cfg.intervalle_revelation_sec = _env_float("MANHUNT_REVELATION_SEC", cfg.intervalle_revelation_sec)
    cfg.intervalle_reduction_sec = _env_float("MANHUNT_REDUCTION_SEC", cfg.intervalle_reduction_sec)
    cfg.duree_reduction_sec = _env_float("MANHUNT_DUREE_REDUCTION_SEC", cfg.duree_reduction_sec)
    return cfg


def creer_nouvelle_partie() -> PartieManhunt:
    return PartieManhunt(centre_initial=CENTRE_DEFAUT, points_valides_carte=POINTS_VALIDES, config=creer_config())


class Serveur:
    """Tout l'état mutable du serveur au même endroit (plus de variable globale réaffectée)."""

    def __init__(self):
        self.partie: PartieManhunt = creer_nouvelle_partie()
        self.connexions: Dict[str, WebSocket] = {}


srv = Serveur()


def sauvegarder(partie: PartieManhunt):
    """Écriture atomique (fichier temporaire puis remplacement) pour ne jamais laisser un fichier à moitié écrit."""
    try:
        if not partie.joueurs:
            SAVE_PATH.unlink(missing_ok=True)
            return
        texte = json.dumps(partie.exporter_etat(), separators=(",", ":"))
        fd, tmp = tempfile.mkstemp(dir=str(SAVE_PATH.parent), prefix=".manhunt_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(texte)
            os.chmod(tmp, 0o600)
            os.replace(tmp, SAVE_PATH)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except Exception:
        logger.exception("Échec de la sauvegarde")


def charger_sauvegarde():
    try:
        data = json.loads(SAVE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except Exception:
        logger.exception("Sauvegarde illisible : ignorée")
        return
    try:
        srv.partie = PartieManhunt.importer_etat(data)
        logger.info("Partie restaurée depuis %s (%d joueur(s), phase : %s)", SAVE_PATH.name,
                    len(srv.partie.joueurs), srv.partie.phase.value)
    except Exception:
        logger.exception("Sauvegarde incompatible : ignorée")


# --------------------------------------------------------------------------
# Protection anti-brute-force (PIN admin et code de partie)
# --------------------------------------------------------------------------
class Limiteur:
    def __init__(self, max_par_ip: int, max_global: int, fenetre_sec: float):
        self.max_par_ip, self.max_global, self.fenetre = max_par_ip, max_global, fenetre_sec
        self.par_ip: Dict[str, List[float]] = {}
        self.global_: List[float] = []

    def _purge(self, now: float, ip: str):
        self.par_ip[ip] = [t for t in self.par_ip.get(ip, []) if now - t < self.fenetre]
        self.global_ = [t for t in self.global_ if now - t < self.fenetre]
        if len(self.par_ip) > 5000:  # évite une croissance sans fin
            self.par_ip = {k: v for k, v in self.par_ip.items() if v}

    def bloque(self, ip: str) -> bool:
        now = time.time()
        self._purge(now, ip)
        return len(self.par_ip[ip]) >= self.max_par_ip or len(self.global_) >= self.max_global

    def echec(self, ip: str):
        now = time.time()
        self.par_ip.setdefault(ip, []).append(now)
        self.global_.append(now)


limiteur_pin = Limiteur(max_par_ip=8, max_global=40, fenetre_sec=60)
limiteur_code = Limiteur(max_par_ip=12, max_global=120, fenetre_sec=60)


def verifier_pin(pin: str, ip: str) -> bool:
    pin = (pin or "").strip()
    if not pin or limiteur_pin.bloque(ip):
        return False
    ok = secrets.compare_digest(pin.encode("utf-8"), CODE_PIN_ADMIN.encode("utf-8"))
    if not ok:
        limiteur_pin.echec(ip)
    return ok


# --------------------------------------------------------------------------
# Boucle serveur (1 Hz)
# --------------------------------------------------------------------------
async def _envoyer(id_joueur: str, ws: WebSocket, texte: str, total_notifs: int, partie: PartieManhunt):
    try:
        await asyncio.wait_for(ws.send_text(texte), timeout=4.0)
        partie.marquer_notifications_envoyees(id_joueur, total_notifs)
    except Exception:
        # Client mort ou trop lent : on ferme, le nettoyage se fait dans le endpoint
        try:
            await ws.close()
        except Exception:
            pass


def construire_etat(partie: PartieManhunt, id_joueur: str) -> tuple:
    etat = partie.obtenir_etat_interface_joueur(id_joueur)
    est_admin = id_joueur == partie.organisateur_id
    etat["bas_ecran"]["est_admin"] = est_admin
    etat["bas_ecran"]["code_partie"] = partie.code_participation if est_admin else None
    etat["admin"] = partie.vue_admin(id_joueur) if est_admin else None
    notifs, total = partie.recuperer_notifications(id_joueur)
    etat["notifications"] = notifs
    return json.dumps(etat, separators=(",", ":")), total


async def boucle_serveur():
    n = 0
    while True:
        try:
            partie = srv.partie
            partie.tick()
            n += 1
            if n % INTERVALLE_SAUVEGARDE_SEC == 0:
                sauvegarder(partie)
            envois = []
            for id_joueur, ws in list(srv.connexions.items()):
                if id_joueur not in partie.joueurs:
                    continue
                try:
                    texte, total = construire_etat(partie, id_joueur)
                    envois.append(_envoyer(id_joueur, ws, texte, total, partie))
                except Exception:
                    logger.exception("Erreur de construction d'état pour %s", id_joueur)
            if envois:
                await asyncio.gather(*envois)
        except Exception:
            logger.exception("Erreur dans la boucle serveur")
        await asyncio.sleep(1)


@asynccontextmanager
async def lifespan(app: FastAPI):
    charger_sauvegarde()
    tache = asyncio.create_task(boucle_serveur())
    yield
    tache.cancel()
    sauvegarder(srv.partie)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://unpkg.com; "
    "style-src 'self' 'unsafe-inline' https://unpkg.com; "
    "img-src 'self' data: https://*.tile.openstreetmap.org https://unpkg.com; "
    "connect-src 'self' ws: wss:; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)


@app.get("/")
async def accueil():
    try:
        html = INDEX_PATH.read_text(encoding="utf-8")
    except OSError:
        return HTMLResponse("index.html introuvable à côté de main.py", status_code=500)
    return HTMLResponse(html, headers={
        "Content-Security-Policy": CSP,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
        "Permissions-Policy": "geolocation=(self)",
    })


# --------------------------------------------------------------------------
# Installation sur l'écran d'accueil (icône, manifeste, service worker minimal)
# --------------------------------------------------------------------------
_ICONES: Dict[int, bytes] = {}


def _icone_png(taille: int) -> bytes:
    """Icône dessinée à la volée (viseur sur fond sombre), en PNG, sans bibliothèque d'images."""
    if taille in _ICONES:
        return _ICONES[taille]
    cx = cy = taille / 2.0
    R, ep, rp = taille * 0.30, taille * 0.040, taille * 0.075

    def couv(d: float) -> float:   # couverture anti-crénelée : d <= 0 = dans la forme
        return max(0.0, min(1.0, 0.5 - d))

    lignes = bytearray()
    for y in range(taille):
        lignes.append(0)
        t = y / taille
        fond = (int(14 + 10 * t), int(14 + 10 * t), int(22 + 20 * t))
        for x in range(taille):
            dx, dy = x + 0.5 - cx, y + 0.5 - cy
            r = math.hypot(dx, dy)
            adx, ady = abs(dx), abs(dy)
            blanc = couv(abs(r - R) - ep / 2)
            blanc = max(blanc,
                        couv(max(adx - ep / 2, R * 0.68 - ady, ady - R * 1.28)),
                        couv(max(ady - ep / 2, R * 0.68 - adx, adx - R * 1.28)))
            rouge = couv(r - rp)
            c = [fond[i] + (255 - fond[i]) * blanc for i in range(3)]
            c = [c[0] + (255 - c[0]) * rouge, c[1] + (59 - c[1]) * rouge, c[2] + (48 - c[2]) * rouge]
            lignes.extend(int(v) for v in c)

    def bloc(type_: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + type_ + data + struct.pack(">I", zlib.crc32(type_ + data) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n" + bloc(b"IHDR", struct.pack(">IIBBBBB", taille, taille, 8, 2, 0, 0, 0))
           + bloc(b"IDAT", zlib.compress(bytes(lignes), 9)) + bloc(b"IEND", b""))
    _ICONES[taille] = png
    return png


@app.get("/manifest.webmanifest")
async def manifeste():
    return JSONResponse({
        "name": "Manhunt", "short_name": "Manhunt", "start_url": "/", "scope": "/", "display": "standalone",
        "orientation": "portrait", "background_color": "#000000", "theme_color": "#000000",
        "icons": [{"src": "/icon-180.png", "sizes": "180x180", "type": "image/png"},
                  {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"}],
    }, media_type="application/manifest+json")


@app.get("/icon-{taille}.png")
async def icone(taille: int):
    if taille not in (180, 512):
        return Response(status_code=404)
    return Response(_icone_png(taille), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/sw.js")
async def service_worker():
    # Service worker minimal : il ne met rien en cache (le jeu a besoin du réseau en direct), il rend juste l'app installable.
    return Response("self.addEventListener('install', () => self.skipWaiting());\n"
                    "self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));\n"
                    "self.addEventListener('fetch', () => {});\n",
                    media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/healthz")
async def healthz():
    return JSONResponse({"ok": True})


# --------------------------------------------------------------------------
# Inscription / reconnexion
# --------------------------------------------------------------------------
async def reponse_info(ws: WebSocket, **champs):
    await ws.send_text(json.dumps(champs))


async def traiter_rejoindre(websocket: WebSocket, id_joueur: str, data: dict, ip: str):
    partie = srv.partie
    nom = nettoyer_texte(data.get("nom", ""), 20)
    if not nom:
        raise ValueError("Pseudo requis.")

    est_admin = verifier_pin(str(data.get("pin_admin", ""))[:64], ip)
    code_saisi = str(data.get("code", "")).strip().upper()[:12]

    if not est_admin:
        if limiteur_code.bloque(ip):
            raise ValueError("Trop d'essais, patiente une minute.")
        if code_saisi != partie.code_participation:
            limiteur_code.echec(ip)
            raise ValueError("Code de partie invalide.")

    existant = partie.joueurs.get(id_joueur)

    # L'admin (PIN valide) qui a perdu sa session peut récupérer SON emplacement par pseudo.
    if est_admin and not existant:
        for ancien_id, j in list(partie.joueurs.items()):
            if j.nom.lower() == nom.lower() and ancien_id not in srv.connexions:
                partie.joueurs[id_joueur] = partie.joueurs.pop(ancien_id)
                j.id_joueur = id_joueur
                existant = j
                break

    # Dans le salon (aucun rôle distribué), un joueur déconnecté peut reprendre son pseudo.
    # Jamais l'emplacement de l'organisateur, et jamais en cours de partie.
    if not existant and partie.phase.name == "PREPARATION":
        for ancien_id, j in list(partie.joueurs.items()):
            if j.nom.lower() == nom.lower() and not j.connecte and ancien_id != partie.organisateur_id \
                    and ancien_id not in srv.connexions:
                partie.retirer_joueur_salon(ancien_id)
                break

    if existant:
        partie.gerer_reconnexion(id_joueur)
        if est_admin:
            partie.organisateur_id = id_joueur
        msg = (f"Reconnexion réussie ! Code joueurs : {partie.code_participation}"
               if est_admin else f"Bon retour dans la partie, {existant.nom} !")
    else:
        if len(partie.joueurs) == 0 and not est_admin:
            raise PermissionError("Attends que l'administrateur ouvre le salon.")
        msg = partie.rejoindre_salon(id_joueur=id_joueur, nom=nom, code_saisi=partie.code_participation,
                                     consentement_gps=True)
        if est_admin:
            partie.organisateur_id = id_joueur
            msg = f"Salon ouvert ! Code à donner aux joueurs : {partie.code_participation}"

    est_org = id_joueur == partie.organisateur_id
    await reponse_info(websocket, info=msg, rejoint=True, is_admin=est_org,
                       code_partie=partie.code_participation if est_org else None)


# --------------------------------------------------------------------------
# WebSocket
# --------------------------------------------------------------------------
def origine_ok(ws: WebSocket) -> bool:
    if not ORIGINES_AUTORISEES:
        return True
    origin = ws.headers.get("origin")
    if not origin:
        return True
    return (urlparse(origin).netloc or "").lower() in ORIGINES_AUTORISEES


def lire_gps(data: dict):
    """Valide strictement un message GPS. Renvoie None s'il est invalide."""
    try:
        lat, lon = float(data["lat"]), float(data["lon"])
        precision = float(data.get("precision", 999.0))
        age = float(data.get("age", 0.0))
        fix_id = data.get("fix_id")
        fix_id = float(fix_id) if fix_id is not None else None
    except (KeyError, TypeError, ValueError):
        return None
    for v in (lat, lon, precision, age) + ((fix_id,) if fix_id is not None else ()):
        if not math.isfinite(v):
            return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or precision < 0:
        return None
    return Coordonnees(lat, lon), precision, max(0.0, age), fix_id


@app.websocket("/ws/{id_joueur}")
async def websocket_endpoint(websocket: WebSocket, id_joueur: str):
    if not ID_JOUEUR_RE.match(id_joueur) or not origine_ok(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()

    # Une nouvelle connexion avec le même identifiant remplace l'ancienne (rechargement, réseau changé)
    ancienne = srv.connexions.get(id_joueur)
    srv.connexions[id_joueur] = websocket
    if ancienne is not None:
        try:
            await ancienne.close(code=1000)
        except Exception:
            pass

    srv.partie.gerer_reconnexion(id_joueur)
    ip = websocket.client.host if websocket.client else "?"
    fenetre: Deque[float] = deque()
    session_inconnue_signalee = False

    try:
        while True:
            brut = await websocket.receive_text()

            # Anti-flood : taille et fréquence
            now = time.monotonic()
            fenetre.append(now)
            while fenetre and now - fenetre[0] > FENETRE_MESSAGES_SEC:
                fenetre.popleft()
            if len(fenetre) > MESSAGES_MAX_PAR_FENETRE:
                await websocket.close(code=1008)
                return
            if len(brut) > TAILLE_MAX_MESSAGE:
                continue
            try:
                data = json.loads(brut)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            action = data.get("action")
            partie = srv.partie

            try:
                if action == "rejoindre":
                    try:
                        await traiter_rejoindre(websocket, id_joueur, data, ip)
                    except WebSocketDisconnect:
                        raise
                    except Exception as e:
                        await reponse_info(websocket, info=f"Erreur : {e}", rejoint=False, erreur=True)

                elif id_joueur not in partie.joueurs:
                    # Toute autre action exige d'être inscrit (ex. serveur redémarré, partie réinitialisée).
                    # On ne le signale qu'une fois par connexion pour ne pas inonder le client.
                    if not session_inconnue_signalee:
                        session_inconnue_signalee = True
                        await reponse_info(websocket, info="Session inconnue : rejoins la partie.", rejoint=False)

                elif action == "gps":
                    lu = lire_gps(data)
                    if lu is not None:
                        coords, precision, age, fix_id = lu
                        partie.recevoir_position_gps(id_joueur, coords, precision, age, fix_id)

                elif action == "pause":
                    partie.basculer_pause(id_joueur)

                elif action == "trahir":
                    await reponse_info(websocket, info=partie.trahir(id_joueur))

                elif action == "reset":
                    if id_joueur == partie.organisateur_id:
                        srv.partie = creer_nouvelle_partie()
                        sauvegarder(srv.partie)  # supprime l'ancienne sauvegarde
                        logger.info("Partie réinitialisée par l'organisateur")
                        for ws in list(srv.connexions.values()):
                            try:
                                await ws.send_text(json.dumps({"reset": True}))
                            except Exception:
                                pass
                    else:
                        await reponse_info(websocket, info="Erreur : réservé à l'organisateur.", erreur=True)

                elif action == "capturer":
                    await reponse_info(websocket, info=partie.capturer(id_joueur))

                elif action == "terminer":
                    await reponse_info(websocket, info=partie.terminer_par_organisateur(id_joueur))

                elif action == "retour_salon":
                    await reponse_info(websocket, info=partie.retour_salon(id_joueur))

                elif action == "retour_attente":
                    await reponse_info(websocket, info=partie.demander_retour_salon(id_joueur))

                elif action == "pret":
                    partie.basculer_pret(id_joueur)

                elif action == "qr":
                    # Lien d'invitation + QR code : réservé à l'organisateur (le code de partie ne doit pas être public)
                    if id_joueur != partie.organisateur_id:
                        raise PermissionError("Réservé à l'organisateur.")
                    base = urlparse(str(data.get("base", ""))[:200])
                    if base.scheme not in ("http", "https") or not base.netloc:
                        raise ValueError("Adresse invalide.")
                    lien = f"{base.scheme}://{base.netloc}/?code={partie.code_participation}"
                    uri = None
                    if segno is not None:
                        try:   # PNG en base64 : le format le plus compatible avec tous les navigateurs
                            uri = segno.make(lien, error="m").png_data_uri(scale=8, border=2, dark="#000000", light="#ffffff")
                        except Exception:
                            logger.exception("Génération du QR code impossible")
                    await websocket.send_text(json.dumps({"qr": uri, "lien": lien, "code": partie.code_participation}))

                elif action in ("duo_inviter", "duo_repondre", "duo_annuler", "duo_quitter", "duo_completer", "duo_defaire"):
                    pid = str(data.get("pid", ""))[:16]
                    if action == "duo_inviter":
                        msg = partie.inviter_duo(id_joueur, pid)
                    elif action == "duo_repondre":
                        msg = partie.repondre_duo(id_joueur, pid, bool(data.get("accepte")))
                    elif action == "duo_annuler":
                        msg = partie.annuler_invitation_duo(id_joueur)
                    elif action == "duo_quitter":
                        msg = partie.quitter_duo(id_joueur)
                    elif action == "duo_completer":
                        msg = partie.completer_duos(id_joueur)
                    else:
                        msg = partie.admin_defaire_duo(id_joueur, pid)
                    await reponse_info(websocket, info=msg)

                elif action == "trajets":
                    await websocket.send_text(json.dumps({"historique": partie.trajets_fin(id_joueur)}))

                elif action == "schema":
                    # Description des réglages (limites, aides...) : demandée une fois par la fenêtre Réglages
                    await websocket.send_text(json.dumps({"schema": partie.schema_reglages(id_joueur)}))

                elif action in ("equipe", "tirage", "exclure", "eliminer", "reintegrer", "reglages", "historique"):
                    # Commandes d'organisateur : chaque méthode du moteur re-vérifie les droits côté serveur.
                    pid = str(data.get("pid", ""))[:16]
                    if action == "equipe":
                        msg = partie.definir_equipe(id_joueur, pid, bool(data.get("chasseur")))
                    elif action == "tirage":
                        msg = partie.tirage_au_sort(id_joueur)
                    elif action == "eliminer":
                        msg = partie.admin_eliminer(id_joueur, pid)
                    elif action == "reintegrer":
                        msg = partie.admin_reintegrer(id_joueur, pid)
                    elif action == "reglages":
                        msg = partie.appliquer_reglages(id_joueur, data.get("valeurs") or {})
                    elif action == "exclure":
                        msg, retire = partie.admin_exclure(id_joueur, pid)
                        ws_retire = srv.connexions.get(retire) if retire else None
                        if ws_retire is not None:
                            try:
                                await reponse_info(ws_retire, info="Tu as été exclu du salon par l'organisateur.",
                                                   rejoint=False, erreur=True)
                            except Exception:
                                pass
                    else:  # historique
                        await websocket.send_text(json.dumps({"historique": partie.historique_pour_admin(id_joueur)}))
                        msg = None
                    if msg:
                        await reponse_info(websocket, info=msg)

                elif action == "abandon":
                    partie.abandonner_partie(id_joueur)

                # "ping" et actions inconnues : ignorées volontairement

            except WebSocketDisconnect:
                raise
            except Exception as e:
                await reponse_info(websocket, info=f"Erreur : {e}", erreur=True)

    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("Erreur websocket (%s)", id_joueur[:6])
    finally:
        # Si le joueur a rechargé la page, la nouvelle connexion a déjà remplacé celle-ci :
        # on ne doit surtout pas le marquer déconnecté.
        if srv.connexions.get(id_joueur) is websocket:
            srv.connexions.pop(id_joueur, None)
            srv.partie.gerer_deconnexion(id_joueur)
            