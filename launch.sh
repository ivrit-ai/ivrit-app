#!/bin/sh
# xhost boot time, as the non-root 'app' user. One exec line: uvicorn becomes
# PID 1 and receives stop signals directly. The server (server/app.py) serves the
# app's pages (web/) and the transcription API; its schema migrates at startup.
set -eu
# The Android app's Turbo models (scripts/turbo_model.py), made in the
# background at low priority while the server serves. (Its speaker model is on
# Hugging Face: scripts/speaker_model.py.)
export TURBO_MODELS_DIR=/tmp/turbo-models
nice -n 19 python3 scripts/turbo_model.py q8_0 q4_0 > /tmp/turbo-models.log 2>&1 &
cd server
# xhostd kills a public instance 5 s after the stop signal. uvicorn waits for open
# requests before its shutdown (an upload's stream lasts until its file is
# transcoded), so at most 2 s: the rest is for handing the running jobs back to the
# hub (hand_back_credits in server/app.py).
exec uvicorn app:app --host 0.0.0.0 --port "${XHOSTD_HTTP_PORT:-${PORT:-8080}}" \
  --proxy-headers --forwarded-allow-ips='*' --timeout-graceful-shutdown 2
