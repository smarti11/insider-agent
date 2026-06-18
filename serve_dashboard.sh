#!/bin/bash
cd "$(dirname "$0")/.."
exec venv/bin/python3 -m http.server 8083 --bind 0.0.0.0 --directory dashboard
