"""
கரிகாலன் AI (Karikalan AI) — Entry Point
Run: streamlit run streamlit_app.py

[FIX] Replaced os.chdir() with sys.path.insert() — chdir is process-wide
and breaks concurrent threads on Streamlit Cloud's multi-worker runtime.
"""
import os
import sys
import runpy

_pkg_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "zeravaneai")
if _pkg_root not in sys.path:
    sys.path.insert(0, _pkg_root)

runpy.run_path(os.path.join(_pkg_root, "frontend", "app.py"), run_name="__main__")
