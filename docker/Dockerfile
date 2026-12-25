# syntax=docker/dockerfile:1
#
# The slim headless image: the `bloodcraft` CLI, ffi-thin's C ABI library, the Blood
# engine library and the Python SDK wheel - and nothing else.
#
# It installs artifacts, never a checkout. The build context is dist/ (what
# `make package` produces) plus this directory; the compiler, the ffi-thin
# sources, the build store and the repository's internal documents are all
# outside it. packaging/check-artifacts.py proves both halves of that
# promise (the COPY sources and the base image) before an image is built.
#
# Base image: python-slim rather than distroless, because the SDK is a Python
# package reached through ctypes and a distroless base ships no interpreter and
# no pip. glibc in bookworm is 2.36, above the 2.27 floor the specification
# states, and shm_open has lived in glibc since 2.34, so no extra package is
# needed for the shared-memory channel.
# The index digest, not the floating tag: a tag moves under a release and
# would make two builds of the same commit install different interpreters.
FROM python:3.13-slim-bookworm@sha256:e7eb637a371cde6969075753238611dfda78dc9eeea4b5790708ebf4f1addee7

LABEL org.opencontainers.image.title="bloodcraft" \
      org.opencontainers.image.description="Headless Minecraft bot engine: CLI, C ABI and Python SDK" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.source="https://github.com/smile-minecraft/BloodCraft"

# No compiler, no git, no Blood toolchain: nothing in this image can build the
# project, which is exactly what "a container without Blood installed" means.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/usr/local/bin:$PATH

# The C ABI libraries and their headers, at the paths a C consumer links
# against. The SDK does not need them to work - the wheel carries its own copy -
# but a published image is also a C SDK distribution.
COPY dist/lib/libmcbot.so /usr/local/lib/bloodcraft/libmcbot.so
COPY dist/lib/libmcbot_engine.so /usr/local/lib/bloodcraft/libmcbot_engine.so
COPY dist/include/mcbot.h /usr/local/include/bloodcraft/mcbot.h
COPY dist/include/mcbot_shm.h /usr/local/include/bloodcraft/mcbot_shm.h
COPY dist/include/mcbot_engine.h /usr/local/include/bloodcraft/mcbot_engine.h
COPY dist/bloodcraft /usr/local/bin/bloodcraft

# The wheel, installed from the artifact with the package index switched off:
# a wheel that only works next to its checkout, or that needs the network to
# install, fails the build here rather than in a user's container. --no-deps is
# what "slim" means: the C ABI path imports only the standard library, and the
# training extras (numpy, torch, gymnasium) belong to whoever runs a policy.
COPY dist/*.whl /tmp/wheels/
RUN set -eu; \
    pip install --no-index --no-deps --disable-pip-version-check /tmp/wheels/*.whl; \
    rm -rf /tmp/wheels /root/.cache/pip

COPY docker/entrypoint.sh /usr/local/bin/bloodcraft-entry
COPY docker/smoke-cli.sh /usr/local/bin/bloodcraft-smoke-cli
COPY docker/smoke-wheel.py /usr/local/bin/bloodcraft-smoke-wheel
COPY docker/smoke-engine.py /usr/local/bin/bloodcraft-smoke-engine

RUN set -eu; \
    chmod 0755 /usr/local/bin/bloodcraft /usr/local/bin/bloodcraft-entry \
        /usr/local/bin/bloodcraft-smoke-cli /usr/local/bin/bloodcraft-smoke-wheel \
        /usr/local/bin/bloodcraft-smoke-engine; \
    chmod 0644 /usr/local/lib/bloodcraft/libmcbot.so /usr/local/lib/bloodcraft/libmcbot_engine.so \
        /usr/local/include/bloodcraft/mcbot.h /usr/local/include/bloodcraft/mcbot_shm.h \
        /usr/local/include/bloodcraft/mcbot_engine.h

# The build-time smoke test is the acceptance criterion: inside a container that
# has never seen Blood, run the CLI, then import the installed wheel, load the
# shared library it carries and call the C ABI. smoke-wheel.py runs with
# BLOODCRAFT_LIBRARY unset on purpose, so the wheel's own bundled library is the one
# that answers.
RUN set -eu; \
    /usr/local/bin/bloodcraft-smoke-cli; \
    python3 /usr/local/bin/bloodcraft-smoke-wheel; \
    python3 /usr/local/bin/bloodcraft-smoke-engine

# Unprivileged by default. 65532 is the conventional distroless "nonroot" uid,
# given numerically so it needs no /etc/passwd entry.
USER 65532:65532
WORKDIR /work

ENTRYPOINT ["/usr/local/bin/bloodcraft-entry"]
CMD ["--version"]
