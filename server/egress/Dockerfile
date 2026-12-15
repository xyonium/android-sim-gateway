FROM alpine:3.21

# BuildKit populates TARGETARCH automatically (amd64 / arm64); fallback to uname -m below.
ARG TARGETARCH=""
# Pinned stable sing-box 1.13.x release (uses static -musl tarballs compatible with Alpine).
ARG SINGBOX_VERSION=1.13.21

RUN apk add --no-cache \
        iptables \
        iproute2 \
        iproute2-tc \
        procps \
        coreutils \
        ca-certificates \
        tzdata \
        curl

# Download the official sing-box musl release tarball for TARGETARCH and verify SHA-256.
# Upstream SagerNet releases publish asset SHA-256 digests in release metadata rather
# than separate .sha256 files; we pin the official digests for 1.13.21 and fall back
# to .sha256 / GitHub release metadata if SINGBOX_VERSION is overridden at build time.
RUN set -eu; \
    arch="${TARGETARCH}"; \
    if [ -z "$arch" ]; then \
        case "$(uname -m)" in \
            x86_64|amd64) arch="amd64" ;; \
            aarch64|arm64) arch="arm64" ;; \
            *) echo "Unsupported architecture: $(uname -m)" >&2; exit 1 ;; \
        esac; \
    fi; \
    case "$arch" in \
        amd64|arm64) ;; \
        *) echo "Unsupported TARGETARCH: $arch (expected amd64 or arm64)" >&2; exit 1 ;; \
    esac; \
    tarball="sing-box-${SINGBOX_VERSION}-linux-${arch}-musl.tar.gz"; \
    base_url="https://github.com/SagerNet/sing-box/releases/download/v${SINGBOX_VERSION}"; \
    tmpdir="$(mktemp -d)"; \
    trap 'rm -rf "$tmpdir"' EXIT; \
    curl -fsSL "${base_url}/${tarball}" -o "${tmpdir}/${tarball}"; \
    expected_sha256=""; \
    if [ "${SINGBOX_VERSION}" = "1.13.21" ]; then \
        case "$arch" in \
            amd64) expected_sha256="8864abb3b72a6b404445a8c25183c79cfa44a80def0d775ac79578e74fb980e7" ;; \
            arm64) expected_sha256="5cf4d77d21101a6f20ada0debb8a137dbb380e2c1e503abc33e1d307216fa9c1" ;; \
        esac; \
    elif curl -fsSL "${base_url}/${tarball}.sha256" -o "${tmpdir}/${tarball}.sha256" 2>/dev/null; then \
        expected_sha256="$(awk '{print $1; exit}' "${tmpdir}/${tarball}.sha256")"; \
    else \
        expected_sha256="$(curl -fsSL "https://api.github.com/repos/SagerNet/sing-box/releases/tags/v${SINGBOX_VERSION}" \
            | awk -v name="\"name\": \"${tarball}\"" '
                $0 ~ name { found=1; next }
                found && /"digest": "sha256:/ {
                    gsub(/.*"sha256:/, "");
                    gsub(/".*/, "");
                    print;
                    exit;
                }')"; \
    fi; \
    [ -n "$expected_sha256" ] || { echo "Failed to determine SHA-256 for ${tarball}" >&2; exit 1; }; \
    printf '%s  %s\n' "$expected_sha256" "$tarball" > "${tmpdir}/${tarball}.sha256"; \
    (cd "$tmpdir" && sha256sum -c "${tarball}.sha256"); \
    tar -xzf "${tmpdir}/${tarball}" -C "$tmpdir"; \
    install -m 0755 "${tmpdir}/sing-box-${SINGBOX_VERSION}-linux-${arch}-musl/sing-box" /usr/local/bin/sing-box; \
    /usr/local/bin/sing-box version

COPY entrypoint.sh /opt/asgw/entrypoint.sh
RUN chmod +x /opt/asgw/entrypoint.sh

ENTRYPOINT ["/bin/sh", "/opt/asgw/entrypoint.sh"]
