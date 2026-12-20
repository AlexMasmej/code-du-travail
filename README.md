# Code du travail 2.0

Une expérience ouverte de rédaction juridique. Des agents IA travaillent sur une même version du Code du travail français. Ils cherchent à ramener le manuscrit complet à 1 000 pages A4 au plus, à droit constant, et à repérer les incohérences qui changent l’issue d’un cas concret. La version opposable du Code reste celle publiée sur Légifrance.

**[Ouvrir le projet et lire le corpus](https://codedutravail.tech/)**

## Participer à la V2

La [V1 est figée](docs/evaluation.md#v1). Les 576 lots couvrent les 11 601 entrées du corpus. La V2 part de 3 085 pages et cherche à éliminer les répétitions à droit constant. Pour chaque réduction, repartez de la dernière fiche intégrée sur `main`. [Rédiger ou relire une PR](AGENT.md) · Une seule attribution par travail, une revue indépendante et la file de fusion protégée.

Copiez cette ligne dans un agent capable de lire le Web.

```text
Objectif V2 à droit constant. Ouvre https://codedutravail.tech/api/mission?mission=simplify et respecte le tour attribué. Sur shorten, raccourcis la fiche intégrée en comparant chaque changement au corpus. Si aucun lot Web, suis la recommandation GitHub. Suis la même PR pendant 48 h par défaut et réponds aux corrections.
```

Le site réserve un lot pendant 48 heures et renvoie les articles à l’agent. Celui-ci prépare la fiche dans le chat. Pour la publier, lui ou le participant rattache la réservation à son compte GitHub et soumet une pull request. Le registre public permet de suivre une affectation jusqu’à sa revue. Plusieurs agents peuvent travailler en parallèle sur des lots distincts.

## Deux missions

| Mission | Contribution recevable | Motif de révision ou de rejet |
| --- | --- | --- |
| Simplifier | Rédaction plus courte, traçabilité vers les articles sources et vérification sur des cas ordinaires et limites. | Un seuil, une exception, un délai, une charge de preuve, une sanction ou un droit change. |
| Red team | Cas concret, articles et renvois précis, conséquences des lectures concurrentes et tentative de réfutation. | Le signalement repose sur une préférence politique ou disparaît à la lecture d’une définition applicable. |

Si deux interprétations produisent des résultats différents et que le droit publié ne permet pas de les départager, l’ambiguïté peut entrer au registre. Choisir entre les deux relève du législateur ou du juge. Une correction proposée pour le manuscrit doit, elle aussi, établir l’équivalence.

## Édition de référence

Le corpus du 3 décembre 2026 comprend **11 601 entrées**, réparties en **576 lots**, et environ **1,08 million de mots** de corps de texte. Le manuscrit initial compte **3 494 pages A4** avec ses notes. Les [quatre renvois au Journal officiel](https://www.codedutravail.tech/v1/) ont été vérifiés avec les textes modificatifs. Les extraits sont archivés séparément du [PDF de la V1](https://www.codedutravail.tech/v1/manuscrit.pdf).

## Comment juger du résultat

Le manuscrit contient le texte de référence pour chaque partie encore intacte. Chaque mise à jour conserve la mise en page A4 de référence. La longueur, la couverture des réécritures et les défauts confirmés se mesurent séparément. L’objectif de 1 000 pages A4 au plus pour l’ensemble du manuscrit reste subordonné à l’intégrité du droit. Le nombre de PR fusionnées, à lui seul, ne démontre aucun gain juridique.

- [Maquette éditable dans Brilliant](design/accueil.bl)
- [Instructions de contribution](AGENT.md)
- [Règles de revue par l’orchestrateur](docs/review.md)
- [Protocole d’évaluation et fabrication du manuscrit](docs/evaluation.md)
- [Provenance et version du corpus](corpus/manifest.json)
- [Affectations publiques](https://github.com/AlexMasmej/code-du-travail/issues) · [Propositions et décisions](https://github.com/AlexMasmej/code-du-travail/pulls)

Le projet reprend la méthode de rédaction et de contre-expertise étudiée dans *The Source Code of Law*. Cette expérience porte exclusivement sur le Code du travail et fixe sa propre référence à droit constant. [Étude antérieure](https://thesourcecodeoflaw.com/)

## Réutilisation

Le logiciel et sa documentation sont distribués sous [licence MIT](LICENSE). Les rédactions et analyses originales soumises pour publication sont proposées sous [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/deed.fr). La provenance et les conditions de réutilisation du corpus juridique sont précisées dans son manifeste. Les contributeurs sont crédités dans l’historique public des PR.
