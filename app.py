"""Streamlit Cloud/local entry point for the RouteSphere logistics demo."""
import os

# RouteSphere is the only domain in this repository; run the API in-process so
# Streamlit can launch the complete demo without a separately hosted backend.
os.environ.setdefault("APP_DOMAIN", "logistics")
os.environ.setdefault("APP_UI_INPROC", "1")

from ui.app import *  # noqa: E402,F401,F403
