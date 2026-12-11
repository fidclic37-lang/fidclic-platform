"""
How each trade works — when its client decides, where more can be offered,
what makes no sense there (user, 2026-12-10, Royal Trim: FidClic IA told a
barber « à la caisse, proposez d'ajouter une taille de barbe ». At the till
the cut is done and the client leaves: « har sector ka function karne ka
tareeka alag hai »).

ONE ENTRY PER ACTIVITY (services/activities.py), in French, as the IA reads it:
    choix    when and where the client decides
    plus     where to offer more, at a moment they can still say yes
    jamais   what makes no sense in this trade
    gestes   actions the owner can really do, with their moment
    panier   the « Augmentez votre panier moyen » card of Insights — None
             where nobody pays visit by visit (a gym): no such card
    late     True: once the client pays, it is too late to offer more;
             a pattern: too late for those words only (an opticien's « paire »)

services/playbooks.py puts it in every brief and reads `panier`. The chat also
checks what the model wrote (`ill_timed`): a prompt alone does not hold.
No figure here: a number needs a source (playbooks.FACTS).
"""
from __future__ import annotations

import copy
import re
import unicodedata
from typing import Any, Dict, List, Optional

from services import activities as A


def _j(choix: str, plus: str, jamais: str, gestes: List[str], panier: Optional[str], late: Any = False) -> Dict[str, Any]:
    return {"choix": choix, "plus": plus, "jamais": jamais, "gestes": gestes, "panier": panier, "late": late}


# « Coiffure » and « Beauté »: the same rule, each trade its own words.
_FINI = "proposer une prestation de plus au moment de payer : {fini}, le client s'en va"
_APPLIS = "ne suppose pas qu'il prend des rendez-vous si rien ne le dit"

JOURNEYS: Dict[str, Dict[str, Any]] = {
    # ── Boulangerie / pâtisserie
    "boulangerie": _j(
        "le client choisit devant la vitrine, en quelques secondes, et revient presque tous les jours",
        "au comptoir, pendant qu'on le sert : une boisson avec la viennoiserie du matin, la formule avec le sandwich du midi",
        "un rendez-vous, une réservation de table, ou une remise sur la baguette qu'il achète déjà tous les jours",
        ["annoncer la formule du midi vers 11 h, en semaine", "prendre les commandes de gâteaux et de galettes plusieurs jours à l'avance",
         "récompenser le nombre de passages plutôt que le montant", "proposer les invendus en fin de journée"],
        "Au comptoir, pendant que vous servez, proposez ce qui va avec : une boisson avec la viennoiserie du matin, la formule avec le sandwich du midi."),
    "patisserie": _j(
        "le client vient pour une occasion ou pour se faire plaisir, surtout le week-end",
        "à la commande du gâteau (nombre de parts, bougies, macarons) et devant la vitrine",
        "une offre valable un jour de semaine pour un gâteau de fête, ou une relance chaque semaine",
        ["prévenir le jeudi de ce qui sera en vitrine le week-end", "ouvrir les commandes de gâteaux d'anniversaire et de fêtes à l'avance",
         "écrire avant l'anniversaire du client, pour qu'il commande à temps"],
        "Tout se joue à la commande : quand le client choisit son gâteau, parlez du nombre de parts, des bougies, d'un coffret de macarons."),
    "chocolatier": _j(
        "le client cherche un cadeau, avec un budget et une date en tête",
        "pendant le conseil, avant l'emballage : un coffret plus grand, une carte, un assortiment pour soi",
        "une relance chaque semaine ou une promotion permanente : le chocolat s'offre quelques fois par an",
        ["ouvrir les commandes de Noël et de Pâques plusieurs semaines avant", "écrire avant la Saint-Valentin et la Fête des mères",
         "proposer les coffrets d'entreprise en octobre"],
        "Avant d'emballer, demandez pour qui est le cadeau : un coffret plus grand ou un petit ballotin pour soi se décide à ce moment-là."),
    # ── Café
    "cafe": _j(
        "l'habitué vient presque tous les jours et commande souvent la même chose",
        "à la commande : la viennoiserie le matin, le café gourmand après le déjeuner",
        "demander de réserver pour un café, ou envoyer une offre chaque jour à quelqu'un qui vient déjà",
        ["une formule café + viennoiserie avant 10 h", "un message au moment calme de l'après-midi", "récompenser le passage, café après café"],
        "À la commande, pas après : une viennoiserie avec le café du matin, une douceur avec celui du midi."),
    "coffee_shop": _j(
        "le client lit la carte au-dessus du comptoir pendant qu'il fait la queue, et emporte souvent",
        "dans la file et à la commande : taille au-dessus, boisson de saison, cookie ou banana bread",
        "un rendez-vous, ou une offre valable seulement sur place pour un client qui emporte",
        ["lancer une boisson de saison et l'annoncer le jour même", "récompenser aussi les cafés à emporter", "proposer la formule du matin avant l'heure du bureau"],
        "Montrez dans la file la boisson de saison et ce qui se mange avec : le choix se fait avant d'arriver à la commande."),
    "salon_the": _j(
        "on vient à deux ou entre amis, l'après-midi ou le week-end, et on choisit à table",
        "à table, en montrant les pâtisseries avant de prendre la commande",
        "proposer une pâtisserie au moment de l'addition, ou viser le client pressé du matin",
        ["annoncer le goûter ou le brunch du week-end dès le jeudi", "prendre les réservations du week-end", "inviter à venir à deux"],
        "Montrez le plateau de pâtisseries avant de prendre la commande : c'est là que la table se laisse tenter.", late=True),
    "juice_bar": _j(
        "achat d'envie, en passant, après le sport ou au déjeuner",
        "à la commande : format au-dessus, shot de gingembre, encas qui va avec",
        "une réservation, ou une promesse sur la santé",
        ["annoncer le jus de la saison", "écrire aux beaux jours et à l'heure du déjeuner", "s'entendre avec la salle de sport voisine"],
        "À la commande, proposez le grand format ou l'encas qui va avec le jus."),
    "glacier": _j(
        "achat d'envie, en famille, quand il fait beau",
        "devant le bac : une boule de plus, une gaufre, un pot à emporter",
        "relancer en plein hiver un client qui ne vient que l'été",
        ["prévenir à la réouverture de la saison", "écrire les jours de grand soleil", "lancer le parfum du mois"],
        "Devant le bac, proposez la boule de plus ou le pot à emporter pour le dessert du soir."),
    # ── Bar
    "bar": _j(
        "on vient en groupe, en fin de journée, pour retrouver du monde",
        "à la première commande : une planche à partager",
        "pousser à boire davantage (loi Évin), ou proposer quelque chose quand la table se lève",
        ["installer un rendez-vous fixe chaque semaine (quiz, concert)", "annoncer la soirée deux jours avant, puis l'après-midi même",
         "remplir le soir le plus calme avec les habitués"],
        "Proposez la planche à partager dès la première commande, quand tout le monde s'installe.", late=True),
    "bar_tabac": _j(
        "le client passe vite, tous les jours, pour un café, la presse ou un jeu",
        "au comptoir, avec le café du matin : une viennoiserie, un service (colis, recharge)",
        "toute offre ou mention du tabac (loi Évin), et une remise sur la presse ou les jeux, dont le prix est fixé",
        ["récompenser le café du matin", "rappeler les services : colis, recharges, timbres", "animer les jours de match ou de course"],
        "Avec le café du matin, proposez la viennoiserie, et rappelez les services que vous rendez au comptoir."),
    "bar_vin": _j(
        "une sortie entre amis, prévue un ou deux jours avant",
        "à table, au début : une planche, une découverte à partager",
        "une promotion sur les verres (loi Évin), ou une offre quand la table part",
        ["organiser une dégustation avec un vigneron et prendre les réservations", "inviter le mercredi pour le jeudi ou le vendredi", "faire découvrir une région par mois"],
        "La planche se propose à l'installation, avec le premier conseil sur les vins.", late=True),
    "bar_cocktails": _j(
        "une sortie de fin de semaine, en groupe ou à deux",
        "à table, au début : des tapas, une création sans alcool",
        "une promotion sur les cocktails (loi Évin), ou une offre au moment de partir",
        ["présenter la création du mois, avec une version sans alcool", "prendre les réservations de groupe pour les anniversaires", "animer le jeudi"],
        "Proposez les tapas à partager avec la première commande, et la création du mois.", late=True),
    "pub": _j(
        "on vient pour un match, un concert ou les copains, en soirée",
        "à l'arrivée du groupe : planches, burgers, table réservée devant l'écran",
        "pousser à boire (loi Évin), ou écrire un jour sans rien à voir",
        ["envoyer le programme des matchs deux jours avant", "réserver les tables devant l'écran", "lancer une soirée quiz le soir calme"],
        "Les soirs de match, proposez la planche ou le plat quand le groupe s'installe, avant le coup d'envoi.", late=True),
    # ── Restaurant
    "restaurant": _j(
        "le client choisit son restaurant quelques heures ou quelques jours avant, puis ses plats à table",
        "à table : à la prise de commande, puis en présentant la carte des desserts",
        "proposer un plat ou un dessert avec l'addition, ou une offre entre les deux services",
        ["écrire vers 11 h pour le midi, vers 17 h pour le soir", "le mercredi, inviter à réserver pour le week-end",
         "remplir le soir le plus calme avec les habitués", "écrire avant l'anniversaire, pour une table réservée"],
        "Le ticket se joue à table : une suggestion à la prise de commande, puis la carte des desserts posée sans attendre qu'on la demande.", late=True),
    "brasserie": _j(
        "à midi, le client décide dans la matinée, avec ses collègues, et il a peu de temps",
        "à la commande : la formule, le café gourmand annoncé tout de suite",
        "faire traîner un client pressé, ou proposer un dessert avec l'addition",
        ["envoyer le plat du jour vers 11 h", "récompenser le déjeuner de semaine", "proposer la table du vendredi aux équipes voisines"],
        "Annoncez le café gourmand dès la commande : à midi, le client pressé décide de son dessert en même temps que du plat.", late=True),
    "restauration_rapide": _j(
        "le client choisit devant la carte ou la borne, en une minute, à midi ou le soir",
        "à la commande : le menu plutôt que le produit seul, une sauce, un dessert",
        "une réservation, ou une offre envoyée l'après-midi pour un besoin du midi",
        ["écrire vers 11 h ou 18 h, au moment de la faim", "une formule pour les jeunes en semaine", "faire revenir celui qui n'est venu qu'une fois sous deux semaines"],
        "À la commande, proposez le menu à la place du produit seul, puis le dessert."),
    "kebab": _j(
        "le client choisit vite, au comptoir, à midi ou tard le soir",
        "à la commande : frites et boisson, double viande, dessert",
        "une réservation, une table à deux, ou un message le matin",
        ["écrire vers 11 h 30 ou 18 h", "récompenser le dixième sandwich", "mettre en avant la formule le soir le plus calme"],
        "Au comptoir, au moment de la commande, la formule complète se propose d'une phrase."),
    "burger": _j(
        "une envie, souvent à plusieurs, le soir ou le week-end",
        "à la commande : le menu, une portion à partager, le dessert maison",
        "une offre sans date, ou un message loin de l'heure du repas",
        ["lancer un burger du mois et l'annoncer le jeudi", "écrire vers 18 h pour le soir", "animer le mardi ou le mercredi"],
        "À la commande, proposez la portion à partager et le burger du mois plutôt qu'un simple supplément."),
    "sushi": _j(
        "on commande pour le soir, souvent à emporter ou en livraison, à deux",
        "au moment de la commande : le plateau à partager, la soupe, le dessert",
        "proposer un plat en plus quand la commande est déjà prête",
        ["écrire vers 17 h pour le soir", "mettre en avant les plateaux pour deux le week-end", "récompenser aussi le retrait en boutique"],
        "Quand le client commande, proposez le plateau pour deux : au retrait, tout est déjà préparé.", late=True),
    "creperie": _j(
        "une sortie en famille ou entre amis, le week-end et pendant les vacances",
        "à table : la formule galette + crêpe dès la commande",
        "proposer la crêpe sucrée avec l'addition",
        ["annoncer la Chandeleur", "un goûter crêpe le mercredi ou pendant les vacances scolaires", "inviter à réserver le week-end"],
        "Présentez la formule galette + crêpe dès la commande : la crêpe sucrée se décide en même temps.", late=True),
    "traiteur": _j(
        "le client achète pour le soir, ou commande pour une réception plusieurs jours avant",
        "devant la vitrine ou à la commande : l'entrée, le dessert, la part de plus",
        "une offre à consommer sur place",
        ["envoyer les plats de la semaine le lundi", "ouvrir les commandes de fêtes tôt", "écrire le vendredi pour les repas du week-end"],
        "Devant la vitrine, composez le repas entier avec lui : l'entrée et le dessert qui vont avec le plat."),
    # ── Pizzeria
    "pizzeria": _j(
        "on décide le soir même, souvent à plusieurs, et on emporte beaucoup",
        "à la commande, au téléphone ou à table : dessert, boisson, pizza à partager",
        "proposer un dessert avec l'addition, ou écrire le matin pour le soir",
        ["écrire vers 17 h 30", "animer le soir le plus calme avec la pizza du jour", "compter aussi les commandes à emporter"],
        "Au téléphone comme à table, proposez le dessert et la boisson en prenant la commande.", late=True),
    # ── Coiffure
    "barbier": _j(
        "le client sait ce qu'il veut avant de s'asseoir ; il revient toutes les deux à quatre semaines ; " + _APPLIS,
        "avant la visite (message, affiche, tarifs) ou au fauteuil, avant de commencer",
        _FINI.format(fini="la coupe est finie"),
        ["annoncer la formule coupe + barbe avant la visite", "pendant la finition, dire quand revenir", "relancer celui qui dépasse son rythme de coupe",
         "proposer aux plus souples les jours calmes plutôt que le samedi"],
        "Chez un barbier, tout se décide avant le premier coup de tondeuse : annoncez la formule coupe + barbe dans vos messages et en vitrine, puis proposez-la en installant le client.",
        late=True),
    "coiffure_homme": _j(
        "le client vient pour une coupe précise, toutes les quatre à six semaines ; " + _APPLIS,
        "avant la visite, ou au diagnostic, avant le shampoing",
        _FINI.format(fini="il est déjà coiffé"),
        ["rappeler la coupe au bon moment", "proposer un soin du cuir chevelu au bac, avant de commencer", "dire pendant la coupe quand revenir", "remplir les matinées calmes"],
        "Au diagnostic, avant le shampoing, proposez le soin ou la barbe : une fois coiffé, le client ne revient pas au bac.", late=True),
    "coiffure_femme": _j(
        "la cliente réfléchit à sa coupe ou sa couleur plusieurs jours avant et réserve du temps",
        "à la réservation, puis au diagnostic : soin, gloss, patine le jour de la couleur",
        _FINI.format(fini="le brushing est fait"),
        ["proposer le soin qui va avec la couleur, au diagnostic", "rappeler les racines au bout de quelques semaines", "réserver tôt les créneaux de fin d'année",
         "fixer la visite suivante avant le départ"],
        "Le soin qui fait durer la couleur se propose à la réservation ou au diagnostic, quand il y a encore le temps de le faire.", late=True),
    "coiffure_mixte": _j(
        "chacun sait ce qu'il vient faire avant de s'asseoir : une coupe pour les hommes, plus de temps pour les femmes ; " + _APPLIS,
        "avant la visite (message, vitrine, réservation) ou au fauteuil, au diagnostic",
        _FINI.format(fini="la coiffure est faite"),
        ["annoncer un soin ou une barbe avant la visite", "relancer chacun à son rythme, hommes et femmes séparément", "dire pendant la finition quand revenir", "remplir les jours calmes"],
        "Au diagnostic, avant de commencer, proposez le soin ou la barbe ; annoncez-les aussi dans vos messages, pour que le client y pense avant de venir.", late=True),
    # ── Beauté / bien-être
    "institut": _j(
        "la cliente réserve un soin précis et un temps en cabine",
        "à la réservation (une zone de plus, un soin plus long) ; après le soin, seulement un conseil ou une cure pour les prochaines fois",
        _FINI.format(fini="le soin est terminé"),
        ["proposer la zone ou l'option de plus à la réservation", "rappeler l'épilation au bout de trois à quatre semaines", "vendre des cartes cadeaux avant les fêtes", "proposer une cure de plusieurs séances"],
        "Une zone ou une option de plus se propose quand la cliente réserve : en cabine, le temps est déjà compté.", late=True),
    "onglerie": _j(
        "la cliente réserve sa pose ou son remplissage et choisit sa couleur en arrivant",
        "à la réservation ou en choisissant la couleur : nail art, soin des mains, beauté des pieds",
        _FINI.format(fini="les ongles sont secs"),
        ["rappeler le remplissage au bout de deux à trois semaines", "montrer le nail art du mois avant la visite", "fixer le remplissage suivant avant le départ"],
        "Le nail art et le soin des mains se proposent au choix de la couleur, avant la pose.", late=True),
    "spa_massage": _j(
        "on réserve un moment pour soi, ou on offre un soin",
        "à la réservation : durée plus longue, duo, gommage avant le massage",
        _FINI.format(fini="le massage est fini") + " ; aucune promesse de guérir",
        ["proposer une durée plus longue à la réservation", "faire revenir après la première visite, dans le mois", "vendre des cartes cadeaux avant les fêtes", "remplir les heures creuses de semaine"],
        "À la réservation, proposez la durée au-dessus ou le gommage avant le massage : après, le client veut seulement rester détendu.", late=True),
    # ── Sport : nobody pays visit by visit
    "fitness": _j(
        "le membre paie un abonnement ; il reste s'il vient, il résilie quand il ne vient plus",
        "pendant l'accueil et les premières semaines : bilan, programme, coaching, cours collectifs",
        "une remise sur une séance, un panier moyen, ou vendre quelque chose à l'entrée de la salle",
        ["accompagner les premières semaines d'un nouveau membre", "écrire dès que la fréquence baisse", "inviter un ami pour une séance d'essai", "relancer en janvier et en septembre"],
        None, late=True),
    "crossfit": _j(
        "le membre vient pour son groupe et son coach, plusieurs fois par semaine",
        "avec le coach : cours d'essai, défi collectif, programme personnel",
        "une remise à la séance, ou un message froid envoyé à toute la box",
        ["lancer un défi collectif d'un mois", "inviter un ami à un cours d'essai", "faire appeler par le coach celui qui manque deux semaines"],
        None, late=True),
    "yoga": _j(
        "l'élève choisit un cours et un professeur, avec une carte de séances ou un abonnement",
        "après quelques cours : la carte de dix, un atelier, une retraite",
        "pousser à l'achat en sortant du cours, ou une promesse sur la santé",
        ["proposer la carte de séances avant la fin de la découverte", "annoncer l'atelier du mois", "relancer celui dont la carte n'est pas finie"],
        None, late=True),
    "danse": _j(
        "on s'inscrit pour l'année, surtout en septembre, parfois pour ses enfants",
        "aux inscriptions et avant le gala : un deuxième cours, un stage",
        "une offre de dernière minute en milieu d'année, ou un panier moyen",
        ["préparer les réinscriptions dès juin", "proposer les stages pendant les vacances", "offrir un cours d'essai en septembre et en janvier"],
        None, late=True),
    "arts_martiaux": _j(
        "on s'inscrit à l'année, pour soi ou son enfant, en septembre",
        "à l'inscription : deuxième cours, équipement, passage de grade",
        "une remise à la séance, ou vendre à la fin d'un entraînement",
        ["inviter un ami à un cours d'essai", "relancer après les vacances", "annoncer les passages de grade et les stages"],
        None, late=True),
    # ── Commerce
    "tabac_presse": _j(
        "le client passe vite, presque tous les jours, avec un achat en tête",
        "au comptoir : un magazine, une confiserie, un service (colis, recharge, timbres)",
        "toute offre ou mention du tabac (loi Évin), et une remise sur la presse ou les jeux, dont le prix est fixé",
        ["rappeler les colis, recharges et timbres", "récompenser la presse et la confiserie", "annoncer les hors-séries et les gros tirages sans pousser à jouer"],
        "Au comptoir, rappelez vos services : un colis ou une recharge fait aussi repartir avec un magazine."),
    "cbd": _j(
        "le client demande conseil, compare les arômes et revient vers ce qu'il connaît",
        "pendant le conseil : un nouvel arôme à découvrir, un accessoire",
        "tout effet sur la santé, le sommeil ou le stress : c'est interdit",
        ["prévenir les habitués d'un nouvel arôme", "proposer un format découverte", "relancer au bout de son rythme d'achat"],
        "Pendant le conseil, faites découvrir un autre arôme en petit format."),
    "fleuriste": _j(
        "le client vient pour une date ou une personne, rarement par habitude",
        "pendant la composition : fleurs de plus, vase, carte, livraison",
        "relancer toutes les semaines quelqu'un qui offre des fleurs quelques fois par an",
        ["écrire une semaine avant chaque fête", "prendre les commandes à l'avance", "proposer un bouquet à l'abonnement aux bureaux et aux habitués"],
        "Pendant que vous composez le bouquet, proposez la carte, le vase ou la livraison."),
    "opticien": _j(
        "le client choisit une monture avec un conseiller, tous les deux ans environ",
        "pendant le choix de la monture : verres, deuxième paire, solaires",
        "proposer une deuxième paire au moment de payer, ou relancer chaque mois un client équipé pour deux ans",
        ["prévenir quand le remboursement revient", "inviter à un réglage gratuit", "proposer les solaires avant l'été", "rappeler les lentilles à temps"],
        "Parlez de la deuxième paire et des solaires pendant le choix de la monture, quand le client les essaie encore.",
        late=re.compile(r"paire|verre|monture|solaire")),
    "librairie": _j(
        "le lecteur flâne, demande conseil et achète un cadeau ou sa prochaine lecture",
        "pendant le conseil : la suite de la série, le coup de cœur du libraire, un papier cadeau",
        "une remise de plus de 5 % sur un livre neuf (loi sur le prix unique du livre)",
        ["envoyer le coup de cœur du mois", "prévenir de la suite d'une série", "inviter à une dédicace", "préparer la rentrée et Noël"],
        "Pendant le conseil, montrez la suite de la série ou votre coup de cœur : le prix du livre est fixe, c'est le conseil qui fait la différence."),
    "pressing": _j(
        "le client dépose par besoin et repasse pour retirer",
        "au dépôt, en regardant le linge : repassage, retouche, couette, forfait chemises",
        "proposer un nettoyage au retrait, ou une offre sur deux jours quand il n'a rien à laver",
        ["rappeler les vêtements prêts à retirer", "proposer un forfait chemises aux clients de bureau", "annoncer les couettes et manteaux au changement de saison"],
        "Au dépôt, en regardant le linge, proposez la retouche ou le forfait chemises."),
    "boucherie": _j(
        "le client achète pour un repas précis, surtout du jeudi au samedi",
        "à la coupe, pendant qu'on le sert : l'accompagnement, la part de plus, le produit maison",
        "un rendez-vous, ou une offre envoyée le dimanche soir",
        ["écrire le jeudi pour le repas du week-end", "proposer les colis et les barbecues à la saison", "ouvrir les commandes de fêtes tôt"],
        "Pendant la coupe, demandez pour combien et pour quel plat : l'accompagnement et le produit maison viennent tout seuls."),
    "fromagerie": _j(
        "le client achète pour le week-end ou pour recevoir, et aime goûter",
        "en faisant goûter : un fromage de plus, la confiture, le pain",
        "une remise générale quand un morceau à goûter suffit",
        ["annoncer le fromage de la semaine le jeudi", "proposer un plateau pour recevoir", "lancer la raclette aux premiers froids"],
        "Faites goûter pendant que vous coupez : un fromage de plus se décide à ce moment-là."),
    "primeur": _j(
        "le client fait ses courses de la semaine et choisit selon l'étal",
        "devant l'étal : le fruit à point, l'idée recette",
        "une réservation, ou une offre longue sur un produit qui ne se garde pas",
        ["annoncer l'arrivage le matin même", "un panier de saison en milieu de semaine", "écouler le soir ce qui ne se garde pas"],
        "Devant l'étal, une idée recette fait prendre les herbes et le légume qui va avec."),
    "caviste": _j(
        "le client vient pour un repas ou un cadeau et attend un conseil",
        "pendant le conseil : accord avec le plat, bouteille à découvrir, coffret",
        "une promotion qui pousse à boire (loi Évin), ou un message sans occasion",
        ["inviter à une dégustation le samedi", "préparer les fêtes et la foire aux vins", "prévenir d'un nouveau vigneron"],
        "Demandez ce qu'il y a au menu : le conseil sur l'accord amène la découverte, l'épicerie ou le coffret."),
    "epicerie": _j(
        "le client vient pour un dépannage, une spécialité ou un cadeau",
        "dans les rayons : dégustation, recette, produit du moment",
        "un rendez-vous, ou une remise sur ce qu'il venait déjà acheter",
        ["annoncer les nouveautés et les producteurs", "faire goûter le samedi", "préparer les paniers garnis avant Noël"],
        "Une dégustation dans le rayon et le produit qui va avec juste à côté : c'est là que le panier se remplit."),
    "mode": _j(
        "la cliente vient voir les nouveautés, essaie, et décide en cabine",
        "en cabine : la pièce qui complète la tenue, la bonne taille, l'accessoire",
        "relancer toutes les semaines, ou brader la collection qui vient d'arriver",
        ["prévenir des nouveautés à leur taille ou à leur goût", "ouvrir les soldes aux fidèles la veille", "inviter à essayer la nouvelle collection"],
        "Pendant l'essayage, apportez en cabine la pièce ou l'accessoire qui complète la tenue."),
    "autre_commerce": _j(
        "le client choisit en magasin, en regardant et en demandant conseil",
        "pendant le conseil, devant le produit : ce qui va avec",
        "une idée qui suppose un métier précis : demande plutôt ce qu'il vend",
        ["prévenir des nouveautés", "remercier les plus fidèles", "faire revenir les nouveaux clients sous un mois"],
        "Pendant le conseil, devant le produit, montrez ce qui va avec."),
    "autre": _j(
        "on ne connaît pas encore le détail de ce métier",
        "au moment où le client choisit, jamais une fois qu'il a fini",
        "une idée qui suppose un métier précis : demande plutôt ce qu'il fait, et invite à renseigner « Activité précise »",
        ["faire revenir les nouveaux clients", "remercier les plus fidèles", "remplir les jours calmes"],
        "Proposez ce qui complète au moment où votre client choisit, avant qu'il ait terminé."),
}


def _get(key: Optional[str]) -> Dict[str, Any]:
    return JOURNEYS.get(key or "") or JOURNEYS["autre"]


def of(key: Optional[str]) -> Dict[str, Any]:
    """How this activity works — a copy."""
    return copy.deepcopy(_get(key))


def brief(key: Optional[str], advice: bool = False) -> str:
    """What FidClic IA is told; `advice`: with the trade's actions (the chat)."""
    j = _get(key)
    out = (f"Comment ça marche dans ce métier : {j['choix']}. Pour vendre plus : {j['plus']}. "
           f"N'a pas de sens ici : {j['jamais']}.")
    if advice:
        out += " Actions qui marchent dans ce métier : " + " ; ".join(j["gestes"]) + "."
    return out


# ---------------------------------------------------------------------------
# What was written, checked: something more sold once the client has finished
# ---------------------------------------------------------------------------
# The client pays: too late in every trade that is checked.
_TILL = re.compile(r"\bcaiss(e|ier|iere)\b|\bencaiss\w+\b(?! (plus|moins|mieux))|\b(s'apprete|pret|prete|prets) a (payer|regler)\b|\b(sort|sortir) (son|sa) (portefeuille|carte)\b|\bcarte (bancaire|bleue)\b|\b(tpe|terminal de paiement)\b|\b(checkout|check-out|till|cash register)\b|"
                   r"\b(a|avec) l'\s?addition\b|\b(apport|demand|present|regl)\w* l'\s?addition\b|\bau (paiement|reglement)\b|"
                   r"\b(moment|lors|pendant|avant|apres|profit\w+)\s+(de |du |d'|le |la |l')*(pay(er|ment)|paiement|regl(er|ement)|addition)\b|"
                   r"\b(au moment ou|quand|lorsqu[e']|des qu[e']|une fois qu[e']|pendant qu[e']|avant qu[e'])\s?(\S+ ){1,4}(paie|paient|paye|payent|regle|reglent)\b|"
                   r"\b(when|as) (\S+ ){1,3}(pay|pays|paying)\b")
# The client leaves, or the work is done: too late where it is done on the client (a cut, a treatment).
_WORK = r"(coupe|coupes|coiffure|brushing|prestation|prestations|soin|soins|seance|service|massage|pose|epilation|manucure|visite|rendez-vous|rdv)"
_DONE = re.compile(r"\braccompagn\w+|\b(s'apprete|pret|prete|prets) a (partir|sortir)\b|\b(moment|avant) de conclure\b|\b(avant de|en|sur le point de|en train de) (?:le |la |les )?(?:laisser )?(partir|partant|repartir|repartant|sortir|sortant)\b|\ba(u moment du|u|vant (le|son|leur)) depart\b|"
                   r"\ba la sortie\b|\b(quand|lorsqu[e']|des qu[e']|avant qu[e'])\s?(\S+ ){1,4}(part|partent|parte|s'en va|s'en vont|sort|sortent|se leve|quitte)\b|"
                   rf"\b(en|a la) fin (de |du |d'une |d'un |de la |de l'|de sa |de son |chaque |votre |la )+{_WORK}\b|"
                   rf"\b{_WORK} (une fois )?(est )?(finie?s?|terminee?s?|achevee?s?|faite?s?)\b|\b(fini|termine)e? (la |le |sa |son |une )?{_WORK}\b|"
                   rf"\bapres (la |le |sa |son |leur |chaque |une |un )(premiere |premier )?{_WORK}\b|\bune fois (coiffe|termine|fini|masse|epile)e?s?\b")
# The client can still say yes.
_EARLY = re.compile(r"\bau fauteuil\b|\bdiagnostic\b|\bavant (la|le|de commencer|meme|chaque|sa|son|leur) ?(coupe|prestation|soin|seance|massage|pose|visite|shamp\w+|venue)?\b(?! (depart|paiement|reglement))|"
                    r"\b(a|lors de|pendant) l'\s?(accueil|arrivee|installation|appel)\b|\ben (installant|arrivant|reservant|accueillant|vitrine|ligne)\b|\b(a|lors de) la (reservation|commande|prise)\b|"
                    r"\baffich\w+|\bpendant (la|le) (coupe|soin|massage|prestation)\b")
_OFFER = re.compile(r"\b(re)?propos(ez|er|ant|e|ent|ons)\b|\bsugger(ez|er|ant|e|ent)\b|\b(r)?ajout(ez|er|ant|e)\b|\brecommand(ez|er|ant|e)\b|\bvend(ez|re|ant)\b|"
                    r"\bincit(ez|er)\b|\bpouss(ez|er)\b|\b(suggest|offer|upsell|propose|recommend)\b|\bvente (additionnelle|complementaire)\b")
# said with the right moment too: « … : proposez-la au diagnostic »
_THEN = re.compile(r"\b(au diagnostic|au fauteuil|a l'accueil|a l'arrivee|a la reservation|a la commande)\b")
# a weaker verb: an offer when it speaks of something sold
_HINT = re.compile(r"\b(offr|parl|gliss|mentionn|evoqu|present|demand|rappel|conseill)(ez|er|ant|e)\b|\bmett(ez|re) en avant\b|\bpens(ez|er) a\b")
_SERVICE = re.compile(r"prestation|service|barbe|beard|coloration|balayage|meches|brushing|gommage|modelage|\bsoins?\b|massage|epilation|manucure|nail art|"
                      r"dessert|boisson|digestif|cafe gourmand|entree|formule|supplement|complementaire|en plus\b|additionnel|option|\badd-on")
# said rightly (« pas à la caisse »), or something that does belong at the till
_IDIOM = re.compile(r"\bn'(oublie|hesite)\w* (pas|jamais)\b|\bne (rate|manque|laisse)\w* (pas|jamais)\b|\bpas (seulement|uniquement)\b")
_RIGHT = re.compile(r"\b(pas|jamais|trop tard|plutot qu|et non|not|never)\b")
_FITS = re.compile(r"\bcartes?\b(?! (des|bancaire|bleue))|rendez[\s-]?vous|\brdv\b|reserv|prochaine? (visite|fois|coupe|seance|soin|creneau)|\bsuivante?\b|revenir|revenus|parrain|\bavis\b|"
                   r"presentation|scann|emporter|livraison|fidelite|notification|inscri")
# said to the client later, at home
_LATER = re.compile(r"\b(messages?|sms|e-?mails?|campagnes?|relances?)\b|\b(jours?|semaines?|mois) (apres|plus tard)\b|\blendemain\b")
_RESALE = re.compile(r"\bproduits?\b|shampo|\bhuile|\bcire\b|\bgel\b|baume|vernis|creme|spray")
# the till as where a figure comes from
_DATA = re.compile(r"\b(d'apres|selon|enregistr\w+|compt\w+|mesur\w+|affiche) (\S+ ){0,4}(caisse|encaiss\w+)")
_DONE_SECTORS = {"salon", "spa"}


def _plain(text: str) -> str:
    t = unicodedata.normalize("NFKD", text.lower().replace("’", "'").replace("*", ""))
    return re.sub(r"\s+", " ", "".join(c for c in t if not unicodedata.combining(c)))


def _sentences(text: str) -> List[str]:
    return [s for s in re.split(r"(?<=[.!?;])\s+|\n+", text) if s.strip()]


def _checked(key: Optional[str]):
    """(what is sold too late, whether « the work is done » is too late too), or None."""
    late = _get(key)["late"]
    if not late:
        return None
    return late, (A.BY_KEY.get(key or "") or {}).get("sector") in _DONE_SECTORS


def _moment(s: str, done: bool) -> bool:
    """Whether the sentence speaks of a moment that is too late."""
    if _TILL.search(_DATA.sub(" ", s)):
        return True
    return done and bool(_DONE.search(s)) and not _LATER.search(s)


def _sold(s: str) -> bool:
    return bool(_OFFER.search(s) or (_HINT.search(s) and _SERVICE.search(s)))


def _excused(s: str) -> bool:
    if _RIGHT.search(_IDIOM.sub(" ", s)) or _THEN.search(s) or _FITS.search(re.sub(r"\bfin (de|du) (rendez-vous|rdv)", "", s)):
        return True
    return bool(_RESALE.search(s)) and not _SERVICE.search(s)


def _wrong(sentence: str, how) -> bool:
    late, done = how
    s = _plain(sentence)[:2000]
    if not (_moment(s, done) and _sold(s)) or _excused(s):
        return False
    return True if late is True else bool(late.search(s))


def _wrong_ones(sentences: List[str], how) -> set:
    """The sentences to take off. An advice in two sentences (« Au paiement,
    c'est le moment. Proposez une barbe. ») goes with both."""
    late, done = how
    out = {i for i, x in enumerate(sentences) if _wrong(x, how)}
    plain = [_plain(x)[:2000] for x in sentences]
    for i in range(len(plain) - 1):
        one, two = plain[i], plain[i + 1]
        if {i, i + 1} & out or _moment(one, done) == _moment(two, done):
            continue
        when, what = (one, two) if _moment(one, done) else (two, one)
        if _sold(when) or not (_OFFER.search(what) and _SERVICE.search(what)) or _EARLY.search(what):
            continue
        if _excused(one) or _excused(two) or _LATER.search(what) or (late is not True and not late.search(what)):
            continue
        out |= {i, i + 1}
    return out


def _blocks(text: str) -> List[Dict[str, Any]]:
    """An idea of a list = its line and those that follow it."""
    blocks: List[Dict[str, Any]] = []
    for line in text.split("\n"):
        if blocks and blocks[-1]["item"] and line.strip() and not _ITEM.match(line):
            blocks[-1]["lines"].append(line)
        else:
            blocks.append({"item": bool(_ITEM.match(line)), "lines": [line]})
    return blocks


def ill_timed(key: Optional[str], text: Optional[str]) -> Optional[str]:
    """Why this advice comes too late in this trade, else None."""
    how = _checked(key)
    if not how or not text:
        return None
    return _get(key)["jamais"] if any(_wrong_ones(_sentences("\n".join(b["lines"])), how) for b in _blocks(str(text))) else None


_ITEM = re.compile(r"^\s*(?:[-•*]\s|\*\*|\d+[.)]\s)")


def without_ill_timed(key: Optional[str], text: Optional[str]) -> str:
    """The answer without the ideas that come too late: an idea of a list goes
    whole, a paragraph only loses its sentence."""
    if not ill_timed(key, text):
        return text or ""
    how, out = _checked(key), []
    for b in _blocks(str(text)):
        body = "\n".join(b["lines"])
        sentences = _sentences(body)
        wrong = _wrong_ones(sentences, how)
        if not wrong:
            out.append(body)
        elif not b["item"]:
            kept = " ".join(x for i, x in enumerate(sentences) if i not in wrong)
            if kept:
                out.append(kept)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
