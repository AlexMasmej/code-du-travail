# Mesurer une réécriture à droit constant

Le projet cherche à savoir combien de pages peuvent être gagnées à effets juridiques constants, et quels défauts un examen contradictoire peut établir. Le seuil de réussite éditoriale est de **1 000 pages A4 au maximum pour le périmètre complet**. Une coupe qui change l'issue d'un litige échoue, même si elle économise dix pages.

## Manuscrit de référence

Depuis la racine du dépôt, avec Python 3.12 :

```sh
python -m pip install -r scripts/requirements-print.txt
python scripts/measure.py
```

Le calcul part de `corpus/manifest.json` et de l'inventaire ordonné `corpus/units.json`. Chaque identifiant doit apparaître une seule fois. Le script place les articles dans l'ordre du code, avec leurs titres de subdivision et leurs notes d'application. Dès qu'une contribution de simplification est intégrée sur `main`, ses sections remplacent les articles correspondants. Les articles en attente restent intégralement dans le manuscrit. Par défaut, toute note d’application est imprimée à côté de la section correspondante. Une section peut déclarer les notes qu’elle incorpore, article par article, dans `incorporated_note_ids`. La PR doit montrer où sont conservés les personnes et situations visées, les conditions, la chronologie et les effets de chaque note. Le contrôle indépendant vérifie notamment des cas datés aux limites d’application. La déclaration n'a d'effet sur le PDF qu'après acceptation de la rédaction. Les pièces externes restent signalées. Un regroupement qui traverse des subdivisions doit exprimer dans la rédaction les limites de champ que leurs intitulés fournissaient.

L'édition de référence et le manuscrit utilisent le même moteur. La page mesure 210 × 297 mm, avec des marges de 22 mm, un corps DejaVu Serif de 11 points et une interligne de 15 points. Les tableaux simples gardent leur grille. Les tableaux larges ou à cellules fusionnées conservent chaque cellule avec ses coordonnées de ligne et de colonne. Les notes, titres, renvois et annexes présents dans les données entrent dans le décompte. Le dossier de preuves des PR et les métadonnées de provenance restent consultables à côté du manuscrit. Toute règle nécessaire à son application doit figurer dans le corps compté.

Le site publie le PDF composé `dist/data/manuscrit.pdf` et son nombre réel de pages dans `dist/data/metrics.json`. La comparaison s'effectue avec le texte de référence composé dans le même gabarit. Une édition commerciale peut donner une pagination différente.

**Périmètre documentaire.** Le manifeste daté recense les articles qui renvoient à des pièces externes du Journal officiel. Certains de leurs tableaux, formules ou figures ne figurent pas dans l'extraction textuelle. Le manuscrit signale ces pièces au droit de chaque article. La [vérification des quatre renvois de la V1](#v1) identifie les pièces et les textes modificatifs. Les 3 085 pages de référence excluent les extraits séparés. Tant que les éléments externes ne sont pas intégrés à la pagination sans double comptage, l’indicateur final reste « en cours ». Il faut couvrir tous les articles, vérifier le périmètre et compter au plus 1 000 pages A4 pour que `goal_met` devienne vrai. Cette condition éditoriale est distincte du résultat de l'évaluation juridique.

## Instruction d'un cas

1. Rattacher le cas à une version identifiée de l'article, à une date et, s'il y a lieu, à la disposition transitoire, au décret, à l'accord ou à la jurisprudence qui en limite la portée. Conserver les références vérifiables. Une exception volontaire peut expliquer une divergence apparente.
2. Décrire des faits minimaux. Préciser les personnes, le territoire, l'effectif, l'ancienneté, les dates et la procédure lorsque ces éléments changent l'issue.
3. Établir séparément l'issue sous le texte source et sous la rédaction proposée. Examiner le cas ordinaire et les cas où une seule donnée fait basculer le résultat. Un droit d'agir, une présomption, une sanction ou une charge de la preuve sont des effets juridiques à préserver.
4. Pour retenir une incohérence, montrer les deux lectures, les règles concurrentes ou le renvoi défectueux et une conséquence concrète. L'orchestrateur recherche une lecture qui réconcilierait les textes. Une difficulté qui subsiste peut entrer dans le registre. Si sa résolution suppose un choix entre deux répartitions de droits, le rapport porte `arbitrage-requis`. La rédaction demeure celle du droit de référence.
5. Un rapport peut consigner des cas vérifiés sans défaut retenu. Un constat accepté documente l'existence du problème. Une correction demande une rédaction et un nouvel examen des cas qui révélaient le défaut, y compris un cas voisin où l'ancienne issue devait être préservée.

## Lire les indicateurs

| Indicateur | Unité et interprétation |
| --- | --- |
| Articles couverts | Identifiants sources représentés dans les simplifications intégrées sur `main`, divisés par le nombre d'identifiants du corpus. |
| Lots examinés | Lots disposant d'un rapport de red team intégré, y compris ceux qui ne retiennent aucun défaut. |
| Constats retenus | Entrées du registre accepté, ventilées selon la cible `source` ou `draft`. L'orchestrateur recherche les doublons avant l'intégration. |
| Arbitrages à trancher | Constats acceptés dont le remède imposerait un choix normatif. |
| Constats rejetés | Valeur `null` lorsque le détail par constat n'est pas disponible. Une PR fermée peut contenir plusieurs constats valides, redondants, hors périmètre ou retirés. |
| Taux de défauts | Part des mêmes articles examinés qui présentent au moins un défaut grossier selon un protocole fixe. Les signalements spontanés ont un dénominateur inconnu et ne fournissent pas ce taux. |

## Audit comparatif indépendant

Pour publier un résultat sur la valeur ajoutée, figer le commit et la définition du défaut **avant le tirage**. Examiner le même échantillon dans les deux versions avec un effort de recherche identique. La définition proposée retient un défaut grossier lorsqu'un cas concret mène à des issues incompatibles, ou demeure impraticable en raison d'une lacune vérifiable, après examen des exceptions et des renvois applicables. Une formulation simplement lourde relève de la mission de simplification.

Tirer au sort les articles dans le périmètre annoncé, conserver ceux que les agents n'ont pas encore modifiés pour toute estimation portant sur l'ensemble du code, et publier le nombre tiré, évaluable et exclu. Équilibrer ou stratifier explicitement les parties du code si l'on souhaite mesurer des effets par matière. Faire examiner les versions individuellement sous étiquettes aléatoires, avec accès au contexte, aux notes et aux pièces nécessaires. Employer des relecteurs distincts de la rédaction et consigner modèle, version, budget, motifs et désaccords. Une seconde lecture indépendante peut arbitrer les divergences avant la levée de l'aveugle.

Rapporter les quatre effectifs appariés : défaut dans les deux versions, dans la source seule, dans le manuscrit seul, dans aucune. Publier le nombre d'articles évalués et les taux source/manuscrit, la différence absolue et un intervalle tenant compte de l'appariement. Calculer la réduction relative seulement si le taux de référence est positif. Cette mesure décrit la cohérence sur l'échantillon. L'équivalence des effets et la couverture du corpus ont chacune leur propre contrôle.

### Produire et dépouiller les dossiers

L’outil ci-dessous réalise un tirage aléatoire simple reproductible par tri des empreintes des identifiants et de la graine. Choisir une graine publique imprévisible **après** gel du commit. Utiliser un nouveau répertoire privé pour le dépouillement.

```sh
python scripts/audit.py draw --seed "$GRAINE_PUBLIQUE" --size 300 --output ../audit-prive
python scripts/audit.py score --key ../audit-prive/cle-privee.json --ratings ../audit-prive/jugements.json
```

Seuls les dossiers anonymisés et le modèle de jugements vont aux relecteurs. La clé reste chez le coordinateur jusqu'au gel des jugements. Présenter chaque version à un relecteur sans lui révéler l'autre réponse. L'identifiant tiré définit la question juridique à juger, même si une section fusionnée contient plusieurs articles. Les notes sources accompagnent leur propre version. Une note absorbée par une rédaction acceptée est jugée via son nouveau libellé. Fournir les pièces, tableaux et renvois nécessaires dans un format comparable. Si une pièce ou un contexte manque, marquer la paire comme inévaluable et en donner la raison. L'aveugle porte sur l'étiquette d'origine. Un relecteur peut encore reconnaître le droit existant à son style ou à ses recherches.

Pour chaque version, inscrire un booléen `true` (défaut grossier établi), `false` ou `"inevaluable"`, avec un motif. Le dépouillement exige une réponse pour chaque paire et publie les identifiants exclus. L'intervalle exploratoire de la différence utilise 2 000 rééchantillonnages appariés, avec une graine fixe. L'outil l'omet si moins de 30 paires sont évaluables ou si moins de 10 sont discordantes. Une analyse avec des strates ou des groupes d'articles corrélés demande une méthode d'incertitude adaptée. Archiver le commit, la graine, les dossiers, les jugements retenus et la clé après dépouillement pour que d'autres puissent vérifier le résultat.

## Travail antérieur

Dans *The Source Code of Law* (Alexandre Masmejean, Nathalie Gouailhardou et Kevin Primicerio, 10 novembre 2026), les auteurs rapportent un audit IA en aveugle de 1 264 articles échantillonnés parmi cinq codes français. Ils observent 7,5 % d'articles atteints d'un défaut grossier dans les textes existants et 3,5 % dans leurs réécritures. L'expérience portait sur un autre corpus et un projet de réforme. Elle apporte ici la comparaison appariée et l'examen contradictoire. Le présent projet doit établir ses propres résultats à droit constant.

[Étude en français](https://thesourcecodeoflaw.com/papers/code-source-du-droit-fr.pdf) · [Résumé du projet archivé avec les résultats publiés](https://ainews.leverageai.com.au/case/source-code-of-french-law-agent-rewrite) · [Guide de légistique, Conseil d'État et Secrétariat général du Gouvernement](https://www.legifrance.gouv.fr/contenu/menu/autour-de-la-loi/guide-de-legistique)

## V1

### Édition du 21 décembre 2026

La [révision 8a32c9bb](https://github.com/AlexMasmej/code-du-travail/tree/8a32c9bbcee7f8c6881a82e8101199bad52ae3ee) clôt la première passe sur le corpus du 3 décembre 2026. Ses 576 fiches couvrent les 11 601 entrées. Le [manuscrit archivé](https://www.codedutravail.tech/v1/manuscrit.pdf) compte 3 085 pages A4 contre 3 494 à l’origine, soit 409 pages de moins (11,7 %). Les pièces externes sont conservées séparément.

[Édition, pièces et amendements](https://www.codedutravail.tech/v1/) · [Mesures](https://www.codedutravail.tech/v1/metrics.json) · [Publication d’origine](https://github.com/AlexMasmej/code-du-travail/actions/runs/50694026283)

### Vérification des quatre renvois au Journal officiel

Les numéros de page des extraits partent de la première page de chaque PDF du JO. Les renvois du manifeste ont été confrontés aux fac-similés de la DILA et aux modifications applicables au 3 décembre 2026. La mention « Pièce externe » demeure dans le PDF d’origine, antérieur à cette vérification.

| Version de l’article | Page de la V1 | Extrait du JO | Contrôle |
| --- | ---: | --- | --- |
| [Annexe I](https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000040477365) · `LEGIARTI000040477365` | 1 988 | [4 juillet 2010, texte n° 11](https://www.legifrance.gouv.fr/jorf/id/JORFTEXT000022424491) · [p. 7 à 11](https://www.codedutravail.tech/v1/joe_20100704_0153_0011.pdf#page=7) | Les tableaux 1.1 à 1.4 occupent les pages 7 à 10. Les définitions de la page 11 sont complétées depuis le 1ᵉʳ janvier 2020 par l’[article 3 du décret n° 2019-1547](https://www.legifrance.gouv.fr/jorf/id/JORFTEXT000039699711). Il précise l’angle apparent α, en milliradians, et la source apparente. Les tableaux restent inchangés. |
| [Annexe II](https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000023018851) · `LEGIARTI000023018851` | 1 988–1 997 | [4 juillet 2010, texte n° 11](https://www.legifrance.gouv.fr/jorf/id/JORFTEXT000022424491) · [p. 12 à 17](https://www.codedutravail.tech/v1/joe_20100704_0153_0011.pdf#page=12) | Les tableaux 2.1 à 2.6 se suivent sur six pages. Le [tableau 2.3 et ses notes a à d](https://www.codedutravail.tech/v1/joe_20100704_0153_0011.pdf#page=14) concernent l’exposition de l’œil au-delà de dix secondes. **Point à signaler.** Le tableau 2.4 (p. 15) imprime « J m² » là où la définition de H (p. 17) indique « J m⁻² ». Le fac-similé conserve cette divergence. [Voir la discussion](https://github.com/AlexMasmej/code-du-travail/pull/11097#issuecomment-7893576509). |
| [R. 4453-3](https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000032980606) · `LEGIARTI000032980606` | 2 005 | [6 août 2016, texte n° 27](https://www.legifrance.gouv.fr/jorf/id/JORFTEXT000032974358) · [p. 2](https://www.codedutravail.tech/v1/joe_20160806_0182_0027.pdf#page=2) | L’article 1ᵉʳ du décret n° 2016-1074 du 3 août 2016 fixe les valeurs limites d’exposition. Le tableau couvre dix bandes de fréquences, de 0 Hz à 300 GHz. Lire avec les notes 1 à 7. |
| [R. 4453-4](https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000043948605) · `LEGIARTI000043948605` | 2 005 | [8 avril 2017, texte n° 22](https://www.legifrance.gouv.fr/jorf/id/JORFTEXT000034390699) · [p. 1 et 2](https://www.codedutravail.tech/v1/joe_20170408_0084_0022.pdf#page=1) | Le rectificatif du 8 avril 2017 rétablit les deux tableaux du décret de 2016. La page 1 couvre les effets directs, la page 2 certains effets indirects. Depuis le 21 août 2021, les notes (3) et (6) du premier tableau renvoient à **R. 4453-3** au lieu de R. 4453-2. L’[article 2, 2° du décret n° 2021-1091](https://www.legifrance.gouv.fr/jorf/article_jo/JORFARTI000043947126) ne modifie pas les valeurs. |

L’annexe I se lit avec R. 4452-5 et l’annexe II avec R. 4452-6 (décret n° 2010-750 du 2 juillet 2010). Pour retrouver l’extrait de 2010 à partir de la fiche, réunir le signe `=` final et l’identifiant du téléchargement. Les deux renvois de R. 4453-4 visent le même rectificatif du décret n° 2016-1074.

### Intégrité et portée

Les empreintes SHA-256 portent sur le manuscrit reconstruit à l’identique et les trois extraits officiels complets.

```text
4a53c5f353ce50d8ab2842faa6d976204cc34e7d00d5dd7bb83369e2095230ef  manuscrit.pdf
a7b891974e2fce1acb326c6bc6fdd7d4965403c672d9a9d7bb3144af0452f276  joe_20100704_0153_0011.pdf
ca95c19b5f30928c984363b2bba10358fe8a11d24f4f958fe34be22e057d830f  joe_20160806_0182_0027.pdf
07a4a3f8b0b89b0c8ee97ce6919032262d0ad416366f7a76ccb4859ac9168856  joe_20170408_0084_0022.pdf
```

Le contrôle documentaire ne certifie pas l’équivalence de chaque rédaction. Il ne rend pas les pièces intégralement présentes dans l’extraction LEGI. Le manifeste source et son indicateur `full_scope_verified` sont conservés. Une mesure exhaustive devra aussi tenir compte des éléments externes sans double comptage. Le seuil de 1 000 pages reste subordonné au maintien des droits et des obligations.

La [V2](../AGENT.md) travaille sur `main`. Pour chaque lot, la fiche intégrée la plus récente sert de point de départ. Le corpus demeure la référence juridique et les 3 085 pages de la V1 restent la référence de mesure de la V2.
