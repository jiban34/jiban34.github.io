"""Entry point serverless Vercel: expose Flask app dari app.py."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import app  # noqa: F401  (dipakai runtime Vercel)
