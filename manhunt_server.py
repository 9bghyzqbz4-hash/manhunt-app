from dataclasses import dataclass, field
from enum import Enum
import math
import random
import string
import time
from typing import Dict, List, Optional, Tuple


class Equipe(str, Enum):
    FUGITIF = "FUGITIF"
    CHASSEUR = "CHASSEUR"


class StatutJoueur(str, Enum):
    ACTIF = "ACTIF"
    CAPTURE = "CAPTURE"
    ABANDON = "ABANDON"
    DECONNECTE = "DECONNECTE"


class PhaseJeu(str, Enum):
    PREPARATION = "PREPARATION"
    DISPERSION_FUGITIFS = "DISPERSION_FUGITIFS"
    TRAQUE = "TRAQUE"
    TERMINEE = "TERMINEE"


@dataclass
class Coordonnees:
    lat: float
    lon: float


@dataclass
class ConfigPartie:
    duree_totale_sec: int = 60 * 60
    duree_dispersion_sec: int = 5 * 60
    intervalle_revelation_sec: int = 5 * 60
    delai_avant_retraction_sec: int = 20 * 60
    intervalle_retraction_sec: int = 10 * 60
    reduction_diametre_m: float = 200.0
    diametre_minimal_m: float = 400.0
    avertissement_retraction_sec: int = 60
    delai_alerte_hors_zone_sec: int = 30
    rayon_incertitude_revelation_m: float = 75.0
    distance_base_capture_m: float = 30.0
    tolerance_gps_capture_max_m: float = 20.0
    fraicheur_gps_max_sec: float = 15.0
    delai_confirmation_capture_sec: int = 20
    seuil_precision_gps_max_m: float = 40.0


def calculer_distance_metres(p1: Coordonnees, p2: Coordonnees) -> float:
    rayon_terre = 6371000.0
    phi1 = math.radians(p1.lat)
    phi2 = math.radians(p2.lat)
    dphi = math.radians(p2.lat - p1.lat)
    dlambda = math.radians(p2.lon - p1.lon)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    )
    return 2.0 * rayon_terre * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def deplacer_coordonnees(centre: Coordonnees, distance_m: float, angle_rad: float) -> Coordonnees:
    rayon_terre = 6371000.0
    d_lat = (distance_m * math.cos(angle_rad)) / rayon_terre
    d_lon = (distance_m * math.sin(angle_rad)) / (
        rayon_terre * math.cos(math.radians(centre.lat))
    )
    return Coordonnees(
        lat=centre.lat + math.degrees(d_lat),
        lon=centre.lon + math.degrees(d_lon),
    )


@dataclass
class NotificationJoueur:
    message: str
    critique: bool = False
    horodatage: float = field(default_factory=time.time)


@dataclass
class PositionRevelee:
    id_revelation: str
    id_fugitif: str
    nom_fugitif: str
    centre_approximatif: Coordonnees
    rayon_incertitude_m: float
    horodatage: float
    est_ancienne: bool = False


@dataclass
class DemandeCapture:
    id_demande: str
    id_chasseur: str
    nom_chasseur: str
    id_fugitif: str
    nom_fugitif: str
    distance_m: float
    horodatage: float
    expire_ts: float


@dataclass
class Joueur:
    id_joueur: str
    nom: str
    equipe: Equipe = Equipe.FUGITIF
    statut: StatutJoueur = StatutJoueur.ACTIF
    pret: bool = False
    position_reelle: Optional[Coordonnees] = None
    derniere_maj_gps: float = 0.0
    precision_gps_m: float = 999.0
    gps_actif: bool = False
    consentement_gps: bool = False
    hors_zone_depuis: Optional[float] = None
    alerte_hors_zone_envoyee: bool = False
    deconnecte_depuis: Optional[float] = None
    distance_parcourue_m: float = 0.0
    captures_effectuees: int = 0
    capture_ts: Optional[float] = None
    notifications: List[NotificationJoueur] = field(default_factory=list)
    nb_notifs_envoyees: int = 0

    @property
    def est_actif(self) -> bool:
        return self.statut == StatutJoueur.ACTIF

    def gps_valide(self, maintenant: float, config: ConfigPartie) -> bool:
        if not self.position_reelle or not self.gps_actif:
            return False
        if (maintenant - self.derniere_maj_gps) > config.fraicheur_gps_max_sec:
            return False
        return 0 < self.precision_gps_m <= config.seuil_precision_gps_max_m


@dataclass
class ZoneDeJeu:
    centre: Coordonnees
    diametre_m: float = 2000.0
    couleur_bordure: str = "VERT"


class PartieManhunt:
    def __init__(
        self,
        centre_initial: Coordonnees,
        points_valides_carte: List[Coordonnees],
        config: Optional[ConfigPartie] = None,
    ):
        self.config = config or ConfigPartie()
        self.id_partie = self._generer_code(8)
        self.code_participation = self._generer_code(6)
        self.zone = ZoneDeJeu(centre=centre_initial, diametre_m=2000.0)
        self.points_valides_carte = points_valides_carte
        self.phase = PhaseJeu.PREPARATION
        self.organisateur_id: Optional[str] = None
        self.joueurs: Dict[str, Joueur] = {}
        self.historique_revelations: List[PositionRevelee] = []
        self.captures_en_attente: Dict[str, DemandeCapture] = {}
        self.historique_captures: List[Dict] = []
        self.debut_partie_ts: Optional[float] = None
        self.fin_partie_ts: Optional[float] = None
        self.debut_traque_ts: Optional[float] = None
        self.prochaine_revelation_ts: Optional[float] = None
        self.prochaine_retraction_ts: Optional[float] = None
        self.vainqueur: Optional[str] = None

    @staticmethod
    def _generer_code(longueur: int) -> str:
        caracteres = string.ascii_uppercase + string.digits
        return "".join(random.choice(caracteres) for _ in range(longueur))

    def notifier_joueur(self, id_joueur: str, message: str, critique: bool = False):
        j = self.joueurs.get(id_joueur)
        if j:
            j.notifications.append(NotificationJoueur(message=message, critique=critique))

    def notifier_tous(self, message: str, critique: bool = False):
        for id_j in self.joueurs:
            self.notifier_joueur(id_j, message, critique)

    def recuperer_notifications(self, id_joueur: str) -> Tuple[List[Dict], int]:
        j = self.joueurs.get(id_joueur)
        if not j:
            return [], 0
        debut = j.nb_notifs_envoyees
        nouvelles = j.notifications[debut : debut + 5]
        prochain_index = debut + len(nouvelles)
        return [
            {"message": n.message, "critique": n.critique}
            for n in nouvelles
        ], prochain_index

    def marquer_notifications_envoyees(self, id_joueur: str, index: int):
        j = self.joueurs.get(id_joueur)
        if j and index > j.nb_notifs_envoyees:
            j.nb_notifs_envoyees = index

    def rejoindre_salon(
        self, id_joueur: str, nom: str, code_saisi: str, consentement_gps: bool
    ) -> str:
        if code_saisi.strip().upper() != self.code_participation:
            raise ValueError("Code de partie invalide.")
        if not consentement_gps:
            raise PermissionError("Le partage GPS est obligatoire.")
        if len(self.joueurs) >= 20:
            raise RuntimeError("La partie est complète (20 joueurs max).")

        equipe_auto = Equipe.FUGITIF
        if len(self.joueurs) == 0:
            equipe_auto = Equipe.CHASSEUR

        joueur = Joueur(
            id_joueur=id_joueur,
            nom=nom.strip(),
            equipe=equipe_auto,
            consentement_gps=True,
        )
        self.joueurs[id_joueur] = joueur
        if self.organisateur_id is None:
            self.organisateur_id = id_joueur
        return f"Bienvenue {joueur.nom} !"

    def basculer_pret(self, id_joueur: str):
        j = self.joueurs.get(id_joueur)
        if j and self.phase == PhaseJeu.PREPARATION:
            j.pret = not j.pret

    def changer_equipe_joueur(self, id_admin: str, id_cible: str):
        if id_admin != self.organisateur_id or self.phase != PhaseJeu.PREPARATION:
            return
        j = self.joueurs.get(id_cible)
        if j:
            j.equipe = Equipe.CHASSEUR if j.equipe == Equipe.FUGITIF else Equipe.FUGITIF

    def melanger_equipes(self, id_admin: str):
        if id_admin != self.organisateur_id or self.phase != PhaseJeu.PREPARATION:
            return
        ids = list(self.joueurs.keys())
        if len(ids) < 2:
            return
        random.shuffle(ids)
        nb_chasseurs = max(1, round(len(ids) * 0.35))
        nb_chasseurs = min(nb_chasseurs, len(ids) - 1)
        for i, id_j in enumerate(ids):
            self.joueurs[id_j].equipe = (
                Equipe.CHASSEUR if i < nb_chasseurs else Equipe.FUGITIF
            )

    def peut_lancer(self) -> Tuple[bool, str]:
        if self.phase != PhaseJeu.PREPARATION:
            return False, "Partie déjà en cours."
        if len(self.joueurs) < 2:
            return False, "Il faut au moins 2 joueurs."
        chasseurs = [j for j in self.joueurs.values() if j.equipe == Equipe.CHASSEUR]
        fugitifs = [j for j in self.joueurs.values() if j.equipe == Equipe.FUGITIF]
        if not chasseurs or not fugitifs:
            return False, "Il faut au moins 1 Chasseur et 1 Fugitif."
        non_prets = [j.nom for j in self.joueurs.values() if not j.pret]
        if non_prets:
            return False, f"En attente de : {', '.join(non_prets)}"
        maintenant = time.time()
        sans_gps = [
            j.nom for j in self.joueurs.values() if not j.gps_valide(maintenant, self.config)
        ]
        if sans_gps:
            return False, f"GPS imprécis ou manquant pour : {', '.join(sans_gps)}"
        return True, "Prêt à lancer"

    def lancer_partie(self, id_demandeur: str):
        if id_demandeur != self.organisateur_id:
            raise PermissionError("Seul l'organisateur peut lancer la partie.")
        ok, raison = self.peut_lancer()
        if not ok:
            raise RuntimeError(raison)

        positions_dispo = [
            j.position_reelle for j in self.joueurs.values() if j.position_reelle is not None
        ]
        if positions_dispo:
            lat_moy = sum(p.lat for p in positions_dispo) / len(positions_dispo)
            lon_moy = sum(p.lon for p in positions_dispo) / len(positions_dispo)
            self.zone.centre = Coordonnees(lat_moy, lon_moy)
            self.points_valides_carte = [
                deplacer_coordonnees(
                    self.zone.centre,
                    random.uniform(50, 250),
                    random.uniform(0, 2 * math.pi),
                )
                for _ in range(12)
            ]

        maintenant = time.time()
        self.debut_partie_ts = maintenant
        self.phase = PhaseJeu.DISPERSION_FUGITIFS
        self.debut_traque_ts = maintenant + self.config.duree_dispersion_sec
        self.prochaine_revelation_ts = self.debut_traque_ts + self.config.intervalle_revelation_sec
        self.prochaine_retraction_ts = self.debut_traque_ts + self.config.delai_avant_retraction_sec
        self.notifier_tous("Partie lancée ! Les fugitifs ont 5 minutes pour se disperser.", critique=True)

    def recevoir_position_gps(
        self,
        id_joueur: str,
        coords: Coordonnees,
        precision_m: float,
    ):
        joueur = self.joueurs.get(id_joueur)
        if not joueur or not joueur.consentement_gps:
            return

        valeurs = (coords.lat, coords.lon, precision_m)
        if not all(math.isfinite(v) for v in valeurs):
            return
        if not (-90 <= coords.lat <= 90):
            return
        if not (-180 <= coords.lon <= 180):
            return
        if not (0 < precision_m <= self.config.seuil_precision_gps_max_m):
            return

        if (
            self.phase in (PhaseJeu.DISPERSION_FUGITIFS, PhaseJeu.TRAQUE)
            and joueur.position_reelle is not None
        ):
            pas_m = calculer_distance_metres(joueur.position_reelle, coords)
            if 1.5 <= pas_m <= 150.0:
                joueur.distance_parcourue_m += pas_m

        joueur.position_reelle = coords
        joueur.precision_gps_m = precision_m
        joueur.gps_actif = True
        joueur.derniere_maj_gps = time.time()

        if self.phase == PhaseJeu.PREPARATION:
            positions = [
                j.position_reelle
                for j in self.joueurs.values()
                if j.position_reelle
            ]
            if positions:
                self.zone.centre = Coordonnees(
                    lat=sum(p.lat for p in positions) / len(positions),
                    lon=sum(p.lon for p in positions) / len(positions),
                )

        if self.phase in (
            PhaseJeu.DISPERSION_FUGITIFS,
            PhaseJeu.TRAQUE,
        ) and joueur.est_actif:
            self._evaluer_presence_zone(joueur)

        if joueur.statut == StatutJoueur.DECONNECTE:
            self.gerer_reconnexion(id_joueur)

    def _evaluer_presence_zone(self, joueur: Joueur):
        if not joueur.position_reelle:
            return
        maintenant = time.time()
        rayon_zone = self.zone.diametre_m / 2.0
        dist = calculer_distance_metres(self.zone.centre, joueur.position_reelle)
        if dist > rayon_zone:
            if joueur.hors_zone_depuis is None:
                joueur.hors_zone_depuis = maintenant
            elif (
                maintenant - joueur.hors_zone_depuis >= self.config.delai_alerte_hors_zone_sec
                and not joueur.alerte_hors_zone_envoyee
            ):
                joueur.alerte_hors_zone_envoyee = True
                self.notifier_tous(f"Alerte : {joueur.nom} est sorti de la zone de jeu !", critique=True)
        else:
            joueur.hors_zone_depuis = None
            joueur.alerte_hors_zone_envoyee = False

    def _generer_position_approximative(self, pos_reelle: Coordonnees) -> Coordonnees:
        angle = random.uniform(0.0, 2.0 * math.pi)
        decalage = random.uniform(15.0, self.config.rayon_incertitude_revelation_m * 0.8)
        candidat = deplacer_coordonnees(pos_reelle, decalage, angle)
        if not self.points_valides_carte:
            return candidat
        return min(
            self.points_valides_carte,
            key=lambda p: calculer_distance_metres(candidat, p),
        )

    def reveler_positions_fugitifs(self):
        maintenant = time.time()
        for rev in self.historique_revelations:
            rev.est_ancienne = True

        for j in self.joueurs.values():
            if (
                j.equipe == Equipe.FUGITIF
                and j.est_actif
                and j.position_reelle
            ):
                centre_approx = self._generer_position_approximative(j.position_reelle)
                self.historique_revelations.append(
                    PositionRevelee(
                        id_revelation=self._generer_code(6),
                        id_fugitif=j.id_joueur,
                        nom_fugitif=j.nom,
                        centre_approximatif=centre_approx,
                        rayon_incertitude_m=self.config.rayon_incertitude_revelation_m,
                        horodatage=maintenant,
                        est_ancienne=False,
                    )
                )
        # Garder les 2 dernières vagues de révélations maximum
        self.historique_revelations = self.historique_revelations[-20:]
        self.notifier_tous("Nouvelle révélation GPS des fugitifs !", critique=False)

    def demander_capture(self, id_chasseur: str, id_fugitif: str):
        if self.phase != PhaseJeu.TRAQUE:
            raise RuntimeError("Les captures ne sont actives que pendant la phase de TRAQUE.")
        chasseur = self.joueurs.get(id_chasseur)
        fugitif = self.joueurs.get(id_fugitif)
        if not chasseur or chasseur.equipe != Equipe.CHASSEUR or not chasseur.est_actif:
            raise PermissionError("Seul un chasseur actif peut capturer.")
        if not fugitif or fugitif.equipe != Equipe.FUGITIF or not fugitif.est_actif:
            raise ValueError("Ce fugitif n'est plus en jeu.")

        maintenant = time.time()
        if not chasseur.gps_valide(maintenant, self.config) or not fugitif.gps_valide(maintenant, self.config):
            raise RuntimeError("Signal GPS trop ancien ou imprécis pour valider la capture.")

        dist = calculer_distance_metres(chasseur.position_reelle, fugitif.position_reelle)
        tolerance_plafonnee = min(
            (chasseur.precision_gps_m + fugitif.precision_gps_m) / 2.0,
            self.config.tolerance_gps_capture_max_m,
        )
        seuil_max = self.config.distance_base_capture_m + tolerance_plafonnee

        if dist > seuil_max:
            raise ValueError(
                f"Trop loin ({dist:.0f} m). Rapproche-toi à moins de {seuil_max:.0f} m."
            )

        demande = DemandeCapture(
            id_demande=self._generer_code(6),
            id_chasseur=chasseur.id_joueur,
            nom_chasseur=chasseur.nom,
            id_fugitif=fugitif.id_joueur,
            nom_fugitif=fugitif.nom,
            distance_m=round(dist, 1),
            horodatage=maintenant,
            expire_ts=maintenant + self.config.delai_confirmation_capture_sec,
        )
        self.captures_en_attente[fugitif.id_joueur] = demande
        self.notifier_joueur(
            fugitif.id_joueur,
            f"{chasseur.nom} déclare t'avoir capturé ({dist:.0f} m) ! Confirme sous 20s.",
            critique=True,
        )
        self.notifier_joueur(
            chasseur.id_joueur,
            f"Demande envoyée à {fugitif.nom} ({dist:.0f} m). Confirmation en cours...",
        )

    def confirmer_capture(self, id_fugitif: str, automatique: bool = False):
        demande = self.captures_en_attente.pop(id_fugitif, None)
        if not demande:
            return
        fugitif = self.joueurs.get(id_fugitif)
        chasseur = self.joueurs.get(demande.id_chasseur)
        if not fugitif or not fugitif.est_actif:
            return

        maintenant = time.time()
        fugitif.statut = StatutJoueur.CAPTURE
        fugitif.capture_ts = maintenant
        if chasseur:
            chasseur.captures_effectuees += 1

        self.historique_captures.append({
            "chasseur": demande.nom_chasseur,
            "fugitif": demande.nom_fugitif,
            "distance_m": demande.distance_m,
            "horodatage": maintenant,
            "automatique": automatique,
        })
        self.notifier_tous(
            f"CAPTURE ! {demande.nom_fugitif} a été attrapé par {demande.nom_chasseur} !",
            critique=True,
        )
        self._verifier_conditions_victoire()

    def _gerer_retraction_zone(self, maintenant: float):
        if (
            self.prochaine_retraction_ts is None
            or self.zone.diametre_m <= self.config.diametre_minimal_m
        ):
            self.zone.couleur_bordure = "VERT"
            return
        restant = self.prochaine_retraction_ts - maintenant
        if 0 < restant <= self.config.avertissement_retraction_sec:
            self.zone.couleur_bordure = "ORANGE"
        elif restant <= 0:
            self.zone.diametre_m = max(
                self.config.diametre_minimal_m,
                self.zone.diametre_m - self.config.reduction_diametre_m,
            )
            self.zone.couleur_bordure = "VERT"
            self.prochaine_retraction_ts = (
                maintenant + self.config.intervalle_retraction_sec
                if self.zone.diametre_m > self.config.diametre_minimal_m
                else None
            )
            self.notifier_tous(f"Zone réduite à {self.zone.diametre_m:.0f} m de diamètre !", critique=True)

    def declencher_sos(self, id_joueur: str, message_optionnel: str = "Urgence"):
        joueur = self.joueurs.get(id_joueur)
        if joueur:
            self.notifier_tous(f"ALERTE SOS de {joueur.nom} : {message_optionnel}", critique=True)

    def abandonner_partie(self, id_joueur: str):
        joueur = self.joueurs.get(id_joueur)
        if joueur and joueur.est_actif:
            joueur.statut = StatutJoueur.ABANDON
            joueur.capture_ts = time.time()
            self.notifier_tous(f"{joueur.nom} a abandonné la partie.")
            self._verifier_conditions_victoire()

    def gerer_deconnexion(self, id_joueur: str):
        joueur = self.joueurs.get(id_joueur)
        if joueur and joueur.statut == StatutJoueur.ACTIF:
            joueur.statut = StatutJoueur.DECONNECTE
            joueur.deconnecte_depuis = time.time()

    def gerer_reconnexion(self, id_joueur: str):
        joueur = self.joueurs.get(id_joueur)
        if joueur and joueur.statut == StatutJoueur.DECONNECTE:
            joueur.statut = StatutJoueur.ACTIF
            joueur.deconnecte_depuis = None

    def _verifier_conditions_victoire(self):
        if self.phase == PhaseJeu.TERMINEE:
            return
        fugitifs_libres = [
            j
            for j in self.joueurs.values()
            if j.equipe == Equipe.FUGITIF
            and j.statut in (StatutJoueur.ACTIF, StatutJoueur.DECONNECTE)
        ]
        if len(fugitifs_libres) == 0 and len(self.joueurs) >= 2:
            self.phase = PhaseJeu.TERMINEE
            self.fin_partie_ts = time.time()
            self.vainqueur = "CHASSEURS"
            self.notifier_tous("FIN DE PARTIE ! Victoire des Chasseurs !", critique=True)

    def tick(self):
        maintenant = time.time()
        if self.phase in (PhaseJeu.PREPARATION, PhaseJeu.TERMINEE):
            return

        # Expiration des confirmations de capture -> validation automatique
        for id_fug, demande in list(self.captures_en_attente.items()):
            if maintenant >= demande.expire_ts:
                self.confirmer_capture(id_fug, automatique=True)

        if self.debut_partie_ts and (maintenant - self.debut_partie_ts >= self.config.duree_totale_sec):
            self.phase = PhaseJeu.TERMINEE
            self.fin_partie_ts = maintenant
            self.vainqueur = "FUGITIFS"
            self.notifier_tous("TEMPS ÉCOULÉ ! Victoire des Fugitifs !", critique=True)
            return

        if self.phase == PhaseJeu.DISPERSION_FUGITIFS:
            if self.debut_traque_ts and maintenant >= self.debut_traque_ts:
                self.phase = PhaseJeu.TRAQUE
                self.reveler_positions_fugitifs()

        if self.phase == PhaseJeu.TRAQUE:
            if self.prochaine_revelation_ts and maintenant >= self.prochaine_revelation_ts:
                self.reveler_positions_fugitifs()
                self.prochaine_revelation_ts = maintenant + self.config.intervalle_revelation_sec
            self._gerer_retraction_zone(maintenant)

        self._verifier_conditions_victoire()

    def _calculer_statistiques_fin(self) -> Dict:
        fin_ref = self.fin_partie_ts or time.time()
        debut_ref = self.debut_partie_ts or fin_ref

        stats_joueurs = []
        for j in self.joueurs.values():
            survie_sec = 0
            if j.equipe == Equipe.FUGITIF:
                fin_survie = j.capture_ts or fin_ref
                survie_sec = max(0, int(fin_survie - debut_ref))
            stats_joueurs.append({
                "nom": j.nom,
                "equipe": j.equipe.value,
                "statut": j.statut.value,
                "distance_km": round(j.distance_parcourue_m / 1000.0, 2),
                "captures": j.captures_effectuees,
                "survie_sec": survie_sec,
            })

        marathonien = max(stats_joueurs, key=lambda x: x["distance_km"], default=None)
        meilleur_chasseur = max(
            [s for s in stats_joueurs if s["equipe"] == Equipe.CHASSEUR],
            key=lambda x: x["captures"],
            default=None,
        )

        return {
            "vainqueur": self.vainqueur or "-",
            "total_captures": len(self.historique_captures),
            "marathonien": marathonien["nom"] if marathonien else "-",
            "marathonien_km": marathonien["distance_km"] if marathonien else 0,
            "meilleur_chasseur": meilleur_chasseur["nom"] if meilleur_chasseur else "-",
            "joueurs": stats_joueurs,
        }

    def obtenir_etat_interface_joueur(self, id_joueur: str) -> Dict:
        maintenant = time.time()
        joueur = self.joueurs[id_joueur]
        camp_chasseur = joueur.equipe == Equipe.CHASSEUR

        temps_restant_sec = self.config.duree_totale_sec
        if self.debut_partie_ts:
            temps_restant_sec = max(
                0, int(self.config.duree_totale_sec - (maintenant - self.debut_partie_ts))
            )

        prochain_evt = "En attente"
        if self.phase == PhaseJeu.DISPERSION_FUGITIFS and self.debut_traque_ts:
            prochain_evt = f"Traque dans {max(0, int(self.debut_traque_ts - maintenant))}s"
        elif self.phase == PhaseJeu.TRAQUE:
            infos = []
            if self.prochaine_revelation_ts:
                infos.append(f"Ping: {max(0, int(self.prochaine_revelation_ts - maintenant))}s")
            if self.prochaine_retraction_ts:
                infos.append(f"Zone: {max(0, int(self.prochaine_retraction_ts - maintenant))}s")
            prochain_evt = " | ".join(infos) if infos else "Traque active"

        positions_allies = []
        for j in self.joueurs.values():
            if j.id_joueur != id_joueur and j.equipe == joueur.equipe and j.position_reelle:
                positions_allies.append({
                    "id": j.id_joueur,
                    "nom": j.nom,
                    "equipe": j.equipe.value,
                    "coords": j.position_reelle,
                })

        # Liste des fugitifs proches capturables pour un chasseur
        cibles_capturables = []
        if camp_chasseur and joueur.est_actif and joueur.position_reelle and self.phase == PhaseJeu.TRAQUE:
            for j in self.joueurs.values():
                if j.equipe == Equipe.FUGITIF and j.est_actif and j.position_reelle:
                    d = calculer_distance_metres(joueur.position_reelle, j.position_reelle)
                    if d <= 80.0:
                        cibles_capturables.append({
                            "id": j.id_joueur,
                            "nom": j.nom,
                            "distance_m": round(d),
                        })

        # Demande de capture en cours sur ce joueur (si fugitif)
        demande_capture = None
        if id_joueur in self.captures_en_attente:
            dc = self.captures_en_attente[id_joueur]
            demande_capture = {
                "nom_chasseur": dc.nom_chasseur,
                "distance_m": dc.distance_m,
                "secondes_restantes": max(0, int(dc.expire_ts - maintenant)),
            }

        # Liste complète pour le salon d'attente et le mini-panneau actifs
        salon_joueurs = []
        for j in self.joueurs.values():
            salon_joueurs.append({
                "id": j.id_joueur,
                "nom": j.nom,
                "equipe": j.equipe.value,
                "statut": j.statut.value,
                "pret": j.pret,
                "gps_ok": j.gps_valide(maintenant, self.config),
                "precision_m": round(j.precision_gps_m) if j.gps_actif else None,
            })

        peut_lancer, raison_lancement = self.peut_lancer()

        fugitifs_libres = sum(
            1
            for j in self.joueurs.values()
            if j.equipe == Equipe.FUGITIF
            and j.statut in (StatutJoueur.ACTIF, StatutJoueur.DECONNECTE)
        )

        return {
            "haut_ecran": {
                "temps_restant_sec": temps_restant_sec,
                "phase": self.phase.value,
                "etat_partie": f"Phase : {self.phase.value}",
                "prochain_evenement": prochain_evt,
            },
            "centre_carte": {
                "zone_jeu": {
                    "centre": self.zone.centre,
                    "diametre_m": self.zone.diametre_m,
                    "couleur": self.zone.couleur_bordure,
                },
                "position_personnelle": joueur.position_reelle,
                "gps_valide": joueur.gps_valide(maintenant, self.config),
                "positions_allies": positions_allies,
                "positions_revelees_equipe": (
                    [
                        {
                            "id_revelation": r.id_revelation,
                            "nom_fugitif": r.nom_fugitif,
                            "centre_approximatif": r.centre_approximatif,
                            "rayon_incertitude_m": r.rayon_incertitude_m,
                            "est_ancienne": r.est_ancienne,
                            "age_sec": max(0, int(maintenant - r.horodatage)),
                        }
                        for r in self.historique_revelations
                    ]
                    if camp_chasseur
                    else []
                ),
            },
            "bas_ecran": {
                "mon_role": joueur.equipe.value,
                "mon_statut": joueur.statut.value,
                "mon_pret": joueur.pret,
                "nombre_fugitifs_libres": fugitifs_libres,
                "est_admin": (id_joueur == self.organisateur_id),
                "code_partie": self.code_participation,
                "peut_lancer": peut_lancer,
                "raison_lancement": raison_lancement,
                "cibles_capturables": cibles_capturables,
                "demande_capture": demande_capture,
            },
            "salon_joueurs": salon_joueurs,
            "stats_fin": self._calculer_statistiques_fin() if self.phase == PhaseJeu.TERMINEE else None,
        }
