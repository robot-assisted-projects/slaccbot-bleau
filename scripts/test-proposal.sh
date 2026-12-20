#!/usr/bin/env bash
# Run this trusted script from main, with a bot image built from trusted main.
set -euo pipefail
revision=$(git rev-parse --verify --end-of-options "${1:?provide a local commit}^{commit}")
git archive --format=tar "$revision" | docker run --rm -i --init \
  --pull never --network none --read-only --user 10001:10001 \
  --cap-drop ALL --security-opt no-new-privileges \
  --pids-limit 64 --memory 512m --cpus 1 \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m --workdir /tmp \
  slaccbot-bleau-bot:latest timeout -k 5s 60s sh -ec \
  'tar -xf - && python -m unittest discover -v'
