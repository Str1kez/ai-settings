FROM node:26-bookworm-slim

# OpenCode V2 ships a standalone binary. Version and verified Linux digests live
# in opencode.lock.json; the sandbox passes them as build arguments so this file
# never duplicates the pin. Use `python -m instruction_evals.sandbox build` or
# `update-pin` instead of hardcoding a release here.
ARG OPENCODE_VERSION
ARG OPENCODE_ARCH
ARG OPENCODE_ARCHIVE_SHA
ARG OPENCODE_BINARY_SHA
ARG OPENCODE_ARCHIVE_SHA_ARM64
ARG OPENCODE_ARCHIVE_SHA_AMD64
ARG OPENCODE_BINARY_SHA_ARM64
ARG OPENCODE_BINARY_SHA_AMD64
ARG TARGETARCH
ARG EVAL_CONTAINER_SHA=unknown

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git jq ripgrep util-linux \
 && rm -rf /var/lib/apt/lists/*

RUN set -eu; \
    [ -n "${OPENCODE_VERSION}" ] || { echo "OPENCODE_VERSION build arg is required; use instruction_evals.sandbox build" >&2; exit 1; }; \
    [ -n "${OPENCODE_ARCH}" ] || { echo "OPENCODE_ARCH build arg is required" >&2; exit 1; }; \
    [ -z "${TARGETARCH:-}" ] || [ "${TARGETARCH}" = "${OPENCODE_ARCH}" ] || { echo "OPENCODE_ARCH ${OPENCODE_ARCH} does not match TARGETARCH ${TARGETARCH}" >&2; exit 1; }; \
    case "${OPENCODE_ARCH}" in \
      arm64) asset="opencode-linux-arm64.tar.gz"; \
             archive_sha="${OPENCODE_ARCHIVE_SHA_ARM64}"; \
             binary_sha="${OPENCODE_BINARY_SHA_ARM64}" ;; \
      amd64) asset="opencode-linux-x64-baseline.tar.gz"; \
             archive_sha="${OPENCODE_ARCHIVE_SHA_AMD64}"; \
             binary_sha="${OPENCODE_BINARY_SHA_AMD64}" ;; \
      *) echo "unsupported OPENCODE_ARCH: ${OPENCODE_ARCH}" >&2; exit 1 ;; \
    esac; \
    [ -n "${archive_sha}" ] && [ -n "${binary_sha}" ] || { echo "missing pinned digest for ${OPENCODE_ARCH}" >&2; exit 1; }; \
    [ "${archive_sha}" = "${OPENCODE_ARCHIVE_SHA}" ] && [ "${binary_sha}" = "${OPENCODE_BINARY_SHA}" ] || { echo "selected OpenCode pin does not match ${OPENCODE_ARCH}" >&2; exit 1; }; \
    url="https://opencode.ai/files/bin/${OPENCODE_VERSION}/${asset}"; \
    curl -fsSL "${url}" -o /tmp/opencode.tar.gz; \
    echo "${archive_sha}  /tmp/opencode.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/opencode.tar.gz -C /usr/local/bin; \
    chmod +x /usr/local/bin/opencode; \
    echo "${binary_sha}  /usr/local/bin/opencode" | sha256sum -c -; \
    rm /tmp/opencode.tar.gz

COPY entrypoint.sh /usr/local/bin/sandbox-entrypoint
COPY load_check.sh /usr/local/bin/eval-load-probe
COPY profile_probe.sh /usr/local/bin/eval-profile-probe
COPY example_task.sh /usr/local/bin/eval-example-task
COPY stub_provider.mjs /usr/local/bin/eval-stub-provider.mjs
RUN chmod +x /usr/local/bin/sandbox-entrypoint /usr/local/bin/eval-load-probe /usr/local/bin/eval-profile-probe /usr/local/bin/eval-example-task

ENV OPENCODE_DISABLE_AUTOUPDATE=1
ENV HOME=/home/node

LABEL org.ai-settings.opencode-version="${OPENCODE_VERSION}"
LABEL org.ai-settings.opencode-arch="${OPENCODE_ARCH}"
LABEL org.ai-settings.opencode-archive-sha256="${OPENCODE_ARCHIVE_SHA}"
LABEL org.ai-settings.opencode-binary-sha256="${OPENCODE_BINARY_SHA}"
LABEL org.ai-settings.container-sha256="${EVAL_CONTAINER_SHA}"

WORKDIR /home/node/repo
ENTRYPOINT ["/usr/local/bin/sandbox-entrypoint"]
CMD ["opencode", "--help"]
