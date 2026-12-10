#!/usr/bin/env python3
"""Compatibility entry point for older repository checkouts/deployment commands."""
from pathlib import Path
import runpy

if __name__ == '__main__':
    runpy.run_path(str(Path(__file__).resolve().parent / 'worker/refresh.py'), run_name='__main__')
