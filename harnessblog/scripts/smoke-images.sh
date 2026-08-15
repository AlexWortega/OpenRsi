#!/usr/bin/env bash
set -euo pipefail

required_docker_host='unix:///run/user/1006/docker.sock'
if [[ "${DOCKER_HOST:-}" != "$required_docker_host" ]]; then
  echo "refusing smoke: set DOCKER_HOST=$required_docker_host" >&2
  exit 2
fi

target="${1:-all}"
if [[ "$target" != "all" && "$target" != "ouroboros" ]]; then
  echo "usage: $0 [all|ouroboros]" >&2
  exit 2
fi

if [[ "$target" == "all" ]]; then
  docker run --rm harnessblog/pi:0.84.1 pi --version
  docker run --rm harnessblog/cline:3.0.53 cline --version
  docker run --rm harnessblog/hermes:v2026.8.3 hermes version
  docker run --rm harnessblog/claude:2.1.228 claude --version
  docker run --rm harnessblog/codex:0.147.0 codex --version
fi
docker run --rm harnessblog/ouroboros:6.101.1 ouroboros --help >/dev/null
