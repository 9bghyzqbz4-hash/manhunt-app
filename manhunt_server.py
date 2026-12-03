import math
import random
import string
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Dict, List, Optional, Tuple

# ==============================================================================
# PARAMÈTRES OFFICIELS & RÉPARTITION PROPORTIONNELLE (40 % CHASSEURS / 60 % FUGITIFS)
# ==============================================================================
MIN_JOUEURS = 2
PROPORTION_CHASSEURS = 0.4           # 40 % chasseurs, 60 % fugitifs

DUREE_PREPARATION_SEC = 5 * 60       # 5 minutes d'avance pour les fugitifs
DUREE_CHASSE_SEC = 60 * 60           # 60 minutes de chasse officielle
INTERVALLE_REVELATION_SEC = 5 * 60   # Révélation GPS toutes les 5 minutes
INTERVALLE_REDUCTION_SEC = 15 * 60   # Réductions à 15, 30 et 45 minutes

DIAMETRE_INITIAL_M = 800.0
DIAMETRE_MINIMAL_M = 100.0
DELAI_RETOUR_ZONE_SEC = 60           # 1 minute individuelle pour revenir en zone


@dataclass
class ConfigJeu:
    """Paramètres expérimentaux isolés pour faciliter les ajustements terrain."""
    distance_max_capture_m: float = 30.0
    exiger_confirmation_fugitif: bool = True
    expiration_demande_capture_sec: float = 30.0

    rayon_incertitude_revelation_m: float = 150.0
    marge_tolerance_zone_m: float = 10.0
    mesures_confirmatives_sortie: int = 3
    seuil_precision_gps_max_m: float = 50.0

    mode_selection_centre: str = "aleatoire_valide"

    timeout_gps_inactif_sec: float = 20.0
    delai_max_deconnexion_sec: Optional[float] = 300.0

    maintenir_diametre_final_100m: bool = True
    droit_pause: str = "organisateur_uniquement"

    # "corrompu" : le fugitif capturé devient un traître secret ; "elimine" : ancien comportement
    mode_capture: str = "corrompu"
    portee_trahison_m: float = 200.0
    rayon_revelation_trahison_m: float = 50.0
    cooldown_trahison_sec: float = 300.0


# ==============================================================================
# MODÈLES DE DONNÉES & ÉNUMÉRATIONS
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
    PREPARATION = "Phase 1 : Préparation"
    AVANCE_FUGITIFS = "Phase 2 : Avance des fugitifs (5 min)"
    CHASSE = "Phase 3 : Chasse (60 min)"
    EN_PAUSE = "Pause / Interruption sécurité"
    FIN = "Phase 4 : Fin de partie"


@dataclass(frozen=True)
class Coordonnees:
    lat: float
    lon: float

    def distance_metres(self, autre: "Coordonnees") -> float:
        """Distance géodésique en mètres (formule de Haversine)."""
        R = 6371000.0
        phi1, phi2 = math.radians(self.lat), math.radians(autre.lat)
        dphi = math.radians(autre.lat - self.lat)
        dlambda = math.radians(autre.lon - self.lon)
        a = (
            math.sin(dphi / 2) ** 2
            + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
        )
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
    id_fugitif: str
    nom_fugitif: str
    centre_approximatif: Coordonnees
    rayon_incertitude_m: float
    heure_revelation: float
    heure_derniere_position: float
    precision_gps_m: float
    gps_disponible: bool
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
    precision_gps_m: float = 999.0
    derniere_maj_gps: float = 0.0
    gps_actif: bool = False
    connecte: bool = True
    deconnecte_depuis_ts: Optional[float] = None

    mesures_hors_zone_consecutives: int = 0
    debut_avertissement_ts: Optional[float] = None
    avertissement_proximite_envoye: bool = False
    notifications: List[Notification] = field(default_factory=list)
    nb_notifs_envoyees: int = 0

    corrompu: bool = False
    derniere_trahison_ts: float = 0.0

    @property
    def est_actif(self) -> bool:
        return self.statut in (StatutJoueur.EN_JEU, StatutJoueur.AVERTI, StatutJoueur.DECONNECTE)


@dataclass
class ZoneDeJeu:
    centre: Coordonnees
    diametre: float = DIAMETRE_INITIAL_M
    couleur: str = "VERT"
    prochain_centre: Optional[Coordonnees] = None
    prochain_diametre: Optional[float] = None


# ==============================================================================
# MOTEUR SERVEUR AUTORITAIRE MANHUNT
# ==============================================================================
class PartieManhunt:
    """
    Autorité centrale de la partie.
    Centre automatiquement la zone de jeu sur les joueurs au lancement.
    """

    def __init__(
        self,
        centre_initial: Coordonnees,
        points_valides_carte: List[Coordonnees],
        config: Optional[ConfigJeu] = None,
        callback_log: Optional[Callable[[str], None]] = None,
    ):
        self.id_partie: str = str(uuid.uuid4())
        self.code_participation: str = self._generer_code()
        self.config: ConfigJeu = config or ConfigJeu()
        self._log = callback_log or print

        self.joueurs: Dict[str, Joueur] = {}
        self.organisateur_id: Optional[str] = None

        self.phase: PhaseJeu = PhaseJeu.PREPARATION
        self.phase_avant_pause: Optional[PhaseJeu] = None
        self.zone = ZoneDeJeu(centre=centre_initial)
        self.points_valides_carte: List[Coordonnees] = points_valides_carte

        self.historique_revelations: List[RevelationGPS] = []
        self.demandes_capture: Dict[str, DemandeCapture] = {}
        self.alertes_securite: List[dict] = []

        self.debut_avance_ts: Optional[float] = None
        self.debut_chasse_ts: Optional[float] = None
        self.temps_pause_cumule: float = 0.0
        self.debut_pause_ts: Optional[float] = None

        self.revelations_effectuees: int = 0
        self.paliers_zone_appliques: int = 0
        self.flags_notifications: Dict[str, bool] = {}

        self.gagnant: Optional[str] = None
        self.motif_fin: Optional[str] = None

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

    # --------------------------------------------------------------------------
    # NOTIFICATIONS SYNCHRONISÉES
    # --------------------------------------------------------------------------
    def _notifier_joueur(self, joueur: Joueur, message: str, critique: bool = False):
        notif = Notification(
            id_notif=str(uuid.uuid4()),
            destinataire_id=joueur.id_joueur,
            message=message,
            timestamp_serveur=time.time(),
            critique=critique,
        )
        joueur.notifications.append(notif)
        etiquette = "ALERTE" if critique else "INFO"
        self._log(f"[{etiquette} -> {joueur.nom}] {message}")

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
        """Notifications pas encore envoyées au client (max 5 d'un coup)."""
        j = self.joueurs.get(id_joueur)
        if not j:
            return [], 0
        total = len(j.notifications)
        nouvelles = j.notifications[j.nb_notifs_envoyees:][-5:]
        return [{"message": n.message, "critique": n.critique} for n in nouvelles], total

    def marquer_notifications_envoyees(self, id_joueur: str, total: int):
        j = self.joueurs.get(id_joueur)
        if j:
            j.nb_notifs_envoyees = total

    # --------------------------------------------------------------------------
    # SALON, ÉQUIPES PROPORTIONNELLES & GESTION RÉSEAU
    # --------------------------------------------------------------------------
    def rejoindre_salon(self, id_joueur: str, nom: str, code_saisi: str, consentement_gps: bool) -> str:
        if not consentement_gps:
            raise PermissionError("Le partage de position GPS est requis pour rejoindre la partie.")
        if code_saisi != self.code_participation:
            raise ValueError("Code de participation invalide.")
        if self.phase != PhaseJeu.PREPARATION:
            raise RuntimeError("La partie a déjà commencé.")
        if id_joueur in self.joueurs:
            raise ValueError("Ce joueur est déjà inscrit dans le salon.")

        self.joueurs[id_joueur] = Joueur(id_joueur=id_joueur, nom=nom, consentement_gps=True)
        if self.organisateur_id is None:
            self.organisateur_id = id_joueur
        return f"{nom} a rejoint le salon ({len(self.joueurs)} joueur(s) inscrit(s))."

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
        if joueur.est_actif and joueur.connecte:
            joueur.connecte = False
            joueur.deconnecte_depuis_ts = time.time()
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
            joueur.connecte = True
            joueur.deconnecte_depuis_ts = None
            joueur.statut = joueur.statut_avant_deconnexion or StatutJoueur.EN_JEU
            joueur.statut_avant_deconnexion = None
        elif joueur.statut == StatutJoueur.EN_ATTENTE:
            joueur.connecte = True

    def abandonner_partie(self, id_joueur: str):
        joueur = self.joueurs.get(id_joueur)
        if joueur and joueur.est_actif:
            joueur.statut = StatutJoueur.ABANDONNE
            self._notifier_tous(f"{joueur.nom} a abandonné la partie.")
            self._verifier_conditions_victoire()

    # --------------------------------------------------------------------------
    # SÉCURITÉ, PAUSE & ARRÊT D'URGENCE
    # --------------------------------------------------------------------------
    def declencher_sos(self, id_joueur: str, message: str = "Aide demandée"):
        joueur = self.joueurs.get(id_joueur)
        if not joueur:
            return
        self.alertes_securite.append({
            "id_alerte": str(uuid.uuid4()),
            "id_joueur": joueur.id_joueur,
            "nom": joueur.nom,
            "position": joueur.position_reelle,
            "timestamp": time.time(),
            "message": message,
        })
        pos = ""
        if joueur.position_reelle:
            pos = f" (position : {joueur.position_reelle.lat:.5f}, {joueur.position_reelle.lon:.5f})"
        self._notifier_tous(f"SOS déclenché par {joueur.nom} : {message}{pos}", critique=True)

    def basculer_pause(self, id_demandeur: str):
        if self.config.droit_pause == "organisateur_uniquement" and id_demandeur != self.organisateur_id:
            raise PermissionError("Seul l'organisateur peut mettre la partie en pause.")
        if id_demandeur not in self.joueurs:
            raise PermissionError("Joueur non autorisé.")

        now = time.time()
        if self.phase in (PhaseJeu.AVANCE_FUGITIFS, PhaseJeu.CHASSE):
            self.phase_avant_pause = self.phase
            self.phase = PhaseJeu.EN_PAUSE
            self.debut_pause_ts = now
            self._notifier_tous("Partie mise en pause.", critique=True)
        elif self.phase == PhaseJeu.EN_PAUSE and self.debut_pause_ts:
            duree = now - self.debut_pause_ts
            self.temps_pause_cumule += duree
            self.debut_pause_ts = None
            self.phase = self.phase_avant_pause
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

    # --------------------------------------------------------------------------
    # LANCEMENT (CENTRAGE AUTO SUR LES JOUEURS) & TRAITEMENT GPS
    # --------------------------------------------------------------------------
    def lancer_partie(self, id_demandeur: str):
        if id_demandeur != self.organisateur_id:
            raise PermissionError("Seul l'organisateur peut lancer la partie.")
        if self.phase != PhaseJeu.PREPARATION:
            raise RuntimeError("La partie est déjà lancée.")

        for jid in [jid for jid, j in self.joueurs.items() if not j.connecte and jid != self.organisateur_id]:
            del self.joueurs[jid]

        if len(self.joueurs) < MIN_JOUEURS:
            raise RuntimeError(f"Il faut au moins {MIN_JOUEURS} joueurs connectés pour lancer la partie.")

        sans_gps = [j.nom for j in self.joueurs.values() if not (j.gps_actif and j.position_reelle)]
        if sans_gps:
            raise RuntimeError("GPS pas prêt pour : " + ", ".join(sans_gps))

        self.constituer_equipes()

        positions = [j.position_reelle for j in self.joueurs.values() if j.position_reelle]
        centre_joueurs = Coordonnees(
            lat=sum(p.lat for p in positions) / len(positions),
            lon=sum(p.lon for p in positions) / len(positions),
        )
        self.zone.centre = centre_joueurs
        self.points_valides_carte = [centre_joueurs.decaler_aleatoirement(250.0) for _ in range(12)]

        for j in self.joueurs.values():
            j.statut = StatutJoueur.EN_JEU

        self.phase = PhaseJeu.AVANCE_FUGITIFS
        self.debut_avance_ts = time.time()
        self._preparer_prochaine_zone()
        self._notifier_equipe(Role.FUGITIF, "Départ ! Vous avez 5 minutes d'avance.")
        self._notifier_equipe(Role.CHASSEUR, "Les fugitifs ont 5 minutes d'avance. Attendez le signal.")

    def recevoir_position_gps(self, id_joueur: str, coords: Coordonnees, precision_m: float):
        joueur = self.joueurs.get(id_joueur)
        if not joueur or not joueur.consentement_gps:
            return

        joueur.gps_actif = True
        joueur.derniere_maj_gps = time.time()
        if precision_m > self.config.seuil_precision_gps_max_m:
            return

        joueur.position_reelle = coords
        joueur.precision_gps_m = precision_m

        if self.phase == PhaseJeu.PREPARATION:
            positions = [j.position_reelle for j in self.joueurs.values() if j.position_reelle]
            if positions:
                self.zone.centre = Coordonnees(
                    lat=sum(p.lat for p in positions) / len(positions),
                    lon=sum(p.lon for p in positions) / len(positions),
                )

        if self.phase in (PhaseJeu.AVANCE_FUGITIFS, PhaseJeu.CHASSE) and joueur.est_actif:
            self._evaluer_presence_zone(joueur)

    def _evaluer_presence_zone(self, joueur: Joueur):
        rayon_zone = self.zone.diametre / 2.0
        rayon_autorise = rayon_zone + self.config.marge_tolerance_zone_m
        distance_centre = self.zone.centre.distance_metres(joueur.position_reelle)

        if (rayon_zone - 25.0) <= distance_centre <= rayon_zone and joueur.statut == StatutJoueur.EN_JEU:
            if not joueur.avertissement_proximite_envoye:
                joueur.avertissement_proximite_envoye = True
                self._notifier_joueur(joueur, "Attention : vous êtes proche de la limite de la zone.")
        elif distance_centre < (rayon_zone - 35.0):
            joueur.avertissement_proximite_envoye = False

        if distance_centre > rayon_autorise:
            joueur.mesures_hors_zone_consecutives += 1
            if (
                joueur.mesures_hors_zone_consecutives >= self.config.mesures_confirmatives_sortie
                and joueur.statut == StatutJoueur.EN_JEU
            ):
                joueur.statut = StatutJoueur.AVERTI
                joueur.debut_avertissement_ts = time.time()
                self._notifier_joueur(
                    joueur,
                    "Vous êtes sorti de la zone ! Revenez dans les 60 secondes.",
                    critique=True,
                )
        else:
            joueur.mesures_hors_zone_consecutives = 0
            if joueur.statut == StatutJoueur.AVERTI:
                joueur.statut = StatutJoueur.EN_JEU
                joueur.debut_avertissement_ts = None
                self._notifier_joueur(joueur, "Retour en zone confirmé.")

    # --------------------------------------------------------------------------
    # ZONE DYNAMIQUE
    # --------------------------------------------------------------------------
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
                moy_lat = sum(p.lat for p in actifs) / len(actifs)
                moy_lon = sum(p.lon for p in actifs) / len(actifs)
                cible = Coordonnees(moy_lat, moy_lon)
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
            self._notifier_tous(f"Nouvelle zone activée ({int(self.zone.diametre)} m de diamètre).")

            if self.zone.diametre > DIAMETRE_MINIMAL_M:
                self._preparer_prochaine_zone()
            elif not self.config.maintenir_diametre_final_100m and self.zone.diametre == DIAMETRE_MINIMAL_M:
                self._preparer_prochaine_zone(dernier_palier=True)

    # --------------------------------------------------------------------------
    # RÉVÉLATIONS GPS & CAPTURE NUMÉRIQUE
    # --------------------------------------------------------------------------
    def _generer_revelations_fugitifs(self, maintenant: float):
        for rev in self.historique_revelations:
            rev.est_ancienne = True

        for j in self.joueurs.values():
            if j.role == Role.FUGITIF and j.est_actif and not j.corrompu and j.position_reelle:
                pos_approx = j.position_reelle.decaler_aleatoirement(
                    self.config.rayon_incertitude_revelation_m
                )
                gps_valide = j.connecte and j.gps_actif and (
                    (maintenant - j.derniere_maj_gps) <= self.config.timeout_gps_inactif_sec
                )
                self.historique_revelations.append(
                    RevelationGPS(
                        id_fugitif=j.id_joueur,
                        nom_fugitif=j.nom,
                        centre_approximatif=pos_approx,
                        rayon_incertitude_m=self.config.rayon_incertitude_revelation_m,
                        heure_revelation=maintenant,
                        heure_derniere_position=j.derniere_maj_gps,
                        precision_gps_m=j.precision_gps_m,
                        gps_disponible=gps_valide,
                        est_ancienne=False,
                    )
                )
        self._notifier_equipe(Role.FUGITIF, "Votre position vient d'être révélée.")
        self._notifier_equipe(Role.CHASSEUR, "Nouvelle révélation GPS disponible.")

    def demander_capture(self, id_chasseur: str, id_fugitif: str) -> str:
        if self.phase != PhaseJeu.CHASSE:
            raise RuntimeError("Captures possibles uniquement pendant la chasse.")
        chasseur = self.joueurs.get(id_chasseur)
        fugitif = self.joueurs.get(id_fugitif)

        if not chasseur or chasseur.role != Role.CHASSEUR or not chasseur.est_actif:
            raise ValueError("Chasseur invalide.")
        if not fugitif or fugitif.role != Role.FUGITIF or not fugitif.est_actif or fugitif.corrompu:
            raise ValueError("Fugitif invalide.")
        if not chasseur.position_reelle or not fugitif.position_reelle:
            raise RuntimeError("Positions GPS indisponibles.")

        distance = chasseur.position_reelle.distance_metres(fugitif.position_reelle)
        marge_gps = chasseur.precision_gps_m + fugitif.precision_gps_m
        if distance > (self.config.distance_max_capture_m + marge_gps):
            raise ValueError(f"Distance trop élevée pour capturer ({round(distance, 1)} m).")

        now = time.time()
        for d in self.demandes_capture.values():
            if (
                d.id_chasseur == id_chasseur
                and d.id_fugitif == id_fugitif
                and not d.validee_fugitif
                and not d.refusee
                and (now - d.timestamp_creation) <= self.config.expiration_demande_capture_sec
            ):
                raise ValueError("Une demande de capture est déjà en cours pour ce fugitif.")

        id_demande = str(uuid.uuid4())
        demande = DemandeCapture(
            id_demande=id_demande,
            id_chasseur=id_chasseur,
            id_fugitif=id_fugitif,
            timestamp_creation=now,
        )
        self.demandes_capture[id_demande] = demande

        if not self.config.exiger_confirmation_fugitif:
            self._finaliser_capture(fugitif)
        else:
            self._notifier_joueur(
                fugitif,
                f"{chasseur.nom} signale votre capture. Confirmez dans l'application.",
                critique=True,
            )
        return id_demande

    def capturer_plus_proche(self, id_chasseur: str) -> str:
        """Bouton 'Capturer' : cible le fugitif le plus proche à portée."""
        if self.phase != PhaseJeu.CHASSE:
            raise RuntimeError("Captures possibles uniquement pendant la chasse.")
        chasseur = self.joueurs.get(id_chasseur)
        if (
            not chasseur
            or chasseur.role != Role.CHASSEUR
            or not chasseur.est_actif
            or not chasseur.position_reelle
        ):
            raise ValueError("Chasseur invalide ou sans position GPS.")

        meilleur: Optional[Tuple[float, Joueur]] = None
        for f in self.joueurs.values():
            if f.role == Role.FUGITIF and f.est_actif and not f.corrompu and f.position_reelle:
                d = chasseur.position_reelle.distance_metres(f.position_reelle)
                marge = chasseur.precision_gps_m + f.precision_gps_m
                if d <= self.config.distance_max_capture_m + marge:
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
        if (time.time() - demande.timestamp_creation) > self.config.expiration_demande_capture_sec:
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
                Role.CHASSEUR,
                f"{fugitif.nom} est passé de votre côté en secret. Ne le trahissez pas !",
                critique=True,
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
        if not j.position_reelle:
            raise RuntimeError("Position GPS indisponible.")

        now = time.time()
        attente = j.derniere_trahison_ts + self.config.cooldown_trahison_sec - now
        if attente > 0:
            raise RuntimeError(f"Trahison disponible dans {int(attente) + 1}s.")

        cibles = [
            f for f in self.joueurs.values()
            if f.role == Role.FUGITIF and f.est_actif and not f.corrompu and f.position_reelle
            and j.position_reelle.distance_metres(f.position_reelle) <= self.config.portee_trahison_m
        ]
        if not cibles:
            raise ValueError(f"Aucun fugitif dans un rayon de {int(self.config.portee_trahison_m)} m.")

        rayon = self.config.rayon_revelation_trahison_m
        for f in cibles:
            self.historique_revelations.append(
                RevelationGPS(
                    id_fugitif=f.id_joueur,
                    nom_fugitif=f.nom,
                    centre_approximatif=f.position_reelle.decaler_aleatoirement(rayon),
                    rayon_incertitude_m=rayon,
                    heure_revelation=now,
                    heure_derniere_position=f.derniere_maj_gps,
                    precision_gps_m=f.precision_gps_m,
                    gps_disponible=True,
                    est_ancienne=False,
                )
            )
        j.derniere_trahison_ts = now
        self._notifier_equipe(
            Role.CHASSEUR,
            f"Un corrompu vous signale {len(cibles)} fugitif(s) à proximité !",
            critique=True,
        )
        return f"Trahison envoyée : {len(cibles)} fugitif(s) signalé(s)."

    # --------------------------------------------------------------------------
    # BOUCLE DE TICK SERVEUR
    # --------------------------------------------------------------------------
    def tick(self, maintenant: Optional[float] = None):
        now = maintenant or time.time()
        if self.phase in (PhaseJeu.PREPARATION, PhaseJeu.EN_PAUSE, PhaseJeu.FIN):
            return

        for j in list(self.joueurs.values()):
            if j.est_actif and j.gps_actif and (now - j.derniere_maj_gps) > self.config.timeout_gps_inactif_sec:
                j.gps_actif = False
                self._notifier_joueur(j, "Signal GPS perdu ou désactivé.", critique=True)

            if (
                j.statut == StatutJoueur.DECONNECTE
                and self.config.delai_max_deconnexion_sec is not None
                and j.deconnecte_depuis_ts
                and (now - j.deconnecte_depuis_ts) >= self.config.delai_max_deconnexion_sec
            ):
                j.statut = StatutJoueur.ELIMINE
                self._verifier_conditions_victoire()
                if self.phase == PhaseJeu.FIN:
                    return

            if j.statut == StatutJoueur.AVERTI and j.debut_avertissement_ts:
                if (now - j.debut_avertissement_ts) >= DELAI_RETOUR_ZONE_SEC:
                    j.statut = StatutJoueur.ELIMINE
                    self._notifier_joueur(j, "Vous avez été éliminé (hors zone).", critique=True)
                    self._verifier_conditions_victoire()
                    if self.phase == PhaseJeu.FIN:
                        return

        if self.phase == PhaseJeu.AVANCE_FUGITIFS:
            ecoule_avance = self._temps_ecoule(self.debut_avance_ts, now)
            if (DUREE_PREPARATION_SEC - ecoule_avance) <= 60 and not self.flags_notifications.get("avance_1min"):
                self.flags_notifications["avance_1min"] = True
                self._notifier_equipe(Role.FUGITIF, "La chasse commence dans 1 minute.")

            if ecoule_avance >= DUREE_PREPARATION_SEC:
                self.phase = PhaseJeu.CHASSE
                self.debut_chasse_ts = now
                self.temps_pause_cumule = 0.0
                self._notifier_equipe(Role.CHASSEUR, "La chasse commence !", critique=True)
                self._notifier_equipe(Role.FUGITIF, "Les chasseurs démarrent la poursuite !", critique=True)

        elif self.phase == PhaseJeu.CHASSE:
            ecoule_chasse = self._temps_ecoule(self.debut_chasse_ts, now)
            temps_restant = DUREE_CHASSE_SEC - ecoule_chasse

            if temps_restant <= 600 and not self.flags_notifications.get("reste_10min"):
                self.flags_notifications["reste_10min"] = True
                self._notifier_equipe(Role.CHASSEUR, "Il reste 10 minutes.")

            if ecoule_chasse >= DUREE_CHASSE_SEC:
                self._verifier_conditions_victoire(temps_ecoule=True)
                return

            revelations_attendues = int(ecoule_chasse // INTERVALLE_REVELATION_SEC)
            if revelations_attendues > self.revelations_effectuees:
                self.revelations_effectuees = revelations_attendues
                self._generer_revelations_fugitifs(now)

            palier_suivant = self.paliers_zone_appliques + 1
            if palier_suivant <= 3:
                temps_avant_reduction = (palier_suivant * INTERVALLE_REDUCTION_SEC) - ecoule_chasse
                if temps_avant_reduction <= 120 and not self.flags_notifications.get(f"zone_2min_{palier_suivant}"):
                    self.flags_notifications[f"zone_2min_{palier_suivant}"] = True
                    self.zone.couleur = "ORANGE"
                    self._notifier_tous("La zone va rétrécir dans 2 minutes (voir le cercle en pointillés).")

                if ecoule_chasse >= (palier_suivant * INTERVALLE_REDUCTION_SEC):
                    self.paliers_zone_appliques = palier_suivant
                    self._appliquer_reduction_zone()

            if (
                not self.config.maintenir_diametre_final_100m
                and self.paliers_zone_appliques == 3
                and ecoule_chasse >= (55 * 60)
            ):
                self.paliers_zone_appliques = 4
                self._appliquer_reduction_zone()

    # --------------------------------------------------------------------------
    # VICTOIRE, FIN ANTICIPÉE & INTERFACE CLIENT FILTRÉE
    # --------------------------------------------------------------------------
    def _verifier_conditions_victoire(self, temps_ecoule: bool = False):
        if self.phase == PhaseJeu.FIN:
            return
        fugitifs_libres = [
            j for j in self.joueurs.values()
            if j.role == Role.FUGITIF and j.est_actif and not j.corrompu
        ]
        chasseurs_actifs = [
            j for j in self.joueurs.values()
            if (j.role == Role.CHASSEUR or j.corrompu) and j.est_actif
        ]
        if not fugitifs_libres:
            self._terminer_partie(
                vainqueur="Les Chasseurs",
                motif="Tous les fugitifs ont été capturés ou éliminés.",
            )
        elif not chasseurs_actifs:
            self._terminer_partie(
                vainqueur="Les Fugitifs",
                motif="Plus aucun chasseur en jeu.",
            )
        elif temps_ecoule:
            self._terminer_partie(
                vainqueur="Les Fugitifs",
                motif=f"{len(fugitifs_libres)} fugitif(s) encore libre(s) à la fin des 60 minutes.",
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

    def obtenir_etat_interface_joueur(self, id_joueur: str) -> dict:
        joueur = self.joueurs[id_joueur]
        now = time.time()

        en_pause = self.phase == PhaseJeu.EN_PAUSE
        phase_effective = self.phase_avant_pause if (en_pause and self.phase_avant_pause) else self.phase

        temps_restant = 0
        prochain_evenement = "En attente du lancement"
        if en_pause:
            prochain_evenement = "Partie en pause"
        elif self.phase == PhaseJeu.FIN:
            prochain_evenement = "Partie terminée"

        if phase_effective == PhaseJeu.AVANCE_FUGITIFS and self.debut_avance_ts:
            ecoule = self._temps_ecoule(self.debut_avance_ts, now)
            temps_restant = max(0, int(DUREE_PREPARATION_SEC - ecoule))
            if not en_pause:
                prochain_evenement = f"Début de la chasse dans {temps_restant}s"
        elif phase_effective == PhaseJeu.CHASSE and self.debut_chasse_ts:
            ecoule = self._temps_ecoule(self.debut_chasse_ts, now)
            temps_restant = max(0, int(DUREE_CHASSE_SEC - ecoule))
            if not en_pause:
                prochaine_rev = max(0, int(INTERVALLE_REVELATION_SEC - (ecoule % INTERVALLE_REVELATION_SEC)))
                prochain_evenement = f"Prochaine révélation GPS dans {prochaine_rev}s"

        camp_chasseur = joueur.role == Role.CHASSEUR or joueur.corrompu
        vrais_libres = sum(
            1 for j in self.joueurs.values()
            if j.role == Role.FUGITIF and j.est_actif and not j.corrompu
        )
        apparents = sum(
            1 for j in self.joueurs.values() if j.role == Role.FUGITIF and j.est_actif
        )
        # Les fugitifs ne doivent pas voir le compteur baisser quand un corrompu apparaît
        fugitifs_libres = vrais_libres if camp_chasseur else apparents

        trahison_attente = None
        if joueur.corrompu:
            reste = joueur.derniere_trahison_ts + self.config.cooldown_trahison_sec - now
            trahison_attente = int(reste) + 1 if reste > 0 else 0

        allies_corrompus = []
        if camp_chasseur:
            allies_corrompus = [
                {"nom": c.nom, "lat": c.position_reelle.lat, "lon": c.position_reelle.lon}
                for c in self.joueurs.values()
                if c.corrompu and c.est_actif and c.position_reelle and c.id_joueur != id_joueur
            ]

        capture_en_attente = None
        if joueur.role == Role.FUGITIF and not joueur.corrompu:
            for d in self.demandes_capture.values():
                if (
                    d.id_fugitif == id_joueur
                    and not d.validee_fugitif
                    and not d.refusee
                    and (now - d.timestamp_creation) <= self.config.expiration_demande_capture_sec
                ):
                    chasseur = self.joueurs.get(d.id_chasseur)
                    capture_en_attente = {
                        "id_demande": d.id_demande,
                        "nom_chasseur": chasseur.nom if chasseur else "Un chasseur",
                    }
                    break

        prochaine_zone = None
        if self.zone.couleur == "ORANGE" and self.zone.prochain_centre and self.zone.prochain_diametre:
            prochaine_zone = {
                "centre": self.zone.prochain_centre,
                "diametre_m": self.zone.prochain_diametre,
            }

        return {
            "haut_ecran": {
                "temps_restant_sec": temps_restant,
                "etat_partie": self.phase.value,
                "phase_code": self.phase.name,
                "prochain_evenement": prochain_evenement,
            },
            "centre_carte": {
                "position_personnelle": joueur.position_reelle,
                "zone_jeu": {
                    "centre": self.zone.centre,
                    "diametre_m": self.zone.diametre,
                    "couleur": self.zone.couleur,
                },
                "prochaine_zone": prochaine_zone,
                "corrompus_allies": allies_corrompus,
                "positions_revelees_equipe": (
                    self.historique_revelations if camp_chasseur else []
                ),
            },
            "bas_ecran": {
                "mon_role": "corrompu" if joueur.corrompu else (joueur.role.value if joueur.role else None),
                "mon_statut": joueur.statut.value,
                "nombre_fugitifs_libres": fugitifs_libres,
                "bouton_sos_actif": True,
                "trahison_attente_sec": trahison_attente,
                "capture_en_attente": capture_en_attente,
                "gagnant": self.gagnant,
                "motif_fin": self.motif_fin,
            },
        }
