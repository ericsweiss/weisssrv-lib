# The job image of ci/test/tls-client-profile-smoke.yml: OpenSSL reference
# listeners, the smoke driver and a docker CLI for the client containers.
# Build context is THIS directory. Digest bump: docker buildx imagetools inspect debian:trixie
FROM debian:trixie@sha256:3cda3ca472ce45507a5109c6a3907093e24d9ae67d55954c9a07a45665dafba2

# The listeners are the reference every profile is judged against, so their
# OpenSSL must be the trixie-security 3.5.10 line or later; older fails the build.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
         openssl libssl3t64 ca-certificates curl git python3 python3-yaml \
    && rm -rf /var/lib/apt/lists/* \
    && for pkg in openssl libssl3t64; do \
         v=$(dpkg-query -W -f='${Version}' "$pkg"); \
         dpkg --compare-versions "$v" ge 3.5.10-1~deb13u1 \
           || { echo "$pkg $v is below the 3.5.10-1~deb13u1 floor"; exit 1; }; \
       done \
    && openssl version

# Static docker CLI for the client containers the driver starts in the DinD
# sidecar. Version and both shas are held equal to ci/build/docker-build.yml's
# defaults by tests/test_pin_parity.py.
RUN ARCH=$(dpkg --print-architecture) \
    && case "$ARCH" in \
         amd64) DOCKER_ARCH=x86_64; DOCKER_SHA256=9ac225999fd5e863f7694c728ef23d480616b1e5639328fa309befd4243d69eb;; \
         arm64) DOCKER_ARCH=aarch64; DOCKER_SHA256=873b3e0207857c3b2f28392fb922f3ea6efe37620c16d4d4aaf2fef409c90b73;; \
         *) echo "unsupported: $ARCH"; exit 1;; \
       esac \
    && curl -fsSL "https://download.docker.com/linux/static/stable/${DOCKER_ARCH}/docker-29.9.2.tgz" -o /tmp/docker.tgz \
    && echo "${DOCKER_SHA256}  /tmp/docker.tgz" | sha256sum -c - \
    && tar xz --strip-components=1 -C /usr/local/bin -f /tmp/docker.tgz docker/docker \
    && rm /tmp/docker.tgz \
    && docker --version

COPY tls_probe.py /usr/local/bin/tls-probe
RUN chmod 0755 /usr/local/bin/tls-probe && tls-probe --help >/dev/null
