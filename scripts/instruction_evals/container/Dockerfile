FROM node:26-bookworm-slim

# OpenCode V2 ships a standalone binary. The npm package `opencode-ai` is V1 and
# would install a different CLI, so the version and both digests are pinned here.
ARG OPENCODE_VERSION=2.2.4
ARG TARGETARCH
ARG EVAL_CONTAINER_SHA=unknown

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git jq ripgrep util-linux \
 && rm -rf /var/lib/apt/lists/*

RUN set -eu; \
    case "${TARGETARCH:-arm64}" in \
      arm64) asset="opencode-linux-arm64.tar.gz"; \
             digest="81edcae078f36356cde3cf57d0cc6627896b18d1bddf47317cb025c56fcffd93" ;; \
      amd64) asset="opencode-linux-x64-baseline.tar.gz"; \
             digest="1b70ce4a88e27c3643c2bb61c757dfe173b4e3629926ce808d45f3774d87826e" ;; \
      *) echo "unsupported TARGETARCH: ${TARGETARCH:-}" >&2; exit 1 ;; \
    esac; \
    url="https://opencode.ai/files/bin/${OPENCODE_VERSION}/${asset}"; \
    curl -fsSL "${url}" -o /tmp/opencode.tar.gz; \
    echo "${digest}  /tmp/opencode.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/opencode.tar.gz -C /usr/local/bin; \
    chmod +x /usr/local/bin/opencode; \
    rm /tmp/opencode.tar.gz

COPY entrypoint.sh /usr/local/bin/sandbox-entrypoint
COPY load_check.sh /usr/local/bin/eval-load-probe
COPY example_task.sh /usr/local/bin/eval-example-task
COPY stub_provider.mjs /usr/local/bin/eval-stub-provider.mjs
RUN chmod +x /usr/local/bin/sandbox-entrypoint /usr/local/bin/eval-load-probe /usr/local/bin/eval-example-task

ENV OPENCODE_DISABLE_AUTOUPDATE=1
ENV HOME=/home/node

LABEL org.ai-settings.opencode-version="${OPENCODE_VERSION}"
LABEL org.ai-settings.container-sha256="${EVAL_CONTAINER_SHA}"

WORKDIR /home/node/repo
ENTRYPOINT ["/usr/local/bin/sandbox-entrypoint"]
CMD ["opencode", "--help"]
