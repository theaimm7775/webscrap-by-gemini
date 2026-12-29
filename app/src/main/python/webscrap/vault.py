"""End-to-end encryption for everything that leaves the phone for Hugging Face.

Only the person's own key can read the data: contents are sealed with AES-256-GCM, and file and folder
names with AES-256-SIV, both under keys derived from the passphrase with scrypt. Hugging Face only ever
receives ciphertext.
"""
import base64
import hashlib
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM, AESSIV
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b'WSE1'
PREFIX = 'wse/'
MIN_KEY = 8
NAME_LIMIT = 180


class WrongKey(ValueError):
    pass


class Vault:
    def __init__(self, passphrase, repo):
        if len(passphrase) < MIN_KEY:
            raise ValueError(f'The encryption key needs at least {MIN_KEY} characters')
        # Derived from the dataset name, so the same key opens the same dataset from a new phone and
        # nothing unencrypted has to be stored next to the data.
        salt = hashlib.sha256(b'webscrap-vault-v1|' + repo.strip().lower().encode()).digest()
        key = Scrypt(salt=salt, length=96, n=2 ** 15, r=8, p=1).derive(passphrase.encode('utf-8'))
        self._data = AESGCM(key[:32])
        self._names = AESSIV(key[32:])

    def remote_name(self, path):
        """The name a file has in the dataset. Folder structure is kept, every name is encrypted."""
        parts = []
        for part in path.strip('/').split('/'):
            sealed = self._names.encrypt(part.encode('utf-8'), None)
            text = base64.urlsafe_b64encode(sealed).decode().rstrip('=')
            # A long (for example Hindi) name grows past what a file system accepts: continue it in a
            # sub-folder, marked with "~".
            while len(text) > NAME_LIMIT:
                parts.append(text[:NAME_LIMIT] + '~')
                text = text[NAME_LIMIT:]
            parts.append(text)
        return PREFIX + '/'.join(parts)

    def local_name(self, remote):
        """The reverse of remote_name, or None if this key did not make it."""
        if not remote.startswith(PREFIX):
            return None
        try:
            parts, held = [], ''
            for piece in remote[len(PREFIX):].split('/'):
                if piece.endswith('~'):
                    held += piece[:-1]
                    continue
                text, held = held + piece, ''
                sealed = base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))
                parts.append(self._names.decrypt(sealed, None).decode('utf-8'))
            return '/'.join(parts) if parts and not held else None
        except Exception:
            return None

    def seal(self, path, data):
        nonce = os.urandom(12)
        # The file's name is part of the check, so encrypted files cannot be swapped around unnoticed.
        return MAGIC + nonce + self._data.encrypt(nonce, data, MAGIC + path.encode('utf-8'))

    def open(self, path, blob):
        if blob[:4] != MAGIC:
            raise WrongKey('not an encrypted Web Scrap file')
        try:
            return self._data.decrypt(blob[4:16], blob[16:], MAGIC + path.encode('utf-8'))
        except Exception as e:
            raise WrongKey('wrong encryption key, or the file was changed') from e
