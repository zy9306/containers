# syntax=docker/dockerfile:1

ARG CADDY_VERSION=2.11.4

FROM --platform=$BUILDPLATFORM caddy:${CADDY_VERSION}-builder AS builder

ARG ALIDNS_VERSION=v1.0.29
ARG GOPROXY=https://proxy.golang.org,direct
ARG TARGETOS
ARG TARGETARCH

RUN CGO_ENABLED=0 GOOS="${TARGETOS}" GOARCH="${TARGETARCH}" GOPROXY="${GOPROXY}" \
    xcaddy build --output /usr/bin/caddy \
    --with "github.com/caddy-dns/alidns@${ALIDNS_VERSION}"

FROM caddy:${CADDY_VERSION}

COPY --from=builder /usr/bin/caddy /usr/bin/caddy

RUN caddy version && caddy list-modules | grep -q 'dns.providers.alidns'
