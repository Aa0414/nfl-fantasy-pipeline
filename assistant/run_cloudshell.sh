#!/usr/bin/env bash
cd "$(dirname "$0")/.."
streamlit run assistant/app.py --server.port 8080 --server.headless true --server.enableCORS false --server.enableXsrfProtection false
