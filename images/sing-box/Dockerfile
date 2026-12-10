# syntax=docker/dockerfile:1

FROM --platform=$BUILDPLATFORM debian:13-slim AS download

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

ARG SING_BOX_VERSION=1.13.21
ARG SING_BOX_SHA256_AMD64=24f9ef8e7234e13e71e74c3598a4164c5fe07b7b67ccc6e96cf68b54789f72cd
ARG SING_BOX_SHA256_ARM64=3e30b876c9a93c19e503e2a2d6249cf05e6a26766553d4b61e1daf48223f304f
ARG TARGETARCH

RUN set -eu; \
    case "${TARGETARCH}" in \
        amd64) sing_box_arch="amd64"; sing_box_sha256="${SING_BOX_SHA256_AMD64}" ;; \
        arm64) sing_box_arch="arm64"; sing_box_sha256="${SING_BOX_SHA256_ARM64}" ;; \
        *) echo "Unsupported architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fSL --retry 3 --connect-timeout 15 --max-time 180 \
        -o /tmp/sing-box.tar.gz \
        "https://github.com/SagerNet/sing-box/releases/download/v${SING_BOX_VERSION}/sing-box-${SING_BOX_VERSION}-linux-${sing_box_arch}.tar.gz"; \
    printf '%s  %s\n' "${sing_box_sha256}" /tmp/sing-box.tar.gz | sha256sum -c -; \
    tar -xzf /tmp/sing-box.tar.gz -C /tmp \
        "sing-box-${SING_BOX_VERSION}-linux-${sing_box_arch}/sing-box"; \
    install -Dm755 "/tmp/sing-box-${SING_BOX_VERSION}-linux-${sing_box_arch}/sing-box" /out/sing-box

FROM debian:13-slim

COPY --from=download /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=download /out/sing-box /usr/local/bin/sing-box

RUN sing-box version

CMD ["sing-box", "run", "-c", "/etc/sing-box/config.json"]
