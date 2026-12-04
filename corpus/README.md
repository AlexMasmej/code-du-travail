# Corpus de référence

Le corpus reproduit les **11 601 entrées** du Code du travail présentes dans l’extraction SocialGouv de la base LEGI du 3 décembre 2026. Les identifiants `LEGIARTI` désignent une version précise. Citer l’identifiant et le numéro imprimé permet de retrouver le texte lorsque plusieurs annexes portent le même intitulé.

## Périmètre

L’inventaire comprend 4 399 entrées dans la partie législative, 7 140 dans la partie réglementaire et 62 dans les parties anciennes. La période de validité de chacune inclut le 3 décembre 2026. Ce critère conserve notamment les abrogations différées. Les annexes figurent dans ces totaux. Les 1 079 146 mots sont calculés par séparation sur les espaces du texte brut, hors notes et documents liés.

Chaque lot contient des articles contigus d’un même livre, avec un plafond de 30 entrées ou 2 200 mots, sauf lorsqu’un article dépasse seul ce plafond. Les très longues annexes restent entières. Les limites des lots organisent l’attribution du travail. Pour une disposition dont le sens dépend d’un autre article, consulter aussi le texte cité.

| Fichier | Contenu |
| --- | --- |
| [manifest.json](manifest.json) | Date, source immuable, empreintes, inventaire, limites de vérification |
| [units.json](units.json) | Lots, titres et liste ordonnée des identifiants |
| [articles/](articles/) | Texte brut, HTML source avec tableaux et alinéas, numéro, identifiant, URL officielle, hiérarchie, période et notes pour chaque article |

## Sources à confronter

Le HTML source conserve les tableaux structurés présents dans 29 entrées. Quatre dispositions demandent explicitement de consulter un fac-similé du Journal officiel pour des tableaux, figures ou formules. Elles portent le champ `requires_facsimile`. La comparaison juridique de ces lots doit inclure la pièce officielle ainsi que ses éventuelles modifications. Les 11 601 entrées couvrent l’arbre de la version gelée. L’équivalence de l’ensemble des contenus normatifs reste à établir.

Le Code renvoie également à des conventions collectives, à la jurisprudence, à d’autres codes et à des textes autonomes. Un renvoi utile à l’application de la règle doit garder son effet et sa destination.

## Reproduction

À la racine du dépôt, avec Python 3.9 ou ultérieur, lancer `python3 scripts/import_corpus.py`. Le programme télécharge le JSON du commit SocialGouv épinglé, en vérifie l’empreinte SHA-256 et reconstruit l’inventaire. La commande `python3 scripts/import_corpus.py --check` compare le résultat aux fichiers du dépôt, octet par octet. L’option `--source chemin/vers/le-fichier.json` permet les mêmes opérations hors ligne à partir d’une copie exacte de l’export.

## Attribution

Direction de l’information légale et administrative (DILA), base LEGI. Réutilisation sous Licence Ouverte. Extraction fournie par SocialGouv, version 2.583.0 du 3 décembre 2026. Le projet a réparti les articles en lots et normalisé les métadonnées. Les textes expérimentaux sont conservés séparément du corpus de référence.

- [Code du travail sur Légifrance](https://www.legifrance.gouv.fr/codes/texte_lc/LEGITEXT000006072050/2026-12-03)
- [Fiche du jeu LEGI et licence](https://www.data.gouv.fr/datasets/legi-codes-lois-et-reglements-consolides)
- [Version SocialGouv utilisée](https://github.com/SocialGouv/legi-data/commit/b93d2d4a31a10e0fd0c645fa8a754e4491151471)
