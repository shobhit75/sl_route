"""Vercel serverless entrypoint for the shared FastAPI API."""

from engine.api import app_factory

app = app_factory()
