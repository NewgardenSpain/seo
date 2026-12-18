"""Cliente de la API de credenciales de Platform (única fuente de credenciales de Shopify).

Se activa con PLATFORM_URL (p. ej. https://cloud-platform-api.newgarden.es) y PLATFORM_TOKEN (`ngs_…`).
Platform hace el intercambio `client_credentials` de Shopify; aquí solo se cachea el token en memoria.
Nada de lo que devuelve Platform se registra en logs ni se guarda en disco.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime


class PlatformError(Exception):
    pass


_LOCK = threading.Lock()
_CACHE = {}  # dominio -> (token, expira_en_epoch)


def enabled():
    return bool(os.getenv('PLATFORM_URL', '').strip() and os.getenv('PLATFORM_TOKEN', '').strip())


def _post(path, body, timeout=20):
    base = os.environ['PLATFORM_URL'].strip().rstrip('/')
    request = urllib.request.Request(
        f'{base}/v1/credentials/{path}', data=json.dumps(body).encode(), method='POST',
        # Cloudflare rechaza el User-Agent por defecto de Python: hace falta uno propio.
        headers={'Content-Type': 'application/json', 'User-Agent': 'seo-updater/1.0',
                 'Authorization': 'Bearer ' + os.environ['PLATFORM_TOKEN'].strip()})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise PlatformError(f'HTTP {exc.code}') from None
    except Exception as exc:
        raise PlatformError(type(exc).__name__) from None


def shopify_token(domain):
    """Token de Admin API de la tienda. Lanza PlatformError si Platform no lo concede."""
    if not enabled():
        raise PlatformError('PLATFORM_URL/PLATFORM_TOKEN no configurados')
    domain = domain.lower()
    with _LOCK:
        cached = _CACHE.get(domain)
        if cached and cached[1] > time.time():
            return cached[0]
    data = _post('shopify/token', {'shop': domain})
    token = data['access_token']
    expires_at = data.get('expires_at')
    if expires_at:
        # Platform garantiza al menos 10 min de vida; se renueva 2 min antes.
        ttl = datetime.fromisoformat(expires_at.replace('Z', '+00:00')).timestamp() - time.time() - 120
    else:
        ttl = 300  # token estático: se vuelve a pedir pronto para que una rotación surta efecto
    with _LOCK:
        _CACHE[domain] = (token, time.time() + max(ttl, 30))
    return token
