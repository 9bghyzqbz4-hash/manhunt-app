"""
MANHUNT — moteur de jeu (serveur autoritaire).

Toutes les règles vivent ici. Le client n'est qu'un écran : il envoie des intentions
(« je suis ici », « je capture »…) et reçoit uniquement ce que son rôle a le droit de voir.
"""
import logging
import math
import random
import string
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger("manhunt.moteur")

# ==============================================================================
# PARAMÈTRES (répartition 40 % chasseurs / 60 % fugitifs)
# ==============================================================================
MIN_JOUEURS = 2
PROPORTION_CHASSEURS = 0.4


@dataclass
class ConfigJeu:
    """Tous les réglages au même endroit pour ajuster facilement sur le terrain."""

    # --- Déroulement de la partie (valeurs d'origine conservées) ---
    duree_avance_sec: float = 5 * 60            # avance des fugitifs
    duree_chasse_sec: float = 60 * 60           # chasse officielle
    intervalle_revelation_sec: float = 5 * 60   # révélation GPS toutes les 5 min
    intervalle_reduction_sec: float = 15 * 60   # réductions de zone à 15, 30, 45 min
    nb_reductions: int = 3
    diametre_initial_m: float = 800.0
    diametre_minimal_m: float = 100.0
    delai_retour_zone_sec: float = 60.0         # temps pour revenir en zone
    max_joueurs: int = 40

    # --- Capture ---
    distance_max_capture_m: float = 30.0
    capture_marge_gps_max_m: float = 25.0       # la marge d'imprécision GPS est plafonnée
    capture_age_position_max_sec: float = 30.0  # positions plus vieilles = capture refusée
    cooldown_capture_sec: float = 20.0          # anti-spam d'une demande de capture
    exiger_confirmation_fugitif: bool = True
    expiration_demande_capture_sec: float = 30.0

    # --- Révélations ---
    rayon_incertitude_revelation_m: float = 150.0
    max_revelations_par_fugitif: int = 3        # on n'envoie pas tout l'historique

    # --- Zone / GPS ---
    marge_tolerance_zone_m: float = 10.0
    mesures_confirmatives_sortie: int = 3       # mesures GPS DISTINCTES hors zone
    duree_min_sortie_sec: float = 6.0           # ... étalées sur au moins X secondes
    marge_precision_zone_max_m: float = 30.0    # on déduit l'imprécision GPS (plafonnée)
    seuil_precision_gps_max_m: float = 50.0     # au-delà, la mesure est ignorée
    fraicheur_gps_max_sec: float = 45.0         # au-delà, la position est « ancienne »
    timeout_gps_inactif_sec: float = 20.0
    vitesse_max_plausible_ms: float = 15.0      # ~54 km/h : au-delà, saut GPS suspect
    gel_max_compte_a_rebours_sec: float = 120.0  # GPS perdu : le décompte hors-zone est gelé (borné)

    mode_selection_centre: str = "aleatoire_valide"
    delai_max_deconnexion_sec: Optional[float] = 300.0
    maintenir_diametre_final_100m: bool = True
    droit_pause: str = "organisateur_uniquement"

    # --- Corrompus ---
    # "corrompu" : le fugitif capturé devient un traître secret ; "elimine" : ancien comportement
    mode_capture: str = "corrompu"
    portee_trahison_m: float = 200.0
    rayon_revelation_trahison_m: float = 50.0
    cooldown_trahison_sec: float = 300.0

    cooldown_sos_sec: float = 30.0


# ==============================================================================
# MODÈLES
# ==============================================================================
class Role(Enum):
    CHASSEUR = "chasseur"
    FUGITIF = "fugitif"


class StatutJoueur(Enum):
    EN_ATTENTE = "en_attente"
    EN_JEU = "en_jeu"
    AVERTI = "averti"
    CAPTURE = "capture"
    ELIMINE = "elimine"
    DECONNECTE = "deconnecte"
    ABANDONNE = "abandonne"


class PhaseJeu(Enum):
    PREPARATION = "Salon d'attente"
    AVANCE_FUGITIFS = "Avance des fugitifs"
    CHASSE = "Chasse"
    EN_PAUSE = "Pause"
    FIN = "Fin de partie"


@dataclass(frozen=True)
class Coordonnees:
    lat: float
    lon: float

    def distance_metres(self, autre: "Coordonnees") -> float:
        """Distance géodésique en mètres (Haversine)."""
        R = 6371000.0
        phi1, phi2 = math.radians(self.lat), math.radians(autre.lat)
        dphi = math.radians(autre.lat - self.lat)
        dlambda = math.radians(autre.lon - self.lon)
        a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
        return 2 * R * math.atan2(math.sqrt(a), math.sqrt(1 - a))

    def decaler_aleatoirement(self, rayon_max_m: float) -> "Coordonnees":
        """Floute la position réelle dans un disque d'incertitude."""
        distance = random.uniform(0.0, rayon_max_m * 0.75)
        angle = random.uniform(0.0, 2.0 * math.pi)
        d_lat = (distance * math.cos(angle)) / 111320.0
        cos_lat = max(0.01, math.cos(math.radians(self.lat)))
        d_lon = (distance * math.sin(angle)) / (111320.0 * cos_lat)
        return Coordonnees(self.lat + d_lat, self.lon + d_lon)


@dataclass
class Notification:
    id_notif: str
    destinataire_id: str
    message: str
    timestamp_serveur: float
    critique: bool = False


@dataclass
class RevelationGPS:
    id_revelation: str
    id_fugitif: str
    nom_fugitif: str
    centre_approximatif: Coordonnees
    rayon_incertitude_m: float
    heure_revelation: float
    age_position_s: float
    gps_disponible: bool
    origine: str = "periodique"
    est_ancienne: bool = False


@dataclass
class DemandeCapture:
    id_demande: str
    id_chasseur: str
    id_fugitif: str
    timestamp_creation: float
    validee_chasseur: bool = True
    validee_fugitif: bool = False
    refusee: bool = False


@dataclass
class Joueur:
    id_joueur: str
    nom: str
    consentement_gps: bool = False
    role: Optional[Role] = None
    statut: StatutJoueur = StatutJoueur.EN_ATTENTE
    statut_avant_deconnexion: Optional[StatutJoueur] = None

    position_reelle: Optional[Coordonnees] = None
    position_ts: float = 0.0               # heure serveur estimée du fix retenu
    precision_gps_m: float = 999.0         # précision du fix retenu
    precision_recue_m: float = 999.0       # dernière précision reçue (même si rejetée)
    derniere_maj_gps: float = 0.0          # dernier message GPS reçu (battement de cœur)
    signature_dernier_fix: Optional[tuple] = None
    gps_actif: bool = False
    connecte: bool = True
    deconnecte_depuis_ts: Optional[float] = None

    mesures_hors_zone_consecutives: int = 0
    debut_sortie_ts: Optional[float] = None
    debut_avertissement_ts: Optional[float] = None
    gel_cumule_sec: float = 0.0
    avertissement_proximite_envoye: bool = False

    sauts_suspects: int = 0
    candidat_saut: Optional[Coordonnees] = None
    candidat_compteur: int = 0

    notifications: List[Notification] = field(default_factory=list)
    notifs_emises: int = 0
    notifs_envoyees: int = 0

    corrompu: bool = False
    derniere_trahison_ts: float = 0.0
    derniere_demande_capture_ts: float = 0.0
    derniere_sos_ts: float = 0.0

    @property
    def est_actif(self) -> bool:
        return self.statut in (StatutJoueur.EN_JEU, StatutJoueur.AVERTI, StatutJoueur.DECONNECTE)


@dataclass
class ZoneDeJeu:
    centre: Coordonnees
    diametre: float = 800.0
    couleur: str = "VERT"
    prochain_centre: Optional[Coordonnees] = None
    prochain_diametre: Optional[float] = None


def nettoyer_texte(s: object, max_len: int) -> str:
    """Supprime les caractères de contrôle, compresse les espaces, tronque."""
    brut = "".join(c if c.isprintable() else " " for c in str(s))
    return " ".join(brut.split())[:max_len]


def _mmss(sec: float) -> str:
    sec = max(0, int(sec))
    return f"{sec // 60}:{sec % 60:02d}"


# ==============================================================================
# MOTEUR
# ==============================================================================
class PartieManhunt:
    def __init__(
        self,
        centre_initial: Coordonnees,
        points_valides_carte: List[Coordonnees],
        config: Optional[ConfigJeu] = None,
        callback_log: Optional[Callable[[str], None]] = None,
        horloge: Optional[Callable[[], float]] = None,
    ):
        self.id_partie: str = str(uuid.uuid4())
        self.code_participation: str = self._generer_code()
        self.config: ConfigJeu = config or ConfigJeu()
        self._log = callback_log or logger.info
        self._horloge = horloge or time.time

        self.joueurs: Dict[str, Joueur] = {}
        self.organisateur_id: Optional[str] = None

        self.phase: PhaseJeu = PhaseJeu.PREPARATION
        self.phase_avant_pause: Optional[PhaseJeu] = None
        self.zone = ZoneDeJeu(centre=centre_initial, diametre=self.config.diametre_initial_m)
        self.points_valides_carte: List[Coordonnees] = points_valides_carte

        self.historique_revelations: List[RevelationGPS] = []
        self.demandes_capture: Dict[str, DemandeCapture] = {}
        self.alertes_securite: Deque[dict] = deque(maxlen=100)

        self.debut_avance_ts: Optional[float] = None
        self.debut_chasse_ts: Optional[float] = None
        self.temps_pause_cumule: float = 0.0
        self.debut_pause_ts: Optional[float] = None
        self._dernier_tick_ts: Optional[float] = None

        self.revelations_effectuees: int = 0
        self.paliers_zone_appliques: int = 0
        self.flags_notifications: Dict[str, bool] = {}

        self.gagnant: Optional[str] = None
        self.motif_fin: Optional[str] = None

    # ------------------------------------------------------------------ utilitaires
    def _now(self) -> float:
        return self._horloge()

    @staticmethod
    def _generer_code(longueur: int = 6) -> str:
        return "".join(random.choices(string.ascii_uppercase + string.digits, k=longueur))

    def _temps_ecoule(self, debut_ts: Optional[float], now: float) -> float:
        """Temps écoulé depuis debut_ts, pauses (y compris la pause en cours) déduites."""
        if debut_ts is None:
            return 0.0
        ecoule = (now - debut_ts) - self.temps_pause_cumule
        if self.phase == PhaseJeu.EN_PAUSE and self.debut_pause_ts:
            ecoule -= (now - self.debut_pause_ts)
        return max(0.0, ecoule)

    def _age_position(self, j: Joueur, now: float) -> float:
        if j.position_reelle is None:
            return float("inf")
        return max(0.0, now - j.position_ts)

    def _position_fraiche(self, j: Joueur, now: float, max_age: float) -> bool:
        return j.position_reelle is not None and self._age_position(j, now) <= max_age

    def _gps_exploitable(self, j: Joueur, now: float) -> bool:
        return j.gps_actif and self._position_fraiche(j, now, self.config.fraicheur_gps_max_sec)

    def etat_gps(self, j: Joueur, now: float) -> str:
        """ok | faible | ancien | perdu | attente"""
        if not j.connecte or not j.gps_actif:
            return "perdu"
        if j.position_reelle is None:
            return "attente"
        if self._age_position(j, now) > self.config.fraicheur_gps_max_sec:
            return "ancien"
        if j.precision_gps_m > self.config.marge_precision_zone_max_m:
            return "faible"
        return "ok"

    # ------------------------------------------------------------------ notifications
    def _notifier_joueur(self, joueur: Joueur, message: str, critique: bool = False):
        joueur.notifications.append(Notification(
            id_notif=str(uuid.uuid4()),
            destinataire_id=joueur.id_joueur,
            message=message,
            timestamp_serveur=self._now(),
            critique=critique,
        ))
        joueur.notifs_emises += 1
        if len(joueur.notifications) > 50:
            del joueur.notifications[:-50]
        self._log(f"[{'ALERTE' if critique else 'INFO'} -> {joueur.nom}] {message}")

    def _notifier_equipe(self, role: Role, message: str, critique: bool = False):
        """Camp chasseur = chasseurs + corrompus. Camp fugitif = fugitifs non corrompus."""
        for joueur in self.joueurs.values():
            if role == Role.CHASSEUR:
                cible = joueur.role == Role.CHASSEUR or joueur.corrompu
            else:
                cible = joueur.role == Role.FUGITIF and not joueur.corrompu
            if cible:
                self._notifier_joueur(joueur, message, critique)

    def _notifier_tous(self, message: str, critique: bool = False):
        for joueur in self.joueurs.values():
            self._notifier_joueur(joueur, message, critique)

    def recuperer_notifications(self, id_joueur: str) -> Tuple[List[dict], int]:
        """Notifications pas encore envoyées au client (5 dernières max)."""
        j = self.joueurs.get(id_joueur)
        if not j:
            return [], 0
        non_envoyees = j.notifs_emises - j.notifs_envoyees
        nouvelles = j.notifications[-non_envoyees:] if non_envoyees > 0 else []
        return [{"message": n.message, "critique": n.critique} for n in nouvelles[-5:]], j.notifs_emises

    def marquer_notifications_envoyees(self, id_joueur: str, total: int):
        j = self.joueurs.get(id_joueur)
        if j:
            j.notifs_envoyees = max(j.notifs_envoyees, total)

    # ------------------------------------------------------------------ salon & réseau
    def rejoindre_salon(self, id_joueur: str, nom: str, code_saisi: str, consentement_gps: bool) -> str:
        if not consentement_gps:
            raise PermissionError("Le partage de position GPS est requis pour rejoindre la partie.")
        if code_saisi != self.code_participation:
            raise ValueError("Code de participation invalide.")
        if self.phase != PhaseJeu.PREPARATION:
            raise RuntimeError("La partie a déjà commencé.")
        if id_joueur in self.joueurs:
            raise ValueError("Ce joueur est déjà inscrit dans le salon.")
        nom = nettoyer_texte(nom, 20)
        if not nom:
            raise ValueError("Pseudo requis.")
        if len(self.joueurs) >= self.config.max_joueurs:
            raise RuntimeError("Le salon est complet.")
        if any(j.nom.lower() == nom.lower() for j in self.joueurs.values()):
            raise ValueError("Ce pseudo est déjà pris.")

        self.joueurs[id_joueur] = Joueur(id_joueur=id_joueur, nom=nom, consentement_gps=True)
        if self.organisateur_id is None:
            self.organisateur_id = id_joueur
        return f"{nom} a rejoint le salon ({len(self.joueurs)} joueur(s) inscrit(s))."

    def retirer_joueur_salon(self, id_joueur: str):
        """Uniquement en salon d'attente."""
        if self.phase == PhaseJeu.PREPARATION:
            self.joueurs.pop(id_joueur, None)

    def constituer_equipes(self, ids_chasseurs: Optional[List[str]] = None):
        if self.phase != PhaseJeu.PREPARATION:
            raise RuntimeError("Impossible de modifier les équipes une fois la partie lancée.")
        nb_total = len(self.joueurs)
        if nb_total < MIN_JOUEURS:
            raise ValueError(f"Il faut au moins {MIN_JOUEURS} joueurs pour lancer la partie.")

        nb_chasseurs_attendu = max(1, round(nb_total * PROPORTION_CHASSEURS))
        if ids_chasseurs is None:
            ids_uniques = set(random.sample(list(self.joueurs.keys()), nb_chasseurs_attendu))
        else:
            ids_uniques = set(ids_chasseurs)
            if len(ids_uniques) != nb_chasseurs_attendu or not ids_uniques.issubset(self.joueurs.keys()):
                raise ValueError(f"Il faut sélectionner exactement {nb_chasseurs_attendu} chasseur(s).")

        for j_id, joueur in self.joueurs.items():
            joueur.role = Role.CHASSEUR if j_id in ids_uniques else Role.FUGITIF

    def gerer_deconnexion(self, id_joueur: str):
        joueur = self.joueurs.get(id_joueur)
        if not joueur:
            return
        if joueur.est_actif and joueur.connecte and joueur.statut != StatutJoueur.DECONNECTE:
            joueur.connecte = False
            joueur.deconnecte_depuis_ts = self._now()
            joueur.statut_avant_deconnexion = joueur.statut
            joueur.statut = StatutJoueur.DECONNECTE
        elif joueur.statut == StatutJoueur.EN_ATTENTE:
            joueur.connecte = False
            joueur.gps_actif = False

    def gerer_reconnexion(self, id_joueur: str):
        joueur = self.joueurs.get(id_joueur)
        if not joueur:
            return
        if joueur.statut == StatutJoueur.DECONNECTE:
            now = self._now()
            # Le décompte « hors zone » ne tourne pas pendant la déconnexion
            if joueur.deconnecte_depuis_ts and joueur.debut_avertissement_ts:
                joueur.debut_avertissement_ts += max(0.0, now - joueur.deconnecte_depuis_ts)
            joueur.connecte = True
            joueur.deconnecte_depuis_ts = None
            joueur.statut = joueur.statut_avant_deconnexion or StatutJoueur.EN_JEU
            joueur.statut_avant_deconnexion = None
        elif joueur.statut == StatutJoueur.EN_ATTENTE:
            joueur.connecte = True

    def abandonner_partie(self, id_joueur: str):
        joueur = self.joueurs.get(id_joueur)
        if joueur and joueur.est_actif and self.phase in (
            PhaseJeu.AVANCE_FUGITIFS, PhaseJeu.CHASSE, PhaseJeu.EN_PAUSE
        ):
            joueur.statut = StatutJoueur.ABANDONNE
            self._notifier_tous(f"{joueur.nom} a abandonné la partie.")
            self._verifier_conditions_victoire()

    # ------------------------------------------------------------------ sécurité / pause
    def declencher_sos(self, id_joueur: str, message: str = "Aide demandée"):
        joueur = self.joueurs.get(id_joueur)
        if not joueur:
            return
        now = self._now()
        if now - joueur.derniere_sos_ts < self.config.cooldown_sos_sec:
            raise RuntimeError("SOS déjà envoyé à l'instant.")
        joueur.derniere_sos_ts = now
        message = nettoyer_texte(message, 100) or "Urgence"
        self.alertes_securite.append({
            "id_alerte": str(uuid.uuid4()), "id_joueur": joueur.id_joueur, "nom": joueur.nom,
            "position": joueur.position_reelle, "timestamp": now, "message": message,
        })
        pos = ""
        if joueur.position_reelle:
            pos = f" (position : {joueur.position_reelle.lat:.5f}, {joueur.position_reelle.lon:.5f})"
        # Volontairement visible de tous : c'est une alerte de sécurité réelle.
        self._notifier_tous(f"SOS déclenché par {joueur.nom} : {message}{pos}", critique=True)

    def basculer_pause(self, id_demandeur: str):
        if self.config.droit_pause == "organisateur_uniquement" and id_demandeur != self.organisateur_id:
            raise PermissionError("Seul l'organisateur peut mettre la partie en pause.")
        if id_demandeur not in self.joueurs:
            raise PermissionError("Joueur non autorisé.")

        now = self._now()
        if self.phase in (PhaseJeu.AVANCE_FUGITIFS, PhaseJeu.CHASSE):
            self.phase_avant_pause = self.phase
            self.phase = PhaseJeu.EN_PAUSE
            self.debut_pause_ts = now
            self._notifier_tous("Partie mise en pause.", critique=True)
        elif self.phase == PhaseJeu.EN_PAUSE and self.debut_pause_ts:
            duree = now - self.debut_pause_ts
            self.temps_pause_cumule += duree
            self.debut_pause_ts = None
            self.phase = self.phase_avant_pause or PhaseJeu.CHASSE
            for j in self.joueurs.values():
                if j.debut_avertissement_ts:
                    j.debut_avertissement_ts += duree
                if j.deconnecte_depuis_ts:
                    j.deconnecte_depuis_ts += duree
            self._notifier_tous("Reprise de la partie !", critique=True)

    def arret_urgence(self, id_demandeur: str, motif: str = "Interruption d'urgence"):
        if id_demandeur != self.organisateur_id:
            raise PermissionError("Seul l'organisateur peut déclencher l'arrêt d'urgence.")
        self._terminer_partie(vainqueur="Aucun (Arrêt d'urgence)", motif=motif)

    # ------------------------------------------------------------------ lancement & GPS
    def lancer_partie(self, id_demandeur: str):
        if id_demandeur != self.organisateur_id:
            raise PermissionError("Seul l'organisateur peut lancer la partie.")
        if self.phase != PhaseJeu.PREPARATION:
            raise RuntimeError("La partie est déjà lancée.")

        # Joueurs qui seront retirés (déconnectés), mais on ne touche à rien avant d'avoir validé
        a_retirer = [jid for jid, j in self.joueurs.items() if not j.connecte and jid != self.organisateur_id]
        presents = {jid: j for jid, j in self.joueurs.items() if jid not in a_retirer}

        if len(presents) < MIN_JOUEURS:
            raise RuntimeError(f"Il faut au moins {MIN_JOUEURS} joueurs connectés pour lancer la partie.")

        now = self._now()
        sans_gps = [j.nom for j in presents.values()
                    if not (j.gps_actif and j.position_reelle and self._position_fraiche(j, now, 30.0))]
        if sans_gps:
            raise RuntimeError("GPS pas prêt pour : " + ", ".join(sans_gps))

        positions = [j.position_reelle for j in presents.values()]
        centre_joueurs = Coordonnees(
            lat=sum(p.lat for p in positions) / len(positions),
            lon=sum(p.lon for p in positions) / len(positions),
        )
        rayon_depart = self.zone.diametre / 2.0 - 25.0
        trop_loin = [
            f"{j.nom} ({int(centre_joueurs.distance_metres(j.position_reelle))} m)"
            for j in presents.values()
            if centre_joueurs.distance_metres(j.position_reelle) > rayon_depart
        ]
        if trop_loin:
            raise RuntimeError(
                "Joueurs trop éloignés du point de départ (la zone fait "
                f"{int(self.zone.diametre)} m) : " + ", ".join(trop_loin)
            )

        for jid in a_retirer:
            del self.joueurs[jid]
        self.constituer_equipes()

        self.zone.centre = centre_joueurs
        self.points_valides_carte = [centre_joueurs.decaler_aleatoirement(250.0) for _ in range(12)]

        for j in self.joueurs.values():
            j.statut = StatutJoueur.EN_JEU

        self.phase = PhaseJeu.AVANCE_FUGITIFS
        self.debut_avance_ts = now
        self._dernier_tick_ts = now
        self._preparer_prochaine_zone()
        minutes = int(self.config.duree_avance_sec // 60)
        self._notifier_equipe(Role.FUGITIF, f"Départ ! Vous avez {minutes} minutes d'avance.")
        self._notifier_equipe(Role.CHASSEUR, f"Les fugitifs ont {minutes} minutes d'avance. Attendez le signal.")

    def recevoir_position_gps(
        self,
        id_joueur: str,
        coords: Coordonnees,
        precision_m: float,
        age_s: float = 0.0,
        fix_id: Optional[float] = None,
    ):
        """
        Chaque message GPS est un « battement de cœur ». Seuls les fix NOUVEAUX, précis et plausibles
        mettent à jour la position réelle. Aucune pénalité automatique ici.
        """
        joueur = self.joueurs.get(id_joueur)
        if not joueur or not joueur.consentement_gps or self.phase == PhaseJeu.FIN:
            return
        cfg = self.config
        now = self._now()

        # Valeurs absurdes (NaN, infini, négatif, hors du globe) : on rejette sans rien toucher
        if not all(math.isfinite(v) for v in (coords.lat, coords.lon, precision_m, age_s)):
            return
        if not (-90 <= coords.lat <= 90 and -180 <= coords.lon <= 180) or precision_m < 0:
            return

        joueur.gps_actif = True
        joueur.derniere_maj_gps = now
        joueur.precision_recue_m = precision_m

        age_s = max(0.0, min(age_s, 3600.0))
        signature = (round(coords.lat, 6), round(coords.lon, 6), fix_id)
        if signature == joueur.signature_dernier_fix:
            return  # renvoi du même fix : simple signe de vie
        joueur.signature_dernier_fix = signature

        if precision_m > cfg.seuil_precision_gps_max_m or age_s > cfg.fraicheur_gps_max_sec:
            return

        fix_ts = now - age_s

        # Détection de saut GPS : on ne punit pas, on ignore le fix tant qu'il n'est pas confirmé.
        if joueur.position_reelle is not None:
            dt = fix_ts - joueur.position_ts
            d = joueur.position_reelle.distance_metres(coords)
            if 0 < dt <= 30.0 and d > 50.0 and (d / dt) > cfg.vitesse_max_plausible_ms:
                if joueur.candidat_saut and joueur.candidat_saut.distance_metres(coords) <= 60.0:
                    joueur.candidat_compteur += 1
                else:
                    joueur.candidat_saut = coords
                    joueur.candidat_compteur = 1
                    joueur.sauts_suspects += 1
                    self._log(f"[GPS] saut suspect de {joueur.nom} : {int(d)} m en {dt:.0f}s (ignoré)")
                if joueur.candidat_compteur < 3:
                    return
            joueur.candidat_saut = None
            joueur.candidat_compteur = 0

        joueur.position_reelle = coords
        joueur.position_ts = fix_ts
        joueur.precision_gps_m = precision_m

        if self.phase == PhaseJeu.PREPARATION:
            positions = [j.position_reelle for j in self.joueurs.values() if j.position_reelle]
            if positions:
                self.zone.centre = Coordonnees(
                    lat=sum(p.lat for p in positions) / len(positions),
                    lon=sum(p.lon for p in positions) / len(positions),
                )

        if self.phase in (PhaseJeu.AVANCE_FUGITIFS, PhaseJeu.CHASSE) and joueur.est_actif:
            self._evaluer_presence_zone(joueur, now)

    def _evaluer_presence_zone(self, joueur: Joueur, now: float):
        cfg = self.config
        rayon_zone = self.zone.diametre / 2.0
        rayon_autorise = rayon_zone + cfg.marge_tolerance_zone_m
        d = self.zone.centre.distance_metres(joueur.position_reelle)

        if (rayon_zone - 25.0) <= d <= rayon_zone and joueur.statut == StatutJoueur.EN_JEU:
            if not joueur.avertissement_proximite_envoye:
                joueur.avertissement_proximite_envoye = True
                self._notifier_joueur(joueur, "Attention : vous êtes proche de la limite de la zone.")
        elif d < (rayon_zone - 35.0):
            joueur.avertissement_proximite_envoye = False

        marge_prec = min(joueur.precision_gps_m, cfg.marge_precision_zone_max_m)
        franchement_hors = (d - marge_prec) > rayon_autorise
        franchement_dedans = d <= rayon_autorise

        if franchement_hors:
            if joueur.mesures_hors_zone_consecutives == 0:
                joueur.debut_sortie_ts = now
            joueur.mesures_hors_zone_consecutives += 1
            if (
                joueur.statut == StatutJoueur.EN_JEU
                and joueur.mesures_hors_zone_consecutives >= cfg.mesures_confirmatives_sortie
                and (now - (joueur.debut_sortie_ts or now)) >= cfg.duree_min_sortie_sec
            ):
                joueur.statut = StatutJoueur.AVERTI
                joueur.debut_avertissement_ts = now
                joueur.gel_cumule_sec = 0.0
                self._notifier_joueur(
                    joueur,
                    f"Vous êtes sorti de la zone ! Revenez dans les {int(cfg.delai_retour_zone_sec)} secondes.",
                    critique=True,
                )
        elif franchement_dedans:
            joueur.mesures_hors_zone_consecutives = 0
            joueur.debut_sortie_ts = None
            if joueur.statut == StatutJoueur.AVERTI:
                joueur.statut = StatutJoueur.EN_JEU
                joueur.debut_avertissement_ts = None
                self._notifier_joueur(joueur, "Retour en zone confirmé.")
        # Cas ambigu (dans la marge d'erreur GPS) : on ne change rien.

    # ------------------------------------------------------------------ zone dynamique
    def _preparer_prochaine_zone(self, dernier_palier: bool = False):
        nouveau_diametre = (
            self.zone.diametre / 2.0
            if not (dernier_palier and not self.config.maintenir_diametre_final_100m)
            else 50.0
        )
        distance_max_centre = max(0.0, (self.zone.diametre / 2.0) - (nouveau_diametre / 2.0))

        candidats = [
            pt for pt in self.points_valides_carte
            if self.zone.centre.distance_metres(pt) <= distance_max_centre
        ]

        self.zone.prochain_diametre = nouveau_diametre
        if not candidats:
            if distance_max_centre > 0:
                self.zone.prochain_centre = self.zone.centre.decaler_aleatoirement(distance_max_centre / 0.75)
            else:
                self.zone.prochain_centre = self.zone.centre
        elif self.config.mode_selection_centre == "barycentre_joueurs":
            actifs = [j.position_reelle for j in self.joueurs.values() if j.est_actif and j.position_reelle]
            if actifs:
                cible = Coordonnees(sum(p.lat for p in actifs) / len(actifs), sum(p.lon for p in actifs) / len(actifs))
                self.zone.prochain_centre = min(candidats, key=lambda pt: pt.distance_metres(cible))
            else:
                self.zone.prochain_centre = random.choice(candidats)
        else:
            self.zone.prochain_centre = random.choice(candidats)

    def _appliquer_reduction_zone(self):
        if self.zone.prochain_centre and self.zone.prochain_diametre:
            self.zone.centre = self.zone.prochain_centre
            self.zone.diametre = self.zone.prochain_diametre
            self.zone.couleur = "VERT"
            self._notifier_tous(f"Nouvelle zone activée ({int(self.zone.diametre)} m de diamètre).", critique=True)

            if self.zone.diametre > self.config.diametre_minimal_m:
                self._preparer_prochaine_zone()
            elif not self.config.maintenir_diametre_final_100m and self.zone.diametre == self.config.diametre_minimal_m:
                self._preparer_prochaine_zone(dernier_palier=True)

    # ------------------------------------------------------------------ révélations & capture
    def _elaguer_revelations(self):
        """Garde seulement les N dernières révélations par fugitif (mémoire + confidentialité)."""
        par_fugitif: Dict[str, int] = {}
        gardees: List[RevelationGPS] = []
        for rev in reversed(self.historique_revelations):
            n = par_fugitif.get(rev.id_fugitif, 0)
            if n < self.config.max_revelations_par_fugitif:
                gardees.append(rev)
                par_fugitif[rev.id_fugitif] = n + 1
        gardees.reverse()
        self.historique_revelations = gardees

    def _generer_revelations_fugitifs(self, maintenant: float):
        for rev in self.historique_revelations:
            rev.est_ancienne = True

        for j in self.joueurs.values():
            if j.role == Role.FUGITIF and j.est_actif and not j.corrompu and j.position_reelle:
                pos_approx = j.position_reelle.decaler_aleatoirement(self.config.rayon_incertitude_revelation_m)
                self.historique_revelations.append(RevelationGPS(
                    id_revelation=uuid.uuid4().hex[:12],
                    id_fugitif=j.id_joueur,
                    nom_fugitif=j.nom,
                    centre_approximatif=pos_approx,
                    rayon_incertitude_m=self.config.rayon_incertitude_revelation_m,
                    heure_revelation=maintenant,
                    age_position_s=self._age_position(j, maintenant),
                    gps_disponible=self._gps_exploitable(j, maintenant),
                ))
        self._elaguer_revelations()
        self._notifier_equipe(Role.FUGITIF, "Votre position vient d'être révélée.", critique=True)
        self._notifier_equipe(Role.CHASSEUR, "Nouvelle révélation GPS disponible.")

    def _marge_capture(self, a: Joueur, b: Joueur) -> float:
        return min(a.precision_gps_m + b.precision_gps_m, self.config.capture_marge_gps_max_m)

    def demander_capture(self, id_chasseur: str, id_fugitif: str) -> str:
        if self.phase != PhaseJeu.CHASSE:
            raise RuntimeError("Captures possibles uniquement pendant la chasse.")
        chasseur = self.joueurs.get(id_chasseur)
        fugitif = self.joueurs.get(id_fugitif)

        if not chasseur or chasseur.role != Role.CHASSEUR or not chasseur.est_actif:
            raise ValueError("Chasseur invalide.")
        if not fugitif or fugitif.role != Role.FUGITIF or not fugitif.est_actif or fugitif.corrompu:
            raise ValueError("Fugitif invalide.")

        now = self._now()
        max_age = self.config.capture_age_position_max_sec
        if not (self._position_fraiche(chasseur, now, max_age) and self._position_fraiche(fugitif, now, max_age)):
            raise RuntimeError("Position GPS trop ancienne ou indisponible.")

        distance = chasseur.position_reelle.distance_metres(fugitif.position_reelle)
        if distance > (self.config.distance_max_capture_m + self._marge_capture(chasseur, fugitif)):
            raise ValueError(f"Distance trop élevée pour capturer ({round(distance, 1)} m).")

        attente = chasseur.derniere_demande_capture_ts + self.config.cooldown_capture_sec - now
        if attente > 0:
            raise RuntimeError(f"Patiente {int(attente) + 1}s avant une nouvelle tentative de capture.")

        for d in self.demandes_capture.values():
            if (
                d.id_chasseur == id_chasseur and d.id_fugitif == id_fugitif
                and not d.validee_fugitif and not d.refusee
                and (now - d.timestamp_creation) <= self.config.expiration_demande_capture_sec
            ):
                raise ValueError("Une demande de capture est déjà en cours pour ce fugitif.")

        chasseur.derniere_demande_capture_ts = now
        id_demande = str(uuid.uuid4())
        self.demandes_capture[id_demande] = DemandeCapture(
            id_demande=id_demande, id_chasseur=id_chasseur, id_fugitif=id_fugitif, timestamp_creation=now,
        )

        if not self.config.exiger_confirmation_fugitif:
            self._finaliser_capture(fugitif)
        else:
            self._notifier_joueur(
                fugitif, f"{chasseur.nom} signale votre capture. Confirmez dans l'application.", critique=True,
            )
        return id_demande

    def capturer_plus_proche(self, id_chasseur: str) -> str:
        """Bouton « Capturer » : cible le fugitif le plus proche à portée."""
        if self.phase != PhaseJeu.CHASSE:
            raise RuntimeError("Captures possibles uniquement pendant la chasse.")
        chasseur = self.joueurs.get(id_chasseur)
        if not chasseur or chasseur.role != Role.CHASSEUR or not chasseur.est_actif or not chasseur.position_reelle:
            raise ValueError("Chasseur invalide ou sans position GPS.")

        now = self._now()
        max_age = self.config.capture_age_position_max_sec
        meilleur: Optional[Tuple[float, Joueur]] = None
        for f in self.joueurs.values():
            if f.role == Role.FUGITIF and f.est_actif and not f.corrompu and self._position_fraiche(f, now, max_age):
                d = chasseur.position_reelle.distance_metres(f.position_reelle)
                if d <= self.config.distance_max_capture_m + self._marge_capture(chasseur, f):
                    if meilleur is None or d < meilleur[0]:
                        meilleur = (d, f)
        if meilleur is None:
            raise ValueError("Aucun fugitif à portée.")

        self.demander_capture(id_chasseur, meilleur[1].id_joueur)
        return f"Demande de capture envoyée à {meilleur[1].nom}."

    def confirmer_capture_fugitif(self, id_demande: str, id_fugitif: str, accepte: bool):
        demande = self.demandes_capture.get(id_demande)
        if not demande or demande.id_fugitif != id_fugitif:
            raise ValueError("Demande de capture introuvable.")
        if demande.validee_fugitif or demande.refusee:
            raise ValueError("Demande déjà traitée.")
        if self.phase != PhaseJeu.CHASSE:
            raise RuntimeError("Captures possibles uniquement pendant la chasse.")
        if (self._now() - demande.timestamp_creation) > self.config.expiration_demande_capture_sec:
            raise TimeoutError("La demande de capture a expiré.")

        if accepte:
            demande.validee_fugitif = True
            self._finaliser_capture(self.joueurs[id_fugitif])
        else:
            demande.refusee = True
            chasseur = self.joueurs.get(demande.id_chasseur)
            if chasseur:
                self._notifier_joueur(chasseur, "Capture contestée par le fugitif.")

    def _finaliser_capture(self, fugitif: Joueur):
        if not fugitif.est_actif or fugitif.role != Role.FUGITIF or fugitif.corrompu:
            return

        if self.config.mode_capture == "corrompu":
            # On prévient le camp chasseur AVANT de poser le flag (le corrompu a son propre message)
            self._notifier_equipe(
                Role.CHASSEUR, f"{fugitif.nom} est passé de votre côté en secret. Ne le trahissez pas !", critique=True,
            )
            fugitif.corrompu = True
            fugitif.derniere_trahison_ts = 0.0
            self._notifier_joueur(
                fugitif,
                "Capturé ! En secret, tu passes du côté des chasseurs. Les fugitifs ne le savent pas : "
                "garde ton rôle et utilise le bouton « Trahir ».",
                critique=True,
            )
        else:
            fugitif.statut = StatutJoueur.CAPTURE
            self._notifier_joueur(fugitif, "Vous avez été capturé.", critique=True)
            self._notifier_equipe(Role.CHASSEUR, f"Un fugitif a été capturé ({fugitif.nom}).")
        self._verifier_conditions_victoire()

    def trahir(self, id_joueur: str) -> str:
        """Le corrompu signale aux chasseurs les fugitifs proches de lui (avec cooldown)."""
        if self.phase != PhaseJeu.CHASSE:
            raise RuntimeError("Trahison possible uniquement pendant la chasse.")
        j = self.joueurs.get(id_joueur)
        if not j or not j.corrompu or not j.est_actif:
            raise ValueError("Tu n'es pas corrompu.")
        now = self._now()
        if not self._position_fraiche(j, now, self.config.capture_age_position_max_sec * 2):
            raise RuntimeError("Position GPS indisponible ou trop ancienne.")

        attente = j.derniere_trahison_ts + self.config.cooldown_trahison_sec - now
        if attente > 0:
            raise RuntimeError(f"Trahison disponible dans {int(attente) + 1}s.")

        cibles = [
            f for f in self.joueurs.values()
            if f.role == Role.FUGITIF and f.est_actif and not f.corrompu
            and self._position_fraiche(f, now, 90.0)
            and j.position_reelle.distance_metres(f.position_reelle) <= self.config.portee_trahison_m
        ]
        if not cibles:
            raise ValueError(f"Aucun fugitif dans un rayon de {int(self.config.portee_trahison_m)} m.")

        rayon = self.config.rayon_revelation_trahison_m
        for f in cibles:
            self.historique_revelations.append(RevelationGPS(
                id_revelation=uuid.uuid4().hex[:12],
                id_fugitif=f.id_joueur,
                nom_fugitif=f.nom,
                centre_approximatif=f.position_reelle.decaler_aleatoirement(rayon),
                rayon_incertitude_m=rayon,
                heure_revelation=now,
                age_position_s=self._age_position(f, now),
                gps_disponible=True,
                origine="trahison",
            ))
        self._elaguer_revelations()
        j.derniere_trahison_ts = now
        self._notifier_equipe(Role.CHASSEUR, f"Un corrompu vous signale {len(cibles)} fugitif(s) à proximité !", critique=True)
        return f"Trahison envoyée : {len(cibles)} fugitif(s) signalé(s)."

    # ------------------------------------------------------------------ tick serveur
    def tick(self, maintenant: Optional[float] = None):
        now = maintenant if maintenant is not None else self._now()
        cfg = self.config
        dt = 1.0
        if self._dernier_tick_ts is not None:
            dt = min(5.0, max(0.0, now - self._dernier_tick_ts))
        self._dernier_tick_ts = now

        if self.phase in (PhaseJeu.PREPARATION, PhaseJeu.EN_PAUSE, PhaseJeu.FIN):
            return

        # Nettoyage des vieilles demandes de capture
        for did in [k for k, d in self.demandes_capture.items() if (now - d.timestamp_creation) > 300]:
            del self.demandes_capture[did]

        for j in list(self.joueurs.values()):
            if j.est_actif and j.gps_actif and (now - j.derniere_maj_gps) > cfg.timeout_gps_inactif_sec:
                j.gps_actif = False
                self._notifier_joueur(j, "Signal GPS perdu ou désactivé.", critique=True)

            if (
                j.statut == StatutJoueur.DECONNECTE
                and cfg.delai_max_deconnexion_sec is not None
                and j.deconnecte_depuis_ts
                and (now - j.deconnecte_depuis_ts) >= cfg.delai_max_deconnexion_sec
            ):
                j.statut = StatutJoueur.ELIMINE
                self._verifier_conditions_victoire()
                if self.phase == PhaseJeu.FIN:
                    return

            if j.statut == StatutJoueur.AVERTI and j.debut_avertissement_ts:
                # GPS perdu pendant l'avertissement : on gèle le décompte (borné) au lieu d'éliminer
                if not self._gps_exploitable(j, now) and j.gel_cumule_sec < cfg.gel_max_compte_a_rebours_sec:
                    j.gel_cumule_sec += dt
                    j.debut_avertissement_ts += dt
                elif (now - j.debut_avertissement_ts) >= cfg.delai_retour_zone_sec:
                    j.statut = StatutJoueur.ELIMINE
                    self._notifier_joueur(j, "Vous avez été éliminé (hors zone).", critique=True)
                    self._verifier_conditions_victoire()
                    if self.phase == PhaseJeu.FIN:
                        return

        if self.phase == PhaseJeu.AVANCE_FUGITIFS:
            ecoule_avance = self._temps_ecoule(self.debut_avance_ts, now)
            if (cfg.duree_avance_sec - ecoule_avance) <= 60 and not self.flags_notifications.get("avance_1min"):
                self.flags_notifications["avance_1min"] = True
                self._notifier_equipe(Role.FUGITIF, "La chasse commence dans 1 minute.")

            if ecoule_avance >= cfg.duree_avance_sec:
                self.phase = PhaseJeu.CHASSE
                self.debut_chasse_ts = now
                self.temps_pause_cumule = 0.0
                self._notifier_equipe(Role.CHASSEUR, "La chasse commence !", critique=True)
                self._notifier_equipe(Role.FUGITIF, "Les chasseurs démarrent la poursuite !", critique=True)

        elif self.phase == PhaseJeu.CHASSE:
            ecoule_chasse = self._temps_ecoule(self.debut_chasse_ts, now)
            temps_restant = cfg.duree_chasse_sec - ecoule_chasse

            if temps_restant <= 600 and not self.flags_notifications.get("reste_10min"):
                self.flags_notifications["reste_10min"] = True
                self._notifier_equipe(Role.CHASSEUR, "Il reste 10 minutes.")

            if ecoule_chasse >= cfg.duree_chasse_sec:
                self._verifier_conditions_victoire(temps_ecoule=True)
                return

            revelations_attendues = int(ecoule_chasse // cfg.intervalle_revelation_sec)
            if revelations_attendues > self.revelations_effectuees:
                self.revelations_effectuees = revelations_attendues
                self._generer_revelations_fugitifs(now)

            palier_suivant = self.paliers_zone_appliques + 1
            if palier_suivant <= cfg.nb_reductions:
                temps_avant_reduction = (palier_suivant * cfg.intervalle_reduction_sec) - ecoule_chasse
                if temps_avant_reduction <= 120 and not self.flags_notifications.get(f"zone_2min_{palier_suivant}"):
                    self.flags_notifications[f"zone_2min_{palier_suivant}"] = True
                    self.zone.couleur = "ORANGE"
                    self._notifier_tous("La zone va rétrécir dans 2 minutes (voir le cercle en pointillés).")

                if ecoule_chasse >= (palier_suivant * cfg.intervalle_reduction_sec):
                    self.paliers_zone_appliques = palier_suivant
                    self._appliquer_reduction_zone()

            if (
                not cfg.maintenir_diametre_final_100m
                and self.paliers_zone_appliques == cfg.nb_reductions
                and ecoule_chasse >= (cfg.duree_chasse_sec - 5 * 60)
            ):
                self.paliers_zone_appliques = cfg.nb_reductions + 1
                self._appliquer_reduction_zone()

    # ------------------------------------------------------------------ victoire
    def _verifier_conditions_victoire(self, temps_ecoule: bool = False):
        if self.phase == PhaseJeu.FIN:
            return
        fugitifs_libres = [j for j in self.joueurs.values() if j.role == Role.FUGITIF and j.est_actif and not j.corrompu]
        chasseurs_actifs = [j for j in self.joueurs.values() if (j.role == Role.CHASSEUR or j.corrompu) and j.est_actif]
        if not fugitifs_libres:
            self._terminer_partie("Les Chasseurs", "Tous les fugitifs ont été capturés ou éliminés.")
        elif not chasseurs_actifs:
            self._terminer_partie("Les Fugitifs", "Plus aucun chasseur en jeu.")
        elif temps_ecoule:
            self._terminer_partie(
                "Les Fugitifs", f"{len(fugitifs_libres)} fugitif(s) encore libre(s) à la fin du temps imparti.",
            )

    def _terminer_partie(self, vainqueur: str, motif: str):
        self.phase = PhaseJeu.FIN
        self.gagnant = vainqueur
        self.motif_fin = motif
        corrompus = [j.nom for j in self.joueurs.values() if j.corrompu]
        revelation = f" Corrompu(s) : {', '.join(corrompus)}." if corrompus else ""
        self._notifier_tous(f"Fin de partie — Vainqueurs : {vainqueur} ({motif}){revelation}", critique=True)
        for j in self.joueurs.values():
            j.position_reelle = None
        self.historique_revelations.clear()

    # ------------------------------------------------------------------ vue filtrée par joueur
    @staticmethod
    def _c(c: Coordonnees) -> dict:
        return {"lat": c.lat, "lon": c.lon}

    def roster_salon(self) -> List[dict]:
        """Ce que tout le monde peut voir dans le salon : pseudo, connecté, GPS prêt. Rien d'autre."""
        now = self._now()
        return [
            {"nom": j.nom, "connecte": j.connecte, "gps": self.etat_gps(j, now), "organisateur": jid == self.organisateur_id}
            for jid, j in self.joueurs.items()
        ]

    def roster_admin(self) -> List[dict]:
        """Vue organisateur en cours de partie : statut technique uniquement (jamais rôles ni positions)."""
        now = self._now()
        return [
            {
                "nom": j.nom, "connecte": j.connecte, "gps": self.etat_gps(j, now),
                "statut": j.statut.value, "precision_m": int(j.precision_recue_m) if j.precision_recue_m < 999 else None,
                "sauts_gps": j.sauts_suspects,
            }
            for j in self.joueurs.values()
        ]

    def obtenir_etat_interface_joueur(self, id_joueur: str) -> dict:
        joueur = self.joueurs[id_joueur]
        cfg = self.config
        now = self._now()

        en_pause = self.phase == PhaseJeu.EN_PAUSE
        phase_effective = self.phase_avant_pause if (en_pause and self.phase_avant_pause) else self.phase
        en_jeu_actif = phase_effective in (PhaseJeu.AVANCE_FUGITIFS, PhaseJeu.CHASSE)

        temps_restant = 0
        prochain_evenement = "En attente du lancement"
        if en_pause:
            prochain_evenement = "Partie en pause"
        elif self.phase == PhaseJeu.FIN:
            prochain_evenement = "Partie terminée"

        if phase_effective == PhaseJeu.AVANCE_FUGITIFS and self.debut_avance_ts:
            ecoule = self._temps_ecoule(self.debut_avance_ts, now)
            temps_restant = max(0, int(cfg.duree_avance_sec - ecoule))
            if not en_pause:
                prochain_evenement = f"Début de la chasse dans {_mmss(temps_restant)}"
        elif phase_effective == PhaseJeu.CHASSE and self.debut_chasse_ts:
            ecoule = self._temps_ecoule(self.debut_chasse_ts, now)
            temps_restant = max(0, int(cfg.duree_chasse_sec - ecoule))
            if not en_pause:
                rev = cfg.intervalle_revelation_sec - (ecoule % cfg.intervalle_revelation_sec)
                prochain_evenement = f"Révélation GPS dans {_mmss(rev)}"
                if self.paliers_zone_appliques < cfg.nb_reductions:
                    red = (self.paliers_zone_appliques + 1) * cfg.intervalle_reduction_sec - ecoule
                    prochain_evenement += f" · Zone dans {_mmss(red)}"

        camp_chasseur = joueur.role == Role.CHASSEUR or joueur.corrompu
        vrais_libres = sum(1 for j in self.joueurs.values() if j.role == Role.FUGITIF and j.est_actif and not j.corrompu)
        apparents = sum(1 for j in self.joueurs.values() if j.role == Role.FUGITIF and j.est_actif)
        # Les fugitifs ne doivent pas voir le compteur baisser quand un corrompu apparaît
        fugitifs_libres = vrais_libres if camp_chasseur else apparents

        trahison_attente = None
        if joueur.corrompu:
            reste = joueur.derniere_trahison_ts + cfg.cooldown_trahison_sec - now
            trahison_attente = int(reste) + 1 if reste > 0 else 0

        allies_corrompus = []
        if camp_chasseur:
            allies_corrompus = [
                {"nom": c.nom, **self._c(c.position_reelle)}
                for c in self.joueurs.values()
                if c.corrompu and c.est_actif and c.position_reelle and c.id_joueur != id_joueur
            ]

        capture_en_attente = None
        if joueur.role == Role.FUGITIF and not joueur.corrompu:
            for d in self.demandes_capture.values():
                age = now - d.timestamp_creation
                if d.id_fugitif == id_joueur and not d.validee_fugitif and not d.refusee \
                        and age <= cfg.expiration_demande_capture_sec:
                    chasseur = self.joueurs.get(d.id_chasseur)
                    capture_en_attente = {
                        "id_demande": d.id_demande,
                        "nom_chasseur": chasseur.nom if chasseur else "Un chasseur",
                        "expire_sec": max(0, int(cfg.expiration_demande_capture_sec - age)),
                    }
                    break

        prochaine_zone = None
        if self.zone.couleur == "ORANGE" and self.zone.prochain_centre and self.zone.prochain_diametre:
            prochaine_zone = {"centre": self._c(self.zone.prochain_centre), "diametre_m": self.zone.prochain_diametre}

        revelees = []
        if camp_chasseur:
            for r in self.historique_revelations:
                revelees.append({
                    "id": r.id_revelation, "nom_fugitif": r.nom_fugitif,
                    "centre_approximatif": self._c(r.centre_approximatif),
                    "rayon_incertitude_m": r.rayon_incertitude_m,
                    "est_ancienne": r.est_ancienne, "origine": r.origine,
                    "age_s": int(max(0, now - r.heure_revelation)),
                })

        avert_restant = None
        if joueur.statut == StatutJoueur.AVERTI and joueur.debut_avertissement_ts:
            avert_restant = max(0, int(cfg.delai_retour_zone_sec - (now - joueur.debut_avertissement_ts)))

        distance_bord = None
        if joueur.position_reelle and en_jeu_actif:
            distance_bord = int(self.zone.diametre / 2.0 - self.zone.centre.distance_metres(joueur.position_reelle))

        if joueur.corrompu:
            role_txt = "corrompu"
        else:
            role_txt = joueur.role.value if joueur.role else None

        position_perso = None
        if joueur.position_reelle:
            position_perso = {**self._c(joueur.position_reelle), "precision_m": round(joueur.precision_gps_m, 1)}

        return {
            "haut_ecran": {
                "temps_restant_sec": temps_restant,
                "etat_partie": self.phase.value,
                "phase_code": self.phase.name,
                "phase_active_code": phase_effective.name,
                "prochain_evenement": prochain_evenement,
            },
            "centre_carte": {
                "position_personnelle": position_perso,
                "zone_jeu": {
                    "centre": self._c(self.zone.centre),
                    "diametre_m": self.zone.diametre,
                    "couleur": self.zone.couleur,
                },
                "prochaine_zone": prochaine_zone,
                "corrompus_allies": allies_corrompus,
                "positions_revelees_equipe": revelees,
            },
            "bas_ecran": {
                "mon_role": role_txt,
                "mon_statut": joueur.statut.value,
                "nombre_fugitifs_libres": fugitifs_libres,
                "trahison_attente_sec": trahison_attente,
                "capture_en_attente": capture_en_attente,
                "avertissement_restant_sec": avert_restant,
                "distance_bord_zone_m": distance_bord,
                "gps": {
                    "etat": self.etat_gps(joueur, now),
                    "precision_m": int(joueur.precision_recue_m) if joueur.precision_recue_m < 999 else None,
                },
                "gagnant": self.gagnant,
                "motif_fin": self.motif_fin,
            },
            "salon": self.roster_salon() if self.phase == PhaseJeu.PREPARATION else None,
            "nb_joueurs": len(self.joueurs),
        }
