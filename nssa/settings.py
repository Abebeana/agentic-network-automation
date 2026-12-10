from pathlib import Path
import json
import os
import secrets
import re

from dotenv import load_dotenv, dotenv_values

_SECRETS = set()

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / '.env')
RUNTIME = ROOT / '.runtime'
RUNTIME.mkdir(exist_ok=True, mode=0o700)
LOGS = ROOT / 'logs'
LOGS.mkdir(exist_ok=True)


def setting(name, default=''):
    # Re-read local provider settings so adding a key does not need a server restart.
    return dotenv_values(ROOT / '.env').get(name) or os.getenv(name, default)


def provider():
    selected=setting('AI_PROVIDER')
    if selected:return selected.lower()
    return 'deepseek' if setting('DEEPSEEK_API_KEY') else 'openrouter'


def api_key(provider_id=None):
    if (provider_id or provider())=='deepseek':return setting('DEEPSEEK_API_KEY')
    return setting('OPENROUTER_API_KEY') or setting('OPEN_ROUTER_API_KEY')


def base_url(provider_id=None):
    return setting('DEEPSEEK_BASE_URL','https://api.deepseek.com').rstrip('/') if (provider_id or provider())=='deepseek' else 'https://openrouter.ai/api/v1'


def credentials():
    """Keep lab credentials outside inventory, logs, and downloadable records."""
    password = os.getenv('NSSA_PASSWORD')
    if not password:
        path = RUNTIME / 'lab-password'
        if not path.exists():
            path.write_text(secrets.token_urlsafe(18))
            path.chmod(0o600)
        password = path.read_text().strip()
    if not 1 <= len(password) <= 25 or not all(c.isalnum() or c in '-_@!.' for c in password):
        raise ValueError('The IOSv lab password must contain 1–25 letters, numbers, or -_@!. characters. Update NSSA_PASSWORD or the local lab-password file.')
    username = os.getenv('NSSA_USERNAME', 'automation')
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,30}', username):
        raise ValueError('NSSA_USERNAME must be a short username containing letters, numbers, underscores, or hyphens.')
    return username, password


def gns3_url():
    return setting('GNS3_URL', 'http://127.0.0.1:3081/v3').rstrip('/')


def gns3_headers(url):
    """Credentials belong to an exact server URL, never to arbitrary projects."""
    path = RUNTIME / 'gns3-credentials.json'
    connections = json.loads(path.read_text()) if path.exists() else {}
    key = connections.get(url.rstrip('/'), {}).get('api_key')
    if not key:return {}
    _SECRETS.add(key)
    return {'Authorization': 'Bearer ' + key}


def project_id():
    return os.getenv('GNS3_PROJECT_ID')


def model(provider_id=None):
    return setting('DEEPSEEK_MODEL','deepseek-chat') if (provider_id or provider())=='deepseek' else setting('OPENROUTER_MODEL','openai/gpt-4o-mini')


def redact(text):
    values=[api_key('deepseek'), api_key('openrouter'), *_SECRETS]
    values += [v for k,v in os.environ.items() if any(word in k.upper() for word in ['PASSWORD','SECRET','TOKEN','API_KEY'])]
    path=RUNTIME/'lab-password'
    if path.exists():values.append(path.read_text().strip())
    for value in sorted(set(values),key=len,reverse=True):
        if value:text=text.replace(value,'[REDACTED]')
    return text


def device_credentials(device):
    m=device.get('management',{})
    default_user,default_password=credentials()
    def get(field,default):
        ref=m.get(field)
        if ref and not os.getenv(ref):raise ValueError(f'Set credential environment variable {ref} before connecting.')
        return os.getenv(ref) if ref else default
    user=get('username_env',default_user);password=get('password_env',default_password)
    secret=get('secret_env',password)
    _SECRETS.update([password,secret])
    return user,password,secret
