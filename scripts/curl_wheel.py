"""Prepares the cURL client (curl_cffi) for Android.

PyPI has official Android wheels, but they ask for cffi 2.x while Chaquopy only ships cffi 1.17.1.
The compiled module only uses the stable cffi module format, so the version requirement is relaxed
here; the on-device tests check that the result really loads and downloads pages.
"""
import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

VERSION = '0.15.0'
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main(abi):
    platform = 'android_24_' + abi.replace('-', '_')
    out = os.path.join(ROOT, 'app', 'wheels')
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run([sys.executable, '-m', 'pip', 'download', f'curl_cffi=={VERSION}', '--no-deps',
                        '--only-binary=:all:', '--platform', platform, '--python-version', '3.13', '-d', tmp], check=True)
        source = glob.glob(os.path.join(tmp, '*.whl'))[0]
        target = os.path.join(out, os.path.basename(source))
        patched = False
        with zipfile.ZipFile(source) as zin, zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename.endswith('.dist-info/METADATA'):
                    data, count = re.subn(rb'Requires-Dist: cffi>=2\.0\.0', b'Requires-Dist: cffi>=1.17', data)
                    patched = count == 1
                zout.writestr(item, data)
    if not patched:
        os.remove(target)
        raise SystemExit('The wheel no longer declares cffi>=2.0.0; check the new requirement')
    print(target)


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else 'arm64-v8a')
