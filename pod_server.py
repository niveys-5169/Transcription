"""
Serveur HTTP du pod GPU RunPod.

Le pod expose une transcription GPU continue par son URL de proxy
(``https://{pod_id}-{port}.proxy.runpod.net``).

L'image Docker démarre directement ce serveur. RunPod Serverless ne fait plus
partie de l'architecture.
"""
from __future__ import annotations

import base64
import ctypes
import gc
import sys
import traceback
from email import policy
from email.parser import BytesParser
import hmac
import json
import os
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# HF_HUB_ENABLE_HF_TRANSFER est déprécié (huggingface_hub a basculé son
# transfert accéléré sur le backend Xet) : s'il traîne dans l'environnement
# (une image de base pourrait le définir ; la nôtre ne le fait plus), il ne
# fait plus rien à part déclencher un FutureWarning à chaque import. On le
# retire et on active son remplaçant à la place, avant tout import de
# faster_whisper/huggingface_hub — le `pop` reste inoffensif si la variable
# est déjà absente.
os.environ.pop("HF_HUB_ENABLE_HF_TRANSFER", None)
os.environ.setdefault("HF_XET_HIGH_PERFORMANCE", "1")

VALID_MODELS = {"tiny", "base", "small", "medium", "large-v3"}
VOLUME_ROOT = "/runpod-volume"
# Modèle de diarisation pyannote 4 (défaut de whisperx 3.8). Ses conditions
# d'utilisation doivent être acceptées une fois avec le compte du jeton HF :
# https://huggingface.co/pyannote/speaker-diarization-community-1
DIARIZATION_MODEL = os.environ.get("DIARIZATION_MODEL") or "pyannote/speaker-diarization-community-1"
_model_cache: dict[str, object] = {}
_whisperx_model_cache: dict[tuple[str, str | None, str | None], object] = {}
_align_model_cache: dict[str, tuple[object, object]] = {}
_diarizer_cache: dict[tuple[str, str], object] = {}
_model_cache_lock = threading.Lock()


def _configure_model_cache_environment() -> None:
    """Place tous les caches de modèles sur le volume réseau persistant."""
    if not os.path.isdir(VOLUME_ROOT):
        return
    hf_home = os.path.join(VOLUME_ROOT, "huggingface-cache")
    os.environ.setdefault("HF_HOME", hf_home)
    os.environ.setdefault("HUGGINGFACE_HUB_CACHE", os.path.join(hf_home, "hub"))
    os.environ.setdefault("TORCH_HOME", os.path.join(VOLUME_ROOT, "torch-cache"))
    os.environ.setdefault("XDG_CACHE_HOME", os.path.join(VOLUME_ROOT, "cache"))


# Les bibliothèques lisent ces variables pendant leur import : configurer les
# caches avant le premier ``import whisperx``.
_configure_model_cache_environment()

# Sous-bibliothèques de cuDNN 9, dans l'ordre de leurs dépendances (graph ←
# ops ← cnn/adv ; les moteurs et l'heuristique s'appuient sur les trois
# premières). Voir _preload_cudnn.
CUDNN_SUBLIBS = (
    "libcudnn_graph.so.9",
    "libcudnn_ops.so.9",
    "libcudnn_cnn.so.9",
    "libcudnn_adv.so.9",
    "libcudnn_engines_precompiled.so.9",
    "libcudnn_engines_runtime_compiled.so.9",
    "libcudnn_heuristic.so.9",
)
_cudnn_preloaded = False


def _preload_cudnn() -> None:
    """Charge en RTLD_GLOBAL les sous-bibliothèques de cuDNN 9 du wheel pip.

    cuDNN 9 est découpé en une bibliothèque principale (``libcudnn.so.9``,
    que torch précharge) et des sous-bibliothèques que la principale ouvre
    elle-même par ``dlopen`` sur leur seul nom (``libcudnn_cnn.so.9``...) au
    moment de la première convolution. Le wheel ``nvidia-cudnn-cu12`` les
    dépose dans ``site-packages/nvidia/cudnn/lib``, un dossier que le
    chargeur dynamique ne parcourt pas : ctranslate2 (faster-whisper) meurt
    alors d'un « Unable to load any of {libcudnn_cnn.so.9.1.0, ...} » puis
    « Invalid handle. Cannot load symbol cudnnCreateConvolutionDescriptor »,
    un abort natif qui tue le processus sans exception Python — le pod
    redémarre et l'application ne voit que des 502/404 du proxy.

    Une fois une bibliothèque chargée ici par son chemin complet, un
    ``dlopen`` ultérieur sur son ``SONAME`` la retrouve sans parcourir le
    moindre dossier. Le ``Dockerfile`` ajoute aussi le dossier à
    ``LD_LIBRARY_PATH`` ; ce préchargement rend le serveur robuste même
    lancé hors de cette image (variable absente ou écrasée par RunPod).
    À appeler après ``import torch`` (qui a déjà chargé cuBLAS et
    ``libcudnn.so.9`` en global) et avant toute inférence ctranslate2.
    """
    global _cudnn_preloaded
    if _cudnn_preloaded:
        return
    _cudnn_preloaded = True
    try:
        import nvidia.cudnn
    except ImportError:
        return
    # Depuis cuDNN 9.10 (torch 2.8), ``nvidia.cudnn`` est un paquet espace
    # de noms, sans ``__init__.py`` : ``__file__`` vaut None, seul
    # ``__path__`` donne son dossier.
    package_dir = (
        os.path.dirname(nvidia.cudnn.__file__)
        if getattr(nvidia.cudnn, "__file__", None)
        else list(nvidia.cudnn.__path__)[0]
    )
    lib_dir = os.path.join(package_dir, "lib")
    for name in CUDNN_SUBLIBS:
        path = os.path.join(lib_dir, name)
        if not os.path.exists(path):
            continue
        try:
            ctypes.CDLL(path, mode=ctypes.RTLD_GLOBAL)
        except OSError as exc:
            print(f"[pod_server] Préchargement de {name} impossible : {exc}")


_pyannote_checkpoints_allowed = False


def _allow_pyannote_checkpoints() -> None:
    """Autorise les classes des checkpoints pyannote sous ``weights_only=True``.

    Depuis torch 2.6, ``torch.load`` charge par défaut en ``weights_only=True``
    (c'est la protection que CVE-2025-32434 contournait en 2.5.1). Pyannote
    3.x charge ses modèles par ``lightning_fabric`` sans préciser
    ``weights_only`` : le modèle VAD embarqué par WhisperX, puis les modèles
    de segmentation et d'embedding de la diarisation, échouent alors sur
    « Unsupported global: omegaconf.listconfig.ListConfig » ou
    « torch.torch_version.TorchVersion ». Plutôt que de rouvrir le chargement
    pickle complet (``TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD``), on n'autorise que
    ces classes de données, recensées dans les checkpoints. Si RunPod journalise
    un autre « Unsupported global: X », c'est ici qu'il faut ajouter X.
    """
    global _pyannote_checkpoints_allowed
    if _pyannote_checkpoints_allowed:
        return
    try:
        import collections
        import typing

        import torch
        from omegaconf.base import ContainerMetadata, Metadata
        from omegaconf.dictconfig import DictConfig
        from omegaconf.listconfig import ListConfig
        from omegaconf.nodes import AnyNode
        from pyannote.audio.core.model import Introspection
        from pyannote.audio.core.task import Problem, Resolution, Specifications
        from torch.torch_version import TorchVersion
    except ImportError:
        return
    torch.serialization.add_safe_globals([
        TorchVersion, Problem, Resolution, Specifications, Introspection,
        ListConfig, DictConfig, ContainerMetadata, Metadata, AnyNode,
        typing.Any, collections.defaultdict,
        # Types natifs cités comme ``ref_type``/``object_type`` des
        # métadonnées omegaconf (référence de classe, pas un objet).
        list, dict, int,
    ])
    _pyannote_checkpoints_allowed = True


# ------------------------------------------------------ journal et mémoire GPU
#
# Chaque travail garde son propre journal (étapes, VRAM, erreurs complètes)
# que l'application relève en direct par /jobs/{id}?since=N. Le même texte
# part aussi sur la sortie standard, donc dans « modal app logs ».

JOB_LOG_MAX = 400
_current = threading.local()


def _log(message: str) -> None:
    """Journalise sur stdout et, dans un travail, dans le journal du travail."""
    print(f"[pod_server] {message}", flush=True)
    job_id = getattr(_current, "job_id", None)
    if not job_id:
        return
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        logs = job.setdefault("logs", [])
        logs.append({"t": round(time.time(), 3), "msg": message})
        job["log_total"] = job.get("log_total", 0) + 1
        if len(logs) > JOB_LOG_MAX:
            # Garder la fin (cause de l'échec) : le client lit par index absolu.
            del logs[: len(logs) - JOB_LOG_MAX]


def _set_stage(stage: str, progress: float) -> None:
    job_id = getattr(_current, "job_id", None)
    if job_id:
        with _jobs_lock:
            job = _jobs.get(job_id)
            if job is not None:
                job["stage"] = stage
                job["progress"] = progress
    _log(f"Étape : {stage}")


def _torch_if_loaded():
    """Le module torch s'il est déjà importé (ne jamais l'importer ici)."""
    return sys.modules.get("torch")


def _gpu_summary() -> str:
    torch = _torch_if_loaded()
    if torch is None:
        return "GPU : torch non chargé"
    try:
        if not torch.cuda.is_available():
            return "GPU : CUDA indisponible"
        free, total = torch.cuda.mem_get_info()
        name = torch.cuda.get_device_name(0)
        reserved = torch.cuda.memory_reserved()
        return (
            f"GPU {name} : VRAM libre {free / 1e9:.1f} / {total / 1e9:.1f} Go "
            f"(réservée par torch {reserved / 1e9:.1f} Go)"
        )
    except Exception as exc:  # noqa: BLE001 - diagnostic seulement
        return f"GPU : état inconnu ({exc})"


def _gpu_total_gb() -> float | None:
    torch = _torch_if_loaded()
    try:
        if torch is not None and torch.cuda.is_available():
            return torch.cuda.mem_get_info()[1] / 1e9
    except Exception:  # noqa: BLE001
        return None
    return None


def _is_cuda_oom(exc: BaseException) -> bool:
    """« CUDA failed with error out of memory » (ctranslate2) ou
    ``torch.OutOfMemoryError`` (alignement, diarisation)."""
    return "out of memory" in str(exc).lower() or type(exc).__name__ == "OutOfMemoryError"


def _empty_torch_cache() -> None:
    gc.collect()
    torch = _torch_if_loaded()
    if torch is not None:
        try:
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:  # noqa: BLE001
            pass


def _release_gpu_memory(*, keep_asr: bool) -> None:
    """Décharge les modèles en cache et rend au pilote la mémoire que
    l'allocateur de torch garde en réserve.

    ctranslate2 (ASR) et torch (alignement, diarisation) ont chacun leur
    allocateur : la mémoire que torch garde « réservée » après une
    diarisation reste invisible pour ctranslate2, qui tombe alors en
    « CUDA failed with error out of memory » au travail suivant.
    """
    with _model_cache_lock:
        _align_model_cache.clear()
        _diarizer_cache.clear()
        if not keep_asr:
            _whisperx_model_cache.clear()
            _model_cache.clear()
    _empty_torch_cache()


def _default_batch_size() -> int:
    raw = os.environ.get("WHISPERX_BATCH_SIZE", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    total = _gpu_total_gb()
    # large-v3 en float16 : batch 16 tient sur 24 Go (L4, A10), pas toujours
    # sur les 16 Go d'un T4.
    return 16 if total is None or total >= 20 else 8


class _StageError(RuntimeError):
    """Échec d'une étape, avec son nom et l'état du GPU au moment de l'échec."""

    def __init__(self, stage: str, exc: BaseException, gpu: str) -> None:
        self.stage = stage
        hint = ""
        if _is_cuda_oom(exc):
            hint = (
                " — mémoire GPU saturée malgré les nouveaux essais "
                "(redéployez avec un GPU de 24 Go : MODAL_GPU=L4,A10, "
                "ou réduisez WHISPERX_BATCH_SIZE)"
            )
        super().__init__(f"Échec à l'étape « {stage} » : {exc}{hint}. {gpu}")


def _with_oom_retry(label: str, fn, *, keep_asr: bool):
    """Exécute ``fn`` ; sur saturation mémoire GPU, libère les caches et
    réessaie une fois."""
    try:
        return fn()
    except Exception as exc:
        if not _is_cuda_oom(exc):
            raise
        _log(f"Mémoire GPU saturée pendant « {label} » : {exc}")
        _release_gpu_memory(keep_asr=keep_asr)
        _log(f"Caches libérés, nouvel essai — {_gpu_summary()}")
        return fn()


def _confidence_from_logprob(avg_logprob: float | None) -> float | None:
    """Mappage indicatif de avg_logprob (~[-1.5, 0]) vers [0, 1].

    Même formule que app/engines/local.py et handler.py — purement
    informatif pour la coloration de relecture côté client, jamais utilisé
    pour modifier le texte transcrit.
    """
    if avg_logprob is None:
        return None
    return round(max(0.0, min(1.0, 1.0 + avg_logprob / 1.5)), 3)


def _model_cache_dir():
    """Cache Hugging Face sur le volume reseau RunPod, s'il est monte.

    Voir app/engines/runpod_pod.py (VOLUME_MOUNT_PATH) pour le cote creation
    du pod : c'est lui qui demande a RunPod de monter le volume a ce meme
    chemin. Un volume survit a la recreation d'un pod : le modele n'y est
    telecharge qu'une fois, sans avoir a l'embarquer dans l'image Docker
    (ce qui la rendrait lourde a tirer). Sans volume configure, on retombe
    sur le cache Hugging Face par defaut de l'image.
    """
    if os.path.isdir(VOLUME_ROOT):
        return os.path.join(VOLUME_ROOT, "huggingface-cache", "hub")
    return None


def get_model(model_size):
    if model_size not in VALID_MODELS:
        model_size = "large-v3"
    if model_size not in _model_cache:
        # cuDNN 9 vient du wheel torch (nvidia-cudnn-cu12) ; ctranslate2 ne
        # le trouve que si torch a déjà été importé (il précharge la
        # bibliothèque en RTLD_GLOBAL). Le chemin WhisperX importe déjà
        # torch en premier ; ce chemin de secours faster-whisper direct ne
        # le faisait pas.
        import torch  # noqa: F401
        from faster_whisper import WhisperModel

        _preload_cudnn()
        print(f"[pod_server] Chargement du modele '{model_size}' sur GPU (float16)...")
        _model_cache[model_size] = WhisperModel(
            model_size, device="cuda", compute_type="float16",
            download_root=_model_cache_dir(),
        )
        print(f"[pod_server] Modele '{model_size}' pret.")
    return _model_cache[model_size]


def _transcribe_with_whisperx(
    audio_path: str, model_size: str, language: str | None,
    initial_prompt: str | None, diarize: bool,
) -> dict:
    """WhisperX : transcription, alignement mot à mot et diarisation optionnelle.

    Chaque étape est journalisée (durée, VRAM) ; une saturation mémoire GPU
    déclenche une libération des caches puis un nouvel essai (batch ASR
    divisé par deux) au lieu d'un échec immédiat.
    """
    _configure_model_cache_environment()
    import whisperx

    stage = "Préparation"
    try:
        # whisperx importe torch ; les sous-bibliothèques cuDNN doivent être
        # chargées avant la première inférence ctranslate2 (model.transcribe).
        _preload_cudnn()
        # Avant load_model (modèle VAD pyannote) et la diarisation.
        _allow_pyannote_checkpoints()
        if model_size not in VALID_MODELS:
            model_size = "large-v3"
        device = "cuda"
        language = None if language in (None, "", "auto") else language
        prompt = initial_prompt or None
        model_key = (model_size, language, prompt)
        _log(f"Début du travail — {_gpu_summary()}")

        stage = f"Chargement du modèle {model_size}"
        _set_stage(stage, 0.05)

        def load_asr():
            with _model_cache_lock:
                model = _whisperx_model_cache.get(model_key)
                if model is not None:
                    _log("Modèle déjà en mémoire.")
                    return model
                # Un seul pipeline ASR en VRAM : quand la langue ou le
                # lexique change, décharger l'ancien avant de charger.
                _whisperx_model_cache.clear()
            _empty_torch_cache()
            started = time.monotonic()
            model = whisperx.load_model(
                model_size, device, compute_type="float16", language=language,
                download_root=_model_cache_dir(),
                # FasterWhisperPipeline.transcribe() ne reçoit pas d'options
                # ASR personnalisées : WhisperX les fixe au chargement.
                asr_options={"initial_prompt": prompt},
            )
            with _model_cache_lock:
                _whisperx_model_cache[model_key] = model
            _log(f"Modèle prêt en {time.monotonic() - started:.1f} s — {_gpu_summary()}")
            return model

        model = _with_oom_retry(stage, load_asr, keep_asr=False)

        stage = "Transcription (ASR)"
        _set_stage(stage, 0.15)
        # Rendre au pilote ce que l'allocateur de torch garde en réserve
        # d'un travail précédent (alignement, diarisation) : ctranslate2
        # ne peut pas s'en servir. Les modèles restent en cache ; ils ne
        # sont déchargés qu'en cas de saturation.
        _empty_torch_cache()
        batch_size = _default_batch_size()
        while True:
            _log(f"ASR avec batch {batch_size} — {_gpu_summary()}")
            started = time.monotonic()
            try:
                result = model.transcribe(audio_path, batch_size=batch_size, language=language)
                break
            except Exception as exc:
                if not _is_cuda_oom(exc) or batch_size <= 1:
                    raise
                _log(f"Mémoire GPU saturée avec batch {batch_size} : {exc}")
                _release_gpu_memory(keep_asr=True)
                batch_size = max(1, batch_size // 2)
        _log(
            f"ASR terminée en {time.monotonic() - started:.1f} s : "
            f"{len(result.get('segments') or [])} segments."
        )
        detected_language = result.get("language") or language or ""

        stage = f"Alignement mot à mot ({detected_language or '?'})"
        _set_stage(stage, 0.6)

        def align():
            with _model_cache_lock:
                cached = _align_model_cache.get(detected_language)
            if cached is None:
                started_load = time.monotonic()
                cached = whisperx.load_align_model(
                    language_code=detected_language, device=device,
                )
                with _model_cache_lock:
                    _align_model_cache[detected_language] = cached
                _log(f"Modèle d'alignement prêt en {time.monotonic() - started_load:.1f} s.")
            align_model, metadata = cached
            return whisperx.align(result["segments"], align_model, metadata, audio_path, device)

        started = time.monotonic()
        # Sur saturation : décharger aussi l'ASR (rechargé au travail suivant).
        result = _with_oom_retry(stage, align, keep_asr=False)
        _log(f"Alignement terminé en {time.monotonic() - started:.1f} s — {_gpu_summary()}")
        _empty_torch_cache()

        token = os.environ.get("HF_TOKEN")
        speakers: list[str] = []
        if diarize and not token:
            _log("Diarisation demandée mais HF_TOKEN absent : pas de locuteurs.")
        if diarize and token:
            stage = "Diarisation (locuteurs)"
            _set_stage(stage, 0.75)
            diarizer_key = (device, token)

            def diarize_audio():
                with _model_cache_lock:
                    diarizer = _diarizer_cache.get(diarizer_key)
                if diarizer is None:
                    started_load = time.monotonic()
                    # Depuis whisperx 3.4, DiarizationPipeline vit dans
                    # whisperx.diarize.
                    from whisperx.diarize import DiarizationPipeline

                    diarizer = DiarizationPipeline(
                        model_name=DIARIZATION_MODEL, token=token, device=device,
                    )
                    with _model_cache_lock:
                        _diarizer_cache.clear()
                        _diarizer_cache[diarizer_key] = diarizer
                    _log(f"Modèle de diarisation prêt en {time.monotonic() - started_load:.1f} s.")
                return diarizer(audio_path)

            started = time.monotonic()
            diarized = _with_oom_retry(stage, diarize_audio, keep_asr=False)
            result = whisperx.assign_word_speakers(diarized, result)
            speakers = sorted({str(segment["speaker"]) for segment in result["segments"] if segment.get("speaker")})
            _log(
                f"Diarisation terminée en {time.monotonic() - started:.1f} s : "
                f"{len(speakers)} locuteur(s) — {_gpu_summary()}"
            )
            _empty_torch_cache()

        stage = "Mise en forme du résultat"
        _set_stage(stage, 0.95)
        segments = []
        for segment in result.get("segments") or []:
            words = [
                {
                    "start": round(float(word["start"]), 3),
                    "end": round(float(word["end"]), 3),
                    "text": str(word.get("word") or word.get("text") or "").strip(),
                    "confidence": word.get("score"),
                }
                for word in segment.get("words") or []
                if word.get("start") is not None and word.get("end") is not None
            ]
            segments.append({
                "start": round(float(segment.get("start") or 0), 3),
                "end": round(float(segment.get("end") or 0), 3),
                "text": str(segment.get("text") or ""),
                "confidence": segment.get("score"),
                "speaker": segment.get("speaker"),
                "words": words,
            })
        return {"text": "".join(segment["text"] for segment in segments).strip(),
                "segments": segments, "language": detected_language, "speakers": speakers}

    except Exception as exc:
        _log(f"Échec à l'étape « {stage} » :\n{traceback.format_exc()}")
        raise _StageError(stage, exc, _gpu_summary()) from exc


def transcribe(
    audio_b64: str, model_size: str, language: str | None, initial_prompt: str | None = None,
    diarize: bool = False,
) -> dict:
    if not audio_b64:
        return {"error": "audio_base64 manquant dans la requête."}

    try:
        audio_bytes = base64.b64decode(audio_b64)
    except Exception as e:
        return {"error": f"audio_base64 invalide : {e}"}

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp.write(audio_bytes)
            tmp_path = tmp.name

        # L'image de production contient WhisperX. Le fallback conserve le
        # contrat pour un ancien pod pendant la phase de déploiement et rend
        # les tests sans GPU autonomes.
        try:
            return _transcribe_with_whisperx(tmp_path, model_size, language, initial_prompt, diarize)
        except ModuleNotFoundError as exc:
            if exc.name != "whisperx":
                raise

        model = get_model(model_size)
        # vad_filter=False pour la même raison que sur handler.py et le
        # moteur local : le filtre de détection de voix a déjà classé un
        # fichier entier comme « silence » sur ce projet, sans la moindre
        # erreur. Mieux vaut traiter un peu de silence que perdre du contenu.
        segments_iter, info = model.transcribe(
            tmp_path,
            language=None if language == "auto" else language,
            vad_filter=False,
            beam_size=5,
            initial_prompt=initial_prompt or None,
        )

        segments = []
        text_parts = []
        for seg in segments_iter:
            segments.append({
                "start": seg.start,
                "end": seg.end,
                "text": seg.text,
                "confidence": _confidence_from_logprob(
                    getattr(seg, "avg_logprob", None)
                ),
            })
            text_parts.append(seg.text)

        return {
            "text": "".join(text_parts).strip(),
            "segments": segments,
            "language": getattr(info, "language", language),
        }
    except _StageError as e:
        return {"error": str(e)}
    except Exception as e:
        _log(f"Échec de la transcription :\n{traceback.format_exc()}")
        return {"error": str(e)}
    finally:
        _empty_torch_cache()
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


class _RequeteInvalide(ValueError):
    """Corps de requête illisible (multipart ou JSON) : réponse 400."""


def _parse_transcription_request(content_type: str, raw: bytes) -> tuple:
    """Extrait ``(audio_b64, model, language, initial_prompt, diarize)`` du
    corps d'une requête, en multipart (fichier entier) ou en JSON (base64).

    Partagé par ``/transcribe`` (synchrone) et ``/jobs`` (asynchrone) : les
    deux acceptent exactement les mêmes corps, seule la façon de rendre le
    résultat diffère.
    """
    if content_type.startswith("multipart/form-data"):
        try:
            message = BytesParser(policy=policy.default).parsebytes(
                f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode()
                + raw
            )
            fields = {
                part.get_param("name", header="content-disposition"): part
                for part in message.iter_parts()
            }
            audio = fields["audio"].get_payload(decode=True) or b""

            def texte(name: str, default):
                # ``get_content()`` lit un champ sans charset en ASCII et
                # remplace silencieusement les accents par U+FFFD : on décode
                # nous-mêmes, en UTF-8 strict (une erreur donne un 400).
                part = fields.get(name)
                if part is None:
                    return default
                return (part.get_payload(decode=True) or b"").decode("utf-8")

            return (
                base64.b64encode(audio).decode("ascii"),
                texte("model", "large-v3"),
                texte("language", "auto"),
                texte("initial_prompt", None) or None,
                texte("diarize", "false").strip().lower() == "true",
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise _RequeteInvalide(f"multipart invalide : {exc}") from exc
    try:
        texte_json = (
            (raw or b"{}").decode("utf-8")
            if isinstance(raw, (bytes, bytearray))
            else (raw or "{}")
        )
        job_input = json.loads(texte_json)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _RequeteInvalide(f"JSON invalide : {exc}") from exc
    if not isinstance(job_input, dict):
        raise _RequeteInvalide("JSON invalide : un objet est attendu.")
    return (
        job_input.get("audio_base64"),
        job_input.get("model", "large-v3"),
        job_input.get("language") or None,
        job_input.get("initial_prompt") or None,
        bool(job_input.get("diarize")),
    )


# --------------------------------------------------------- travaux asynchrones
#
# Un gros fichier (plusieurs heures d'audio) se transcrit en bien plus que
# les ~100 s au bout desquelles le proxy HTTP de RunPod abandonne une
# réponse qui n'arrive pas — et bien plus que le délai de lecture que peut
# raisonnablement tenir l'application. Un POST synchrone sur /transcribe ne
# peut donc réussir que sur des fichiers courts. Pour les autres, /jobs
# accepte le fichier, répond aussitôt avec un identifiant, et calcule dans un
# thread ; l'application sonde ensuite /jobs/{id} par de petites requêtes
# rapides, chacune bien en deçà du délai du proxy.
#
# Un seul travail à la fois sur le GPU (verrou) : l'application n'en envoie
# de toute façon qu'un seul (voir app/pipeline.py). Les travaux terminés
# restent en mémoire le temps d'être relevés, puis les plus anciens sont
# oubliés au-delà de JOBS_MAX_KEPT — il n'y a pas de disque à remplir.

JOBS_MAX_KEPT = 20
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
_gpu_lock = threading.Lock()


def _run_job(job_id: str, args: tuple) -> None:
    _current.job_id = job_id
    try:
        _run_job_locked(job_id, args)
    finally:
        _current.job_id = None


def _run_job_locked(job_id: str, args: tuple) -> None:
    _log("En attente du GPU (un travail à la fois)…")
    with _gpu_lock:
        with _jobs_lock:
            _jobs[job_id]["status"] = "running"
            _jobs[job_id]["started_at"] = time.time()
        audio_mb = len(args[0] or "") * 3 / 4 / 1e6
        _log(f"Travail démarré : modèle {args[1]}, langue {args[2] or 'auto'}, "
             f"diarisation {'oui' if args[4] else 'non'}, audio {audio_mb:.1f} Mo.")
        try:
            result = transcribe(*args)
        except Exception as exc:  # transcribe() attrape déjà tout ; ceinture et bretelles
            _log(f"Échec inattendu :\n{traceback.format_exc()}")
            result = {"error": str(exc)}
        with _jobs_lock:
            job = _jobs[job_id]
            job["finished_at"] = time.time()
            if "error" in result:
                job["status"] = "error"
                job["error"] = result["error"]
            else:
                job["status"] = "done"
                job["result"] = result
            statut = job["status"]
    _log(f"Travail {job_id} terminé ({statut}).")


def submit_job(args: tuple) -> str:
    """Enregistre un travail et lance son calcul dans un thread."""
    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        _jobs[job_id] = {"status": "queued", "created_at": time.time()}
        # Oublie les travaux terminés les plus anciens au-delà du plafond.
        finis = [
            (job["finished_at"], key)
            for key, job in _jobs.items()
            if job["status"] in ("done", "error") and key != job_id
        ]
        for _, key in sorted(finis)[: max(0, len(_jobs) - JOBS_MAX_KEPT)]:
            _jobs.pop(key, None)
    thread = threading.Thread(target=_run_job, args=(job_id, args), daemon=True)
    thread.start()
    print(f"[pod_server] Travail {job_id} accepté.")
    return job_id


def job_status(job_id: str, since: int = 0) -> dict | None:
    """État public d'un travail : ``status`` (queued/running/done/error),
    ``stage``/``progress`` en cours, les lignes de journal à partir de
    l'index absolu ``since`` (``log_total`` donne l'index suivant),
    ``result`` une fois terminé, ``error`` en cas d'échec."""
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return None
        logs = job.get("logs") or []
        total = job.get("log_total", len(logs))
        first_kept = total - len(logs)
        payload = {
            "job_id": job_id,
            "status": job["status"],
            "stage": job.get("stage"),
            "progress": job.get("progress"),
            "logs": list(logs[max(0, since - first_kept):]),
            "log_total": total,
        }
        if job["status"] == "done":
            payload["result"] = job["result"]
        elif job["status"] == "error":
            payload["error"] = job["error"]
        return payload


class Handler(BaseHTTPRequestHandler):
    server_version = "TranscriptionPod/1.1"

    def log_message(self, format, *args):  # noqa: A002 - signature imposée
        print(f"[pod_server] {self.address_string()} - {format % args}")

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self) -> bool:
        expected = os.environ.get("MODAL_AUTH_TOKEN", "").strip()
        if not expected:
            return True
        header = self.headers.get("Authorization", "")
        if hmac.compare_digest(header, f"Bearer {expected}"):
            return True
        self._send_json(401, {"error": "jeton d'authentification invalide ou manquant."})
        return False

    def _apply_hf_token_header(self) -> None:
        hf_token = (self.headers.get("X-HF-Token") or "").strip()
        if hf_token and not os.environ.get("HF_TOKEN"):
            os.environ["HF_TOKEN"] = hf_token

    def do_GET(self):
        if not self._check_auth():
            return
        if self.path == "/health":
            self._send_json(200, {"status": "ok"})
            return
        if self.path.startswith("/jobs/"):
            job_id, _, query = self.path[len("/jobs/"):].partition("?")
            job_id = job_id.strip("/")
            since = 0
            for pair in query.split("&"):
                key, _, value = pair.partition("=")
                if key == "since" and value.isdigit():
                    since = int(value)
            payload = job_status(job_id, since) if job_id else None
            if payload is None:
                self._send_json(404, {"error": f"travail inconnu : {job_id}"})
                return
            self._send_json(200, payload)
            return
        self._send_json(404, {"error": "introuvable"})

    def _read_request(self) -> tuple:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        return _parse_transcription_request(self.headers.get("Content-Type", ""), raw)

    def do_POST(self):
        if not self._check_auth():
            return
        self._apply_hf_token_header()
        if self.path == "/transcribe":
            try:
                args = self._read_request()
            except _RequeteInvalide as exc:
                self._send_json(400, {"error": str(exc)})
                return
            with _gpu_lock:
                result = transcribe(*args)
            self._send_json(400 if "error" in result else 200, result)
            return
        if self.path == "/jobs":
            try:
                args = self._read_request()
            except _RequeteInvalide as exc:
                self._send_json(400, {"error": str(exc)})
                return
            if not args[0]:
                self._send_json(400, {"error": "audio manquant dans la requête."})
                return
            job_id = submit_job(args)
            self._send_json(202, {"job_id": job_id, "status": "queued"})
            return
        self._send_json(404, {"error": "introuvable"})


def main() -> None:
    port = int(os.environ.get("PORT", "8000"))
    print(f"[pod_server] HF_TOKEN présent : {'oui' if os.environ.get('HF_TOKEN') else 'non'}.")
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"[pod_server] En écoute sur le port {port}…")
    server.serve_forever()


if __name__ == "__main__":
    main()
