#!/bin/bash
# Add this as a build step AFTER the successful bits build.
set -e -o pipefail
: "${WORKSPACE:?}"
: "${PACKAGE:?}"
: "${WRITE_STORE_BUCKET:?}"
python3 - <<'PY'
import json, os, re
from pathlib import Path
ws = Path(os.environ['WORKSPACE'])
status = json.loads((ws / 'build-status.json').read_text())
package = os.environ['PACKAGE']
arch = status['architecture']
target = next((p for p in status['packages'] if p['package'] == package), None)
if not target or not re.fullmatch(r'[0-9a-f]{40}', target.get('hash') or ''):
    raise SystemExit('Missing target package hash in build-status.json')
(ws / 'qa-parameters.properties').write_text(
    f'PACKAGE={package}\nARCHITECTURE={arch}\nPACKAGE_HASH={target["hash"]}\nSTORE_BUCKET={os.environ["WRITE_STORE_BUCKET"]}\n'
)
PY
