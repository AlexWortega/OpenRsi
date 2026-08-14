#!/usr/bin/env bash
set -euo pipefail

required_docker_host='unix:///run/user/1006/docker.sock'
if [[ "${DOCKER_HOST:-}" != "$required_docker_host" ]]; then
  echo "refusing build: set DOCKER_HOST=$required_docker_host" >&2
  exit 2
fi

target="${1:-all}"
if [[ "$target" != "all" && "$target" != "ouroboros" ]]; then
  echo "usage: $0 [all|ouroboros]" >&2
  exit 2
fi

docker build -f docker/base.Dockerfile -t harnessblog/base:cuda12.8 .

if [[ "$target" == "all" ]]; then
  docker build -f docker/pi.Dockerfile --build-arg VERSION=0.84.1 -t harnessblog/pi:0.84.1 .
  docker build -f docker/cline.Dockerfile --build-arg VERSION=3.0.53 -t harnessblog/cline:3.0.53 .
  docker build -f docker/hermes.Dockerfile --build-arg VERSION=v2026.8.3 -t harnessblog/hermes:v2026.8.3 .
  docker build -f docker/claude.Dockerfile --build-arg VERSION=2.1.228 -t harnessblog/claude:2.1.228 .
  docker build -f docker/codex.Dockerfile --build-arg VERSION=0.147.0 -t harnessblog/codex:0.147.0 .
fi

docker build -f docker/ouroboros.Dockerfile \
  --build-arg VERSION=6.101.1 \
  --build-arg OUROBOROS_SHA=b5e216975e8c5653f4b24886e7dcc878399b8124 \
  --build-arg OUROBOROS_TREE=0aad326e2b6f1595687b9d13296058acd2aab3a7 \
  --build-arg OUROBOROS_DESCRIBE=v6.100.0-35-gb5e21697 \
  -t harnessblog/ouroboros:6.101.1 .
