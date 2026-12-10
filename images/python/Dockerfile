# syntax=docker/dockerfile:1

ARG PYTHON_VERSION=3.14
ARG PYTHON_VARIANT=slim-trixie
ARG AGE_VERSION=1.3.1
ARG AGE_SHA256_AMD64=bdc69c09cbdd6cf8b1f333d372a1f58247b3a33146406333e30c0f26e8f51377
ARG AGE_SHA256_ARM64=c6878a324421b69e3e20b00ba17c04bc5c6dab0030cfe55bf8f68fa8d9e9093a
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.11.26@sha256:3d868e555f8f1dbc324afa005066cd11e1053fc4743b9808ca8025283e65efa5

FROM ${UV_IMAGE} AS uv

FROM python:${PYTHON_VERSION}-${PYTHON_VARIANT} AS python

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

FROM python AS age

ARG AGE_VERSION
ARG AGE_SHA256_AMD64
ARG AGE_SHA256_ARM64
ARG TARGETARCH

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends curl tar; \
    rm -rf /var/lib/apt/lists/*; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "${arch}" in \
        amd64) age_arch="amd64"; age_sha256="${AGE_SHA256_AMD64}" ;; \
        arm64) age_arch="arm64"; age_sha256="${AGE_SHA256_ARM64}" ;; \
        *) echo "Unsupported architecture: ${arch}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL \
        "https://github.com/FiloSottile/age/releases/download/v${AGE_VERSION}/age-v${AGE_VERSION}-linux-${age_arch}.tar.gz" \
        -o /tmp/age.tar.gz; \
    echo "${age_sha256}  /tmp/age.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/age.tar.gz -C /tmp; \
    install -m 0755 "/tmp/age/age" /usr/local/bin/age; \
    install -m 0755 "/tmp/age/age-keygen" /usr/local/bin/age-keygen; \
    rm -rf /tmp/age /tmp/age.tar.gz; \
    age --version; \
    age-keygen --help >/dev/null

FROM python AS runtime

COPY --from=age /usr/local/bin/age /usr/local/bin/age

RUN python --version \
    && age --version

FROM runtime AS builder

ENV UV_PYTHON_DOWNLOADS=0 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY --from=uv /uv /uvx /usr/local/bin/
COPY --from=age /usr/local/bin/age-keygen /usr/local/bin/age-keygen

RUN uv --version \
    && age-keygen --help >/dev/null
