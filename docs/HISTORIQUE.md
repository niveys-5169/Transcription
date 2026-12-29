# Historique technique

Les passages du README consacrés à RunPod Serverless sont conservés uniquement
pour retracer le prototype. Ils ne décrivent plus un chemin supporté.

Depuis le plan v2, Verbatim utilise un pod HTTP RunPod avec WhisperX,
alignement mot à mot et diarisation pyannote ; les détails d’usage et de
validation sont maintenus dans [PLAN.md](PLAN.md) et [RECETTE.md](RECETTE.md).

## 2026-12-29 — torch 2.8.0 → 2.13.0 (alertes Dependabot torch)

- whisperx 3.8.x exige toujours `torch~=2.8.0` : il est installé avec
  `--no-deps` depuis `requirements-nodeps.txt`, ses dépendances étant reprises
  dans `requirements.txt`. Choix assumé, hors support de whisperx.
- Roues CUDA 12.9 (ctranslate2 reste sur CUDA 12), torchaudio 2.11.0,
  torchvision 0.28.0, torchcodec 0.16.0.
- Vérification au build : exécution du VAD et de l'alignement français sur CPU.
- **Non validé** : transcription et diarisation réelles sur GPU.
- Retour arrière : annuler ce changement ; les images précédentes restent
  disponibles sous le tag `transcription-pod:<sha>`.

## 2026-12-18 — whisperx 3.7.9 → 3.8.6, pyannote 3.4.0 → 4.2.0

Migration de la pile de diarisation, en gardant torch/torchaudio 2.8.0+cu128.

- Cible demandée (torch/torchaudio 2.13) abandonnée : torchaudio s'arrête à
  la 2.11.1 et toutes les versions de whisperx 3.8 déclarent `torch~=2.8.0`,
  `torchaudio~=2.8.0`, `torchvision~=0.23`. Dépasser 2.8 ne se résout qu'avec
  `--no-deps`, hors support.
- pyannote 4.1+ exige Python >= 3.11 : base `nvidia/cuda:12.8.1-runtime-ubuntu24.04`
  (Python 3.12) pour le Dockerfile et `add_python="3.12"` pour Modal.
- `DiarizationPipeline(token=...)` remplace `use_auth_token=...` ; le modèle par
  défaut devient `pyannote/speaker-diarization-community-1` (conditions
  d'utilisation à accepter avec le compte du jeton HF ; `DIARIZATION_MODEL`
  pour le changer).
- pyannote 4 charge ses checkpoints avec `weights_only=False` ; la liste
  d'autorisation de `pod_server._allow_pyannote_checkpoints` reste en secours.
- torchcodec (tiré par whisperx) lit l'audio : ffmpeg est conservé dans l'image.
- Premier build en échec sur `import torchcodec` : torchcodec charge
  `libpython3.12.so.1.0`, absente de l'image. Le paquet `libpython3.12t64` est
  installé dans le Dockerfile et dans l'image Modal.
- Vérification au build ajoutée : `torch` en 2.8.x et `import torchcodec`. La
  vérification `use_auth_token` de huggingface_hub est supprimée (obsolète).
- **Non validé** : build d'image GPU et transcription réelle avec diarisation
  (voir la liste de recette dans la description de la PR).

## 2026-11-22 — torch 2.5.1 → 2.8.0 (CVE-2025-32434)

torch <= 2.5.1 permettait d'exécuter du code au chargement d'un modèle
piégé, même avec `torch.load(..., weights_only=True)` (CVE-2025-32434,
critique, corrigée en 2.6). Montée groupée : torch/torchaudio 2.8.0 (roues
cu128), whisperx 3.7.9, pyannote.audio 3.4.0, ctranslate2 inchangé (4.5.0).

- Plafond : whisperx 3.7.9 est la dernière version sous pyannote 3.x, et
  toutes les versions de whisperx exigent `torch~=2.8.0`. torchaudio 2.9
  supprime `AudioMetaData`, dont pyannote 3.x dépend. Aller au-delà de 2.8
  demande whisperx 3.8 + pyannote 4 (autre API, autre modèle de
  diarisation, `token` au lieu de `use_auth_token`).
- `whisperx.DiarizationPipeline` n'existe plus au niveau du paquet depuis
  whisperx 3.4 : import depuis `whisperx.diarize`.
- torch >= 2.6 charge en `weights_only=True` par défaut ; pyannote 3.x ne le
  prévoit pas et le modèle VAD échouait (« Unsupported global:
  omegaconf.listconfig.ListConfig »). `pod_server._allow_pyannote_checkpoints`
  autorise les seules classes de données des checkpoints, et le build de
  l'image charge le modèle VAD pour le vérifier.

## 2026-09-17 — 400 à la diarisation : huggingface_hub 1.x

Troisième et dernier maillon de la même journée. Une fois cuDNN réglé
(ci-dessous), le pod transcrivait et alignait, puis répondait 400 à
l'étape diarisation : `hf_hub_download() got an unexpected keyword
argument 'use_auth_token'`. pyannote.audio 3.3.2 ne déclare que
`huggingface_hub>=0.13` mais appelle encore `hf_hub_download(...,
use_auth_token=...)`, argument supprimé par huggingface_hub 1.0 (remplacé
par `token`). Rien ne bornait la version : `transformers`, que whisperx
déclare sans version, sort en 5.x depuis fin 2025 et exige
`huggingface_hub>=1.3` ; pip suivait.

Correctif : `transformers>=4.48,<5` et `huggingface_hub>=0.34,<1.0` dans
`requirements.txt` (les 4.5x de transformers exigent hub `<1.0`, les deux
bornes vont ensemble), et une vérification au build qui appelle
`hf_hub_download` avec `use_auth_token` — exactement le contrat dont
pyannote 3.3.2 a besoin.

Faux pas intermédiaire : la première version de cette vérification
inspectait la signature de `hf_hub_download`, et a fait échouer le build de
l'image sur la 0.36.2 pourtant correcte. En 0.x, `use_auth_token` n'est
pas dans la signature : c'est le décorateur `validate_hf_hub_args` qui
l'accepte et le convertit en `token`. D'où la vérification par appel réel
(`local_files_only=True`, sans réseau) : seul un `TypeError` fait échouer
le build.

Au passage : httpx journalise l'URL complète de chaque requête en INFO, et
la clé API RunPod voyage en paramètre `?api_key=...` de l'API GraphQL. Elle
finissait donc en clair dans `app.log`, et de là dans les extraits collés
pour diagnostic. `app/logging_setup.py` masque désormais la valeur des
paramètres sensibles sur le logger `httpx`. La clé exposée dans un log
avant ce correctif est à révoquer et régénérer dans la console RunPod.

Règle retenue : chaque dépendance lourde du pod (torch, whisperx,
ctranslate2, pyannote, huggingface_hub) est épinglée explicitement dans
`requirements.txt`, avec sa raison ; le minimum transitif déclaré par une
bibliothèque ne dit rien de son maximum réel.

## 2026-09-17 — 502 puis 404 : sous-bibliothèques cuDNN 9 introuvables

Deuxième plantage du même genre, juste après le passage à cuDNN 9 ci-dessous.
Le pod répondait 200 sur `/health`, chargeait bien le modèle VAD (torch),
puis mourait à la première inférence ctranslate2 avec
`Unable to load any of {libcudnn_cnn.so.9.1.0, libcudnn_cnn.so.9.1,
libcudnn_cnn.so.9, libcudnn_cnn.so}` puis `Invalid handle. Cannot load
symbol cudnnCreateConvolutionDescriptor` — un abort natif, pas une
exception Python. Le conteneur redémarrait ; l'application voyait 502 (port
orphelin), 502, puis 404 (route retirée par le proxy pendant le
réenregistrement) et abandonnait sur « Réponse du pod illisible (HTTP
404) », un message qui suggérait à tort un problème de propagation de
route.

Cause : cuDNN 9 est découpé en une bibliothèque principale
(`libcudnn.so.9`, que torch précharge) et des sous-bibliothèques
(`libcudnn_graph`, `libcudnn_ops`, `libcudnn_cnn`...) que la principale
ouvre elle-même par `dlopen` sur leur seul nom, à la première convolution.
Le wheel `nvidia-cudnn-cu12` les dépose dans
`site-packages/nvidia/cudnn/lib`, un dossier que le chargeur dynamique ne
parcourt pas. Avoir importé torch ne suffit donc pas (leçon du correctif
précédent, incomplète) : c'est exactement le cas documenté dans le README
de faster-whisper, dont la réponse est `LD_LIBRARY_PATH`.

Correctif, ceinture et bretelles :

- `Dockerfile` : `LD_LIBRARY_PATH` inclut les dossiers `lib` des wheels
  `nvidia/cudnn` et `nvidia/cublas`, et le build vérifie que
  `ctypes.CDLL('libcudnn_cnn.so.9')` — le même `dlopen` par nom que fait
  cuDNN en production — réussit.
- `pod_server.py` : `_preload_cudnn()` charge les sous-bibliothèques par
  chemin complet en `RTLD_GLOBAL` avant toute inférence (chemin WhisperX et
  chemin faster-whisper direct) ; un `dlopen` ultérieur sur leur `SONAME`
  les retrouve sans parcourir de dossier, même si RunPod écrase la variable
  d'environnement au lancement.
- `app/engines/runpod_pod.py` : le message d'erreur après trois tentatives
  retient le statut le plus parlant vu (502/503/504 prime sur 404) plutôt
  que le dernier, pour orienter vers les logs du pod.

Règle retenue : toute image qui fait tourner ctranslate2 sur le cuDNN des
wheels pip doit exposer `nvidia/cudnn/lib` au chargeur dynamique
(`LD_LIBRARY_PATH` ou préchargement), l'import de torch ne le fait pas.

## 2026-09-17 — 502 après création du pod : cuDNN 8 vs 9

Le pod répondait 200 sur `/health` puis plantait (processus tué, pas une
exception Python) à la première transcription, avec
`libcudnn_ops_infer.so.8` introuvable côté ctranslate2 ; le proxy RunPod
renvoyait alors 502 aux trois tentatives, le conteneur redémarrant sans
personne derrière le port 8000. Cause : torch 2.5.1 installe
`nvidia-cudnn-cu12==9.1` (cuDNN 9), mais whisperx==3.3.1 épinglait
`ctranslate2<4.5.0`, qui exige cuDNN 8. Règle retenue : avec torch 2.5.x,
`ctranslate2` doit être en `>=4.5.0` (cuDNN 9). Correctif : whisperx 3.3.2
(qui autorise `ctranslate2>=4.5.0`) et épinglage explicite de
`ctranslate2==4.5.0` dans `requirements.txt`.

À la même occasion, l'image du pod a changé de base :
`runpod/base:0.6.2-cuda12.1.0` (couche `nvidia/cuda:12.1.0-*`) affichait la
bannière « THIS IMAGE IS DEPRECATED and is scheduled for DELETION » —
NVIDIA supprime les tags CUDA en fin de vie de Docker Hub six mois après
leur passage en EOL. Nouvelle base : `nvidia/cuda:12.8.2-runtime-ubuntu22.04`
(image officielle maintenue), sur laquelle le `Dockerfile` installe
lui-même Python 3.10 (celui d'Ubuntu 22.04, même version que l'image
précédente) et `ffmpeg` explicitement. Les roues PyTorch cu121 gardent leur
propre runtime CUDA embarqué, donc la version CUDA de la base n'a pas
d'incidence sur la pile de transcription.
