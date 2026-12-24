---
name: verify
description: Vérifie une modification de Verbatim (transcription) avant de la déclarer terminée. À utiliser après tout changement de code et avant toute PR.
---

# Vérifier Verbatim

1. `pip install -r requirements-dev.txt` une fois, puis `python -m pytest`. Moins d'une
   minute. Les moteurs lourds sont remplacés par des doublures : aucun GPU ni clé requis.
2. **Chemin du texte** (transcription, relecture, base, export, interface) : suivre
   « Intégrité du texte » dans `AGENTS.md`, avec un aller-retour contenant `é è ê à ç œ`.
3. **Relecture ou garde-fous** : `python tools/evaluate_guardrails.py`, avant et après le
   changement. Aucune catégorie ne doit reculer. Un cas mal traité s'ajoute à
   `tests/corpus/` avec une phrase inventée.
4. **Interface** : lancer `python run.py`, ouvrir un projet, modifier un bloc, recharger et
   vérifier que rien n'est perdu. Joindre une capture sans donnée réelle.
5. **Empaquetage Windows** (`packaging/`, `desktop.py`, dépendances) : l'exécutable n'est
   construit qu'après fusion. Le signaler comme non vérifié.

## Règles

- Pas d'appel réel à Modal, RunPod, Claude ou NVIDIA pour vérifier, sauf demande du mainteneur.
- Un test qui échoue faute de dépendance n'est pas un test réussi : compléter
  `requirements-dev.txt`.
- Ne jamais supprimer ou assouplir un test pour le faire passer.

## Rendre compte

Commandes lancées, résultats, et ce qui n'a pas pu être vérifié. Ne pas écrire « terminé »
tant qu'un contrôle est rouge.
