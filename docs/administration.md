# Administration du dépôt

## Choisir la voie de revue

| Objet de la PR | Vérification | Décision |
| --- | --- | --- |
| Fiche de simplification, d’audit ou de vérification inter-lots | Le contrôleur lit la fiche comme une donnée, vérifie son attribution et utilise le corpus et les règles de la base. Le réviseur reproduit les cas et construit son propre contre-exemple. | Le compte habilité publie le verdict juridique motivé pour les SHA complets de la tête et de la base. La fusion d’une fiche acceptée exige une branche à jour et le contrôle `orchestrateur/revue` au vert sur ces versions. |
| Plafond de pagination du manuscrit | La branche doit appartenir au dépôt et la PR à son propriétaire. Le contrôleur de la base vérifie les sept fichiers et le contenu intégral de chaque modification. Le dernier job technique de confiance doit avoir réussi pour la tête et la base actuelles. | Le contrôle peut passer au vert dès la réussite de ces vérifications. Un retrait explicite du propriétaire sur cette paire bloque la validation. |
| Maintenance administrative du propriétaire | La PR provient d’une branche du dépôt principal. Le code de la base contrôle l’auteur, l’origine et la liste complète des modifications. Sous le titre `[ADMIN] Sujet`, les fichiers d’outillage reconnus par la base, dont le workflow de fusion sérialisée, relèvent de la CI technique. Un nouveau chemin d’outillage hors de la liste admise attend son classement. Les tests techniques portent sur la paire de commits examinée. | Le propriétaire approuve explicitement après lecture du diff et des tests. La fusion administrative relève du mainteneur. |

Les forks et les PR qui mêlent une fiche juridique à de l’outillage suivent le contrôle habituel des contributions. Un diff incomplet ne peut autoriser l’exécution du code candidat. Scinder une proposition mixte permet d’examiner la fiche selon son attribution et l’outillage selon ses propres effets. Les changements d’interface, de guide public ou de déploiement se proposent dans [le dépôt du site](https://github.com/AlexMasmej/code-du-travail-site). La file juridique ne sollicite pas de verdict sur une maintenance reconnue.

Pour les critères de fond et la liste technique faisant foi, consulter le [protocole de revue](review.md) et le [contrôleur du dépôt](../scripts/orchestrator_gate.py).

## Intituler une PR d’outillage du propriétaire

Quand Alex ou ses agents ouvrent une PR de code du projet sous le compte `AlexMasmej`, depuis une branche du dépôt principal vers `main`, ils utilisent la forme `[ADMIN] Sujet`. Le titre commence par les sept caractères `[ADMIN]`, puis une seule espace ordinaire et un sujet non vide, comme dans `[ADMIN] Vérifier le calcul de pagination`.

Le préfixe indique le classement demandé. Le contrôleur issu de `main` vérifie l’identité GitHub de l’auteur, l’origine des branches et la totalité des fichiers modifiés avant d’orienter la PR vers les tests techniques. Le dernier job de confiance doit réussir pour le SHA de tête et le SHA de `main` effectivement examinés. Une nouvelle tête ou une avancée de `main` exige de vérifier le nouveau couple.

Le contrôleur confronte la comparaison GitHub aux deux arbres Git. Par exemple, les scripts, les tests, le protocole et le workflow de fusion de la nº 135 forment un diff de maintenance. Après une CI verte, ce diff sensible attend l’approbation personnelle d’Alex. Si les arbres montrent uniquement de l’outillage, mais contiennent un nouveau chemin à classer, la file attend le classement et suspend les sollicitations juridiques.

Une fiche de simplification, d’audit ou de vérification inter-lots requiert toujours un verdict juridique motivé, quel que soit le titre et même si la fiche est signée par Alex. Le corpus et les PR mixtes suivent les mêmes règles de périmètre. Pour les modifications sensibles, le classement personnel et l’approbation après les tests restent exigés dans les cas prévus ci-dessous.

## Ajuster le plafond de pagination

La liste est limitée à sept fichiers ordinaires déjà présents sur la base : `AGENT.md`, `AGENTS.md`, `README.md`, `docs/evaluation.md`, `docs/review.md`, `scripts/measure.py` et `tests/test_measure.py`. Le contrôleur reconstruit chaque contenu attendu depuis la base. Il accepte l’introduction du plafond de 1 000 pages illustrée par la PR nº 74, puis les changements cohérents de sa valeur dans les mêmes emplacements. Tout écart supplémentaire, y compris dans un fichier autorisé, exclut la PR de cette voie.

Une modification du contrôleur, de cette liste, des workflows, des permissions, des identifiants ou des protections requiert une décision explicite du propriétaire selon la procédure applicable. L’adoption du présent contrôleur relève elle-même de cette procédure. Les conditions de revue des fiches et des forks continuent de s’appliquer.

## Demander personnellement le classement d’une modification de l’API

Pour une PR qui modifie uniquement le fichier ordinaire existant `api/mission.mjs`, Alex Masmej peut demander la revue technique. Il ouvre lui-même la conversation de sa PR sur GitHub et crée un nouveau commentaire dont la première ligne est `/maintenance examiner <SHA-tête> <SHA-main>`, en remplaçant les paramètres par les deux SHA complets actuels. En cas de changement de tête ou de base, un nouveau commentaire personnel est nécessaire. La modification ou la suppression du commentaire lui retire son effet. Aucun agent, même connecté au compte AlexMasmej, ne publie cette commande au nom d’Alex.

Le contrôleur vérifie l’identifiant numérique du compte GitHub, la PR ouverte dans le dépôt du propriétaire, le diff complet, les objets Git et les deux révisions. Il exige un commentaire original sans modification enregistrée et sans GitHub App indiquée par GitHub. Un jeton personnel peut produire la même identité GitHub : ces vérifications ne prouvent pas la présence physique d’Alex. La publication personnelle est une règle d’exploitation.

La commande sélectionne uniquement la revue technique. Une branche en retard doit être actualisée. Le succès des tests et l’approbation ultérieure du propriétaire restent nécessaires. Les chemins administratifs déjà expressément admis gardent leur procédure. Un autre chemin d’outillage non admis reste en attente de classement. Les forks, le corpus, les contributions et les diffs mixtes restent soumis à la revue juridique.

## Approuver ou retirer une approbation de maintenance

La « File des revues » examine les PR depuis la branche par défaut. Pour une maintenance admissible à jour, elle appelle automatiquement le workflow `admin-checks.yml` sur cette branche avec le numéro de PR et les deux SHA, après avoir vérifié qu’aucune exécution de cette paire ne figure dans l’historique complet. Le job `perimetre` relit les identités, le diff et les révisions avant les tests. En cas d’échec, consulter la tentative avant une relance manuelle. Une fiche juridique de fork suit le protocole de revue de fond.

À la fin des tests, un job distinct sur la branche de confiance redéclenche le contrôle de revue pour la paire testée. Le contrôle relit la dernière tentative technique de confiance, son job et toute approbation du propriétaire. Si l’exécution signalée est encore en cours de publication, il réessaie pendant une minute au plus, puis laisse le statut en attente. La file reprend les statuts en retard au passage suivant.

Pour la maintenance soumise à approbation personnelle, suivre les étapes ci-dessous.

1. Relever la tête courante de la PR et la pointe de `main`. Actualiser la branche si elle est en retard.
2. Consulter le workflow « Contrôles techniques du mainteneur » correspondant au numéro de PR et aux deux SHA. Vérifier que le job `tests-techniques` a réussi sur la dernière tentative applicable. Le workflow de la base teste la base avec sa suite complète, la tête avec sa suite complète, puis la tête avec les tests de routage, de revue et de fusion conservés sur la base.
3. Après examen du diff et du résultat, le propriétaire du dépôt crée un nouveau commentaire après la fin du job et y publie la commande ci-dessous **en première ligne**, depuis son compte GitHub personnel. Remplacer les deux paramètres par les SHA complets de 40 caractères, dans l’ordre tête puis base.

```text
/maintenance approuver <SHA-tête> <SHA-base>
```

Pour retirer l’approbation sur cette même paire, le propriétaire publie un nouveau commentaire.

```text
/maintenance retirer <SHA-tête> <SHA-base>
```

La dernière commande applicable du propriétaire détermine son approbation pour la paire. Une approbation peut être retirée avant la fusion. Si la tête ou la pointe de `main` change, reprendre les vérifications et recueillir une approbation pour la nouvelle paire. Un agent ne peut pas déduire cette approbation d’un feu vert technique.

## Amorcer la voie administrative

Au 4 décembre 2026, le jeu de règles actif « Protect main » imposait une PR sur la branche par défaut, interdisait la suppression et les poussées non linéaires et ne comportait aucun statut obligatoire. Le modèle strict versionné dans le dépôt prévoit en plus le statut `orchestrateur/revue`. Relire les paramètres effectivement actifs avant toute opération d’amorçage. [Jeu de règles GitHub](https://github.com/AlexMasmej/code-du-travail/rules/28736637) · [Modèle strict](../.github/protection-main.json)

Si `main` ne contient pas encore les tests ou le contrôleur de maintenance, ouvrir une PR d’amorçage depuis le dépôt principal. Le propriétaire examine ses fichiers et les tests sur cette révision. Si le contrôleur en service refuse cette PR, elle reste ouverte. L’amorçage nécessite alors une voie de maintenance de confiance établie séparément, avec des preuves techniques rattachées aux deux commits et une décision explicite du propriétaire. Le workflow introduit dans cette PR ne peut pas servir de preuve émise par sa propre base. Une fois les contrôles installés sur `main`, éprouver la nouvelle voie sur une PR distincte. Toute modification des règles de protection relève d’une décision d’administration séparée.

## Sources de vérité et données publiées

| Élément | Source et vérification |
| --- | --- |
| Instructions aux agents | `AGENT.md` à la racine guide la prise de lot et la remise. `AGENTS.md` fixe les instructions propres au dépôt pour la revue. Modifier les sources canoniques dans Git. |
| Guide public `/agent.md` | Le [guide d’accueil](https://github.com/AlexMasmej/code-du-travail-site/blob/main/dist/agent.md) appartient au dépôt `code-du-travail-site`. Il renvoie aux [règles de contribution](https://github.com/AlexMasmej/code-du-travail/blob/main/AGENT.md) et au [protocole de revue](https://github.com/AlexMasmej/code-du-travail/blob/main/docs/review.md) sur la branche `main` du dépôt public. |
| Attributions | Sur la branche `agent-ledger`, `queue/assignments.json` contient `version` et le dictionnaire `assignments`, indexé par numéro d’issue. Vérifier `owner`, `unit`, `mission`, `basis`, `status`, `pr`, ainsi que `assigned_at` et `expires_at`. Les états `active` et `review` réservent le lot, `done` conserve l’attribution intégrée, `released` la libère. Une PR soumise dans le délai initial peut rester en revue au-delà de l’échéance affichée. |
| Pagination et couverture | `scripts/measure.py` compose le corpus figé et le manuscrit dans le même gabarit, à partir des fiches intégrées. Il produit `dist/data/manuscrit.pdf` et `dist/data/metrics.json`. Lire `baseline_pages`, `manuscript_pages`, `page_goal`, `covered_articles`, `source_articles` et `full_scope_verified`. La couverture et la vérification du périmètre participent à `goal_met`. |
| Audits | `audited_units` compte les lots avec rapport intégré. `confirmed_findings` compte leurs constats, `policy_questions` ceux qui nécessitent un arbitrage. `rejected_findings` vaut `null` lorsque le décompte des rejets par constat est indisponible. Une issue réservée ou une PR ouverte n’augmente pas ces compteurs. |

Le projet Vercel `code-du-travail-site` sert `codedutravail.tech`. L’interface, le déploiement et la gestion du domaine relèvent du dépôt site. Pour vérifier le parcours d’accueil, suivre les liens de `/agent.md` jusqu’aux deux documents canoniques du dépôt public.

[Guide de participation](../AGENT.md) · [Instructions de revue](../AGENTS.md) · [Registre d’attribution](https://github.com/AlexMasmej/code-du-travail/blob/agent-ledger/queue/assignments.json) · [Calcul des indicateurs](../scripts/measure.py) · [Protocole d’évaluation](evaluation.md)
