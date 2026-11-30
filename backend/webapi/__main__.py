"""Run the API locally (in-memory store, no AWS): ``python -m webapi`` from backend/.

Serves http://localhost:8000. A frontend on http://localhost:5000 can call it
(set its API base URL to http://localhost:8000).
"""

from __future__ import annotations

import argparse

from webapi import create_app

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--port", type=int, default=8000)
args = parser.parse_args()
create_app().run(host="127.0.0.1", port=args.port, debug=False)
