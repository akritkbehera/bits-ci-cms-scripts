#!/usr/bin/env python3
"""Compatibility entrypoint for the repository-local QA runner."""
import runpy
from pathlib import Path
import sys

qa = Path(__file__).resolve().parent / "qa"
sys.path.insert(0, str(qa))
runpy.run_path(str(qa / "runTests.py"), run_name="__main__")
