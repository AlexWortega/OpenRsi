ARG BASE_IMAGE=harnessblog/base:cuda12.8
FROM ${BASE_IMAGE}
ARG VERSION=6.101.1
ARG OUROBOROS_SHA=f184c2a89f632e68c87947b0e6e72b81224f0cd9
ARG OUROBOROS_TREE=2871a2305f4300fea23f03f21045bae69b681a8f
ARG OUROBOROS_DESCRIBE=v6.100.0-33-gf184c2a8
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
