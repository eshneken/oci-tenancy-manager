# Build the upstream standard modules with a reviewed, checksum-pinned dependency graph.
FROM golang:1.27.5-alpine@sha256:5f45016684b61f62471a0fb44e9f5db16a4583df2cd2897c8e601123415c124d AS build
WORKDIR /src
ENV GOTOOLCHAIN=local
COPY go.mod go.sum ./
RUN sha256sum go.mod go.sum > /tmp/caddy-module-checksums \
    && go mod download && go mod verify \
    && sha256sum -c /tmp/caddy-module-checksums
COPY main.go ./
RUN --network=none CGO_ENABLED=0 go build -mod=readonly -trimpath -o /out/caddy .

# Keep the digest-pinned official runtime and install only the rebuilt binary.
FROM caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0
COPY --from=build /out/caddy /usr/bin/caddy
RUN apk upgrade --no-cache \
    && addgroup -g 10001 otm && adduser -D -H -u 10001 -G otm -s /sbin/nologin otm \
    && mkdir -p /data /config && chown -R 10001:10001 /data /config
USER 10001:10001
EXPOSE 8080 8443 9090
CMD ["caddy", "run", "--config", "/etc/otm-caddy/Caddyfile", "--adapter", "caddyfile"]
