"""
ACL Marcom Dashboard — Backend API (Railway)
============================================================
Adapted from the local proxy.py for cloud deployment.
All secrets are read from environment variables.
"""

import os
import json
import re
import time
import datetime
import threading
import secrets
import functools
import hmac
import hashlib
import base64
import requests
import concurrent.futures
from flask import Flask, request, jsonify, redirect, session
from flask_cors import CORS

# ── SSL bypass (optional, for Zscaler corporate proxy) ──────────────────────
if os.environ.get('DISABLE_SSL_VERIFY', 'false').lower() == 'true':
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    _VERIFY = False
else:
    _VERIFY = True

# ── App setup ────────────────────────────────────────────────────────────────
app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET', os.urandom(32))
CORS(app, origins=[
    'https://marketing.acl.lu',
    'http://localhost:5500',
    'http://127.0.0.1:5500',
    'http://localhost:8080',
])

def require_internal_token(f):
    """Protège les routes de debug — exige le header X-Internal-Token ou ?token= en query."""
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        expected = os.environ.get('INTERNAL_TOKEN', '')
        if not expected:
            return jsonify({'error': 'INTERNAL_TOKEN not configured'}), 500
        provided = (
            request.headers.get('X-Internal-Token') or
            request.args.get('token') or
            ''
        )
        if not secrets.compare_digest(expected, provided):
            return jsonify({'error': 'Unauthorized'}), 403
        return f(*args, **kwargs)
    return decorated

# ── Constants ────────────────────────────────────────────────────────────────
VEILLE_DATA_URL      = 'https://raw.githubusercontent.com/Marcom-acl/dashboard/main/data/veille-data.json'
VEILLE_IA_DATA_URL   = 'https://raw.githubusercontent.com/Marcom-acl/dashboard/main/data/veille-ia-data.json'
SEO_POSITIONS_URL    = 'https://raw.githubusercontent.com/Marcom-acl/dashboard/main/data/seo-positions-data.json'
CAR_REGISTRATIONS_URL = 'https://raw.githubusercontent.com/Marcom-acl/dashboard/main/data/car-registrations-data.json'
PSI_HISTORY_URL      = 'https://raw.githubusercontent.com/Marcom-acl/dashboard/main/data/pagespeed-history.json'
GITHUB_REPO          = 'Marcom-acl/dashboard'
PSI_HISTORY_PATH     = 'data/pagespeed-history.json'

GA4_PROPERTY              = '267556854'
GA4_PROPERTY_AUTOTOURING  = '473431929'
GSC_SITE                  = 'sc-domain:acl.lu'
YT_CHANNEL_ID             = 'UC9LK0kbfLqZQCsgNOrz3aqA'
FB_ACCOUNTS               = ['act_1192620784140333']
FB_PAGES                  = {
    'ACL':     '213661677006',
    'Sport':   '900728663131402',
    'Karting': '963910666805565',
}

# ── Generic TTL cache ─────────────────────────────────────────────────────────
_API_CACHE      = {}
_API_CACHE_LOCK = threading.Lock()

def _cache_get(key):
    now = time.time()
    with _API_CACHE_LOCK:
        e = _API_CACHE.get(key)
    if e and now - e['ts'] < e['ttl']:
        return {**e['data'], '_cached': True, '_cacheAge': int(now - e['ts'])}
    return None

def _cache_set(key, data, ttl):
    with _API_CACHE_LOCK:
        _API_CACHE[key] = {'data': data, 'ts': time.time(), 'ttl': ttl}

# ── Env-var secrets ──────────────────────────────────────────────────────────
BREVO_API_KEY     = os.environ.get('BREVO_API_KEY', '')
FB_APP_ID         = os.environ.get('FB_APP_ID', '')
FB_APP_SECRET     = os.environ.get('FB_APP_SECRET', '')
ANTHROPIC_API_KEY       = os.environ.get('ANTHROPIC_API_KEY', '')
ANTHROPIC_WORKSPACE_ID  = os.environ.get('ANTHROPIC_WORKSPACE_ID', '')
GOOGLE_CLIENT_ID     = os.environ.get('GOOGLE_CLIENT_ID', '')
GOOGLE_CLIENT_SECRET = os.environ.get('GOOGLE_CLIENT_SECRET', '')
GOOGLE_REFRESH_TOKEN = os.environ.get('GOOGLE_REFRESH_TOKEN', '')
SUPERMETRICS_API_KEY = os.environ.get('SUPERMETRICS_API_KEY', '')
BUFFER_API_KEY       = os.environ.get('BUFFER_API_KEY', '')
BUFFER_ORG_ID        = os.environ.get('BUFFER_ORG_ID', '')
WRIKE_API_KEY        = os.environ.get('WRIKE_API_KEY', '')
DATAFORSEO_LOGIN     = os.environ.get('DATAFORSEO_LOGIN', '')
DATAFORSEO_PASSWORD  = os.environ.get('DATAFORSEO_PASSWORD', '')
GOOGLE_API_KEY       = os.environ.get('GOOGLE_API_KEY', '')
GITHUB_TOKEN         = os.environ.get('GITHUB_TOKEN', '')

# ── Anthropic client factory ──────────────────────────────────────────────────
def _anthropic_client():
    """Renvoie un client Anthropic avec le header workspace-id si défini."""
    import anthropic
    kwargs = {'api_key': ANTHROPIC_API_KEY}
    if ANTHROPIC_WORKSPACE_ID:
        kwargs['default_headers'] = {'anthropic-workspace-id': ANTHROPIC_WORKSPACE_ID}
    return anthropic.Anthropic(**kwargs)

# ── CTR curve (expected CTR by position, used in /insights/web score_v2) ─────
_CTR_CURVE = {1:0.28, 2:0.15, 3:0.11, 4:0.08, 5:0.07, 6:0.065, 7:0.055, 8:0.045, 9:0.035, 10:0.02}

def _expected_ctr(pos):
    p = max(1, round(float(pos)))
    return _CTR_CURVE.get(p, max(0.005, 0.02 - (p - 10) * 0.0015))

# ── DataForSEO SERP helper ────────────────────────────────────────────────────
def _fetch_dataforseo_serp(keyword, location_code=2442, language_code='fr'):
    """Returns top-10 organic SERP results for keyword on google.lu (LUX = 2442)."""
    if not DATAFORSEO_LOGIN or not DATAFORSEO_PASSWORD:
        return []
    try:
        import base64
        creds = base64.b64encode(f'{DATAFORSEO_LOGIN}:{DATAFORSEO_PASSWORD}'.encode()).decode()
        payload = [{'keyword': keyword, 'location_code': location_code,
                    'language_code': language_code, 'device': 'desktop', 'depth': 10}]
        r = requests.post(
            'https://api.dataforseo.com/v3/serp/google/organic/live/regular',
            json=payload,
            headers={'Authorization': f'Basic {creds}', 'Content-Type': 'application/json'},
            timeout=15, verify=_VERIFY
        )
        if not r.ok:
            return []
        tasks = r.json().get('tasks', [])
        items = tasks[0].get('result', [{}])[0].get('items', []) if tasks else []
        return [
            {'rank': i.get('rank_absolute'), 'url': i.get('url', ''),
             'title': i.get('title', ''), 'description': i.get('description', '')}
            for i in items if i.get('type') == 'organic'
        ][:10]
    except Exception:
        return []

# ── Dashboard users (source: GitHub Gist > DASHBOARD_USERS env var > seed) ───
GITHUB_TOKEN  = os.environ.get('GITHUB_TOKEN', '')
GIST_ID       = os.environ.get('GIST_ID', '')
GIST_FILENAME = 'dashboard_users.json'
_GH_HEADERS   = lambda: {'Authorization': f'token {GITHUB_TOKEN}',
                          'Accept': 'application/vnd.github.v3+json'}

_ADMIN_USER = {'name': 'Vincent Huwer', 'email': 'vhuwer@acl.lu', 'role': 'admin',
               'hash': 'c3ad607d59cebafcfd19ca4da43b4d7ceda52350bae6f733899c49b8c3437b51'}

def _fetch_gist_users():
    if not GITHUB_TOKEN or not GIST_ID:
        return None
    try:
        r = requests.get(f'https://api.github.com/gists/{GIST_ID}',
                         headers=_GH_HEADERS(), timeout=6, verify=_VERIFY)
        if r.ok:
            content = r.json()['files'].get(GIST_FILENAME, {}).get('content', '[]')
            return json.loads(content)
    except Exception:
        pass
    return None

def _init_runtime_users():
    users = {'vhuwer@acl.lu': _ADMIN_USER}
    source = _fetch_gist_users()
    if source is None:
        raw = os.environ.get('DASHBOARD_USERS', '')
        try:
            source = json.loads(raw) if raw else []
        except Exception:
            source = []
    for u in source:
        users[u['email'].lower()] = u
    return users

_RUNTIME_USERS = _init_runtime_users()

def _non_admin_users():
    return [u for u in _RUNTIME_USERS.values() if u['email'] != 'vhuwer@acl.lu']

def _persist_users():
    if not GITHUB_TOKEN or not GIST_ID:
        return False, 'GITHUB_TOKEN ou GIST_ID manquant sur Railway'
    try:
        r = requests.patch(
            f'https://api.github.com/gists/{GIST_ID}',
            headers=_GH_HEADERS(),
            json={'files': {GIST_FILENAME: {'content': json.dumps(_non_admin_users(), ensure_ascii=False)}}},
            timeout=8, verify=_VERIFY,
        )
        if not r.ok:
            return False, f'GitHub API HTTP {r.status_code}'
        return True, None
    except Exception as e:
        return False, str(e)

# ── Storage paths ─────────────────────────────────────────────────────────────
DATA_DIR = os.environ.get('DATA_DIR', os.path.dirname(os.path.abspath(__file__)))
APP_URL  = os.environ.get('APP_URL', 'http://localhost:5050')


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _get(url, **kwargs):
    """Wrapper for requests.get that respects DISABLE_SSL_VERIFY."""
    kwargs.setdefault('verify', _VERIFY)
    kwargs.setdefault('timeout', 30)
    return requests.get(url, **kwargs)

def _post(url, **kwargs):
    kwargs.setdefault('verify', _VERIFY)
    kwargs.setdefault('timeout', 30)
    return requests.post(url, **kwargs)

def _token_path(name):
    return os.path.join(DATA_DIR, name)

def _load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None

def _save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        json.dump(data, f)

class DateRangeError(ValueError):
    pass

@app.errorhandler(DateRangeError)
def handle_date_range_error(e):
    return jsonify({'error': str(e)}), 400

def _date_range():
    """Parse start/end query params; defaults to last 30 days.
    Lève DateRangeError si format invalide ou start > end."""
    end_str   = request.args.get('end')
    start_str = request.args.get('start')
    today = datetime.date.today()
    if end_str:
        try:
            end = datetime.date.fromisoformat(end_str)
        except ValueError:
            raise DateRangeError(f"Paramètre 'end' invalide : {end_str!r} (format attendu : YYYY-MM-DD)")
    else:
        end = today
    if start_str:
        try:
            start = datetime.date.fromisoformat(start_str)
        except ValueError:
            raise DateRangeError(f"Paramètre 'start' invalide : {start_str!r} (format attendu : YYYY-MM-DD)")
    else:
        start = end - datetime.timedelta(days=30)
    if start > end:
        raise DateRangeError(f"'start' ({start}) doit être <= 'end' ({end})")
    return start.isoformat(), end.isoformat()

def _delta(curr, prev):
    """Percentage change from prev to curr."""
    if not prev:
        return None
    return round((curr - prev) / prev * 100, 1)


# ─────────────────────────────────────────────────────────────────────────────
# Google OAuth helpers
# ─────────────────────────────────────────────────────────────────────────────

GOOGLE_TOKEN_PATH   = _token_path('google_token.json')
GOOGLE_SECRETS_PATH = _token_path('google_client_secret.json')

# Cache en mémoire de l'access_token Google (TTL 50 min — le token Google dure 1h)
_GOOGLE_ACCESS_TOKEN_CACHE: dict = {}
_GOOGLE_TOKEN_LOCK = threading.Lock()
_GOOGLE_NEEDS_RECONNECTION = False

# Nom de fichier Gist pour persister le token Google entre les redéploiements Railway
_GIST_GOOGLE_FILENAME = 'google_token.json'

GOOGLE_AUTH_URL  = 'https://accounts.google.com/o/oauth2/v2/auth'
GOOGLE_TOKEN_URL = 'https://oauth2.googleapis.com/token'

GOOGLE_SCOPES = [
    'https://www.googleapis.com/auth/analytics.readonly',
    'https://www.googleapis.com/auth/webmasters.readonly',
    'https://www.googleapis.com/auth/youtube.readonly',
]

def _google_secrets():
    if GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET:
        return GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET
    s = _load_json(GOOGLE_SECRETS_PATH)
    if not s:
        return None, None
    web = s.get('web') or s.get('installed') or {}
    return web.get('client_id'), web.get('client_secret')

def _gist_save_google_token(token_data):
    """Persiste le token Google dans le Gist GitHub pour survivre aux redéploiements Railway."""
    if not GITHUB_TOKEN or not GIST_ID:
        return
    try:
        requests.patch(
            f'https://api.github.com/gists/{GIST_ID}',
            headers=_GH_HEADERS(),
            json={'files': {_GIST_GOOGLE_FILENAME: {'content': json.dumps(token_data)}}},
            timeout=6, verify=_VERIFY,
        )
    except Exception:
        pass

def _gist_load_google_token():
    """Charge le token Google depuis le Gist GitHub."""
    if not GITHUB_TOKEN or not GIST_ID:
        return None
    try:
        r = requests.get(f'https://api.github.com/gists/{GIST_ID}',
                         headers=_GH_HEADERS(), timeout=6, verify=_VERIFY)
        if r.ok:
            content = r.json()['files'].get(_GIST_GOOGLE_FILENAME, {}).get('content', '')
            if content:
                return json.loads(content)
    except Exception:
        pass
    return None

def _google_token():
    # Priorité : fichier local (rapide) → Gist (persistant) → env var (manuel)
    stored = _load_json(GOOGLE_TOKEN_PATH)
    if stored:
        return stored
    gist_token = _gist_load_google_token()
    if gist_token:
        try:
            _save_json(GOOGLE_TOKEN_PATH, gist_token)
        except Exception:
            pass
        return gist_token
    if GOOGLE_REFRESH_TOKEN:
        return {'refresh_token': GOOGLE_REFRESH_TOKEN}
    return None

def _refresh_google_token(token_data):
    global _GOOGLE_NEEDS_RECONNECTION
    client_id, client_secret = _google_secrets()
    if not client_id:
        return None
    r = _post(GOOGLE_TOKEN_URL, data={
        'client_id':     client_id,
        'client_secret': client_secret,
        'refresh_token': token_data.get('refresh_token'),
        'grant_type':    'refresh_token',
    })
    if r.ok:
        _GOOGLE_NEEDS_RECONNECTION = False
        new_token = {**token_data, **r.json()}
        try:
            _save_json(GOOGLE_TOKEN_PATH, new_token)
        except Exception:
            pass
        _gist_save_google_token(new_token)
        return new_token
    # Détecter expiration/révocation du refresh token
    try:
        err_body = r.json()
    except Exception:
        err_body = {}
    if r.status_code in (400, 401) and err_body.get('error') in ('invalid_grant', 'invalid_token'):
        _GOOGLE_NEEDS_RECONNECTION = True
        print(f'[ALERT] Google refresh token expiré ou révoqué : {err_body}', flush=True)
    else:
        print(f'[WARN] Échec refresh Google token HTTP {r.status_code}: {r.text[:200]}', flush=True)
    return None

def _get_google_access_token():
    now = time.time()
    with _GOOGLE_TOKEN_LOCK:
        c = _GOOGLE_ACCESS_TOKEN_CACHE
        if c.get('token') and now < c.get('expires_at', 0):
            return c['token']
    token_data = _google_token()
    if not token_data:
        return None
    if not token_data.get('refresh_token'):
        return token_data.get('access_token')
    refreshed = _refresh_google_token(token_data)
    if not refreshed:
        return None
    access = refreshed.get('access_token')
    expires_in = int(refreshed.get('expires_in', 3600))
    with _GOOGLE_TOKEN_LOCK:
        _GOOGLE_ACCESS_TOKEN_CACHE.update({
            'token':      access,
            'expires_at': now + min(expires_in - 300, 3000),  # marge 5 min, max 50 min
        })
    return access

def _google_headers():
    token = _get_google_access_token()
    if not token:
        return None
    return {'Authorization': f'Bearer {token}'}


# ─────────────────────────────────────────────────────────────────────────────
# Google OAuth routes
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/google/auth')
def google_auth():
    client_id, _ = _google_secrets()
    if not client_id:
        return jsonify({'error': 'google_client_secret.json manquant dans DATA_DIR'}), 503
    scope = ' '.join(GOOGLE_SCOPES)
    redirect_uri = f'{APP_URL}/google/callback'
    url = (
        f'{GOOGLE_AUTH_URL}?response_type=code'
        f'&client_id={client_id}'
        f'&redirect_uri={redirect_uri}'
        f'&scope={requests.utils.quote(scope)}'
        f'&access_type=offline&prompt=consent'
    )
    return redirect(url)

@app.route('/google/callback')
def google_callback():
    code = request.args.get('code')
    if not code:
        return jsonify({'error': 'Code manquant'}), 400
    client_id, client_secret = _google_secrets()
    redirect_uri = f'{APP_URL}/google/callback'
    r = _post(GOOGLE_TOKEN_URL, data={
        'code':          code,
        'client_id':     client_id,
        'client_secret': client_secret,
        'redirect_uri':  redirect_uri,
        'grant_type':    'authorization_code',
    })
    if not r.ok:
        return jsonify({'error': r.text}), 400
    global _GOOGLE_NEEDS_RECONNECTION, _GOOGLE_ACCESS_TOKEN_CACHE
    token_data = r.json()
    try:
        _save_json(GOOGLE_TOKEN_PATH, token_data)
    except Exception:
        pass
    _gist_save_google_token(token_data)
    _GOOGLE_NEEDS_RECONNECTION = False
    with _GOOGLE_TOKEN_LOCK:
        _GOOGLE_ACCESS_TOKEN_CACHE.clear()
    refresh_token = token_data.get('refresh_token', '')
    return f'''<!DOCTYPE html><html><body style="font-family:sans-serif;padding:2rem;max-width:600px">
<h2 style="color:#22c55e">✅ Google connecté !</h2>
<p>Copie cette valeur et ajoute-la dans Railway → Variables :</p>
<p><strong>Variable :</strong> <code>GOOGLE_REFRESH_TOKEN</code></p>
<p><strong>Valeur :</strong></p>
<textarea style="width:100%;padding:.5rem;font-family:monospace;font-size:.85rem" rows="3" onclick="this.select()">{refresh_token}</textarea>
<p style="color:#666;font-size:.85rem">Une fois sauvegardée dans Railway, tu n'auras plus besoin de reconnecter Google même après un redémarrage.</p>
</body></html>'''


# ─────────────────────────────────────────────────────────────────────────────
# Facebook OAuth helpers
# ─────────────────────────────────────────────────────────────────────────────

FB_TOKEN_PATH = _token_path('fb_token.json')
FB_AUTH_URL   = 'https://www.facebook.com/v22.0/dialog/oauth'
FB_TOKEN_URL  = 'https://graph.facebook.com/v22.0/oauth/access_token'
FB_GRAPH      = 'https://graph.facebook.com/v22.0'

FB_SCOPES = [
    'ads_read', 'read_insights', 'pages_read_engagement',
    'pages_show_list', 'business_management', 'instagram_manage_insights',
]

def _fb_token():
    stored = _load_json(FB_TOKEN_PATH)
    if stored:
        return stored.get('access_token')
    return os.environ.get('FB_TOKEN', '')

@app.route('/fb/auth')
def fb_auth():
    if not FB_APP_ID:
        return jsonify({'error': 'FB_APP_ID manquant'}), 503
    redirect_uri = f'{APP_URL}/fb/callback'
    scope = ','.join(FB_SCOPES)
    url = (
        f'{FB_AUTH_URL}?client_id={FB_APP_ID}'
        f'&redirect_uri={requests.utils.quote(redirect_uri)}'
        f'&scope={scope}&response_type=code'
    )
    return redirect(url)

@app.route('/fb/callback')
def fb_callback():
    code = request.args.get('code')
    if not code:
        return jsonify({'error': 'Code manquant'}), 400
    redirect_uri = f'{APP_URL}/fb/callback'

    # Échange code → token court (1-2h)
    r = _get(FB_TOKEN_URL, params={
        'client_id':     FB_APP_ID,
        'client_secret': FB_APP_SECRET,
        'redirect_uri':  redirect_uri,
        'code':          code,
    })
    if not r.ok:
        return jsonify({'error': r.text}), 400
    short_token = r.json().get('access_token', '')

    # Échange token court → token long (60 jours)
    r2 = _get(FB_TOKEN_URL, params={
        'grant_type':        'fb_exchange_token',
        'client_id':         FB_APP_ID,
        'client_secret':     FB_APP_SECRET,
        'fb_exchange_token': short_token,
    })
    token_data = r2.json() if r2.ok else {'access_token': short_token}
    access_token = token_data.get('access_token', short_token)
    expires_in   = token_data.get('expires_in', '?')

    _save_json(FB_TOKEN_PATH, token_data)
    return f'''<h2>✅ Facebook connecté !</h2>
<p>Token long-durée obtenu (valable ~{expires_in}s ≈ 60 jours).</p>
<hr>
<p><strong>Pour rendre la connexion permanente</strong> (survit aux redéploiements Railway) :</p>
<ol>
  <li>Copiez ce token long-durée :<br>
    <textarea rows="4" style="width:100%;font-family:monospace;font-size:11px">{access_token}</textarea>
  </li>
  <li>Sur Railway → Variables → mettez à jour :<br>
    <code>FB_TOKEN = [valeur ci-dessus]</code>
  </li>
</ol>
<p>À renouveler dans ~60 jours. Vous pouvez fermer cette fenêtre ensuite.</p>'''




# ─────────────────────────────────────────────────────────────────────────────
# Status route
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/status')
def status():
    try:
        vr = _get(VEILLE_DATA_URL, timeout=4)
        veille_ok = vr.ok
    except Exception:
        veille_ok = False
    return jsonify({
        'status':                    'ok',
        'google':                    bool(_google_token()),
        'google_needs_reconnection': _GOOGLE_NEEDS_RECONNECTION,
        'facebook':                  bool(_fb_token()),
        'linkedin':                  bool(SUPERMETRICS_API_KEY),
        'brevo':                     bool(BREVO_API_KEY),
        'buffer':                    bool(BUFFER_API_KEY),
        'anthropic':                 bool(ANTHROPIC_API_KEY),
        'railway_persist':           bool(GITHUB_TOKEN and GIST_ID),
        'veille':                    veille_ok,
        'user_count':                len(_RUNTIME_USERS),
        'apple_store':               bool(os.environ.get('ASC_PRIVATE_KEY') and os.environ.get('ASC_APP_ID')),
        'google_play':               bool(os.environ.get('GPLAY_SERVICE_ACCOUNT_JSON') and os.environ.get('GPLAY_PACKAGE_NAME')),
    })


@app.route('/veille')
def veille():
    cached = _cache_get('veille')
    if cached: return jsonify(cached)
    try:
        r = _get(VEILLE_DATA_URL, timeout=10)
        if not r.ok:
            return jsonify({'error': f'GitHub raw HTTP {r.status_code}'}), 503
        data = r.json()
        _cache_set('veille', data, 3600)
        return jsonify(data)
    except Exception as e:
        return jsonify({'error': str(e)}), 503


VEILLE_CLUBS_FILE_PATH = 'data/veille-data.json'


def _write_veille_clubs_to_github(data):
    """Écrit data/veille-data.json sur GitHub via l'API REST."""
    if not GITHUB_TOKEN:
        return False
    import base64
    content_b64 = base64.b64encode(
        json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')
    ).decode('ascii')
    api_url = f'https://api.github.com/repos/{GITHUB_REPO}/contents/{VEILLE_CLUBS_FILE_PATH}'
    headers = {'Authorization': f'token {GITHUB_TOKEN}', 'Accept': 'application/vnd.github.v3+json'}
    sha = None
    try:
        r = requests.get(api_url, headers=headers, timeout=10)
        if r.ok:
            sha = r.json().get('sha')
    except Exception:
        pass
    payload = {'message': f'chore: veille clubs — {datetime.date.today().isoformat()}', 'content': content_b64}
    if sha:
        payload['sha'] = sha
    try:
        r = requests.put(api_url, headers=headers, json=payload, timeout=15)
        return r.ok
    except Exception:
        return False


@app.route('/veille/ingest', methods=['POST'])
def veille_ingest():
    """Reçoit les données de veille clubs depuis la tâche planifiée Claude.ai.
    Fusionne avec l'historique existant : rétention 6 mois, dédoublonnage par id."""
    auth = request.headers.get('Authorization', '').replace('Bearer ', '').strip()
    if not VEILLE_INGEST_TOKEN or auth != VEILLE_INGEST_TOKEN:
        return jsonify({'error': 'Non autorisé'}), 401
    incoming = request.get_json(silent=True)
    if not incoming or 'items' not in incoming:
        return jsonify({'error': 'Body invalide — champ items requis'}), 400

    # Charger l'historique existant depuis cache ou GitHub
    existing = {}
    cached = _cache_get('veille')
    if cached:
        existing = cached
    else:
        try:
            r = requests.get(VEILLE_DATA_URL, timeout=10, verify=_VERIFY)
            if r.ok:
                existing = r.json()
        except Exception:
            pass

    existing_items = existing.get('items', [])
    new_items = incoming.get('items', [])

    # Déduplication par id
    new_ids = {i.get('id') for i in new_items if i.get('id')}
    merged = [i for i in existing_items if i.get('id') not in new_ids]
    merged = new_items + merged

    # Rétention 6 mois
    cutoff = (datetime.date.today() - datetime.timedelta(days=183)).isoformat()
    merged = [i for i in merged if i.get('date', '') >= cutoff]
    merged.sort(key=lambda i: i.get('date', ''), reverse=True)

    # Fusionner les éditions (dédupliquées par date, rétention 6 mois)
    today_str = datetime.date.today().isoformat()
    existing_editions = existing.get('editions', [])
    edition_dates = {e['date'] for e in existing_editions}
    if today_str not in edition_dates:
        existing_editions.append({'date': today_str, 'label': f'Semaine du {today_str}'})
    existing_editions = [e for e in existing_editions if e.get('date', '') >= cutoff]
    existing_editions.sort(key=lambda e: e.get('date', ''))

    data = {
        'generated_at': today_str,
        'next_edition': incoming.get('next_edition', ''),
        'editions': existing_editions,
        'items': merged,
        'trends': incoming.get('trends', existing.get('trends', [])),
        'signals': incoming.get('signals', existing.get('signals', [])),
    }

    written = _write_veille_clubs_to_github(data)
    _cache_set('veille', data, 3600)
    return jsonify({'ok': True, 'items': len(merged), 'added': len(new_items), 'github': written})


@app.route('/seo-positions')
def seo_positions():
    cached = _cache_get('seo-positions')
    if cached: return jsonify(cached)
    try:
        r = _get(SEO_POSITIONS_URL, timeout=10)
        if not r.ok:
            return jsonify({'error': f'GitHub raw HTTP {r.status_code}'}), 503
        data = r.json()
        _cache_set('seo-positions', data, 3600)
        return jsonify(data)
    except Exception as e:
        return jsonify({'error': str(e)}), 503


@app.route('/car-registrations')
def car_registrations():
    cached = _cache_get('car-registrations')
    if cached: return jsonify(cached)
    try:
        r = _get(CAR_REGISTRATIONS_URL, timeout=10)
        if not r.ok:
            return jsonify({'error': f'GitHub raw HTTP {r.status_code}'}), 503
        data = r.json()
        _cache_set('car-registrations', data, 3600)
        return jsonify(data)
    except Exception as e:
        return jsonify({'error': str(e)}), 503


@app.route('/api/users', methods=['GET'])
def api_users_get():
    return jsonify(list(_RUNTIME_USERS.values()))

@app.route('/api/users', methods=['POST'])
def api_users_add():
    data  = request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip().lower()
    name  = (data.get('name')  or '').strip()
    hash_ = (data.get('hash')  or '').strip()
    if not email or not name or not hash_:
        return jsonify({'error': 'name, email, hash requis'}), 400
    _RUNTIME_USERS[email] = {'name': name, 'email': email,
                              'role': data.get('role', 'user'), 'hash': hash_}
    persisted, persist_err = _persist_users()
    export = json.dumps(_non_admin_users(), ensure_ascii=False)
    return jsonify({'ok': True, 'persisted': persisted,
                    'persist_error': persist_err,
                    'export': None if persisted else export})

@app.route('/api/users/<path:email>', methods=['DELETE'])
def api_users_delete(email):
    email = email.lower()
    if email == 'vhuwer@acl.lu':
        return jsonify({'error': 'Admin non supprimable'}), 400
    _RUNTIME_USERS.pop(email, None)
    persisted, persist_err = _persist_users()
    export = json.dumps(_non_admin_users(), ensure_ascii=False)
    return jsonify({'ok': True, 'persisted': persisted,
                    'persist_error': persist_err,
                    'export': None if persisted else export})


# ─────────────────────────────────────────────────────────────────────────────
# Objectifs Mission Control — lecture pour tous, écriture admin uniquement
# ─────────────────────────────────────────────────────────────────────────────
# L'auth du dashboard est côté navigateur : pour l'écriture on revérifie donc
# le mot de passe admin ici (hashé côté serveur, le hash public ne suffit pas)
# puis on délivre un jeton HMAC court (12 h) envoyé en Bearer sur le PUT.

_GIST_OBJECTIVES_FILENAME = 'dashboard_objectives.json'
_ADMIN_TOKEN_SECRET = (os.environ.get('ADMIN_TOKEN_SECRET') or secrets.token_hex(32)).encode()
_ADMIN_TOKEN_TTL    = 12 * 3600
_OBJECTIVES_CACHE   = {'loaded': False, 'data': None}
_UNLOCK_FAILS       = {}  # ip -> [timestamps]

def _admin_email():
    return _ADMIN_USER['email']

def _make_admin_token():
    exp     = int(time.time()) + _ADMIN_TOKEN_TTL
    payload = f'{_admin_email()}|{exp}'
    sig     = hmac.new(_ADMIN_TOKEN_SECRET, payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f'{payload}|{sig}'.encode()).decode(), exp

def _check_admin_token(token):
    try:
        email, exp, sig = base64.urlsafe_b64decode(token.encode()).decode().split('|')
    except Exception:
        return False
    expected = hmac.new(_ADMIN_TOKEN_SECRET, f'{email}|{exp}'.encode(), hashlib.sha256).hexdigest()
    return (hmac.compare_digest(sig, expected) and email == _admin_email()
            and int(exp) > time.time())

def _load_objectives():
    if _OBJECTIVES_CACHE['loaded']:
        return _OBJECTIVES_CACHE['data']
    data = None
    if GITHUB_TOKEN and GIST_ID:
        try:
            r = requests.get(f'https://api.github.com/gists/{GIST_ID}',
                             headers=_GH_HEADERS(), timeout=6, verify=_VERIFY)
            if r.ok:
                content = r.json()['files'].get(_GIST_OBJECTIVES_FILENAME, {}).get('content', '')
                data = json.loads(content) if content else None
                _OBJECTIVES_CACHE['loaded'] = True
        except Exception:
            pass
    _OBJECTIVES_CACHE['data'] = data
    return data

def _validate_objectives(body):
    year  = body.get('year')
    items = body.get('items')
    if not isinstance(year, int) or not 2020 <= year <= 2100:
        return None, 'year invalide'
    if not isinstance(items, list) or len(items) > 30:
        return None, 'items invalide (liste de 30 max)'
    clean = []
    for it in items:
        if not isinstance(it, dict):
            return None, 'item invalide'
        metric = str(it.get('metric') or '')[:60]
        target = it.get('target')
        if not metric or not isinstance(target, (int, float)) or target <= 0:
            return None, f'objectif « {metric or "?"} » : cible > 0 requise'
        clean.append({'id':     str(it.get('id') or secrets.token_hex(4))[:24],
                      'metric': metric,
                      'label':  str(it.get('label') or '')[:80],
                      'target': target})
    return {'year': year, 'items': clean}, None

@app.route('/api/objectives', methods=['GET'])
def api_objectives_get():
    return jsonify({'objectives': _load_objectives(),
                    'persist': bool(GITHUB_TOKEN and GIST_ID)})

@app.route('/api/objectives/unlock', methods=['POST'])
def api_objectives_unlock():
    ip    = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
    now   = time.time()
    fails = [t for t in _UNLOCK_FAILS.get(ip, []) if now - t < 900]
    if len(fails) >= 5:
        return jsonify({'error': 'Trop de tentatives — réessayez dans 15 minutes'}), 429
    pw    = ((request.get_json(silent=True) or {}).get('password') or '').strip()
    admin = _RUNTIME_USERS.get(_admin_email(), _ADMIN_USER)
    if not pw or hashlib.sha256(pw.encode()).hexdigest() != admin['hash']:
        _UNLOCK_FAILS[ip] = fails + [now]
        return jsonify({'error': 'Mot de passe incorrect'}), 401
    _UNLOCK_FAILS.pop(ip, None)
    token, exp = _make_admin_token()
    return jsonify({'token': token, 'expires': exp})

@app.route('/api/objectives', methods=['PUT'])
def api_objectives_put():
    token = request.headers.get('Authorization', '').replace('Bearer ', '').strip()
    if not _check_admin_token(token):
        return jsonify({'error': 'Session admin expirée — ressaisir le mot de passe'}), 401
    clean, err = _validate_objectives(request.get_json(silent=True) or {})
    if err:
        return jsonify({'error': err}), 400
    prev    = _load_objectives() or {}
    history = (prev.get('history') or [])[-29:]
    history.append({'at': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
                    'by': _ADMIN_USER['name'],
                    'count': len(clean['items'])})
    data = {**clean, 'history': history}
    _OBJECTIVES_CACHE.update(loaded=True, data=data)
    if not (GITHUB_TOKEN and GIST_ID):
        return jsonify({'ok': True, 'persisted': False, 'objectives': data,
                        'persist_error': 'GITHUB_TOKEN ou GIST_ID manquant sur Railway'})
    try:
        r = requests.patch(f'https://api.github.com/gists/{GIST_ID}', headers=_GH_HEADERS(),
                           json={'files': {_GIST_OBJECTIVES_FILENAME: {'content': json.dumps(data, ensure_ascii=False, indent=1)}}},
                           timeout=8, verify=_VERIFY)
        if not r.ok:
            return jsonify({'ok': True, 'persisted': False, 'objectives': data,
                            'persist_error': f'GitHub API HTTP {r.status_code}'})
    except Exception as e:
        return jsonify({'ok': True, 'persisted': False, 'objectives': data, 'persist_error': str(e)})
    return jsonify({'ok': True, 'persisted': True, 'objectives': data})


@app.route('/google/debug')
@require_internal_token
def google_debug():
    client_id, client_secret = _google_secrets()
    token_data = _google_token()
    if not token_data:
        return jsonify({'error': 'Pas de token', 'client_id': bool(client_id)})
    refresh_token = token_data.get('refresh_token')
    if not refresh_token:
        return jsonify({'error': 'Pas de refresh_token', 'token_keys': list(token_data.keys())})
    r = _post(GOOGLE_TOKEN_URL, data={
        'client_id':     client_id,
        'client_secret': client_secret,
        'refresh_token': refresh_token,
        'grant_type':    'refresh_token',
    })
    return jsonify({'status': r.status_code, 'response': r.json()})


# ─────────────────────────────────────────────────────────────────────────────
# GA4 route — acl.lu
# ─────────────────────────────────────────────────────────────────────────────

def _ga4_run_report(property_id, start, end, dimensions, metrics,
                    dimension_filter=None, order_bys=None, limit=None):
    headers = _google_headers()
    if not headers:
        return None
    url = f'https://analyticsdata.googleapis.com/v1beta/properties/{property_id}:runReport'
    body = {
        'dateRanges': [{'startDate': start, 'endDate': end}],
        'dimensions': [{'name': d} for d in dimensions],
        'metrics':    [{'name': m} for m in metrics],
    }
    if dimension_filter:
        body['dimensionFilter'] = dimension_filter
    if order_bys:
        body['orderBys'] = order_bys
    if limit:
        body['limit'] = limit
    r = _post(url, headers=headers, json=body)
    if r.ok:
        return r.json()
    return None

def _ga4_scalar(property_id, start, end, metric):
    headers = _google_headers()
    if not headers:
        return 0
    url = f'https://analyticsdata.googleapis.com/v1beta/properties/{property_id}:runReport'
    body = {
        'dateRanges': [{'startDate': start, 'endDate': end}],
        'metrics':    [{'name': metric}],
    }
    r = _post(url, headers=headers, json=body)
    if not r.ok:
        return 0
    data = r.json()
    try:
        return float(data['rows'][0]['metricValues'][0]['value'])
    except Exception:
        return 0

def _parse_ga4_main(property_id, start, end):
    """Return a dict with the main GA4 KPIs for a property."""
    headers = _google_headers()
    if not headers:
        return {'error': 'Google non connecté'}

    url = f'https://analyticsdata.googleapis.com/v1beta/properties/{property_id}:runReport'

    # Main KPIs
    main_body = {
        'dateRanges': [
            {'startDate': start, 'endDate': end},
        ],
        'metrics': [
            {'name': 'sessions'},
            {'name': 'totalUsers'},
            {'name': 'bounceRate'},
            {'name': 'averageSessionDuration'},
            {'name': 'engagementRate'},
        ],
    }
    r = _post(url, headers=headers, json=main_body)
    if not r.ok:
        return {'error': r.text[:200]}
    data = r.json()
    try:
        vals = data['rows'][0]['metricValues']
        sessions  = int(float(vals[0]['value']))
        users     = int(float(vals[1]['value']))
        bounce    = round(float(vals[2]['value']) * 100, 1)
        duration  = round(float(vals[3]['value']), 1)
        engage    = round(float(vals[4]['value']) * 100, 1)
    except Exception:
        sessions = users = 0
        bounce = duration = engage = 0.0

    # Previous period for deltas
    days = (datetime.date.fromisoformat(end) - datetime.date.fromisoformat(start)).days
    prev_end   = datetime.date.fromisoformat(start) - datetime.timedelta(days=1)
    prev_start = prev_end - datetime.timedelta(days=days)
    prev_body  = {**main_body, 'dateRanges': [{'startDate': prev_start.isoformat(), 'endDate': prev_end.isoformat()}]}
    rp = _post(url, headers=headers, json=prev_body)
    prev = {}
    if rp.ok:
        try:
            pv = rp.json()['rows'][0]['metricValues']
            prev = {
                'sessions':          int(float(pv[0]['value'])),
                'users':             int(float(pv[1]['value'])),
                'bounceRate':        round(float(pv[2]['value']) * 100, 1),
                'avgSessionDuration': round(float(pv[3]['value']), 1),
                'engagementRate':    round(float(pv[4]['value']) * 100, 1),
            }
        except Exception:
            pass

    deltas = {
        'sessions':           _delta(sessions,  prev.get('sessions')),
        'users':              _delta(users,      prev.get('users')),
        'bounceRate':         _delta(bounce,     prev.get('bounceRate')),
        'avgSessionDuration': _delta(duration,   prev.get('avgSessionDuration')),
        'engagementRate':     _delta(engage,     prev.get('engagementRate')),
    }

    # Top pages
    pages_body = {
        'dateRanges': [{'startDate': start, 'endDate': end}],
        'dimensions': [{'name': 'pagePath'}],
        'metrics':    [{'name': 'screenPageViews'}],
        'orderBys':   [{'metric': {'metricName': 'screenPageViews'}, 'desc': True}],
        'limit':      20,
    }
    rp2 = _post(url, headers=headers, json=pages_body)
    top_pages = []
    if rp2.ok:
        for row in rp2.json().get('rows', []):
            top_pages.append({
                'page':  row['dimensionValues'][0]['value'],
                'views': int(float(row['metricValues'][0]['value'])),
            })

    # Channel breakdown
    chan_body = {
        'dateRanges': [{'startDate': start, 'endDate': end}],
        'dimensions': [{'name': 'sessionDefaultChannelGroup'}],
        'metrics':    [{'name': 'sessions'}],
        'orderBys':   [{'metric': {'metricName': 'sessions'}, 'desc': True}],
    }
    rc = _post(url, headers=headers, json=chan_body)
    channels = []
    if rc.ok:
        for row in rc.json().get('rows', []):
            channels.append({
                'channel':  row['dimensionValues'][0]['value'],
                'sessions': int(float(row['metricValues'][0]['value'])),
            })

    return {
        'sessions':            sessions,
        'users':               users,
        'bounceRate':          bounce,
        'avgSessionDuration':  duration,
        'engagementRate':      engage,
        'channelBreakdown':    channels,
        'topPages':            top_pages,
        'prev':                prev,
        'deltas':              deltas,
    }


@app.route('/ga4')
def ga4():
    start, end = _date_range()
    key = f'ga4:{start}:{end}'
    cached = _cache_get(key)
    if cached: return jsonify(cached)
    data = _parse_ga4_main(GA4_PROPERTY, start, end)
    _cache_set(key, data, 600)
    return jsonify(data)


@app.route('/ga4/autotouring')
def ga4_autotouring():
    start, end = _date_range()
    key = f'ga4-auto:{start}:{end}'
    cached = _cache_get(key)
    if cached: return jsonify(cached)
    data = _parse_ga4_main(GA4_PROPERTY_AUTOTOURING, start, end)
    _cache_set(key, data, 600)
    return jsonify(data)


@app.route('/ga4/extended')
def ga4_extended():
    start, end = _date_range()
    key = f'ga4-ext:{start}:{end}'
    cached = _cache_get(key)
    if cached: return jsonify(cached)
    headers = _google_headers()
    if not headers:
        return jsonify({'error': 'Google non connecté'})

    url = f'https://analyticsdata.googleapis.com/v1beta/properties/{GA4_PROPERTY}:runReport'

    def run(dimensions, metrics, limit=20, order_metric=None):
        body = {
            'dateRanges': [{'startDate': start, 'endDate': end}],
            'dimensions': [{'name': d} for d in dimensions],
            'metrics':    [{'name': m} for m in metrics],
            'limit':      limit,
        }
        if order_metric:
            body['orderBys'] = [{'metric': {'metricName': order_metric}, 'desc': True}]
        r = _post(url, headers=headers, json=body)
        return r.json() if r.ok else {}

    # New vs returning
    nvr_data = run(['newVsReturning'], ['sessions'])
    nvr = [
        {'type': row['dimensionValues'][0]['value'], 'sessions': int(float(row['metricValues'][0]['value']))}
        for row in nvr_data.get('rows', [])
    ]

    # Markets (language)
    mkt_data = run(['language'], ['sessions', 'engagementRate', 'averageSessionDuration'], limit=10, order_metric='sessions')
    markets = []
    for row in mkt_data.get('rows', []):
        markets.append({
            'name':          row['dimensionValues'][0]['value'],
            'sessions':      int(float(row['metricValues'][0]['value'])),
            'engagementRate': round(float(row['metricValues'][1]['value']) * 100, 1),
            'duration':      round(float(row['metricValues'][2]['value']), 1),
        })

    # Entry pages
    ep_data = run(['landingPage'], ['sessions', 'bounceRate', 'engagementRate'], limit=20, order_metric='sessions')
    entry_pages = []
    for row in ep_data.get('rows', []):
        br = round(float(row['metricValues'][1]['value']) * 100, 1)
        entry_pages.append({
            'page':    row['dimensionValues'][0]['value'],
            'sessions': int(float(row['metricValues'][0]['value'])),
            'bounceRate': br,
        })

    # Key events
    evt_data = run(['eventName'], ['eventCount'], limit=20, order_metric='eventCount')
    events = [
        {'name': row['dimensionValues'][0]['value'], 'count': int(float(row['metricValues'][0]['value']))}
        for row in evt_data.get('rows', [])
    ]

    # Devices
    dev_data = run(['deviceCategory'], ['sessions', 'engagementRate'], limit=10, order_metric='sessions')
    total_sessions = sum(int(float(r['metricValues'][0]['value'])) for r in dev_data.get('rows', [])) or 1
    devices = []
    for row in dev_data.get('rows', []):
        s = int(float(row['metricValues'][0]['value']))
        devices.append({
            'name':          row['dimensionValues'][0]['value'],
            'sessions':      s,
            'pct':           round(s / total_sessions * 100, 1),
            'engagementRate': round(float(row['metricValues'][1]['value']) * 100, 1),
        })

    # Conversion by channel
    conv_data = run(['sessionDefaultChannelGroup'], ['sessions', 'conversions'], limit=10, order_metric='sessions')
    conv_by_channel = []
    for row in conv_data.get('rows', []):
        conv_by_channel.append({
            'channel':     row['dimensionValues'][0]['value'],
            'sessions':    int(float(row['metricValues'][0]['value'])),
            'conversions': int(float(row['metricValues'][1]['value'])),
        })

    data = {
        'newVsReturning':    nvr,
        'markets':           markets,
        'entryPages':        entry_pages,
        'keyEvents':         events,
        'devices':           devices,
        'conversionByChannel': conv_by_channel,
    }
    _cache_set(key, data, 600)
    return jsonify(data)


@app.route('/ga4/funnel')
def ga4_funnel():
    start, end = _date_range()
    cache_key = f'ga4-funnel:{start}:{end}'
    cached = _cache_get(cache_key)
    if cached: return jsonify(cached)

    headers = _google_headers()
    if not headers:
        return jsonify({'error': 'Google non connecté'})

    url = f'https://analyticsdata.googleapis.com/v1beta/properties/{GA4_PROPERTY}:runReport'

    def _q(body):
        return _post(url, headers=headers, json=body)

    # Step 0 — Landing adhésion (page_view sur FR/EN/DE)
    landing_paths = ['/fr/adhesion/', '/en/membership/', '/de/mitgliedschaft/']
    landing_filter = {'orGroup': {'expressions': [
        {'filter': {'fieldName': 'pagePath',
                    'stringFilter': {'matchType': 'BEGINS_WITH', 'value': p}}}
        for p in landing_paths
    ]}}
    r0 = _q({'dateRanges': [{'startDate': start, 'endDate': end}],
             'metrics': [{'name': 'screenPageViews'}],
             'dimensionFilter': landing_filter})
    step0_views = 0
    if r0.ok:
        rows = r0.json().get('rows', [])
        if rows:
            step0_views = int(float(rows[0]['metricValues'][0]['value']))

    # Steps 1–5 — Événements funnel_step1 à funnel_step5 (un seul appel)
    funnel_events = {f'funnel_step{i}': 0 for i in range(1, 6)}
    r_ev = _q({'dateRanges': [{'startDate': start, 'endDate': end}],
               'dimensions': [{'name': 'eventName'}],
               'metrics': [{'name': 'eventCount'}],
               'dimensionFilter': {'orGroup': {'expressions': [
                   {'filter': {'fieldName': 'eventName',
                               'stringFilter': {'matchType': 'EXACT', 'value': f'funnel_step{i}'}}}
                   for i in range(1, 6)
               ]}}})
    if r_ev.ok:
        for row in r_ev.json().get('rows', []):
            name = row['dimensionValues'][0]['value']
            if name in funnel_events:
                funnel_events[name] = int(float(row['metricValues'][0]['value']))

    step_defs = [
        ('step0',  'Landing adhésion (FR · EN · DE)', step0_views),
        ('step1',  'Carte choisie',                   funnel_events['funnel_step1']),
        ('step2',  'Infos personnelles remplies',      funnel_events['funnel_step2']),
        ('step3',  'Extras choisis',                   funnel_events['funnel_step3']),
        ('step4',  'Mode de paiement sélectionné',     funnel_events['funnel_step4']),
        ('step5',  'Achat confirmé',                   funnel_events['funnel_step5']),
    ]

    steps = [{'key': k, 'label': l, 'value': v} for k, l, v in step_defs]
    conversion_rate = (
        round(funnel_events['funnel_step5'] / step0_views * 100, 2)
        if step0_views and funnel_events['funnel_step5'] else 0
    )

    data = {'steps': steps, 'conversionRate': conversion_rate}
    _cache_set(cache_key, data, 600)
    return jsonify(data)


@app.route('/ga4/trend')
def ga4_trend():
    """Daily sessions + users for the selected period — powers the line chart."""
    start, end = _date_range()
    key = f'ga4-trend:{start}:{end}'
    cached = _cache_get(key)
    if cached: return jsonify(cached)
    headers = _google_headers()
    if not headers:
        return jsonify({'error': 'Google non connecté'})

    url = f'https://analyticsdata.googleapis.com/v1beta/properties/{GA4_PROPERTY}:runReport'
    body = {
        'dateRanges': [{'startDate': start, 'endDate': end}],
        'dimensions': [{'name': 'date'}],
        'metrics':    [{'name': 'sessions'}, {'name': 'totalUsers'}],
        'orderBys':   [{'dimension': {'dimensionName': 'date'}}],
    }
    r = _post(url, headers=headers, json=body)
    trend = []
    if r.ok:
        for row in r.json().get('rows', []):
            d = row['dimensionValues'][0]['value']  # YYYYMMDD
            trend.append({
                'date':     f"{d[:4]}-{d[4:6]}-{d[6:]}",
                'sessions': int(float(row['metricValues'][0]['value'])),
                'users':    int(float(row['metricValues'][1]['value'])),
            })
    data = {'trend': trend}
    _cache_set(key, data, 600)
    return jsonify(data)


@app.route('/ga4/geographic')
def ga4_geographic():
    """Top cities by engaged sessions + engagement rate + key events."""
    start, end = _date_range()
    key = f'ga4-geo:{start}:{end}'
    cached = _cache_get(key)
    if cached: return jsonify(cached)
    headers = _google_headers()
    if not headers:
        return jsonify({'error': 'Google non connecté'})

    url = f'https://analyticsdata.googleapis.com/v1beta/properties/{GA4_PROPERTY}:runReport'
    body = {
        'dateRanges': [{'startDate': start, 'endDate': end}],
        'dimensions': [{'name': 'city'}],
        'metrics': [
            {'name': 'engagedSessions'},
            {'name': 'engagementRate'},
            {'name': 'keyEvents'},
        ],
        'orderBys': [{'metric': {'metricName': 'engagedSessions'}, 'desc': True}],
        'limit': 20,
    }
    r = _post(url, headers=headers, json=body)
    cities = []
    if r.ok:
        for row in r.json().get('rows', []):
            cities.append({
                'city':            row['dimensionValues'][0]['value'],
                'engagedSessions': int(float(row['metricValues'][0]['value'])),
                'engagementRate':  round(float(row['metricValues'][1]['value']) * 100, 1),
                'keyEvents':       int(float(row['metricValues'][2]['value'])),
            })
    data = {'cities': cities}
    _cache_set(key, data, 900)
    return jsonify(data)


# Section definitions for /ga4/sections
_SITE_SECTIONS = [
    {
        'key':    'carburant',
        'label':  'Carburant',
        'prefixes': [
            '/de/mobilitat/kraftstoffpreise',
            '/fr/mobilite/prix-des-carburants',
            '/en/mobility/fuel-prices',
        ],
    },
    {
        'key':    'mobilite',
        'label':  'Services Mobilité',
        'prefixes': [
            '/fr/mobilite/diagnostic',
            '/fr/mobilite/location',
            '/fr/mobilite/controle-technique',
            '/fr/mobilite/assistance',
            '/fr/mobilite/formation',
            '/fr/mobilite/parking',
            '/de/mobilitat/diagnose',
            '/de/mobilitat/mietwagen',
            '/de/mobilitat/fahrzeugpruefung',
        ],
    },
    {
        'key':    'club',
        'label':  'Club Avantages',
        'prefixes': ['/club/', '/club'],
    },
    {
        'key':    'magazine',
        'label':  'Actualités',
        'prefixes': ['/fr/magazine/', '/de/zeitschrift/'],
    },
    {
        'key':    'karting',
        'label':  'Karting',
        'prefixes': ['/fr/loisirs/karting', '/sport/karting/'],
    },
    {
        'key':    'sport',
        'label':  'Sport Auto',
        'prefixes': [
            '/sport/',
            '/fr/loisirs/sport-automobile/',
        ],
    },
    {
        'key':    'mobilite-location',
        'label':  'Location véhicule',
        'parent': 'mobilite',
        'prefixes': ['/fr/mobilite/location', '/de/mobilitat/mietwagen'],
    },
    {
        'key':    'mobilite-diagnostic',
        'label':  'Diagnostic véhicule',
        'parent': 'mobilite',
        'prefixes': ['/fr/mobilite/diagnostic', '/de/mobilitat/diagnose'],
    },
    {
        'key':    'mobilite-velo',
        'label':  'Location vélo',
        'parent': 'mobilite',
        'prefixes': ['/fr/mobilite/location-velo', '/fr/mobilite/velo', '/fr/loisirs/velo'],
    },
    {
        'key':    'voyages',
        'label':  'Voyages',
        'prefixes': ['/fr/voyages-organises/', '/de/pauschalreisen/'],
    },
    {
        'key':    'b2b',
        'label':  'B2B',
        'prefixes': ['/business/'],
    },
]


@app.route('/ga4/sections')
def ga4_sections():
    """Performance KPIs and top pages per website section."""
    start, end = _date_range()
    key = f'ga4-sections:{start}:{end}'
    cached = _cache_get(key)
    if cached: return jsonify(cached)
    headers = _google_headers()
    if not headers:
        return jsonify({'error': 'Google non connecté'})

    url = f'https://analyticsdata.googleapis.com/v1beta/properties/{GA4_PROPERTY}:runReport'

    def run_section(section):
        # Build OR filter for all prefixes of this section
        filter_exprs = [
            {
                'filter': {
                    'fieldName': 'pagePath',
                    'stringFilter': {'matchType': 'BEGINS_WITH', 'value': pfx},
                }
            }
            for pfx in section['prefixes']
        ]
        dim_filter = (
            {'orGroup': {'expressions': filter_exprs}}
            if len(filter_exprs) > 1
            else filter_exprs[0]
        )

        # Aggregate KPIs
        kpi_body = {
            'dateRanges': [{'startDate': start, 'endDate': end}],
            'metrics': [
                {'name': 'screenPageViews'},
                {'name': 'engagedSessions'},
                {'name': 'engagementRate'},
                {'name': 'averageSessionDuration'},
                {'name': 'keyEvents'},
            ],
            'dimensionFilter': dim_filter,
        }
        rk = _post(url, headers=headers, json=kpi_body)
        views = eng_sessions = eng_rate = duration = key_events = 0
        if rk.ok:
            rows = rk.json().get('rows', [])
            if rows:
                v = rows[0]['metricValues']
                views        = int(float(v[0]['value']))
                eng_sessions = int(float(v[1]['value']))
                eng_rate     = round(float(v[2]['value']) * 100, 1)
                duration     = round(float(v[3]['value']), 1)
                key_events   = int(float(v[4]['value']))

        # Top pages
        pages_body = {
            'dateRanges': [{'startDate': start, 'endDate': end}],
            'dimensions': [{'name': 'pagePath'}],
            'metrics': [
                {'name': 'screenPageViews'},
                {'name': 'averageSessionDuration'},
                {'name': 'engagementRate'},
            ],
            'dimensionFilter': dim_filter,
            'orderBys': [{'metric': {'metricName': 'screenPageViews'}, 'desc': True}],
            'limit': 50,
        }
        rp = _post(url, headers=headers, json=pages_body)
        top_pages = []
        if rp.ok:
            for row in rp.json().get('rows', []):
                top_pages.append({
                    'page':        row['dimensionValues'][0]['value'],
                    'views':       int(float(row['metricValues'][0]['value'])),
                    'duration':    round(float(row['metricValues'][1]['value']), 1),
                    'engageRate':  round(float(row['metricValues'][2]['value']) * 100, 1),
                })

        # Channel breakdown for this section (sessions metric — same scope as sessionDefaultChannelGroup)
        chan_body = {
            'dateRanges': [{'startDate': start, 'endDate': end}],
            'dimensions': [{'name': 'sessionDefaultChannelGroup'}],
            'metrics': [{'name': 'sessions'}],
            'dimensionFilter': dim_filter,
            'orderBys': [{'metric': {'metricName': 'sessions'}, 'desc': True}],
            'limit': 8,
        }
        rc = _post(url, headers=headers, json=chan_body)
        channels = []
        if rc.ok:
            for row in rc.json().get('rows', []):
                channels.append({
                    'channel':  row['dimensionValues'][0]['value'],
                    'sessions': int(float(row['metricValues'][0]['value'])),
                })

        # Monthly trend — last 12 months
        today_dt = datetime.date.today()
        trend_start_dt = today_dt - datetime.timedelta(days=365)
        monthly_body = {
            'dateRanges': [{'startDate': trend_start_dt.isoformat(), 'endDate': today_dt.isoformat()}],
            'dimensions': [{'name': 'yearMonth'}],
            'metrics': [{'name': 'screenPageViews'}, {'name': 'engagedSessions'}],
            'dimensionFilter': dim_filter,
            'orderBys': [{'dimension': {'dimensionName': 'yearMonth'}, 'desc': False}],
            'limit': 14,
        }
        rm = _post(url, headers=headers, json=monthly_body)
        monthly = []
        if rm.ok:
            for row in rm.json().get('rows', []):
                ym = row['dimensionValues'][0]['value']  # e.g. "202406"
                monthly.append({
                    'month':   f"{ym[:4]}-{ym[4:]}",
                    'views':   int(float(row['metricValues'][0]['value'])),
                    'sessions': int(float(row['metricValues'][1]['value'])),
                })

        # Previous period KPIs (same duration, immediately before current period)
        days_n = (datetime.date.fromisoformat(end) - datetime.date.fromisoformat(start)).days
        prev_end_dt   = datetime.date.fromisoformat(start) - datetime.timedelta(days=1)
        prev_start_dt = prev_end_dt - datetime.timedelta(days=days_n)
        prev_kpi_body = {
            'dateRanges': [{'startDate': prev_start_dt.isoformat(), 'endDate': prev_end_dt.isoformat()}],
            'metrics': [
                {'name': 'screenPageViews'},
                {'name': 'engagedSessions'},
                {'name': 'engagementRate'},
                {'name': 'averageSessionDuration'},
                {'name': 'keyEvents'},
            ],
            'dimensionFilter': dim_filter,
        }
        rp2 = _post(url, headers=headers, json=prev_kpi_body)
        prev_kpis = None
        if rp2.ok:
            prev_rows = rp2.json().get('rows', [])
            if prev_rows:
                pv = prev_rows[0]['metricValues']
                prev_kpis = {
                    'views':           int(float(pv[0]['value'])),
                    'engagedSessions': int(float(pv[1]['value'])),
                    'engagementRate':  round(float(pv[2]['value']) * 100, 1),
                    'avgDuration':     round(float(pv[3]['value']), 1),
                    'keyEvents':       int(float(pv[4]['value'])),
                }

        # Geographic breakdown and new-vs-returning — only for parent sections (skip sub-sections)
        geo = []
        nvr = {}
        if not section.get('parent'):
            geo_body = {
                'dateRanges': [{'startDate': start, 'endDate': end}],
                'dimensions': [{'name': 'country'}],
                'metrics': [{'name': 'screenPageViews'}],
                'dimensionFilter': dim_filter,
                'orderBys': [{'metric': {'metricName': 'screenPageViews'}, 'desc': True}],
                'limit': 5,
            }
            rg = _post(url, headers=headers, json=geo_body)
            if rg.ok:
                for row in rg.json().get('rows', []):
                    geo.append({
                        'country': row['dimensionValues'][0]['value'],
                        'views':   int(float(row['metricValues'][0]['value'])),
                    })

            nvr_body = {
                'dateRanges': [{'startDate': start, 'endDate': end}],
                'dimensions': [{'name': 'newVsReturning'}],
                'metrics': [{'name': 'sessions'}],
                'dimensionFilter': dim_filter,
                'limit': 3,
            }
            rnvr = _post(url, headers=headers, json=nvr_body)
            if rnvr.ok:
                for row in rnvr.json().get('rows', []):
                    k = row['dimensionValues'][0]['value']  # 'new' or 'returning'
                    nvr[k] = int(float(row['metricValues'][0]['value']))

        return {
            'key':            section['key'],
            'label':          section['label'],
            'parent':         section.get('parent'),
            'views':          views,
            'engagedSessions': eng_sessions,
            'engagementRate': eng_rate,
            'avgDuration':    duration,
            'keyEvents':      key_events,
            'topPages':       top_pages,
            'channels':       channels,
            'geo':            geo,
            'newVsReturning': nvr,
            'monthly':        monthly,
            'prevKpis':       prev_kpis,
        }

    # Run all sections in parallel
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futures = {ex.submit(run_section, s): s for s in _SITE_SECTIONS}
        for fut in concurrent.futures.as_completed(futures):
            try:
                results.append(fut.result())
            except Exception:
                pass

    # Sort to match original section order
    order = {s['key']: i for i, s in enumerate(_SITE_SECTIONS)}
    results.sort(key=lambda x: order.get(x['key'], 99))

    data = {'sections': results}
    _cache_set(key, data, 1800)
    return jsonify(data)


# ─────────────────────────────────────────────────────────────────────────────
# Google Search Console
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/gsc')
def gsc():
    start, end = _date_range()
    key = f'gsc:{start}:{end}'
    cached = _cache_get(key)
    if cached: return jsonify(cached)
    # GSC requires at least 3 days lag; enforce minimum 28 day window for stable data
    headers = _google_headers()
    if not headers:
        return jsonify({'error': 'Google non connecté'})

    base_url = f'https://www.googleapis.com/webmasters/v3/sites/{requests.utils.quote(GSC_SITE, safe="")}/searchAnalytics/query'

    def query(body):
        r = _post(base_url, headers=headers, json=body)
        return r.json() if r.ok else {}

    # Main KPIs
    main = query({
        'startDate': start, 'endDate': end,
        'rowLimit': 1,
    })
    totals = main.get('rows', [{}])[0]
    clicks      = int(totals.get('clicks', 0))
    impressions = int(totals.get('impressions', 0))
    ctr         = round(totals.get('ctr', 0) * 100, 2)
    position    = round(totals.get('position', 0), 1)

    # Previous period
    days = (datetime.date.fromisoformat(end) - datetime.date.fromisoformat(start)).days
    prev_end   = datetime.date.fromisoformat(start) - datetime.timedelta(days=1)
    prev_start = prev_end - datetime.timedelta(days=days)
    prev_data  = query({'startDate': prev_start.isoformat(), 'endDate': prev_end.isoformat(), 'rowLimit': 1})
    prev_row   = prev_data.get('rows', [{}])[0]
    prev = {
        'clicks':      int(prev_row.get('clicks', 0)),
        'impressions': int(prev_row.get('impressions', 0)),
        'ctr':         round(prev_row.get('ctr', 0) * 100, 2),
        'avgPosition': round(prev_row.get('position', 0), 1),
    }
    deltas = {
        'clicks':      _delta(clicks,      prev['clicks']),
        'impressions': _delta(impressions, prev['impressions']),
        'ctr':         _delta(ctr,         prev['ctr']),
        'avgPosition': _delta(position,    prev['avgPosition']),
    }

    # Top queries
    q_data = query({
        'startDate': start, 'endDate': end,
        'dimensions': ['query'],
        'rowLimit': 25,
        'orderBy': [{'fieldName': 'clicks', 'sortOrder': 'DESCENDING'}],
    })
    top_queries = []
    for row in q_data.get('rows', []):
        top_queries.append({
            'query':       row['keys'][0],
            'clicks':      int(row.get('clicks', 0)),
            'impressions': int(row.get('impressions', 0)),
            'ctr':         round(row.get('ctr', 0) * 100, 2),
            'position':    round(row.get('position', 0), 1),
            'evolution':   None,
        })

    # Top pages
    p_data = query({
        'startDate': start, 'endDate': end,
        'dimensions': ['page'],
        'rowLimit': 25,
        'orderBy': [{'fieldName': 'clicks', 'sortOrder': 'DESCENDING'}],
    })
    top_pages = []
    for row in p_data.get('rows', []):
        top_pages.append({
            'page':        row['keys'][0],
            'clicks':      int(row.get('clicks', 0)),
            'impressions': int(row.get('impressions', 0)),
            'ctr':         round(row.get('ctr', 0) * 100, 2),
            'position':    round(row.get('position', 0), 1),
        })

    # Trend (daily clicks over period)
    trend_data = query({
        'startDate': start, 'endDate': end,
        'dimensions': ['date'],
        'rowLimit': 500,
        'orderBy': [{'fieldName': 'date', 'sortOrder': 'ASCENDING'}],
    })
    trend = [
        {'date': row['keys'][0], 'clicks': int(row.get('clicks', 0)), 'impressions': int(row.get('impressions', 0))}
        for row in trend_data.get('rows', [])
    ]

    # Opportunities: high impressions, low CTR, position 4-20
    opportunities = [
        {
            'page':        p['page'],
            'impressions': p['impressions'],
            'ctr':         p['ctr'],
            'position':    p['position'],
            'potential':   int(p['impressions'] * 0.05),  # est. clicks at 5% CTR
        }
        for p in top_pages
        if p['impressions'] > 500 and p['ctr'] < 3 and 4 <= p['position'] <= 20
    ]

    data = {
        'clicks':      clicks,
        'impressions': impressions,
        'ctr':         ctr,
        'avgPosition': position,
        'prev':        prev,
        'deltas':      deltas,
        'topQueries':  top_queries,
        'topPages':    top_pages,
        'trend':       trend,
        'opportunities': opportunities,
    }
    _cache_set(key, data, 900)
    return jsonify(data)


@app.route('/gsc/compare')
def gsc_compare():
    """Two-period GSC comparison: current period vs N-1 (90 days before)."""
    start, end = _date_range()
    key = f'gsc-cmp:{start}:{end}'
    cached = _cache_get(key)
    if cached: return jsonify(cached)
    headers = _google_headers()
    if not headers:
        return jsonify({'error': 'Google non connecté'})

    base_url = f'https://www.googleapis.com/webmasters/v3/sites/{requests.utils.quote(GSC_SITE, safe="")}/searchAnalytics/query'

    def query(body):
        r = _post(base_url, headers=headers, json=body)
        return r.json() if r.ok else {}

    days = (datetime.date.fromisoformat(end) - datetime.date.fromisoformat(start)).days
    # Previous period: same duration, ending 90 days before current start
    prev_end_dt   = datetime.date.fromisoformat(start) - datetime.timedelta(days=3)
    prev_start_dt = prev_end_dt - datetime.timedelta(days=days)
    p_start = prev_start_dt.isoformat()
    p_end   = prev_end_dt.isoformat()

    def build_period(s, e):
        # KPIs
        main = query({'startDate': s, 'endDate': e, 'rowLimit': 1})
        row = main.get('rows', [{}])[0]
        kpis = {
            'clicks':      int(row.get('clicks', 0)),
            'impressions': int(row.get('impressions', 0)),
            'ctr':         round(row.get('ctr', 0) * 100, 2),
            'avgPosition': round(row.get('position', 0), 1),
            'startDate':   s,
            'endDate':     e,
        }
        # Top queries
        q_data = query({
            'startDate': s, 'endDate': e,
            'dimensions': ['query'],
            'rowLimit': 15,
            'orderBy': [{'fieldName': 'clicks', 'sortOrder': 'DESCENDING'}],
        })
        queries = [{
            'query':       r2['keys'][0],
            'clicks':      int(r2.get('clicks', 0)),
            'impressions': int(r2.get('impressions', 0)),
            'ctr':         round(r2.get('ctr', 0) * 100, 2),
            'position':    round(r2.get('position', 0), 1),
        } for r2 in q_data.get('rows', [])]
        # Trend (daily clicks)
        t_data = query({
            'startDate': s, 'endDate': e,
            'dimensions': ['date'],
            'rowLimit': 500,
            'orderBy': [{'fieldName': 'date', 'sortOrder': 'ASCENDING'}],
        })
        trend = [
            {'date': r2['keys'][0], 'clicks': int(r2.get('clicks', 0)), 'impressions': int(r2.get('impressions', 0))}
            for r2 in t_data.get('rows', [])
        ]
        return {'kpis': kpis, 'topQueries': queries, 'trend': trend}

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        fut_curr = ex.submit(build_period, start, end)
        fut_prev = ex.submit(build_period, p_start, p_end)
        current  = fut_curr.result()
        previous = fut_prev.result()

    data = {'current': current, 'previous': previous}
    _cache_set(key, data, 900)
    return jsonify(data)


# ─────────────────────────────────────────────────────────────────────────────
# Facebook Ads
# ─────────────────────────────────────────────────────────────────────────────

def _fb_discover_accounts(token):
    """Retourne la liste {id, name} de tous les comptes pub accessibles via le token."""
    cache_key = 'fb-accounts-list'
    cached = _cache_get(cache_key)
    if cached:
        return cached.get('accounts', [])
    r = _get(f'{FB_GRAPH}/me/adaccounts', params={
        'access_token': token,
        'fields': 'id,name,account_status',
        'limit': 50,
    })
    if not r.ok:
        return []
    accounts = [
        {'id': a['id'], 'name': a.get('name', a['id'])}
        for a in r.json().get('data', [])
        if a.get('id')
    ]
    # Fallback : si l'API ne retourne rien, utiliser la liste statique
    if not accounts:
        accounts = [{'id': a, 'name': a.replace('act_', 'Compte ')} for a in FB_ACCOUNTS]
    _cache_set(cache_key, {'accounts': accounts}, 3600)
    return accounts


@app.route('/fb/accounts')
def fb_list_accounts():
    """Route de diagnostic — liste tous les comptes pub rattachés au token."""
    token = _fb_token()
    if not token:
        return jsonify({'error': 'Facebook non connecté — visiter /fb/auth'})
    # Forcer le refresh du cache
    _cache_set('fb-accounts-list', None, 0)
    accounts = _fb_discover_accounts(token)
    return jsonify({'accounts': accounts, 'count': len(accounts)})


@app.route('/fb')
def fb_ads():
    start, end = _date_range()
    key = f'fb:{start}:{end}'
    cached = _cache_get(key)
    if cached: return jsonify(cached)
    token = _fb_token()
    if not token:
        return jsonify({'error': 'Facebook non connecté — visiter /fb/auth'})

    # Découverte automatique des comptes rattachés à l'app
    accounts_list = _fb_discover_accounts(token)

    params = {
        'access_token': token,
        'time_range':   json.dumps({'since': start, 'until': end}),
        'fields':       'spend,impressions,clicks,actions,ctr,cpc,cpm',
        'level':        'account',
    }

    total = {
        'spend': 0, 'impressions': 0, 'clicks': 0, 'conversions': 0,
        'ctr_sum': 0.0, 'ctr_n': 0,
        'cpm_sum': 0.0, 'cpm_n': 0,
    }
    all_campaigns  = []
    accounts_data  = []

    for acct in accounts_list:
        account_id   = acct['id']
        account_name = acct['name']
        at = {'spend': 0, 'impressions': 0, 'clicks': 0, 'ctr': 0.0, 'cpc': 0.0, 'cpm': 0.0, 'conversions': 0}
        acct_campaigns = []

        # Totaux au niveau compte
        r = _get(f'{FB_GRAPH}/{account_id}/insights', params=params)
        if r.ok:
            rows = r.json().get('data', [])
            if rows:
                d = rows[0]
                at['spend']       = float(d.get('spend', 0))
                at['impressions'] = int(d.get('impressions', 0))
                at['clicks']      = int(d.get('clicks', 0))
                at['ctr']         = float(d.get('ctr', 0))
                at['cpc']         = float(d.get('cpc', 0))
                at['cpm']         = float(d.get('cpm', 0))
                for action in d.get('actions', []):
                    if action.get('action_type') == 'purchase':
                        at['conversions'] += float(action.get('value', 0))
                total['spend']       += at['spend']
                total['impressions'] += at['impressions']
                total['clicks']      += at['clicks']
                total['conversions'] += at['conversions']
                if at['ctr']: total['ctr_sum'] += at['ctr']; total['ctr_n'] += 1
                if at['cpm']: total['cpm_sum'] += at['cpm']; total['cpm_n'] += 1

        # Niveau campagne
        cp = {**params, 'level': 'campaign', 'fields': 'campaign_name,spend,impressions,actions'}
        rc = _get(f'{FB_GRAPH}/{account_id}/insights', params=cp)
        if rc.ok:
            for row in rc.json().get('data', []):
                rev   = sum(float(a.get('value', 0)) for a in row.get('actions', []) if a.get('action_type') == 'purchase')
                sp    = float(row.get('spend', 0))
                camp  = {
                    'name':        row.get('campaign_name', ''),
                    'spend':       round(sp, 2),
                    'impressions': int(row.get('impressions', 0)),
                    'roas':        round(rev / sp, 2) if sp else 0,
                    'account':     account_name,
                }
                acct_campaigns.append(camp)
                all_campaigns.append(camp)

        acct_spend   = round(at['spend'], 2)
        acct_rev     = at['conversions']
        some_impr_a  = sum(c['impressions'] for c in acct_campaigns if 'some' in c['name'].lower())
        other_impr_a = sum(c['impressions'] for c in acct_campaigns if 'some' not in c['name'].lower())
        accounts_data.append({
            'id':               account_id,
            'name':             account_name,
            'spend':            acct_spend,
            'impressions':      at['impressions'],
            'clicks':           at['clicks'],
            'ctr':              round(at['ctr'], 2),
            'cpc':              round(at['spend'] / at['clicks'], 2) if at['clicks'] else 0,
            'cpm':              round(at['cpm'], 2),
            'roas':             round(acct_rev / acct_spend, 2) if acct_spend else 0,
            'conversions':      round(acct_rev, 2),
            'someImpressions':  some_impr_a,
            'otherImpressions': other_impr_a,
            'topCampaigns':     sorted(acct_campaigns, key=lambda x: x['spend'], reverse=True),
        })

    spend   = round(total['spend'], 2)
    revenue = total['conversions']
    roas    = round(revenue / spend, 2) if spend else 0
    avg_ctr = round(total['ctr_sum'] / total['ctr_n'], 2) if total['ctr_n'] else 0
    avg_cpc = round(total['spend'] / total['clicks'], 2) if total['clicks'] else 0
    avg_cpm = round(total['cpm_sum'] / total['cpm_n'], 2) if total['cpm_n'] else 0

    some_impr  = sum(c['impressions'] for c in all_campaigns if 'some' in c['name'].lower())
    other_impr = sum(c['impressions'] for c in all_campaigns if 'some' not in c['name'].lower())

    data = {
        # Champs agrégés (compat descendante)
        'spend':            spend,
        'impressions':      total['impressions'],
        'someImpressions':  some_impr,
        'otherImpressions': other_impr,
        'clicks':           total['clicks'],
        'conversions':      round(revenue, 2),
        'ctr':              avg_ctr,
        'cpc':              avg_cpc,
        'cpm':              avg_cpm,
        'roas':             roas,
        'topCampaigns':     sorted(all_campaigns, key=lambda x: x['spend'],              reverse=True),
        'topByImpressions': sorted(all_campaigns, key=lambda x: x.get('impressions', 0), reverse=True)[:5],
        'topByRoas':        sorted(all_campaigns, key=lambda x: x.get('roas', 0),        reverse=True)[:5],
        # Détail par compte
        'accounts':         accounts_data,
    }
    _cache_set(key, data, 600)
    return jsonify(data)


def _fb_count_posts(page_id, token, start, end):
    """Nombre de publications de la page sur la période (API Graph), ou None en cas d'échec."""
    url, params, n = f'{FB_GRAPH}/{page_id}/posts', {
        'fields': 'id', 'since': start, 'until': end, 'limit': 100, 'access_token': token,
    }, 0
    for _ in range(20):  # 2 000 publications au plus
        try:
            r = _get(url, params=params)
        except Exception:
            return None
        if not r.ok:
            return None
        body = r.json()
        n += len(body.get('data', []))
        url = (body.get('paging') or {}).get('next')
        if not url:
            return n
        params = None  # l'URL « next » contient déjà tous les paramètres
    return n


@app.route('/fb/page')
def fb_page():
    start, end = _date_range()
    key = f'fb-page:{start}:{end}'
    cached = _cache_get(key)
    if cached: return jsonify(cached)
    token = _fb_token()  # peut être None — la route continue sans token

    pages_data = []
    all_posts  = []
    impressions_total  = 0
    engaged_total      = 0
    sm_errors    = []
    graph_errors = []

    # Nombre de publications par page : compté par l'API Graph (gratuit). Supermetrics (quota de lignes
    # partagé, une ligne par publication) ne sert plus qu'en secours, sans jeton Meta ou si Graph échoue.
    _SKIP = {'', 'Post ID', 'post_ID'}
    sm_key = f'fb-sm-posts:{start}:{end}'
    sm_posts_by_page = _cache_get(sm_key)
    if sm_posts_by_page is None:
        sm_posts_by_page = {}
        for pname, pid in FB_PAGES.items():
            n_graph = _fb_count_posts(pid, token, start, end) if token else None
            if n_graph is not None:
                sm_posts_by_page[pid] = n_graph
                continue
            rows_sm, schema_sm, err_sm = _supermetrics_query(
                'FB', pid,
                ['post_ID', 'post_reactions_total'],
                start, end,
                max_rows=1000,
                settings={'include_all_published_posts': 'true'},
            )
            if err_sm:
                sm_errors.append(f'{pname}: {err_sm}')
                sm_posts_by_page[pid] = 0
            else:
                sm_posts_by_page[pid] = len([r for r in (rows_sm or []) if r and str(r[0]) not in _SKIP])
        _cache_set(sm_key, sm_posts_by_page, 86400)  # 24 h

    for page_name, page_id in FB_PAGES.items():
        fans = 0
        ig_fans = 0
        if token:
            # Fan count + Instagram Business Account followers
            ri = _get(f'{FB_GRAPH}/{page_id}', params={'fields': 'fan_count,followers_count,instagram_business_account{followers_count}', 'access_token': token})
            if ri.ok:
                d = ri.json()
                fans = d.get('fan_count') or d.get('followers_count', 0)
                ig_acc = d.get('instagram_business_account') or {}
                ig_fans = ig_acc.get('followers_count', 0)
            else:
                graph_errors.append(f'{page_name} fans: HTTP {ri.status_code} {ri.text[:120]}')

            # Insights — chaque metric séparément pour isoler les échecs
            for metric, target in [
                ('page_impressions',   'impressions'),
                ('page_engaged_users', 'engaged'),
            ]:
                rin = _get(f'{FB_GRAPH}/{page_id}/insights', params={
                    'metric':       metric,
                    'period':       'day',
                    'since':        start,
                    'until':        end,
                    'access_token': token,
                })
                if rin.ok:
                    for md in rin.json().get('data', []):
                        val = sum(v.get('value', 0) for v in md.get('values', []))
                        if target == 'impressions':
                            impressions_total += val
                        elif target == 'engaged':
                            engaged_total += val
                else:
                    graph_errors.append(f'{page_name} insights/{metric}: HTTP {rin.status_code} {rin.text[:100]}')

            # Top posts (détail pour l'affichage)
            rp = _get(f'{FB_GRAPH}/{page_id}/posts', params={
                'fields':       'message,created_time,likes.summary(true),comments.summary(true)',
                'since':        start,
                'until':        end,
                'access_token': token,
                'limit':        25,
            })
            if rp.ok:
                for post in rp.json().get('data', []):
                    likes    = post.get('likes',    {}).get('summary', {}).get('total_count', 0)
                    comments = post.get('comments', {}).get('summary', {}).get('total_count', 0)
                    all_posts.append({
                        'page':       page_name,
                        'message':    (post.get('message') or '')[:80],
                        'likes':      likes,
                        'comments':   comments,
                        'engagement': likes + comments,
                    })
            else:
                graph_errors.append(f'{page_name} posts: HTTP {rp.status_code} {rp.text[:120]}')

        pages_data.append({'name': page_name, 'id': page_id, 'fans': fans,
                           'ig_fans': ig_fans,
                           'posts_count': sm_posts_by_page.get(page_id, 0)})

    all_posts.sort(key=lambda x: x['engagement'], reverse=True)

    data = {
        'pages':    pages_data,
        'totals':   {
            'impressions':       impressions_total,
            'engaged_users':     engaged_total,
        },
        'topPosts': all_posts[:10],
        'ytd':      {},
        '_debug': {
            'fb_token':     bool(token),
            'sm_errors':    sm_errors or None,
            'graph_errors': graph_errors or None,
        },
    }
    _cache_set(key, data, 900)
    return jsonify(data)


# ─────────────────────────────────────────────────────────────────────────────
# Brevo
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/brevo')
def brevo():
    if not BREVO_API_KEY:
        return jsonify({'error': 'BREVO_API_KEY manquante'})

    start, end = _date_range()
    key = 'brevo:recent'  # indépendant de la période — les campagnes sont triées par date d'envoi
    cached = _cache_get(key)
    if cached: return jsonify(cached)

    try:
        headers = {'api-key': BREVO_API_KEY, 'Accept': 'application/json'}
        BREVO_BASE = 'https://api.brevo.com/v3'

        # Verify API key is valid before proceeding
        try:
            rcheck = _get(f'{BREVO_BASE}/account', headers=headers)
        except Exception as e:
            return jsonify({'error': f'Brevo API injoignable : {e}'})
        if not rcheck.ok:
            try:
                detail = rcheck.json().get('message', rcheck.text[:200])
            except Exception:
                detail = rcheck.text[:200]
            return jsonify({'error': f'Brevo API inaccessible (HTTP {rcheck.status_code}): {detail}'})

        # Fetch last 200 sent campaigns — sans filtre de date (Brevo filtre par date de
        # création, pas d'envoi, ce qui cause des résultats vides si les campagnes ont
        # été créées en dehors de la fenêtre sélectionnée)
        MAX_CAMPAIGNS = 200
        campaigns = []
        offset = 0
        while len(campaigns) < MAX_CAMPAIGNS:
            try:
                rc = _get(f'{BREVO_BASE}/emailCampaigns', headers=headers, params={
                    'status': 'sent', 'limit': 50, 'offset': offset,
                    'sort': 'desc', 'statistics': 'globalStats',
                })
            except Exception:
                break
            if not rc.ok:
                break
            try:
                batch = rc.json().get('campaigns', [])
            except Exception:
                break
            for c in batch:
                stats = c.get('statistics', {})
                gs = stats.get('globalStats', {})
                # Brevo v3 uses 'uniqueViews' for opens — normalise to 'uniqueOpens'
                if 'uniqueOpens' not in gs and 'uniqueViews' in gs:
                    gs['uniqueOpens'] = gs['uniqueViews']
                campaigns.append({
                    'id':         c.get('id'),
                    'name':       c.get('name'),
                    'sentDate':   c.get('sentDate'),
                    'statistics': stats,
                })
            if len(batch) < 50:
                break
            offset += 50

        # Contact stats — liste #64 (membres ACL)
        LIST_ID = 64
        try:
            rl = _get(f'{BREVO_BASE}/contacts/lists/{LIST_ID}', headers=headers)
            list_data = rl.json() if rl.ok else {}
        except Exception:
            list_data = {}
        subscribed_64  = list_data.get('totalSubscribers', 0)
        blacklisted_64 = list_data.get('totalBlacklisted', 0)
        total_64       = subscribed_64 + blacklisted_64

        # Hard bounces — 6 derniers mois via smtp/statistics/globalStats
        today_str      = datetime.datetime.utcnow().strftime('%Y-%m-%d')
        six_months_ago = (datetime.datetime.utcnow() - datetime.timedelta(days=180)).strftime('%Y-%m-%d')
        try:
            rh = _get(f'{BREVO_BASE}/smtp/statistics/globalStats', headers=headers,
                      params={'startDate': six_months_ago, 'endDate': today_str})
            hard_bounces = rh.json().get('hardBounces', 0) if rh.ok else 0
        except Exception:
            hard_bounces = 0

        # Désinscriptions totales — cumul depuis 2015
        try:
            ru = _get(f'{BREVO_BASE}/smtp/statistics/globalStats', headers=headers,
                      params={'startDate': '2015-01-01', 'endDate': today_str})
            global_unsubscribed = ru.json().get('unsubscriptions', 0) if ru.ok else 0
        except Exception:
            global_unsubscribed = 0

        contact_stats = {
            'total':        total_64,
            'subscribed':   subscribed_64,
            'blacklisted':  blacklisted_64,
            'hardBounces':  hard_bounces,
            'unsubscribed': global_unsubscribed,
        }

        # Compute avgOpenRate from campaigns
        total_dlvr  = sum(c['statistics'].get('globalStats', {}).get('delivered', 0) for c in campaigns)
        total_opens = sum(
            c['statistics'].get('globalStats', {}).get('uniqueOpens', 0)
            or c['statistics'].get('globalStats', {}).get('uniqueViews', 0)
            for c in campaigns
        )
        avg_open_rate = round(total_opens / total_dlvr * 100, 1) if total_dlvr else 0

        data = {'campaigns': campaigns, 'contactStats': contact_stats, 'avgOpenRate': avg_open_rate}
        _cache_set(key, data, 600)
        return jsonify(data)

    except Exception as e:
        return jsonify({'error': f'Erreur interne Brevo: {str(e)}'})


# ─────────────────────────────────────────────────────────────────────────────
# Brevo — ACL Club  (cache en mémoire, refresh en arrière-plan)
# ─────────────────────────────────────────────────────────────────────────────

_CLUB_CACHE               = {'data': None, 'ts': 0.0}
_CLUB_CACHE_LOCK          = threading.Lock()
_CLUB_REFRESH_IN_PROGRESS = False
_CLUB_CACHE_TTL           = 3600  # 1 heure


def _brevo_club_refresh():
    """Calcule les données Brevo Club et met à jour le cache. Toujours exécuté en thread daemon."""
    global _CLUB_REFRESH_IN_PROGRESS
    try:
        with app.app_context():
            data = _brevo_club_compute()
        with _CLUB_CACHE_LOCK:
            _CLUB_CACHE['data'] = data
            _CLUB_CACHE['ts']   = time.time()
    except Exception as e:
        # Stocker l'erreur en cache avec TTL court (2 min) pour forcer un retry rapide
        with _CLUB_CACHE_LOCK:
            _CLUB_CACHE['data'] = {'error': f'Calcul Brevo Club échoué : {e}', '_computeFailed': True}
            _CLUB_CACHE['ts']   = time.time() - (_CLUB_CACHE_TTL - 120)
    finally:
        _CLUB_REFRESH_IN_PROGRESS = False


@app.route('/brevo/thematic-lists')
def brevo_thematic_lists():
    """Returns active subscriber counts for thematic newsletter lists (FR/DE/EN)."""
    key = 'brevo-thematic-lists'
    cached = _cache_get(key)
    if cached: return jsonify(cached)

    THEMATIC_IDS = {
        'motos':     {'fr': 198, 'de': 199, 'en': 200},
        'camping':   {'fr': 48,  'de': 51,  'en': 52},
        'velo':      {'fr': 12,  'de': 31,  'en': 21},
        'oldtimers': {'fr': 10,  'de': 33,  'en': 18},
        'voyages':   {'fr': 8,   'de': 30,  'en': 19},
        'sport':     {'fr': 75},
    }
    LABELS = {
        'motos': 'Motos', 'camping': 'Camping', 'velo': 'Vélo',
        'oldtimers': 'Oldtimers', 'voyages': 'Voyages', 'sport': 'Sport',
    }

    BREVO_BASE = 'https://api.brevo.com/v3'
    headers = {'api-key': BREVO_API_KEY, 'accept': 'application/json'}

    def fetch_list(list_id):
        try:
            r = requests.get(f'{BREVO_BASE}/contacts/lists/{list_id}',
                             headers=headers, timeout=8, verify=_VERIFY)
            if r.ok:
                data = r.json()
                return data.get('subscriberCount', data.get('totalSubscribers', 0))
        except Exception:
            pass
        return None

    # Collect all (theme, lang, list_id) triples
    tasks = [(theme, lang, lid) for theme, langs in THEMATIC_IDS.items()
             for lang, lid in langs.items()]

    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        future_map = {ex.submit(fetch_list, lid): (theme, lang) for theme, lang, lid in tasks}
        for fut, (theme, lang) in future_map.items():
            count = fut.result()
            if theme not in results:
                results[theme] = {'label': LABELS[theme]}
            results[theme][lang] = count if count is not None else 0

    # Compute totals
    for theme in results:
        results[theme]['total'] = sum(
            v for k, v in results[theme].items() if k in ('fr', 'de', 'en') and isinstance(v, int)
        )

    _cache_set(key, results, 3600)
    return jsonify(results)


@app.route('/brevo/club')
def brevo_club():
    global _CLUB_REFRESH_IN_PROGRESS
    if not BREVO_API_KEY:
        return jsonify({'error': 'BREVO_API_KEY manquante'})

    now = time.time()
    with _CLUB_CACHE_LOCK:
        cached_data = _CLUB_CACHE['data']
        cached_ts   = _CLUB_CACHE['ts']

    # Cache frais → réponse immédiate
    if cached_data and (now - cached_ts) < _CLUB_CACHE_TTL:
        return jsonify({**cached_data, '_cached': True, '_cacheAge': int(now - cached_ts)})

    # Pas encore de cache → déclenche le calcul en arrière-plan et retourne 202
    if not cached_data:
        if not _CLUB_REFRESH_IN_PROGRESS:
            _CLUB_REFRESH_IN_PROGRESS = True
            threading.Thread(target=_brevo_club_refresh, daemon=True).start()
        return jsonify({'_loading': True,
                        'message': 'Données en cours de chargement — recharger dans 60 s'}), 202

    # Cache périmé → sert les données existantes et lance un refresh silencieux
    if not _CLUB_REFRESH_IN_PROGRESS:
        _CLUB_REFRESH_IN_PROGRESS = True
        threading.Thread(target=_brevo_club_refresh, daemon=True).start()
    return jsonify({**cached_data, '_cached': True,
                    '_cacheAge': int(now - cached_ts), '_stale': True})


def _brevo_club_compute():
    BREVO_BASE       = 'https://api.brevo.com/v3'
    EXCLUDED_DOMAINS = {'acl.lu', 'epic.net'}
    EXCLUDED_EMAILS  = {'pierreyvesmeert@gmail.com', 'conrardykim@gmail.com'}
    headers          = {'api-key': BREVO_API_KEY, 'Accept': 'application/json'}

    now           = datetime.datetime.utcnow()
    current_month = now.strftime('%Y-%m')
    current_year  = now.strftime('%Y')
    ytd_start     = f'{current_year}-01-01'
    today         = now.strftime('%Y-%m-%d')

    def is_excluded(email):
        e = email.lower().strip()
        return e.split('@')[-1] in EXCLUDED_DOMAINS or e in EXCLUDED_EMAILS

    def offer_from_name(tpl_name):
        n = re.sub(r'^CLUB_', '', tpl_name, flags=re.IGNORECASE)
        n = re.sub(r'_(?:Membre|Partner).*$', '', n, flags=re.IGNORECASE)
        for m in ('janvier','fevrier','mars','avril','mai','juin',
                  'juillet','aout','septembre','octobre','novembre','decembre'):
            n = re.sub(rf'_{m}$', '', n, flags=re.IGNORECASE)
        return n.strip('_ ') or tpl_name

    # 1. Discover CLUB_*_Membre_* templates (active + inactive)
    templates_by_offer = {}
    offset = 0
    try:
        while True:
            rc = _get(f'{BREVO_BASE}/smtp/templates', headers=headers,
                      params={'limit': 50, 'offset': offset})
            if not rc.ok:
                break
            batch = rc.json().get('templates', [])
            if not batch:
                break
            for t in batch:
                n = t.get('name', '')
                if (re.match(r'^CLUB_', n)
                        and re.search(r'_Membre', n, re.IGNORECASE)
                        and 'TEST' not in n.upper()):
                    offer = offer_from_name(n)
                    templates_by_offer.setdefault(offer, []).append(t['id'])
            if len(batch) < 50:
                break
            offset += 50
    except Exception:
        pass

    all_tids     = [tid for tids in templates_by_offer.values() for tid in tids]
    tid_to_offer = {tid: offer
                    for offer, tids in templates_by_offer.items()
                    for tid in tids}

    # 2. Date chunks (Brevo max 30 days per query)
    def date_chunks(start_str, end_str, chunk=28):
        s = datetime.datetime.strptime(start_str, '%Y-%m-%d').date()
        e = datetime.datetime.strptime(end_str,   '%Y-%m-%d').date()
        out = []
        cur = s
        while cur <= e:
            out.append((str(cur), str(min(cur + datetime.timedelta(days=chunk - 1), e))))
            cur += datetime.timedelta(days=chunk)
        return out

    chunks = date_chunks(ytd_start, today)

    # 3a. Reach — /smtp/emails per (templateId, chunk)
    def fetch_reach(args):
        tid, cs, ce = args
        results, off = [], 0
        try:
            while True:
                r = _get(f'{BREVO_BASE}/smtp/emails', headers=headers, params={
                    'templateId': tid, 'startDate': cs, 'endDate': ce,
                    'limit': 500, 'offset': off, 'sort': 'desc',
                })
                if not r.ok:
                    break
                batch = r.json().get('transactionalEmails', [])
                if not batch:
                    break
                results.extend(batch)
                if len(batch) < 500:
                    break
                off += 500
        except Exception:
            pass
        return tid, results

    # 3a-only: fetch reach first (serial per batch of 20)
    reach_tasks     = [(tid, cs, ce) for tid in all_tids for cs, ce in chunks]
    template_reach  = {tid: [] for tid in all_tids}

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for tid, emails in ex.map(fetch_reach, reach_tasks):
            template_reach[tid].extend(emails)

    # 3b. Open events via /smtp/statistics/events?templateId=X&event=uniqueOpened
    active_tids = [tid for tid in all_tids if template_reach[tid]]

    def fetch_open_events(args):
        tid, cs, ce = args
        results, off = [], 0
        try:
            while True:
                r = _get(f'{BREVO_BASE}/smtp/statistics/events', headers=headers,
                         params={'templateId': tid, 'startDate': cs, 'endDate': ce,
                                 'event': 'uniqueOpened', 'limit': 500, 'offset': off,
                                 'sort': 'desc'})
                if not r.ok:
                    break
                batch = r.json().get('events', [])
                if not batch:
                    break
                results.extend(batch)
                if len(batch) < 500:
                    break
                off += 500
        except Exception:
            pass
        return tid, results

    events_tasks   = [(tid, cs, ce) for tid in active_tids for cs, ce in chunks]
    template_events = {tid: [] for tid in active_tids}

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for tid, evts in ex.map(fetch_open_events, events_tasks):
            template_events[tid].extend(evts)

    # 4. Aggregate
    offers_data   = {}
    reach_ytd_g   = set()
    reach_month_g = set()
    leads_ytd_g   = set()
    leads_month_g = set()

    for tid in all_tids:
        offer = tid_to_offer[tid]
        if offer not in offers_data:
            offers_data[offer] = {'reach_ytd': set(), 'reach_month': set(),
                                  'leads_ytd': set(), 'leads_month': set()}
        od = offers_data[offer]

        for e in template_reach[tid]:
            email = (e.get('email') or '').lower().strip()
            if not email or is_excluded(email):
                continue
            date = (e.get('date') or '')[:7]
            reach_ytd_g.add(email);  od['reach_ytd'].add(email)
            if date == current_month:
                reach_month_g.add(email); od['reach_month'].add(email)

    for tid in active_tids:
        offer = tid_to_offer.get(tid)
        if not offer:
            continue
        if offer not in offers_data:
            offers_data[offer] = {'reach_ytd': set(), 'reach_month': set(),
                                  'leads_ytd': set(), 'leads_month': set()}
        od = offers_data[offer]
        for ev in template_events[tid]:
            email_addr = (ev.get('email') or '').lower().strip()
            if not email_addr or is_excluded(email_addr):
                continue
            date = (ev.get('date') or '')[:7]
            leads_ytd_g.add(email_addr);  od['leads_ytd'].add(email_addr)
            if date == current_month:
                leads_month_g.add(email_addr); od['leads_month'].add(email_addr)

    offers_list = sorted([
        {
            'name':        offer,
            'reachYtd':    len(d['reach_ytd']),
            'reachMonth':  len(d['reach_month']),
            'leadsYtd':    len(d['leads_ytd']),
            'leadsMonth':  len(d['leads_month']),
            'leadRateYtd': round(len(d['leads_ytd']) / len(d['reach_ytd']) * 100, 1)
                           if d['reach_ytd'] else 0,
        }
        for offer, d in offers_data.items()
    ], key=lambda x: x['leadsYtd'], reverse=True)

    return {
        'offers':       offers_list,
        'leadsMonth':   len(leads_month_g),
        'leadsYtd':     len(leads_ytd_g),
        'reachMonth':   len(reach_month_g),
        'reachYtd':     len(reach_ytd_g),
        'currentMonth': current_month,
        'currentYear':  current_year,
        'note': (
            'Source : templates Brevo CLUB_*_Membre_*. '
            'Adresses @acl.lu, @epic.net et adresses de test exclues. '
            'Déduplication exacte par email.'
        ),
        '_debug': {
            'templateCount':    len(all_tids),
            'offerCount':       len(templates_by_offer),
            'chunksCount':      len(chunks),
            'totalReach':       sum(len(v) for v in template_reach.values()),
            'activeTemplates':  len(active_tids),
            'totalOpenEvents':  sum(len(v) for v in template_events.values()),
        },
    }


# ─────────────────────────────────────────────────────────────────────────────
# YouTube
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/youtube')
def youtube():
    start, end = _date_range()
    key = f'youtube:{start}:{end}'
    cached = _cache_get(key)
    if cached: return jsonify(cached)
    headers = _google_headers()
    if not headers:
        return jsonify({'error': 'Google non connecté'})

    YT_BASE = 'https://www.googleapis.com/youtube/v3'

    # Channel stats
    rc = _get(f'{YT_BASE}/channels', headers=headers, params={
        'part': 'statistics', 'id': YT_CHANNEL_ID,
    })
    if not rc.ok:
        return jsonify({'error': rc.text[:200]})

    items = rc.json().get('items', [])
    if not items:
        return jsonify({'error': 'Canal YouTube introuvable'})

    stats = items[0].get('statistics', {})
    subscribers  = int(stats.get('subscriberCount', 0))
    total_views  = int(stats.get('viewCount', 0))
    video_count  = int(stats.get('videoCount', 0))

    # Recent videos
    rv = _get(f'{YT_BASE}/search', headers=headers, params={
        'part':       'snippet',
        'channelId':  YT_CHANNEL_ID,
        'order':      'date',
        'publishedAfter': start + 'T00:00:00Z',
        'maxResults': 20,
        'type':       'video',
    })
    videos = []
    period_videos = 0
    if rv.ok:
        video_ids = [i['id']['videoId'] for i in rv.json().get('items', []) if i.get('id', {}).get('videoId')]
        period_videos = len(video_ids)
        if video_ids:
            rs = _get(f'{YT_BASE}/videos', headers=headers, params={
                'part': 'snippet,statistics',
                'id':   ','.join(video_ids),
            })
            if rs.ok:
                for item in rs.json().get('items', []):
                    sn = item.get('snippet', {})
                    st = item.get('statistics', {})
                    videos.append({
                        'title':    sn.get('title', ''),
                        'date':     sn.get('publishedAt', '')[:10],
                        'views':    int(st.get('viewCount', 0)),
                        'likes':    int(st.get('likeCount', 0)),
                        'comments': int(st.get('commentCount', 0)),
                    })

    data = {
        'subscribers':  subscribers,
        'totalViews':   total_views,
        'videoCount':   video_count,
        'periodVideos': period_videos,
        'topVideos':    sorted(videos, key=lambda x: x['views'], reverse=True),
    }
    _cache_set(key, data, 900)
    return jsonify(data)


# Buffer
# ─────────────────────────────────────────────────────────────────────────────

BUFFER_GQL = 'https://api.buffer.com/graphql'

def _buffer_gql(query, variables=None):
    """Run a GraphQL query against Buffer. Returns (data_dict, error_str)."""
    if not BUFFER_API_KEY:
        return None, 'BUFFER_API_KEY manquante'
    try:
        r = requests.post(
            BUFFER_GQL,
            headers={'Authorization': f'Bearer {BUFFER_API_KEY}', 'Content-Type': 'application/json'},
            json={'query': query, 'variables': variables or {}},
            verify=_VERIFY,
            timeout=15,
        )
    except Exception as e:
        return None, f'Réseau : {e}'
    if not r.ok:
        return None, f'HTTP {r.status_code} : {r.text[:300]}'
    body = r.json()
    if 'errors' in body:
        msgs = [e.get('message','?') for e in body['errors']]
        return None, 'GraphQL errors : ' + ' | '.join(msgs)
    return body.get('data'), None


@app.route('/buffer/debug')
@require_internal_token
def buffer_debug():
    """Diagnostic : récupère l'account + introspecte PostsFiltersInput/PostStatus."""
    if not BUFFER_API_KEY:
        return jsonify({'error': 'BUFFER_API_KEY manquante'})

    queries = {
        'type_Asset': '{ __type(name:"Asset") { fields { name type { name kind ofType { name kind } } } } }',
        'type_ImageAsset': '{ __type(name:"ImageAsset") { fields { name type { name kind ofType { name kind } } } } }',
        'type_VideoAsset': '{ __type(name:"VideoAsset") { fields { name type { name kind ofType { name kind } } } } }',
    }

    results = {}
    for label, q in queries.items():
        data, err = _buffer_gql(q)
        results[label] = {'data': data, 'error': err}

    return jsonify(results)


@app.route('/buffer')
def buffer_planning():
    if not BUFFER_API_KEY:
        return jsonify({'error': 'BUFFER_API_KEY manquante'})

    cached = _cache_get('buffer_main')
    if cached:
        return jsonify(cached)

    # ── Step 1 : récupérer l'organizationId ──────────────────────────────────
    if BUFFER_ORG_ID:
        org_id = BUFFER_ORG_ID
    else:
        d_account, e_account = _buffer_gql('{ account { organizations { id } } }')
        if e_account or not d_account:
            err = e_account or 'Impossible de récupérer le compte Buffer'
            _cache_set('buffer_main', {'error': err}, 60)
            return jsonify({'error': err})

        orgs = (d_account.get('account') or {}).get('organizations', [])
        org_id = orgs[0].get('id', '') if orgs else ''
        if not org_id:
            err = 'organizationId introuvable dans le compte Buffer'
            _cache_set('buffer_main', {'error': err}, 60)
            return jsonify({'error': err})

    # ── Step 2 : channels + posts en parallèle ────────────────────────────────
    # Inline string (org_id vient de l'API Buffer, pas de l'utilisateur)
    oid = org_id
    Q_CHANNELS  = ('{ channels(input:{organizationId:"%s"})'
                   '{ id name service avatar isDisconnected displayName } }') % oid
    Q_SCHEDULED = ('{ posts(input:{organizationId:"%s",filter:{status:[scheduled]}})'
                   '{ edges { node { id text dueAt status'
                   '  channel{id name displayName service} assets{__typename} } } } }') % oid
    Q_SENT      = ('{ posts(input:{organizationId:"%s",filter:{status:[sent]}})'
                   '{ edges { node { id text dueAt sentAt status'
                   '  channel{id name displayName service} } } } }') % oid

    _api_errors = []

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            fc  = ex.submit(_buffer_gql, Q_CHANNELS)
            fs  = ex.submit(_buffer_gql, Q_SCHEDULED)
            fse = ex.submit(_buffer_gql, Q_SENT)
            d_channels,  e_ch = fc.result()
            d_scheduled, e_sc = fs.result()
            d_sent,      e_se = fse.result()
    except Exception as e:
        return jsonify({'error': str(e)}), 503

    for e in [e_ch, e_sc, e_se]:
        if e:
            _api_errors.append(e)

    if _api_errors and not d_channels and not d_scheduled:
        _cache_set('buffer_main', {'error': _api_errors[0]}, 60)
        return jsonify({'error': _api_errors[0]})

    def _norm_post(node):
        ch = node.get('channel') or {}
        return {
            'id':           node.get('id', ''),
            'text':         node.get('text', ''),
            'due_at':       node.get('dueAt') or node.get('sentAt') or '',
            'status':       node.get('status', ''),
            'channel_id':   ch.get('id', ''),
            'channel_name': ch.get('displayName') or ch.get('name') or '',
            'service':      ch.get('service', '').lower(),
            'has_media':    len(node.get('assets') or []) > 0,
        }

    channels = []
    if d_channels:
        for ch in d_channels.get('channels') or []:
            if not ch.get('isDisconnected'):
                channels.append({
                    'id':      ch.get('id', ''),
                    'name':    ch.get('displayName') or ch.get('name') or '',
                    'service': ch.get('service', '').lower(),
                    'avatar':  ch.get('avatar', ''),
                })

    def _extract_posts(data_node):
        posts = []
        for edge in (data_node.get('posts') or {}).get('edges') or []:
            node = edge.get('node') or {}
            if node:
                posts.append(_norm_post(node))
        return posts

    scheduled = sorted(_extract_posts(d_scheduled or {}), key=lambda x: x['due_at'])
    sent      = sorted(_extract_posts(d_sent      or {}), key=lambda x: x['due_at'], reverse=True)

    # ── Stats ─────────────────────────────────────────────────────────────────
    now        = datetime.datetime.utcnow()
    week_start = now - datetime.timedelta(days=now.weekday())
    week_end   = week_start + datetime.timedelta(days=7)

    def _in_week(iso):
        try:
            dt = datetime.datetime.fromisoformat(iso.replace('Z', '+00:00')).replace(tzinfo=None)
            return week_start <= dt < week_end
        except Exception:
            return False

    this_week = [p for p in scheduled if _in_week(p['due_at'])]
    next_post = scheduled[0] if scheduled else None

    data = {
        'channels':    channels,
        'scheduled':   scheduled,
        'sent':        sent,
        'this_week':   this_week,
        '_api_errors': _api_errors,
        'stats': {
            'scheduled_count':   len(scheduled),
            'active_channels':   len(channels),
            'this_week_count':   len(this_week),
            'next_post_at':      next_post['due_at']       if next_post else None,
            'next_post_channel': next_post['channel_name'] if next_post else None,
            'next_post_service': next_post['service']      if next_post else None,
        },
    }
    _cache_set('buffer_main', data, 300)
    return jsonify(data)


# ─────────────────────────────────────────────────────────────────────────────
# Supermetrics helpers
# ─────────────────────────────────────────────────────────────────────────────

SUPERMETRICS_QUERY_URL  = 'https://api.supermetrics.com/enterprise/v2/query/data/json'
SUPERMETRICS_LI_ACCOUNT = '10097790'  # ACL - Automobile Club du Luxembourg
SUPERMETRICS_FA_ACCOUNT = 'act_1192620784140333'  # ACL — compte publicitaire Meta Ads


# ── Quota Supermetrics : 50 000 lignes API par mois, partagées avec le portail partenaires ──
# Chaque ligne renvoyée est décomptée. Toutes les requêtes passent donc par :
#  - un cache mémoire + disque (SM_CACHE_DIR), qui survit aux déploiements si ce dossier est un volume ;
#  - une seule requête à la fois pour une même question (les appels simultanés attendent le résultat) ;
#  - un arrêt de 3 h dès que Supermetrics signale le quota dépassé (inutile d'insister).
# SM_CACHE_DIR : à pointer sur un volume Railway pour garder le cache entre les déploiements
_SM_CACHE_DIR      = os.environ.get('SM_CACHE_DIR') or os.path.join(DATA_DIR, 'sm-cache')
_SM_TTL_RECENT     = 6 * 3600         # période qui touche les 3 derniers jours : chiffres encore mouvants
_SM_TTL_PAST       = 7 * 24 * 3600    # période terminée : chiffres stables
_SM_QUOTA_PAUSE    = 3 * 3600
_SM_MEM            = {}               # clé -> {'ts', 'ttl', 'rows', 'schema'}
_SM_LOCKS          = {}
_SM_LOCKS_LOCK     = threading.Lock()
_SM_STATE          = {'paused_until': 0.0, 'pause_reason': ''}
_SM_STATS          = {'hits': 0, 'misses': 0, 'rows': 0, 'errors': 0}


def _sm_ttl(end_date):
    try:
        end = datetime.date.fromisoformat(str(end_date)[:10])
    except ValueError:
        return _SM_TTL_RECENT
    return _SM_TTL_PAST if end < datetime.date.today() - datetime.timedelta(days=3) else _SM_TTL_RECENT


def _sm_cache_read(key):
    e = _SM_MEM.get(key)
    if e is None:
        try:
            with open(os.path.join(_SM_CACHE_DIR, key + '.json')) as f:
                e = json.load(f)
            _SM_MEM[key] = e
        except (OSError, ValueError):
            return None
    if time.time() - e.get('ts', 0) < e.get('ttl', 0):
        return e
    return None


def _sm_cache_write(key, rows, schema, ttl):
    e = {'ts': time.time(), 'ttl': ttl, 'rows': rows, 'schema': schema}
    _SM_MEM[key] = e
    try:
        os.makedirs(_SM_CACHE_DIR, exist_ok=True)
        tmp = os.path.join(_SM_CACHE_DIR, key + '.tmp')
        with open(tmp, 'w') as f:
            json.dump(e, f)
        os.replace(tmp, os.path.join(_SM_CACHE_DIR, key + '.json'))
        # Ménage : fichiers expirés depuis plus d'un jour
        limit = time.time() - _SM_TTL_PAST - 86400
        for name in os.listdir(_SM_CACHE_DIR):
            p = os.path.join(_SM_CACHE_DIR, name)
            if os.path.getmtime(p) < limit:
                os.remove(p)
    except OSError:
        pass


def _sm_is_quota_error(msg):
    m = (msg or '').lower()
    return 'quota' in m or 'http 429' in m


def _supermetrics_query(ds_id, ds_accounts, fields, start_date, end_date, max_rows=500, report_type=None, settings=None):
    """Requête Supermetrics avec cache (voir plus haut).

    Returns (rows, schema, error_msg).  rows is a list of lists; schema a list of field IDs.
    On failure rows and schema are None and error_msg is set.
    """
    if not SUPERMETRICS_API_KEY:
        return None, None, 'SUPERMETRICS_API_KEY manquant — ajouter la variable sur Railway'

    accounts = [ds_accounts] if isinstance(ds_accounts, str) else list(ds_accounts)
    query = {
        'ds_id':           ds_id,
        'ds_accounts':     accounts,
        'fields':          fields,
        'date_range_type': 'custom',
        'start_date':      start_date,
        'end_date':        end_date,
        'max_rows':        max_rows,
        'sync_timeout':    60,
    }
    if report_type is not None:
        query['report_type'] = str(report_type)
    if settings:
        query.update(settings)

    key = hashlib.sha256(json.dumps(query, sort_keys=True).encode()).hexdigest()[:32]
    hit = _sm_cache_read(key)
    if hit:
        _SM_STATS['hits'] += 1
        return hit['rows'], hit['schema'], None

    with _SM_LOCKS_LOCK:
        lock = _SM_LOCKS.setdefault(key, threading.Lock())
    with lock:
        # Un autre appel identique a peut-être rempli le cache pendant l'attente
        hit = _sm_cache_read(key)
        if hit:
            _SM_STATS['hits'] += 1
            return hit['rows'], hit['schema'], None
        if time.time() < _SM_STATE['paused_until']:
            return None, None, f"Supermetrics en pause (quota) : {_SM_STATE['pause_reason']}"
        _SM_STATS['misses'] += 1
        rows, schema, err = _supermetrics_fetch(query, fields)
        if err:
            _SM_STATS['errors'] += 1
            if _sm_is_quota_error(err):
                _SM_STATE.update(paused_until=time.time() + _SM_QUOTA_PAUSE, pause_reason=err[:200])
            return None, None, err
        _SM_STATS['rows'] += len(rows or [])
        _sm_cache_write(key, rows, schema, _sm_ttl(end_date))
        return rows, schema, None


@app.route('/supermetrics/usage')
@require_internal_token
def supermetrics_usage():
    """Depuis le dernier démarrage : requêtes servies par le cache, envoyées, lignes reçues, pause quota."""
    paused = _SM_STATE['paused_until'] > time.time()
    return jsonify({**_SM_STATS, 'cacheDir': _SM_CACHE_DIR, 'paused': paused,
                    'pauseReason': _SM_STATE['pause_reason'] if paused else None})


def _supermetrics_fetch(query, fields):
    # Clé en en-tête (et non dans l'URL, qui finit dans les journaux)
    try:
        r = _get(SUPERMETRICS_QUERY_URL, params={'json': json.dumps(query)},
                 headers={'Authorization': f'Bearer {SUPERMETRICS_API_KEY}'}, timeout=90)
    except Exception as exc:
        return None, None, f'Supermetrics request error: {exc}'

    if not r.ok:
        return None, None, f'Supermetrics HTTP {r.status_code}: {r.text[:300]}'

    try:
        body = r.json()
    except Exception:
        return None, None, f'Supermetrics response non-JSON: {r.text[:200]}'

    if not isinstance(body, dict):
        return None, None, f'Supermetrics unexpected body type: {type(body).__name__}: {str(body)[:200]}'

    if body.get('error') or body.get('message'):
        msg = body.get('error') or body.get('message')
        return None, None, f'Supermetrics API error: {msg}'

    rows   = body.get('data', [])
    raw_sc = body.get('schema', fields)
    schema = [s.get('id', s) if isinstance(s, dict) else s for s in raw_sc]
    return rows, schema, None


def _sm_rows_to_dicts(rows, schema):
    """Convert Supermetrics [row, ...] + schema into list of dicts."""
    return [dict(zip(schema, row)) for row in (rows or [])]


def _n(v, default=0.0):
    """Safely cast a Supermetrics value (often a string) to float."""
    if v is None or v == '':
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default




# Quota Supermetrics (lignes/mois) : on limite la consommation via
#  - un cache long (les stats LinkedIn Pages changent au plus 1x/jour),
#  - un cache séparé pour les blocs peu volatils (total abonnés, démographie),
#  - l'arrêt des requêtes dès qu'un 429 (quota dépassé) est reçu,
#  - un fallback sur la dernière réponse valide si Supermetrics est indisponible.
_LI_TTL_MAIN   = 6 * 3600     # perf / abonnés / posts (par période)
_LI_TTL_STATIC = 24 * 3600    # total abonnés + démographie (indépendants de la période)
_LI_LAST_GOOD  = {}           # key -> dernière réponse sans erreur (secours)
_LI_POST_ROWS  = 50           # était 200


def _li_static_query(name, acc, fields, start, end, **kw):
    """Requête Supermetrics mise en cache 24 h (hors période). Retourne (rows, schema, err)."""
    ck = f'linkedin-static:{name}'
    with _API_CACHE_LOCK:
        e = _API_CACHE.get(ck)
    if e and time.time() - e['ts'] < e['ttl']:
        return e['data']['rows'], e['data']['schema'], None
    rows, sc, err = _supermetrics_query('LIP', acc, fields, start, end, **kw)
    if not err:
        _cache_set(ck, {'rows': rows, 'schema': sc}, _LI_TTL_STATIC)
    return rows, sc, err


@app.route('/supermetrics/linkedin')
def supermetrics_linkedin():
    """LinkedIn Pages analytics via Supermetrics (account 10097790 — ACL)."""
    try:
        return _supermetrics_linkedin_impl()
    except Exception as exc:
        import traceback
        return jsonify({'error': str(exc), '_traceback': traceback.format_exc()}), 500


def _supermetrics_linkedin_impl():
    start, end = _date_range()
    if not SUPERMETRICS_API_KEY:
        return jsonify({'error': 'SUPERMETRICS_API_KEY manquant — ajouter la variable sur Railway'}), 503
    key = f'linkedin:{start}:{end}'
    cached = _cache_get(key)
    if cached: return jsonify(cached)

    acc = SUPERMETRICS_LI_ACCOUNT

    sm_errors = []  # capture les erreurs Supermetrics pour diagnostic

    # ── 1. Performance par date (share_statistics, report_type 6) ────────────
    perf_fields = ['date', 'page_impressions', 'page_clicks', 'page_engagements',
                   'page_engagement_rate', 'page_likes', 'page_comments', 'page_shares']
    rows1, sc1, err1 = _supermetrics_query('LIP', acc, perf_fields, start, end)
    if err1: sm_errors.append(f'perf: {err1}')
    quota_hit = bool(err1 and ('429' in err1 or 'QUOTA' in err1.upper()))
    if quota_hit:
        # Quota dépassé : inutile d'enchaîner 5 requêtes vouées à l'échec.
        stale = _LI_LAST_GOOD.get(key) or next(iter(_LI_LAST_GOOD.values()), None)
        if stale:
            return jsonify({**stale, '_stale': True, '_debug_errors': sm_errors})
        return jsonify({'error': 'Quota Supermetrics dépassé (API_ROW_QUOTA_EXCEEDED) — aucune donnée en cache', '_debug_errors': sm_errors}), 503
    # Filter header rows (Supermetrics sometimes includes a row with field names as values)
    items1 = [r for r in _sm_rows_to_dicts(rows1, sc1 or perf_fields)
              if r.get('date', '') not in ('', 'date', 'Date')]

    trend = [{'date': r.get('date', ''),
              'impressions': _n(r.get('page_impressions')),
              'engagements': _n(r.get('page_engagements'))} for r in items1]

    def _sum(key): return sum(_n(r.get(key)) for r in items1)
    avg_er = (sum(_n(r.get('page_engagement_rate')) for r in items1) / len(items1)) if items1 else 0

    # ── 2. Croissance abonnés par date (follower_statistics, report_type 4) ──
    fol_fields = ['date', 'followers_gain_total', 'followers_gain_organic', 'followers_gain_paid']
    rows2, sc2, err2 = _supermetrics_query('LIP', acc, fol_fields, start, end)
    if err2: sm_errors.append(f'followers: {err2}')
    items2 = [r for r in _sm_rows_to_dicts(rows2, sc2 or fol_fields)
              if r.get('date', '') not in ('', 'date', 'Date')]

    new_followers = sum(_n(r.get('followers_gain_total')) for r in items2)
    gain_by_date  = {r.get('date', ''): _n(r.get('followers_gain_total')) for r in items2}
    for t in trend:
        t['newFollowers'] = gain_by_date.get(t['date'], 0)

    # ── 3. Total abonnés (company_statistics, report_type 3) ─────────────────
    rows3, sc3, err3 = _li_static_query('follower_count', acc, ['follower_count'], start, end, max_rows=1)
    if err3: sm_errors.append(f'follower_count: {err3}')
    items3 = _sm_rows_to_dicts(rows3, sc3 or ['follower_count'])
    follower_count = int(_n(items3[-1].get('follower_count'))) if items3 else 0

    # ── 4. Top posts (update_details, report_type 10) ─────────────────────────
    post_fields = ['update_title', 'update_share_comment', 'update_url',
                   'update_share_media_category', 'page_impressions', 'page_clicks',
                   'page_likes', 'page_comments', 'page_shares', 'page_engagement_rate']
    rows4, sc4, err4 = _supermetrics_query('LIP', acc, post_fields, start, end, max_rows=_LI_POST_ROWS)
    if err4: sm_errors.append(f'posts: {err4}')
    _PLACEHOLDER_URLS = {'Update URL', 'update url', ''}
    items4 = [r for r in _sm_rows_to_dicts(rows4, sc4 or post_fields)
              if r.get('update_url', '') not in _PLACEHOLDER_URLS
              and r.get('update_title', '') not in ('Update title', 'update_title', '')]

    posts = [{
        'title':          (r.get('update_title') or r.get('update_share_comment', ''))[:80],
        'text':           (r.get('update_share_comment') or '')[:120],
        'url':            r.get('update_url', ''),
        'mediaCategory':  r.get('update_share_media_category', ''),
        'impressions':    _n(r.get('page_impressions')),
        'clicks':         _n(r.get('page_clicks')),
        'likes':          _n(r.get('page_likes')),
        'comments':       _n(r.get('page_comments')),
        'shares':         _n(r.get('page_shares')),
        'engagementRate': round(_n(r.get('page_engagement_rate')), 2),
    } for r in items4]

    # ── 5. Démographie par pays (follower_statistics, report_type 3) ───────────
    # Note: follower_count retourne le total global pour chaque ligne — seule la
    # liste des segments présents est exploitable.
    rows5, sc5, err5 = _li_static_query('country', acc, ['follower_country'], start, end, report_type=3, max_rows=30)
    if err5: sm_errors.append(f'countries: {err5}')
    items5 = _sm_rows_to_dicts(rows5, sc5 or ['follower_country'])
    countries = sorted(
        [r.get('follower_country', '') for r in items5
         if r.get('follower_country', '') not in ('', 'Follower country', 'follower_country')],
    )[:30]

    # ── 6. Démographie par secteur (follower_statistics, report_type 3) ─────────
    rows6, sc6, err6 = _li_static_query('industry', acc, ['follower_industry'], start, end, report_type=3, max_rows=25)
    if err6: sm_errors.append(f'industries: {err6}')
    items6 = _sm_rows_to_dicts(rows6, sc6 or ['follower_industry'])
    industries = sorted(
        [r.get('follower_industry', '') for r in items6
         if r.get('follower_industry', '') not in ('', 'Follower industry', 'follower_industry')],
    )[:25]

    data = {
        'source':        'supermetrics',
        '_debug_errors': sm_errors if sm_errors else None,
        # ── compat fields for overview & insights ──
        'followers':      follower_count,
        'totalFollowers': follower_count,
        'impressions':    _sum('page_impressions'),
        'totalImpressions': _sum('page_impressions'),
        'clicks':         _sum('page_clicks'),
        'totalClicks':    _sum('page_clicks'),
        'engagements':    _sum('page_engagements'),
        'totalEngagements': _sum('page_engagements'),
        'engagementRate': round(avg_er, 2),
        # ── enriched structure ──
        'summary': {
            'followerCount':   follower_count,
            'newFollowers':    new_followers,
            'impressions':     _sum('page_impressions'),
            'clicks':          _sum('page_clicks'),
            'engagements':     _sum('page_engagements'),
            'engagementRate':  round(avg_er, 2),
            'likes':           _sum('page_likes'),
            'comments':        _sum('page_comments'),
            'shares':          _sum('page_shares'),
        },
        'trend':  trend,
        'posts':  posts,
        'demographics': {
            'countries':  countries,
            'industries': industries,
        },
    }
    if sm_errors:
        # Réponse dégradée : cache court (5 min) pour ne pas marteler Supermetrics
        _cache_set(key, data, 300)
    else:
        _LI_LAST_GOOD[key] = data
        _cache_set(key, data, _LI_TTL_MAIN)
    return jsonify(data)


# ─────────────────────────────────────────────────────────────────────────────
# AI Insights (Claude)
# ─────────────────────────────────────────────────────────────────────────────

def build_insights_prompt(data):
    ga4    = data.get('ga4')    or {}
    gsc    = data.get('gsc')    or {}
    fb     = data.get('fb')     or {}
    brevo  = data.get('brevo')  or {}
    li     = data.get('li')     or {}
    yt     = data.get('yt')     or {}
    period = data.get('period', 30)

    lines = [
        "Tu es un analyste marketing senior pour ACL Luxembourg (Automobile Club de Luxembourg, 191 000 membres, secteur automobile/mobilité, Luxembourg).",
        f"Analyse les KPIs marketing ci-dessous sur une période de {period} jours et génère des recommandations actionnables en français.",
        "",
        "## Données KPI",
    ]

    if ga4:
        sess   = ga4.get('sessions', 'N/A')
        deltas = ga4.get('deltas') or {}
        d_sess = deltas.get('sessions')
        lines.append(f"**GA4 acl.lu** : {sess} sessions "
                     f"({'↑' if d_sess and d_sess > 0 else '↓'} {abs(d_sess or 0):.1f}% vs période préc.)")

    if gsc:
        clicks   = gsc.get('clicks', 'N/A')
        ctr      = gsc.get('ctr', 'N/A')
        position = gsc.get('avgPosition', 'N/A')
        lines.append(f"**Search Console** : {clicks} clics, CTR {ctr}%, position moy. {position}")
        lines.append(f"  → Benchmark SEO : CTR moyen pos. 1-3 = 25-35%, pos. 4-10 = 3-10%, au-delà = <3%")

    if fb:
        spend  = fb.get('spend', 'N/A')
        roas   = fb.get('roas', 'N/A')
        ctr_fb = fb.get('ctr', 'N/A')
        lines.append(f"**Meta Ads** : {spend} EUR dépensés, ROAS {roas}x, CTR {ctr_fb}%")
        lines.append(f"  → Benchmark Meta : CTR moyen = 0.9-1.5%, ROAS sain = >2x, coût/clic secteur auto LUX ≈ 1.20€")

    if brevo:
        n_camps  = brevo.get('campaigns', 'N/A')
        open_rt  = brevo.get('avgOpenRate')
        lines.append(f"**Brevo** : {n_camps} campagnes analysées"
                     + (f", taux d'ouverture moyen {open_rt:.1f}%" if isinstance(open_rt, (int, float)) else ''))
        lines.append(f"  → Benchmark email B2C Europe : taux d'ouverture moyen = 25%, taux de clic = 2-3%, CTOR = 10-15%")

    if li:
        followers = li.get('followers', 'N/A')
        lines.append(f"**LinkedIn** : {followers} abonnés page")
        lines.append(f"  → Benchmark LinkedIn organisations : taux d'engagement = 1-3%, croissance abonnés = +2-5%/mois")

    if yt:
        subs   = yt.get('subscribers', 'N/A')
        videos = yt.get('periodVideos', 'N/A')
        lines.append(f"**YouTube** : {subs} abonnés, {videos} nouvelles vidéos sur {period} jours")
        lines.append(f"  → Benchmark YouTube petites chaînes : 1-4 vidéos/mois pour maintenir l'algorithme")

    has_data = any([ga4, gsc, fb, brevo, li, yt])
    if not has_data:
        lines.append("Aucune donnée disponible pour cette période. Génère des recommandations génériques basées sur les bonnes pratiques marketing pour un club automobile au Luxembourg.")

    lines += [
        "",
        "## Instructions",
        "Réponds UNIQUEMENT avec un tableau JSON brut, sans markdown, sans bloc ```json, sans explication avant ou après.",
        f"Génère exactement 5 recommandations prioritaires pour ACL Luxembourg.",
        "Inclure AU MOINS 1 recommandation de type 'low' (opportunité de croissance identifiée).",
        "Dans le champ 'insight', comparer le KPI au benchmark fourni et quantifier l'écart. Si pas de données, citer la bonne pratique sectorielle.",
        "Dans le champ 'action', proposer une action concrète, mesurable, réalisable sous 2 semaines.",
        "Ta réponse doit commencer par [ et se terminer par ]. Rien d'autre.",
        'Exemple de format : [{"priority":"high","source":"GA4","title":"Titre court","insight":"Observation","action":"Action concrète"}]',
    ]

    return '\n'.join(lines)


def build_market_prompt(data):
    ga4   = data.get('ga4')   or {}
    gsc   = data.get('gsc')   or {}
    fb    = data.get('fb')    or {}
    brevo = data.get('brevo') or {}
    li    = data.get('li')    or {}
    period = data.get('period', 30)

    lines = [
        "Tu es un analyste marketing expert du marché luxembourgeois et des clubs automobiles européens (ADAC, RAC, TCS, ACI).",
        f"Analyse les KPIs d'ACL Luxembourg sur {period} jours et fournis une analyse comparative de marché en français.",
        "",
        "## Données ACL",
    ]
    if gsc:  lines.append(f"SEO : {gsc.get('clicks')} clics, CTR {gsc.get('ctr')}%, position moy. {gsc.get('avgPosition')}")
    if fb:   lines.append(f"Meta Ads : {fb.get('spend')} EUR, ROAS {fb.get('roas')}×, CTR {fb.get('ctr')}%")
    if brevo:lines.append(f"Email : {brevo.get('campaigns')} campagnes, taux ouverture moy. {brevo.get('avgOpenRate')}%")
    if li:   lines.append(f"LinkedIn : {li.get('followers')} abonnés")

    lines += [
        "",
        "## Benchmarks secteur",
        "- SEO Luxembourg : marché petit (650k hab.), concurrence faible, orgs établies atteignent pos. < 10 facilement",
        "- Meta LUX : CPM élevé (marché premium), CTR attendu 0.9-1.5%, ROAS > 2× viable",
        "- Email B2C Europe GDPR : open rate 25-35%, listes qualifiées LUX atteignent 35-50%",
        "- LinkedIn orga. : engagement 1-3%, grands clubs (ADAC) : 2-5%",
        "- Clubs comparables : ADAC (9M membres), RAC UK, TCS Suisse, ACI Italie — présence digitale forte",
        "",
        "## Instructions",
        "Réponds en texte libre (pas de JSON), maximum 180 mots.",
        "Structure : 1 ligne de synthèse globale, puis 3-4 points clés avec chiffres comparatifs.",
        "Sois direct et actionnable.",
    ]
    return '\n'.join(lines)


def build_section_prompt(data):
    section = data.get('section', 'general')
    period  = data.get('period', 30)

    ctx = {
        'ga4':      f"Sessions : {data.get('sessions')}, utilisateurs : {data.get('users')}, rebond : {data.get('bounceRate')}%, deltas (%) : {data.get('deltas')}",
        'gsc':      f"Clics : {data.get('clicks')}, CTR : {data.get('ctr')}%, position moy. : {data.get('avgPosition')}, deltas (%) : {data.get('deltas')}",
        'meta':     f"Budget : {data.get('spend')} EUR, ROAS : {data.get('roas')}×, CTR : {data.get('ctr')}%, impressions : {data.get('impressions')}",
        'brevo':    f"Taux ouverture moy. : {data.get('avgOpenRate')}%, taux clic : {data.get('avgClick')}%, désabonnements : {data.get('totalUnsub')}, campagnes : {data.get('campaigns')}",
        'youtube':  f"Abonnés : {data.get('subscribers')}, vues totales : {data.get('totalViews')}, nouvelles vidéos : {data.get('periodVideos')}",
        'linkedin': f"Abonnés : {data.get('followers')}, engagements : {data.get('engagements')}",
    }
    section_labels = {
        'ga4': 'Google Analytics (acl.lu)', 'gsc': 'Google Search Console (SEO)',
        'meta': 'Meta Ads', 'brevo': 'Email Brevo', 'youtube': 'YouTube', 'linkedin': 'LinkedIn',
    }
    kpi_ctx = ctx.get(section, str(data))
    label   = section_labels.get(section, section)

    return '\n'.join([
        f"Tu es un analyste marketing pour ACL Luxembourg. Analyse les KPIs {label} sur {period} jours :",
        kpi_ctx,
        "",
        "Génère UNE observation concise (20-35 mots max) en français qui explique ce que ces chiffres signifient concrètement.",
        "Commence directement par l'observation. Pas de titre, pas de ponctuation finale.",
        "Exemples : 'Le trafic organique progresse de 12% — l'optimisation des pages de membres porte ses fruits'",
        "Réponds uniquement avec la phrase d'observation.",
    ])


def build_greeting_prompt(data):
    ga4    = data.get('ga4')   or {}
    gsc    = data.get('gsc')   or {}
    fb     = data.get('fb')    or {}
    brevo  = data.get('brevo') or {}
    period = data.get('period', 30)

    kpis = []
    if ga4.get('sessions'):
        delta = ga4.get('deltas', {}).get('sessions')
        trend = f" ({'+' if delta and delta > 0 else ''}{delta:.1f}%)" if delta is not None else ''
        kpis.append(f"Sessions acl.lu : {ga4['sessions']:,}{trend}")
    if gsc.get('clicks'):
        delta = gsc.get('deltas', {}).get('clicks')
        trend = f" ({'+' if delta and delta > 0 else ''}{delta:.1f}%)" if delta is not None else ''
        kpis.append(f"Clics SEO : {gsc['clicks']:,}{trend}")
    if fb.get('roas'):
        kpis.append(f"ROAS Meta : {fb['roas']:.2f}×")
    if brevo.get('avgOpenRate'):
        kpis.append(f"Taux d'ouverture email : {brevo['avgOpenRate']}%")

    lines = [
        f"Tu es un assistant marketing pour ACL Luxembourg. Voici les KPIs principaux sur {period} jours :",
        '\n'.join(f"- {k}" for k in kpis) if kpis else "- Données partiellement disponibles",
        "",
        "Génère UNE phrase courte (15-25 mots max) en français qui résume l'état général de la performance.",
        "Sois direct et positif quand c'est justifié, nuancé sinon.",
        "Commence par un verbe d'action ou un adjectif. Pas de ponctuation finale.",
        "Exemples : 'Bonne semaine côté SEO, les campagnes Meta marquent le pas' | 'Performance solide sur tous les canaux cette période'",
        "Réponds uniquement avec la phrase, sans guillemets ni explication.",
    ]
    return '\n'.join(lines)


@app.route('/insights', methods=['POST'])
def get_insights():
    data = request.json or {}
    mode = data.get('mode', 'insights')

    if not ANTHROPIC_API_KEY:
        return jsonify({'error': 'ANTHROPIC_API_KEY manquante'}), 503

    if mode == 'section':
        prompt = build_section_prompt(data)
        try:
            client = _anthropic_client()
            msg = client.messages.create(
                model='claude-haiku-4-5-20251001',
                max_tokens=100,
                messages=[{'role': 'user', 'content': prompt}],
            )
            text = msg.content[0].text.strip().strip('"').strip("'")
            return jsonify({'insight': text})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    if mode == 'greeting':
        prompt = build_greeting_prompt(data)
        try:
            client = _anthropic_client()
            msg = client.messages.create(
                model='claude-haiku-4-5-20251001',
                max_tokens=80,
                messages=[{'role': 'user', 'content': prompt}],
            )
            text = msg.content[0].text.strip().strip('"').strip("'")
            return jsonify({'greeting': text})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    if mode == 'market':
        prompt = build_market_prompt(data)
        try:
            client = _anthropic_client()
            msg = client.messages.create(
                model='claude-haiku-4-5-20251001',
                max_tokens=512,
                messages=[{'role': 'user', 'content': prompt}],
            )
            return jsonify({'marketAnalysis': msg.content[0].text})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    if mode == 'partners':
        prompt = build_partners_prompt(data)
        try:
            client = _anthropic_client()
            msg = client.messages.create(
                model='claude-haiku-4-5-20251001',
                max_tokens=1024,
                messages=[{'role': 'user', 'content': prompt}],
            )
            return jsonify({'analysis': msg.content[0].text})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    prompt = build_insights_prompt(data)

    try:
        client = _anthropic_client()
        msg = client.messages.create(
            model='claude-haiku-4-5-20251001',
            max_tokens=3000,
            messages=[{'role': 'user', 'content': prompt}],
        )
        insights = _parse_insights(msg.content[0].text)
        # Le front attend high / med / low ; le modèle renvoie parfois « medium ».
        _prio = {'high': 'high', 'urgent': 'high', 'med': 'med', 'medium': 'med', 'low': 'low'}
        for i in insights:
            i['priority'] = _prio.get(str(i.get('priority', '')).lower(), 'med')
        if not insights:
            return jsonify({'insights': [], 'error': f'Réponse IA illisible (stop_reason={msg.stop_reason})'}), 502
        return jsonify({'insights': insights})
    except Exception as e:
        return jsonify({'error': str(e), 'insights': []}), 500


def _parse_insights(text):
    """Extrait la liste de recommandations de la réponse du modèle.
    Tolère un bloc ```json et une réponse tronquée : on garde alors chaque
    objet complet déjà émis plutôt que de tout perdre."""
    text = re.sub(r'^```(?:json)?\s*|\s*```$', '', (text or '').strip())
    start = text.find('[')
    if start < 0:
        return []
    try:
        parsed = json.loads(text[start:text.rfind(']') + 1])
        if isinstance(parsed, list):
            return [i for i in parsed if isinstance(i, dict) and i.get('title')]
    except Exception:
        pass
    items, dec, pos = [], json.JSONDecoder(), start + 1
    while True:
        nxt = text.find('{', pos)
        if nxt < 0:
            break
        try:
            obj, pos = dec.raw_decode(text, nxt)
        except Exception:
            break
        if isinstance(obj, dict) and obj.get('title'):
            items.append(obj)
    return items


# ─────────────────────────────────────────────────────────────────────────────
# Web Intelligence — cross-source AI recommendations (GA4 + GSC)
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/insights/web')
def insights_web():
    """Fetch GA4 + GSC data, cross-correlate, call Claude for prioritised recommendations."""
    if not ANTHROPIC_API_KEY:
        return jsonify({'error': 'Anthropic API key manquant'}), 503

    start, end = _date_range()
    key = f'insights-web:{start}:{end}'
    cached = _cache_get(key)
    if cached: return jsonify(cached)

    headers_g = _google_headers()
    if not headers_g:
        return jsonify({'error': 'Google non connecté'})

    # Fetch GA4 main + extended + funnel + GSC in parallel
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        fut_ga4     = ex.submit(_parse_ga4_main, GA4_PROPERTY, start, end)
        fut_gsc     = ex.submit(_fetch_gsc_raw, start, end, headers_g)
        fut_funnel  = ex.submit(_fetch_ga4_funnel_raw, start, end, headers_g)
        fut_geo     = ex.submit(_fetch_ga4_geo_raw, start, end, headers_g)

        ga4    = fut_ga4.result()
        gsc    = fut_gsc.result()
        funnel = fut_funnel.result()
        geo    = fut_geo.result()

    # Merge GSC topPages with GA4 entryPages by normalised URL
    def normalise(url):
        return url.rstrip('/').replace('https://www.acl.lu', '').replace('https://acl.lu', '')

    ga4_entry = {normalise(p['page']): p for p in ga4.get('topPages', [])}
    merged_pages = []
    for p in gsc.get('topPages', [])[:20]:
        norm = normalise(p['page'])
        ga4p = ga4_entry.get(norm, {})
        ctr_act  = p['ctr'] / 100
        ctr_exp  = _expected_ctr(p['position'])
        score_v2 = round(p['impressions'] * max(0, ctr_exp - ctr_act), 1)
        # Legacy score kept for backward compat with old frontend
        score = round(p['impressions'] * max(0, 0.05 - ctr_act) / max(p['position'], 1), 1)
        merged_pages.append({
            'url':             norm or p['page'],
            'gscClicks':       p['clicks'],
            'gscImpressions':  p['impressions'],
            'gscCtr':          p['ctr'],
            'gscPosition':     p['position'],
            'gaViews':         ga4p.get('views', 0),
            'opportunityScore': score,
            'ctrAttendu':      round(ctr_exp * 100, 1),
            'scoreV2':         score_v2,
        })
    merged_pages.sort(key=lambda x: x['scoreV2'], reverse=True)

    # ── Step 8c: queries per page (one extra GSC call) ─────────────────────────
    page_queries = {}
    try:
        base_gsc_url = f'https://www.googleapis.com/webmasters/v3/sites/{requests.utils.quote(GSC_SITE, safe="")}/searchAnalytics/query'
        r_pq = _post(base_gsc_url, headers=headers_g, json={
            'startDate': start, 'endDate': end,
            'dimensions': ['page', 'query'], 'rowLimit': 200,
            'orderBy': [{'fieldName': 'impressions', 'sortOrder': 'DESCENDING'}],
        })
        if r_pq.ok:
            for row in r_pq.json().get('rows', []):
                pg = normalise(row['keys'][0])
                kw = row['keys'][1]
                impr = row.get('impressions', 0)
                if pg not in page_queries or impr > page_queries[pg]['impressions']:
                    page_queries[pg] = {'query': kw, 'impressions': int(impr)}
    except Exception:
        pass

    for p in merged_pages:
        p['mainQuery'] = page_queries.get(p['url'], {}).get('query', '')

    # ── Step 8c: DataForSEO SERP enrichment (top 10, concurrent) ───────────────
    top_enrich = [p for p in merged_pages[:10] if p.get('mainQuery') and p['scoreV2'] > 5]
    serp_results = {}
    if DATAFORSEO_LOGIN and top_enrich:
        def _serp_job(pg):
            return pg['url'], _fetch_dataforseo_serp(pg['mainQuery'])
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex2:
            futs = {ex2.submit(_serp_job, pg): pg for pg in top_enrich}
            for fut in concurrent.futures.as_completed(futs, timeout=25):
                try:
                    url_key, items = fut.result()
                    serp_results[url_key] = items
                except Exception:
                    pass

    def _analyze_serp(items):
        if not items:
            return ''
        n = len(items)
        patterns = []
        has_num  = sum(1 for i in items if any(c.isdigit() for c in (i.get('title') or '')))
        has_year = sum(1 for i in items if re.search(r'202\d', i.get('title') or ''))
        has_q    = sum(1 for i in items if '?' in (i.get('title') or ''))
        emo_ws   = ['meilleur', 'guide', 'gratuit', 'essentiel', 'complet', 'rapide', 'facile', 'tout']
        has_emo  = sum(1 for i in items if any(w in (i.get('title') or '').lower() for w in emo_ws))
        if has_num  >= n // 2: patterns.append(f'{has_num}/{n} titres contiennent un chiffre')
        if has_year >= 2:      patterns.append(f"{has_year}/{n} titres mentionnent l'année")
        if has_q    >= 2:      patterns.append(f'{has_q}/{n} titres formulent une question')
        if has_emo  >= 2:      patterns.append(f"{has_emo}/{n} titres utilisent un mot fort ({', '.join(emo_ws[:3])}…)")
        return ' · '.join(patterns)

    for p in merged_pages:
        serp = serp_results.get(p['url'], [])
        p['gapConcurrents'] = _analyze_serp(serp)

    # ── Step 8c: Claude batch for intent + title/meta ──────────────────────────
    pages_for_ai = [p for p in merged_pages[:15] if p.get('mainQuery')]
    if pages_for_ai:
        ai_input = [{'url': p['url'], 'query': p['mainQuery'],
                     'position': p['gscPosition'], 'ctr_actuel': p['gscCtr'],
                     'serp_patterns': p['gapConcurrents']} for p in pages_for_ai]
        enrich_prompt = f"""Analyse ces pages d'ACL Luxembourg (acl.lu) dans les SERP Google Luxembourg.
Pour chaque page génère exactement : intent (informationnel|transactionnel|navigationnel),
recommandation_title (≤60 car, inclure le mot-clé), recommandation_meta (≤155 car, incitative),
effort (faible=seul snippet à modifier · moyen=snippet pauvre contenu OK · fort=décalage intention/contenu).
Réponds UNIQUEMENT avec un JSON array dans le même ordre que l'input.
{json.dumps(ai_input, ensure_ascii=False)}"""
        try:
            _c2 = _anthropic_client()
            _msg2 = _c2.messages.create(
                model='claude-haiku-4-5-20251001', max_tokens=2500,
                system='Réponds UNIQUEMENT avec un JSON array valide. Aucun markdown.',
                messages=[{'role': 'user', 'content': enrich_prompt}],
            )
            raw2 = _msg2.content[0].text.strip()
            raw2 = re.sub(r'```(?:json)?\s*', '', raw2).strip().strip('`').strip()
            enrich_data = json.loads(raw2) if raw2.startswith('[') else []
            if isinstance(enrich_data, list):
                for i, p in enumerate(pages_for_ai):
                    if i < len(enrich_data) and isinstance(enrich_data[i], dict):
                        ed = enrich_data[i]
                        p['intent']              = ed.get('intent', '')
                        p['recommandationTitle'] = ed.get('recommandation_title', '')
                        p['recommandationMeta']  = ed.get('recommandation_meta', '')
                        p['effort']              = ed.get('effort', '')
        except Exception:
            pass

    # Build Claude prompt
    organic_sessions = next(
        (c['sessions'] for c in ga4.get('channelBreakdown', []) if 'Organic' in c['channel'] and 'Social' not in c['channel']),
        0
    )
    top_opps = merged_pages[:8]
    top_queries = gsc.get('topQueries', [])[:10]
    funnel_steps = funnel.get('steps', [])

    prompt = f"""Tu es un analyste marketing digital expert pour ACL Luxembourg (automobile club).
Analyse ces données de performance web (GA4 + Google Search Console) et génère des recommandations marketing CONCRÈTES et PRIORISÉES.

## Données GA4 (période : {start} → {end})
- Sessions totales : {ga4.get('sessions', 0):,}
- Utilisateurs : {ga4.get('users', 0):,}
- Sessions organiques : {organic_sessions:,}
- Taux d'engagement : {ga4.get('engagementRate', 0)}%
- Durée moy. session : {round(ga4.get('avgSessionDuration', 0) / 60, 1)} min
- Taux de rebond : {ga4.get('bounceRate', 0)}%
- Top canaux : {json.dumps(ga4.get('channelBreakdown', [])[:5], ensure_ascii=False)}

## Données GSC
- Clics totaux : {gsc.get('clicks', 0):,}
- Impressions : {gsc.get('impressions', 0):,}
- CTR moyen : {gsc.get('ctr', 0)}%
- Position moyenne : {gsc.get('avgPosition', 0)}

## Top requêtes GSC
{json.dumps(top_queries, ensure_ascii=False, indent=2)}

## Pages avec opportunités SEO (scoreV2 = impressions × (CTR_attendu_position − CTR_actuel), trié par scoreV2 décroissant)
{json.dumps(top_opps, ensure_ascii=False, indent=2)}

## Funnel d'adhésion
{json.dumps(funnel_steps, ensure_ascii=False)}

## Top villes (sessions engagées)
{json.dumps(geo[:5], ensure_ascii=False)}

## Instructions
Génère un JSON avec exactement cette structure (réponds UNIQUEMENT avec le JSON, sans markdown) :
{{
  "summary": {{
    "topOpportunity": "phrase courte (max 15 mots)",
    "biggestRisk": "phrase courte (max 15 mots)",
    "quickWin": "phrase courte (max 15 mots)"
  }},
  "recommendations": [
    {{
      "priority": "P1",
      "category": "SEO",
      "title": "titre court (max 8 mots)",
      "rationale": "2 phrases avec chiffres réels des données",
      "action": "action concrète assignable à une personne",
      "metrics": {{"current": "valeur actuelle", "target": "cible réaliste", "estimatedImpact": "gain estimé"}}
    }}
  ],
  "anomalies": [
    {{"type": "warning", "message": "observation courte avec chiffre", "dataPoint": "métrique concernée"}}
  ]
}}

Génère 4-5 recommandations (P1, P1, P2, P2, P3) et 2-3 anomalies.
Priorité P1 = fort impact + réalisable en <30j. P2 = impact moyen ou effort plus long. P3 = backlog.
Catégories possibles : SEO, CRO, Contenu, UX, Acquisition.
Utilise les vrais chiffres des données. Pas de platitudes génériques."""

    try:
        client = _anthropic_client()
        msg = client.messages.create(
            model='claude-haiku-4-5-20251001',
            max_tokens=1500,
            system='Tu réponds UNIQUEMENT avec du JSON valide. Aucun texte avant ou après. Aucun bloc markdown ni balise ```.',
            messages=[{'role': 'user', 'content': prompt}],
        )
        raw = msg.content[0].text.strip()
        # Strip markdown code fences
        cleaned = re.sub(r'```(?:json)?\s*', '', raw).strip()
        cleaned = re.sub(r'\s*```', '', cleaned).strip()
        result = None
        # Direct parse
        try:
            result = json.loads(cleaned)
        except Exception:
            pass
        # raw_decode: find first valid JSON object
        if not result:
            decoder = json.JSONDecoder()
            for i, ch in enumerate(cleaned):
                if ch == '{':
                    try:
                        obj, _ = decoder.raw_decode(cleaned, i)
                        if isinstance(obj, dict):
                            result = obj
                            break
                    except (json.JSONDecodeError, ValueError):
                        continue
        if not result:
            result = {'error': 'Parsing Claude response failed', 'raw': raw[:800]}
    except Exception as e:
        result = {'error': str(e)}

    data = {
        **result,
        'mergedPages': merged_pages,
        'period': {'start': start, 'end': end},
    }
    _cache_set(key, data, 1800)
    return jsonify(data)


def _fetch_gsc_raw(start, end, headers):
    """Internal: fetch GSC top pages + queries without caching."""
    base_url = f'https://www.googleapis.com/webmasters/v3/sites/{requests.utils.quote(GSC_SITE, safe="")}/searchAnalytics/query'

    def q(body):
        r = _post(base_url, headers=headers, json=body)
        return r.json() if r.ok else {}

    main = q({'startDate': start, 'endDate': end, 'rowLimit': 1})
    row = main.get('rows', [{}])[0]
    top_queries_data = q({
        'startDate': start, 'endDate': end,
        'dimensions': ['query'], 'rowLimit': 15,
        'orderBy': [{'fieldName': 'clicks', 'sortOrder': 'DESCENDING'}],
    })
    top_pages_data = q({
        'startDate': start, 'endDate': end,
        'dimensions': ['page'], 'rowLimit': 25,
        'orderBy': [{'fieldName': 'clicks', 'sortOrder': 'DESCENDING'}],
    })
    return {
        'clicks':      int(row.get('clicks', 0)),
        'impressions': int(row.get('impressions', 0)),
        'ctr':         round(row.get('ctr', 0) * 100, 2),
        'avgPosition': round(row.get('position', 0), 1),
        'topQueries': [{
            'query': r2['keys'][0], 'clicks': int(r2.get('clicks', 0)),
            'impressions': int(r2.get('impressions', 0)),
            'ctr': round(r2.get('ctr', 0) * 100, 2),
            'position': round(r2.get('position', 0), 1),
        } for r2 in top_queries_data.get('rows', [])],
        'topPages': [{
            'page': r2['keys'][0], 'clicks': int(r2.get('clicks', 0)),
            'impressions': int(r2.get('impressions', 0)),
            'ctr': round(r2.get('ctr', 0) * 100, 2),
            'position': round(r2.get('position', 0), 1),
        } for r2 in top_pages_data.get('rows', [])],
    }


def _fetch_ga4_funnel_raw(start, end, headers):
    url = f'https://analyticsdata.googleapis.com/v1beta/properties/{GA4_PROPERTY}:runReport'
    step_names = [
        ('sessions', 'Sessions'),
        ('engagedSessions', 'Sessions engagées'),
        ('conversions', 'Conversions'),
    ]
    body = {
        'dateRanges': [{'startDate': start, 'endDate': end}],
        'metrics': [{'name': m} for m, _ in step_names],
    }
    r = _post(url, headers=headers, json=body)
    steps = []
    if r.ok:
        try:
            vals = r.json()['rows'][0]['metricValues']
            steps = [{'label': lbl, 'value': int(float(vals[i]['value']))} for i, (_, lbl) in enumerate(step_names)]
        except Exception:
            pass
    return {'steps': steps}


def _fetch_ga4_geo_raw(start, end, headers):
    url = f'https://analyticsdata.googleapis.com/v1beta/properties/{GA4_PROPERTY}:runReport'
    body = {
        'dateRanges': [{'startDate': start, 'endDate': end}],
        'dimensions': [{'name': 'city'}],
        'metrics': [{'name': 'engagedSessions'}, {'name': 'engagementRate'}],
        'orderBys': [{'metric': {'metricName': 'engagedSessions'}, 'desc': True}],
        'limit': 10,
    }
    r = _post(url, headers=headers, json=body)
    if r.ok:
        return [{'city': row['dimensionValues'][0]['value'],
                 'engagedSessions': int(float(row['metricValues'][0]['value'])),
                 'engagementRate': round(float(row['metricValues'][1]['value']) * 100, 1)}
                for row in r.json().get('rows', [])]
    return []


# ─────────────────────────────────────────────────────────────────────────────
# Veille IA & Marcom
# Génération : tâche planifiée Claude.ai → POST /veille-ia/ingest
# Lecture    : GET /veille-ia lit depuis GitHub raw URL, cache 1 h
# ─────────────────────────────────────────────────────────────────────────────

VEILLE_INGEST_TOKEN = os.environ.get('VEILLE_INGEST_TOKEN', '')
GITHUB_REPO         = 'Marcom-acl/dashboard'
GITHUB_FILE_PATH    = 'data/veille-ia-data.json'


def _write_veille_ia_to_github(data):
    """Écrit data/veille-ia-data.json sur GitHub via l'API REST."""
    if not GITHUB_TOKEN:
        return False
    import base64
    content_b64 = base64.b64encode(
        json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')
    ).decode('ascii')
    api_url = f'https://api.github.com/repos/{GITHUB_REPO}/contents/{GITHUB_FILE_PATH}'
    headers = {'Authorization': f'token {GITHUB_TOKEN}', 'Accept': 'application/vnd.github.v3+json'}
    sha = None
    try:
        r = requests.get(api_url, headers=headers, timeout=10)
        if r.ok:
            sha = r.json().get('sha')
    except Exception:
        pass
    payload = {'message': f'chore: veille IA — {datetime.date.today().isoformat()}', 'content': content_b64}
    if sha:
        payload['sha'] = sha
    try:
        r = requests.put(api_url, headers=headers, json=payload, timeout=15)
        return r.ok
    except Exception:
        return False


@app.route('/veille-ia')
def veille_ia():
    cached = _cache_get('veille-ia-data')
    if cached:
        return jsonify(cached)
    try:
        r = requests.get(VEILLE_IA_DATA_URL, timeout=10, verify=_VERIFY)
        if r.status_code == 404:
            # Fichier pas encore créé par la tâche planifiée
            return jsonify({'generated_at': None, 'items': []})
        if not r.ok:
            return jsonify({'error': f'GitHub HTTP {r.status_code}'}), 503
        data = r.json()
    except Exception as e:
        return jsonify({'error': str(e)}), 503
    _cache_set('veille-ia-data', data, 3600)
    return jsonify(data)


@app.route('/veille-ia/ingest', methods=['POST'])
def veille_ia_ingest():
    """Reçoit les données de veille depuis la tâche planifiée Claude.ai.
    Fusionne avec l'historique existant : rétention 6 mois, dédoublonnage
    par (date + titre), les nouveaux items écrasent les doublons."""
    auth = request.headers.get('Authorization', '').replace('Bearer ', '').strip()
    if not VEILLE_INGEST_TOKEN or auth != VEILLE_INGEST_TOKEN:
        return jsonify({'error': 'Non autorisé'}), 401
    incoming = request.get_json(silent=True)
    if not incoming or 'items' not in incoming:
        return jsonify({'error': 'Body invalide — champ items requis'}), 400

    # Charger l'historique existant depuis GitHub ou le cache
    existing_items = []
    cached = _cache_get('veille-ia-data')
    if cached and 'items' in cached:
        existing_items = cached['items']
    else:
        try:
            r = requests.get(VEILLE_IA_DATA_URL, timeout=10, verify=_VERIFY)
            if r.ok:
                existing_items = r.json().get('items', [])
        except Exception:
            pass

    # Fusionner : les nouveaux items écrasent les doublons (date + titre)
    new_items = incoming.get('items', [])
    new_keys = {(i.get('date', ''), i.get('titre', '')) for i in new_items}
    merged = [i for i in existing_items if (i.get('date', ''), i.get('titre', '')) not in new_keys]
    merged.extend(new_items)

    # Rétention 6 mois
    cutoff = (datetime.date.today() - datetime.timedelta(days=183)).isoformat()
    merged = [i for i in merged if i.get('date', '') >= cutoff]

    # Trier du plus récent au plus ancien
    merged.sort(key=lambda i: i.get('date', ''), reverse=True)

    data = {'generated_at': incoming.get('generated_at', datetime.date.today().isoformat()), 'items': merged}
    written = _write_veille_ia_to_github(data)
    _cache_set('veille-ia-data', data, 3600)
    return jsonify({'ok': True, 'items': len(merged), 'added': len(new_items), 'github': written})


# ─────────────────────────────────────────────────────────────────────────────
# Startup — préchauffage des caches (Brevo Club + GA4 + GSC pour 30j)
# ─────────────────────────────────────────────────────────────────────────────

if BREVO_API_KEY:
    _CLUB_REFRESH_IN_PROGRESS = True
    threading.Thread(target=_brevo_club_refresh, daemon=True).start()


def _warmup_cache():
    end   = datetime.date.today().isoformat()
    start = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()
    jobs = [
        (f'ga4:{start}:{end}',     lambda: _parse_ga4_main(GA4_PROPERTY, start, end),              600),
        (f'ga4-auto:{start}:{end}', lambda: _parse_ga4_main(GA4_PROPERTY_AUTOTOURING, start, end), 600),
    ]
    for cache_key, fn, ttl in jobs:
        try:
            data = fn()
            _cache_set(cache_key, data, ttl)
        except Exception:
            pass

threading.Thread(target=_warmup_cache, daemon=True).start()



# ═════════════════════════════════════════════════════════════════════════════
# AVANTAGES CLUB — Performance des partenaires
# Dashboard global (tous partenaires) + dashboard par partenaire.
# Sources : Google Sheets publics (Leads + Newsletter), GA4, Meta Ads.
# Le dashboard partenaire est partageable via une URL publique sans mot de passe,
# protégée par un token non devinable (voir _CLUB_PARTNERS).
# ═════════════════════════════════════════════════════════════════════════════

import csv as _csv
import io as _io
import unicodedata as _ud

# Base de l'URL frontend (GitHub Pages) pour générer les liens de partage partenaire
FRONTEND_URL = os.environ.get('FRONTEND_URL', 'https://marcom-acl.github.io/dashboard')

# Filtre sur le nom des campagnes Brevo pour identifier les newsletters club mensuelles.
# Modifiable via la variable d'environnement Railway NL_CLUB_PATTERN.
NL_CLUB_CAMPAIGN_PATTERN = os.environ.get('NL_CLUB_PATTERN', 'Club Newsletter')

# Google Sheets (publics — export CSV sans OAuth, conservés comme archive historique)
LEADS_SHEET_ID = '1ahpl5NzgV5Ifk3yFwhMrFGSvgjCxZ_dkVM7trEIBE1o'
NL_SHEET_ID    = '1cFNRYfQ2rE84Vn-hr1ghRaOnyLwxEiahMdWaCXzNWCs'
LEADS_GIDS     = {'leads': 0, 'membres': 397652234, 'membres_total': 1929980711}
_SHEET_CSV_URL = 'https://docs.google.com/spreadsheets/d/{sid}/export?format=csv&gid={gid}'

# Préfixes pagePath GA4 pour la vue globale "club" (repris de _SITE_SECTIONS)
_CLUB_GA4_PREFIXES = ['/club/', '/club']

# Config des partenaires.
# clé = identifiant interne. token = code de partage non devinable.
# 'match' = mot-clé normalisé (alphanumérique) recherché par "contient" dans
# toutes les sources (leads, newsletter, ga4 pagePath, meta adset). Surcharger
# 'leads'/'nl'/'ga4'/'meta' uniquement si le nom diffère selon la source.
_CLUB_PARTNERS_RAW = {
    'shell':        {'label': 'Shell',                      'token': 'shell-9728a13e'},
    'autera':       {'label': 'Autera',                     'token': 'autera-49dca0f6'},
    'bestwash':     {'label': 'Best Wash',                  'token': 'bestwash-738a59db'},
    'wolt':         {'label': 'Wolt',                       'token': 'wolt-74de07ac'},
    'auchan':       {'label': 'Auchan',                     'token': 'auchan-2942e3e8'},
    'casino2000':   {'label': 'Casino 2000',               'token': 'casino2000-c097962d'},
    'wort':         {'label': 'Luxemburger Wort',          'token': 'wort-ad6fcd0a', 'leads': 'wort'},
    'autoglas':     {'label': 'Autoglas',                   'token': 'autoglas-5aad6b2c'},
    'bestcharge':   {'label': 'Best Charge',               'token': 'bestcharge-167515c4'},
    'autopolis':    {'label': 'Autopolis',                  'token': 'autopolis-1215b252',   'leads': ['autopolis', 'maserati'], 'nl_url_patterns': ['autopolis', 'maserati-autopolis']},
    'baloise':      {'label': 'Baloise',                    'token': 'baloise-3162df68'},
    'hellotaxi':    {'label': 'Hello Taxi',                'token': 'hellotaxi-ab12d267'},
    'losch':        {'label': 'VW Losch',                  'token': 'losch-a2d628c3'},
    'arval':        {'label': 'Arval',                      'token': 'arval-c3148b02'},
    'orange':       {'label': 'Orange',                     'token': 'orange-243a5546'},
    'kinepolis':    {'label': 'Kinepolis',                  'token': 'kinepolis-80ed8ff1'},
    'luxtimes':     {'label': 'Luxembourg Times',          'token': 'luxtimes-2519ca47'},
    'autosphere':   {'label': 'Autosphère',                'token': 'autosphere-f109e77e'},
    'enersun':      {'label': 'Enersun',                    'token': 'enersun-d6682d2b'},
    'polestar':     {'label': 'Polestar',                   'token': 'polestar-c390ff1c'},
    'acl-location': {'label': 'ACL Location',              'token': 'acl-location-35444984', 'leads': 'acllocation', 'nl_url_patterns': ['acl-location', 'sunnycars']},
    'bgl':          {'label': 'BGL BNP Paribas',           'token': 'bgl-bfe692df'},
    'breuninger':   {'label': 'Breuninger',                'token': 'breuninger-c6ae1493'},
    'brinks':       {'label': 'Brinks',                     'token': 'brinks-c60563b8'},
    'cewe':         {'label': 'Cewe',                       'token': 'cewe-d39f9017'},
    'coyote':       {'label': 'Coyote',                     'token': 'coyote-0ff31489'},
    'emotion':      {'label': 'E-Motion',                  'token': 'emotion-20bf92d3'},
    'euroasie':     {'label': 'Euro-Asie',                 'token': 'euroasie-f57bc953'},
    'fischer':      {'label': 'Fischer',                    'token': 'fischer-750d5b8d'},
    'francofolies': {'label': 'Francofolies',              'token': 'francofolies-99d511d5'},
    'kravmaga':     {'label': 'Krav Maga',                 'token': 'kravmaga-532df50e'},
    'luxauto':      {'label': 'Luxauto',                    'token': 'luxauto-d1a549c0'},
    'rockhal':      {'label': 'Rockhal',                    'token': 'rockhal-b3fbbb25'},
    'rodighiero':   {'label': 'Rodighiero',                'token': 'rodighiero-6c0ac7b8'},
    'ult':          {'label': 'ULT',                        'token': 'ult-9f27b5f5'},
    'vandivinit':   {'label': 'Vandivinit',                'token': 'vandivinit-c39c5718'},
    'xcrossroads':  {'label': 'X Crossroads',              'token': 'xcrossroads-ffc6b416'},
}


def _norm(s):
    """Minuscule + suppression des accents (NFKD)."""
    if not s:
        return ''
    s = _ud.normalize('NFKD', str(s))
    s = ''.join(c for c in s if not _ud.combining(c))
    return s.lower().strip()


def _alnum(s):
    """Normalise puis ne garde que les caractères alphanumériques (pour matcher
    'hello taxi' / 'hellotaxi', 'x crossroads' / 'xcrossroads', 'ACL LOCATION'...)."""
    return ''.join(c for c in _norm(s) if c.isalnum())


def _match(keyword, value):
    """True si keyword (mot-clé partenaire) est contenu dans value, en ignorant
    casse, accents, espaces et ponctuation."""
    return _alnum(keyword) in _alnum(value)


def _partner_cfg(key):
    """Retourne la config résolue d'un partenaire (avec mots-clés par défaut)."""
    raw = _CLUB_PARTNERS_RAW.get(key)
    if not raw:
        return None
    raw_nl_url = raw.get('nl_url_patterns', key)
    return {
        'key':             key,
        'label':           raw['label'],
        'token':           raw['token'],
        'leads':           raw.get('leads', key),
        'nl':              raw.get('nl', key),
        'ga4':             raw.get('ga4', key),
        'meta':            raw.get('meta', key),
        'nl_url_patterns': [raw_nl_url] if isinstance(raw_nl_url, str) else list(raw_nl_url),
    }


def _partner_from_token(token):
    """Retourne (key, cfg) pour un token de partage, ou (None, None)."""
    if not token:
        return None, None
    for key, raw in _CLUB_PARTNERS_RAW.items():
        if raw['token'] == token:
            return key, _partner_cfg(key)
    return None, None


def _share_url(token):
    return f'{FRONTEND_URL}/partner.html?t={token}'


# ── Helpers CSV / parsing FR ──────────────────────────────────────────────────

def _fetch_sheet_rows(sheet_id, gid):
    """Télécharge un onglet Google Sheet en CSV → list[dict]. Caché 600s."""
    cache_key = f'sheet:{sheet_id}:{gid}'
    cached = _cache_get(cache_key)
    if cached:
        return cached.get('rows', [])
    url = _SHEET_CSV_URL.format(sid=sheet_id, gid=gid)
    r = _get(url, timeout=20)
    if not r.ok:
        return []
    text = r.content.decode('utf-8-sig', errors='replace')
    reader = _csv.reader(_io.StringIO(text))
    rows = list(reader)
    if not rows:
        return []
    headers = [h.strip() for h in rows[0]]
    out = []
    for raw in rows[1:]:
        if not any(c.strip() for c in raw):
            continue
        out.append({headers[i]: (raw[i] if i < len(raw) else '') for i in range(len(headers))})
    _cache_set(cache_key, {'rows': out}, 600)
    return out


def _fr_num(s):
    """Parse un nombre au format FR ('69,06%', '1 234', '2.085') → float."""
    if s is None:
        return 0.0
    s = str(s).strip().replace('%', '').replace('\xa0', '').replace(' ', '')
    if not s:
        return 0.0
    s = s.replace(',', '.')
    try:
        return float(s)
    except ValueError:
        return 0.0


def _fr_dt(s):
    """Parse une date FR (dd/MM/yyyy [HH:mm[:ss]]) → datetime.date, ou None."""
    if not s:
        return None
    s = str(s).strip()
    for fmt in ('%d/%m/%Y %H:%M:%S', '%d/%m/%Y %H:%M', '%d/%m/%Y'):
        try:
            return datetime.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    try:
        return datetime.date.fromisoformat(s[:10])
    except ValueError:
        return None


def _bucket(d, gran):
    """Regroupe une date selon la granularité : day/week(lundi ISO)/month."""
    if gran == 'month':
        return d.strftime('%Y-%m')
    if gran == 'week':
        monday = d - datetime.timedelta(days=d.weekday())
        return monday.isoformat()
    return d.isoformat()


def _granularity():
    g = (request.args.get('granularity') or 'day').lower()
    return g if g in ('day', 'week', 'month') else 'day'


def _series_from_counts(counts):
    """dict {bucket: value} → liste triée [{'date','value'}]."""
    return [{'date': k, 'value': counts[k]} for k in sorted(counts)]


# ── Briques de données ─────────────────────────────────────────────────────────

def _club_leads(start, end, gran, partner=None):
    """Leads Avantages Club. Délègue à _brevo_leads_compute() (source : API Brevo)."""
    return _brevo_leads_compute(start, end, gran, partner)


def _club_newsletter(start, end, partner=None):
    """Newsletter Avantages Club. Délègue à _brevo_newsletter_compute() (source : API Brevo)."""
    return _brevo_newsletter_compute(start, end, partner)


# ── Implémentation Brevo : leads transactionnels + clics newsletter Club ──────────

_BREVO_CLUB_BASE    = 'https://api.brevo.com/v3'
_BREVO_EXCL_DOMAINS = {'acl.lu', 'epic.net'}
_BREVO_EXCL_EMAILS  = {'pierreyvesmeert@gmail.com', 'conrardykim@gmail.com'}


def _brevo_email_ok(email):
    """True si l'adresse n'est pas dans les listes d'exclusion."""
    e = email.lower().strip()
    return '@' in e and e.split('@')[-1] not in _BREVO_EXCL_DOMAINS and e not in _BREVO_EXCL_EMAILS


def _brevo_events_paginate(params_extra, start_iso, end_iso):
    """Pagine sur /smtp/statistics/events (plage de dates libre, limit max 2500). Retourne list[dict]."""
    hdrs = {'api-key': BREVO_API_KEY, 'Accept': 'application/json'}
    results, off = [], 0
    try:
        while True:
            r = _get(f'{_BREVO_CLUB_BASE}/smtp/statistics/events', headers=hdrs,
                     params={**params_extra, 'startDate': start_iso, 'endDate': end_iso,
                             'limit': 2500, 'offset': off, 'sort': 'desc'})
            # Garde-fou rate-limit : si rl_remaining est critique, on s'arrête
            rl_rem = r.headers.get('x-sib-ratelimit-remaining', '999')
            try:
                rl_rem_int = int(rl_rem)
            except (ValueError, TypeError):
                rl_rem_int = 999
            if not r.ok:
                break
            batch = r.json().get('events', [])
            if not batch:
                break
            results.extend(batch)
            if len(batch) < 2500 or rl_rem_int < 10:
                break
            off += 2500
    except Exception:
        pass
    return results


def _brevo_year_events(year):
    """Charge tous les events club-member d'une année entière, mis en cache 1h.
    Brevo limite la plage de /smtp/statistics/events à ~30 jours par appel —
    on découpe l'année en fenêtres de 28 jours et on agrège."""
    key = f'brevo_ev_raw:{year}'
    hit = _cache_get(key)
    if hit:
        return hit.get('events', [])

    today       = datetime.date.today()
    year_start  = datetime.date(year, 1, 1)
    year_end    = min(datetime.date(year, 12, 31), today)
    all_events  = []
    chunk_start = year_start

    while chunk_start <= year_end:
        chunk_end = min(chunk_start + datetime.timedelta(days=27), year_end)
        chunk = _brevo_events_paginate(
            {'tags': 'club-member', 'event': 'delivered'},
            chunk_start.isoformat(),
            chunk_end.isoformat(),
        )
        all_events.extend(chunk)
        chunk_start = chunk_end + datetime.timedelta(days=1)

    # Ne cacher que si on a obtenu des events — évite de cacher une liste vide due à une erreur API
    if all_events:
        _cache_set(key, {'events': all_events}, 3600)
    return all_events


def _brevo_year_campaigns(year):
    """Charge toutes les campagnes Club Newsletter d'une année, mises en cache 1h."""
    key = f'brevo_camp_raw:{year}'
    hit = _cache_get(key)
    if hit:
        return hit.get('campaigns', [])
    if not BREVO_API_KEY:
        return []
    hdrs    = {'api-key': BREVO_API_KEY, 'Accept': 'application/json'}
    s_date  = datetime.date(year, 1, 1)
    e_date  = datetime.date(year, 12, 31)
    campaigns, offset, fetched_ok = [], 0, False
    try:
        while True:
            r = _get(f'{_BREVO_CLUB_BASE}/emailCampaigns', headers=hdrs, params={
                'status': 'sent', 'limit': 50, 'offset': offset,
                'sort': 'desc', 'statistics': 'globalStats',
            })
            if not r.ok:
                break
            fetched_ok = True
            batch = r.json().get('campaigns', [])
            if not batch:
                break
            past = False
            for c in batch:
                try:
                    d = datetime.date.fromisoformat((c.get('sentDate') or '')[:10])
                except ValueError:
                    print(f'[WARN] Campagne Brevo ignorée — sentDate invalide : '
                          f'id={c.get("id")} name={c.get("name")!r} sentDate={c.get("sentDate")!r}', flush=True)
                    continue
                if d < s_date:
                    past = True
                    break
                if d <= e_date and NL_CLUB_CAMPAIGN_PATTERN.lower() in (c.get('name') or '').lower():
                    campaigns.append(c)
            if len(batch) < 50 or past:
                break
            offset += 50
    except Exception:
        pass
    # Ne cacher que si l'API a répondu — évite de cacher une liste vide due à une erreur transitoire
    if fetched_ok:
        _cache_set(key, {'campaigns': campaigns}, 3600)
    return campaigns


def _brevo_campaign_clicks_cached(cid):
    """Retourne les liens cliqués d'une campagne (structure brute), cachés 24h.
    Les clics d'une campagne passée ne changent pas — TTL long intentionnel."""
    key = f'brevo_clicks:{cid}'
    hit = _cache_get(key)
    if hit:
        return hit.get('links', [])
    if not BREVO_API_KEY:
        return []
    hdrs = {'api-key': BREVO_API_KEY, 'Accept': 'application/json'}
    links, off = [], 0
    try:
        while True:
            r = _get(f'{_BREVO_CLUB_BASE}/emailCampaigns/{cid}/clicksDetail',
                     headers=hdrs, params={'limit': 500, 'offset': off})
            if not r.ok:
                break
            detail = r.json()
            batch  = detail.get('links') or detail.get('clicksDetail') or []
            if not batch:
                break
            links.extend(batch)
            if len(batch) < 500:
                break
            off += 500
    except Exception:
        pass
    _cache_set(key, {'links': links}, 86400)
    return links


def _brevo_emails_paginate(start_iso, end_iso):
    """Pagine sur /smtp/emails (tag club-member). Le sujet est inclus — aucun lookup secondaire."""
    hdrs = {'api-key': BREVO_API_KEY, 'Accept': 'application/json'}
    results, off = [], 0
    try:
        while True:
            r = _get(f'{_BREVO_CLUB_BASE}/smtp/emails', headers=hdrs,
                     params={'startDate': start_iso, 'endDate': end_iso,
                             'tags': 'club-member', 'limit': 500, 'offset': off, 'sort': 'desc'})
            if not r.ok:
                break
            batch = r.json().get('transactionalEmails', [])
            if not batch:
                break
            results.extend(batch)
            if len(batch) < 500:
                break
            off += 500
    except Exception:
        pass
    return results


def _brevo_fetch_subject(message_id):
    """Récupère le sujet d'un email transactionnel par messageId (cache 1h).
    Utilisé comme fallback si 'subject' est absent de la réponse events."""
    if not message_id:
        return ''
    ckey = f'brevo_subj:{message_id}'
    cached = _cache_get(ckey)
    if cached:
        return cached.get('subject', '')
    hdrs = {'api-key': BREVO_API_KEY, 'Accept': 'application/json'}
    try:
        r = _get(f'{_BREVO_CLUB_BASE}/smtp/emails', headers=hdrs,
                 params={'messageId': message_id, 'limit': 1})
        if r.ok:
            emails = r.json().get('transactionalEmails', [])
            subj = emails[0].get('subject', '') if emails else ''
            _cache_set(ckey, {'subject': subj}, 3600)
            return subj
    except Exception:
        pass
    return ''


def _match_partner_subject(partner_cfg, subject):
    """True si le sujet email contient le mot-clé leads du partenaire."""
    kw = partner_cfg['leads']
    kws = [kw] if isinstance(kw, str) else list(kw)
    return any(_match(k, subject) for k in kws)


def _match_partner_tag(partner_cfg, tag_str):
    """True si le champ tag Brevo de l'événement contient le mot-clé leads du partenaire.
    Le tag peut être une chaîne simple ou un tableau JSON ['club-member','autopolis']."""
    if not tag_str:
        return False
    kw = partner_cfg['leads']
    kws = [kw] if isinstance(kw, str) else list(kw)
    tag_norm = _alnum(tag_str)
    return any(_alnum(k) in tag_norm for k in kws)


def _ev_matches_partner(partner_cfg, subject, tag_str):
    """True si l'événement correspond au partenaire : matching tag (priorité) ou sujet."""
    return _match_partner_tag(partner_cfg, tag_str) or _match_partner_subject(partner_cfg, subject)


def _match_nl_url(patterns, url):
    """True si l'URL newsletter correspond au partenaire via le slug /offers/{slug}/."""
    m = re.search(r'/offers/([^/?#]+)', url)
    if not m:
        return False
    slug_alnum = _alnum(m.group(1))
    return any(_alnum(p) in slug_alnum for p in patterns)


def _date_chunks_28(s_date, e_date):
    """Découpe [s_date, e_date] en tranches de 28 jours max (limite API Brevo ~30j)."""
    chunks, cur = [], s_date
    while cur <= e_date:
        chunks.append((cur.isoformat(),
                       min(cur + datetime.timedelta(days=27), e_date).isoformat()))
        cur += datetime.timedelta(days=28)
    return chunks


def _brevo_leads_compute(start, end, gran, partner=None):
    """Leads Avantages Club via API Brevo (emails transactionnels tagués club-member).
    Source : /v3/smtp/statistics/events?event=delivered&tags=club-member.
    Retourne la même structure JSON que l'ancienne _club_leads()."""
    if not BREVO_API_KEY:
        return {'total': 0, 'series': [], 'error': 'BREVO_API_KEY manquant'}

    cache_key = f'brevo_leads:{start}:{end}:{gran}:{partner["key"] if partner else "all"}'
    cached = _cache_get(cache_key)
    if cached:
        return cached

    s_date  = datetime.date.fromisoformat(start)
    e_date  = datetime.date.fromisoformat(end)
    year    = e_date.year

    def parse_ev_date(ev):
        try:
            return datetime.date.fromisoformat((ev.get('date') or '')[:10])
        except (ValueError, TypeError):
            return None

    def ev_subject(ev):
        s = (ev.get('subject') or '').strip()
        if not s:
            s = _brevo_fetch_subject(ev.get('messageId') or '')
        return s

    # Stratégie hybride :
    # - Si le cache annuel est chaud → filtrer directement (0 appel Brevo)
    # - Sinon, plage > 28j → _brevo_year_events (découpe en fenêtres de 28j, Brevo limite ~30j/appel)
    # - Sinon, plage ≤ 28j → fetch direct sur la période + pré-chauffe en arrière-plan
    year_key = f'brevo_ev_raw:{year}'
    year_hit = _cache_get(year_key)

    if year_hit is not None:
        all_year_events = year_hit.get('events', [])
        if s_date.year != year:
            prev = _cache_get(f'brevo_ev_raw:{s_date.year}')
            if prev:
                all_year_events = prev.get('events', []) + all_year_events
        period_events = [ev for ev in all_year_events
                         if (lambda d: d and s_date <= d <= e_date)(parse_ev_date(ev))]
    elif (e_date - s_date).days > 28:
        # Plage > 28j (ex. YTD = 165j) : Brevo refuse les plages longues en 1 appel.
        # _brevo_year_events découpe automatiquement en fenêtres de 28j et met en cache.
        all_year_events = _brevo_year_events(year)
        period_events = [ev for ev in all_year_events
                         if (lambda d: d and s_date <= d <= e_date)(parse_ev_date(ev))]
    else:
        # Cache froid + plage courte (≤28j) : fetch direct sur la période (1 appel Brevo rapide)
        period_events = _brevo_events_paginate({'tags': 'club-member', 'event': 'delivered'},
                                               s_date.isoformat(), e_date.isoformat())
        all_year_events = None  # pas encore disponible
        # Pré-chauffer le cache annuel en arrière-plan pour les prochains changements de période
        def _warm_year():
            try:
                _brevo_year_events(year)
            except Exception:
                pass
        threading.Thread(target=_warm_year, daemon=True).start()

    # Séries : activations uniques par bucket de granularité
    # Déduplication : 1 lead = (email, templateId) par mois — un même membre peut compter
    # plusieurs fois s'il a activé des avantages différents (templates différents).
    bucket_seen        = {}  # {bucket_key: set((email, offer_id))}
    monthly_seen_total = {}  # {YYYY-MM: set((email, offer_id))}
    all_emails_period  = set()  # emails uniques (pour membersUnique, indépendant des offres)

    for ev in period_events:
        if ev.get('event') in ('loadedByProxy', 'proxy'):
            continue
        d = parse_ev_date(ev)
        if not d:
            continue
        email = (ev.get('email') or '').lower().strip()
        if not email or not _brevo_email_ok(email):
            continue
        if partner and not _ev_matches_partner(partner, ev_subject(ev), (ev.get('tag') or '').strip()):
            continue
        # templateId identifie l'offre/avantage — fallback sur subject si absent
        offer_id = ev.get('templateId') or (ev.get('subject') or '').strip()
        bk = _bucket(d, gran)
        bucket_seen.setdefault(bk, set()).add((email, offer_id))
        mk = f'{d.year}-{d.month:02d}'
        monthly_seen_total.setdefault(mk, set()).add((email, offer_id))
        all_emails_period.add(email)

    series_counts = {bk: len(pairs) for bk, pairs in bucket_seen.items()}
    # Total = somme des (email, offre) uniques par mois
    total  = sum(len(s) for s in monthly_seen_total.values())
    result = {'total': total, 'series': _series_from_counts(series_counts)}

    if partner is None:
        monthly_seen    = {f'{year}-{m:02d}': set() for m in range(1, 13)}
        all_emails_year = set()
        # Utiliser les events annuels si disponibles, sinon period_events en fallback
        events_for_year = (all_year_events if all_year_events is not None else period_events)

        for ev in events_for_year:
            if ev.get('event') in ('loadedByProxy', 'proxy'):
                continue
            d = parse_ev_date(ev)
            if not d or d.year != year:
                continue
            email = (ev.get('email') or '').lower().strip()
            if not email or not _brevo_email_ok(email):
                continue
            offer_id = ev.get('templateId') or (ev.get('subject') or '').strip()
            ym = f'{year}-{d.month:02d}'
            if ym in monthly_seen:
                monthly_seen[ym].add((email, offer_id))
                all_emails_year.add(email)

        year_total = sum(len(s) for s in monthly_seen.values())
        result['monthly']            = [{'month': k, 'value': len(monthly_seen[k])} for k in sorted(monthly_seen)]
        result['target']             = 2085
        result['membersUnique']      = len(all_emails_period)
        result['leadsPerMember']     = round(total / len(all_emails_period), 2) if all_emails_period else 0
        result['membersTotalYear']   = len(all_emails_year)
        result['leadsTotalYear']     = year_total
        result['leadsPerMemberYear'] = round(year_total / len(all_emails_year), 2) if all_emails_year else 0

    # TTL court si vide (possible erreur API), long si données présentes
    _cache_set(cache_key, result, 3600 if total > 0 else 300)
    return result


def _brevo_newsletter_compute(start, end, partner=None):
    """Performances newsletters Club ACL via API Brevo.
    Source : /v3/emailCampaigns (filtre NL_CLUB_CAMPAIGN_PATTERN) + /clicksDetail.
    Retourne la même structure JSON que l'ancienne _club_newsletter()."""
    if not BREVO_API_KEY:
        return {'delivered': 0, 'openRate': 0, 'totalClicks': 0, 'avgCtr': 0}

    cache_key = f'brevo_nl:{start}:{end}:{partner["key"] if partner else "all"}'
    cached = _cache_get(cache_key)
    if cached:
        return cached

    s_date = datetime.date.fromisoformat(start)
    e_date = datetime.date.fromisoformat(end)

    # 1. Récupérer les campagnes depuis le cache annuel et filtrer sur la période
    year_campaigns = _brevo_year_campaigns(e_date.year)
    if s_date.year != e_date.year:
        year_campaigns = _brevo_year_campaigns(s_date.year) + year_campaigns
    campaigns = []
    for c in year_campaigns:
        try:
            d = datetime.date.fromisoformat((c.get('sentDate') or '')[:10])
        except ValueError:
            print(f'[WARN] NL compute — campagne ignorée sentDate invalide : '
                  f'id={c.get("id")} name={c.get("name")!r} sentDate={c.get("sentDate")!r}', flush=True)
            continue
        if s_date <= d <= e_date:
            campaigns.append(c)

    empty = {'delivered': 0, 'openRate': 0, 'totalClicks': 0, 'uniqueClicks': 0, 'avgCtr': 0}
    if not campaigns:
        if partner:
            empty['sends'] = []
        # TTL court — l'absence de campagnes peut être due à une erreur API ou à un cache vide
        _cache_set(cache_key, empty, 300)
        return empty

    nl_patterns = partner['nl_url_patterns'] if partner else None

    # 2. Agréger statistiques globales + clics par partenaire
    total_delivered = 0
    open_weighted   = 0.0
    open_base       = 0
    total_clicks    = 0
    unique_emails   = set()
    ctr_values      = []
    sends           = []

    for camp in campaigns:
        cid    = camp['id']
        cname  = camp.get('name', '')
        gstats = (camp.get('statistics') or {}).get('globalStats', {})
        deliv  = int(gstats.get('delivered', 0))
        u_open = int(gstats.get('uniqueOpens', gstats.get('uniqueViews', 0)))

        total_delivered += deliv
        if deliv:
            open_weighted += (u_open / deliv * 100) * deliv
            open_base     += deliv

        if nl_patterns:
            camp_clicks = 0
            camp_unique = set()
            approx_uniq = 0
            for lobj in _brevo_campaign_clicks_cached(cid):
                url = (lobj.get('link') or lobj.get('url') or '')
                if not _match_nl_url(nl_patterns, url):
                    continue
                clickers = lobj.get('clickers')
                if isinstance(clickers, list):
                    for em in clickers:
                        em = str(em).lower().strip()
                        if em and '@' in em:
                            camp_clicks += 1
                            camp_unique.add(em)
                else:
                    camp_clicks += int(lobj.get('totalClicks', lobj.get('clicked', 0)))
                    approx_uniq += int(lobj.get('uniqueClicks', 0))

            final_uniq = len(camp_unique) if camp_unique else approx_uniq
            total_clicks += camp_clicks
            unique_emails.update(camp_unique)
            if deliv and camp_clicks:
                ctr_values.append(camp_clicks / deliv * 100)

            sends.append({
                'label':        cname,
                'delivered':    deliv,
                'openRate':     round(u_open / deliv * 100, 2) if deliv else 0,
                'clickRate':    round(camp_clicks / deliv * 100, 2) if deliv else 0,
                'clicks':       camp_clicks,
                'uniqueClicks': final_uniq,
            })
        else:
            # Vue globale (sans partenaire) : stats de clics depuis globalStats de la campagne
            g_uniq = int(gstats.get('uniqueClicks', gstats.get('clickers', 0)))
            total_clicks += g_uniq
            if deliv and g_uniq:
                ctr_values.append(g_uniq / deliv * 100)

    open_rate = round(open_weighted / open_base, 2) if open_base else 0
    avg_ctr   = round(sum(ctr_values) / len(ctr_values), 2) if ctr_values else 0

    out = {
        'delivered':    total_delivered,
        'openRate':     open_rate,
        'totalClicks':  total_clicks,
        'uniqueClicks': len(unique_emails),
        'avgCtr':       avg_ctr,
    }
    if partner:
        out['sends'] = sends

    _cache_set(cache_key, out, 3600)
    return out


def _ga4_club_filter(partner):
    """Construit le dimensionFilter GA4 : pagePath CONTAINS partenaire,
    ou orGroup BEGINS_WITH sur les préfixes club pour la vue globale."""
    if partner:
        return {
            'filter': {
                'fieldName': 'pagePath',
                'stringFilter': {'matchType': 'CONTAINS', 'value': partner['ga4'], 'caseSensitive': False},
            }
        }
    return {
        'orGroup': {
            'expressions': [
                {'filter': {'fieldName': 'pagePath',
                            'stringFilter': {'matchType': 'BEGINS_WITH', 'value': pfx}}}
                for pfx in _CLUB_GA4_PREFIXES
            ]
        }
    }


def _ga4_donut(property_id, start, end, dim, metric, dfilter, top=8):
    """Retourne [{'label','value'}] trié desc, limité à top."""
    data = _ga4_run_report(
        property_id, start, end, [dim], [metric],
        dimension_filter=dfilter,
        order_bys=[{'metric': {'metricName': metric}, 'desc': True}],
        limit=top,
    )
    out = []
    if data:
        for row in data.get('rows', []):
            out.append({
                'label': row['dimensionValues'][0]['value'],
                'value': int(float(row['metricValues'][0]['value'])),
            })
    return out


def _club_ga4(start, end, partner=None):
    """KPIs GA4 (views, users, engaged sessions, sessions) + 4 donuts,
    filtrés sur le partenaire (pagePath CONTAINS) ou la section club globale."""
    headers = _google_headers()
    if not headers:
        return {'error': 'Google non connecté'}
    dfilter = _ga4_club_filter(partner)

    kpi = _ga4_run_report(
        GA4_PROPERTY, start, end, [],
        ['screenPageViews', 'totalUsers', 'engagedSessions', 'sessions'],
        dimension_filter=dfilter,
    )
    views = users = engaged = sessions = 0
    if kpi and kpi.get('rows'):
        v = kpi['rows'][0]['metricValues']
        views    = int(float(v[0]['value']))
        users    = int(float(v[1]['value']))
        engaged  = int(float(v[2]['value']))
        sessions = int(float(v[3]['value']))

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        f_lang = ex.submit(_ga4_donut, GA4_PROPERTY, start, end, 'language', 'screenPageViews', dfilter)
        f_ctry = ex.submit(_ga4_donut, GA4_PROPERTY, start, end, 'country', 'engagedSessions', dfilter)
        f_chan = ex.submit(_ga4_donut, GA4_PROPERTY, start, end, 'sessionDefaultChannelGroup', 'engagedSessions', dfilter)
        f_dev  = ex.submit(_ga4_donut, GA4_PROPERTY, start, end, 'deviceCategory', 'engagedSessions', dfilter)
        languages = f_lang.result()
        countries = f_ctry.result()
        channels  = f_chan.result()
        devices   = f_dev.result()

    return {
        'views':           views,
        'totalUsers':      users,
        'engagedSessions': engaged,
        'sessions':        sessions,
        'languages':       languages,
        'countries':       countries,
        'channels':        channels,
        'devices':         devices,
    }


# Champs Meta Ads (identifiants officiels Supermetrics FA) -> nom utilisé dans le code
_CLUB_META_DAY = [('Date', 'date'), ('adcampaign_name', 'campaign_name'), ('adset_name', 'adset_name'),
                  ('action_link_click', 'link_click')]
_CLUB_META_TOT = [('adcampaign_name', 'campaign_name'), ('adset_name', 'adset_name'),
                  ('action_link_click', 'link_click'), ('impressions', 'impressions'), ('reach', 'reach')]
_CLUB_META_AD  = [('ad_id', 'ad_id'), ('ad_name', 'ad_name'), ('adset_name', 'adset_name'),
                  ('adcampaign_name', 'campaign_name'), ('action_link_click', 'link_click'),
                  ('impressions', 'impressions'), ('reach', 'reach'), ('link_CTR', 'ctr_link')]
# Même règle que keep() ci-dessous ; « =@ » = contient, sans tenir compte des majuscules
_CLUB_META_FILTER = 'adcampaign_name =@ offre OR adcampaign_name =@ avantage'


def _sm_named(rows, columns):
    """Lignes Supermetrics -> dicts nommés par position (les colonnes suivent l'ordre demandé).
    La première ligne (titres des colonnes) et les lignes de longueur inattendue sont écartées."""
    names = [n for _, n in columns]
    out = []
    for i, row in enumerate(rows or []):
        if not isinstance(row, list) or len(row) != len(names):
            continue
        if i == 0 and all(isinstance(v, str) for v in row) and not any(_is_num(v) for v in row):
            continue
        out.append(dict(zip(names, row)))
    return out


def _is_num(v):
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def _club_meta(start, end, gran, partner=None):
    """Meta Ads SOME×CLUB via Supermetrics FBA. Filtre adset partenaire optionnel.
    Images en best-effort via Graph API si FB_TOKEN est disponible."""
    if not SUPERMETRICS_API_KEY:
        return {'error': 'SUPERMETRICS_API_KEY manquant'}

    sm_account = SUPERMETRICS_FA_ACCOUNT

    def keep(campaign_name):
        n = (campaign_name or '').lower()
        return 'offre' in n or 'avantage' in n

    def lc_val(row):
        """Clics liens — tente plusieurs noms de champ Supermetrics."""
        return int(_n(row.get('link_click') or row.get('link_clicks') or row.get('inline_link_clicks', 0)))

    link_clicks = reach = impressions = 0
    ctr = 0.0
    clicks_counts = {}
    by_partner = {}
    ad_metrics = {}
    sm_errors = []
    has_data = False  # au moins une row a matché le filtre partenaire

    # Les 3 requêtes sont identiques pour la vue globale et pour chaque partenaire (le partenaire est filtré
    # ici, en Python) : grâce au cache de _supermetrics_query, une période n'est lue qu'une fois.
    # Filtre côté Supermetrics : seules les campagnes « offre » / « avantage » sont renvoyées (et décomptées).
    sm_settings = {'filter': _CLUB_META_FILTER}

    # 1) Série journalière des clics
    rows_d, sc_d, err_d = _supermetrics_query('FA', sm_account, [f for f, _ in _CLUB_META_DAY], start, end,
                                              max_rows=5000, settings=sm_settings)
    if err_d:
        sm_errors.append(f'daily: {err_d}')
    else:
        for row in _sm_named(rows_d, _CLUB_META_DAY):
            if not keep(row.get('campaign_name', '')):
                continue
            if partner and not _match(partner['meta'], row.get('adset_name', '')):
                continue
            has_data = True
            d = _fr_dt_iso(row.get('date', ''))
            if not d:
                continue
            b = _bucket(d, gran)
            clicks_counts[b] = clicks_counts.get(b, 0) + lc_val(row)

    # 2) Totaux période (niveau adset, agrégé sur la plage)
    rows_t, sc_t, err_t = _supermetrics_query('FA', sm_account, [f for f, _ in _CLUB_META_TOT], start, end,
                                              max_rows=2000, settings=sm_settings)
    if err_t:
        sm_errors.append(f'totals: {err_t}')
    else:
        for row in _sm_named(rows_t, _CLUB_META_TOT):
            if not keep(row.get('campaign_name', '')):
                continue
            aset = row.get('adset_name', '')
            camp = row.get('campaign_name', '')
            if partner and not (_match(partner['meta'], aset) or _match(partner['meta'], camp)):
                continue
            has_data = True
            lc = lc_val(row)
            rc = int(_n(row.get('reach', 0)))
            im = int(_n(row.get('impressions', 0)))
            link_clicks += lc
            reach       += rc
            impressions += im
            if not partner:
                camp = row.get('campaign_name', '')
                pk = _resolve_partner_from_adset(aset) or _resolve_partner_from_adset(camp)
                if pk:
                    agg = by_partner.setdefault(pk, {
                        'label': _CLUB_PARTNERS_RAW[pk]['label'],
                        'linkClicks': 0, 'impressions': 0, 'reach': 0,
                    })
                    agg['linkClicks'] += lc
                    agg['impressions'] += im
                    agg['reach'] += rc
        ctr = round(link_clicks / impressions * 100, 2) if impressions else 0

    # 3) Niveau ad — grille de publicités
    rows_a, sc_a, err_a = _supermetrics_query('FA', sm_account, [f for f, _ in _CLUB_META_AD], start, end,
                                              max_rows=500, settings=sm_settings)
    if err_a:
        sm_errors.append(f'ads: {err_a}')
    else:
        for row in _sm_named(rows_a, _CLUB_META_AD):
            if not keep(row.get('campaign_name', '')):
                continue
            if partner and not (_match(partner['meta'], row.get('adset_name', '')) or _match(partner['meta'], row.get('campaign_name', ''))):
                continue
            has_data = True
            ad_id = str(row.get('ad_id', '')).strip()
            if not ad_id or ad_id in ('', 'ad_id', 'Ad ID'):
                continue
            ad_metrics[ad_id] = {
                'name':        row.get('ad_name', ''),
                'linkClicks':  lc_val(row),
                'impressions': int(_n(row.get('impressions', 0))),
                'reach':       int(_n(row.get('reach', 0))),
                'ctr':         round(float(_n(row.get('ctr_link') or row.get('ctr', 0))), 2),
                'image':       '',
            }

    # Images via Graph API (best effort — sans bloquer si token absent ou expiré)
    token = _fb_token()
    if token and ad_metrics and FB_ACCOUNTS:
        imgs = _fb_ad_images(FB_ACCOUNTS[0], token, list(ad_metrics.keys()))
        for ad_id, m in ad_metrics.items():
            m['image'] = imgs.get(ad_id, '')

    ads = sorted(ad_metrics.values(), key=lambda a: a['linkClicks'], reverse=True)

    out = {
        'linkClicks':   link_clicks,
        'reach':        reach,
        'impressions':  impressions,
        'ctr':          ctr,
        'clicksSeries': _series_from_counts(clicks_counts),
        'ads':          ads,
    }
    if not partner:
        out['byPartner'] = sorted(by_partner.values(), key=lambda x: x['linkClicks'], reverse=True)
    else:
        out['noCampaign'] = not has_data
    if sm_errors:
        out['_smErrors'] = sm_errors
    return out


def _fr_dt_iso(s):
    """date_start Meta = 'YYYY-MM-DD' → date."""
    if not s:
        return None
    try:
        return datetime.date.fromisoformat(s[:10])
    except ValueError:
        return None


def _resolve_partner_from_adset(adset_name):
    """Retourne la clé partenaire correspondant à un nom d'ad set, ou None."""
    for key in _CLUB_PARTNERS_RAW:
        cfg = _partner_cfg(key)
        if _match(cfg['meta'], adset_name):
            return key
    return None


def _fb_ad_images(account_id, token, ad_ids):
    """Récupère l'URL d'image des creatives pour une liste d'ads. Caché 1h."""
    if not ad_ids:
        return {}
    cache_key = f'fb-creatives:{account_id}'
    cached = _cache_get(cache_key)
    cache = cached.get('imgs', {}) if cached else {}
    missing = [a for a in ad_ids if a not in cache]
    if missing:
        r = _get(f'{FB_GRAPH}/{account_id}/ads', params={
            'access_token': token,
            'fields': 'id,creative{thumbnail_url,image_url,object_story_spec}',
            'thumbnail_width': 300, 'thumbnail_height': 300,
            'limit': 200,
        })
        if r.ok:
            for ad in r.json().get('data', []):
                cr = ad.get('creative', {}) or {}
                img = cr.get('image_url')
                if not img:
                    spec = cr.get('object_story_spec', {}) or {}
                    img = (spec.get('link_data', {}) or {}).get('picture')
                if not img:
                    img = cr.get('thumbnail_url', '')
                cache[ad.get('id')] = img or ''
        _cache_set(cache_key, {'imgs': cache}, 3600)
    return {a: cache.get(a, '') for a in ad_ids}


# ── Routes ──────────────────────────────────────────────────────────────────────

@app.route('/club-diag')
@require_internal_token
def club_diag():
    """Diagnostic Brevo club : 1 seul appel pour économiser le quota."""
    if not BREVO_API_KEY:
        return jsonify({'error': 'BREVO_API_KEY absent'}), 500
    hdrs  = {'api-key': BREVO_API_KEY, 'Accept': 'application/json'}
    start = request.args.get('start', '2026-05-01')
    end   = request.args.get('end',   '2026-06-12')
    try:
        r    = _get(f'{_BREVO_CLUB_BASE}/smtp/statistics/events', headers=hdrs,
                    params={'tags': 'club-member', 'startDate': start, 'endDate': end,
                            'limit': 5, 'sort': 'desc'})
        body = r.json() if r.ok else {}
        return jsonify({
            'status':      r.status_code,
            'rl_rem':      r.headers.get('x-sib-ratelimit-remaining'),
            'rl_reset':    r.headers.get('x-sib-ratelimit-reset'),
            'count':       len(body.get('events', [])),
            'sample':      body.get('events', [])[:3],
            'brevo_error': body.get('message') if not r.ok else None,
        })
    except Exception as e:
        return jsonify({'error': str(e)})


@app.route('/leads-test')
@require_internal_token
def leads_test():
    """Debug leads : appel brut à l'API Brevo + recompute sans cache."""
    start = request.args.get('start', (datetime.date.today() - datetime.timedelta(days=30)).isoformat())
    end   = request.args.get('end',   datetime.date.today().isoformat())
    gran  = request.args.get('gran',  'day')
    try:
        year = datetime.date.fromisoformat(end).year
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    leads_key = f'brevo_leads:{start}:{end}:{gran}:all'
    year_key  = f'brevo_ev_raw:{year}'
    with _API_CACHE_LOCK:
        year_was_cached = year_key in _API_CACHE
        _API_CACHE.pop(leads_key, None)
        _API_CACHE.pop(year_key,  None)

    # Appel direct à l'API Brevo — montre le statut HTTP et la réponse brute
    hdrs = {'api-key': BREVO_API_KEY, 'Accept': 'application/json'}
    try:
        r = _get(f'{_BREVO_CLUB_BASE}/smtp/statistics/events', headers=hdrs,
                 params={'tags': 'club-member', 'event': 'delivered',
                         'startDate': start, 'endDate': end,
                         'limit': 10, 'sort': 'desc'})
        brevo_status  = r.status_code
        brevo_ok      = r.ok
        brevo_sample  = r.text[:800]
        brevo_rl_rem  = r.headers.get('x-sib-ratelimit-remaining', 'n/a')
        try:
            parsed = r.json().get('events', []) if r.ok else []
        except Exception:
            parsed = []
    except Exception as e:
        brevo_status, brevo_ok, brevo_sample, brevo_rl_rem, parsed = 0, False, str(e), 'n/a', []

    result = _brevo_leads_compute(start, end, gran, None)

    return jsonify({
        'period':              {'start': start, 'end': end},
        'year_was_cached':     year_was_cached,
        'brevo_status':        brevo_status,
        'brevo_ok':            brevo_ok,
        'brevo_rl_remaining':  brevo_rl_rem,
        'brevo_sample':        brevo_sample,
        'brevo_events_count':  len(parsed),
        'computed_total':      result.get('total'),
        'computed_error':      result.get('error'),
    })


@app.route('/nl-test')
@require_internal_token
def nl_test():
    """Diagnostic newsletter : force recompute sans cache et affiche le détail étape par étape."""
    start = request.args.get('start', (datetime.date.today() - datetime.timedelta(days=30)).isoformat())
    end   = request.args.get('end',   datetime.date.today().isoformat())
    try:
        year   = datetime.date.fromisoformat(end).year
        s_date = datetime.date.fromisoformat(start)
        e_date = datetime.date.fromisoformat(end)
    except ValueError as e:
        return jsonify({'error': f'Dates invalides : {e}'}), 400

    camp_key = f'brevo_camp_raw:{year}'
    nl_key   = f'brevo_nl:{start}:{end}:all'
    with _API_CACHE_LOCK:
        _API_CACHE.pop(camp_key, None)
        _API_CACHE.pop(nl_key,   None)

    year_camps = _brevo_year_campaigns(year)
    period_camps = []
    for c in year_camps:
        try:
            d = datetime.date.fromisoformat((c.get('sentDate') or '')[:10])
        except ValueError:
            continue
        if s_date <= d <= e_date:
            period_camps.append(c)

    camp_debug = []
    for c in period_camps:
        gstats = (c.get('statistics') or {}).get('globalStats', {})
        camp_debug.append({
            'name':         c.get('name'),
            'sentDate':     (c.get('sentDate') or '')[:10],
            'has_stats':    bool(c.get('statistics')),
            'delivered':    int(gstats.get('delivered', 0)),
            'uniqueClicks': int(gstats.get('uniqueClicks', gstats.get('clickers', 0))),
        })

    result = _brevo_newsletter_compute(start, end, None)
    return jsonify({
        'period':               {'start': start, 'end': end},
        'year_campaigns_total': len(year_camps),
        'period_campaigns':     camp_debug,
        'computed':             result,
    })


@app.route('/nl-diag')
@require_internal_token
def nl_diag():
    """Diagnostic newsletter : globalStats des campagnes matching NL_CLUB_CAMPAIGN_PATTERN."""
    if not BREVO_API_KEY:
        return jsonify({'error': 'BREVO_API_KEY absent'}), 500
    hdrs    = {'api-key': BREVO_API_KEY, 'Accept': 'application/json'}
    pattern = NL_CLUB_CAMPAIGN_PATTERN.lower()
    matched, offset = [], 0
    try:
        while len(matched) < 5:
            r = _get(f'{_BREVO_CLUB_BASE}/emailCampaigns', headers=hdrs, params={
                'status': 'sent', 'limit': 50, 'offset': offset,
                'sort': 'desc', 'statistics': 'globalStats',
            })
            if not r.ok:
                return jsonify({'error': r.status_code, 'body': r.text[:500]})
            batch = r.json().get('campaigns', [])
            if not batch:
                break
            for c in batch:
                if pattern in (c.get('name') or '').lower():
                    gstats = (c.get('statistics') or {}).get('globalStats', {})
                    matched.append({
                        'id':    c.get('id'),
                        'name':  c.get('name'),
                        'sent':  c.get('sentDate', '')[:10],
                        'gstats': gstats,
                    })
                    if len(matched) >= 5:
                        break
            if len(batch) < 50:
                break
            offset += 50
    except Exception as e:
        return jsonify({'error': str(e)})
    return jsonify({'pattern': NL_CLUB_CAMPAIGN_PATTERN, 'found': len(matched), 'campaigns': matched})


@app.route('/club-partners/debug-fba')
@require_internal_token
def club_partners_debug_fba():
    """Debug : teste plusieurs formats d'ID de compte Supermetrics FA pour trouver le bon."""
    if not SUPERMETRICS_API_KEY:
        return jsonify({'error': 'SUPERMETRICS_API_KEY manquant'})
    start, end = _date_range()
    fields = ['campaign_name', 'adset_name', 'impressions']
    # Tester plusieurs formats d'ID de compte publicitaire
    candidates = {
        'profil_perso':      SUPERMETRICS_FA_ACCOUNT,
        'ad_account_num':    '1192620784140333',
        'ad_account_act':    'act_1192620784140333',
    }
    results = {}
    for label, cid in candidates.items():
        rows, schema, err = _supermetrics_query('FA', cid, fields, start, end, max_rows=3)
        results[label] = {
            'id':    cid,
            'error': err,
            'schema': schema,
            'rows':  _sm_rows_to_dicts(rows, schema or fields) if rows else [],
        }
    return jsonify({'start': start, 'end': end, 'results': results})


@app.route('/club-partners/debug-campaigns')
@require_internal_token
def club_partners_debug_campaigns():
    """Debug : liste tous les noms de campagnes Meta Ads sans filtre."""
    if not SUPERMETRICS_API_KEY:
        return jsonify({'error': 'SUPERMETRICS_API_KEY manquant'})
    start, end = _date_range()
    rows, schema, err = _supermetrics_query(
        'FA', SUPERMETRICS_FA_ACCOUNT,
        ['campaign_name', 'impressions', 'link_click'],
        start, end, max_rows=200
    )
    if err:
        return jsonify({'error': err})
    dicts = _sm_rows_to_dicts(rows, schema or ['campaign_name', 'impressions', 'link_click'])
    # Dédupliquer par nom de campagne + exclure la ligne d'en-tête Supermetrics
    seen, campaigns = set(), []
    for r in dicts:
        name = (r.get('campaign_name') or '').strip()
        if not name or name.lower() in ('campaign name', 'campaign_name'):
            continue
        if name not in seen:
            seen.add(name)
            matches_keep = 'some' in name.lower() and 'club' in name.lower()
            campaigns.append({
                'name':         name,
                'impressions':  int(_n(r.get('impressions', 0))),
                'link_clicks':  int(_n(r.get('link_click', 0))),
                'matches_filter': matches_keep,
            })
    campaigns.sort(key=lambda x: x['impressions'], reverse=True)
    return jsonify({
        'account': SUPERMETRICS_FA_ACCOUNT,
        'period':  {'start': start, 'end': end},
        'total_campaigns': len(campaigns),
        'matching_filter': sum(1 for c in campaigns if c['matches_filter']),
        'campaigns': campaigns,
    })


@app.route('/club-partners/list')
def club_partners_list():
    """Liste des partenaires configurés + ceux découverts dans les sheets."""
    configured = []
    for key in _CLUB_PARTNERS_RAW:
        cfg = _partner_cfg(key)
        configured.append({
            'key':       key,
            'label':     cfg['label'],
            'token':     cfg['token'],
            'shareUrl':  _share_url(cfg['token']),
            'configured': True,
        })

    # Découverte : valeurs distinctes non couvertes par la config
    discovered = set()
    try:
        for row in _fetch_sheet_rows(LEADS_SHEET_ID, LEADS_GIDS['leads']):
            v = (row.get('Partenaire') or '').strip()
            if v and not _resolve_partner_from_leads(v):
                discovered.add(v[:60])
    except Exception:
        pass

    return jsonify({
        'partners':   sorted(configured, key=lambda p: p['label']),
        'discovered': sorted(discovered)[:50],
    })


def _resolve_partner_from_leads(value):
    for key in _CLUB_PARTNERS_RAW:
        if _match(_partner_cfg(key)['leads'], value):
            return key
    return None


def _club_payload(start, end, gran, partner=None):
    """Assemble les 4 briques en parallèle, chaque échec isolé."""
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
    f_leads = ex.submit(_club_leads, start, end, gran, partner)
    f_nl    = ex.submit(_club_newsletter, start, end, partner)
    f_ga4   = ex.submit(_club_ga4, start, end, partner)
    f_meta  = ex.submit(_club_meta, start, end, gran, partner)

    def safe(f):
        try:
            return f.result(timeout=25)
        except concurrent.futures.TimeoutError:
            return {'error': 'timeout', 'total': 0, 'series': []}
        except BaseException as e:
            return {'error': str(e)[:200]}

    result = {
        'leads':      safe(f_leads),
        'ga4':        safe(f_ga4),
        'newsletter': safe(f_nl),
        'meta':       safe(f_meta),
    }
    ex.shutdown(wait=False)  # ne pas bloquer sur les threads encore en cours
    return result


def _compute_partner_leads_from_cache(start, end):
    """Agrège les leads par partenaire depuis le cache Brevo annuel uniquement.
    Ne fait aucun appel réseau — retourne [] si le cache est froid."""
    try:
        s_date = datetime.date.fromisoformat(start)
        e_date = datetime.date.fromisoformat(end)
        year   = e_date.year
        year_hit = _cache_get(f'brevo_ev_raw:{year}')
        if year_hit is None:
            return []  # cache froid — disponible au prochain appel
        period_events = []
        for ev in year_hit.get('events', []):
            try:
                d = datetime.date.fromisoformat((ev.get('date') or '')[:10])
                if s_date <= d <= e_date:
                    period_events.append(ev)
            except (ValueError, TypeError):
                pass
        partner_cfgs = {k: _partner_cfg(k) for k in _CLUB_PARTNERS_RAW}
        ptn_monthly  = {k: {} for k in _CLUB_PARTNERS_RAW}
        for ev in period_events:
            if ev.get('event') in ('loadedByProxy', 'proxy'):
                continue
            email = (ev.get('email') or '').lower().strip()
            if not email or not _brevo_email_ok(email):
                continue
            subj    = (ev.get('subject') or '').strip()
            tag_str = (ev.get('tag') or '').strip()
            try:
                d = datetime.date.fromisoformat((ev.get('date') or '')[:10])
            except (ValueError, TypeError):
                continue
            mk = f'{d.year}-{d.month:02d}'
            for k, cfg in partner_cfgs.items():
                if _ev_matches_partner(cfg, subj, tag_str):
                    ptn_monthly[k].setdefault(mk, set()).add(email)
        return sorted(
            [{'key': k, 'label': _CLUB_PARTNERS_RAW[k]['label'],
              'leads': sum(len(s) for s in ptn_monthly[k].values())}
             for k in _CLUB_PARTNERS_RAW if sum(len(s) for s in ptn_monthly[k].values()) > 0],
            key=lambda x: x['leads'], reverse=True
        )
    except Exception:
        return []


@app.route('/club-partners/global')
def club_partners_global():
    start, end = _date_range()
    gran = _granularity()
    key = f'club:global:{start}:{end}:{gran}'
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)
    try:
        data = _club_payload(start, end, gran, partner=None)
    except Exception as e:
        data = {
            'leads':      {'error': str(e)[:200], 'total': 0, 'series': []},
            'ga4':        {'error': str(e)[:200]},
            'newsletter': {'error': str(e)[:200], 'delivered': 0, 'openRate': 0, 'totalClicks': 0, 'avgCtr': 0},
            'meta':       {'error': str(e)[:200]},
        }
    # Leads par partenaire — uniquement depuis le cache (ne rallonge pas le timeout)
    bp = _compute_partner_leads_from_cache(start, end)
    if bp and isinstance(data.get('leads'), dict):
        data['leads']['byPartner'] = bp

    leads_total = (data.get('leads') or {}).get('total', 0)
    nl_error    = bool((data.get('newsletter') or {}).get('error'))
    _cache_set(key, data, 3600 if (leads_total > 0 and not nl_error) else 300)
    return jsonify(data)


@app.route('/club-partners/partner')
def club_partners_partner():
    token = request.args.get('t')
    pkey = request.args.get('p')  # usage interne (dashboard Marcom)
    if token:
        key, cfg = _partner_from_token(token)
    elif pkey:
        cfg = _partner_cfg(pkey)
        key = pkey if cfg else None
    else:
        return jsonify({'error': 'Token manquant'}), 400
    if not cfg:
        return jsonify({'error': 'Partenaire ou token inconnu'}), 404

    start, end = _date_range()
    gran = _granularity()
    cache_key = f'club:{key}:{start}:{end}:{gran}'
    cached = _cache_get(cache_key)
    if cached:
        return jsonify(cached)
    try:
        data = _club_payload(start, end, gran, partner=cfg)
    except Exception as e:
        data = {
            'leads':      {'error': str(e)[:200], 'total': 0, 'series': []},
            'ga4':        {'error': str(e)[:200]},
            'newsletter': {'error': str(e)[:200], 'delivered': 0, 'openRate': 0, 'totalClicks': 0, 'avgCtr': 0},
            'meta':       {'error': str(e)[:200]},
        }
    data['partner'] = {'key': key, 'label': cfg['label']}
    leads_total = (data.get('leads') or {}).get('total', 0)
    nl_error    = bool((data.get('newsletter') or {}).get('error'))
    _cache_set(cache_key, data, 3600 if (leads_total > 0 and not nl_error) else 300)
    return jsonify(data)


@app.route('/club-partners/debug/leads-sample')
@require_internal_token
def club_debug_leads_sample():
    """Endpoint de diagnostic : retourne un échantillon des événements Brevo club-member
    pour la période donnée, avec les champs subject, tag et messageId visibles.
    Usage : /club-partners/debug/leads-sample?start=2026-06-01&end=2026-06-15&limit=50"""
    if not BREVO_API_KEY:
        return jsonify({'error': 'BREVO_API_KEY manquant'}), 500
    start, end = _date_range()
    try:
        limit = min(int(request.args.get('limit', 50)), 200)
    except (ValueError, TypeError):
        limit = 50
    events = _brevo_events_paginate({'tags': 'club-member', 'event': 'delivered'},
                                    start, end)
    sample = []
    for ev in events[:limit]:
        sample.append({
            'date':       (ev.get('date') or '')[:10],
            'subject':    ev.get('subject') or '',
            'tag':        ev.get('tag') or '',
            'templateId': ev.get('templateId') or 0,
            'messageId':  ev.get('messageId') or '',
            'event':      ev.get('event') or '',
        })
    return jsonify({
        'period':       {'start': start, 'end': end},
        'total_fetched': len(events),
        'sample_size':   len(sample),
        'events':        sample,
    })


@app.route('/club-partners/debug/nl-patterns')
@require_internal_token
def club_debug_nl_patterns():
    """Diagnostic : pour un partenaire et une période, retourne les campagnes NL matchées,
    les URLs testées et les patterns nl_url_patterns utilisés.
    Usage : /club-partners/debug/nl-patterns                           → tous les partenaires + patterns
            /club-partners/debug/nl-patterns?p=autopolis&start=...&end=... → test détaillé
            /club-partners/debug/nl-patterns?t=<token>&start=...&end=...  → via token partenaire"""
    if not BREVO_API_KEY:
        return jsonify({'error': 'BREVO_API_KEY manquant'}), 500

    token = request.args.get('t')
    pkey  = request.args.get('p')

    if not token and not pkey:
        summary = {}
        for k, raw in _CLUB_PARTNERS_RAW.items():
            cfg = _partner_cfg(k)
            summary[k] = {
                'label':               raw['label'],
                'nl_url_patterns':     cfg['nl_url_patterns'],
                'has_explicit_patterns': 'nl_url_patterns' in raw,
                'leads_keywords':      cfg['leads'] if isinstance(cfg['leads'], list) else [cfg['leads']],
            }
        return jsonify({'partners_patterns': summary})

    if token:
        key, cfg = _partner_from_token(token)
    else:
        cfg = _partner_cfg(pkey)
        key = pkey if cfg else None

    if not cfg:
        return jsonify({'error': 'Partenaire ou token inconnu'}), 404

    start, end = _date_range()
    s_date = datetime.date.fromisoformat(start)
    e_date = datetime.date.fromisoformat(end)

    year_campaigns = _brevo_year_campaigns(e_date.year)
    if s_date.year != e_date.year:
        year_campaigns = _brevo_year_campaigns(s_date.year) + year_campaigns

    period_campaigns = []
    skipped_no_date  = []
    for c in year_campaigns:
        try:
            d = datetime.date.fromisoformat((c.get('sentDate') or '')[:10])
        except ValueError:
            skipped_no_date.append({'id': c.get('id'), 'name': c.get('name'), 'sentDate': c.get('sentDate')})
            continue
        if s_date <= d <= e_date:
            period_campaigns.append(c)

    nl_patterns = cfg['nl_url_patterns']
    result_campaigns = []
    for camp in period_campaigns:
        cid    = camp['id']
        cname  = camp.get('name', '')
        links  = _brevo_campaign_clicks_cached(cid)
        tested = []
        for lobj in links:
            url     = (lobj.get('link') or lobj.get('url') or '')
            matched = _match_nl_url(nl_patterns, url)
            m       = re.search(r'/offers/([^/?#]+)', url)
            slug    = m.group(1) if m else None
            tested.append({
                'url':     url,
                'slug':    slug,
                'matched': matched,
                'clicks':  int(lobj.get('totalClicks', lobj.get('clicked', 0))),
            })
        gstats = (camp.get('statistics') or {}).get('globalStats', {})
        result_campaigns.append({
            'id':             cid,
            'name':           cname,
            'sentDate':       (camp.get('sentDate') or '')[:10],
            'delivered':      int(gstats.get('delivered', 0)),
            'total_links':    len(tested),
            'matched_links':  sum(1 for t in tested if t['matched']),
            'matched_clicks': sum(t['clicks'] for t in tested if t['matched']),
            'matched_urls':   [t for t in tested if t['matched']],
            'all_urls':       tested,
        })

    return jsonify({
        'partner':              {'key': key, 'label': cfg['label']},
        'nl_url_patterns':      nl_patterns,
        'has_explicit_patterns': 'nl_url_patterns' in _CLUB_PARTNERS_RAW.get(key, {}),
        'period':               {'start': start, 'end': end},
        'campaigns_in_period':  len(period_campaigns),
        'skipped_no_date':      skipped_no_date,
        'campaigns':            result_campaigns,
    })


# ─────────────────────────────────────────────────────────────────────────────
# Partenaires Avantages Club — prompt IA
# ─────────────────────────────────────────────────────────────────────────────

def build_partners_prompt(data):
    period   = data.get('period', 30)
    d        = data.get('data', {})
    leads    = d.get('leads', {})
    nl       = d.get('newsletter', {})
    ga4      = d.get('ga4', {})
    meta     = d.get('meta', {})

    by_partner = leads.get('byPartner', [])
    total_leads      = leads.get('total', 0)
    members_unique   = leads.get('membersUnique', 0)
    leads_per_member = leads.get('leadsPerMember', 0)
    nl_open_rate     = nl.get('openRate', 0)
    nl_delivered     = nl.get('delivered', 0)
    ga4_sessions     = ga4.get('sessions', 0)
    meta_clicks      = meta.get('linkClicks', 0) if not meta.get('error') else 'N/A'

    partner_lines = ''
    if by_partner:
        sorted_p = sorted(by_partner, key=lambda x: x.get('leads', 0), reverse=True)
        for p in sorted_p[:15]:
            partner_lines += f"  - {p.get('label','?')}: {p.get('leads',0)} leads\n"

    return f"""Tu es analyste marketing pour l'ACL (Automobile Club du Luxembourg).
Analyse les performances du programme Avantages Club sur les {period} derniers jours.

## Données globales
- Leads générés : {total_leads}
- Membres uniques ayant cliqué : {members_unique}
- Leads par membre : {leads_per_member:.2f}
- Emails délivrés (newsletter Club) : {nl_delivered}
- Taux d'ouverture NL : {nl_open_rate:.1f}%
- Sessions GA4 pages partenaires : {ga4_sessions}
- Clics Meta Ads (programme Club) : {meta_clicks}

## Leads par partenaire (top 15)
{partner_lines or '  Données non disponibles'}

## Ta mission
Rédige une analyse concise en français (5 à 8 phrases maximum) qui :
1. Évalue la santé globale du programme (momentum, tendances clés)
2. Met en avant 2-3 partenaires aux performances remarquables (positifs ET négatifs)
3. Propose 1-2 actions concrètes prioritaires

Sois direct, factuel, et actionnable. Pas de mise en forme markdown — texte brut uniquement."""


# ─────────────────────────────────────────────────────────────────────────────
# PageSpeed Insights — Core Web Vitals pour acl.lu et autotouring.lu
# ─────────────────────────────────────────────────────────────────────────────

def _psi_history_append(results):
    """Sauvegarde un snapshot quotidien dans data/pagespeed-history.json via GitHub API.
    Tourne dans un thread daemon — non bloquant pour l'endpoint /pagespeed."""
    if not GITHUB_TOKEN:
        return
    try:
        import base64
        today = datetime.date.today().isoformat()

        def score(site_key, strategy):
            return (results.get(site_key) or {}).get(strategy, {}).get('performance')

        entry = {
            'date': today,
            'acl':  {'mobile': score('https://www.acl.lu', 'mobile'),
                     'desktop': score('https://www.acl.lu', 'desktop')},
            'auto': {'mobile': score('https://www.autotouring.lu', 'mobile'),
                     'desktop': score('https://www.autotouring.lu', 'desktop')},
        }

        api_url = f'https://api.github.com/repos/{GITHUB_REPO}/contents/{PSI_HISTORY_PATH}'
        headers = {
            'Authorization': f'token {GITHUB_TOKEN}',
            'Accept': 'application/vnd.github.v3+json',
        }

        r = requests.get(api_url, headers=headers, timeout=10, verify=_VERIFY)
        if r.ok:
            body    = r.json()
            history = json.loads(base64.b64decode(body['content']).decode())
            sha     = body['sha']
        else:
            history = []
            sha     = None

        # Remplacer l'entrée du jour si elle existe déjà
        history = [e for e in history if e.get('date') != today]
        history.append(entry)
        history = sorted(history, key=lambda e: e['date'])[-365:]  # max 1 an

        payload = {
            'message': f'pagespeed: snapshot {today}',
            'content': base64.b64encode(json.dumps(history, indent=2).encode()).decode(),
            'branch':  'main',
        }
        if sha:
            payload['sha'] = sha

        requests.put(api_url, headers=headers, json=payload, timeout=10, verify=_VERIFY)
    except Exception:
        pass  # silencieux — ne doit jamais faire planter /pagespeed


@app.route('/pagespeed/history')
def pagespeed_history():
    key    = 'pagespeed-history'
    cached = _cache_get(key)
    if cached:
        return jsonify(cached)
    try:
        r = requests.get(PSI_HISTORY_URL, timeout=10, verify=_VERIFY)
        if r.ok:
            data = r.json()
            _cache_set(key, data, 3600)
            return jsonify(data)
    except Exception:
        pass
    return jsonify([])


@app.route('/pagespeed')
def pagespeed():
    cache_key = 'pagespeed'
    cached = _cache_get(cache_key)
    if cached:
        return jsonify(cached)

    sites      = ['https://www.acl.lu', 'https://www.autotouring.lu']
    strategies = ['mobile', 'desktop']

    def fetch_psi(site, strategy):
        params = {'url': site, 'strategy': strategy}
        if GOOGLE_API_KEY:
            params['key'] = GOOGLE_API_KEY
        try:
            r = requests.get(
                'https://www.googleapis.com/pagespeedonline/v5/runPagespeed',
                params=params, timeout=60, verify=_VERIFY
            )
            if not r.ok:
                return {'error': f'HTTP {r.status_code}'}
            body  = r.json()
            lhr   = body.get('lighthouseResult', {})
            cats  = lhr.get('categories', {})
            audits = lhr.get('audits', {})
            perf  = cats.get('performance', {})
            score = perf.get('score')
            def av(k):
                return audits.get(k, {}).get('displayValue', '—')
            def nv(k):
                return audits.get(k, {}).get('numericValue')
            return {
                'performance': round(score * 100) if score is not None else None,
                'fcp':  av('first-contentful-paint'),
                'fcp_ms': nv('first-contentful-paint'),
                'lcp':  av('largest-contentful-paint'),
                'lcp_ms': nv('largest-contentful-paint'),
                'tbt':  av('total-blocking-time'),
                'tbt_ms': nv('total-blocking-time'),
                'cls':  av('cumulative-layout-shift'),
                'cls_v': nv('cumulative-layout-shift'),
                'si':   av('speed-index'),
                'si_ms': nv('speed-index'),
                'tti':  av('interactive'),
                'tti_ms': nv('interactive'),
            }
        except Exception as e:
            return {'error': str(e)}

    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futures = {(site, strat): ex.submit(fetch_psi, site, strat)
                   for site in sites for strat in strategies}

    for site in sites:
        results[site] = {}
        for strat in strategies:
            results[site][strat] = futures[(site, strat)].result()

    _cache_set(cache_key, results, 3600)
    # Snapshot historique asynchrone (non bloquant)
    threading.Thread(target=_psi_history_append, args=(results,), daemon=True).start()
    return jsonify(results)


# ── Wrike ─────────────────────────────────────────────────────────────────────

_WRIKE_BASE = 'https://app-eu.wrike.com/api/v4'


def _wrike_space_id(hdrs):
    """Résout l'ID de l'espace 'ACL Marcom', mis en cache 24 h.
    Retourne (id, None) si trouvé, (None, détail) sinon — détail est soit
    la liste des noms d'espaces disponibles, soit le statut HTTP Wrike en cas d'échec de l'appel."""
    cached = _cache_get('wrike:space_id')
    if cached:
        return cached.get('id'), None
    r = _get(f'{_WRIKE_BASE}/spaces', headers=hdrs)
    if not r.ok:
        return None, {'wrike_http_status': r.status_code, 'wrike_response': r.text[:300]}
    spaces = r.json().get('data', [])
    for s in spaces:
        if 'acl marcom' in s.get('title', '').lower():
            _cache_set('wrike:space_id', {'id': s['id']}, 86400)
            return s['id'], None
    return None, [s.get('title', '') for s in spaces]


# ── Matrice Cibles × Cycle de vie ────────────────────────────────────────────
_WRIKE_CF_TARGET_ID = 'IEAEN2QEJUANA4HL'  # "Public(s) cible(s)"
_WRIKE_CF_STAGE_ID  = 'IEAEN2QEJUANA4HP'  # "Cycle de vie"

_MATRIX_TARGETS = [
    'Jeunes (18-25)', 'Familles (-40)', 'Nouveaux arrivants', 'Seniors (60+)',
    'Employés', 'B2B', 'Hors cibles prioritaires',
]
_MATRIX_STAGES = ['1. Notoriété', '2. Acquisition', '3. Engagement', '4. Rétention']
_MATRIX_PRIORITY_TARGETS = {'Jeunes (18-25)', 'Familles (-40)', 'Nouveaux arrivants', 'Seniors (60+)'}


def _wrike_cf_values(folder, field_id):
    """Extrait les valeurs (liste de strings) d'un champ personnalisé Multiple.
    La valeur Wrike est une chaîne JSON encodant un tableau, ex: '["A","B"]'."""
    for cf in folder.get('customFields') or []:
        if cf.get('id') != field_id:
            continue
        raw = cf.get('value')
        if not raw:
            return []
        if isinstance(raw, list):
            return raw
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else [parsed]
        except (TypeError, ValueError):
            return [raw]
    return []


def _wrike_build_matrix(folders):
    """Construit la matrice cibles × cycle de vie à partir des dossiers-projets actifs."""
    cells = {f'{t}|{s}': [] for t in _MATRIX_TARGETS for s in _MATRIX_STAGES}
    unmapped_count = 0

    for folder in folders:
        proj = folder.get('project')
        if not proj:
            continue
        status = proj.get('status') or ''
        if status in ('Completed', 'Cancelled') or proj.get('completedDate'):
            continue

        targets = [t for t in _wrike_cf_values(folder, _WRIKE_CF_TARGET_ID) if t in _MATRIX_TARGETS]
        stages  = [s for s in _wrike_cf_values(folder, _WRIKE_CF_STAGE_ID) if s in _MATRIX_STAGES]
        if not targets or not stages:
            unmapped_count += 1
            continue

        entry = {'id': folder['id'], 'title': folder['title'], 'permalink': folder.get('permalink', '')}
        for t in targets:
            for s in stages:
                cells[f'{t}|{s}'].append(entry)

    return {
        'targets':          _MATRIX_TARGETS,
        'stages':           _MATRIX_STAGES,
        'priority_targets': sorted(_MATRIX_PRIORITY_TARGETS),
        'cells':            {k: {'count': len(v), 'projects': v} for k, v in cells.items()},
        'unmapped_count':   unmapped_count,
    }


@app.route('/wrike/debug-projects')
@require_internal_token
def wrike_debug_projects():
    """Retourne les statuts bruts de tous les projets de l'espace ACL Marcom."""
    if not WRIKE_API_KEY:
        return jsonify({'error': 'WRIKE_API_KEY manquante'})
    hdrs = {'Authorization': f'Bearer {WRIKE_API_KEY}', 'Accept': 'application/json'}
    space_id, available = _wrike_space_id(hdrs)
    if not space_id:
        return jsonify({'error': 'Espace introuvable', 'available_spaces': available})
    r = _get(f'{_WRIKE_BASE}/spaces/{space_id}/folders', headers=hdrs)
    if not r.ok:
        return jsonify({'error': f'HTTP {r.status_code}', 'detail': r.text[:300]})
    raw = [
        {'id': f['id'], 'title': f['title'],
         'project_status':    (f.get('project') or {}).get('status'),
         'completed_date':    (f.get('project') or {}).get('completedDate'),
         'end_date':          (f.get('project') or {}).get('endDate'),
         'custom_status_id':  (f.get('project') or {}).get('customStatusId'),
         'has_project': bool(f.get('project'))}
        for f in r.json().get('data', [])
    ]
    return jsonify({'count': len(raw), 'folders': raw})


@app.route('/wrike')
def wrike():
    if not WRIKE_API_KEY:
        return jsonify({'error': 'WRIKE_API_KEY manquante'})

    cached = _cache_get('wrike:projects')
    if cached:
        return jsonify(cached)

    try:
        hdrs = {'Authorization': f'Bearer {WRIKE_API_KEY}', 'Accept': 'application/json'}

        space_id, available = _wrike_space_id(hdrs)
        if not space_id:
            return jsonify({'error': 'Espace "ACL Marcom" introuvable dans Wrike',
                            'available_spaces': available})

        today      = datetime.date.today()
        week_start = today - datetime.timedelta(days=today.weekday())
        eight_ago  = today - datetime.timedelta(weeks=8)

        # ── Parallel fetches ─────────────────────────────────────────
        # Pas de filtres de dates côté API (évite les 400 Wrike) —
        # tout le filtrage temporel est fait en Python.
        def _fetch_folders():
            r = _get(f'{_WRIKE_BASE}/spaces/{space_id}/folders', headers=hdrs)
            return r.json().get('data', []) if r.ok else []

        def _fetch_completed():
            r = _get(f'{_WRIKE_BASE}/spaces/{space_id}/tasks', headers=hdrs,
                     params={'status': 'Completed', 'descendants': 'true', 'pageSize': 200,
                             'sortField': 'UpdatedDate', 'sortOrder': 'Desc'})
            return r.json().get('data', []) if r.ok else []

        def _fetch_active():
            r = _get(f'{_WRIKE_BASE}/spaces/{space_id}/tasks', headers=hdrs,
                     params={'status': 'Active', 'descendants': 'true', 'pageSize': 200})
            return r.json().get('data', []) if r.ok else []

        def _fetch_contacts():
            r = _get(f'{_WRIKE_BASE}/contacts', headers=hdrs)
            if not r.ok:
                return {}
            out = {}
            for c in r.json().get('data', []):
                full = f"{c.get('firstName', '')} {c.get('lastName', '')}".strip()
                out[c['id']] = full or c['id']
            return out

        def _fetch_space_members():
            r = _get(f'{_WRIKE_BASE}/spaces/{space_id}',
                     headers=hdrs, params={'fields': '["members"]'})
            if not r.ok:
                return set()
            data = r.json().get('data', [])
            if not data:
                return set()
            return {m['id'] for m in data[0].get('members', [])}

        def _fetch_folders_matrix():
            # descendants=true pour couvrir les sous-dossiers/sous-projets.
            # customFields n'est PAS disponible via /spaces/{id}/folders (le paramètre
            # fields=["customFields"] y est invalide/ignoré) — il faut un second appel
            # en masse sur GET /folders/{id1,id2,...}, qui l'inclut par défaut.
            r = _get(f'{_WRIKE_BASE}/spaces/{space_id}/folders', headers=hdrs,
                     params={'descendants': 'true'})
            if not r.ok:
                return []
            all_folders = r.json().get('data', [])

            def _is_active_project(f):
                proj = f.get('project')
                if not proj:
                    return False
                status = proj.get('status') or ''
                return status not in ('Completed', 'Cancelled') and not proj.get('completedDate')

            active_ids = [f['id'] for f in all_folders if _is_active_project(f)]
            by_id      = {f['id']: f for f in all_folders}

            for i in range(0, len(active_ids), 100):
                chunk = active_ids[i:i + 100]
                rc = _get(f"{_WRIKE_BASE}/folders/{','.join(chunk)}", headers=hdrs)
                if rc.ok:
                    for cf_folder in rc.json().get('data', []):
                        if cf_folder['id'] in by_id:
                            by_id[cf_folder['id']]['customFields'] = cf_folder.get('customFields', [])

            return [by_id[fid] for fid in active_ids]

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            ff  = ex.submit(_fetch_folders)
            fc  = ex.submit(_fetch_completed)
            fa  = ex.submit(_fetch_active)
            fk  = ex.submit(_fetch_contacts)
            fm  = ex.submit(_fetch_space_members)
            fmx = ex.submit(_fetch_folders_matrix)

        folders         = ff.result()
        completed_tasks = fc.result()
        active_tasks    = fa.result()
        contacts        = fk.result()
        space_members   = fm.result()
        folders_matrix  = fmx.result()

        # Restrict contacts to space members only (fallback: keep all if fetch failed)
        if space_members:
            contacts = {k: v for k, v in contacts.items() if k in space_members}

        # ── Projects ─────────────────────────────────────────────────
        projects = []
        for folder in folders:
            if not folder.get('project'):
                continue
            proj   = folder['project']
            status = proj.get('status') or ''
            # Exclure les projets terminés : statut standard OU completedDate renseignée
            if status in ('Completed', 'Cancelled') or proj.get('completedDate'):
                continue

            end_date  = proj.get('endDate') or proj.get('dueDate')
            days_left = None
            urgency   = 'none'
            if end_date:
                try:
                    due = datetime.date.fromisoformat(end_date[:10])
                    days_left = (due - today).days
                    if days_left < 0:    urgency = 'overdue'
                    elif days_left <= 3: urgency = 'critical'
                    elif days_left <= 7: urgency = 'high'
                    else:                urgency = 'normal'
                except ValueError:
                    pass

            owners = [contacts.get(uid, uid) for uid in proj.get('ownerIds', [])]
            projects.append({
                'id': folder['id'], 'title': folder['title'],
                'status': status, 'due_date': end_date,
                'days_left': days_left, 'urgency': urgency, 'owners': owners,
            })

        _urg_order = {'overdue': 0, 'critical': 1, 'high': 2, 'normal': 3, 'none': 4}
        projects.sort(key=lambda p: (
            _urg_order.get(p['urgency'], 9),
            p['days_left'] if p['days_left'] is not None else 9999
        ))

        # ── Task stats — 8 ISO-week buckets ──────────────────────────
        today_monday = today - datetime.timedelta(days=today.weekday())
        weeks_labels = []
        for i in range(7, -1, -1):
            ref_monday = today_monday - datetime.timedelta(weeks=i)
            weeks_labels.append(f'S{ref_monday.isocalendar()[1]}')

        def _bucket(date_str):
            if not date_str:
                return -1
            try:
                d        = datetime.date.fromisoformat(date_str[:10])
                d_monday = d - datetime.timedelta(days=d.weekday())
                weeks_ago = (today_monday - d_monday).days // 7
                return 7 - weeks_ago if 0 <= weeks_ago < 8 else -1
            except (ValueError, AttributeError):
                return -1

        completed_per_week = [0] * 8
        for t in completed_tasks:
            idx = _bucket(t.get('completedDate'))
            if idx >= 0:
                completed_per_week[idx] += 1

        new_per_week = [0] * 8
        for t in completed_tasks + active_tasks:
            idx = _bucket(t.get('createdDate'))
            if idx >= 0:
                new_per_week[idx] += 1

        week_start_str = week_start.isoformat()
        overdue_active = sum(
            1 for t in active_tasks
            if (t.get('dates') or {}).get('due', '') and
               (t['dates']['due'])[:10] < today.isoformat()
        )
        completed_this_week = sum(
            1 for t in completed_tasks
            if (t.get('completedDate') or '')[:10] >= week_start_str
        )
        new_this_week = sum(
            1 for t in completed_tasks + active_tasks
            if (t.get('createdDate') or '')[:10] >= week_start_str
        )

        contacts_list = [{'id': k, 'name': v} for k, v in sorted(contacts.items(), key=lambda x: x[1])]

        result = {
            'space_name': 'ACL Marcom',
            'projects':   projects,
            'contacts':   contacts_list,
            'summary': {
                'active':           len(projects),
                'overdue_projects': sum(1 for p in projects if p['urgency'] == 'overdue'),
                'critical':         sum(1 for p in projects if p['urgency'] == 'critical'),
                'due_this_week':    sum(1 for p in projects if p.get('days_left') is not None and 0 <= p['days_left'] <= 7),
            },
            'task_stats': {
                'weeks':               weeks_labels,
                'completed_per_week':  completed_per_week,
                'new_per_week':        new_per_week,
                'overdue_active':      overdue_active,
                'completed_this_week': completed_this_week,
                'new_this_week':       new_this_week,
                '_tasks_fetched':      len(completed_tasks) + len(active_tasks),
            },
            'matrix': _wrike_build_matrix(folders_matrix),
        }
        _cache_set('wrike:projects', result, 600)
        return jsonify(result)

    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _wrike_intake_folder_id(hdrs, space_id):
    """Résout l'ID du dossier 'Demandes entrantes', mis en cache 1 h."""
    cached = _cache_get('wrike:intake_folder_id')
    if cached:
        return cached.get('id')
    r = _get(f'{_WRIKE_BASE}/spaces/{space_id}/folders', headers=hdrs)
    if not r.ok:
        return None
    for f in r.json().get('data', []):
        if 'demandes entrantes' in f.get('title', '').lower():
            _cache_set('wrike:intake_folder_id', {'id': f['id']}, 3600)
            return f['id']
    return None


@app.route('/wrike/create-request', methods=['POST'])
def wrike_create_request():
    if not WRIKE_API_KEY:
        return jsonify({'error': 'WRIKE_API_KEY manquante'}), 500

    data = request.get_json(silent=True) or {}
    title = (data.get('title') or '').strip()
    if not title:
        return jsonify({'error': 'Le titre est requis'}), 400

    hdrs = {
        'Authorization': f'Bearer {WRIKE_API_KEY}',
        'Accept': 'application/json',
    }

    space_id, _ = _wrike_space_id(hdrs)
    if not space_id:
        return jsonify({'error': 'Espace "ACL Marcom" introuvable'}), 500

    folder_id = _wrike_intake_folder_id(hdrs, space_id)
    if not folder_id:
        return jsonify({'error': 'Dossier "Demandes entrantes" introuvable'}), 500

    # Wrike API v4 attend du form-urlencoded ; dates et responsibles sont des JSON strings
    import json as _json
    payload = {'title': title}
    description = (data.get('description') or '').strip()
    if description:
        payload['description'] = description
    due_date = (data.get('due_date') or '').strip()
    if due_date:
        payload['dates'] = _json.dumps({'due': due_date, 'type': 'Milestone'})
    responsible_id = (data.get('responsible_id') or '').strip()
    if responsible_id:
        payload['responsibles'] = _json.dumps([responsible_id])

    r = _post(
        f'{_WRIKE_BASE}/folders/{folder_id}/tasks',
        headers=hdrs,
        data=payload,
    )
    if not r.ok:
        return jsonify({'error': f'Wrike API {r.status_code}', 'detail': r.text[:300]}), 500

    task = (r.json().get('data') or [{}])[0]
    return jsonify({'ok': True, 'permalink': task.get('permalink', '')})


# ─────────────────────────────────────────────────────────────────────────────
# Générateur newsletter PowerON
# ─────────────────────────────────────────────────────────────────────────────
# Les routes du dashboard ne sont pas protégées côté serveur (login vérifié
# côté navigateur) : chaque route ci-dessous borne donc elle-même ce qu'elle
# accepte (taille, type, destinataires @acl.lu uniquement pour l'envoi test).

import tempfile as _tempfile
import uuid as _uuid

POWERON_ARCHIVE_PATH = 'data/poweron-archive.json'
POWERON_ARCHIVE_URL  = f'https://raw.githubusercontent.com/{GITHUB_REPO}/main/{POWERON_ARCHIVE_PATH}'
POWERON_SENDER       = {'email': 'digital@acl.lu', 'name': 'ACL – POWER ON!'}
POWERON_TEST_DOMAIN  = '@acl.lu'
POWERON_MAX_IMAGE    = 8 * 1024 * 1024
POWERON_MAX_HTML     = 400 * 1024
POWERON_IMAGE_TYPES  = {'image/jpeg': '.jpg', 'image/png': '.png'}
# Dossier disque (et non mémoire) : Brevo vient chercher l'image par HTTP,
# la requête peut tomber sur un autre worker si l'app passe sous gunicorn.
POWERON_TMP_DIR      = os.path.join(_tempfile.gettempdir(), 'poweron-uploads')
POWERON_TMP_TTL      = 15 * 60


def _poweron_purge_tmp():
    try:
        now = time.time()
        for name in os.listdir(POWERON_TMP_DIR):
            p = os.path.join(POWERON_TMP_DIR, name)
            if now - os.path.getmtime(p) > POWERON_TMP_TTL:
                os.remove(p)
    except OSError:
        pass


@app.route('/poweron/tmp/<name>')
def poweron_tmp_image(name):
    """Sert brièvement l'image uploadée pour que Brevo puisse la récupérer."""
    if not re.fullmatch(r'[0-9a-f]{32}\.(jpg|png)', name):
        return jsonify({'error': 'Not found'}), 404
    path = os.path.join(POWERON_TMP_DIR, name)
    if not os.path.exists(path):
        return jsonify({'error': 'Not found'}), 404
    from flask import send_file
    return send_file(path, mimetype='image/jpeg' if name.endswith('.jpg') else 'image/png')


@app.route('/poweron/upload-image', methods=['POST'])
def poweron_upload_image():
    """Reçoit une image, la dépose dans la galerie Brevo, renvoie son URL HTTPS publique.
    L'API Brevo n'accepte qu'une URL source : l'image est donc d'abord exposée
    temporairement via /poweron/tmp/<id>, puis supprimée une fois copiée."""
    if not BREVO_API_KEY:
        return jsonify({'error': 'BREVO_API_KEY manquante'}), 503
    f = request.files.get('image')
    if not f:
        return jsonify({'error': 'Aucune image reçue'}), 400
    ext = POWERON_IMAGE_TYPES.get(f.mimetype)
    if not ext:
        return jsonify({'error': 'Format accepté : JPG ou PNG'}), 400
    data = f.read(POWERON_MAX_IMAGE + 1)
    if len(data) > POWERON_MAX_IMAGE:
        return jsonify({'error': 'Image trop lourde (8 Mo max)'}), 400

    os.makedirs(POWERON_TMP_DIR, exist_ok=True)
    _poweron_purge_tmp()
    name = _uuid.uuid4().hex + ext
    path = os.path.join(POWERON_TMP_DIR, name)
    with open(path, 'wb') as out:
        out.write(data)

    label = re.sub(r'[^A-Za-z0-9_-]+', '-', (request.form.get('name') or 'image'))[:60].strip('-') or 'image'
    try:
        r = requests.post(
            'https://api.brevo.com/v3/emailCampaigns/images',
            headers={'api-key': BREVO_API_KEY, 'accept': 'application/json', 'content-type': 'application/json'},
            json={'imageUrl': f'{APP_URL}/poweron/tmp/{name}', 'name': f'poweron-{label}{ext}'},
            timeout=30, verify=_VERIFY,
        )
        if not r.ok:
            return jsonify({'error': f'Brevo {r.status_code}', 'detail': r.text[:300]}), 502
        url = (r.json() or {}).get('url', '')
        if not url.startswith('https://'):
            return jsonify({'error': 'Réponse Brevo inattendue', 'detail': r.text[:300]}), 502
        return jsonify({'url': url})
    except requests.RequestException as e:
        return jsonify({'error': f'Brevo injoignable : {e}'}), 502
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


@app.route('/poweron/translate', methods=['POST'])
def poweron_translate():
    """Traduit en allemand un dictionnaire {clé: texte FR} et renvoie les mêmes clés."""
    if not ANTHROPIC_API_KEY:
        return jsonify({'error': 'ANTHROPIC_API_KEY manquante'}), 503
    texts = (request.json or {}).get('texts') or {}
    if not isinstance(texts, dict) or not texts:
        return jsonify({'error': 'Aucun texte à traduire'}), 400
    texts = {str(k): str(v) for k, v in texts.items() if str(v).strip()}
    if sum(len(v) for v in texts.values()) > 60000:
        return jsonify({'error': 'Texte trop long pour une traduction'}), 400

    prompt = (
        "Tu traduis en allemand (Hochdeutsch, usage luxembourgeois) une newsletter interne "
        "destinée aux collaborateurs d'une entreprise. Ton : professionnel, chaleureux, direct ; "
        "garder le tutoiement/vouvoiement collectif équivalent (« vous » → « Sie »).\n"
        "Règles :\n"
        "- Conserver exactement les balises HTML présentes (<p>, <strong>, <em>, <a href>, <br>) et leurs attributs.\n"
        "- Ne pas traduire les noms de personnes, de marques ni de produits.\n"
        "- Conserver les chiffres, dates et formats numériques tels quels.\n"
        "- Guillemets français « » → guillemets allemands „ “.\n"
        "- Ne jamais ajouter d'indication de fréquence de parution.\n"
        "Réponds UNIQUEMENT avec un objet JSON ayant exactement les mêmes clés, valeurs traduites.\n\n"
        + json.dumps(texts, ensure_ascii=False)
    )
    try:
        client = _anthropic_client()
        msg = client.messages.create(
            model='claude-sonnet-5',
            max_tokens=16000,
            messages=[{'role': 'user', 'content': prompt}],
        )
        raw = ''.join(b.text for b in msg.content if getattr(b, 'type', '') == 'text').strip()
        m = re.search(r'\{.*\}', raw, re.S)
        out = json.loads(m.group(0) if m else raw)
        return jsonify({'texts': {k: str(out.get(k, '')) for k in texts}})
    except (ValueError, AttributeError):
        return jsonify({'error': 'Traduction illisible, réessayer'}), 502
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/poweron/send-test', methods=['POST'])
def poweron_send_test():
    """Envoie le HTML généré en test via Brevo, uniquement vers des adresses @acl.lu."""
    if not BREVO_API_KEY:
        return jsonify({'error': 'BREVO_API_KEY manquante'}), 503
    data = request.json or {}
    html = data.get('html') or ''
    subject = (data.get('subject') or 'POWER ON!').strip()[:200]
    to = [e.strip().lower() for e in (data.get('to') or []) if isinstance(e, str) and e.strip()]
    if not html or len(html.encode('utf-8')) > POWERON_MAX_HTML:
        return jsonify({'error': 'HTML vide ou trop lourd'}), 400
    if not to or len(to) > 3:
        return jsonify({'error': '1 à 3 destinataires'}), 400
    bad = [e for e in to if not re.fullmatch(r'[a-z0-9._%+-]+' + re.escape(POWERON_TEST_DOMAIN), e)]
    if bad:
        return jsonify({'error': f'Envoi test limité aux adresses {POWERON_TEST_DOMAIN} : {", ".join(bad)}'}), 400
    try:
        r = requests.post(
            'https://api.brevo.com/v3/smtp/email',
            headers={'api-key': BREVO_API_KEY, 'accept': 'application/json', 'content-type': 'application/json'},
            json={
                'sender': POWERON_SENDER,
                'to': [{'email': e} for e in to],
                'subject': f'[TEST] {subject}',
                'htmlContent': html,
                'tags': ['poweron-test'],
            },
            timeout=30, verify=_VERIFY,
        )
        if not r.ok:
            return jsonify({'error': f'Brevo {r.status_code}', 'detail': r.text[:300]}), 502
        return jsonify({'ok': True})
    except requests.RequestException as e:
        return jsonify({'error': f'Brevo injoignable : {e}'}), 502


# ── Power ON — Archive ────────────────────────────────────────────────────────

def _read_poweron_archive():
    """Lit poweron-archive.json via l'API GitHub (pas de cache CDN)."""
    if not GITHUB_TOKEN:
        return {'editions': []}
    api_url = f'https://api.github.com/repos/{GITHUB_REPO}/contents/{POWERON_ARCHIVE_PATH}'
    headers = {'Authorization': f'token {GITHUB_TOKEN}', 'Accept': 'application/vnd.github.v3+json'}
    try:
        r = requests.get(api_url, headers=headers, timeout=10)
        if r.status_code == 404:
            return {'editions': []}
        r.raise_for_status()
        content = base64.b64decode(r.json()['content']).decode('utf-8')
        return json.loads(content)
    except Exception:
        return {'editions': []}


def _write_poweron_archive(data):
    """Écrit poweron-archive.json sur GitHub via l'API REST."""
    if not GITHUB_TOKEN:
        return False, 'GITHUB_TOKEN manquant'
    content_b64 = base64.b64encode(
        json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')
    ).decode('ascii')
    api_url = f'https://api.github.com/repos/{GITHUB_REPO}/contents/{POWERON_ARCHIVE_PATH}'
    headers = {'Authorization': f'token {GITHUB_TOKEN}', 'Accept': 'application/vnd.github.v3+json'}
    sha = None
    try:
        r = requests.get(api_url, headers=headers, timeout=10)
        if r.ok:
            sha = r.json().get('sha')
    except Exception:
        pass
    payload = {
        'message': f'archive poweron — {datetime.date.today().isoformat()}',
        'content': content_b64,
    }
    if sha:
        payload['sha'] = sha
    try:
        r = requests.put(api_url, headers=headers, json=payload, timeout=15)
        return r.ok, ('' if r.ok else f'GitHub {r.status_code}')
    except Exception as e:
        return False, str(e)


@app.route('/poweron/archive', methods=['GET'])
def poweron_archive_list():
    """Liste toutes les éditions archivées (métadonnées uniquement, sans le draft)."""
    archive = _read_poweron_archive()
    editions = [
        {k: v for k, v in e.items() if k != 'draft'}
        for e in archive.get('editions', [])
    ]
    return jsonify({'editions': editions})


@app.route('/poweron/archive', methods=['POST'])
def poweron_archive_save():
    """Sauvegarde ou met à jour une édition (upsert par numéro d'édition)."""
    if not GITHUB_TOKEN:
        return jsonify({'error': 'GITHUB_TOKEN manquant — archivage impossible'}), 503
    body = request.json or {}
    draft = body.get('draft')
    if not draft or not isinstance(draft, dict):
        return jsonify({'error': 'draft manquant'}), 400
    meta = draft.get('meta', {})
    fr = (meta.get('t') or {}).get('fr', {})
    edition_num = str(meta.get('edition', '')).strip()
    if not edition_num:
        return jsonify({'error': 'Numéro d\'édition manquant dans le brouillon'}), 400

    entry = {
        'id': edition_num,
        'edition': edition_num,
        'periode': fr.get('periode', '').strip(),
        'headline': fr.get('headline', '').strip(),
        'saved_at': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M'),
        'draft': draft,
    }
    archive = _read_poweron_archive()
    editions = archive.get('editions', [])
    idx = next((i for i, e in enumerate(editions) if str(e.get('id')) == edition_num), None)
    if idx is not None:
        editions[idx] = entry
    else:
        editions.append(entry)
    editions.sort(key=lambda e: int(e['id']) if str(e.get('id', '')).isdigit() else 0, reverse=True)
    ok, err = _write_poweron_archive({'editions': editions})
    if not ok:
        return jsonify({'error': f'Écriture GitHub impossible : {err}'}), 502
    return jsonify({'ok': True, 'id': edition_num})


@app.route('/poweron/archive/<edition_id>', methods=['GET'])
def poweron_archive_get(edition_id):
    """Renvoie une édition complète (avec draft) par son id."""
    archive = _read_poweron_archive()
    entry = next((e for e in archive.get('editions', []) if str(e.get('id')) == str(edition_id)), None)
    if not entry:
        return jsonify({'error': 'Édition introuvable'}), 404
    return jsonify(entry)


@app.route('/poweron/archive/<edition_id>', methods=['DELETE'])
def poweron_archive_delete(edition_id):
    """Supprime une édition archivée."""
    if not GITHUB_TOKEN:
        return jsonify({'error': 'GITHUB_TOKEN manquant'}), 503
    archive = _read_poweron_archive()
    editions = [e for e in archive.get('editions', []) if str(e.get('id')) != str(edition_id)]
    if len(editions) == len(archive.get('editions', [])):
        return jsonify({'error': 'Édition introuvable'}), 404
    ok, err = _write_poweron_archive({'editions': editions})
    if not ok:
        return jsonify({'error': f'Écriture GitHub impossible : {err}'}), 502
    return jsonify({'ok': True})


# ─────────────────────────────────────────────────────────────────────────────
# Mobile App — Apple App Store Connect + Google Play Console
# ─────────────────────────────────────────────────────────────────────────────

ASC_ISSUER_ID     = os.environ.get('ASC_ISSUER_ID', '')
ASC_KEY_ID        = os.environ.get('ASC_KEY_ID', '')
ASC_PRIVATE_KEY   = os.environ.get('ASC_PRIVATE_KEY', '').replace('\\n', '\n')
ASC_APP_ID        = os.environ.get('ASC_APP_ID', '')
ASC_VENDOR_NUMBER = os.environ.get('ASC_VENDOR_NUMBER', '')

GPLAY_SA_JSON    = os.environ.get('GPLAY_SERVICE_ACCOUNT_JSON', '')
GPLAY_BUCKET_URI = os.environ.get('GPLAY_BUCKET_URI', '').rstrip('/')
GPLAY_PACKAGE    = os.environ.get('GPLAY_PACKAGE_NAME', '')

_ASC_TOKEN_CACHE   = {'token': None, 'exp': 0}
_GPLAY_TOKEN_CACHE = {'token': None, 'exp': 0}


def _asc_token():
    """JWT App Store Connect (ES256, 20 min)."""
    now = int(time.time())
    with _API_CACHE_LOCK:
        c = _ASC_TOKEN_CACHE
        if c['token'] and now < c['exp'] - 60:
            return c['token']
    if not (ASC_PRIVATE_KEY and ASC_KEY_ID and ASC_ISSUER_ID):
        return None
    try:
        import jwt as pyjwt
        payload = {'iss': ASC_ISSUER_ID, 'iat': now, 'exp': now + 1200,
                   'aud': 'appstoreconnect-v1'}
        token = pyjwt.encode(payload, ASC_PRIVATE_KEY, algorithm='ES256',
                             headers={'kid': ASC_KEY_ID})
        with _API_CACHE_LOCK:
            _ASC_TOKEN_CACHE.update({'token': token, 'exp': now + 1200})
        return token
    except Exception as e:
        print(f'[ASC] JWT error: {e}', flush=True)
        return None


def _gplay_gcs_token():
    """OAuth2 depuis le compte de service Google Play (lecture GCS)."""
    now = time.time()
    with _API_CACHE_LOCK:
        c = _GPLAY_TOKEN_CACHE
        if c['token'] and now < c['exp'] - 120:
            return c['token']
    if not GPLAY_SA_JSON:
        return None
    try:
        from google.oauth2 import service_account
        import google.auth.transport.requests as gtr
        sa_info = json.loads(GPLAY_SA_JSON)
        creds = service_account.Credentials.from_service_account_info(
            sa_info, scopes=['https://www.googleapis.com/auth/devstorage.read_only'])
        creds.refresh(gtr.Request())
        exp = creds.expiry.timestamp() if creds.expiry else now + 3600
        with _API_CACHE_LOCK:
            _GPLAY_TOKEN_CACHE.update({'token': creds.token, 'exp': exp})
        return creds.token
    except Exception as e:
        print(f'[GPLAY] Token error: {e}', flush=True)
        return None


def _gplay_bucket():
    return GPLAY_BUCKET_URI.replace('gs://', '').split('/')[0] if GPLAY_BUCKET_URI else ''


def _gplay_gcs_list(prefix):
    """Liste les objets GCS sous un préfixe, retourne les noms triés."""
    token = _gplay_gcs_token()
    bucket = _gplay_bucket()
    if not token or not bucket:
        return []
    try:
        r = _get(
            f'https://storage.googleapis.com/storage/v1/b/{bucket}/o',
            headers={'Authorization': f'Bearer {token}'},
            params={'prefix': prefix, 'fields': 'items(name)'},
            timeout=15,
        )
        return sorted(i['name'] for i in r.json().get('items', []) if r.ok and 'name' in i)
    except Exception:
        return []


def _gplay_gcs_read(object_name):
    """Télécharge un objet GCS et retourne la liste de dicts CSV."""
    token = _gplay_gcs_token()
    bucket = _gplay_bucket()
    if not token or not bucket:
        return None
    import urllib.parse, csv, io as sio
    encoded = urllib.parse.quote(object_name, safe='')
    r = _get(
        f'https://storage.googleapis.com/storage/v1/b/{bucket}/o/{encoded}?alt=media',
        headers={'Authorization': f'Bearer {token}'}, timeout=30)
    if not r.ok:
        return None
    try:
        content = r.content.decode('utf-16')  # Google Play reports are UTF-16 LE with BOM
    except UnicodeDecodeError:
        try:
            content = r.content.decode('utf-8-sig')
        except UnicodeDecodeError:
            content = r.content.decode('latin-1')
    return list(csv.DictReader(sio.StringIO(content)))


def _gplay_stats():
    """Dernières stats disponibles depuis GCS Play Console."""
    if not GPLAY_PACKAGE or not GPLAY_BUCKET_URI:
        return {'error': 'GPLAY_PACKAGE_NAME ou GPLAY_BUCKET_URI non configuré'}

    def latest_overview(stat_type):
        prefix = f'stats/{stat_type}/{stat_type}_{GPLAY_PACKAGE}_'
        names = [n for n in _gplay_gcs_list(prefix) if n.endswith('_overview.csv')]
        if not names:
            return None, None
        name = names[-1]
        return _gplay_gcs_read(name), name

    def _int(v):
        try: return int(float(str(v or 0).replace(',', '').strip()))
        except: return 0

    def _flt(v):
        try: return round(float(str(v or 0).replace(',', '').strip()), 2)
        except: return 0.0

    install_rows, install_file = latest_overview('installs')
    rating_rows,  rating_file  = latest_overview('ratings')
    crash_rows,   crash_file   = latest_overview('crashes')

    installs = {}
    if install_rows:
        last = install_rows[-1]
        installs = {
            'date':            last.get('Date', ''),
            'activeInstalls':  _int(last.get('Active Device Installs')),
            'totalInstalls':   _int(last.get('Total User Installs')),
            'dailyInstalls':   _int(last.get('Daily Device Installs')),
            'dailyUninstalls': _int(last.get('Daily Device Uninstalls')),
        }

    rating = {}
    if rating_rows:
        last = rating_rows[-1]
        rating = {
            'daily': _flt(last.get('Daily Average Rating')),
            'total': _flt(last.get('Total Average Rating')),
        }

    crashes = {}
    if crash_rows:
        last = crash_rows[-1]
        crashes = {
            'dailyCrashes': _int(last.get('Daily Crashes')),
            'dailyANRs':    _int(last.get('Daily ANRs')),
        }

    trend = []
    if install_rows:
        for row in install_rows[-30:]:
            trend.append({
                'date':           row.get('Date', ''),
                'activeInstalls': _int(row.get('Active Device Installs')),
                'dailyInstalls':  _int(row.get('Daily Device Installs')),
            })

    return {
        'installs': installs,
        'rating':   rating,
        'crashes':  crashes,
        'trend':    trend,
        'source':   install_file or rating_file or crash_file or '',
    }


def _asc_stats(start_str='', end_str=''):
    """Stats App Store : rating iTunes + reviews + installs (si vendor number configuré)."""
    rating_data = {}
    # Rating via iTunes (public, no auth) — try multiple storefronts in parallel
    if ASC_APP_ID:
        def _itunes(country):
            try:
                r = _get('https://itunes.apple.com/lookup',
                         params={'id': ASC_APP_ID, 'country': country}, timeout=8)
                if r.ok:
                    results = r.json().get('results', [])
                    if results:
                        return country, results[0]
            except Exception as e:
                print(f'[ASC] iTunes {country}: {e}', flush=True)
            return country, None

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(_itunes, c) for c in ['lu', 'be', 'fr', 'de']]
            best_count, best_app = 0, None
            for fut in concurrent.futures.as_completed(futs):
                _, app = fut.result()
                if app and int(app.get('userRatingCount') or 0) > best_count:
                    best_count = int(app.get('userRatingCount') or 0)
                    best_app = app
            if best_app:
                rating_data = {
                    'rating':                    round(float(best_app.get('averageUserRating') or 0), 1),
                    'ratingCount':               int(best_app.get('userRatingCount') or 0),
                    'currentVersionRating':      round(float(best_app.get('averageUserRatingForCurrentVersion') or 0), 1),
                    'currentVersionRatingCount': int(best_app.get('userRatingCountForCurrentVersion') or 0),
                    'version':                   best_app.get('version', ''),
                }
        except Exception as e:
            print(f'[ASC] iTunes lookup error: {e}', flush=True)

    # Avis récents via App Store Connect API (JWT)
    reviews = []
    token = _asc_token()
    if token and ASC_APP_ID:
        try:
            r = _get(
                f'https://api.appstoreconnect.apple.com/v1/apps/{ASC_APP_ID}/customerReviews',
                headers={'Authorization': f'Bearer {token}'},
                params={
                    'sort': '-createdDate',
                    'limit': '5',
                    'fields[customerReviews]': 'rating,title,body,reviewerNickname,createdDate',
                },
                timeout=20,
            )
            if r.ok:
                for item in r.json().get('data', []):
                    attrs = item.get('attributes', {})
                    reviews.append({
                        'rating': attrs.get('rating', 0),
                        'title':  attrs.get('title', ''),
                        'body':   (attrs.get('body') or '')[:300],
                        'author': attrs.get('reviewerNickname', ''),
                        'date':   (attrs.get('createdDate') or '')[:10],
                    })
        except Exception as e:
            print(f'[ASC] Reviews error: {e}', flush=True)

    # Installations & usage via Sales Reports (nécessite ASC_VENDOR_NUMBER)
    installs_data = {}
    usage_data    = {}
    installs_trend = []
    report_errors  = []
    trend_freq     = 'DAILY'

    if token and ASC_VENDOR_NUMBER and ASC_APP_ID:
        import gzip, csv, io as sio
        today = datetime.date.today()

        def _asc_report(report_type, date_str, freq='DAILY'):
            try:
                r = _get(
                    'https://api.appstoreconnect.apple.com/v1/salesReports',
                    headers={'Authorization': f'Bearer {token}',
                             'Accept': 'application/a-gzip'},
                    params={
                        'filter[reportType]':    report_type,
                        'filter[reportSubType]': 'SUMMARY',
                        'filter[frequency]':     freq,
                        'filter[reportDate]':    date_str,
                        'filter[vendorNumber]':  ASC_VENDOR_NUMBER,
                    },
                    timeout=10,
                )
                if r.ok and r.content:
                    return list(csv.DictReader(
                        sio.StringIO(gzip.decompress(r.content).decode('utf-8')),
                        delimiter='\t'))
                if not r.ok:
                    report_errors.append(f'{report_type}/{date_str}: HTTP {r.status_code}')
            except Exception as e:
                report_errors.append(f'{report_type}/{date_str}: {e}')
            return None

        def _installs_from_rows(rows):
            """Somme des téléchargements depuis un rapport INSTALLS ou SALES."""
            if rows is None:
                return None
            return sum(int(row.get('Units') or 0) for row in rows)

        # ── Snapshot : INSTALLS + USAGE_V2 pour la journée la plus récente ──
        for delta in range(3, 9):
            date_str = (today - datetime.timedelta(days=delta)).isoformat()
            types_needed = []
            if not installs_data: types_needed.extend(['INSTALLS', 'SALES'])
            if not usage_data:    types_needed.append('USAGE_V2')

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futs = {rt: pool.submit(_asc_report, rt, date_str) for rt in set(types_needed)}

            rows_by_type = {rt: futs[rt].result() for rt in futs}

            # INSTALLS en priorité, SALES en fallback
            if not installs_data:
                rows = rows_by_type.get('INSTALLS') or rows_by_type.get('SALES')
                if rows is not None:
                    installs_data = {'date': date_str, 'installs': _installs_from_rows(rows) or 0}

            if not usage_data and rows_by_type.get('USAGE_V2'):
                rows = rows_by_type['USAGE_V2']
                app_id_str = str(ASC_APP_ID)
                app_rows = [row for row in rows
                            if str(row.get('Apple Identifier', '')) == app_id_str] or rows
                usage_data = {
                    'date':             date_str,
                    'activeDevices':    sum(int(row.get('Active Devices') or 0) for row in app_rows),
                    'activeDevices30d': sum(int(row.get('Active Devices Last 30 Days') or 0) for row in app_rows),
                    'sessions':         sum(int(row.get('Sessions') or 0) for row in app_rows),
                    'crashes':          sum(int(row.get('Crashes') or 0) for row in app_rows),
                }

            if installs_data and usage_data:
                break

        # ── Tendance : fréquence adaptée à la période demandée ────────────
        try:
            end_date = datetime.date.fromisoformat(end_str) if end_str else today
        except (ValueError, AttributeError):
            end_date = today
        try:
            start_date = datetime.date.fromisoformat(start_str) if start_str else today - datetime.timedelta(days=13)
        except (ValueError, AttributeError):
            start_date = today - datetime.timedelta(days=13)

        n_days = max(1, (end_date - start_date).days + 1)
        avail = today - datetime.timedelta(days=3)  # délai ~3j pour les rapports

        fetch_dates = []
        if n_days <= 31:
            trend_freq = 'DAILY'
            d = min(end_date, avail)
            while d >= start_date and len(fetch_dates) < 31:
                fetch_dates.append(d.isoformat())
                d -= datetime.timedelta(days=1)
        elif n_days <= 180:
            trend_freq = 'WEEKLY'
            d = min(end_date, avail)
            d -= datetime.timedelta(days=(d.isoweekday() % 7))  # dimanche précédent
            while d >= start_date and len(fetch_dates) < 26:
                fetch_dates.append(d.isoformat())
                d -= datetime.timedelta(weeks=1)
        else:
            trend_freq = 'MONTHLY'
            d = min(end_date, avail).replace(day=1)
            sm = start_date.replace(day=1)
            while d >= sm and len(fetch_dates) < 24:
                fetch_dates.append(d.strftime('%Y-%m'))
                m = d.month - 1 or 12
                y = d.year - (1 if d.month == 1 else 0)
                d = d.replace(year=y, month=m)

        def _fetch_installs(date_str):
            rows = _asc_report('INSTALLS', date_str, freq=trend_freq)
            if rows is None:
                rows = _asc_report('SALES', date_str, freq=trend_freq)
            total = _installs_from_rows(rows)
            if total is not None:
                return {'date': date_str, 'installs': total}
            return None

        if fetch_dates:
            n_w = min(len(fetch_dates), 7)
            with concurrent.futures.ThreadPoolExecutor(max_workers=n_w) as pool:
                trend_results = list(pool.map(_fetch_installs, fetch_dates))
            installs_trend = sorted(
                [r for r in trend_results if r is not None],
                key=lambda x: x['date']
            )

    return {
        'rating':         rating_data,
        'reviews':        reviews,
        'installs':       installs_data,
        'usage':          usage_data,
        'installsTrend':  installs_trend,
        'trendFreq':      trend_freq,
        'reportErrors':   report_errors[:5],
        'configured':     bool(ASC_APP_ID),
        'fullAccess':     bool(token),
        'vendorSet':      bool(ASC_VENDOR_NUMBER),
    }


@app.route('/mobile-app')
def mobile_app():
    start_str = request.args.get('start', '')
    end_str   = request.args.get('end', '')
    cache_key = f'mobile-app:{start_str}:{end_str}'
    cached = _cache_get(cache_key)
    if cached: return jsonify(cached)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        apple_fut = ex.submit(_asc_stats, start_str, end_str)
        gplay_fut = ex.submit(_gplay_stats)

    try:
        apple_data = apple_fut.result()
    except Exception as e:
        apple_data = {'error': str(e)}

    try:
        gplay_data = gplay_fut.result()
    except Exception as e:
        gplay_data = {'error': str(e)}

    data = {
        'apple': apple_data,
        'play':  gplay_data,
        'configured': {
            'apple': bool(ASC_APP_ID),
            'play':  bool(GPLAY_SA_JSON and GPLAY_PACKAGE),
        },
    }
    _cache_set(cache_key, data, 3600)
    return jsonify(data)


@app.route('/mobile-app/play')
def mobile_app_play():
    return jsonify(_gplay_stats())


@app.route('/mobile-app/apple')
def mobile_app_apple():
    return jsonify(_asc_stats())


# ─────────────────────────────────────────────────────────────────────────────
# Entrypoint
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5050))
    debug = os.environ.get('FLASK_DEBUG', 'false').lower() == 'true'
    app.run(host='0.0.0.0', port=port, debug=debug)
