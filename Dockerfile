# Base officielle NVIDIA maintenue (remplace runpod/base:0.6.2-cuda12.1.0,
# dont la couche nvidia/cuda:12.1.0-*-ubuntu22.04 est en fin de vie —
# NVIDIA supprime les tags EOL de Docker Hub six mois après leur passage en
# EOL, voir doc/unsupported-tags.md du dépôt NVIDIA ; le jour où c'est fait,
# `docker pull` échoue sur tout hôte RunPod sans l'image déjà en cache et le
# pod ne démarre plus). nvidia/cuda:12.8.1-runtime-ubuntu24.04 est listée
# dans doc/supported-tags.md. On y installe nous-mêmes le peu dont le pod a
# besoin : Python 3.12 (celui d'Ubuntu 24.04), pip, ffmpeg (requis par
# whisperx.load_audio et par torchcodec, que pyannote 4 utilise pour lire
# l'audio ; torchcodec charge aussi libpython3.12.so.1.0, fournie par
# libpython3.12t64). Ubuntu 22.04 (Python 3.10) ne convient plus : pyannote.audio 4.1+
# exige Python >= 3.11.
#
# Les roues torch==2.13.0+cu129 embarquent leur propre runtime CUDA via les
# paquets pip nvidia-* (cuBLAS 12.9, cuDNN 9...). Le CUDA de l'image de
# base ne sert qu'au pilote/conteneur ; il reste dans la même famille CUDA 12
# que les roues.
# whisperx est installé sans ses contraintes de version (voir
# requirements-nodeps.txt).
FROM nvidia/cuda:12.8.1-runtime-ubuntu24.04

ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 PIP_ROOT_USER_ACTION=ignore PIP_BREAK_SYSTEM_PACKAGES=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
         python3 python3-pip libpython3.12t64 ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt requirements-nodeps.txt /
# `python3 -m pip` plutôt que `pip` : garantit que l'installation atterrit
# dans l'interprète que `python3 -u /pod_server.py`
# exécutera réellement, même si l'image de base résout `pip` et `python3`
# vers des environnements différents (Conda notamment). L'import de
# vérification fait échouer le build tout de suite si ce n'est pas le cas,
# plutôt que de livrer une image qui ne le découvre qu'à l'exécution — un
# pod a échoué en production avec une dépendance de transcription absente.
RUN python3 -m pip install --no-cache-dir \
      --index-url https://download.pytorch.org/whl/cu129 \
      torch==2.13.0+cu129 torchaudio==2.11.0+cu129 torchvision==0.28.0+cu129 \
      torchcodec==0.16.0+cu129 \
    && python3 -m pip install --no-cache-dir -r /requirements.txt \
    && python3 -m pip install --no-cache-dir --no-deps -r /requirements-nodeps.txt \
    && python3 -c "import torch, torchcodec, ctranslate2, whisperx, pyannote.audio, os, nvidia.cudnn; \
         assert torch.__version__.startswith('2.13.'), torch.__version__; \
         assert tuple(map(int, ctranslate2.__version__.split('.')[:2])) >= (4, 5), ctranslate2.__version__; \
         lib = os.path.join(list(nvidia.cudnn.__path__)[0], 'lib'); \
         assert os.path.exists(os.path.join(lib, 'libcudnn_ops.so.9')), lib" \
    && ffmpeg -version | head -1

# cuDNN 9 (wheel nvidia-cudnn-cu12, installé par torch) est découpé en une
# bibliothèque principale et des sous-bibliothèques (libcudnn_cnn.so.9,
# libcudnn_ops.so.9...) que la principale ouvre elle-même par dlopen sur
# leur seul nom, à la première convolution. Le dossier du wheel n'est pas
# sur le chemin de recherche du chargeur : ctranslate2 mourait d'un
# « Unable to load any of {libcudnn_cnn.so.9.1.0, ...} » (abort natif, pas
# d'exception Python) à la première transcription, le conteneur
# redémarrait, et l'application ne voyait que des 502/404 du proxy RunPod.
# `__path__` plutôt que `__file__` : depuis cuDNN 9.10 (torch 2.8),
# nvidia.cudnn est un paquet espace de noms dont `__file__` vaut None.
# Chemin fixe plutôt que calculé : ENV ne peut pas exécuter Python, et la
# vérification ci-dessous fait échouer le build si le dossier bouge ou si
# le chargeur ne trouve toujours pas la sous-bibliothèque par son nom —
# exactement l'opération que cuDNN fait en production. pod_server.py
# précharge aussi ces bibliothèques (ceinture et bretelles, voir
# _preload_cudnn), au cas où RunPod écraserait la variable au lancement.
ENV LD_LIBRARY_PATH=/usr/local/lib/python3.12/dist-packages/nvidia/cudnn/lib:/usr/local/lib/python3.12/dist-packages/nvidia/cublas/lib:${LD_LIBRARY_PATH}
RUN python3 -c "import os, nvidia.cudnn, nvidia.cublas; \
      chemins = os.environ['LD_LIBRARY_PATH'].split(':'); \
      manquants = [p.__name__ for p in (nvidia.cudnn, nvidia.cublas) \
                   if os.path.join(list(p.__path__)[0], 'lib') not in chemins]; \
      assert not manquants, f'dossiers absents de LD_LIBRARY_PATH : {manquants}'" \
    && python3 -c "import ctypes; ctypes.CDLL('libcudnn_cnn.so.9'); print('libcudnn_cnn.so.9 trouvée par son nom.')"

# Le modele large-v3 n'est plus precharge ici (comme avant) : ca gonflait
# cette image de plusieurs Go, et RunPod doit la retirer en entier a chaque
# fois qu'un pod de secours atterrit sur un hote qui ne l'a pas deja en
# cache local — plus de 10 minutes, largement au-dela du budget prevu pour
# tout le demarrage (voir runpod_pod_boot_timeout_seconds). L'image reste
# donc legere ; pod_server.py met les caches Hugging Face et torch.hub sur le
# volume reseau RunPod (/runpod-volume) quand un pod l'a attache, pour ne payer
# qu'une fois les telechargements de Whisper, de l'alignement et de pyannote sans
# alourdir l'image elle-meme (voir le README, section « Pod : volume
# reseau »).

COPY pod_server.py /pod_server.py

# torch >= 2.6 charge en weights_only=True par défaut ; pyannote 4 charge ses
# checkpoints avec weights_only=False explicite, et pod_server.py garde une
# liste d'autorisation de secours. Le modèle VAD embarqué par WhisperX (aucun réseau requis)
# est chargé ici, sur CPU, avec la liste d'autorisation de pod_server.py :
# le build échoue si un checkpoint pyannote n'est plus chargeable, au lieu
# d'un pod qui ne le découvre qu'à la première transcription.
RUN cd / && python3 -W ignore -c "import pod_server; pod_server._allow_pyannote_checkpoints(); \
      from whisperx.vads.pyannote import load_vad_model; vad = load_vad_model('cpu'); \
      import numpy, torch; vad({'waveform': torch.zeros(1, 80000), 'sample_rate': 16000}); \
      print('Modèle VAD pyannote chargé et exécuté.'); \
      import whisperx; from whisperx.diarize import DiarizationPipeline; \
      modele, meta = whisperx.load_align_model(language_code='fr', device='cpu', model_dir='/tmp/align'); \
      texte = 'élève très prêt à la leçon du cœur'; \
      r = whisperx.align([{'start': 0.0, 'end': 5.0, 'text': texte}], modele, meta, numpy.zeros(80000, dtype=numpy.float32), 'cpu'); \
      assert r['segments'], r; print('Alignement français exécuté.')" \
    && rm -rf /tmp/align

# Cette image est exclusivement destinée au pod RunPod. Il démarre le serveur
# HTTP qui expose `/health` et `/transcribe`.
CMD ["python3", "-u", "/pod_server.py"]
