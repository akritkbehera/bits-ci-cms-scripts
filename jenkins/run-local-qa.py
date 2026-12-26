#!/usr/bin/env python3
"""Run upstream cms-bot QA without publishing to production IB log paths."""
import os
import sys

sys.path.insert(0, os.environ['CMS_BOT_DIR'])
import logUpdater
import runTests

# runTests.py calls LogUpdater after each test. Keep its local reports and
# prevent rsync/ssh from overwriting the standard CVMFS-based IB QA results.
def keep_local(self, what, logSubDir='', tgtDirIn=None):
    print('Keeping QA artifact locally:', what)

logUpdater.LogUpdater.copyLogs = keep_local
runTests.main()
