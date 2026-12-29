"""Cloudflare WARP registration without the wgcf binary (X25519 per RFC 7748, standard library only)."""
import base64
import json
import os
import time

import requests

_P = 2 ** 255 - 19
_API = 'https://api.cloudflareclient.com/v0a2158/reg'


def x25519(scalar, u_bytes=b'\x09' + b'\x00' * 31):
    k = bytearray(scalar)
    k[0] &= 248
    k[31] &= 127
    k[31] |= 64
    k = int.from_bytes(k, 'little')
    u = int.from_bytes(u_bytes, 'little') & ((1 << 255) - 1)
    x1, x2, z2, x3, z3, swap = u, 1, 0, u, 1, 0
    for t in range(254, -1, -1):
        bit = (k >> t) & 1
        swap ^= bit
        if swap:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = bit
        a, b = (x2 + z2) % _P, (x2 - z2) % _P
        aa, bb = a * a % _P, b * b % _P
        e = (aa - bb) % _P
        c, d = (x3 + z3) % _P, (x3 - z3) % _P
        da, cb = d * a % _P, c * b % _P
        x3, z3 = (da + cb) ** 2 % _P, x1 * (da - cb) ** 2 % _P
        x2, z2 = aa * bb % _P, e * (aa + 121665 * e) % _P
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, _P - 2, _P) % _P).to_bytes(32, 'little')


def keypair():
    private = bytearray(os.urandom(32))
    private[0] &= 248
    private[31] = (private[31] & 127) | 64
    return base64.b64encode(bytes(private)).decode(), base64.b64encode(x25519(bytes(private))).decode()


def profile_from_response(private_key, data):
    """Turns the registration reply into a standard WireGuard .conf."""
    data = data.get('result') or data
    cfg = data.get('config') or {}
    peers = cfg.get('peers') or []
    addrs = (cfg.get('interface') or {}).get('addresses') or {}
    if not peers or not addrs.get('v4'):
        raise RuntimeError('Cloudflare did not return a WARP configuration')
    endpoint = (peers[0].get('endpoint') or {}).get('host') or 'engage.cloudflareclient.com:2408'
    address = addrs['v4'] + '/32' + (', ' + addrs['v6'] + '/128' if addrs.get('v6') else '')
    return '\n'.join([
        '[Interface]', f'PrivateKey = {private_key}', f'Address = {address}', 'DNS = 1.1.1.1', 'MTU = 1280', '',
        '[Peer]', f'PublicKey = {peers[0]["public_key"]}', 'AllowedIPs = 0.0.0.0/0, ::/0', f'Endpoint = {endpoint}', '',
    ])


def register():
    private, public = keypair()
    body = {'key': public, 'install_id': '', 'fcm_token': '', 'model': 'Android', 'serial_number': '',
            'locale': 'en_US', 'tos': time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime())}
    r = requests.post(_API, data=json.dumps(body), timeout=30, headers={
        'Content-Type': 'application/json; charset=UTF-8', 'CF-Client-Version': 'a-6.10-2158',
        'User-Agent': 'okhttp/3.12.1'})
    if r.status_code != 200:
        raise RuntimeError(f'WARP registration failed (HTTP {r.status_code})')
    return profile_from_response(private, r.json())
