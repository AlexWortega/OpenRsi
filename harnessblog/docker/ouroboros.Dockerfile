ARG BASE_IMAGE=harnessblog/base:cuda12.8
FROM ${BASE_IMAGE}
ARG VERSION=6.101.1
ARG OUROBOROS_SHA=b5e216975e8c5653f4b24886e7dcc878399b8124
ARG OUROBOROS_TREE=0aad326e2b6f1595687b9d13296058acd2aab3a7
ARG OUROBOROS_DESCRIBE=v6.100.0-35-gb5e21697
USER root
RUN git clone https://github.com/razzant/ouroboros.git /opt/ouroboros \
    && git -C /opt/ouroboros checkout -q --detach "${OUROBOROS_SHA}" \
    && test "$(git -C /opt/ouroboros rev-parse HEAD)" = "${OUROBOROS_SHA}" \
    && test "$(git -C /opt/ouroboros rev-parse 'HEAD^{tree}')" = "${OUROBOROS_TREE}" \
    && test "$(git -C /opt/ouroboros describe --tags --always)" = "${OUROBOROS_DESCRIBE}" \
    && test "$(cat /opt/ouroboros/VERSION)" = "${VERSION}" \
    && test -z "$(git -C /opt/ouroboros status --porcelain)" \
    && test -n "$(git -C /opt/ouroboros describe --tags --always)" \
    && python3 -m pip install --no-cache-dir --ignore-installed "$(grep '^pip==' /opt/ouroboros/requirements-runtime.lock)" \
    && grep -v '^pip==' /opt/ouroboros/requirements-runtime.lock > /tmp/ouroboros-requirements.lock \
    && python3 -m pip install --no-cache-dir -r /tmp/ouroboros-requirements.lock \
    && python3 -m pip install --no-cache-dir --editable /opt/ouroboros --no-deps \
    && rm -f /tmp/ouroboros-requirements.lock \
    && test -z "$(git -C /opt/ouroboros status --porcelain)" \
    && case "$(git -C /opt/ouroboros describe --tags --always --dirty)" in *-dirty) exit 1;; *) true;; esac \
    && install -d -o agent -g agent /home/agent/Ouroboros/data
USER agent
