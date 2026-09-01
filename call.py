"""
call.py — place an outbound Vobiz call into the Gemini agent
============================================================

    python call.py                       # dial TO_NUMBER from .env
    python call.py --to +9198XXXXXXXX
    python call.py --url https://x.ngrok.app   # override the server base URL

The answer URL is discovered from the running server (/health), so start
`python app.py` first.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).parent
load_dotenv(BASE_DIR / ".env")

API_BASE = "https://api.vobiz.ai/api/v1"
AUTH_ID = os.getenv("VOBIZ_AUTH_ID", "")
AUTH_TOKEN = os.getenv("VOBIZ_AUTH_TOKEN", "")
FROM_NUMBER = os.getenv("FROM_NUMBER", "")
TO_NUMBER = os.getenv("TO_NUMBER", "")
HTTP_PORT = os.getenv("HTTP_PORT", "8000")

HEADERS = {
    "Content-Type": "application/json",
    "X-Auth-ID": AUTH_ID,
    "X-Auth-Token": AUTH_TOKEN,
}


def server_base() -> str:
    """The live server is authoritative; fall back to what it wrote at startup."""
    try:
        health = requests.get(f"http://127.0.0.1:{HTTP_PORT}/health", timeout=3)
        public = health.json().get("public_url", "")
        if public:
            return public.rstrip("/")
    except Exception:
        pass

    runtime = BASE_DIR / ".runtime.json"
    if runtime.exists():
        try:
            public = json.loads(runtime.read_text()).get("public_url", "")
            if public:
                return public.rstrip("/")
        except json.JSONDecodeError:
            pass

    public = os.getenv("PUBLIC_URL", "").rstrip("/")
    if public:
        return public
    sys.exit("Could not find the server. Start `python app.py`, or pass --url.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--to", default=TO_NUMBER, help="destination number")
    parser.add_argument("--from", dest="from_", default=FROM_NUMBER, help="your DID")
    parser.add_argument("--url", default="", help="server base URL override")
    args = parser.parse_args()

    if not AUTH_ID or not AUTH_TOKEN:
        sys.exit("Set VOBIZ_AUTH_ID and VOBIZ_AUTH_TOKEN in .env")
    if not args.to:
        sys.exit("Set TO_NUMBER in .env or pass --to")

    base = (args.url or server_base()).rstrip("/")
    payload = {
        "from": args.from_,
        "to": args.to,
        "answer_url": f"{base}/answer",
        "answer_method": "POST",
        "hangup_url": f"{base}/hangup",
        "hangup_method": "POST",
    }
    print(json.dumps(payload, indent=2))

    response = requests.post(
        f"{API_BASE}/Account/{AUTH_ID}/Call/", json=payload, headers=HEADERS, timeout=30
    )
    print(f"\nHTTP {response.status_code}")
    try:
        print(json.dumps(response.json(), indent=2))
    except ValueError:
        print(response.text[:500])
    if response.status_code >= 400:
        # 401 = credentials, 402 = balance, "from number not owned" = wrong DID.
        sys.exit(1)
    print("\nAnswer the phone and talk. Transcript: curl -s localhost:"
          f"{HTTP_PORT}/calls | python -m json.tool")


if __name__ == "__main__":
    main()
