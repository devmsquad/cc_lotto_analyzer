import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("ANALYZER_DATA_DIR", tempfile.mkdtemp(prefix="draw-analyzer-test-"))
os.environ.setdefault("AUTH_DISABLED", "true")


def pytest_configure(config):
    config.addinivalue_line("markers", "slow: Power 7 (18.6 million draws)")
