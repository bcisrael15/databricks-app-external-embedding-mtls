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


# --- Per-SP token cache ------------------------------------------------------

class _TokenCache:
    """Mints and caches service-principal OAuth tokens, one per client_id.

    Each service principal (identified by client_id) gets its own cached token,
    expiry, and refresh lock — so different device certs can authenticate as
    different SPs, and Databricks sees a distinct identity per device. A burst
    of requests for the same SP triggers at most one mint.
    """

    def __init__(self):
        self._lock = threading.Lock()        # guards the _entries dict
        self._entries = {}                   # client_id -> {token, expires_at, lock}

    def _entry(self, client_id):
        # Get (or create) the per-SP entry; the dict mutation is quick-locked.
        with self._lock:
            if client_id not in self._entries:
                self._entries[client_id] = {'token': None, 'expires_at': 0,
                                            'lock': threading.Lock()}
            return self._entries[client_id]

    def get(self, client_id, client_secret):
        entry = self._entry(client_id)
        # Fast path: valid token for this SP, no per-SP lock needed.
        if entry['token'] and time.time() < entry['expires_at'] - TOKEN_REFRESH_SKEW:
            return entry['token']
        with entry['lock']:
            if entry['token'] and time.time() < entry['expires_at'] - TOKEN_REFRESH_SKEW:
                return entry['token']
            self._refresh(client_id, client_secret, entry)
            return entry['token']

    @staticmethod
    def _refresh(client_id, client_secret, entry):
        if not all([WORKSPACE_URL, client_id, client_secret]):
            raise RuntimeError(
                "Missing Databricks config: DATABRICKS_WORKSPACE_URL and a "
                "client_id/client_secret must be set."
            )
        resp = requests.post(
            f"{WORKSPACE_URL}/oidc/v1/token",
            auth=(client_id, client_secret),
            data={'grant_type': 'client_credentials', 'scope': 'all-apis'},
            timeout=30,
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"Token mint failed for {client_id}: {resp.status_code} - {resp.text}"
            )
        data = resp.json()
        entry['token'] = data['access_token']
        entry['expires_at'] = time.time() + int(data.get('expires_in', 3600))
        print(f"✅ Minted SP token for {client_id} (expires in {data.get('expires_in', 3600)}s)")


_token_cache = _TokenCache()


# Map a client cert Subject DN -> {client_id, client_secret} so each device
# authenticates to Databricks as its OWN service principal. Falls back to the
# default DATABRICKS_CLIENT_ID/SECRET for any cert not listed here.
def _load_subject_to_sp():
    raw = os.environ.get('MTLS_SUBJECT_TO_SP_JSON')
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return {_normalize_dn(k): v for k, v in parsed.items()}
    except (json.JSONDecodeError, AttributeError) as exc:
        print(f"⚠️  Invalid MTLS_SUBJECT_TO_SP_JSON: {exc}")
        return {}


SUBJECT_TO_SP = _load_subject_to_sp()


def _creds_for_subject(subject_dn):
    """Return (client_id, client_secret) for a cert subject, or the default SP."""
    creds = SUBJECT_TO_SP.get(_normalize_dn(subject_dn))
    if creds and creds.get('client_id') and creds.get('client_secret'):
        return creds['client_id'], creds['client_secret']
    return CLIENT_ID, CLIENT_SECRET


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

    # Resolve THIS device's service principal (fallback to the default SP), so
    # the device authenticates to Databricks as its own identity.
    client_id, client_secret = _creds_for_subject(subject_dn)
    try:
        token = _token_cache.get(client_id, client_secret)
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
