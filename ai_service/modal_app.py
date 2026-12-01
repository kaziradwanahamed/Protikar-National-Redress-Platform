"""
Modal deployment for the Protikar AI Cognitive Triage Service.

Serves the standalone FastAPI app in ``ai_service/main.py`` on Modal, bundling the
service code and the trained JanataVoice ``.joblib`` models so the classifier runs
in ML mode (it falls back to the AGENCY_TAXONOMY keyword engine if an artifact is
missing).

Deploy from the repository root:

    pip install modal
    modal deploy ai_service/modal_app.py

Modal prints the public base URL; point the Django app at it with
``AI_SERVICE_URL=https://<...>.modal.run`` and ``USE_REMOTE_AI_SERVICE=True``.
"""

from __future__ import annotations

from pathlib import Path

import modal

# This file lives in ai_service/, so its parent is the ai_service package dir.
LOCAL_AI_DIR = Path(__file__).parent
REQUIREMENTS = LOCAL_AI_DIR / "requirements.txt"

app = modal.App("protikar-ai-service")

# Build the container image, then mount ai_service/ (which includes ai_service/models/).
image = (
    modal.Image.debian_slim(python_version="3.11")
    # ASR/VLM run in mock mode here; only the sklearn classifier needs real models.
    .env({"ASR_BACKEND": "mock", "VISION_BACKEND": "mock"})
    .pip_install_from_requirements(str(REQUIREMENTS))
    # Mount the service code + the JanataVoice models (ai_service/models/*.joblib)
    # at /root/ai_service so `import ai_service.main` resolves at runtime.
    .add_local_dir(
        str(LOCAL_AI_DIR),
        remote_path="/root/ai_service",
        ignore=["**/__pycache__", "**/*.pyc", "Dockerfile", "modal_app.py"],
    )
)


@app.function(
    image=image,
    # Keep a warm container for 5 minutes after the last request, then scale to zero.
    scaledown_window=300,
    # The fast pipeline (~197 MB) needs headroom once unpickled into RAM.
    memory=2048,
    timeout=600,
)
@modal.concurrent(max_inputs=100)
@modal.asgi_app()
def fastapi_app():
    # Imported inside the container, where deps are installed and ai_service is mounted.
    from ai_service.main import app as web_app

    return web_app
