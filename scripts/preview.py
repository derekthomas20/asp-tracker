"""Preview the built site (public/) on your own computer.

The site links to pages without ".html" (therxcurve.com/movers), the way
GitHub Pages serves them. Python's plain `http.server` doesn't do that, so
this small server adds it: /movers serves public/movers.html when that file
exists. Everything else works like `python -m http.server`.

Usage (from the repository root, after scripts/build_site.py):
    .venv\\Scripts\\python scripts/preview.py          then open http://localhost:8000
    .venv\\Scripts\\python scripts/preview.py 8001     another port
"""

from __future__ import annotations

import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PUBLIC = Path(__file__).resolve().parent.parent / "public"


class CleanURLHandler(SimpleHTTPRequestHandler):
    def translate_path(self, path: str) -> str:
        local = Path(super().translate_path(path))
        page = local.with_name(local.name + ".html")
        # Like GitHub Pages: /biosimilars is biosimilars.html even though a
        # biosimilars/ folder exists too; /biosimilars/ would be the folder.
        if not path.split("?", 1)[0].endswith("/") and not local.is_file() and page.is_file():
            return str(page)
        return str(local)

    def log_message(self, fmt: str, *args) -> None:
        # Only show requests that failed, to keep the window readable.
        if len(args) > 1 and str(args[1])[:1] in ("4", "5"):
            super().log_message(fmt, *args)


def main() -> int:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    if not PUBLIC.is_dir():
        print("public/ not found: run scripts/build_site.py first.")
        return 1
    server = ThreadingHTTPServer(("127.0.0.1", port), partial(CleanURLHandler, directory=str(PUBLIC)))
    print(f"Serving public/ at http://localhost:{port} (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
