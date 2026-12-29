"""Serves the app UI on a PC with the real engine behind it. For tests only; the APK has no server."""
import http.server
import json
import os
import socketserver
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, 'app/src/main/python'), os.path.join(ROOT, 'tests')]
os.environ.setdefault('WEBSCRAP_DATA', tempfile.mkdtemp(prefix='wsui_'))
for _k in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy', 'NO_PROXY', 'no_proxy'):
    os.environ.pop(_k, None)

import testsite  # noqa: E402
from webscrap import api, engine as E  # noqa: E402

UI = os.path.join(ROOT, 'app/src/main/assets/ui')
_public, _public_ip = E.public, E._is_public_ip
E.public = lambda url: url.startswith('http://127.0.0.1') or _public(url)
E._is_public_ip = lambda ip: ip.startswith('127.') or _public_ip(ip)
E.should_bypass_egress = lambda url: False
_FAKE_IP = {'ip': '203.0.113.7', 'country': 'India', 'country_code': 'IN', 'city': 'Delhi', 'latency_ms': 42, 'verified': True}
E.EGRESS.probe_ip = lambda *a, **k: dict(_FAKE_IP)
E.EGRESS.live_ip_snapshot = lambda: {'ipv4': '203.0.113.7', 'ipv6': ''}


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=UI, **k)

    def log_message(self, *a):
        pass

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        data = api.call(req['method'], req['path'], req['body']).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


if __name__ == '__main__':
    site, site_url = testsite.serve(port=int(os.environ.get('SITE_PORT', 8801)))
    proxy, proxy_url = testsite.serve(testsite.ProxyHandler, port=int(os.environ.get('PROXY_PORT', 8802)))
    api.boot()
    print('UI on http://127.0.0.1:8800  site', site_url, flush=True)
    Server(('127.0.0.1', 8800), Handler).serve_forever()
