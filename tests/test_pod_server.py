"""Tests du serveur HTTP du pod de secours (``pod_server.py``), sans GPU.

Même contrat que ``handler.py`` (voir ``tests/test_handler.py``) mais exposé
en HTTP continu plutôt qu'en job serverless — ce fichier vérifie surtout que
le contrat est bien respecté par-dessus HTTP : ``/health`` pour le
health-check attendu par ``PodFallbackSession._wait_ready``, ``/transcribe``
pour le calcul, avec le même comportement « pas de filtre de voix » que les
deux autres moteurs.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import sys
import threading
import types
from pathlib import Path

import httpx
import pytest

RACINE = Path(__file__).resolve().parent.parent
POD_SERVER = RACINE / "pod_server.py"


class _FauxSegment:
    def __init__(self, start, end, text, avg_logprob=None):
        self.start, self.end, self.text = start, end, text
        self.avg_logprob = avg_logprob


class _FauxInfo:
    language = "fr"


@pytest.fixture
def worker(monkeypatch):
    """Importe pod_server.py avec faster-whisper simulé."""
    appels = {"modele": [], "transcribe": None}

    class FauxWhisperModel:
        def __init__(self, taille, **kwargs):
            appels["modele"].append({"taille": taille, **kwargs})

        def transcribe(self, chemin, **kwargs):
            appels["transcribe"] = {"chemin": chemin, **kwargs}
            return (
                iter(
                    [
                        _FauxSegment(0.0, 2.0, " Bonjour à tous."),
                        _FauxSegment(2.0, 4.5, " On commence le cours."),
                    ]
                ),
                _FauxInfo(),
            )

    faux_torch = types.ModuleType("torch")
    monkeypatch.setitem(sys.modules, "torch", faux_torch)

    faux_fw = types.ModuleType("faster_whisper")
    faux_fw.WhisperModel = FauxWhisperModel
    monkeypatch.setitem(sys.modules, "faster_whisper", faux_fw)
    monkeypatch.delitem(sys.modules, "pod_server", raising=False)

    spec = importlib.util.spec_from_file_location("pod_server", POD_SERVER)
    module = importlib.util.module_from_spec(spec)
    sys.modules["pod_server"] = module
    spec.loader.exec_module(module)

    module._appels = appels
    module._model_cache.clear()
    yield module
    sys.modules.pop("pod_server", None)


# ------------------------------------------------------ préchargement cuDNN


@pytest.fixture
def faux_cudnn(monkeypatch, tmp_path):
    """Simule le paquet ``nvidia.cudnn`` du wheel pip, avec ses .so factices."""
    lib = tmp_path / "nvidia" / "cudnn" / "lib"
    lib.mkdir(parents=True)
    for name in ("libcudnn_graph.so.9", "libcudnn_ops.so.9", "libcudnn_cnn.so.9"):
        (lib / name).write_bytes(b"pas un vrai .so")
    paquet = types.ModuleType("nvidia")
    sous = types.ModuleType("nvidia.cudnn")
    sous.__file__ = str(lib.parent / "__init__.py")
    paquet.cudnn = sous
    monkeypatch.setitem(sys.modules, "nvidia", paquet)
    monkeypatch.setitem(sys.modules, "nvidia.cudnn", sous)
    return lib


def test_les_sous_bibliotheques_cudnn_sont_prechargees_en_global(worker, monkeypatch, faux_cudnn):
    """Le crash « Unable to load any of {libcudnn_cnn.so.9.1.0, ...} » vient
    d'un dlopen par nom que le chargeur ne sait pas résoudre : une fois la
    bibliothèque chargée par chemin complet en RTLD_GLOBAL, le dlopen sur le
    SONAME la retrouve. Ordre : graph, puis ops, puis cnn (dépendances)."""
    charges = []

    def faux_cdll(path, mode=None):
        charges.append((path, mode))

    monkeypatch.setattr(worker.ctypes, "CDLL", faux_cdll)
    monkeypatch.setattr(worker, "_cudnn_preloaded", False)

    worker._preload_cudnn()

    assert [Path(p).name for p, _ in charges] == [
        "libcudnn_graph.so.9", "libcudnn_ops.so.9", "libcudnn_cnn.so.9",
    ], "seules les bibliothèques présentes, dans l'ordre des dépendances"
    assert all(Path(p).parent == faux_cudnn for p, _ in charges)
    assert all(mode == worker.ctypes.RTLD_GLOBAL for _, mode in charges)


def test_le_prechargement_cudnn_gere_un_paquet_espace_de_noms(worker, monkeypatch, faux_cudnn):
    """Depuis cuDNN 9.10 (torch 2.8), ``nvidia.cudnn`` n'a plus de
    ``__init__.py`` : ``__file__`` vaut None et seul ``__path__`` est fiable."""
    sous = sys.modules["nvidia.cudnn"]
    sous.__file__ = None
    sous.__path__ = [str(faux_cudnn.parent)]
    charges = []
    monkeypatch.setattr(worker.ctypes, "CDLL", lambda path, mode=None: charges.append(path))
    monkeypatch.setattr(worker, "_cudnn_preloaded", False)

    worker._preload_cudnn()

    assert [Path(p).name for p in charges] == [
        "libcudnn_graph.so.9", "libcudnn_ops.so.9", "libcudnn_cnn.so.9",
    ]


def test_le_prechargement_cudnn_ne_se_fait_qu_une_fois(worker, monkeypatch, faux_cudnn):
    charges = []
    monkeypatch.setattr(worker.ctypes, "CDLL", lambda path, mode=None: charges.append(path))
    monkeypatch.setattr(worker, "_cudnn_preloaded", False)

    worker._preload_cudnn()
    worker._preload_cudnn()

    assert len(charges) == 3


def test_le_prechargement_cudnn_tolere_une_bibliotheque_illisible(worker, monkeypatch, faux_cudnn, capsys):
    """Un .so illisible ne doit pas empêcher le serveur de tenter la
    transcription : on signale et on continue (LD_LIBRARY_PATH du Dockerfile
    reste comme filet)."""
    def faux_cdll(path, mode=None):
        if path.endswith("libcudnn_ops.so.9"):
            raise OSError("format ELF invalide")

    monkeypatch.setattr(worker.ctypes, "CDLL", faux_cdll)
    monkeypatch.setattr(worker, "_cudnn_preloaded", False)

    worker._preload_cudnn()

    assert "libcudnn_ops.so.9" in capsys.readouterr().out


def test_le_prechargement_cudnn_est_sans_effet_sans_le_wheel(worker, monkeypatch):
    monkeypatch.setitem(sys.modules, "nvidia", None)
    monkeypatch.setitem(sys.modules, "nvidia.cudnn", None)
    monkeypatch.setattr(worker, "_cudnn_preloaded", False)
    worker._preload_cudnn()  # ne lève pas


def test_le_chemin_faster_whisper_precharge_cudnn_avant_le_modele(worker, monkeypatch):
    ordre = []
    monkeypatch.setattr(worker, "_preload_cudnn", lambda: ordre.append("cudnn"))
    original = sys.modules["faster_whisper"].WhisperModel.__init__

    def init(self, taille, **kwargs):
        ordre.append("modele")
        original(self, taille, **kwargs)

    monkeypatch.setattr(sys.modules["faster_whisper"].WhisperModel, "__init__", init)
    worker.transcribe(base64.b64encode(b"RIFF____WAVE").decode(), "small", "fr")
    assert ordre == ["cudnn", "modele"]


# ------------------------------------------------------------ contrat d'API


def test_transcription_rend_le_contrat_attendu(worker):
    sortie = worker.transcribe(
        base64.b64encode(b"RIFF____WAVE").decode(), "large-v3", "fr"
    )
    assert sortie["text"] == "Bonjour à tous. On commence le cours."
    assert sortie["language"] == "fr"
    assert sortie["segments"][0] == {
        "start": 0.0, "end": 2.0, "text": " Bonjour à tous.", "confidence": None,
    }
    assert "error" not in sortie


def test_la_confiance_est_deduite_de_avg_logprob(worker, monkeypatch):
    def transcribe(self, chemin, **kwargs):
        return (
            iter([_FauxSegment(0.0, 2.0, "Bonjour.", avg_logprob=-0.2)]),
            _FauxInfo(),
        )

    monkeypatch.setattr(
        sys.modules["faster_whisper"].WhisperModel, "transcribe", transcribe
    )
    sortie = worker.transcribe(
        base64.b64encode(b"RIFF____WAVE").decode(), "large-v3", "fr"
    )
    confiance = sortie["segments"][0]["confidence"]
    assert confiance is not None and 0.0 <= confiance <= 1.0


def test_le_filtre_de_voix_reste_desactive(worker):
    """Même bug que sur handler.py et le moteur local : vad_filter=True a
    déjà fait disparaître un fichier entier sans la moindre erreur."""
    worker.transcribe(base64.b64encode(b"RIFF____WAVE").decode(), "large-v3", "fr")
    assert worker._appels["transcribe"]["vad_filter"] is False


def test_le_worker_tourne_sur_gpu_en_float16(worker):
    worker.transcribe(base64.b64encode(b"RIFF____WAVE").decode(), "medium", "fr")
    charge = worker._appels["modele"][-1]
    assert charge["taille"] == "medium"
    assert charge["device"] == "cuda"
    assert charge["compute_type"] == "float16"


def test_un_modele_inconnu_retombe_sur_large_v3(worker):
    worker.transcribe(base64.b64encode(b"RIFF____WAVE").decode(), "gigantesque", "fr")
    assert worker._appels["modele"][-1]["taille"] == "large-v3"


def test_le_modele_charge_depuis_le_volume_reseau_si_monte(worker, monkeypatch, tmp_path):
    """Sans volume attaché, aucun cache spécifique n'est imposé (repli sur
    le cache Hugging Face par défaut de l'image)."""
    monkeypatch.setattr(worker, "VOLUME_ROOT", str(tmp_path / "absent"))
    worker.transcribe(base64.b64encode(b"RIFF____WAVE").decode(), "small", "fr")
    assert worker._appels["modele"][-1]["download_root"] is None


def test_le_modele_utilise_le_cache_du_volume_reseau_quand_il_est_monte(
    worker, monkeypatch, tmp_path
):
    volume = tmp_path / "runpod-volume"
    volume.mkdir()
    monkeypatch.setattr(worker, "VOLUME_ROOT", str(volume))
    worker.transcribe(base64.b64encode(b"RIFF____WAVE").decode(), "small", "fr")
    charge = worker._appels["modele"][-1]
    assert charge["download_root"] == str(volume / "huggingface-cache" / "hub")


def test_tous_les_caches_de_modeles_utilisent_le_volume_reseau(
    worker, monkeypatch, tmp_path
):
    volume = tmp_path / "runpod-volume"
    volume.mkdir()
    monkeypatch.setattr(worker, "VOLUME_ROOT", str(volume))
    for variable in ("HF_HOME", "HUGGINGFACE_HUB_CACHE", "TORCH_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(variable, raising=False)

    worker._configure_model_cache_environment()

    assert worker.os.environ["HF_HOME"] == str(volume / "huggingface-cache")
    assert worker.os.environ["HUGGINGFACE_HUB_CACHE"] == str(
        volume / "huggingface-cache" / "hub"
    )
    assert worker.os.environ["TORCH_HOME"] == str(volume / "torch-cache")
    assert worker.os.environ["XDG_CACHE_HOME"] == str(volume / "cache")


def test_le_modele_est_garde_en_cache_entre_deux_appels(worker):
    worker.transcribe(base64.b64encode(b"RIFF____WAVE").decode(), "small", "fr")
    worker.transcribe(base64.b64encode(b"RIFF____WAVE").decode(), "small", "fr")
    tailles = [charge["taille"] for charge in worker._appels["modele"]]
    assert tailles == ["small"], "le modèle a été rechargé inutilement"


def test_audio_manquant(worker):
    sortie = worker.transcribe(None, "large-v3", "fr")
    assert "error" in sortie
    assert "audio_base64" in sortie["error"]


def test_audio_base64_invalide(worker):
    sortie = worker.transcribe("pas du base64 !!", "large-v3", "fr")
    assert "error" in sortie


def test_une_erreur_de_transcription_est_renvoyee_proprement(worker, monkeypatch):
    def explose(self, chemin, **kwargs):
        raise RuntimeError("plus de mémoire GPU")

    monkeypatch.setattr(
        sys.modules["faster_whisper"].WhisperModel, "transcribe", explose
    )
    sortie = worker.transcribe(
        base64.b64encode(b"RIFF____WAVE").decode(), "large-v3", "fr"
    )
    assert sortie["error"] == "plus de mémoire GPU"


def test_whisperx_recoit_le_prompt_dans_les_options_du_modele(monkeypatch):
    """WhisperX 3.3.1 ne prend pas ``initial_prompt`` dans ``transcribe``."""
    appels = {}

    class PipelineWhisperX:
        def transcribe(self, audio, *, batch_size, language):
            appels["transcribe"] = {
                "audio": audio, "batch_size": batch_size, "language": language,
            }
            return {"language": "fr", "segments": [{"start": 0.0, "end": 1.0, "text": "Bonjour."}]}

    faux_whisperx = types.ModuleType("whisperx")

    def load_model(*args, **kwargs):
        appels["load_model"] = {"args": args, "kwargs": kwargs}
        return PipelineWhisperX()

    faux_whisperx.load_model = load_model
    faux_whisperx.load_align_model = lambda **kwargs: (object(), {})
    faux_whisperx.align = lambda segments, *args, **kwargs: {"segments": segments}
    monkeypatch.setitem(sys.modules, "whisperx", faux_whisperx)

    spec = importlib.util.spec_from_file_location("pod_server_prompt", POD_SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    output = module._transcribe_with_whisperx("cours.wav", "large-v3", "fr", "MJPM, APL", False)

    assert output["text"] == "Bonjour."
    assert appels["load_model"]["kwargs"]["asr_options"] == {"initial_prompt": "MJPM, APL"}
    assert appels["transcribe"] == {"audio": "cours.wav", "batch_size": 16, "language": "fr"}


def test_whisperx_reutilise_les_modeles_entre_deux_transcriptions(monkeypatch):
    appels = {"asr": 0, "alignement": 0, "diarisation": 0}

    class PipelineWhisperX:
        def transcribe(self, audio, *, batch_size, language):
            return {
                "language": "fr",
                "segments": [{"start": 0.0, "end": 1.0, "text": "Bonjour."}],
            }

    faux_whisperx = types.ModuleType("whisperx")

    def load_model(*args, **kwargs):
        appels["asr"] += 1
        return PipelineWhisperX()

    def load_align_model(**kwargs):
        appels["alignement"] += 1
        return object(), {"language": "fr"}

    class DiarizationPipeline:
        # Signature de whisperx 3.8 / pyannote 4 : `token`, plus `use_auth_token`.
        def __init__(self, model_name=None, token=None, device="cpu", cache_dir=None):
            assert token and model_name == "pyannote/speaker-diarization-community-1"
            appels["diarisation"] += 1

        def __call__(self, audio):
            return object()

    faux_whisperx.load_model = load_model
    faux_whisperx.load_align_model = load_align_model
    faux_whisperx.align = lambda segments, *args, **kwargs: {"segments": segments}
    faux_whisperx.assign_word_speakers = lambda diarized, result: result
    faux_diarize = types.ModuleType("whisperx.diarize")
    faux_diarize.DiarizationPipeline = DiarizationPipeline
    faux_whisperx.diarize = faux_diarize
    monkeypatch.setitem(sys.modules, "whisperx", faux_whisperx)
    monkeypatch.setitem(sys.modules, "whisperx.diarize", faux_diarize)
    monkeypatch.setenv("HF_TOKEN", "<REDACTED>")

    spec = importlib.util.spec_from_file_location("pod_server_cache", POD_SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    for _ in range(2):
        output = module._transcribe_with_whisperx(
            "cours.wav", "large-v3", "fr", "MJPM, APL", True
        )
        assert output["text"] == "Bonjour."

    assert appels == {"asr": 1, "alignement": 1, "diarisation": 1}

    module._transcribe_with_whisperx(
        "cours.wav", "large-v3", "fr", "nouveau lexique", True
    )
    assert appels == {"asr": 2, "alignement": 1, "diarisation": 1}


# ------------------------------------------------------------- routes HTTP


@pytest.fixture
def serveur(worker):
    httpd = worker.ThreadingHTTPServer(("127.0.0.1", 0), worker.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        httpd.shutdown()
        thread.join(timeout=5)


def test_health_repond_200(serveur):
    reponse = httpx.get(f"{serveur}/health", timeout=5.0)
    assert reponse.status_code == 200
    assert reponse.json() == {"status": "ok"}


def test_transcribe_via_http_rend_le_meme_contrat(serveur):
    reponse = httpx.post(
        f"{serveur}/transcribe",
        json={
            "audio_base64": base64.b64encode(b"RIFF____WAVE").decode(),
            "model": "large-v3",
            "language": "fr",
        },
        timeout=5.0,
    )
    assert reponse.status_code == 200
    corps = reponse.json()
    assert corps["text"] == "Bonjour à tous. On commence le cours."


def test_transcribe_via_multipart_accepte_un_fichier_entier(serveur):
    reponse = httpx.post(
        f"{serveur}/transcribe",
        data={"model": "large-v3", "language": "auto", "diarize": "true"},
        files={"audio": ("cours.wav", b"RIFF____WAVE", "audio/wav")},
        timeout=5.0,
    )
    assert reponse.status_code == 200
    assert reponse.json()["text"] == "Bonjour à tous. On commence le cours."


def test_route_inconnue_rend_404(serveur):
    assert httpx.get(f"{serveur}/autre-chose", timeout=5.0).status_code == 404


# ------------------------------------------------------ travaux asynchrones
#
# Un gros fichier se transcrit en bien plus que les ~100 s au bout desquelles
# le proxy RunPod abandonne une réponse : /jobs accepte le fichier et répond
# tout de suite, l'application sonde ensuite /jobs/{id}.


def _attendre(serveur, job_id, *, attendu=("done", "error"), essais=200):
    import time

    for _ in range(essais):
        reponse = httpx.get(f"{serveur}/jobs/{job_id}", timeout=5.0)
        assert reponse.status_code == 200
        corps = reponse.json()
        if corps["status"] in attendu:
            return corps
        time.sleep(0.01)
    raise AssertionError(f"le travail {job_id} n'a jamais fini")


def test_jobs_accepte_le_fichier_et_repond_aussitot(serveur, worker):
    """Le dépôt ne doit pas attendre la transcription : il répond 202 avec un
    identifiant avant même que le calcul ait fini."""
    barriere = threading.Event()
    original = worker.transcribe

    def transcribe_lent(*args, **kwargs):
        barriere.wait(5)
        return original(*args, **kwargs)

    worker.transcribe = transcribe_lent
    try:
        reponse = httpx.post(
            f"{serveur}/jobs",
            data={"model": "large-v3", "language": "auto", "diarize": "true"},
            files={"audio": ("cours.wav", b"RIFF____WAVE", "audio/wav")},
            timeout=5.0,
        )
        assert reponse.status_code == 202
        job_id = reponse.json()["job_id"]
        assert reponse.json()["status"] == "queued"

        etat = httpx.get(f"{serveur}/jobs/{job_id}", timeout=5.0).json()
        assert etat["status"] in ("queued", "running")
        assert "result" not in etat
    finally:
        barriere.set()
        worker.transcribe = original

    corps = _attendre(serveur, job_id)
    assert corps["status"] == "done"
    assert corps["result"]["text"] == "Bonjour à tous. On commence le cours."
    assert corps["result"]["segments"][0]["text"] == " Bonjour à tous."


def test_jobs_accepte_aussi_le_json_base64(serveur):
    reponse = httpx.post(
        f"{serveur}/jobs",
        json={"audio_base64": base64.b64encode(b"RIFF____WAVE").decode(), "model": "small", "language": "fr"},
        timeout=5.0,
    )
    assert reponse.status_code == 202
    corps = _attendre(serveur, reponse.json()["job_id"])
    assert corps["status"] == "done"
    assert corps["result"]["language"] == "fr"


def test_jobs_rend_l_erreur_de_transcription(serveur, monkeypatch):
    def explose(self, chemin, **kwargs):
        raise RuntimeError("plus de mémoire GPU")

    monkeypatch.setattr(sys.modules["faster_whisper"].WhisperModel, "transcribe", explose)
    reponse = httpx.post(
        f"{serveur}/jobs",
        files={"audio": ("cours.wav", b"RIFF____WAVE", "audio/wav")},
        timeout=5.0,
    )
    assert reponse.status_code == 202
    corps = _attendre(serveur, reponse.json()["job_id"])
    assert corps["status"] == "error"
    assert corps["error"] == "plus de mémoire GPU"
    assert "result" not in corps


def test_jobs_refuse_une_requete_sans_audio(serveur):
    reponse = httpx.post(f"{serveur}/jobs", json={"model": "small"}, timeout=5.0)
    assert reponse.status_code == 400
    assert "audio" in reponse.json()["error"]

    reponse = httpx.post(f"{serveur}/jobs", content=b"pas du json", headers={"Content-Type": "application/json"}, timeout=5.0)
    assert reponse.status_code == 400


def test_jobs_inconnu_rend_404_json(serveur):
    """Un 404 *JSON* : c'est ainsi que l'application distingue un travail
    oublié (conteneur redémarré) d'un 404 HTML du proxy RunPod."""
    reponse = httpx.get(f"{serveur}/jobs/inexistant", timeout=5.0)
    assert reponse.status_code == 404
    assert "inexistant" in reponse.json()["error"]


def test_les_travaux_termines_les_plus_anciens_sont_oublies(worker, monkeypatch):
    monkeypatch.setattr(worker, "JOBS_MAX_KEPT", 2)
    worker._jobs.clear()
    args = (base64.b64encode(b"RIFF____WAVE").decode(), "small", "fr", None, False)
    identifiants = []
    for _ in range(4):
        job_id = worker.submit_job(args)
        identifiants.append(job_id)
        for _ in range(500):
            if worker.job_status(job_id)["status"] in ("done", "error"):
                break
            threading.Event().wait(0.01)
    # Plafond à 2 : seuls les deux derniers travaux subsistent.
    assert [worker.job_status(job_id) is not None for job_id in identifiants] == [False, False, True, True]
    worker._jobs.clear()


PHRASE_ACCENTUEE = "Stéphane, très âgé, peut-être à côté ; garçon, cœur."


def _corps_multipart(**kwargs) -> tuple[str, bytes]:
    requete = httpx.Request("POST", "http://pod/jobs", **kwargs)
    return requete.headers["content-type"], requete.read()


def test_multipart_de_l_application_garde_les_accents_de_l_amorce(worker):
    from app.engines.runpod_pod import _multipart_fields

    content_type, corps = _corps_multipart(files=_multipart_fields(
        b"RIFF____WAVE", model="large-v3", language="fr",
        initial_prompt=PHRASE_ACCENTUEE, diarize="true",
    ))
    _, modele, langue, amorce, diarize = worker._parse_transcription_request(content_type, corps)
    assert (modele, langue, amorce, diarize) == ("large-v3", "fr", PHRASE_ACCENTUEE, True)
    assert "�" not in amorce


def test_multipart_sans_charset_est_lu_en_utf8(worker):
    """Un champ de formulaire ordinaire (sans Content-Type) n'est plus lu en
    ASCII : c'est ce qui transformait « Stéphane » en « St��phane »."""
    content_type, corps = _corps_multipart(
        data={"initial_prompt": PHRASE_ACCENTUEE},
        files={"audio": ("cours.wav", b"RIFF____WAVE", "audio/wav")},
    )
    amorce = worker._parse_transcription_request(content_type, corps)[3]
    assert amorce == PHRASE_ACCENTUEE


def test_multipart_non_utf8_est_refuse(worker):
    content_type, corps = _corps_multipart(
        data={"initial_prompt": "x"},
        files={"audio": ("cours.wav", b"RIFF____WAVE", "audio/wav")},
    )
    corps = corps.replace(b"\r\n\r\nx\r\n", b"\r\n\r\nSt\xe9phane\r\n")
    with pytest.raises(worker._RequeteInvalide):
        worker._parse_transcription_request(content_type, corps)


# ------------------------------------------- saturation mémoire GPU et journal


def _faux_whisperx(monkeypatch, *, asr, diariser=None):
    faux = types.ModuleType("whisperx")
    faux.load_model = lambda *a, **k: types.SimpleNamespace(transcribe=asr)
    faux.load_align_model = lambda **k: (object(), {"language": "fr"})
    faux.align = lambda segments, *a, **k: {"segments": segments}
    faux.assign_word_speakers = lambda diarized, result: result
    faux_diarize = types.ModuleType("whisperx.diarize")

    class DiarizationPipeline:
        def __init__(self, **kwargs):
            pass

        def __call__(self, audio):
            return diariser() if diariser else object()

    faux_diarize.DiarizationPipeline = DiarizationPipeline
    faux.diarize = faux_diarize
    monkeypatch.setitem(sys.modules, "whisperx", faux)
    monkeypatch.setitem(sys.modules, "whisperx.diarize", faux_diarize)
    monkeypatch.setenv("HF_TOKEN", "<REDACTED>")
    spec = importlib.util.spec_from_file_location("pod_server_oom", POD_SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_saturation_memoire_asr_reessaie_avec_un_batch_plus_petit(monkeypatch):
    batchs = []

    def asr(audio, *, batch_size, language):
        batchs.append(batch_size)
        if batch_size > 4:
            raise RuntimeError("CUDA failed with error out of memory")
        return {"language": "fr", "segments": [{"start": 0.0, "end": 1.0, "text": "Ça marche."}]}

    module = _faux_whisperx(monkeypatch, asr=asr)
    output = module._transcribe_with_whisperx("cours.wav", "large-v3", "fr", None, True)
    assert batchs == [16, 8, 4]
    assert output["text"] == "Ça marche."


def test_saturation_persistante_nomme_l_etape_dans_l_erreur(monkeypatch):
    def asr(audio, *, batch_size, language):
        return {"language": "fr", "segments": [{"start": 0.0, "end": 1.0, "text": "Bonjour."}]}

    def diariser():
        raise RuntimeError("CUDA out of memory. Tried to allocate 2.00 GiB")

    module = _faux_whisperx(monkeypatch, asr=asr, diariser=diariser)
    sortie = module.transcribe(base64.b64encode(b"RIFF").decode(), "large-v3", "fr", None, True)
    assert "Diarisation (locuteurs)" in sortie["error"]
    assert "out of memory" in sortie["error"]


def test_le_journal_du_travail_est_relu_par_increments(monkeypatch):
    phrase = "Stéphane répète qu'être là, ça réchauffe le cœur."

    def asr(audio, *, batch_size, language):
        return {"language": "fr", "segments": [{"start": 0.0, "end": 1.0, "text": phrase}]}

    module = _faux_whisperx(monkeypatch, asr=asr)
    job_id = module.submit_job((base64.b64encode(b"RIFF").decode(), "large-v3", "fr", None, True))
    import time

    for _ in range(500):
        etat = module.job_status(job_id)
        if etat["status"] in ("done", "error"):
            break
        time.sleep(0.01)
    assert etat["status"] == "done"
    assert etat["result"]["text"] == phrase
    messages = [ligne["msg"] for ligne in etat["logs"]]
    assert any("Transcription (ASR)" in m for m in messages)
    assert any("Diarisation (locuteurs)" in m for m in messages)
    assert etat["log_total"] == len(messages)
    suite = module.job_status(job_id, since=etat["log_total"] - 2)
    assert [ligne["msg"] for ligne in suite["logs"]] == messages[-2:]
    assert "�" not in json.dumps(etat, ensure_ascii=False)
