"""
Flask reverse proxy for embedding a Databricks App into an external site via mTLS.

Flow:
  Unattended device / TV (mTLS client cert, no interactive login)
    -> nginx (terminates mTLS, forwards device identity headers)
    -> THIS proxy (mints + caches a service-principal OAuth token,
                   injects `Authorization: Bearer` on EVERY request)
    -> Databricks App (https://<app>.<region>.databricksapps.com)

The device never authenticates to Databricks. The service principal does, machine
to machine, and the mTLS client certificate is the device's identity. Every
request to the app is independently authenticated by the injected bearer token
(verified by the spike: the app's front door accepts an SP token on all paths).
"""

import json
import os
import re
import threading
import time
import urllib.parse

import requests
from dotenv import load_dotenv
from flask import Flask, Response, request, jsonify

load_dotenv('.env')

app = Flask(__name__)

# --- Configuration -----------------------------------------------------------

WORKSPACE_URL = os.environ.get('DATABRICKS_WORKSPACE_URL', '').rstrip('/')
CLIENT_ID = os.environ.get('DATABRICKS_CLIENT_ID')
CLIENT_SECRET = os.environ.get('DATABRICKS_CLIENT_SECRET')
# Default target Databricks App if a cert subject isn't mapped below.
APP_URL = os.environ.get('DATABRICKS_APP_URL', '').rstrip('/')

# Optional per-device routing: map a client cert Subject DN to a specific app.
# Different devices (certs) can be routed to different Databricks Apps.
def _load_subject_to_app():
    raw = os.environ.get('MTLS_SUBJECT_TO_APP_JSON')
    if not raw:
        return {}
    try:
        return {_normalize_dn(k): v.rstrip('/') for k, v in json.loads(raw).items()}
    except (json.JSONDecodeError, AttributeError) as exc:
        print(f"⚠️  Invalid MTLS_SUBJECT_TO_APP_JSON: {exc}")
        return {}


def _normalize_dn(value):
    """Normalize a Subject DN for order-insensitive, spacing-insensitive matching.

    nginx may present '/CN=x/O=y' or 'CN=x,O=y' with varied spacing; we compare
    on a canonical sorted set of components so field order doesn't matter.
    """
    if not value:
        return ''
    v = value.strip().lstrip('/').replace('/', ',')
    v = re.sub(r'\s*=\s*', '=', v)
    parts = [p.strip() for p in v.split(',') if p.strip()]
    return ','.join(sorted(parts))


SUBJECT_TO_APP = _load_subject_to_app()

# Refresh the token this many seconds BEFORE it actually expires, so an
# in-flight request never gets handed a token that dies mid-flight.
TOKEN_REFRESH_SKEW = 300  # 5 minutes

# Hop-by-hop headers must not be forwarded (RFC 7230 6.1). Lower-cased.
HOP_BY_HOP = {
    'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
    'te', 'trailers', 'transfer-encoding', 'upgrade',
}


# --- Token cache -------------------------------------------------------------

class _TokenCache:
    """Mints a service-principal OAuth token and caches it until near expiry.

    A single token is shared across all requests/devices: the proxy
    authenticates AS the service principal, not as the end device. Refresh is
    guarded by a lock so a burst of requests triggers at most one mint.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._token = None
        self._expires_at = 0  # epoch seconds

    def get(self):
        # Fast path: valid token, no lock needed.
        if self._token and time.time() < self._expires_at - TOKEN_REFRESH_SKEW:
            return self._token
        with self._lock:
            # Re-check inside the lock in case another thread just refreshed.
            if self._token and time.time() < self._expires_at - TOKEN_REFRESH_SKEW:
                return self._token
            self._refresh()
            return self._token

    def _refresh(self):
        if not all([WORKSPACE_URL, CLIENT_ID, CLIENT_SECRET]):
            raise RuntimeError(
                "Missing Databricks config: DATABRICKS_WORKSPACE_URL, "
                "DATABRICKS_CLIENT_ID, DATABRICKS_CLIENT_SECRET must be set."
            )
        resp = requests.post(
            f"{WORKSPACE_URL}/oidc/v1/token",
            auth=(CLIENT_ID, CLIENT_SECRET),
            data={'grant_type': 'client_credentials', 'scope': 'all-apis'},
            timeout=30,
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"Token mint failed: {resp.status_code} - {resp.text}"
            )
        data = resp.json()
        self._token = data['access_token']
        self._expires_at = time.time() + int(data.get('expires_in', 3600))
        print(f"✅ Minted SP token (expires in {data.get('expires_in', 3600)}s)")


_token_cache = _TokenCache()


# --- mTLS identity (device context) ------------------------------------------

def _device_context(headers):
    """Resolve the device identity from nginx-set mTLS headers.

    Returns (subject_dn, ok). nginx already rejects requests without a valid
    client cert (returns 400), so reaching here implies SUCCESS, but we
    double-check defensively.
    """
    if headers.get('X-Client-Verify') != 'SUCCESS':
        return None, False
    return headers.get('X-Client-Subject-Dn'), True


# --- Reverse proxy -----------------------------------------------------------

@app.route('/api/health', methods=['GET'])
def health():
    return jsonify({'status': 'healthy'})


@app.route('/', defaults={'path': ''},
           methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'])
@app.route('/<path:path>',
           methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'])
def proxy(path):
    """Forward every request to the Databricks App with an injected bearer token."""
    subject_dn, ok = _device_context(request.headers)
    if not ok:
        return Response("Client certificate verification failed", status=401)

    # Route this device's cert to its target app (fallback to the default).
    app_url = SUBJECT_TO_APP.get(_normalize_dn(subject_dn), APP_URL)
    if not app_url:
        return Response("No app configured for this certificate", status=500)

    try:
        token = _token_cache.get()
    except Exception as exc:  # noqa: BLE001 - surface mint errors to the device
        print(f"❌ Token mint error: {exc}")
        return Response(f"Auth error: {exc}", status=502)

    # Build the upstream URL, preserving the query string.
    target = f"{app_url}/{path}"
    if request.query_string:
        target = f"{target}?{request.query_string.decode('utf-8')}"

    # Copy client headers, drop hop-by-hop + ones we must control ourselves.
    fwd_headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in HOP_BY_HOP
        and k.lower() not in ('host', 'authorization', 'cookie', 'content-length')
    }
    # Inject SP auth. Host is set automatically by requests from the URL.
    fwd_headers['Authorization'] = f"Bearer {token}"
    # Pass device identity through so the app CAN read per-device context
    # (the app must opt in to reading this header).
    if subject_dn:
        fwd_headers['X-Device-Subject'] = subject_dn

    try:
        upstream = requests.request(
            method=request.method,
            url=target,
            headers=fwd_headers,
            data=request.get_data(),
            allow_redirects=False,   # never auto-follow the app's OAuth redirect
            stream=True,
            timeout=60,
        )
    except requests.RequestException as exc:
        print(f"❌ Upstream request failed: {exc}")
        return Response(f"Upstream error: {exc}", status=502)

    # Rewrite Location headers that point at the app host back to this proxy,
    # so any app-internal redirect stays inside the mTLS tunnel.
    resp_headers = []
    for k, v in upstream.raw.headers.items():
        lk = k.lower()
        if lk in HOP_BY_HOP or lk == 'content-length':
            continue
        if lk == 'location':
            v = _rewrite_location(v, app_url)
        resp_headers.append((k, v))

    return Response(
        upstream.iter_content(chunk_size=8192),
        status=upstream.status_code,
        headers=resp_headers,
    )


def _rewrite_location(location, app_url):
    """Rewrite a redirect that targets the app host so it stays on the proxy."""
    if app_url and location.startswith(app_url):
        return location[len(app_url):] or '/'
    return location


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True, use_reloader=True)
