"""
Docker HEALTHCHECK: exit 0 if GET /api/health/ answers 200, else 1.

Runs inside the container, so it talks to gunicorn on 127.0.0.1. Django only
accepts Host headers listed in ALLOWED_HOSTS, so it sends the first one.
"""
import os
import sys
import urllib.request

hosts = [h.strip() for h in os.getenv("ALLOWED_HOSTS", "").split(",") if h.strip()]
host = next((h.lstrip(".") for h in hosts if h != "*"), "localhost")
port = os.getenv("PORT", "8000")

request = urllib.request.Request(f"http://127.0.0.1:{port}/api/health/", headers={"Host": host})
try:
    with urllib.request.urlopen(request, timeout=5) as response:
        sys.exit(0 if response.status == 200 else 1)
except Exception as error:
    print(f"health check failed: {error}", file=sys.stderr)
    sys.exit(1)
