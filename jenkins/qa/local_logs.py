"""Local-only QA artifact recorder. Jenkins owns all artifact publication."""
import json
import os
from pathlib import Path
import shutil


class LocalLogs:
    def __init__(self, release_dir):
        self.release = Path(release_dir).resolve()
        self.output = Path(os.environ["QA_ARTIFACT_DIR"]).resolve()
        self.output.mkdir(parents=True, exist_ok=True)

    def updateLogFile(self, fileIn, subTrgDir=None):
        # Keep the original relative path. The old remote subdirectory is irrelevant.
        source = self.release / fileIn
        if not source.exists():
            print("QA artifact missing:", source)
            return
        if not source.resolve().is_relative_to(self.release) or source.is_symlink():
            raise ValueError(f"Refusing to archive external path: {source}")
        relative = source.relative_to(self.release)
        target = self.output / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            for child in sorted(source.rglob("*")):
                if child.is_file() and not child.is_symlink():
                    self.updateLogFile(str(child))
        elif source.is_file():
            shutil.copyfile(source, target)
            print("Recorded QA artifact:", relative)

    def updateUnitTestLogs(self):
        for name in ("unitTests1.log", "unitTests.log", "unitTests-summary.log",
                     "unitTestResults.pkl", "unitTestLogs.zip"):
            self.updateLogFile(name)
        for log in self.release.glob("tmp/*/src/*/*/test/*/testing.log"):
            self.updateLogFile(str(log))

    def updateDupDictTestLogs(self):
        for log in self.release.glob("dupDict-*.log"):
            self.updateLogFile(str(log))

    def updateCodeRulesCheckerLogs(self):
        self.updateLogFile("codeRules")

    def finish(self, failures):
        (self.output / "qa-status.json").write_text(json.dumps({
            "release": self.release.name,
            "architecture": os.environ.get("SCRAM_ARCH"),
            "status": "failed" if failures else "passed",
            "failed_commands": failures,
        }, indent=2) + "\n")
