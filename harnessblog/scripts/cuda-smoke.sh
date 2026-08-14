#!/usr/bin/env bash
set -euo pipefail

required_docker_host='unix:///run/user/1006/docker.sock'
if [[ "${DOCKER_HOST:-}" != "$required_docker_host" ]]; then
  echo "refusing CUDA smoke: set DOCKER_HOST=$required_docker_host" >&2
  exit 2
fi
gpu_selector="${1:?usage: $0 <H200 GPU UUID or index>}"

docker run --rm --gpus "device=$gpu_selector" harnessblog/base:cuda12.8 bash -lc '
cat >/tmp/smoke.cu <<"CUDA"
#include <cstdio>
__global__ void add(double *x) { x[threadIdx.x] += 1.0; }
int main() {
  double h[1] = {41.0}, *d;
  cudaMalloc(&d, sizeof(double));
  cudaMemcpy(d, h, sizeof(double), cudaMemcpyHostToDevice);
  add<<<1,1>>>(d);
  cudaMemcpy(h, d, sizeof(double), cudaMemcpyDeviceToHost);
  cudaFree(d);
  std::printf("%.1f\n", h[0]);
  return h[0] == 42.0 ? 0 : 1;
}
CUDA
nvcc -arch=sm_90 /tmp/smoke.cu -o /tmp/smoke && /tmp/smoke
'
