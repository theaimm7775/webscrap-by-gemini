"""Validates every kind of sing-box configuration the app writes with the real `sing-box check`."""
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'app/src/main/python'))
os.environ.setdefault('WEBSCRAP_DATA', tempfile.mkdtemp(prefix='wssb_'))

from webscrap import engine as E, warp  # noqa: E402


def main(binary):
    private, public = warp.keypair()
    wg = E.parse_wireguard_conf(warp.profile_from_response(private, {'config': {
        'peers': [{'public_key': public, 'endpoint': {'host': 'engage.cloudflareclient.com:2408'}}],
        'interface': {'addresses': {'v4': '172.16.0.2', 'v6': '2606:4700:110::2'}}}}))
    tailscale = {'type': 'tailscale', 'tag': 'vpn-out', 'state_directory': tempfile.mkdtemp(),
                 'auth_key': 'tskey-auth-example', 'hostname': 'webscrap-android', 'exit_node': '100.64.0.1'}
    cases = {
        'wireguard': E.build_singbox_wg_config(wg, server_ip='162.159.192.1'),
        'socks5-with-login': E.singbox_config(outbound=E.proxy_outbound('socks5://user:p%40ss@203.0.113.5:1080', '203.0.113.5')),
        'http-with-login': E.singbox_config(outbound=E.proxy_outbound('http://user:pass@203.0.113.5:8080', '203.0.113.5')),
        'https-with-login': E.singbox_config(outbound=E.proxy_outbound('https://user:pass@proxy.example.com:443')),
        'tailscale': E.singbox_config(endpoint=tailscale),
    }
    failed = []
    for name, cfg in cases.items():
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
            json.dump(cfg, f)
        run = subprocess.run([binary, 'check', '-c', f.name], capture_output=True, text=True, timeout=60)
        print(f'{name}: {"ok" if run.returncode == 0 else "FAILED"} {run.stderr.strip()}')
        if run.returncode:
            failed.append(name)
    if failed:
        raise SystemExit('Invalid sing-box configuration: ' + ', '.join(failed))


if __name__ == '__main__':
    main(sys.argv[1])
