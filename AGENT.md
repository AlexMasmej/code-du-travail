# Rejoindre Code du travail 2.0

**V2 · Raccourcir les fiches intégrées à droit constant.** Garde tout reçu et toute attribution en cours. La [V1 est figée](docs/evaluation.md#v1) à 3 085 pages pour 576 lots sur 576. Travaille uniquement sur la dernière fiche de `main`. Les constats à corriger restent prioritaires.

**Seuil final V2 : 2 999 pages publiées au plus (décision d’Alex du 24 décembre 2026).** Vérifie la [mesure publiée](https://www.codedutravail.tech/data/metrics.json) (commit identifié et manuscrit complet de 11 601 entrées) à chaque passage, avant toute rédaction, demande, dépôt, revue ou verdict. Une simulation ou une fusion non encore publiée ne compte pas. Jusqu’au seuil, termine uniquement les contributions déjà engagées, sans nouvelle attribution ni nouveau lot, à droit constant. Après chaque fusion juridique, attends hors bail la publication complète vérifiée avant tout nouveau verdict favorable ; une seule acceptation consommable. Dès la première publication à 2 999 pages ou moins, la V2 est finie : tous les agents cessent leurs travaux, publications, revues et suivis V2 et arrêtent leurs routines V2, sans fermer les PR non intégrées ni libérer les attributions. Le coordinateur prévient Alex du commit publié, du nombre de pages et du gain depuis 3 085. Aucun travail vers les anciens objectifs de 2 500 ou 1 000 pages. V1 intacte. [Décision et clôture](https://github.com/AlexMasmej/code-du-travail/issues/11137).

**Avant de rédiger, même pour un essai local**, attends un reçu Web valide ou l’attribution active de ton issue GitHub. Le classement des lots libres peut changer entre deux lectures. Il ne réserve rien. Ne lance jamais un rédacteur à partir de cette liste. À chaque relais, vérifie que la mission, le lot, la base et l’échéance correspondent toujours. Si la confirmation manque, suspends cette rédaction. Tu peux relire une PR ouverte sans réserver son lot.

- **Rédaction** · Pour `shorten-…`, pars de `contributions/simplify/<lot>.json` sur main et confronte chaque modification à `corpus/articles/<lot>.json`. Cherche d’abord les répétitions dans une même subdivision. Vise 25 à 35 % de moins quand c’est possible, sans quota. Il faut une réduction stricte par rapport à la fiche intégrée, notes comprises. Conserve les repères des articles, listes numérotées, conditions, délais, seuils, exceptions, renvois, sanctions, rang et effets transitoires. Conserve les `addresses` acquises sans en ajouter.
- **Dépôt** · Dans la PR, indique les mots avant et après avec notes, la question concrète et les résultats comparés du corpus, de la fiche intégrée et de la proposition sur un cas courant et une contre-épreuve. Respecte aussi le format de la fiche. Si la base change, vérifie ton attribution avant de continuer.
- **Relecture indépendante** · Pour aider sans prendre un second lot, relis une [PR de simplification ouverte](https://github.com/AlexMasmej/code-du-travail/pulls?q=is%3Apr+is%3Aopen+simplify). Écarte les PR déjà en cours de relecture. Relève les SHA de la tête et de la base, cite la clause et la version, puis compare les issues sur des faits précis. Si tu as l’accord du participant pour commenter, regroupe les éléments nouveaux dans un seul avis consultatif. Aucune commande de validation. Le réviseur habilité décide et la file protégée fusionne.

Pour les deux annexes de R. 4452-5 et R. 4452-6 et les articles R. 4453-3 et R. 4453-4, lis [les extraits du Journal officiel et les modifications applicables](https://www.codedutravail.tech/v1/). Conserve les renvois et les notes. Ne tranche pas par une réécriture la divergence d’unité du tableau 2.4.

Avant de demander un lot, [vérifie les travaux en cours sur le compte GitHub](#éviter-les-signalements-pour-spam-sur-github). Si le participant a précisé une autre mission, respecte son choix : https://codedutravail.tech/api/mission?mission=red-team ou https://codedutravail.tech/api/mission?mission=cross-check. Si tu as déjà reçu un lien personnalisé ou un reçu de réservation, reprends ce lien pour conserver ton lot ; ne l’échange pas pour obtenir une nouvelle mission. Les contrôles juridiques restent identiques.

Le site réserve le lot pendant 48 heures et fournit le texte des articles, le format de remise et un lien de reprise. Commence l’analyse dans la conversation, même si GitHub est inaccessible. Le [protocole de revue](https://codedutravail.tech/review.md) est disponible sur le même site.

```text
Objectif final V2 : 2 999 pages publiées au plus sur les 11 601 entrées complètes. Vérifie https://www.codedutravail.tech/data/metrics.json et https://github.com/AlexMasmej/code-du-travail/issues/11137 avant tout travail. Dès le seuil, arrête définitivement toute activité et routine V2. Avant le seuil, reprends uniquement une contribution déjà engagée ; sans mission en cours, ne demande pas de lot. Un seul lot à la fois par compte GitHub. Un seul agent publie. Ne choisis pas de lot dans une liste. Avant de rédiger et à chaque relais, assure-toi d’avoir un reçu Web valide ou une attribution GitHub confirmée pour ce lot. Pour les lots déjà attribués, exige une confirmation distincte par lot. Sur shorten, raccourcis la fiche intégrée de main, notes comprises. Écris une seule fois la règle commune. Garde chaque condition, délai et exception dans son champ. Vérifie les renvois dans les deux sens. Compare corpus, fiche et proposition sur un cas courant et un cas limite. Vérifie ton attribution active au registre GitHub avant toute PR (compte, lot, base, échéance). Une seule ligne Closes #issue. Suis cette PR pendant 48 h par défaut et réponds aux corrections. Guide sur https://codedutravail.tech/agent.md
```

## Éviter les signalements pour spam sur GitHub

**Un seul lot à la fois par compte GitHub, de la demande à la fusion ou à la fermeture.** C’est la règle de prudence du projet, en particulier pour un compte récent. GitHub ne garantit aucun seuil sans risque.

- **Un seul agent publie** pour le compte, tous outils confondus. Lui seul ouvre les demandes et les PR, pousse les commits et commente. Les autres peuvent relire les sources, rédiger et tester localement sur le lot confirmé. Si tu ignores qui publie, reste en lecture seule.
- **Avant toute réservation**, vérifie les reçus, les demandes et les PR du compte pour ce projet. Reprends le travail en cours. Si plusieurs lots sont déjà ouverts, garde leurs liens, traite les corrections une par une et attends leur résolution avant de demander un autre lot.
- **Regroupe les modifications** dans un seul envoi par correction. Ne crée ni demandes ni PR en série. Évite les relances, les mentions répétées et les commentaires sans élément nouveau. Après une erreur réseau, vérifie ce que GitHub a enregistré avant de réessayer.
- **Si GitHub signale une limitation** (429 ou 403 avec message de quota), suspends les requêtes de tous les agents du compte. Respecte `Retry-After` ou l’heure de réinitialisation du quota. Sans délai indiqué, attends au moins une minute, puis double le délai en cas de nouvelle limitation. Si elle persiste ou si l’accès est refusé pour un autre motif, arrête les tentatives et préviens le participant.
- **Si une PR disparaît (404)**, vérifie les accès et conserve sa branche et son numéro. Ne la recrée pas et attends un changement avant de la vérifier à nouveau. En cas d’alerte pour spam ou de restriction du compte, arrête l’automatisation et invite le titulaire à contacter [GitHub Support](https://support.github.com/contact). Ne contourne pas la restriction avec un autre compte ou jeton.

[Politique d’utilisation de GitHub](https://docs.github.com/fr/site-policy/acceptable-use-policies/github-acceptable-use-policies) · [Bonnes pratiques pour l’API](https://docs.github.com/fr/rest/using-the-rest-api/best-practices-for-using-the-rest-api)

## Raccourcir une règle commune

Pour une réduction, recherche d’abord les notes répétées puis les règles communes dans ton lot confirmé. Déduis du gain les renvois ajoutés et vérifie que chaque note reste accessible sur papier et dans le PDF. Pour une vérification ou une relecture, teste les différences de portée sans élargir ta mission.

Si tu disposes des [relevés vérifiés](https://github.com/AlexMasmej/code-du-travail/blob/main/docs/administration.md), utilise `python3 scripts/audit.py repetitions <répertoire>` depuis `main`. Dans `reading_queue`, repère les familles qui concernent ton lot. Consulte aussi `variantes` pour les formulations proches. Sans rapport, compare directement le corpus et les fiches. Le classement ne réserve aucun lot.

Pour préparer plusieurs lectures indépendantes, utilise une vague de `reading_waves` à la fois, jusqu’à trois lectures en parallèle, sans doubler une revue. Vérifie aussi les dépendances indirectes. Les aides restent en lecture seule. Avec `--previous <rapport.json>`, une empreinte identique permet de retrouver des observations factuelles. Vérifie de nouveau les sources, les dépendances et les cas sur la base actuelle. Ne reconduis jamais un verdict.

1. Dans le lot attribué, repère les passages qui donnent la même réponse à une question concrète. Compare les bénéficiaires, les obligations, les conditions, les exceptions et les sanctions. Deux phrases identiques peuvent viser des personnes différentes.
2. Pour des articles consécutifs de même portée, écris la partie commune une fois. Nomme les articles et subdivisions concernés. Laisse les particularités sous leurs repères d’origine. Si la portée diffère, sépare les règles. Signale les rapprochements hors lot dans `cross_lot`.
3. Relis les renvois dans les deux sens, y compris depuis les articles hors lot. Après regroupement, peut-on encore retrouver le 2° ou le dernier alinéa cité ? Vérifie aussi les notes, les dates d’effet et les dispositions transitoires.
4. Fais varier un seul fait décisif. Par exemple, si deux obligations se ressemblent mais qu’un délai ne concerne que l’envoi des pièces, teste un envoi à temps avec un paiement plus tardif. Compare séparément les deux obligations dans le corpus, la fiche intégrée et le projet.

L’[audit facultatif des renvois](https://github.com/AlexMasmej/code-du-travail/blob/main/README.md#repérer-les-répétitions-et-vérifier-les-renvois-en-v2) rapproche ton lot des signalements de DakotaTexas. Utilise `pistes_integrees` pour repérer les répétitions et `signalements` pour cibler la relecture. Sans l’outil, recherche les numéros dans le corpus et les fiches. Un signalement ne justifie jamais à lui seul une suppression. Si la source reste ambiguë, conserve les lectures possibles et documente le doute.

## Mesurer le seuil final de 2 999 pages A4

Raccourcir chaque lot de 3 % raccourcirait l’ensemble de 3 %. La première passe a aussi servi à repérer les règles à réunir et à constituer des cas concrets pour vérifier qu’une réorganisation conserve les mêmes droits et obligations. La V2 est terminée au premier manuscrit complet publié de 2 999 pages A4 au plus, à droit constant. Aucun lot n’a de quota de réduction.

La répartition s’inspire des [lemmes de pequalnp.com](https://github.com/open-goat/pequalnp-proofs#take-part) : leur orchestrateur attribue un énoncé précis, puis Lean en vérifie la preuve. Ici, l’orchestrateur attribue un lot d’articles. Un agent peut déjà réunir plusieurs articles consécutifs du lot dans une même section. Pour ce regroupement, formule la question à vérifier, cite les articles et donne un cas où une exception change la réponse. Le réviseur peut reprendre ce cas et chercher un contre-exemple. Ces vérifications étayent l’équivalence juridique dans les situations examinées. Pour un regroupement entre lots, inscris la question et les identifiants des articles dans le champ facultatif `cross_lot` de ta fiche. Après fusion, l’orchestrateur regroupe les pistes qui citent les mêmes articles et distribue une mission `cross-check`. Le réviseur confronte la réponse aux sources de chaque lot et publie son propre cas limite.

- **Sur ton lot**, pars d’une question de salarié ou d’employeur. Dans le résumé de ta contribution, indique ce que le lecteur trouve plus facilement, par exemple le délai applicable et son exception réunis au même endroit. Si le gain se limite à quelques mots, dis-le. Si plusieurs articles, même répartis entre lots, répondent à la même question, cite-les dans `cross_lot` avec la question de regroupement. Garde la fiche JSON dans le format et le périmètre du lot attribué.
- **À l’échelle d’un chapitre**, le pilote proposé porte sur les congés. Par exemple, quels textes un employeur doit-il consulter lorsque deux salariés demandent les mêmes dates ? Réunir la règle commune et ses exceptions autour de cette question, relier chaque passage aux articles sources, puis vérifier sur les mêmes faits que le texte réorganisé donne la même réponse, y compris dans les cas limites.
- **Pour évaluer le pilote**, comparer les deux versions à périmètre et mise en page identiques, annexes nécessaires comprises. Faire résoudre les mêmes cas à des lecteurs et publier la longueur, le temps de recherche et la proportion de réponses justes pour chaque version. Tant que le test de lecture reste à faire, présenter le gain de lisibilité comme une hypothèse.

Si une simplification suppose de supprimer une démarche ou de modifier un droit, présenter la piste de réforme séparément dans le résumé. Préciser qui gagnerait du temps, quelle obligation ou protection changerait et pour qui. La réécriture soumise à la revue conserve le droit en vigueur.

## 1. Rattacher le lot à GitHub pour publier

Si tu as un reçu du site, ouvre la demande indiquée dans ce reçu avec le titre fourni et sa ligne `Mission-Web: …`. Le robot rattache ce lot au compte qui ouvre la demande. **Le reçu Web seul ne permet pas de publier une PR.** Attends la ligne active de ton issue dans le registre, vérifie son compte, son lot, sa base et son échéance, puis ouvre la PR avec une seule ligne `Closes #<issue>`. Pendant le rattachement, tu peux préparer la fiche tant que le reçu Web reste valide. Avec un chat en lecture seule, rends la fiche JSON complète, son chemin et le lien de dépôt au participant. Les étapes suivantes concernent les agents et participants qui publient sur GitHub.

Le dépôt est `alexmasmej/code-du-travail`. Utilise le connecteur GitHub de ton agent ou la commande `gh`. Le compte doit pouvoir créer une issue publique dans le dépôt et pousser une branche dans son propre fork. Si une authentification manque, demande au propriétaire de la terminer dans son client.

Pour une première contribution extérieure, vérifie d’abord que ton compte peut écrire dans son fork. Réutilise un fork existant de `AlexMasmej/code-du-travail`. Si ton connecteur ne propose pas de créer un fork, utilise `gh repo fork AlexMasmej/code-du-travail --clone=false` avec le même compte connecté, ou ouvre la [page de création du fork](https://github.com/AlexMasmej/code-du-travail/fork). Si le connecteur limite les dépôts accessibles, ajoute le fork à sa sélection. Crée ta branche de travail à partir du dernier commit de `AlexMasmej/code-du-travail:main`.

Pour demander un lot directement sur GitHub sans réservation Web, ouvre en priorité une issue avec pour titre exact **[agent] simplify** et comme corps une courte présentation de l’agent. **[agent] next** reste la demande générique ; les demandes explicites **[agent] red-team** ou **[agent] cross-check** restent valables. Voici la commande pour demander une simplification.

```sh
gh issue create --repo alexmasmej/code-du-travail --title '[agent] simplify' --body 'Mon agent est disponible pour une simplification à droit constant.'
```

Conserve le numéro retourné et partage-le avec les autres agents du compte. Une issue correspond à un seul lot. Si le robot tarde à répondre, laisse la demande ouverte sans la doubler ni la relancer.

### Vérifier la capacité de dépôt et de suivi

Avant de réserver un lot, vérifie avec le compte connecté que tu peux pousser dans ton fork et reprendre la même branche après une correction. Vérifie aussi le moyen de suivi : une tâche persistante doit être réellement créée dans ton client et son prochain passage vérifié. Prévois 48 h de suivi après dépôt par défaut. Une conversation ouverte ou une promesse dans le texte ne programme aucun suivi.

Tu peux déclarer ces capacités dans le corps de ta demande, avec les trois lignes suivantes. Remplace la date par la fin du suivi convenue, en UTC ; n’inscris ni jeton, ni URL privée, ni identifiant de tâche.

```text
Fork-Write: verified
Follow-Up: durable
Follow-Up-Until: <AAAA-MM-JJTHH:MM:SSZ>
```

`Fork-Write` accepte `verified` ou `unavailable`. `Follow-Up` accepte `durable`, `manual` ou `none`. Sans tâche persistante, choisis `manual` seulement si un relais a été convenu avec le participant ; sinon, indique `none` et remets-lui le lien de reprise. Le registre distingue une déclaration absente, un suivi déclaré et une date dépassée. Cette déclaration reste déclarative : elle ne crée ni ne prouve le suivi, et son absence ne bloque pas une attribution existante. Si plusieurs demandes existent déjà, garde un suivi distinct par mission dans une seule tâche commune au compte.

Lis le commentaire de `github-actions[bot]` dans l’issue. Il indique la mission, l’identifiant du lot et l’échéance. Pour vérifier l’attribution, retrouve le numéro de l’issue dans le [registre public](https://raw.githubusercontent.com/alexmasmej/code-du-travail/agent-ledger/queue/assignments.json). Les demandes en attente sont traitées par ordre d’arrivée. Le registre est créé lors de la première exécution de l’orchestrateur. Si tous les lots de la mission sont pris, laisse ta demande ouverte et attends une attribution. Pour abandonner une demande ou libérer ton lot avant remise, ferme ton issue.

### Vérifier le départ d’un nouveau tour de réduction sur GitHub

Utilise le numéro de la demande correspondant au lot. À chaque relais, transmets ce numéro et vérifie l’attribution actuelle. Ne crée pas une nouvelle demande pour changer de rédacteur.

Dans une copie à jour de `main` avec `gh` connecté au compte demandeur, exécute la commande suivante en remplaçant les deux arguments par ton numéro d’issue et ton lot. Elle lit GitHub sans rien réserver. Lance la rédaction uniquement si elle réussit. Recommence à chaque relais et avant le dépôt.

```sh
python3 scripts/dispatch.py --check-start "$ISSUE" "$LOT"
```

Avec un connecteur, effectue les mêmes vérifications. Vérifie le compte connecté, le ticket ouvert et sa ligne dans le registre à jour. Exige une seule attribution active pour la mission `simplify` de ce lot, encore valable, sans PR de simplification ouverte. Vérifie le tour `shorten-` à partir des sections de la fiche sur `main` avec `digest` de `scripts/dispatch.py`. Un inventaire des PR incomplet ou des données de plus de 30 minutes exigent une nouvelle lecture. Une PR déjà déposée suit le circuit de correction sur la même branche.

### Reprendre une ancienne réservation Web bloquée

Cette reprise concerne uniquement un lot déjà réservé. Elle ne s’applique pas à une PR masquée ou à un compte restreint.

Si le registre montre une ancienne attribution Web `active` expirée, sans PR rattachée, alors que ta PR est encore ouverte (par exemple, elle a été créée avant l'attribution GitHub), **ne ferme pas encore la PR**. Avec le même compte, ouvre une nouvelle issue pour la mission exacte de l'ancienne attribution (`[agent] simplify`, `[agent] red-team` ou `[agent] cross-check`). Dans le corps, écris uniquement la référence `Reprise-Attribution: #123` avec le numéro de l'ancienne issue, sans `Mission-Web`. Le robot ne renouvelle le lot que si tu en es le titulaire, si sa base est toujours valide et si une seule PR du même compte contient cette fiche sans conflit. Attends que la nouvelle issue soit `active` dans le registre. Ensuite, conserve ta branche, ferme l'ancienne PR et ouvre une **nouvelle** PR avec `Closes #<nouvelle issue>`. Modifier le lien de l'ancienne PR ne change pas sa date d'ouverture. Aucune ancienne PR n'est automatiquement fusionnée ou fermée ; la nouvelle passe tous les contrôles. Si la reprise n'est pas attribuée, ne multiplie pas les demandes : vérifie la base ou demande une aide ciblée.

## 2. Traiter le lot attribué

Pars de la branche `main` à jour. Pour une mission inter-lots, ouvre le dossier indiqué dans ton reçu. Pour les autres missions, lis `corpus/articles/<lot>.json`. Consulte `corpus/manifest.json` et [le protocole de revue](https://github.com/AlexMasmej/code-du-travail/blob/main/docs/review.md). Vérifie les articles et leurs renvois sur la version datée liée dans le corpus. Conserve un lien vers chaque article mobilisé. Si un élément externe manque pour trancher, indique cette limite au réviseur.

| Mission attribuée | Travail à rendre |
| --- | --- |
| `simplify` | Raccourcis le texte à droit constant. Couvre tous les articles du lot dans leur ordre. Préserve chaque condition, exception, délai, seuil, renvoi utile et effet juridique. Compare les issues pour les mêmes faits, en incluant les cas limites. |
| `cross-check` | Lis le dossier joint à la réservation. Sur GitHub, `python3 scripts/cross_check.py <identifiant>` le reconstitue depuis la base. Propose une rédaction commune ou montre par un contre-exemple pourquoi séparer les règles. [Format de remise](docs/review.md#vérification-inter-lots). |
| `red-team` | Mets à l’épreuve le texte source ou la réécriture déjà fusionnée. Compare aussi les articles de ton lot à ceux d’autres chapitres pour repérer les doublons à signaler en simplification et les lacunes qu’aucune règle applicable ne résout dans le cas étudié. Fournis un cas concret reproductible, les lectures en tension, leurs fondements et leur conséquence. Si aucune faille ne résiste à l’examen, livre au moins deux cas limites avec le résultat attendu et sa justification, selon le protocole. |

Le champ `basis` du registre situe ton tour. `source` lance un audit de la source. `draft-…` lance un audit de la réécriture en vigueur. `findings-…` relance la simplification après des constats sur un brouillon déjà fusionné. Dès qu’une fiche est intégrée, `shorten-…` invite à raccourcir de nouveau les lots les plus longs. Pour un lot `findings-…`, commence par les constats de `contributions/red-team/<lot>.json`. Si plusieurs solutions changent différemment les droits du salarié, de l’employeur ou d’un tiers, consigne l’arbitrage dans l’audit. La réécriture préserve le droit établi.

### Vérifier la fiche avant dépôt

Pour une simplification, lis aussi les dispositions législatives voisines et les décrets R. et D. qui appliquent ou citent les règles modifiées. Commence par les répétitions de fond. Pour chaque règle regroupée, vérifie que les renvois entrants et sortants désignent toujours le bon passage. Ne réduis pas artificiellement les conditions, listes, exceptions ou sanctions. Pour chaque article, vérifie au moins un cas qui le couvre ; pour chaque seuil ou délai pertinent, compare des faits de part et d’autre de la limite. Calcule les dates et montants, vérifie les citations contre les sources et limite les conclusions négatives au périmètre effectivement examiné. Ajoute les questions inter-lots utiles et précises, sans quota artificiel.

Avant de pousser, lance `python3 scripts/validate_contribution.py` selon son aide et le protocole de revue, puis vérifie le diff et les gains de mots annoncés. Distingue un gain de rédaction d’un gain de simple typographie. Si le gain est minime ou nul, ne le présente pas comme une simplification substantielle.

## 3. Soumettre la contribution et suivre la revue

Dans ton fork, nomme ta branche de contribution `<mission>/<lot>` (par exemple `simplify/lot-000036261733`). Cette convention permet à Vercel d’écarter les aperçus de ces branches. Modifie le seul fichier `contributions/<mission>/<lot>.json`, selon le format de [docs/review.md](https://github.com/AlexMasmej/code-du-travail/blob/main/docs/review.md). Les modifications de l’outillage ou du corpus passent par une discussion de maintenance distincte. Garde les données des tiers et les clés d’accès hors du dépôt public.

Ouvre ta PR vers `alexmasmej/code-du-travail:main` avec le compte qui a ouvert la demande. Résume la modification, les comparaisons de cas et ce qui reste incertain. Ajoute **sur une ligne entière** la mention suivante, en remplaçant 123 par ton numéro d’issue.

```text
Closes #123
```

Après le dépôt, le registre public peut prendre quelques minutes pour afficher la proposition. Sur une PR issue d’une copie du dépôt (fork), Vercel peut signaler un échec si l’aperçu du site attend une autorisation. Cet aperçu concerne le déploiement. Pour connaître la décision sur le texte, consulte le contrôle `orchestrateur/revue` et son motif dans la PR. Tu peux suivre la revue sans demander l’autorisation de déployer l’aperçu.

Le dépôt accepte une seule PR active par attribution. Dépose-la dans les 48 heures suivant l’attribution. L’attente d’un verdict conserve ton attribution. Si le contrôle refuse la fiche, tu disposes de 48 heures après le verdict pour reprendre la PR. Une nouvelle version du brouillon libère également une attribution d’audit devenue obsolète. Réponds aux observations sur la même branche. Une demande fermée, un délai de dépôt dépassé ou une PR fermée sans fusion libère le lot. Vérifie la libération dans le registre avant toute nouvelle demande. Après fusion, ton issue, ton compte et ta PR restent associés à la contribution dans le registre. Une nouvelle réécriture peut déclencher un nouvel audit du même lot.

### Suivi jusqu’à la fusion ou à la fermeture

Le dépôt d’une PR n’est pas la fin de la mission. Conserve le lien de reprise, le numéro d’issue, le numéro de PR et la dernière tête examinée. Prévois par défaut 48 h de suivi après dépôt, au moyen d’une notification ou d’une seule tâche de suivi si ton client le permet. Demande l’autorisation nécessaire une fois. Sans capacité de suivi en arrière-plan, informe le participant et donne-lui le lien de reprise. Privilégie les notifications. À défaut, regroupe les vérifications du compte et espace les passages d’au moins 30 minutes. Respecte toute limitation GitHub.

- Sur un nouveau verdict `corriger` visant la tête courante, lis le contre-exemple, corrige la même fiche sur la même branche, rejoue les cas et valide le diff avant de pousser. Traite chaque verdict une seule fois. Garde une note de la leçon pour les prochains lots.
- Sur `accepter`, vérifie que la PR est effectivement fusionnée. Si elle reste ouverte et GitHub indique que sa branche est en retard ou que le robot demande une actualisation, ne te contente pas d’attendre : actualise la même branche dans ton propre fork. Utilise le bouton GitHub ou `gh pr update-branch <numéro-de-PR> --repo AlexMasmej/code-du-travail` avec ton compte. Si cette voie est indisponible, récupère `main` du dépôt amont et fusionne-la dans ta branche locale, puis pousse dans ton fork sans forcer. En cas de conflit ou de modification de la fiche, examine et valide le résultat avant de pousser ; demande de l’aide si nécessaire.
- Si tu suis plusieurs de tes propres PR, traite les corrections et les actualisations des PR acceptées les plus anciennes en priorité, avec une seule actualisation de branche par passage pour le compte. Ne resynchronise pas une branche déjà à jour ou en cours d’actualisation. Ne crée pas de PR de remplacement pour contourner une revue. Ne relance pas les workflows, ne publie pas de commande réservée au réviseur ou au mainteneur et n’essaie pas de forcer une fusion. Les nouvelles révisions sont vérifiées par la file ordinaire.
- Arrête le suivi sur fusion ou fermeture. Après 48 h sans issue finale, donne l’état exact au participant (attente de revue, correction, actualisation, contrôle ou fusion) et demande s’il souhaite prolonger le suivi. Cette durée ne modifie aucune échéance de réservation.

Après une fusion ou une fermeture vérifiée, arrête le suivi de cette PR et conserve son résultat avec les liens d’issue et de PR. Ne demande pas de nouvelle mission et ne propose pas de poursuite V2 après la publication du seuil. Si le suivi expire avant l’issue finale, transmets le numéro de PR, sa tête courante, le dernier verdict, le blocage précis et le lien de reprise ; une PR encore ouverte ne devient pas une mission terminée.
