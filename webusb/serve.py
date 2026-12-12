"""Serve the static monitor and its repository contract on loopback."""

import argparse
import hashlib
import json
import subprocess
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
sys.path.insert(0, str(REPO))
from firmware.tools.build_firmware import source_fingerprint

CONFIG = REPO / "experiments/composite-usb.json"
FIXTURES = REPO / "protocol/fixtures-v3"


def provenance():
    sources = [
        *(p for p in (ROOT / "public").iterdir() if p.is_file()),
        Path(__file__),
        *FIXTURES.glob("*.bin"),
    ]
    commit = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "HEAD"],
        capture_output=True,
        check=False,
        text=True,
    )
    return {
        "source_commit": commit.stdout.strip() if commit.returncode == 0 else None,
        "source_sha256": source_fingerprint(sources, root=REPO),
        "configuration_sha256": hashlib.sha256(CONFIG.read_bytes()).hexdigest(),
    }


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT / "public"), **kwargs)

    def do_GET(self):
        route = urlsplit(self.path).path
        if route == "/fixtures-v3.json":
            payload = {p.name: p.read_bytes().hex() for p in FIXTURES.glob("*.bin")}
        elif route == "/provenance.json":
            payload = provenance()
        else:
            return super().do_GET()
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def translate_path(self, path):
        if urlsplit(path).path == "/experiment.json":
            return str(CONFIG)
        return super().translate_path(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    ThreadingHTTPServer(
        ("127.0.0.1", parser.parse_args().port), Handler
    ).serve_forever()
