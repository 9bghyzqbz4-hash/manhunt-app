import math
import random
import string
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Dict, List, Optional

# ==============================================================================
# 19 & 20. PARAMÈTRES OFFICIELS & ÉLÉMENTS CONFIGURABLES AVANT VERSION DÉFINITIVE
# ==============================================================================
TOTAL_JOUEURS = 10
NB_CHASSEURS = 4
NB_FUGITIFS = 6

DUREE_PREPARATION_SEC = 5 * 60       # 5 minutes d'avance pour les fugitifs
DUREE_CHASSE_SEC = 60 * 60           # 60 minutes de chasse officielle
INTERVALLE_REVELATION_SEC = 5 * 60   # Révélation GPS toutes les 5 minutes
INTERVALLE_REDUCTION_SEC = 15 * 60   # Réductions à 15, 30 et 45 minutes

DIAMETRE_INITIAL_M = 800.0
DIAMETRE_MINIMAL_M = 100.0
DELAI_RETOUR_ZONE_SEC = 60           # 1 minute individuelle pour revenir en zone


@dataclass
class ConfigJeu:
    """
    Section 20 : Paramètres expérimentaux isolés pour faciliter les ajustements
    après les tests terrain sans modifier le cœur du moteur.
    """
    # 1. Capture numérique : distance max et obligation de confirmation du fugitif
    distance_max_capture_m: float = 30.0
    exiger_confirmation_fugitif: bool = True
    expiration_demande_capture_sec: float = 30.0

    # 2. Précision GPS & révélations : rayon d'incertitude et filtres anti-saut GPS
    rayon_incertitude_revelation_m: float = 150.0
    marge_tolerance_zone_m: float = 10.0
    mesures_confirmatives_sortie: int = 3
    seuil_precision_gps_max_m: float = 25.0

    # 3. Déplacement de la zone : "aleatoire_valide" ou "barycentre_joueurs"
    mode_selection_centre: str = "aleatoire_valide"

    # 4. Joueurs déconnectés : délai max sans signal avant élimination (None = illimité)
    timeout_gps_inactif_sec: float = 20.0
    delai_max_deconnexion_sec: Optional[float] = 300.0  # 5 min par défaut, modifiable

    # 5. Réduction finale : True = reste à 100m jusqu'à 60 min ; False = réduction finale à 55 min
    maintenir_diametre_final_100m: bool = True

    # 6. Pause : "organisateur_uniquement" ou "tous_les_joueurs"
    droit_pause: str = "organisateur_uniquement"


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
    Gère le chronomètre maître, le filtrage GPS et la zone dynamique
    indépendamment des appareils clients.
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

        # Horodatages serveur (référence unique)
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

    # --------------------------------------------------------------------------
    # NOTIFICATIONS SYNCHRONISÉES (Section 13)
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
        for joueur in self.joueurs.values():
            if joueur.role == role:
                self._notifier_joueur(joueur, message, critique)

    def _notifier_tous(self, message: str, critique: bool = False):
        for joueur in self.joueurs.values():
            self._notifier_joueur(joueur, message, critique)

    # --------------------------------------------------------------------------
    # SALON, ÉQUIPES & GESTION RÉSEAU (Sections 2, 3, 14)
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
        if len(self.joueurs) >= TOTAL_JOUEURS:
            raise RuntimeError("Le salon est complet (10 joueurs maximum).")

        self.joueurs[id_joueur] = Joueur(id_joueur=id_joueur, nom=nom, consentement_gps=True)
        if self.organisateur_id is None:
            self.organisateur_id = id_joueur
        return f"{nom} a rejoint le salon ({len(self.joueurs)}/{TOTAL_JOUEURS})."

    def constituer_equipes(self, ids_chasseurs: List[str]):
        if self.phase != PhaseJeu.PREPARATION:
            raise RuntimeError("Impossible de modifier les équipes une fois la partie lancée.")
        if len(self.joueurs) != TOTAL_JOUEURS:
            raise ValueError("Exactement 10 joueurs doivent être présents.")
        ids_uniques = set(ids_chasseurs)
        if len(ids_uniques) != NB_CHASSEURS or not ids_uniques.issubset(self.joueurs.keys()):
            raise ValueError("Il faut sélectionner exactement 4 chasseurs valides.")

        for j_id, joueur in self.joueurs.items():
            joueur.role = Role.CHASSEUR if j_id in ids_uniques else Role.FUGITIF

    def gerer_deconnexion(self, id_joueur: str):
        joueur = self.joueurs.get(id_joueur)
        if joueur and joueur.est_actif and joueur.connecte:
            joueur.connecte = False
            joueur.deconnecte_depuis_ts = time.time()
            joueur.statut_avant_deconnexion = joueur.statut
            joueur.statut = StatutJoueur.DECONNECTE

    def gerer_reconnexion(self, id_joueur: str):
        joueur = self.joueurs.get(id_joueur)
        if joueur and joueur.statut == StatutJoueur.DECONNECTE:
            joueur.connecte = True
            joueur.deconnecte_depuis_ts = None
            joueur.statut = joueur.statut_avant_deconnexion or StatutJoueur.EN_JEU
            joueur.statut_avant_deconnexion = None

    def abandonner_partie(self, id_joueur: str):
        joueur = self.joueurs.get(id_joueur)
        if joueur and joueur.est_actif:
            joueur.statut = StatutJoueur.ABANDONNE
            self._notifier_tous(f"{joueur.nom} a abandonné la partie.")
            self._verifier_conditions_victoire()

    # --------------------------------------------------------------------------
    # SÉCURITÉ, PAUSE & ARRÊT D'URGENCE (Sections 16 & 20)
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
        self._notifier_tous(f"SOS déclenché par {joueur.nom} : {message}", critique=True)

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
            self.temps_pause_cumule += now - self.debut_pause_ts
            self.debut_pause_ts = None
            self.phase = self.phase_avant_pause
            self._notifier_tous("Reprise de la partie !", critique=True)

    def arret_urgence(self, id_demandeur: str, motif: str = "Interruption d'urgence"):
        if id_demandeur != self.organisateur_id:
            raise PermissionError("Seul l'organisateur peut déclencher l'arrêt d'urgence.")
        self._terminer_partie(vainqueur="Aucun (Arrêt d'urgence)", motif=motif)

    # --------------------------------------------------------------------------
    # LANCEMENT & TRAITEMENT GPS (Sections 4, 6, 7)
    # --------------------------------------------------------------------------
    def lancer_partie(self, id_demandeur: str):
        if id_demandeur != self.organisateur_id:
            raise PermissionError("Seul l'organisateur peut lancer la partie.")
        if self.phase != PhaseJeu.PREPARATION:
            raise RuntimeError("La partie est déjà lancée.")
        if len(self.joueurs) != TOTAL_JOUEURS or any(j.role is None for j in self.joueurs.values()):
            raise RuntimeError("Les 10 joueurs et les équipes doivent être prêts.")
        if not all(j.connecte and j.gps_actif and j.position_reelle for j in self.joueurs.values()):
            raise RuntimeError("Tous les joueurs doivent avoir un GPS et une connexion actifs.")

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
        if precision_m > self.config.seuil_precision_gps_max_m:
            return  # Mesure trop imprécise écartée (Section 6.1)

        joueur.position_reelle = coords
        joueur.precision_gps_m = precision_m
        joueur.derniere_maj_gps = time.time()

        if self.phase in (PhaseJeu.AVANCE_FUGITIFS, PhaseJeu.CHASSE) and joueur.est_actif:
            self._evaluer_presence_zone(joueur)

    def _evaluer_presence_zone(self, joueur: Joueur):
        rayon_zone = self.zone.diametre / 2.0
        rayon_autorise = rayon_zone + self.config.marge_tolerance_zone_m
        distance_centre = self.zone.centre.distance_metres(joueur.position_reelle)

        # Alerte de proximité (sans répétition tant que le joueur reste dans la bande tampon)
        if (rayon_zone - 25.0) <= distance_centre <= rayon_zone and joueur.statut == StatutJoueur.EN_JEU:
            if not joueur.avertissement_proximite_envoye:
                joueur.avertissement_proximite_envoye = True
                self._notifier_joueur(joueur, "Attention : vous êtes proche de la limite de la zone.")
        elif distance_centre < (rayon_zone - 35.0):
            joueur.avertissement_proximite_envoye = False

        # Franchissement de la limite extérieure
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
    # ZONE DYNAMIQUE (Sections 5 & 20)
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
    # RÉVÉLATIONS GPS & CAPTURE NUMÉRIQUE (Sections 8, 9 & 20)
    # --------------------------------------------------------------------------
    def _generer_revelations_fugitifs(self, maintenant: float):
        for rev in self.historique_revelations:
            rev.est_ancienne = True

        for j in self.joueurs.values():
            if j.role == Role.FUGITIF and j.est_actif and j.position_reelle:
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
        if not fugitif or fugitif.role != Role.FUGITIF or not fugitif.est_actif:
            raise ValueError("Fugitif invalide.")
        if not chasseur.position_reelle or not fugitif.position_reelle:
            raise RuntimeError("Positions GPS indisponibles.")

        distance = chasseur.position_reelle.distance_metres(fugitif.position_reelle)
        marge_gps = chasseur.precision_gps_m + fugitif.precision_gps_m
        if distance > (self.config.distance_max_capture_m + marge_gps):
            raise ValueError(f"Distance trop élevée pour capturer ({round(distance, 1)} m).")

        id_demande = str(uuid.uuid4())
        demande = DemandeCapture(
            id_demande=id_demande,
            id_chasseur=id_chasseur,
            id_fugitif=id_fugitif,
            timestamp_creation=time.time(),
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

    def confirmer_capture_fugitif(self, id_demande: str, id_fugitif: str, accepte: bool):
        demande = self.demandes_capture.get(id_demande)
        if not demande or demande.id_fugitif != id_fugitif:
            raise ValueError("Demande de capture introuvable.")
        if (time.time() - demande.timestamp_creation) > self.config.expiration_demande_capture_sec:
            raise TimeoutError("La demande de capture a expiré.")

        if accepte:
            demande.validee_fugitif = True
            self._finaliser_capture(self.joueurs[id_fugitif])
        else:
            chasseur = self.joueurs[demande.id_chasseur]
            self._notifier_joueur(chasseur, "Capture contestée par le fugitif.")

    def _finaliser_capture(self, fugitif: Joueur):
        fugitif.statut = StatutJoueur.CAPTURE
        self._notifier_joueur(fugitif, "Vous avez été capturé.", critique=True)
        self._notifier_equipe(Role.CHASSEUR, f"Un fugitif a été capturé ({fugitif.nom}).")
        self._verifier_conditions_victoire()

    # --------------------------------------------------------------------------
    # BOUCLE DE TICK SERVEUR (Sections 11, 12, 18)
    # --------------------------------------------------------------------------
    def tick(self, maintenant: Optional[float] = None):
        now = maintenant or time.time()
        if self.phase in (PhaseJeu.PREPARATION, PhaseJeu.EN_PAUSE, PhaseJeu.FIN):
            return

        # Surveillance GPS inactif et déconnexions prolongées (Sections 14 & 20)
        for j in self.joueurs.values():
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

        # Phase 2 : Avance des fugitifs (5 min)
        if self.phase == PhaseJeu.AVANCE_FUGITIFS:
            ecoule_avance = (now - self.debut_avance_ts) - self.temps_pause_cumule
            if (DUREE_PREPARATION_SEC - ecoule_avance) <= 60 and not self.flags_notifications.get("avance_1min"):
                self.flags_notifications["avance_1min"] = True
                self._notifier_equipe(Role.FUGITIF, "La chasse commence dans 1 minute.")

            if ecoule_avance >= DUREE_PREPARATION_SEC:
                self.phase = PhaseJeu.CHASSE
                self.debut_chasse_ts = now
                self.temps_pause_cumule = 0.0
                self._notifier_equipe(Role.CHASSEUR, "La chasse commence !", critique=True)
                self._notifier_equipe(Role.FUGITIF, "Les chasseurs démarrent la poursuite !", critique=True)

        # Phase 3 : Chasse officielle (60 min)
        elif self.phase == PhaseJeu.CHASSE:
            ecoule_chasse = (now - self.debut_chasse_ts) - self.temps_pause_cumule
            temps_restant = DUREE_CHASSE_SEC - ecoule_chasse

            # 1. Expiration du délai individuel de 60s hors zone
            for j in self.joueurs.values():
                if j.statut == StatutJoueur.AVERTI and j.debut_avertissement_ts:
                    if (now - j.debut_avertissement_ts) >= DELAI_RETOUR_ZONE_SEC:
                        j.statut = StatutJoueur.ELIMINE
                        self._notifier_joueur(j, "Vous avez été éliminé (hors zone).", critique=True)
                        self._verifier_conditions_victoire()
                        if self.phase == PhaseJeu.FIN:
                            return

            # 2. Alerte 10 minutes restantes
            if temps_restant <= 600 and not self.flags_notifications.get("reste_10min"):
                self.flags_notifications["reste_10min"] = True
                self._notifier_equipe(Role.CHASSEUR, "Il reste 10 minutes.")

            # 3. Fin des 60 minutes -> Victoire des fugitifs s'il en reste au moins 1 libre
            if ecoule_chasse >= DUREE_CHASSE_SEC:
                self._verifier_conditions_victoire(temps_ecoule=True)
                return

            # 4. Révélations GPS toutes les 5 minutes de jeu effectif (5, 10, 15... 55 min)
            revelations_attendues = int(ecoule_chasse // INTERVALLE_REVELATION_SEC)
            if revelations_attendues > self.revelations_effectuees:
                self.revelations_effectuees = revelations_attendues
                self._generer_revelations_fugitifs(now)

            # 5. Rétrécissement de la zone à 15, 30 et 45 minutes
            palier_suivant = self.paliers_zone_appliques + 1
            if palier_suivant <= 3:
                temps_avant_reduction = (palier_suivant * INTERVALLE_REDUCTION_SEC) - ecoule_chasse
                if temps_avant_reduction <= 120 and not self.flags_notifications.get(f"zone_2min_{palier_suivant}"):
                    self.flags_notifications[f"zone_2min_{palier_suivant}"] = True
                    self.zone.couleur = "ORANGE"
                    self._notifier_tous("La zone va rétrécir dans 2 minutes.")

                if ecoule_chasse >= (palier_suivant * INTERVALLE_REDUCTION_SEC):
                    self.paliers_zone_appliques = palier_suivant
                    self._appliquer_reduction_zone()

            # Option Section 20 : réduction finale à 55 min si 100m n'est pas maintenu
            if (
                not self.config.maintenir_diametre_final_100m
                and self.paliers_zone_appliques == 3
                and ecoule_chasse >= (55 * 60)
            ):
                self.paliers_zone_appliques = 4
                self._appliquer_reduction_zone()

    # --------------------------------------------------------------------------
    # VICTOIRE, FIN ANTICIPÉE & INTERFACE CLIENT FILTRÉE (Sections 11, 16, 17, 18)
    # --------------------------------------------------------------------------
    def _verifier_conditions_victoire(self, temps_ecoule: bool = False):
        if self.phase == PhaseJeu.FIN:
            return
        fugitifs_libres = [
            j for j in self.joueurs.values()
            if j.role == Role.FUGITIF and j.est_actif
        ]
        if not fugitifs_libres:
            self._terminer_partie(
                vainqueur="Les Chasseurs",
                motif="Tous les fugitifs ont été capturés ou éliminés.",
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
        self._notifier_tous(f"Fin de partie — Vainqueurs : {vainqueur} ({motif})", critique=True)
        for j in self.joueurs.values():
            j.position_reelle = None
        self.historique_revelations.clear()

    def obtenir_etat_interface_joueur(self, id_joueur: str) -> dict:
        """Retourne une vue strictement filtrée adaptée à l'écran mobile du joueur."""
        joueur = self.joueurs[id_joueur]
        now = time.time()

        temps_restant = 0
        prochain_evenement = "En attente du lancement"
        if self.phase == PhaseJeu.AVANCE_FUGITIFS and self.debut_avance_ts:
            ecoule = (now - self.debut_avance_ts) - self.temps_pause_cumule
            temps_restant = max(0, int(DUREE_PREPARATION_SEC - ecoule))
            prochain_evenement = f"Début de la chasse dans {temps_restant}s"
        elif self.phase == PhaseJeu.CHASSE and self.debut_chasse_ts:
            ecoule = (now - self.debut_chasse_ts) - self.temps_pause_cumule
            temps_restant = max(0, int(DUREE_CHASSE_SEC - ecoule))
            prochaine_rev = max(0, int(INTERVALLE_REVELATION_SEC - (ecoule % INTERVALLE_REVELATION_SEC)))
            prochain_evenement = f"Prochaine révélation GPS dans {prochaine_rev}s"

        fugitifs_libres = sum(
            1 for j in self.joueurs.values() if j.role == Role.FUGITIF and j.est_actif
        )

        return {
            "haut_ecran": {
                "temps_restant_sec": temps_restant,
                "etat_partie": self.phase.value,
                "prochain_evenement": prochain_evenement,
            },
            "centre_carte": {
                "position_personnelle": joueur.position_reelle,
                "zone_jeu": {
                    "centre": self.zone.centre,
                    "diametre_m": self.zone.diametre,
                    "couleur": self.zone.couleur,
                },
                "positions_revelees_equipe": (
                    self.historique_revelations if joueur.role == Role.CHASSEUR else []
                ),
            },
            "bas_ecran": {
                "mon_role": joueur.role.value if joueur.role else None,
                "mon_statut": joueur.statut.value,
                "nombre_fugitifs_libres": fugitifs_libres,
                "bouton_sos_actif": True,
            },
        }
