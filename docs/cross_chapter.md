# V2 · Mesurer les répétitions entre chapitres

L’expérience prolonge le [prototype inter-lots #11604](https://github.com/AlexMasmej/code-du-travail/pull/11604). Elle distingue la répétition de notes d’application de celle des dispositions elles-mêmes. Une note commune est reproduite sous le premier article rencontré. Chaque autre article conserve sa rubrique de note et un repère vers cette reproduction. Pour un passage du corps du texte, la simulation pose des bornes autour du bloc et rappelle sur place le champ de l’article consulté.

## Reproduire la mesure

Installer les dépendances de `scripts/requirements-print.txt`. Placer dans un dossier les deux relevés [renvois.json et renvois-v2.json de DakotaTexas](https://github.com/DakotaTexas/code-du-travail-renvois/tree/e05e1c8ee3666ea9b48c4e132fd576e503de5455/resultats). Le lecteur de `scripts/audit.py` contrôle les deux empreintes et les versions avant le calcul.

```sh
python -m unittest discover -s tests -p test_cross_chapter.py
python scripts/cross_chapter.py --dakota-directory /chemin/vers/resultats --measure
```

Le script écrit son rapport JSON sur la sortie standard. Sans `--measure`, il saute les trois compositions A4. Les PDF temporaires disparaissent en fin de calcul. Le corpus, les fiches et les fichiers publiés restent intacts.

## Résultat expérimental

Sur les textes de `a275c71e`, le calcul porte sur 576 lots après exclusion des 261 versions signalées. Les 140 familles retenues concernent 1 134 versions dans 288 lots et 296 chapitres. Le gain en mots inclut le coût des repères. Les pages sont mesurées sur le manuscrit entier avec la même mise en page.

| Variante | Pages A4 | Lignes | Mots évités par rapport à la base |
| --- | ---: | ---: | ---: |
| Texte intégré | 3 057 | 124 006 | 0 |
| 92 familles de notes | 2 996 | 121 314 | 36 840 |
| Notes et 48 familles de passages | 2 992 | 121 193 | 38 830 |

Les 61 pages de notes et les 4 pages supplémentaires de passages restent des gains expérimentaux. La publication courante n’en tient pas compte. La sélection gloutonne écarte les recouvrements et ne garantit pas un optimum.

## Composer une épreuve navigable

```sh
python scripts/preview_notes.py --dakota-directory /chemin/vers/resultats ../V2-notes-communes.pdf
```

Le PDF doit être nouveau et situé hors du dépôt. La composition conserve tout le corps de chaque article. Chacun des 952 renvois donne le numéro de l’article local, le numéro de l’article qui porte la note commune et la page à consulter. Le lien mène à l’intitulé de la note. Lire « ces dispositions » dans le contexte de l’article de départ. Le contexte de l’article d’accueil ne se substitue jamais à celui de départ.

Sur la même base, cette épreuve de 2 996 pages conserve les 92 notes communes à leur premier emplacement et présente les 952 autres occurrences sous forme de liens. La formulation des repères diffère de la simulation pour préciser leur portée. Les gains en mots du tableau concernent la simulation seule. Les deux modes conservent les mêmes dimensions et la même typographie du corps.

## Lire une famille

Chaque membre indique le lot, la version, le chemin entier, les dates, les empreintes des données et la plage de lignes inclusive à partir de 1. Les lignes concernent la fiche ou la note, sans préjuger de la numérotation juridique des alinéas. Les renvois numérotés entrants et sortants sont des pistes à vérifier. Les plages, les références implicites, les subdivisions et les codes cités doivent être reconstitués à la lecture.

La détection exige plusieurs chapitres et lots et un même préfixe L, R ou D. Elle écarte les numéros ambigus, les versions hors vigueur, les tableaux HTML, les pièces externes et les sections couvrant déjà plusieurs articles. Une note doit être identique en texte et en HTML et ne pas avoir été incorporée. Un bloc doit être rigoureusement identique dans les fiches. Le témoin en source est soit le passage retrouvé une seule fois, soit un article entier commun, après harmonisation des espaces et des apostrophes pour ce témoin seulement. La simulation recalcule les groupes avant de les utiliser et contrôle la restitution exacte des chaînes de caractères.

## Contre-épreuves avant toute proposition

- **Note sous R. 5132-10-6 et R. 5132-11.** À date constante, remplacer un lieu métropolitain par Saint-Martin. La note restituée doit conserver le I et le renvoi aux conditions dérogatoires du II du décret n° 2024-560, ainsi que le sort des demandes en cours au III. Une date unique affichée partout perdrait la dérogation. Toute anomalie bibliographique de la source reste à examiner séparément.
- **L. 5132-5 et L. 5134-29.** Pour une période d’essai relevant du 2°, une offre de CDD de six mois remplit la condition de durée du contrat proposé. Ramener le CDD à cinq mois fait échouer cette condition. L’accord de l’employeur au 1°, le champ du contrat défini avant le bloc et les dispositions propres qui le suivent doivent rester à leur place.
- **D. 2352-9 et D. 2362-9.** Deux organisations ont chacune cinq élus pour trois sièges. Le dernier siège va à celle qui a le plus de suffrages cumulés au premier tour. Inverser les suffrages inverse ce dernier siège. Vérifier séparément la composition de chaque collège et le sens du renvoi au deuxième alinéa.

La restitution textuelle seule ne garantit ni l’équivalence juridique ni la facilité de consultation. Avant tout usage éditorial, comparer la source, la fiche et chaque variante, vérifier les deux sens de lecture et les exceptions, tester la recherche en PDF et sur papier et obtenir une revue indépendante. Le rapport ne délivre aucune attribution ni aucun verdict. Les règles de [participation](../AGENT.md) et de [revue](review.md) restent applicables.
