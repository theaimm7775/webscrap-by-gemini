"""OkHttp (Android's HTTP/2 client) exposed with the small part of the requests.Session API the engine uses."""
import requests
from requests.structures import CaseInsensitiveDict
from requests.utils import get_encoding_from_headers

from .platform_base import host


class _Response:
    def __init__(self, r):
        self.status_code = r['status']
        self.url = r['url']
        self.headers = CaseInsensitiveDict(r['headers'])
        self.encoding = get_encoding_from_headers(self.headers)
        self.primary_ip = r['peer']
        self._body = r['body']

    @property
    def is_redirect(self):
        return self.status_code in (301, 302, 303, 307, 308) and 'location' in self.headers

    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self._body), chunk_size or 65536):
            yield self._body[i:i + (chunk_size or 65536)]

    def close(self):
        self._body = b''


class OkHttpSession:
    def __init__(self, proxies=None):
        self.headers = CaseInsensitiveDict()
        self.proxies = proxies or {}
        self.max_bytes = 50_000_000

    def request(self, method, url, headers=None, timeout=30, allow_redirects=False, stream=False):
        merged = dict(self.headers)
        merged.update(headers or {})
        # OkHttp negotiates and decodes compression itself (brotli included) when we do not set it.
        merged = {k: v for k, v in merged.items() if k.lower() not in ('accept-encoding', 'connection')}
        proxy = self.proxies.get('https' if url.lower().startswith('https') else 'http')
        r = host.okhttp_fetch(method.upper(), url, merged, timeout, self.max_bytes, proxy)
        if r is None:
            raise requests.exceptions.ConnectionError('OkHttp is only available on Android')
        if r['error']:
            exc = {'timeout': requests.exceptions.ConnectTimeout, 'proxy': requests.exceptions.ProxyError,
                   'ssl': requests.exceptions.SSLError}.get(r['kind'], requests.exceptions.ConnectionError)
            raise exc(r['error'])
        return _Response(r)

    def close(self):
        pass
