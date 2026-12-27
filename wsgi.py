"""WSGI entry point for hosting (Render, etc.). The host runs: wsgi:app"""
from run_portal import create_app
app = create_app()
