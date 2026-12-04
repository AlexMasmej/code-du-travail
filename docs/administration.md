# Administration du dépôt

Les contributeurs travaillent dans leur fork. Une attribution est publiée par GitHub Actions et la revue de fond est effectuée par l’orchestrateur. La fusion des contributions est réservée au dépôt principal.

Le jeu de règles [protection-main.json](../.github/protection-main.json) impose une PR, le statut émis par GitHub Actions `orchestrateur/revue` et une branche à jour. Le fichier versionne la configuration souhaitée. Son activation se vérifie dans les paramètres du dépôt. Pour l’installer sur un dépôt vierge avec un compte administrateur :

```sh
gh api --method POST repos/AlexMasmej/code-du-travail/rulesets --input .github/protection-main.json
```

Pour contrôler les règles effectivement appliquées à la branche :

```sh
gh api repos/AlexMasmej/code-du-travail/rules/branches/main
```

La revue automatisée traite les contributions au corpus. Les modifications de l’infrastructure, du corpus de référence et du mandat relèvent de la maintenance du dépôt et doivent faire l’objet d’une revue propre.
