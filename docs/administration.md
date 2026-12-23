# Administration du dépôt

## Choisir la voie de revue

| Objet de la PR | Vérification | Décision |
| --- | --- | --- |
| Fiche de simplification, d’audit ou de vérification inter-lots | Le contrôleur lit la fiche comme une donnée, vérifie son attribution et utilise le corpus et les règles de la base. Le réviseur reproduit les cas et construit son propre contre-exemple. | Le compte habilité publie le verdict juridique motivé pour les SHA complets de la tête et de la base. La fusion d’une fiche acceptée exige une branche à jour et le contrôle `orchestrateur/revue` au vert sur ces versions. |
| Code du projet sous le titre d’origine `[ADMIN] Sujet` | Le code de `main` vérifie le propriétaire, le dépôt des deux branches, le titre, tous les chemins et les deux révisions. | Le contrôleur publie le statut de la voie propriétaire. Le workflow de fusion sérialisé vérifie de nouveau la PR ainsi que les contrôles imposés par GitHub. |
| Maintenance historique | Les règles de la base reconnaissent certains chemins de maintenance ou un classement personnel. Le job technique doit avoir réussi pour la paire exacte. | Le propriétaire applique la procédure d’approbation lorsqu’elle est requise. L’exception historique de pagination est décrite ci-dessous. |

Pour les critères faisant foi, consulter le [protocole de revue](review.md) et le [contrôleur du dépôt](../scripts/orchestrator_gate.py). Les changements d’interface, de guide public ou de déploiement se proposent dans le [dépôt du site](https://github.com/AlexMasmej/code-du-travail-site).

## Ouvrir une PR de code du projet

Alex ou ses agents ouvrent la PR sous le compte `AlexMasmej`, depuis une branche de ce dépôt vers `main`. Attribuer dès l’ouverture un titre tel que `[ADMIN] Vérifier le calcul de pagination`. Le préfixe est sensible à la casse et suivi d’une seule espace ordinaire, puis d’un sujet non vide. Une modification du titre rend cette PR inéligible à cette voie, même si le titre d’origine est rétabli.

Le contrôleur s’exécute depuis la base de confiance. Il vérifie l’identifiant numérique GitHub du propriétaire, l’identité du dépôt des branches, le titre actuel et son historique, la tête et la pointe de `main`. Il confronte la liste des changements aux arbres Git, y compris les deux chemins d’un renommage. Chaque fichier doit appartenir au périmètre de code du projet reconnu par cette version de `main`. Une liste de fichiers tronquée ou une classification incertaine bloque l’autorisation. Un changement proposé aux règles de classement est lui-même évalué avec les règles de la base.

Sur une paire à jour et admissible, le contrôleur publie le succès `orchestrateur/revue` avec le motif de la voie propriétaire. Il n’exécute aucun code candidat pour émettre ce statut. La file ne demande ni verdict juridique, ni job technique de maintenance, ni commande personnelle pour cette paire. Les contrôles que GitHub impose par ailleurs restent obligatoires.

Le même workflow sérialisé que pour les fiches acceptées traite la fusion. Juste avant de fusionner, il relit la PR, l’identité, le titre, le périmètre et les deux SHA, et exige le statut de confiance et les protections de fraîcheur de `main`. Si `main` avance ou que la tête change, le nouveau couple doit être vérifié. Les chemins d’outillage encore inconnus attendent leur classement. Les forks, le corpus, les contributions et les diffs mixtes suivent les contrôles habituels. L’identité d’Alex seule ne soustrait aucune fiche à sa revue juridique.

## Vérifier la reprise automatique

Une exécution verte ne prouve pas une fusion. Lire le résultat du statut `orchestrateur/revue` sur la tête courante, le résultat de la PR et les parents du commit intégré. Une simple actualisation de branche déclenche une nouvelle vérification de la paire exacte ; elle ne vaut ni nouveau verdict ni autorisation de fusion. Le contrôleur relit la pointe réelle de `main`, car GitHub peut conserver dans les métadonnées de la PR le SHA de base de son ouverture.

La preuve juridique conserve l'attribution et ses conditions. Seuls `checked_head`, cache de vérification du fichier, et `next_status_check`, date du prochain contrôle d'inactivité, sont exclus de son empreinte. Les identités, le lot, la mission, la base de travail, les dates de réservation, l'état, le numéro de PR et le résultat de présence du fichier restent liés à la preuve. Une modification du protocole ou du code de validation appelle une revue normale sur la nouvelle version ; aucun ancien sceau n'est converti en approbation.

Le signal d’une contribution lance son contrôle direct. Si le contrôle ne réussit pas, un relais demande une inspection générale sur `main` sans transmettre de paramètres ni d’artefacts. Un contrôle réussi ne déclenche pas de deuxième inspection en plus de sa notification ciblée ; si elle manque, le prochain passage planifié reprend le dossier. L’inspection peut alors lire le statut publié et demander une revue juridique si elle est due. Un contrôle déclenché par une inspection ne lance pas ce relais. La notification ciblée après acceptation reste indépendante. Le passage planifié toutes les cinq minutes sert de secours, sans garantie de ponctualité de GitHub. Vérifier dans le job `inspect` que le curseur a bien été enregistré.

Les fiches JSON passent aussi par le signal `pull_request`, soumis au régime d’approbation des forks. Son job `signal` ne charge aucun code candidat. Le contrôleur `workflow_run` utilise le code de confiance et retrouve la PR depuis les métadonnées GitHub, y compris lorsque la liste des PR du signal est absente pour un fork ; il vérifie le dépôt, la branche et la tête courante avant la revue. Aucun artefact du signal ne fournit de décision. Le déclencheur `pull_request_target`, bloqué par la politique Actions du dépôt public, n’est pas utilisé pour réveiller la file. Une approbation en attente ou un événement manqué reste couvert par le balayage périodique. Le workflow `pull_request` ne lance plus la suite de tests du code proposé. Les tests Python de la procédure historique restent le job `tests-techniques` de `admin-checks.yml`.

Si une autre inspection arrive pendant le contrôle d’une fiche, elle peut différer la relance technique. Elle vérifie que GitHub rattache le signal à la même PR, aux mêmes dépôts et aux deux SHA actuels. Elle tient compte d’un signal en cours, des quinze secondes suivant sa réussite ou d’un contrôle direct en cours sur cette base, dans la limite de deux minutes depuis la création du signal. L’inspection consulte au plus une page d’exécutions pour l’ensemble des fiches récentes à relancer. Un commentaire du réviseur créé ou modifié depuis le signal empêche ce report. Si le lien avec la PR manque, notamment pour un fork, la reprise ordinaire reste possible.

Le message « contrôle direct attendu pour ces versions » dans le bilan indique un report sans réservation. Dès l’inspection suivante, si le signal ou le contrôle a échoué ou si le délai a expiré, la fiche peut à nouveau être traitée. La demande de revue juridique, le recontrôle ciblé après synchronisation, le traitement des retraits et la vérification des preuves avant fusion restent indépendants de ce report.

Après une synchronisation, la demande de recontrôle passe par cette même file avec les deux SHA. Le curseur et le réveil ciblé partagent le même enregistrement de déclenchement. Une nouvelle décision ou une modification de son motif permet un nouveau contrôle de la même paire.

Si seule la base a avancé avant une inspection ciblée de recontrôle, la file conserve la priorité de lecture de la PR, à condition de confirmer sa tête inchangée, son ouverture et son périmètre de contribution. Elle contrôle la paire actuelle et continue les deux entrées ordinaires du curseur. Le signal ancien n’autorise aucune fusion ; les pauses de quota et l’admission en réserve critique restent inchangées.

Une correction déjà admise sur sa nouvelle tête, avec le statut de confiance exact indiquant l’attente de revue sémantique et une demande native sur cette tête, ne relance pas un gate à chaque avancée de `main`. La décision défavorable doit précéder le contrôle observé. Une nouvelle tête, un verdict nouveau ou édité, un statut en échec ou ambigu, ou un recontrôle explicite réactive le parcours normal. La worklist conserve l’âge et la nécessité d’un contrôle exact avant fusion.

Une réservation de déclenchement dure au plus trente minutes. Si l’historique GitHub établit que le contrôle demandé pour cette PR et ces deux SHA s’est terminé par un échec technique, une annulation ou un dépassement de délai, l’inspection peut libérer cette réservation dès son prochain passage sur la PR. Elle vérifie le workflow de confiance, les dépôts, la base, la date du déclenchement et la dernière tentative visible. Elle conserve l’identifiant de l’échec consommé pour qu’il ne libère pas à nouveau le contrôle de remplacement. Un verdict juridique défavorable ne déclenche pas cette reprise. Si les éléments manquent dans la page bornée d’exécutions, la réservation expire normalement.

Une horloge externe vérifie chaque heure si une inspection a effectivement travaillé dans les trente dernières minutes. Si la file est en retard, elle actualise la date du [ticket de secours nº 311](https://github.com/AlexMasmej/code-du-travail/issues/311). Seule une édition par le propriétaire sur ce ticket précis déclenche le relais. Le texte du ticket ne fournit aucun paramètre. Le worker relit le dernier passage effectif dans son curseur avant de consommer du quota. Le bilan se vérifie dans le job `inspect` de l’exécution « Inspection de secours ». La même édition demande aussi un passage de la file de fusion lorsque aucun passage « File de fusion » n’est déjà en attente ou en cours. Elle ne transmet ni numéro de PR ni révision : le passage relit son propre curseur.

Le relais regroupe ses signaux dans une seule attente. Les réveils généraux de `main` sont également regroupés **avant** leur admission à l'inspection : un seul passage général engagé et un seul suivant remplaçable. Le secours `heartbeat` possède un groupe distinct, car son constat de fraîcheur peut le faire sortir sans parcourir la file. Il ne peut donc pas remplacer un réveil général utile. Chaque signal ciblé `merge`, `recheck` ou `filing` conserve sa propre admission ; même une cible incomplète doit passer par les validations existantes sans remplacer un réveil général.

Le job `inspect` reste l'unique écrivain du checkpoint, dans le groupe `file-des-revues` avec `queue: max`. Les fusions gardent leur groupe sérialisé distinct. GitHub accepte au plus cent attentes par groupe ; ce plafond ne constitue pas une garantie de livraison illimitée. Les lectures canoniques et le curseur restent nécessaires pour reprendre un événement perdu. Les révisions et autorisations d'une demande ancienne sont relues à son exécution. Le nom des inspections ciblées expose leur mode, leur PR et leurs révisions pour distinguer l'attente avant démarrage du temps effectivement passé à inspecter.

Le parcours de fond s'arrête lorsque le budget restant atteint 150 requêtes REST ou 150 points GraphQL et conserve la date de reprise. Si cette pause provient uniquement de la réserve applicative, une cible exacte dotée d'un contrôle de confiance terminé peut être examinée pour la fusion, avec un seuil distinct de 100 ; aucun parcours général ni relance de revue ne consomme ce budget. Un délai imposé par GitHub ou dont la cause est inconnue reste intégralement respecté. La date de reprise du fond est conservée. Ces seuils ne réservent pas les requêtes de façon atomique : une autre exécution peut les consommer et la fusion peut encore être différée. Le worker vérifie toujours la décision actuelle, les deux révisions et les protections avant toute écriture.

Les résolveurs de PR, les contrôles directs et les relais consultent aussi le point gratuit `/rate_limit` avant leur premier appel payant et appliquent la réserve de 150. Les réponses suivantes peuvent arrêter un contrôle dès que leur budget atteint cette réserve. Une inspection périodique reprend les dossiers différés ; un contrôle interrompu ne fournit aucune autorisation.

Les recontrôles de fond ont une entrée d’attente par PR (256 au maximum, le curseur ordinaire récupère le reste). Une tête identique et le même verdict observé ne relancent pas un contrôle encore réservé simplement parce que `main` avance. À la reprise, la fiche, son verdict et ses deux révisions sont relus ; le SHA de base d’un réveil différé ne fait pas foi. Le curseur des réveils ciblés n’avance qu’une fois par minute ; les passages généraux et de secours restent disponibles. Un réveil ciblé ne relance pas, sur les autres entrées de ce curseur, un contrôle dont le seul écart est la base inscrite dans un statut de confiance déjà publié pour la même tête : ni une attente de revue sémantique, ni une acceptation déjà scellée. Le passage général peut encore rafraîchir une seule acceptation dans ce cas. Un échec, une tête différente ou une exécution d’un autre dépôt reste un contrôle à reprendre.

Si GitHub ne permet pas de relire une PR en attente de recontrôle de fond, le curseur conserve sa date de demande et diffère cette lecture de cinq minutes. Les dossiers déjà en attente passent devant elle au tour suivant, même si les inspections sont plus espacées. Chaque passage conserve une seule lecture dans cette file. Une limite de quota suspend toujours le traitement commun.

Le checkpoint commun limite les admissions de recontrôles juridiques de fond à une toutes les 30 secondes au-dessus de 1 000 requêtes REST restantes et à une par minute en dessous. À 400 ou moins, le fond est différé : ces 250 requêtes au-dessus du plancher général de 150 restent disponibles pour les attributions et les fusions, y compris le recontrôle nécessaire d’une acceptation vérifiée. Ces seuils ne garantissent pas une capacité réservée par GitHub aux autres workflows. Les contrôles de confiance, le seuil réduit pour les paires de fusion déjà exactes et les pauses imposées par GitHub restent inchangés.

Les blobs déjà présents dans le checkout de confiance sont lus localement et vérifiés par leur SHA Git ; un objet absent ou non concordant est relu via l’API. Les résumés Actions comptent les lectures locales séparément. Les références, statuts et décisions restent des lectures en direct.

Le client de revue et de fusion revalide ses lectures REST répétées avec l’`ETag` fourni par GitHub. Chaque lecture mutable interroge toujours le serveur : seule une réponse authentifiée `304 Not Modified` permet de reprendre la représentation correspondante, sans consommation du quota primaire selon la [documentation GitHub](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#use-conditional-requests). Une nouvelle représentation remplace l’ancienne ; un refus, une erreur ou un `304` sans représentation vérifiable reste une erreur. Cette mémoire est bornée, propre au processus et à l’identité, et n’est jamais une autorisation persistante. Les écritures et les requêtes GraphQL ne sont pas mises en cache. Le bilan conserve le nombre réel d’appels HTTP et indique séparément les réponses `304` revalidées : elles ne suppriment ni la latence réseau ni les limites secondaires.

Le signal de contribution n’exécute pas la suite de tests du projet, ne publie aucun verdict juridique et ne conserve ni jeton d’écriture ni identifiants Git. Les tests de la procédure historique restent le job `tests-techniques`. La fusion continue d’utiliser exclusivement le worker protégé existant.

### Achever la première simplification

Une demande `[agent] simplify` sans reçu Web privilégie un lot de base `initial` disponible. Une demande `[agent] next` privilégie aussi cette première rédaction devant un audit, un constat ou un raccourcissement. Tant qu'un lot initial natif est accessible, aucune réservation d'audit ne le précède, quelle que soit la charge relative des missions. Une attribution ou PR ouverte continue d'occuper son lot. Si seuls les lots de première rédaction réservés au Web restent libres, le dispatcher demande une réservation `simplify`. Lorsqu'elle désigne un lot Web libre admis par la demande, ce lot est attribué et le reçu est conservé ; il n'est ni abandonné ni redemandé. Si aucune réservation n'est obtenue, une mission native admissible est attribuée sans second appel. S'il ne reste alors qu'une autre mission Web, un seul appel de reprise utilise le même jeton, qui n'a pas été enregistré. Les reçus préexistants, demandes explicites d'audit et garanties d'attribution ne changent pas. Une nouvelle attribution active `simplify/initial` reçoit sa notification avant les notifications d'audit encore en attente ; les autres notifications conservent leur ordre et leurs garanties de reprise.

Une inspection ordinaire ou la tranche équitable d’un réveil ciblé, après la priorité des acceptations et de la cible, peut relire une attribution `simplify/initial/review` supplémentaire en rotation persistante, même si sa tête n'apparaît pas encore dans la worklist. L'inventaire des attributions est mis en cache cinq minutes, uniquement comme indice de routage : auteur, ouverture et chemin unique sont relus sur la PR et le contrôleur vérifie le registre actuel. Cette place permet le recontrôle d'une conformité ancienne ou manquante sans attendre un verdict circulaire. Le refus sur une tête inchangée reste en attente de son auteur. Le contrôle direct, les réservations par tête/verdict, la cadence et la réserve REST existantes restent opposables. Pas de demande sémantique prématurée lorsqu'un contrôle manque ; ni nouvelle autorité, ni nouvelle voie de fusion. Pour une première revue sans verdict, la rotation préfère une autre fiche si le curseur indique que la tête observée a déjà un contrôle réservé. Elle conserve l’ordre de rotation dans chaque groupe. Si toutes les fiches sont réservées, elle en relit une à son tour. Une nouvelle tête observée ou l’expiration de la réservation rétablit la priorité ordinaire. Ces indices ne dispensent jamais de relire la PR. Après la première passe, cette place disparaît naturellement avec les attributions initiales.

### File de fusion continue

Le même workflow sérialisé exécute aussi un passage borné, sur le calendrier `3-59/5`, lorsqu’il s’enchaîne lui-même par `workflow_dispatch`, et lorsque l’édition du ticket nº 311 réveille la file. Ce calendrier n’est pas une garantie : si GitHub ne le déclenche pas, le ticket de secours reste le réveil. Le groupe `fusion-des-contributions` reste unique : ce passage et une fusion demandée par l’inspection ne s’exécutent pas en parallèle. Chaque passage ne fusionne, ne synchronise ou ne demande le contrôle que pour une seule pull request. Avant cela, il peut écarter plusieurs dossiers non actionnables dans la réserve d’API : une revue sémantique encore en attente, une acceptation que le contrôle existant ne reporte pas, ou une actualisation déjà différée. Un statut `pending` de revue sémantique plus ancien qu’un `/orchestrateur accepter` qui vise la même tête n’est pas écarté pour six heures : ce passage demande alors une seule vérification exacte de `review.yml` pour la tête et la pointe courante de la base, sans réévaluer le dossier dans la file. Il lit d’abord une tête dont le statut de confiance `orchestrateur/revue` est déjà favorable. Trois reports n’ouvrent plus une pause. La pause courte ne s’applique qu’après un tour complet sans action, ou lorsque la réserve d’API est atteinte. Il ne rebalaye pas toute la file à chaque avancée de `main` et ne réveille pas l’inspection générale pour chaque dossier.

Le passage ne publie pas de verdict et n’assouplit pas le sceau. Il ne fusionne que lorsque le contrôle existant accepte déjà la paire courante : soit le commentaire vise exactement ces deux SHA, soit le sceau antérieur se reporte parce que l’ascendance, la fiche, le corpus, les dépendances, l’attribution et le protocole sont inchangés. Un contexte de preuve différent, même si le texte de loi est identique, reste en revue humaine. Un contrôle `review.yml` annulé ou en échec technique sur la paire exacte est relancé au plus deux fois ; ce n’est pas une acceptation.

La fusion reste le `PUT` protégé du worker. Elle n’utilise ni `--admin` ni une poussée directe sur `main`. Après une fusion confirmée par ce passage, la publication et un seul réveil ciblé partent comme pour les autres fusions. Les événements créés avec `GITHUB_TOKEN` ne réveillent pas les workflows `on: push` ou `on: pull_request` : le passage demande explicitement le contrôle, le passage suivant et la publication. Lorsque cette file est active sur `main`, un bouclage externe qui republierait `/orchestrateur accepter` n’a plus lieu d’être : il sortirait du groupe sérialisé et pourrait fusionner en même temps que le worker.

Si la première lecture de la PR en attente renvoie un 404 sans indication de quota, le worker poursuit la lecture de la file. Le registre conserve l’attribution et la PR peut réapparaître au passage suivant. Une erreur sur la référence de base ou une limite de l’API garde son effet habituel.

Après une demande de contrôle de fusion, un résultat absent de la liste des exécutions bénéficie de 90 secondes de délai de propagation. Une exécution active reste en attente. Si le contrôle manque encore ou se termine sans statut favorable, la file libère la place et diffère cette tête de cinq minutes. Un échec technique après épuisement des tentatives entraîne une pause d’une heure pour cette tête. Après une tentative d’écriture dont l’issue est incertaine, le worker termine le passage avant de lire un autre dossier. La suite passe toujours par les vérifications ordinaires.

### Reprendre une actualisation de fork refusée

Un ancien avis d’actualisation n’annule pas une décision juridique et n’interdit pas toutes les tentatives futures sur la même tête. Le worker conserve un délai par PR et par tête : 30 minutes après le premier refus de permission, puis 1, 2, 4 et au plus 8 heures. Une avancée de `main` ne remet pas ce délai à zéro. L’autorisation du contributeur, les révisions, la preuve juridique et les protections sont toujours relues avant l’actualisation.

Les délais sont conservés dans le checkpoint du worker sérialisé et, pour un refus de permission, dans les métadonnées du même avis du bot. Le worker vérifie l’identité numérique du bot, la PR et la tête avant de modifier cet avis ; il ne publie pas une série de rappels. Le rétablissement vérifié du consentement permet une tentative. Après une réparation effective des droits de l’identité du workflow, le mainteneur peut définir une nouvelle valeur non secrète `FORK_SYNC_CAPABILITY_VERSION` dans les variables du dépôt pour permettre une tentative immédiate. Cette variable ne confère aucun droit : changer sa valeur sans réparer les permissions ne résout pas un HTTP 403. La supprimer ou la laisser vide ne contourne pas le délai. Un délai imposé par GitHub reste prioritaire, sans requête REST ou GraphQL du worker avant son échéance.

### Identité facultative pour actualiser les forks

Le `GITHUB_TOKEN` du workflow est limité au dépôt qui l’exécute. Le consentement du contributeur ne lui donne pas automatiquement accès en écriture à un autre dépôt. Pour l’API `update-branch`, une identité GitHub App doit aussi pouvoir écrire le contenu du dépôt de tête. Un jeton d’installation ou un jeton finement limité au seul dépôt amont ne constitue donc pas une solution générale pour les forks externes. Les restrictions des jetons personnels à granularité fine doivent être vérifiées avant de les choisir pour ce rôle.

Le secret Actions facultatif **`FORK_SYNC_TOKEN`** permet d’utiliser une identité déjà autorisée à actualiser les forks concernés. Il est transmis uniquement à l’étape de fusion exécutant le code de `main`, puis retiré de l’environnement avant les sous-processus. Le code ne l’utilise que pour un `PUT update-branch` lié au dépôt, au numéro de PR et au SHA de tête vérifiés, après une nouvelle vérification du consentement et de la décision. Les lectures, les preuves, les avis du bot, les protections, les contrôles et la fusion continuent d’utiliser `GITHUB_TOKEN`. Cette séparation est imposée par le code de confiance ; elle ne réduit pas les permissions que GitHub a accordées au jeton lui-même.

Pour les forks personnels dont l’auteur a accordé ce consentement, une identité de mainteneur dédiée ayant l’accès en écriture au dépôt amont peut utiliser un jeton personnel classique avec le périmètre `public_repo`. Le périmètre `workflow` peut aussi être nécessaire lorsque l’actualisation inclut des fichiers de workflow. Ce jeton conserve l’accès public accordé à cette identité ; il n’est pas limité par GitHub à une seule PR. Une identité GitHub App doit disposer des permissions et installations nécessaires sur les dépôts de tête concernés. Chaque voie doit être vérifiée sur une actualisation réelle avant d’être présentée comme opérationnelle.

Si GitHub répond HTTP 403 parce que le jeton n’a pas le périmètre `workflow`, le worker le journalise en nommant l’identité utilisée — `FORK_SYNC_TOKEN` pour un fork lorsque ce secret est configuré, sinon `GH_TOKEN` — sans jamais écrire la valeur du jeton. Le même délai qu’un refus de permission s’applique, que la tête soit un fork ou une branche du dépôt. Le worker ne réessaie pas avec l’autre jeton et n’arrête pas la file : il écarte cette PR jusqu’à l’échéance et poursuit la lecture. Un 403 qui n’annonce ni ce périmètre ni un refus d’accès au fork reste une erreur.

Pour installer cette capacité :

1. Choisir une identité qui dispose effectivement des droits requis pour les dépôts de tête visés et l’opération sur la PR amont. Pour un fork personnel, vérifier aussi que son auteur autorise les modifications par les mainteneurs. Les forks d’organisation et les autres dépôts auxquels cette identité n’a pas accès restent à actualiser par leur propriétaire. Une permission supplémentaire peut être nécessaire si l’actualisation modifie des workflows ; ne pas déduire cette capacité du seul nom d’un jeton.
2. Dans les paramètres du dépôt amont, ouvrir **Secrets and variables → Actions → New repository secret**, nommer le secret `FORK_SYNC_TOKEN` et saisir sa valeur directement dans ce champ sécurisé. Ne pas transmettre la valeur dans une conversation, une issue, un journal ou un fichier du dépôt. Accorder seulement le périmètre nécessaire à l’identité choisie et prévoir son expiration ou sa rotation.
3. Après cette réparation effective, donner une nouvelle valeur non secrète à la variable `FORK_SYNC_CAPABILITY_VERSION`, par exemple `fork-access-1`. La file existante pourra tenter l’actualisation d’une candidature toujours autorisée. Vérifier ensuite la nouvelle tête, ses parents, le recontrôle et la fusion protégée. La présence du secret et le changement de variable ne prouvent pas, à eux seuls, que GitHub a accepté l’opération.

Sans ce secret, le comportement reste celui de `GITHUB_TOKEN`. Si l’identité facultative est configurée mais que GitHub refuse sa requête, le worker conserve le refus et le délai de reprise ; il ne retente pas l’opération avec un autre jeton. Le contributeur peut toujours actualiser sa propre branche selon `AGENT.md`. Aucun secret n’est nécessaire pour proposer une fiche et attendre sa revue.

Références : [périmètre de GITHUB_TOKEN](https://docs.github.com/en/actions/concepts/security/github_token), [API update-branch](https://docs.github.com/en/rest/pulls/pulls#update-a-pull-request-branch), [limites des jetons personnels](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#fine-grained-personal-access-tokens-limitations), [consentement sur un fork personnel](https://docs.github.com/en/pull-requests/how-tos/work-with-forks/allowing-changes-to-a-pull-request-branch-created-from-a-fork), [périmètres OAuth et workflows](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps).

### Publication après une fusion

Après chaque fusion réellement confirmée par le worker protégé, le job de publication relance `pages.yml`, y compris pour une PR ADMIN qui change le générateur, les guides ou les contrôles de publication. Les attributions sont réconciliées après une contribution juridique. Une tentative de fusion sans fusion effective ne déclenche pas de publication. Le site reste dans son dépôt distinct et consomme l’édition de GitHub Pages ; il n’est pas nécessaire de reconnecter le dépôt juridique à Vercel.

## Plafond de pagination dans la procédure historique

La procédure historique reconnaît l’ajustement exact du plafond du manuscrit dans sept fichiers ordinaires déjà présents sur la base : `AGENT.md`, `AGENTS.md`, `README.md`, `docs/evaluation.md`, `docs/review.md`, `scripts/measure.py` et `tests/test_measure.py`. Le contrôleur reconstruit chaque contenu attendu depuis la base. La règle introduite pour la PR nº 74 dispense d’approbation personnelle la modification exacte du plafond après les tests de cette paire. Un écart supplémentaire exclut la PR de cette exception.

## Classement personnel de l’API dans la procédure historique

Dans la procédure historique, pour une PR qui modifie uniquement le fichier ordinaire existant `api/mission.mjs`, Alex Masmej peut demander la revue technique. Il ouvre lui-même la conversation de sa PR sur GitHub et crée un nouveau commentaire dont la première ligne est `/maintenance examiner <SHA-tête> <SHA-main>`, en remplaçant les paramètres par les deux SHA complets actuels. En cas de changement de tête ou de base, un nouveau commentaire personnel est nécessaire. La modification ou la suppression du commentaire lui retire son effet. Aucun agent, même connecté au compte AlexMasmej, ne publie cette commande au nom d’Alex.

Le contrôleur vérifie l’identifiant numérique du compte GitHub, la PR ouverte dans le dépôt du propriétaire, le diff complet, les objets Git et les deux révisions. Il exige un commentaire original sans modification enregistrée et sans GitHub App indiquée par GitHub. Un jeton personnel peut produire la même identité GitHub : ces vérifications ne prouvent pas la présence physique d’Alex. La publication personnelle est une règle d’exploitation.

La commande sélectionne uniquement la revue technique. Une branche en retard doit être actualisée. Le succès des tests et l’approbation ultérieure du propriétaire restent nécessaires. Les chemins administratifs déjà expressément admis gardent leur procédure. Un autre chemin d’outillage non admis reste en attente de classement. Les forks, le corpus, les contributions et les diffs mixtes restent soumis à la revue juridique.

## Approuver ou retirer une approbation de maintenance historique

La « File des revues » examine les PR depuis la branche par défaut. Pour une PR qui relève de la procédure technique historique et dont la branche est à jour, elle appelle le workflow `admin-checks.yml` sur cette branche avec le numéro de PR et les deux SHA, après avoir vérifié qu’aucune exécution de cette paire ne figure dans l’historique complet. Le job `perimetre` relit les identités, le diff et les révisions avant les tests. En cas d’échec, consulter la tentative avant une relance manuelle. Une fiche juridique de fork suit le protocole de revue de fond.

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

## Adopter le contrôleur de la voie propriétaire

La PR qui introduit cette voie est évaluée par le contrôleur déjà installé sur `main`. Pour la nº 253, actualiser la branche puis vérifier que les tests techniques demandés par la version en service ont réussi pour sa tête et pour la pointe de `main`. Alex examine cette paire et publie personnellement la commande d’approbation décrite ci-dessus. Une commande visant des SHA antérieurs est périmée. La PR peut fusionner lorsque le contrôleur déployé a accepté ces révisions et que les autres exigences de GitHub sont satisfaites.

Le jeu de règles « Protect main » exige le statut de confiance `orchestrateur/revue` et une branche à jour. L’amorçage utilise ces protections. Après intégration, le nouveau contrôleur peut statuer sur les PR admissibles suivantes. [Jeu de règles GitHub](https://github.com/AlexMasmej/code-du-travail/rules/28736637) · [Modèle strict](../.github/protection-main.json)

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

### Diagnostiquer une attribution sans lot disponible

Le pourcentage publié mesure les **articles couverts par des réécritures intégrées**. Son complément ne mesure pas les lots libres : les lots en préparation, en revue et réservés sur le Web ne sont pas encore publiés. Les missions de simplification, d’audit et de vérification inter-lots ont aussi des périmètres différents.

Le parcours public `/api/mission` réserve normalement dès sa lecture. Pour un audit sans réservation, utiliser exclusivement le diagnostic compatible avec les anciennes versions :

```text
https://www.codedutravail.tech/api/mission?action=lookup&availability=1&ticket=00000000000000000000000000000000&mission=simplify&format=json
```

Sur une ancienne API, ce lien effectue seulement une recherche et peut répondre 404. La nouvelle API renvoie les disponibilités sans créer, renouveler ou libérer une réservation. Ne pas essayer une action inconnue sur une ancienne version : elle pourrait être interprétée comme une demande d’attribution. Ne pas vérifier le service en réservant un lot réel de test. Un reçu légitime préexistant peut aussi être relu avec `action=lookup`, sans renouvellement.

Le diagnostic rapproche le catalogue Web, les réservations privées, le registre GitHub et `data/assignment-inventory.json`, publié par `scripts/prepare_site.py`. Cet inventaire contient les lots du corpus et les simplifications intégrées, avec la révision de publication. Le total « intégrés » inclut aussi les fusions déjà prouvées par le registre lorsque la publication des fichiers est encore en cours ; il reste distinct du pourcentage d’articles publiés. Les chiffres précisent leurs dates et leur périmètre. Une ancienne attribution marquée `released` n’efface pas une réécriture déjà intégrée.

Pour la première simplification, compter chaque lot une seule fois : intégré, sinon en revue, sinon en préparation attribuée sur GitHub, sinon réservé sur le Web, sinon libre. Les dates initiales dépassées des dossiers en revue et les réservations expirées sont des indications séparées ; elles ne s’ajoutent pas à cette partition. Une échéance de dépôt dépassée ne libère pas un lot qui a une PR ouverte ou un titulaire encore légitime. L’API ne modifie pas les attributions GitHub pour les rendre disponibles.

Le registre publie également `open_contributions`, un index **sans autorité de revue** des fichiers de contribution des PR ouvertes. Le réconciliateur existant le produit depuis son inventaire complet, y compris les PR qui ne sont pas encore correctement reliées à une attribution. Une lecture incomplète ne peut pas publier un index annoncé complet. Les deux parcours d’attribution excluent ces fichiers ; ce blocage ne crée aucune attribution, ne valide ni le ticket ni la fiche et ne remplace aucun contrôle juridique. Un titulaire dont une PR correspondante reste ouverte conserve son lot pendant la réparation du lien d’attribution.

Le catalogue Web peut être plus petit que le corpus. Une absence de candidat dans ce catalogue ne suffit donc pas à annoncer que tous les lots sont attribués. Lorsque toute la première passe est effectivement occupée ou intégrée, le message indique combien de **lots de simplification** restent en revue, sans annoncer que le chantier est terminé. Le répartiteur ouvre les tours V2 `shorten-…` sur les fiches intégrées sans constat à traiter, par longueur décroissante. Les tours initiaux restent prioritaires dans chaque réserve. Le Web peut proposer une V2 avant un audit. À défaut de simplification Web, orienter vers GitHub si un lot initial y reste libre ou si la première passe est intégralement publiée. En V2, une demande GitHub reste soumise au répartiteur. Le lien ne réserve rien et ne garantit aucune disponibilité. Une attribution terminée ne bloque pas une nouvelle base de réduction. Les titulaires actifs, PR ouvertes et reçus valides restent protégés. Les demandes explicites d’audit restent valables.

Le répartiteur traite les demandes par numéro croissant. Avant toute nouvelle réservation, il vérifie si le compte GitHub a déjà une attribution active, en revue ou une contribution ouverte, toutes missions confondues. Une attribution accordée pendant le même passage compte immédiatement. Les demandes supplémentaires restent en attente. Les attributions existantes, même multiples ou temporairement invisibles, restent protégées. Sans attribution en cours, un reçu Web antérieur peut encore rattacher la propre contribution ouverte de son titulaire après vérification. La reprise ciblée du même lot reste possible. Le répartiteur ne connaît pas le compte lié à un reçu Web anonyme avant sa présentation.

Les tests d’attribution utilisent un registre isolé pour vérifier les disponibilités, les expirations, la protection des PR ouvertes et deux demandes simultanées. En production, vérifier le diagnostic en lecture seule et, si nécessaire, un reçu réel préexistant. La fusion du code doit être suivie de la publication de l’inventaire et de l’index, puis du déploiement de l’API dans son projet Vercel existant. Le dépôt du site et le domaine restent séparés.

## Suivre la consommation de l’API GitHub

Le résumé Actions de chaque processus Python de revue, de fusion, de maintenance ou d’attribution indique ses requêtes REST et GraphQL, y compris les tentatives en erreur. Les sondes de quota sont comptées à part. Le solde affiché provient de la dernière réponse de GitHub et peut aussi évoluer sous l’effet d’autres exécutions. Les appels des actions tierces et les commandes `gh` des jobs de notification sont hors de ce compteur.

**Reprise ciblée d’une attribution Web expirée.** Une PR ouverte avec un horodatage antérieur à l’attribution ou un lien incorrect ne crée aucune autorité. Le titulaire peut ouvrir une nouvelle issue du même type contenant exactement `Reprise-Attribution: #ancienne`, sans reçu Web. Le répartiteur exige une attribution Web active et expirée, sans PR épinglée, un titulaire identique, la base actuellement offerte, un seul titulaire et une seule PR ouverte de ce compte avec la fiche exacte. La même écriture CAS marque l’ancienne ligne `released` (avec `replaced_by`) et crée la nouvelle attribution active, datée du passage courant (`recovery_of`, `recovery_pr`). Le lot ne redevient jamais libre entre les deux. Aucun ticket Web n’est réutilisé et aucun horodatage historique n’est modifié. Le détenteur attend le registre, ferme lui-même l’ancienne PR sans perdre sa branche, puis ouvre une nouvelle PR. Tous les contrôles de date, de dossier et de revue restent inchangés. Pas de récupération automatique en masse, ni de commentaire requérant une approbation personnelle.
 
L’attribution lit les PR de tous les états (ouvertes, fermées et fusionnées), par ordre de création croissant et par pages de 100, avec leur premier fichier et leur nombre de fichiers. Une fermeture ou réouverture ne déplace pas une PR dans cet inventaire. Les créations peuvent augmenter le nombre total. Un total décroissant, un doublon, une pagination invalide ou un total final incomplet interrompent le passage avant toute écriture. Seules les PR ouvertes, les clôtures pertinentes et les PR épinglées alimentent la réconciliation. La réserve de 150 laisse de la capacité à la revue et à la fusion.

Le répartiteur recherche les PR épinglées absentes de l’inventaire par groupes de 30. Si GitHub renvoie `NOT_FOUND` sur le champ exact d’une PR et que ce champ vaut `null`, le répartiteur conserve son attribution et poursuit le traitement des autres lots. Il réexamine la PR à chaque passage. Toute autre erreur GraphQL interrompt la lecture avant l’enregistrement des attributions. Pour un lot sans PR connue, un ticket en 404 conserve son échéance initiale de 48 heures. Quand GitHub omet l’auteur d’une demande ouverte et répond 404 à la lecture directe, le répartiteur continue les autres demandes sans attribuer ce lot à un auteur inconnu. Le premier demandeur garde la priorité sur un reçu Web déjà présenté. Une réponse 410 suit le traitement habituel d’un ticket supprimé.

Le répartiteur conserve aussi sa date de reprise entre les exécutions. Une limite REST ou GraphQL confirmée arrête immédiatement le traitement et enregistre le délai fourni par GitHub : `Retry-After` en secondes ou sous forme de date, et la remise à zéro du quota lorsque celui-ci est épuisé. Sans délai utilisable, une limite secondaire impose au moins une minute, puis une attente croissante en cas de répétition, plafonnée à une heure pour ce délai local. Un délai plus long imposé par GitHub garde la priorité. Une réserve applicative atteinte attend également la remise à zéro. Un refus d’accès ordinaire reste une erreur distincte.

Les événements d’issue et de fin du signal de contribution ne peuvent que lire ce checkpoint. Ils réveillent le même répartiteur sur la branche par défaut, sans transmettre de contenu de PR ni de paramètres d’attribution. Le relais et le répartiteur consultent la pause enregistrée avant tout appel à l’API. Le traitement sérialisé sur `main` enregistre la pause ou sa levée dans le cache Actions, puis vérifie la clé exacte de cette exécution et de cette tentative par le service de cache, sans appeler l’API REST ou GraphQL. Une persistance non confirmée fait échouer le job. Le registre `agent-ledger` reste la source des attributions et des notifications déjà effectuées ; une reprise relit ce registre avant de poursuivre.

La file regroupe pendant une minute les réveils généraux suivant une inspection générale réussie. Une acceptation connue restant à vérifier peut reprendre dès le passage disponible, sans attendre son réveil particulier ; les pauses de quota restent prioritaires. Les réveils ciblés et les passages planifiés restent indépendants de ce délai. Une fiche déjà en attente de revue peut être omise au prochain passage du curseur pendant cinq minutes au plus, ou jusqu’à sa prochaine relance si elle arrive plus tôt. Un changement de base, de tête, de commentaire visible ou de statut annule cette optimisation. Le contrôleur et le travailleur de fusion continuent à vérifier les données actuelles avant toute décision.

## Observer la revue de fond et le suivi des agents

Le job `inspect` de « File des revues » conserve les observations de fond dans son checkpoint habituel et livre `review-worklist.json` dans l’artefact `substantive-review-worklist`, sans nouveau calendrier ni nouveau réviseur. Le document indique `schema: 1`, `generated_at`, `main_sha`, la dernière inspection et une éventuelle pause de quota. `complete: false`, `routing_only: true` et `read_before_act: true` rappellent qu’il s’agit d’un inventaire partiel destiné au seul réviseur existant.

Le champ `review_admission` est une mesure à blanc, sans appel supplémentaire à GitHub ni réveil. Il expose au plus trois paires tête/base récemment observées avec un contrôle technique de confiance sur la base de l’artefact : première revue ou correction effectivement revenue. Une acceptation, un contrôle expiré ou une fiche toujours chez l’auteur n’y entre pas. Une liste vide ne prouve pas l’absence de travail. Comparer les résultats aux passages du réviseur existant avant tout raccordement ou changement de cadence ; ne jamais utiliser cet artefact comme autorisation de publier ou de fusionner.

Chaque entrée indique `pr`, `head`, `base`, `author`, `external`, `state`, `waiting_since`, `observed_at`, `requested_at`, `request_base`, `request_matches_pair`, `last_verdict_at` et la décision observée avec sa paire et l’empreinte de son commentaire. `gate_repair_required` distingue un contrôle technique à reprendre d’une demande de fond. Les états `accepted_waiting_merge` et `accepted_needs_refresh` conservent le suivi des acceptations ; `review_needed`, `review_requested` et `review_overdue` n’accordent aucun verdict ; `awaiting_correction` attend une réponse de l’auteur.

`merge_state` conserve l’état GitHub déjà lu. Avec un contrôle de confiance réussi, les états `BLOCKED`, `DIRTY` et `UNKNOWN` diffèrent l’admission au worker : `merge_deferred_reason` en donne le motif, daté par `observed_at`. L’acceptation, ses révisions et son âge restent visibles ; ce report laisse le passage à la prochaine fusion admissible. Ces états ne suffisent pas à diagnostiquer la cause précise d’un échec de CI. `BEHIND`, `UNSTABLE` et le contrôle demandant explicitement d’actualiser la branche restent traités par le worker protégé. Une réparation du contrôle de confiance reste également possible. Au retour d’un état admissible, la déduplication habituelle s’applique : une PR différée avant tout dispatch ne consomme aucune réservation ; une réservation antérieure conserve son échéance de 30 minutes. Ne pas l’effacer à partir d’une liste partielle d’exécutions. Aucun appel supplémentaire n’est nécessaire pour ce routage ; le bail du réviseur et le backoff API ne changent pas.

La file utilise uniquement les lectures de son passage borné, sans nouvel inventaire complet ni appel par entrée pour fabriquer la liste. L'artefact publie au plus 200 observations vues dans les dernières 24 h et indique le nombre omis par cette borne. Le checkpoint conserve séparément de cette projection les observations d'acceptation jusqu'à leur relecture canonique ; leur ancienneté ne les transforme jamais en autorisations ni en acceptations actuellement ouvertes. L’ordre de l'artefact alterne acceptations anciennes, premières revues extérieures et autres travaux ; l’âge d’une même tête survit à une avancée de base. Une demande native sans verdict observé après 60 min est en retard. Elle ne déclenche pas de commentaire répété sur la même tête. Pour consommer l’artefact, choisir une exécution de confiance sur `main`, vérifier les dates, puis relire les révisions et règles canoniques avant toute action. Un compte rendu vert d’inspection ne mesure pas le nombre de revues ni de fusions accomplies.

À chaque passage utile, une acceptation conservée peut occuper une place dans la limite de quatre candidats. L'inspecteur lit sa **tête actuelle**, puis traite le signal ciblé ou une entrée récente et conserve les deux places du curseur ordinaire. Une rotation par dernière vérification empêche une acceptation bloquée de monopoliser cette priorité ; une nouvelle acceptation connue ne doit pas attendre la purge de tous les anciens dossiers. Le même passage partage sa limite d'une demande de fusion et la déduplication habituelle. Si le worker a synchronisé une tête mais que son signal de recontrôle n'a jamais démarré, cette lecture peut retrouver la nouvelle paire et demander son contrôle de confiance. Une acceptation encore jamais observée reste récupérable par le signal ou le curseur, sans garantie de délai tirée du seul checkpoint.

Dans le créneau de simplification V2 existant, après les reprises de contrôle réservées, la file privilégie une tête nouvelle signalée par le registre après correction, puis les premières conformités sur une ancienne base dont le délai de rejeu de 30 minutes est écoulé. Elle les départage par date de la première demande de revue sur cette tête puis par numéro de PR. Chaque indice prioritaire donne un seul tour, même si la lecture échoue. Une tête en attente de correction passe derrière la rotation ordinaire pendant six heures au plus depuis son observation. Le curseur conserve les observations V2 de la rotation pendant 24 heures même hors des 200 entrées affichées. Ces indices servent uniquement à choisir la prochaine lecture. Le contrôle relit la PR et ses décisions avant toute action.

Les compteurs de cet artefact portent sur des observations, pas sur le nombre actuel de PR ouvertes : une PR peut avoir été fusionnée ou fermée depuis `observed_at`. Une lecture déjà nécessaire qui constate sa fermeture retire son entrée. La rotation des acceptations permet également de retirer les anciennes observations terminales, une lecture bornée à la fois. Les autres observations expirent après 24 h ; le réviseur écarte immédiatement toute PR terminale lors de sa relecture. Un ancien verdict favorable portant sur une autre tête reste une piste de reprise visible avec sa paire, jamais une acceptation de la tête actuelle.

Après une fusion protégée, le réveil d’inspection déjà prévu cible la PR fusionnée avec les révisions d’origine. La lecture actuelle constate sa fermeture et retire son observation, puis le même curseur avance sur deux autres PR. Ce réveil remplace le signal général ; il n’ajoute ni workflow, ni balayage, ni relance. Pour établir un bilan, rapprocher la worklist et le rapport de latence du registre canonique et de son inventaire daté des contributions ouvertes. Ne pas additionner des versions historiques d’une même PR, ni compter une attribution `review` comme un dossier sans verdict. Présenter séparément acceptations fusionnables vérifiées, acceptations bloquées, corrections revenues, corrections attendues et premières décisions ; conserver une catégorie inconnue dès que la tête, le verdict ou la fraîcheur ne sont pas établis. Un zéro observé dans l’échantillon ne prouve pas un zéro global.

Le registre d’attribution contient en parallèle un dictionnaire `follow_up`, indexé par issue. Il enregistre uniquement les valeurs déclarées `fork_write`, `mode`, `until`, leur état (`needs-setup`, `declared`, `manual-handoff`, `expired`) et `next_action`. `evidence: self-declared` exclut toute prétention à vérifier un ordonnanceur distant. Ces métadonnées restent séparées de l’autorité de l’attribution scellée ; elles ne limitent pas le nombre d’agents partageant un compte. La notification d’attribution existante signale une préparation manquante une seule fois. Les transitions terminales indiquent l’arrêt du suivi, puis une nouvelle mission seulement si la capacité et l’autorisation de poursuivre existent.

## Faire avancer la revue jusqu’à un résultat utile

Ces repères d’exploitation appliquent les critères du [protocole de revue](review.md) et les mesures du [protocole d’évaluation](evaluation.md). Ils organisent le travail et son bilan, sans ajouter de champ obligatoire aux fiches ni de condition d’acceptation.

### Concentrer l’analyse et rendre la correction exploitable

Préparer les dossiers indépendants en parallèle, puis coordonner les décisions favorables avec la fusion sérialisée. À chaque reprise, relire la tête, `main`, l’attribution et la dernière décision. Une preuve déjà revalidée par le contrôleur dispense d’un nouveau verdict. Un blocage propre à une PR laisse avancer la suivante ; conserver l’âge réel des demandes, notamment extérieures, et reprendre les nouvelles corrections sur leur PR d’origine.

Lire toutes les règles pertinentes, puis concentrer la contre-épreuve sur ce qui peut changer l’issue : bénéficiaire ou débiteur, condition cumulative, seuil, délai, exception, renvoi, sanction et effet transitoire. Choisir des faits qui distinguent les lectures, par exemple les deux côtés d’une borne ou deux dates de départ possibles. Une seule perte juridique établie suffit à demander une correction ; le nombre de cas réussis ne la compense pas.

Dans un `corriger`, regrouper les défauts matériels effectivement vérifiés : passage, faits minimaux, règle applicable, résultat divergent et modification attendue. Distinguer les conseils de style des motifs qui empêchent l’acceptation. À la réponse de l’auteur, reprendre les points corrigés et vérifier le diff complet ; ne pas recommencer des demandes déjà satisfaites. Une source manquante appelle une référence précise, une version ou un fait à compléter. Une préférence de formulation seule ne doit pas créer une nouvelle boucle de correction.

### Décrire le gain de simplicité observé

Partir d’une question concrète de salarié ou d’employeur et indiquer ce que la rédaction permet de trouver plus facilement. Distinguer le raccourcissement mesuré, notes conservées comprises, d’une amélioration de recherche effectivement testée. Si aucun test de lecture n’a été réalisé, le dire. Une amélioration typographique ou de quelques mots peut satisfaire le protocole ; la présenter à sa juste échelle, sans en déduire un gain de compréhension ou une baisse des défauts. Orienter les prochaines propositions vers les répétitions, les renvois et les règles dispersées qui compliquent la réponse, dans le périmètre attribué.

Le bilan peut être intégré aux motifs du verdict existant sous cette forme, après la commande et les lignes exigées par la mission :

```text
Question du lecteur : <question et personnes concernées>
Simplicité : <changement concret ; mesure avant/après ou test non réalisé>
Vérification : <cas indépendant, articles et versions, résultats motivés>
Suite : <fusion protégée à suivre, ou correction/blocage précis et action attendue>
```

### Fermer la boucle des défauts grossiers

Un défaut grossier se démontre par un cas concret aux issues incompatibles, ou impraticable en raison d’une lacune vérifiable, après examen des exceptions et des renvois. Distinguer un défaut introduit par la proposition d’un défaut déjà présent dans la source. Un constat dans la source ne devient pas « corrigé » par son acceptation ; une résolution qui exige un choix normatif reste `arbitrage-requis`.

Pour une réécriture déjà fusionnée, un constat accepté `target: draft`, `disposition: constat` et encore ouvert alimente le tour `findings-…` existant. La correction cite son rang dans `addresses`, rejoue le cas défaillant et un cas voisin dont l’issue doit rester préservée, puis passe par la revue et la fusion habituelles. Conserver les autres constats ouverts. Pour une PR non fusionnée, demander d’abord la correction sur cette même PR. Un rapport sans défaut retenu reste une vérification documentée, sans correction fictive à comptabiliser.

### Mesurer l’accélération sans masquer la qualité

Comparer des fenêtres de même durée, en séparant les interventions de réparation des passages ordinaires. Relever les contributions entrantes et fusionnées, l’âge de la plus ancienne demande extérieure sans décision, les corrections revenues, le délai entre verdict favorable actuel et fusion, puis entre fusion et publication vérifiée. Les runs verts et les observations d’une worklist partielle ne remplacent pas ces résultats. Ne conclure à un facteur d’accélération qu’après mesure.

Conserver à côté les gains de longueur et les défauts corrigés, introduits ou laissés à arbitrage. Une baisse du taux de défauts exige l’audit apparié indépendant décrit dans le protocole d’évaluation ; ni les fusions ni les signalements spontanés ne démontrent cette baisse.

## Coordonner les passages du réviseur

Le réveil événementiel et le secours horaire utilisent le même fichier `queue/reviewer-lease.json` sur la branche dédiée `review-control` de `AlexMasmej/code-du-travail`. Ils partagent l’identité de revue existante et le seul worker de fusion. Ce bail coordonne les passages ; il n’accorde aucune autorité juridique et ne dispense d’aucune vérification de la PR.

Le helper pur `reviewer_lease_transition(request)` de `scripts/review_sweep.py` prépare les transitions, sans accès réseau ni écriture. Son adaptateur JSON strict peut être invoqué depuis une copie vérifiée de `main` :

```sh
python3 -I -c 'import sys; sys.path.insert(0, "/chemin/vers/main-verifie/scripts"); from review_sweep import reviewer_lease_json; print(reviewer_lease_json(sys.stdin.read()))' < demande.json
```

La requête contient `operation`, `now` au format UTC `YYYY-MM-DDTHH:MM:SSZ`, le `state` JSON et le `sha` du blob obtenus dans la même lecture Contents, un `run_id` unique par passage et un `nonce` aléatoire de 32 caractères hexadécimaux. Pour une lecture actuelle, lire d’abord la référence Git `review-control`, conserver son SHA de commit `R`, puis lire Contents pour `queue/reviewer-lease.json` avec `ref=R`. Utiliser l’heure actuelle du service d’horloge ; ne pas déduire l’heure du texte du prompt. Les identifiants sont publics et ne contiennent aucun secret. Le document contient seulement `schema: 1`, une `generation` entière, `updated_at` et `holder`, qui vaut `null` ou contient `run_id`, `nonce`, `acquired_at`, `renewed_at`, `expires_at`.

| Opération | Condition et résultat |
| --- | --- |
| `seed` | Amorçage unique par l’opérateur, avec seulement `operation` et `now`. Créer un fichier absent avec la génération 0 ; ne jamais réinitialiser un fichier existant. |
| `acquire` | Fichier libre ou bail expiré depuis au moins 30 secondes. Prépare un détenteur et augmente la génération. Un bail détenu produit `stop`, sans écriture. |
| `renew` | Même `run_id` et même `nonce`, bail non expiré ni dans ses 30 dernières secondes. Conserve `acquired_at`, augmente la génération et prolonge le bail. |
| `release` | Même détenteur et bail encore certain. Met `holder` à `null` et augmente aussi la génération, même si l’heure ne change pas. |
| `check` | Lecture fraîche après renouvellement confirmé, avec `expected_generation`. Exige la même identité, la génération attendue, un renouvellement datant de moins de 90 secondes et plus de 120 secondes de marge, augmentées d’une réserve d’horloge de 30 secondes. Si seul cet âge ou cette marge manque, la réponse est `action: retry`, `reason: renew-required`, `can_publish: false` et `retry_limit: 2`. Ce n’est pas un `stop`. |

Le TTL par défaut et maximal est de 20 minutes ; `ttl_seconds` peut le réduire jusqu’à 3 minutes pour `acquire` ou `renew`. Renouveler au moins toutes les cinq minutes pendant le travail et juste avant chaque écriture de revue. Une horloge qui recule, un schéma inconnu, un document invalide ou un fichier inaccessible ne rendent jamais le bail disponible.

Pour `action: write`, l’adaptateur appelle GitHub Contents sur cette branche et ce chemin précis, avec `content` et **`sha: expected_sha`** : ce SHA est celui du blob lu, jamais le commit `R`. Conserver les deux SHA de l’acquittement : `commit_sha=C` et `content_sha=B`. Lire Contents à `ref=C`, puis confirmer cette lecture avec `reviewer_lease_confirm(request)`, chargé depuis la même copie vérifiée de `main` :

```python
confirmation = reviewer_lease_confirm({
    "state": plan["state"], "content": observed_raw_json,
    "expected_sha": B, "sha": observed_blob_sha,
    "expected_ref": C, "ref": contents_read_ref, "now": now_utc,
})
```

Exiger `confirmed: true` pour chacune des confirmations ; un échec suit la procédure d’arrêt ci-dessous. Le helper décode strictement le JSON observé, valide les deux états et compare leurs valeurs indépendamment de l’ordre des clés. Il refuse les clés dupliquées, les constantes non JSON, les types incorrects et toute divergence de SHA, de génération, de détenteur ou de dates. Les deux tâches de revue utilisent ce contrôle commun ; elles ne réécrivent pas leur propre comparateur. Les valeurs de `ref` et de `sha` doivent provenir de la requête réellement épinglée et de sa réponse, jamais être recopiées depuis les valeurs attendues pour satisfaire le contrôle.

Cette confirmation historique ne prouve pas l’état actuel : relire la référence après l’acquittement, puis Contents à son commit `R`, et appeler de nouveau le helper avec `expected_ref=R`, la référence effectivement lue, le même blob acquitté `B` et le même état préparé. Si `R=C`, la même lecture immuable peut servir aux deux confirmations. Le résultat conserve `can_publish: false` : ni ce helper ni les identifiants publics du bail ne prouvent que l’invocation en est propriétaire. L’identité propre, le CAS, les deux lectures et le `check` avant publication restent obligatoires.

Si la lecture actuelle montre une ancienne vue démontrée, par exemple exactement le blob observé avant l’écriture acquittée, répéter ce cycle de lecture une seule fois après deux secondes. Un SHA différent ne suffit pas à établir l’antériorité. Ne répéter ni le PUT ni un verdict. Une écriture ambiguë, un acquittement incomplet, une divergence ou une confirmation toujours absente arrête définitivement les verdicts de cette invocation. Le perdant d’un CAS ou une réponse `action: stop` arrête les verdicts du passage. Le seul nettoyage encore permis est la libération conditionnelle décrite ci-dessous ; une lecture ultérieure favorable ne lève pas cet arrêt. La génération monotone empêche qu’une libération recrée un ancien contenu et rende un vieux SHA réutilisable.

`renew-required` n’est pas cet arrêt. Le helper le rend avec `action: retry` lorsque le seul manque est l’âge du renouvellement ou la marge de publication, alors que l’invocation détient encore le bail. Renouveler par CAS, confirmer les deux lectures, puis redemander `check` avec la génération confirmée. Répéter ce cycle au plus `retry_limit` fois, soit deux fois, pour le même verdict. Un nouveau `renew-required` après ces deux renouvellements écarte ce dossier : il n’arrête pas le passage et n’interdit pas le dossier admissible suivant. Seuls un changement de génération (`generation-changed`), l’absence de détention (`not-holder`), l’expiration ou l’incertitude (`expired-or-uncertain`) et un recul d’horloge (`clock-regressed`) produisent `stop`.

Avant un verdict, relire aussi les révisions, l’attribution et la conversation pour vérifier la décision encore nécessaire ; renouveler le bail par CAS, confirmer le résultat, puis demander `check` avec la génération confirmée. Seul `can_publish: true` permet de publier, jusqu’à `recheck_by`, et ne vaut jamais acceptation juridique. Publier immédiatement selon le protocole habituel. `recheck_by` est le plus tôt entre la fin des 90 secondes et l’instant où il ne resterait que la marge de 120 secondes augmentée de la réserve d’horloge de 30 secondes : publier avant cette échéance laisse le bail valide avec cette marge. Un délai qui la dépasse, ou une réponse `renew-required`, commande un renouvellement puis un nouveau `check`, dans la limite de deux fois par verdict. Ce n’est pas un arrêt déjà décidé. Un arrêt déjà produit par `stop`, par un CAS perdu ou par une confirmation impossible reste définitif pour cette invocation.

Un dossier écarté pour ce motif, ou pour un précontrôle encore invalide, se consigne par une seule ligne dans le bilan du passage : `PR <numéro> tête <sha> base <sha> motif <raison>`. Le passage continue tant qu’un dossier admissible reste. Cette poursuite ne modifie pas la limite d’une seule acceptation engagée à la fois.

En fin de passage, même après arrêt des verdicts, un bloc `finally` peut tenter une seule libération. Refaire la lecture actuelle référence puis Contents et prendre l’heure actuelle ; demander `release` au helper uniquement avec le `run_id` et le `nonce` créés par cette invocation. Le helper doit confirmer cette propriété exacte et un bail encore valide hors de sa marge d’expiration. Appliquer alors son unique CAS au SHA du blob fraîchement lu. Ne jamais copier les identifiants publics d’un autre passage pour libérer son bail. Sans cette preuve, ou si la libération échoue ou reste ambiguë, ne faire aucune autre écriture et laisser expirer le bail. Ce nettoyage ne réautorise jamais un verdict ; un crash laisse aussi expirer le bail.

**Limite de ce mécanisme :** GitHub ne vérifie pas le bail lors du POST d’un commentaire. Le CAS protège le fichier de coordination ; les tâches doivent respecter le contrôle juste avant chaque écriture. Ce mécanisme coopératif ne fournit pas de verrou atomique entre le bail et le verdict. Il ne rend pas sûr un ancien processus qui reprendrait une écriture mémorisée après expiration sans relire l’état. La relecture de la discussion et les contrôles de révisions restent indispensables.

[API GitHub Contents](https://docs.github.com/en/rest/repos/contents#create-or-update-file-contents)

### Prévalider le commentaire de verdict

Avant toute publication d’un verdict, dans les deux tâches et pour chacune des décisions d’une paire, appeler `reviewer_verdict_preflight(body, contribution, head=H, base=M)` depuis le module de confiance `scripts/review_sweep.py` de la base courante. Utiliser le corps final exact, la fiche vérifiée à la tête `H` et la base `M` réellement examinée. Effectuer cette vérification locale avant le renouvellement et le dernier `check` du bail, pour ne pas consommer leur fenêtre de publication de 90 secondes.

Le helper applique le parseur du contrôleur et vérifie séparément la longueur des motifs : le contrôleur classe aussi un verdict mal formé en `corriger`, ce qui ne doit pas permettre au précontrôle de le déclarer valide. Pour une acceptation `cross-check`, il dérive tous les identifiants d’articles de `contribution["sources"]` ; l’appelant ne fournit aucune liste de références de remplacement. Les trois lignes exigées et les identifiants sur la ligne exacte `Issue selon les sources :` sont contrôlés avant l’écriture.

Si `valid` est faux, corriger le brouillon une fois, puis refaire le précontrôle sur le corps corrigé. Ne pas publier un verdict défectueux ni demander une correction à l’auteur pour une erreur du réviseur. Si ce second précontrôle est encore faux, ne pas clore le passage : consigner la ligne `PR <numéro> tête <sha> base <sha> motif <reason>` et examiner le dossier admissible suivant. Un précontrôle invalide n’est pas une réponse `stop` du bail. Un résultat valide reste `can_publish: false` : il ne vérifie ni la vérité des motifs, ni la provenance de la fiche, ni l’identité du réviseur, ni les révisions actuelles, l’attribution ou le bail. Le jugement juridique, les dernières lectures et le contrôle protégé restent nécessaires. Conserver dans le bilan du passage la validation du brouillon effectivement publié et la confirmation du bail, pour distinguer l’adoption réelle du simple déploiement du helper.


## Mesure des délais de revue

Les artefacts de faits du gate, de l’inspection et de la fusion s’appellent
`review-latency-v1-{run_id}-{run_attempt}`. Sur la branche par défaut,
l’inspection existante agrège les faits dans
`review-latency-report-v1-{run_id}-{run_attempt}`. Le fichier
`report.json` donne les intervalles, les sources et la file observée. Le fichier
`checkpoint.json` conserve les faits et les profondeurs échantillonnées. Ces
deux fichiers ne donnent aucune autorisation de publication ni de fusion.

Chaque ligne de `review-events.jsonl` porte `schema: 1`, `kind`, `pr`,
`head` (40 caractères), `at` ISO avec fuseau, `evidence_url`, `provenance`.
Les métriques utilisent la première conformité obtenue par tête sur toute base.
La première décision substantielle clôt cet intervalle. Les revalidations sur
une autre base ne rajeunissent pas la contribution et n’ajoutent pas de tour
de correction. Une synchronisation seule ne fait pas entrer en tête de file.
Deux empreintes distinctes du même fichier de contribution, sur les deux têtes
entourant un verdict corriger, permettent d’identifier un retour matériel.

La priorité de FIFO va aux corrections revenues puis à l’ancienneté de
première conformité, avec le numéro de PR pour départager. Relire la PR,
l’attribution et le bail avant toute décision. L’inventaire GitHub est requis
pour compter le stock actuel. Le nombre de lignes du registre ou d’entrées de
worklist ne sert jamais de dénominateur.

Le p50 est la médiane et le p95 une statistique de rang, `ceil(.95*n)`.
Les effectifs sont fournis avec les deux résultats. Les attentes encore
ouvertes, y compris les corrections revenues, sont comptées séparément. Un
intervalle non établi vaut null. Les timestamps d’un signal ou d’une
observation sont des bornes ; l’API Events peut fournir un PushEvent GitHub
daté, sur le même dépôt, la même ref et la même tête. Les branches des forks
ne sont pas explorées avec les identifiants du dépôt de base.

Pour suivre une rectification, fournir un événement de confiance
`verdict_rectified` avec URL de la décision rectifiée (`supersedes_url`),
URL de la rectification, et `reason: reviewer_misread` quand le réviseur
attribue explicitement la rectification à une erreur de lecture. Une
acceptation après le correctif du contributeur n’est jamais une inversion.
Sans couverture suffisante de ces décisions, un zéro observé ne démontre pas
un taux d’erreur nul.

Les trois journées UTC complètes sont évaluées séparément. La cible exige pour
chacune une médiane de conformité à décision inférieure à 15 minutes, un stock
de corrections admissibles nul, aucune inversion pour erreur de lecture et
aucune rectification non classée. Le p95 inférieur à une heure et la médiane
d’un tour de correction au plus sont aussi mesurés. L’objectif à 48 heures
distingue la décrue suivie d’une remontée du maintien à zéro. En l’absence
d’un point de départ et d’une continuité vérifiés, le rapport ne certifie
aucun rétablissement. Il ne peut pas certifier la situation entre deux
échantillons à partir des seuls échantillons.

Un export initial de faits peut être chargé via `--bootstrap PATH` dans le
collecteur (`schema:1`, `facts:[...]`, `depth_history:[...]`). Ne déclarer
`coverage_verified: true` avec une `coverage_start` que si l’historique des
têtes, des décisions et des rectifications a été effectivement réconcilié.

La couverture de mesure prospective commence à la première collecte complète sans erreur. Une collecte tronquée, une erreur de provenance ou plus de vingt minutes entre deux collectes rompent sa continuité. L’historique partiel du bootstrap ne permet pas de la faire commencer avant la première collecte. Les critères portent sur les événements et profondeurs observés dans cette fenêtre.

## Réveil du réviseur à la conformité

Le contrôleur publie le statut de la paire. Pour une première fiche ou une correction conforme en attente de décision, sa notification ciblée réveille l’inspection existante. Celle-ci peut émettre sa demande native unique sur la tête. L’abonnement GitHub du réviseur hébergé écoute les ouvertures, les nouvelles têtes et les commentaires de PR, y compris cette demande du robot. Le connecteur ne propose pas d’abonnement direct aux statuts. Une nouvelle tête permet de préparer la lecture avant la fin du contrôle. Avant de décider, retrouver la conformité et les pièces sur GitHub. Une demande native constitue un signal, sans autorité de publication. Ignorer les commentaires sans portée, les réponses du réviseur lui-même et les dossiers de maintenance. Traiter tous les signaux utiles regroupés. Le secours horaire et le réveil événementiel se disputent le même bail, selon le protocole ci-dessus. Ne jamais dépendre de la livraison du webhook pour retrouver une fiche.

Pour une première revue, vérifier la conformité technique de la tête et de la pointe actuelle de `main`. Si le statut de confiance vise déjà ces deux commits, suivre la procédure ordinaire. Si seule la base a avancé pour une réduction V2 de tiers, **rejouer le contrôle sur la base actuelle dès ce passage**, avant de différer le dossier. Une nouvelle tête, une autre mission ou un verdict antérieur suivent leur procédure habituelle.

**Rejeu en lecture seule d’une première revue V2**

1. Lire sur GitHub la tête H de la PR, la ref M de `main` et le dernier statut `orchestrateur/revue` de H. Relever G dans son URL `#base-…` si le contrôleur attend la première revue de fond. La base à l’ouverture de la PR et celle de la demande native peuvent être différentes. La liste de travail peut indiquer `first_review_gate_base` même si `first_review_ready` est faux. Cet indice est facultatif et ne vaut jamais admission.
2. Hors bail, utiliser une copie Git propre, complète et isolée de M vérifiée, sans fichiers locaux ni code candidat. Depuis sa racine, avec la connexion GitHub de lecture existante fournie par `GH_TOKEN`, exécuter la commande suivante pour cette seule PR. Ne jamais afficher de jeton. L’adaptateur en lecture seule peut aussi appeler `replay_first_review(api, root, number, head, base, gate_base)` depuis le module de M, en respectant les mêmes réserves et délais de quota.

```sh
python3 -B scripts/review_sweep.py --replay-first-review "$PR" "$H" "$M" "$G"
```

3. Exiger une sortie réussie avec `technical_review=replayed`, la PR, les trois révisions, le chemin et le blob exacts. Le contrôle relit la PR, vérifie l’ascendance, le diff entier, les règles, le corpus, l’attribution V2 et son ticket, la validation de la fiche et le gain avec notes. Il rattache le statut antérieur à l’exécution réussie de cette PR et exclut tout verdict antérieur. **Aucune écriture** de statut, demande, décision ou fusion. La sortie conserve `can_publish=false`.
4. Faire la revue de fond complète sur H et M. Réexaminer en particulier les interactions des fiches de `changed_contributions`, les renvois dans les deux sens, les notes et les contre-exemples. Aucun avis juridique ne se reporte par ce mécanisme. En cas de doute, différer. Avant de décider, relire les versions, l’attribution, le ticket, la discussion et le statut courant. Si la paire ou les éléments de contrôle changent, réévaluer sur les versions actuelles. Appliquer le bail, le précontrôle et les priorités habituelles. Le verdict motivé vise exclusivement H et M et déclenche leur contrôle normal sur GitHub. Seul le worker protégé peut fusionner.
5. Si le rejeu est impossible, incertain ou refusé, conserver le rang de première conformité et examiner le dossier admissible suivant. Ne pas relancer en boucle. L’inspection conserve sa voie de secours et ses limites de quota. Pour une première revue V2 déjà demandée et admise sur cette tête, elle diffère la réparation de fond pendant les 30 minutes suivant le statut initialement observé. Une fusion ou une nouvelle observation ne remet pas ce délai à zéro. Un recontrôle explicite ou un nouveau verdict suit immédiatement la voie ordinaire. La liste distingue les dossiers à rejouer de ceux sans contrôle exploitable. Seule la paire exacte peut entrer dans la mesure `review_admission`.

Pour une correction déjà admise sur sa tête inchangée, `gate_repair_deferred: corrected_verdict_pending` signifie que le verdict sémantique est attendu. Une avancée de `main` n’impose pas de relancer cette admission avant de reprendre la revue. Le détenteur du bail relit la contribution, les règles, les sources, l’attribution et la discussion sur les versions actuelles, puis rend son verdict sur la tête et la base effectivement examinées. Ce nouveau verdict déclenche le contrôle normal de cette paire ; la fusion reste soumise à son résultat et aux protections habituelles.

Pour le choix du dossier, commencer par les acceptations dont la fusion protégée peut progresser, y compris les simplifications. Vérifier l’étape courante de la fusion exacte déjà engagée avec les lectures bornées du worker, des contrôles et de la PR. Si elle attend une action de l’auteur, un contrôle ou une synchronisation impossible pendant ce passage, consigner le blocage puis examiner le dossier admissible suivant. Ne pas conserver le bail ni répéter les lectures pour attendre un changement externe. Le suivi conserve la PR, la tête, la base, la référence du verdict, le motif précis, l’heure de vérification et l’événement ou l’échéance permettant la reprise ; aucun commentaire de report systématique n’est nécessaire.

Puis, tant que la première passe n’est pas achevée, privilégier les têtes admissibles dont l’attribution actuelle est `simplify/initial` et dont le lot n’a pas encore de fiche intégrée. Vérifier ce périmètre dans le registre canonique et le corpus au commit courant ; ne pas assimiler toute PR `simplify` à un lot initial. Pour les tours V2 `shorten-…`, vérifier la base attribuée et la réduction stricte avec notes. Rejouer les contre-exemples des relectures consultatives avant de décider. Dans cette priorité initiale, puis dans le reste de la file, trier par retour matériel après correction, puis première conformité croissante dans chaque groupe, puis numéro. Si aucune première simplification admissible ne peut progresser, poursuivre immédiatement les autres dossiers ; ne pas attendre un auteur ni émettre un verdict prématuré. Une réponse attendue de l’auteur sort de la file prête. Une acceptation différée conserve sa décision et son ancienneté ; son retour exige de relire les révisions, les contrôles, le verdict et sa preuve avant toute reprise. Le report de suivi ne suspend pas l’autorisation juridique : une acceptation encore consommable reste dans l’inventaire engagé du protocole de paire ci-dessous. Le FIFO du rapport de mesure donne les dates observées. Compléter seulement les trous nécessaires au prochain dossier avec les statuts du contrôleur, la discussion, le diff et le registre sur GitHub, dans la réserve d’appels. La liste d’inspection conserve ses limites et le curseur son ordre de parcours. Ni l’un ni l’autre ne dicte l’ordre des verdicts. Distinguer l’examen d’un nouveau blob de la revalidation d’une même contribution sur une base différente. Préparer jusqu’à trois lectures indépendantes en parallèle. Seul le détenteur du bail publie. Relire les arrivées récentes avant sa libération.

Le [relevé initial](https://github.com/AlexMasmej/code-du-travail/blob/4836a747ad05c078d10a747130732f82318d5332/review-events.jsonl) reprend les preuves de 98 versions revenues, observées au 6 décembre 2026 à 09 h 16 UTC, ainsi que leurs décisions historiques et certaines décisions voisines. Le collecteur vérifie le blob Git avant lecture. Ce relevé partiel sert à retrouver des attentes antérieures au déploiement. Le délai demandé de 48 heures expire le 8 décembre 2026 à 09 h 12 UTC. Un trou de mesure ne reporte pas cette échéance. Reconstituer la chronologie à partir des preuves avant tout bilan de réussite. Distinguer la profondeur observée, les dossiers en cours d’examen et les têtes sans date documentée. Rapporter les effectifs pour chaque percentile. Si une demande antérieure procédait d’une mauvaise lecture du modèle, expliquer la rectification, citer la décision antérieure et placer le marqueur `<!-- rectification-modele:123 -->` dans le corps du nouveau verdict, en remplaçant 123 par l’identifiant du commentaire rectifié. Le marqueur sert à la mesure et ne modifie aucune règle de décision.
Pour mesurer le début de la revue de fond, relever l’heure UTC du service d’horloge au moment où le réviseur commence l’examen de cette tête. Il peut l’inscrire en pied de son commentaire de verdict, sur une ligne autonome, par exemple `<!-- debut-revue:2026-12-06T09:23:40Z -->`. Le marqueur peut côtoyer celui d’une rectification. L’événement `review_started` porte la provenance `reviewer.reported_start` et un lien vers le commentaire. GitHub atteste l’heure de publication du commentaire. L’heure de début qu’il contient est déclarée par le réviseur. Ne pas la reconstruire depuis un réveil, une mention native, un run, le commit ou l’acquisition du bail. Sans marqueur valide et unique, la durée reste inconnue. Les marqueurs ne comptent pas dans la motivation juridique et ne confèrent aucun droit.

Le rapport distingue les verdicts rendus depuis le déploiement du 6 décembre 2026 à 09 h 24 min 04 s UTC et les têtes devenues conformes depuis cet instant. Dans chaque fenêtre, la rubrique `older_admissions_served` donne le nombre de décisions sur le stock antérieur. Les deux cohortes disposent de leurs propres percentiles et effectifs. Pour les nouvelles admissions sans verdict à la fin de la fenêtre, l’âge est une borne inférieure. Une tête remplacée peut figurer dans cette cohorte historique. Seule la relecture des PR ouvertes donne le stock courant. Les tours dans une fenêtre sont à distinguer du total des tours par PR depuis son ouverture. Un retour qui change la fiche garde la première conformité de sa propre version. Pour suivre la fusion à travers une synchronisation, le calcul exige les liens de parenté et de contenu attestés par le worker. Une décision intermédiaire incompatible interrompt la chaîne.

Chaque collecte peut rapprocher cinq dossiers historiques sans preuve suffisante. Ce parcours lit les fichiers, la conversation, les statuts et les exécutions GitHub, puis vérifie à nouveau les révisions. Il conserve sa position dans le seul rapport de mesure. Un dossier ambigu reste visible et laisse passer le suivant. La collecte respecte la réserve d’API et le délai de reprise du dépôt. Elle ne modifie ni la position de l’inspection ni l’ordre de publication du réviseur. La rubrique `backfill` donne les dossiers parcourus et les erreurs. L’absence d’intervalle calculable laisse le percentile inconnu.


### Conserver une acceptation après une fusion indépendante

Depuis le rattachement des preuves aux seules [dépendances juridiques](review.md#dépendances-juridiques-dune-preuve), la fusion d’un lot sans lien avec B laisse sa preuve ordinaire intacte : la paire suivante est reprise sans nouveau verdict ni pièce supplémentaire. La procédure ci-dessous reste facultative ; elle épingle toutes les fiches présentes et ne sert qu’à une paire liée dont les deux ordres d’intégration ont été justifiés. Lors de l’adoption de cette règle, le changement de `scripts/verdict_proof.py` et de `docs/review.md` modifie toutes les empreintes : chaque acceptation en attente demande une seule décision nouvelle sur la pointe de `main` qui contient la règle ; les fusions indépendantes suivantes ne l’invalident plus.

Le détenteur du bail peut préparer deux décisions favorables sur la même base si les deux revues de fond sont déjà achevées et les deux ordres d’intégration justifiés. Respecter l’ordre des corrections prêtes. Publier la première sans attendre une seconde fiche si celle-ci demande encore du travail. En cas de doute sur les portées, leur justification ou le nombre de décisions en cours, poursuivre la voie habituelle à une décision à la fois. Aucune pièce supplémentaire n’est exigée de l’auteur.

La limite d’une acceptation engagée par défaut ne doit pas immobiliser le réviseur sur une attente externe vérifiée. Conserver séparément les acceptations qui exigent une action nouvelle de l’auteur ou une nouvelle qualification, avec leur blocage daté et leurs preuves. Continuer les autres revues et décisions admissibles. Avant une nouvelle acceptation, vérifier qu’aucune autre autorisation encore consommable ne reste engagée, ou appliquer intégralement le protocole de paire. Une CI encore en cours, une branche seulement en retard ou la fin d’un run ne prouvent pas à elles seules qu’une acceptation a cessé d’être engagée. Ne retirer ni modifier un verdict pour libérer une place ; au retour d’un dossier différé, réévaluer son appartenance à l’inventaire sur les versions actuelles.

Pour la décision sur B, examiner l’ajout A dans son intégralité. Établir que le résultat des cas de B et de sa contre-épreuve reste le même avant et après l’intégration de A. Répéter l’exercice en sens inverse pour la décision sur A. Consigner les articles et leurs versions, les notes, les personnes, les conditions, les effets et les renvois explicites ou implicites qui déterminent les issues. `minimum_pair_scope(root, data)` calcule les lots à examiner au minimum. Compléter avec les dépendances juridiques indirectes. Deux listes disjointes ne démontrent rien à elles seules. Pour chaque fiche intégrée à références opaques, réattester dans les deux décisions les sources datées, le blob et la portée vérifiés au moyen de `sources-historiques:v1`. Une ancienne fusion ne vaut pas attestation.

Conserver la commande et ses motifs juridiques publics. Dans le verdict de B, placer le bloc suivant après les attestations historiques, avant le marqueur éventuel `debut-revue`. Dans celui de A, inverser les rôles. Le JSON occupe une seule ligne. Les identifiants ci-dessous sont des paramètres à remplacer.

```text
<!-- integration-prevue:v1
{"pr":123,"head":"<tête A>","path":"contributions/simplify/<lot A>.json","blob":"<blob A>","candidate_blob":"<blob B>","scope_a":["<lot A>"],"scope_b":["<lot B>"],"analysis_a":"<règles et versions, cas de A et portée motivée>","analysis_b":"<règles et versions, cas de B et portée motivée>","independence":"<pourquoi l’intégration de A conserve les issues de B, contre-épreuve comprise>"}
-->
```

#### Préparer les deux décisions dans le cloud

1. Lire la ref de `main`, notée M. Depuis M uniquement, récupérer les scripts de confiance et les documents de `REVIEW_INPUTS` avec la connexion GitHub autorisée. Dans l’environnement de calcul géré, charger le module `verdict_proof` issu de M. Lire l’arbre Git récursif complet de M. Pour limiter les appels, récupérer `inputs.tar.xz` avec `fetch_file` à la révision immuable `PAIR_ARCHIVE_COMMIT` en base64 et décoder ses octets. Appeler `prepare_pair_tree(out, live_tree, archive)` sur un répertoire vide. Si la fonction retourne des chemins manquants, obtenir chacun à M, puis renouveler l’appel avec `overlay={sha_du_blob: octets}`. La fonction rapproche les données de l’arbre de M avant toute écriture. Ajouter ensuite à `out` les éléments de `REVIEW_INPUTS` lus à M. Le contrôleur et le worker continuent à utiliser leur propre copie de confiance.
2. Recenser les acceptations effectivement engagées sur les PR ouvertes de `main` à partir des discussions, des décisions applicables et des contrôles et fusions en cours, y compris celles d’un passage antérieur. Inclure une décision publiée encore en attente de son contrôle, ainsi qu’une acceptation différée encore consommable par un contrôle, une synchronisation ou un worker en cours. Une PR fusionnée ou fermée n’en fait plus partie ; une observation ancienne de la worklist ne tranche pas son état actuel. L’artefact partiel ne suffit pas à certifier l’inventaire. Si l’inventaire ou la situation d’une acceptation reste incertain dans la réserve d’appels, ne pas déclarer `inventory_complete: true` et conserver le traitement séquentiel. Préparer un paquet de lecture `packet` contenant `proposals` (deux objets `{pr,body}` avec les projets de commentaires complets), `pending` (liste des triplets `{pr,head,base}` déjà engagés), `inventory_complete` (booléen) et `responses` (objets JSON obtenus par GET dans le dépôt, indexés par chemin relatif exact avec ses paramètres).
3. Appeler `pair_offline_preflight(out, packet)`. Un résultat `missing_read` désigne une lecture manquante du connecteur. Les routes utilisées sont `git/ref/heads/main`, `pulls/N`, `compare/M...H?per_page=1`, `git/trees/S?recursive=1` pour les révisions et leurs ancêtres communs, et `git/blobs/S` pour les deux fiches. Réutiliser les réponses immuables. Le paquet reste sous le contrôle du réviseur. Aucune commande ni aucun fichier exécutable d’une branche candidate n’est nécessaire. Si `pair` est nul, ne pas engager une seconde acceptation. Sinon, `next` identifie la prochaine PR du plan. Le résultat est `routing_only` et ne donne aucun droit de publication.
4. Avant **chaque** publication, relire la ref Git, les PR, l’attribution, les tickets et les discussions, refaire le précontrôle avec les réponses mutables fraîches puis suivre la procédure du bail (renouvellement par CAS, relecture, vérification de la génération et de la marge). Pour la seconde, utiliser en première position le commentaire effectivement publié, authentifié et encore applicable. Il doit être le seul élément de `pending`. Si sa tête ou la base a changé, si le commentaire a été retiré ou si une preuve a déjà été consommée pour la seconde, arrêter ce plan et reprendre l’état courant. Ne jamais engager une troisième acceptation en attente. Un préparateur reste en lecture seule. Seul le détenteur confirmé publie successivement, sans modifier la cadence du worker sérialisé.

#### Vérifier le transfert

La preuve initiale fixe déjà le chemin, le mode et le blob exacts du seul ajout prévu. Toutes les contributions présentes, le corpus, les règles, l’attribution, le ticket et le verdict restent vérifiés. Le transfert s’applique à une seule avancée de `main` par la fusion attendue, à deux parents vérifiés, avec éventuellement une synchronisation du candidat à diff identique. Le code vérifie l’identité du robot, la PR fusionnée, la révision de fusion, le diff complet et les empreintes. Une autre intégration, une modification pertinente ou une attestation insuffisante impose de revenir aux vérifications ordinaires. Le protocole mis à jour peut nécessiter une qualification initiale des anciennes preuves.

Si le premier dossier fusionne avant que le second ait obtenu son statut et son artefact de confiance sur M, le commentaire seul ne permet aucun transfert. Suivre la qualification sur la paire courante sans demander de changement à l’auteur. Pour compter une revue de fond évitée, relever le même verdict autorisé, son sceau initial, la première fusion, le contrôle consommant ce sceau sur la nouvelle paire sans nouveau verdict, puis la deuxième fusion et ses parents. Un précontrôle local concluant ou un run vert isolé ne constitue pas cette observation.

## V2 · Mesurer les répétitions entre chapitres

L’expérience prolonge le [prototype inter-lots #11604](https://github.com/AlexMasmej/code-du-travail/pull/11604). Elle distingue la répétition de notes d’application de celle des dispositions elles-mêmes. Une note commune est reproduite sous le premier article rencontré. Chaque autre article conserve sa rubrique de note et un repère vers cette reproduction. Pour un passage du corps du texte, la simulation pose des bornes autour du bloc et rappelle sur place le champ de l’article consulté.

### Reproduire la mesure

Installer les dépendances de `scripts/requirements-print.txt`. Placer dans un dossier les deux relevés [renvois.json et renvois-v2.json de DakotaTexas](https://github.com/DakotaTexas/code-du-travail-renvois/tree/e05e1c8ee3666ea9b48c4e132fd576e503de5455/resultats). Le lecteur de `scripts/audit.py` contrôle les deux empreintes et les versions avant le calcul.

```sh
python -m unittest discover -s tests -p test_measure.py
python scripts/audit.py repetitions /chemin/vers/resultats --measure
```

Le script écrit son rapport JSON sur la sortie standard. Sans `--measure`, il saute les trois compositions A4. Les PDF temporaires disparaissent en fin de calcul. Le corpus, les fiches et les fichiers publiés restent intacts.

### Résultat expérimental

Sur les textes de `a275c71e`, le calcul porte sur 576 lots après exclusion des 261 versions signalées. Les 140 familles retenues concernent 1 134 versions dans 288 lots et 296 chapitres. Le gain en mots inclut le coût des repères. Les pages sont mesurées sur le manuscrit entier avec la même mise en page.

| Variante | Pages A4 | Lignes | Mots évités par rapport à la base |
| --- | ---: | ---: | ---: |
| Texte intégré | 3 057 | 124 006 | 0 |
| 92 familles de notes | 2 996 | 121 314 | 36 840 |
| Notes et 48 familles de passages | 2 992 | 121 193 | 38 830 |

Les 61 pages de notes et les 4 pages supplémentaires de passages restent des gains expérimentaux. La publication courante n’en tient pas compte. La sélection gloutonne écarte les recouvrements et ne garantit pas un optimum.

### Composer une épreuve navigable

```sh
python scripts/audit.py repetitions /chemin/vers/resultats --preview ../V2-notes-communes.pdf > ../repetitions.json
```

Le PDF doit être nouveau et situé hors du dépôt. La composition conserve tout le corps de chaque article. Chacun des 952 renvois donne le numéro de l’article local, le numéro de l’article qui porte la note commune et la page à consulter. Le lien mène à l’intitulé de la note. Lire « ces dispositions » dans le contexte de l’article de départ. Le contexte de l’article d’accueil ne se substitue jamais à celui de départ.

Sur la même base, cette épreuve de 2 996 pages conserve les 92 notes communes à leur premier emplacement et présente les 952 autres occurrences sous forme de liens. La formulation des repères diffère de la simulation pour préciser leur portée. Les gains en mots du tableau concernent la simulation seule. Les deux modes conservent les mêmes dimensions et la même typographie du corps.

### Lire une famille

Chaque membre indique le lot, la version, le chemin entier, les dates, les empreintes des données et la plage de lignes inclusive à partir de 1. Les lignes concernent la fiche ou la note, sans préjuger de la numérotation juridique des alinéas. Les renvois numérotés entrants et sortants sont des pistes à vérifier. Les plages, les références implicites, les subdivisions et les codes cités doivent être reconstitués à la lecture.

La détection exige plusieurs chapitres et lots et un même préfixe L, R ou D. Elle écarte les numéros ambigus, les versions hors vigueur, les tableaux HTML, les pièces externes et les sections couvrant déjà plusieurs articles. Une note doit être identique en texte et en HTML et ne pas avoir été incorporée. Un bloc doit être rigoureusement identique dans les fiches. Le témoin en source est soit le passage retrouvé une seule fois, soit un article entier commun, après harmonisation des espaces et des apostrophes pour ce témoin seulement. La simulation recalcule les groupes avant de les utiliser et contrôle la restitution exacte des chaînes de caractères.

### Contre-épreuves avant toute proposition

- **Note sous R. 5132-10-6 et R. 5132-11.** À date constante, remplacer un lieu métropolitain par Saint-Martin. La note restituée doit conserver le I et le renvoi aux conditions dérogatoires du II du décret n° 2024-560, ainsi que le sort des demandes en cours au III. Une date unique affichée partout perdrait la dérogation. Toute anomalie bibliographique de la source reste à examiner séparément.
- **L. 5132-5 et L. 5134-29.** Pour une période d’essai relevant du 2°, une offre de CDD de six mois remplit la condition de durée du contrat proposé. Ramener le CDD à cinq mois fait échouer cette condition. L’accord de l’employeur au 1°, le champ du contrat défini avant le bloc et les dispositions propres qui le suivent doivent rester à leur place.
- **D. 2352-9 et D. 2362-9.** Deux organisations ont chacune cinq élus pour trois sièges. Le dernier siège va à celle qui a le plus de suffrages cumulés au premier tour. Inverser les suffrages inverse ce dernier siège. Vérifier séparément la composition de chaque collège et le sens du renvoi au deuxième alinéa.

La restitution textuelle seule ne garantit ni l’équivalence juridique ni la facilité de consultation. Avant tout usage éditorial, comparer la source, la fiche et chaque variante, vérifier les deux sens de lecture et les exceptions, tester la recherche en PDF et sur papier et obtenir une revue indépendante. Le rapport ne délivre aucune attribution ni aucun verdict. Les règles de [participation](../AGENT.md) et de [revue](review.md) restent applicables.

## Variantes interchapitres

```sh
python3 scripts/audit.py variantes /chemin/vers/releves > /tmp/variantes.json
```

La commande relit les mêmes deux relevés vérifiés que `repetitions`. Elle classe les ressemblances entre des articles de même rang appartenant à des lots et chapitres distincts. Elle ne modifie aucun texte et ne simule aucun regroupement. **Le nombre de mots communs sert uniquement au classement.** Le nombre de mots ou de pages économisables reste inconnu.

La comparaison porte sur la fiche intégrée, soit un paragraphe entier, soit la totalité de sa section, de 30 à 600 mots. Les exclusions de `repetitions` s’appliquent, ainsi que l’exclusion des sections avec note incorporée et des paragraphes déjà retenus pour un bloc exact. La note d’origine reste disponible pour la relecture.

Le repérage cherche deux suites distinctes de cinq mots communs, échantillonnées tous les cinq mots d’un côté et recherchées à chaque position de l’autre. Il écarte les suites indexées dans plus de 40 passages. L’alignement compare les mots et la ponctuation. Les variations limitées à l’espacement ou à la ponctuation sont hors recherche. Une paire doit partager au moins 24 mots dans des suites identiques d’au moins quatre mots, couvrant au moins la moitié du passage le plus long. Le classement retient d’abord les paires ayant le plus de mots communs et ne réutilise aucun paragraphe. Un mot commun compte une fois pour les deux membres. Ce tri est déterministe et non exhaustif.

Dans chaque paire, `left` et `right` donnent la version, le lot, la subdivision et le texte examiné. Les lignes `first_line` et `last_line` sont inclusives, numérotées à partir de 1 dans la section intégrée, en séparant sur le caractère de fin de ligne. Pour éviter d’attribuer une reformulation à un alinéa incertain, `source` reproduit le texte entier de l’article figé avec sa propre numérotation et sa note séparée. Les bornes `start` incluse et `stop` exclue de chaque différence sont en caractères Unicode depuis zéro dans le passage intégré de chaque côté.

Les indicateurs de champ, de seuil, de date ou délai, de polarité, de coordination et de renvoi s’appuient sur les termes modifiés et leur voisinage. Ils peuvent signaler un mot inchangé ou manquer une exception. Relire le contexte des deux articles, leurs notes et les renvois dans les deux sens. Les numéros relevés ne résolvent ni les intervalles ni les codes externes. Le rapport ne constitue ni une attribution ni une validation juridique.

### Préparer les lectures inter-lots en parallèle

```sh
python3 scripts/audit.py repetitions /chemin/vers/releves > /tmp/lecture-1.json
python3 scripts/audit.py repetitions /chemin/vers/releves --previous /tmp/lecture-1.json > /tmp/lecture-2.json
```

Le tableau `reading_queue` suit le gain net décroissant de la simulation, coût des repères inclus. Chaque indice de `reading_waves` désigne une famille de `families` et sa ligne dans `reading_queue`, à partir de zéro. Chaque groupe accueille au plus trois lectures sans lot commun détecté, en plaçant chaque famille dans le premier groupe compatible. Le périmètre comprend les membres, les références numérotées entrantes et les destinations directes trouvées, y compris les homonymes. Examiner séparément `unresolved_numbers`, les autres codes, les plages, les renvois implicites et les effets indirects. Ce classement de recherche ne change ni les attributions ni l’ordre des verdicts.

Le rapport antérieur est facultatif. Pour retrouver ses observations, comparer `family_id` et `context_sha256`. Le champ `same_recorded_inputs` compare la famille reconstruite, les ambiguïtés de numéro détectées et les lots complets du corpus et des fiches associées, cas et notes compris. Un changement extérieur au périmètre peut encore avoir un effet juridique. Vérifier la provenance du rapport, les règles et le diff de base avant de réutiliser un relevé factuel. Rejouer les cas et les contre-épreuves, notamment les dates et exceptions territoriales de chaque membre. Le rapport antérieur ne détermine ni la sélection ni la composition. Il ne contient aucune autorisation de publier et ne remplace jamais une preuve du contrôleur.
