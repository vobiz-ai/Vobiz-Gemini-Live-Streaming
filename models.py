"""
models.py — which models this API key can use for the Live API
==============================================================

Live model names change often, and picking one the key cannot use fails at
connect time with a bare WebSocket close 1008. Run this first.

    python models.py
"""

import os
from pathlib import Path

from dotenv import load_dotenv
from google import genai

load_dotenv(Path(__file__).parent / ".env")

key = os.getenv("GEMINI_API_KEY", "")
if not key:
    raise SystemExit("GEMINI_API_KEY is not set in .env")

client = genai.Client(api_key=key, http_options={"api_version": "v1beta"})
current = os.getenv("GEMINI_MODEL", "")

print("Models supporting bidiGenerateContent (the Live API):\n")
found = 0
for model in client.models.list():
    actions = [str(a) for a in (getattr(model, "supported_actions", None) or [])]
    if any("bidi" in a.lower() for a in actions):
        found += 1
        name = model.name.removeprefix("models/")
        mark = "  <- GEMINI_MODEL" if name == current else ""
        print(f"  {name}{mark}")
print(f"\n{found} found. Put one in GEMINI_MODEL, without the models/ prefix.")
