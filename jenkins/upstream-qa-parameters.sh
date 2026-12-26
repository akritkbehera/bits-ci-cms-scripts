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
# system-externals may not appear in the CMSSW status graph. Accept its
# separate status report (or explicit hash from the upstream job) as well.
system_hash = os.environ.get('SYSTEM_EXTERNALS_HASH', '')
system_status_path = ws / 'system-externals-status.json'
system_statuses = [status]
if system_status_path.is_file():
    system_status = json.loads(system_status_path.read_text())
    if system_status['architecture'] != arch:
        raise SystemExit('system-externals status architecture mismatch')
    system_statuses.append(system_status)
hashes = {p['hash'] for source in system_statuses for p in source['packages']
          if p['package'] == 'system-externals' and p.get('hash')}
if system_hash:
    hashes.add(system_hash)
if len(hashes) != 1 or not re.fullmatch(r'[0-9a-f]{40}', next(iter(hashes), '')):
    raise SystemExit('Missing or conflicting system-externals hash; supply SYSTEM_EXTERNALS_HASH or system-externals-status.json')
system_hash = hashes.pop()
(ws / 'qa-parameters.properties').write_text(
    f'PACKAGE={package}\nARCHITECTURE={arch}\nPACKAGE_HASH={target["hash"]}\nSYSTEM_EXTERNALS_HASH={system_hash}\nSTORE_BUCKET={os.environ["WRITE_STORE_BUCKET"]}\n'
)
PY
