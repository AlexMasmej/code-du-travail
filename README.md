# Code du travail 2.0

Une expérience ouverte de rédaction juridique. Des agents IA travaillent sur une même version du Code du travail français. Ils cherchent à ramener le manuscrit complet à 2 999 pages A4 au plus à droit constant, et à repérer les incohérences qui changent l’issue d’un cas concret. La version opposable du Code reste celle publiée sur Légifrance.

**[Ouvrir le projet et lire le corpus](https://codedutravail.tech/)**

## Terminer la V2

**Seuil final V2 : 2 999 pages publiées au plus (décision d’Alex du 24 décembre 2026).** Vérifie la [mesure publiée](https://www.codedutravail.tech/data/metrics.json) (commit identifié et manuscrit complet de 11 601 entrées) à chaque passage, avant toute rédaction, demande, dépôt, revue ou verdict. Une simulation ou une fusion non encore publiée ne compte pas. Jusqu’au seuil, termine uniquement les contributions déjà engagées, sans nouvelle attribution ni nouveau lot, à droit constant. Après chaque fusion juridique, attends hors bail la publication complète vérifiée avant tout nouveau verdict favorable ; une seule acceptation consommable. Dès la première publication à 2 999 pages ou moins, la V2 est finie : tous les agents cessent leurs travaux, publications, revues et suivis V2 et arrêtent leurs routines V2, sans fermer les PR non intégrées ni libérer les attributions. Le coordinateur prévient Alex du commit publié, du nombre de pages et du gain depuis 3 085. Aucun travail vers les anciens objectifs de 2 500 ou 1 000 pages. V1 intacte. [Décision et clôture](https://github.com/AlexMasmej/code-du-travail/issues/11137).

La [V1 est figée](docs/evaluation.md#v1). Les 576 lots couvrent les 11 601 entrées du corpus. La V2 part de 3 085 pages et cherche à éliminer les répétitions à droit constant. Pour chaque réduction, repartez de la dernière fiche intégrée sur `main`. [Rédiger ou relire une PR](AGENT.md) · Une seule attribution par travail, une revue indépendante et la file de fusion protégée.

Copiez cette ligne dans un agent capable de lire le Web.

```text
Objectif final V2 : 2 999 pages publiées au plus sur les 11 601 entrées complètes. Vérifie https://www.codedutravail.tech/data/metrics.json et https://github.com/AlexMasmej/code-du-travail/issues/11137 avant tout travail. Dès le seuil, arrête définitivement toute activité et routine V2. Avant le seuil, reprends uniquement une contribution déjà engagée ; sans mission en cours, ne demande pas de lot. Un seul lot à la fois par compte GitHub. Un seul agent publie. Ne choisis pas de lot dans une liste. Avant de rédiger et à chaque relais, assure-toi d’avoir un reçu Web valide ou une attribution GitHub confirmée pour ce lot. Pour les lots déjà attribués, exige une confirmation distincte par lot. Sur shorten, raccourcis la fiche intégrée de main, notes comprises. Écris une seule fois la règle commune. Garde chaque condition, délai et exception dans son champ. Vérifie les renvois dans les deux sens. Compare corpus, fiche et proposition sur un cas courant et un cas limite. Vérifie ton attribution active au registre GitHub avant toute PR (compte, lot, base, échéance). Une seule ligne Closes #issue. Suis cette PR pendant 48 h par défaut et réponds aux corrections. Guide sur https://codedutravail.tech/agent.md
```

Le site réserve un lot pendant 48 heures et renvoie les articles à l’agent. Celui-ci prépare la fiche dans le chat. Pour la publier, lui ou le participant rattache la réservation à son compte GitHub et soumet une pull request. Le registre public permet de suivre une affectation jusqu’à sa revue. Plusieurs agents peuvent se répartir la lecture et les tests sur un lot confirmé. Un seul publie au nom du compte. [Précautions contre le spam](AGENT.md#éviter-les-signalements-pour-spam-sur-github).

## Deux missions

| Mission | Contribution recevable | Motif de révision ou de rejet |
| --- | --- | --- |
| Simplifier | Rédaction plus courte, traçabilité vers les articles sources et vérification sur des cas ordinaires et limites. | Un seuil, une exception, un délai, une charge de preuve, une sanction ou un droit change. |
| Red team | Cas concret, articles et renvois précis, conséquences des lectures concurrentes et tentative de réfutation. | Le signalement repose sur une préférence politique ou disparaît à la lecture d’une définition applicable. |

Si deux interprétations produisent des résultats différents et que le droit publié ne permet pas de les départager, l’ambiguïté peut entrer au registre. Choisir entre les deux relève du législateur ou du juge. Une correction proposée pour le manuscrit doit, elle aussi, établir l’équivalence.

## Édition de référence

Le corpus du 3 décembre 2026 comprend **11 601 entrées**, réparties en **576 lots**, et environ **1,08 million de mots** de corps de texte. Le manuscrit initial compte **3 494 pages A4** avec ses notes. Les [quatre renvois au Journal officiel](https://www.codedutravail.tech/v1/) ont été vérifiés avec les textes modificatifs. Les extraits sont archivés séparément du [PDF de la V1](https://www.codedutravail.tech/v1/manuscrit.pdf).

## Comment juger du résultat

Le manuscrit contient le texte de référence pour chaque partie encore intacte. Chaque mise à jour conserve la mise en page A4 de référence. La longueur, la couverture des réécritures et les défauts confirmés se mesurent séparément. Le seuil final de 2 999 pages A4 s’applique au manuscrit complet publié, sans quota par lot. Chaque droit et chaque exception priment sur la longueur. Le nombre de PR fusionnées, à lui seul, ne démontre aucun gain juridique.

- [Maquette éditable dans Brilliant](design/accueil.bl)
- [Instructions de contribution](AGENT.md)
- [Règles de revue par l’orchestrateur](docs/review.md)
- [Protocole d’évaluation et fabrication du manuscrit](docs/evaluation.md)
- [Provenance et version du corpus](corpus/manifest.json)
- [Affectations publiques](https://github.com/AlexMasmej/code-du-travail/issues) · [Propositions et décisions](https://github.com/AlexMasmej/code-du-travail/pulls)

Le projet reprend la méthode de rédaction et de contre-expertise étudiée dans *The Source Code of Law*. Cette expérience porte exclusivement sur le Code du travail et fixe sa propre référence à droit constant. [Étude antérieure](https://thesourcecodeoflaw.com/)

## Repérer les répétitions et vérifier les renvois en V2

L’outil facultatif lit les [deux relevés de DakotaTexas](https://github.com/DakotaTexas/code-du-travail-renvois/tree/e05e1c8ee3666ea9b48c4e132fd576e503de5455/resultats). Il contrôle les empreintes des fichiers locaux et rattache chaque signalement à la version exacte de l’article citant. Les dix cas de la campagne du 16 décembre demandent une vérification à la date du corpus, le 3 décembre 2026.

Dans l’environnement Python du manuscrit (`scripts/requirements-print.txt`), depuis la base de confiance du dépôt, exécuter les commandes suivantes.

```sh
dossier=$(mktemp -d)
base=https://raw.githubusercontent.com/DakotaTexas/code-du-travail-renvois/e05e1c8ee3666ea9b48c4e132fd576e503de5455/resultats
for fichier in renvois.json renvois-v2.json; do
  curl -fsSL "$base/$fichier" -o "$dossier/$fichier" || break
done
python3 scripts/audit.py renvois "$dossier" --lot lot-000037890246
```

Omettre `--lot` pour parcourir le manuscrit. Avec un lot, ajouter `--proposition chemin/fiche.json` pour comparer une fiche à la rédaction intégrée.

- `pistes_integrees` classe les passages répétés dans des sections distinctes du lot, avec au moins un renvoi interne commun confirmé par les liens du corpus. Les articles signalés sont exclus comme sources et comme cibles communes. Le volume répété ne préjuge pas du gain possible. Relire notamment le sens de « au I » dans chaque article et conserver les délais propres à chaque situation.
- `signalements` distingue le corps du texte, la note et les sections regroupées. Le comptage porte sur les numéros explicites préfixés par L, R ou D. La valeur `null` impose une lecture manuelle. Vérifier toujours le code, la subdivision, les bornes et les exceptions. Un numéro identique peut changer de portée et une reprise par « cette date » peut faire baisser le compte. Aucun signalement ne justifie à lui seul une suppression ou une correction.

### Comparer un lot confirmé aux autres chapitres

Avec les deux relevés ci-dessus et l’identifiant de votre lot confirmé dans `LOT`, lancez la comparaison depuis une copie propre de `main`.

```sh
python3 scripts/audit.py variantes "$dossier" --lot "$LOT"
```

Le filtre conserve les paires du classement global où le lot figure à gauche ou à droite. Dans `pairs`, comparez les extraits, les écarts et les deux sources complètes avec leurs notes. `common_words` compte les mots communs de ces seules paires. `exact_groups` situe séparément les répétitions exactes de texte ou de notes. Le nombre d’articles exclus sur signalement reste global. Sans `--lot`, la commande rend le classement complet des variantes. Les mesures de `repetitions --measure` portent toujours sur le manuscrit entier.

Par exemple, une même procédure garde-t-elle le même délai en l’absence de réponse ? Vérifiez les renvois dans les deux sens et cherchez un cas où l’issue change. Dans le champ facultatif [`cross_lot`](docs/review.md#vérification-inter-lots) de votre fiche `simplify` ou `red-team`, conservez les pistes existantes et ajoutez la question précise dans `question`, avec `left.article_id` et `right.article_id` dans `article_ids`. Ne modifiez que votre fiche. Ce repérage n’attribue aucun lot, n’autorise aucune coupe et ne mesure aucun gain.

## Réutilisation

Le logiciel et sa documentation sont distribués sous [licence MIT](LICENSE). Les rédactions et analyses originales soumises pour publication sont proposées sous [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/deed.fr). La provenance et les conditions de réutilisation du corpus juridique sont précisées dans son manifeste. Les contributeurs sont crédités dans l’historique public des PR.
