# BloodCraft monorepo entry point (Phase 0).
#
# Everything runs through this file so that no cache, store or scratch file
# leaves the checkout: BLOOD_CACHE_DIR, TMPDIR and every build output point at
# directories inside the worktree, and the compiler keeps one store per
# workspace root (./.blood), which is already inside it.
#
#   make verify          every Phase 0 gate (scripts/verify.sh execs this)
#   make toolchain       the toolchain pin and ABI lock check (+ self-test)
#   make codegen         regenerate packages/mc_proto/src/generated.blood and
#                        the snapshot tables in packages/mc_proto/src/generated/
#   make blood-check     blood check the whole workspace
#   make blood-test      run the Blood tests of every workspace member
#   make build           build build/bin/mcbot
#   make smoke           run the built binary's --version and --self-check
#   make package         build the release artifacts under dist/: libmcbot +
#                        mcbot.h, the Blood engine library + header and the
#                        py3-none-<platform> wheel, then audit every one
#   make package-check   re-audit dist/ without rebuilding (wheel content,
#                        image contents, artifact markers)
#   make clean           drop build outputs, scratch space, the store and native/ archives

SHELL := /bin/sh

ROOT := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))

# Toolchain: override any of these from the environment.
BLOOD ?= $(HOME)/.blood/default/blood
PYTHON ?= python3
CC ?= clang

# All caches and temporaries stay inside the checkout.
export BLOOD_CACHE_DIR := $(ROOT)/.tmp/blood-cache
export BLOOD_CACHE_MAX_GB := 4
export TMPDIR := $(ROOT)/.tmp/tmp
export PYTHONPATH := $(ROOT)/tools/codegen:$(ROOT)/sdk/python/src
export PYTHONDONTWRITEBYTECODE := 1

# The gate scripts read the same toolchain the recipes use. BLOOD_TOOLCHAIN
# is forced to local everywhere: a mismatched pin must fail the gate, never
# send the compiler to the network to auto-install a toolchain into ~/.blood.
export BLOOD PYTHON CC
export BLOOD_TOOLCHAIN := local

BUILD := $(ROOT)/build
BIN := $(BUILD)/bin
MCBOT := $(BIN)/mcbot

# Release artifacts. `make package` fills DIST and never leaves build/ behind:
# the C ABI library is compiled release-only (no -g, so no build-host paths in
# debug info) into the same directory.
DIST := $(ROOT)/dist
PACKAGE_BUILD := $(BUILD)/package
DIST_LIB := $(DIST)/lib
DIST_INCLUDE := $(DIST)/include

UNAME_S := $(shell uname -s)
MACOSX_DEPLOYMENT_TARGET ?= 15.0
CFLAGS ?= -std=c11 -O2 -g

# Release flags for anything that ships. -g is deliberately absent: a debug
# build records the build host's absolute source paths in the object, and those
# paths would then travel inside the wheel and the container image.
RELEASE_CFLAGS := -std=c11 -O2 -DNDEBUG

# The CPU baseline a published binary targets. `generic` keeps a release
# artifact usable on older servers than the machine that built it; developers
# who want their own machine's ISA set BLOOD_CPU themselves.
BLOOD_CPU_PACKAGE ?= generic
ifeq ($(UNAME_S),Darwin)
MCBOT_CFLAGS ?= -Wall -Wextra -Werror -fPIC -mmacosx-version-min=$(MACOSX_DEPLOYMENT_TARGET)
SHARED_LIB := libmcbot.dylib
SHARED_FLAG := -dynamiclib
SHARED_INSTALL_NAME := -install_name @rpath/libmcbot.dylib
else
MCBOT_CFLAGS ?= -Wall -Wextra -Werror -fPIC
SHARED_LIB := libmcbot.so
SHARED_FLAG := -shared
SHARED_INSTALL_NAME :=
endif
# glibc before 2.34 keeps shm_open/shm_unlink in librt, so every link this
# Makefile drives needs -lrt on Linux (see docs/blood-notes.md).
ifeq ($(UNAME_S),Linux)
SHM_LIBS ?= -lrt
# -std=c11 is strict ISO mode, and glibc then withholds the POSIX declarations
# and MAP_ANONYMOUS from the C test harnesses unless the feature macros are set.
C11_FEATURE_FLAGS ?= -D_POSIX_C_SOURCE=200809L -D_DEFAULT_SOURCE
else
SHM_LIBS ?=
C11_FEATURE_FLAGS ?=
endif
export CFLAGS MCBOT_CFLAGS MACOSX_DEPLOYMENT_TARGET SHM_LIBS RELEASE_CFLAGS SHARED_LIB

.PHONY: all verify dirs toolchain ffi-thin-lib ffi-thin-dylib ffi-thin-release \
        codegen codegen-check unittest \
        c-warnings dep-matrix blood-check blood-warnings blood-test build smoke \
        incremental shm-contract shm-roundtrip shm-asan session-timeout shm-create-race \
        build-mcp-e2e mcp-e2e clean

all: verify

verify: dirs toolchain codegen codegen-check unittest c-warnings dep-matrix \
        ffi-thin-lib blood-check blood-warnings blood-test build smoke incremental \
        package-self-test package package-verify image-smoke
	@printf '\nverify: every Phase 0 gate passed (including the packaging artifacts)\n'

dirs:
	@mkdir -p $(BIN) $(BLOOD_CACHE_DIR) $(TMPDIR)

# --- toolchain pin -----------------------------------------------------------
toolchain: dirs
	@$(PYTHON) scripts/check-toolchain-lock.py
	@$(PYTHON) scripts/check-toolchain-lock.py --self-test

# --- ffi-thin static library ------------------------------------------------
# Blood only links libraries that live inside the package that declares the
# ffi block, so the archive is published into each such package's native/
# directory (gitignored). The C sources and headers stay in ffi-thin/.
FFI_LINK_PACKAGES := packages/mc_core packages/mc_cli
FFI_THIN_LIB := $(BUILD)/ffi-thin/libmcbot.a
FFI_THIN_SRC := $(wildcard $(ROOT)/ffi-thin/src/*.c)
FFI_THIN_OBJ := $(patsubst $(ROOT)/ffi-thin/src/%.c,$(BUILD)/ffi-thin/obj/%.o,$(FFI_THIN_SRC))

# The same objects as a shared library, so a second process without C11 atomics
# (the Python peer) reaches the ordering code through ctypes instead of
# inventing its own ordering on the counters.
ifeq ($(UNAME_S),Darwin)
FFI_THIN_SO := $(BUILD)/ffi-thin/libmcbot.dylib
FFI_THIN_SO_FLAGS := -dynamiclib
else
FFI_THIN_SO := $(BUILD)/ffi-thin/libmcbot.so
FFI_THIN_SO_FLAGS := -shared
endif

ffi-thin-dylib: $(FFI_THIN_SO)

# Release archive for anything published. Two facts make this a separate
# object set rather than a flag on the developer one:
#
#   - `-g` records the build host's absolute source paths in the object, and
#     Blood links those objects into the binary and the cdylib, so a published
#     artifact would carry /Users/... or /Volumes/... strings;
#   - the developer archive is deliberately debuggable, and `make verify`
#     measures that build.
#
# The archive is still published into packages/*/native/ because Blood only
# links archives that live inside the package declaring the ffi block; only the
# contents differ.
FFI_THIN_RELEASE_OBJ := $(patsubst $(ROOT)/ffi-thin/src/%.c,$(PACKAGE_BUILD)/ffi-thin/obj/%.o,$(FFI_THIN_SRC))
FFI_THIN_RELEASE_LIB := $(PACKAGE_BUILD)/ffi-thin/libmcbot.a

# The publish step is its own phony target rather than part of the archive's
# recipe. Both archives are published to the same packages/*/native/libmcbot.a,
# so whichever ran last wins; if publishing only happened when the archive was
# stale, a `make verify` (which builds the debug archive) followed by
# `make package` would leave the debug archive in place and the engine library
# would be linked against it.
ffi-thin-release: $(FFI_THIN_RELEASE_LIB)
	@for pkg in $(FFI_LINK_PACKAGES); do \
		mkdir -p $(ROOT)/$$pkg/native && cp $(FFI_THIN_RELEASE_LIB) $(ROOT)/$$pkg/native/libmcbot.a; \
	done
	@printf 'ffi-thin-release: %s -> %s/native/libmcbot.a\n' "$(FFI_THIN_RELEASE_LIB)" "$(FFI_LINK_PACKAGES)"

$(PACKAGE_BUILD)/ffi-thin/obj/%.o: $(ROOT)/ffi-thin/src/%.c | dirs
	@mkdir -p $(dir $@)
	@$(CC) $(RELEASE_CFLAGS) $(MCBOT_CFLAGS) -I$(ROOT)/ffi-thin/include -c $< -o $@

$(FFI_THIN_RELEASE_LIB): $(FFI_THIN_RELEASE_OBJ)
	@mkdir -p $(dir $@)
	@rm -f $@
	@ar rcs $@ $(FFI_THIN_RELEASE_OBJ)

$(FFI_THIN_SO): $(FFI_THIN_OBJ)
	@$(CC) $(FFI_THIN_SO_FLAGS) -o $@ $(FFI_THIN_OBJ) $(SHM_LIBS)
	@printf 'ffi-thin: $@ (the ctypes peer loads this)\n'

ffi-thin-lib: $(FFI_THIN_LIB)
	@for pkg in $(FFI_LINK_PACKAGES); do \
		mkdir -p $(ROOT)/$$pkg/native && cp $(FFI_THIN_LIB) $(ROOT)/$$pkg/native/libmcbot.a; \
	done
	@printf 'ffi-thin: %s -> %s/native/libmcbot.a\n' "$(FFI_THIN_LIB)" "$(FFI_LINK_PACKAGES)"

$(FFI_THIN_LIB): $(FFI_THIN_OBJ)
	@rm -f $@
	@ar rcs $@ $(FFI_THIN_OBJ)

$(BUILD)/ffi-thin/obj/%.o: $(ROOT)/ffi-thin/src/%.c | dirs
	@mkdir -p $(dir $@)
	@$(CC) $(CFLAGS) $(MCBOT_CFLAGS) -I$(ROOT)/ffi-thin/include -c $< -o $@

# --- codegen -----------------------------------------------------------------
codegen: dirs
	@$(PYTHON) -m codegen --out packages/mc_proto/src/generated.blood
	@$(PYTHON) -m codegen --snapshot tools/codegen/spec/26.1 --generated packages/mc_proto/src/generated

codegen-check:
	@$(PYTHON) -m codegen --check
	@$(PYTHON) -m codegen --snapshot tools/codegen/spec/26.1 --generated packages/mc_proto/src/generated --check

# --- Python unit tests (codegen + SDK ABI contract) --------------------------
unittest:
	@$(PYTHON) -m unittest discover -s tools/codegen/tests -t tools/codegen/tests
	@$(PYTHON) -m unittest discover -s sdk/python/tests -t sdk/python/tests

# --- zero-warning gates ------------------------------------------------------
c-warnings: dirs
	@$(PYTHON) scripts/check-c-warnings.py --self-test
	@$(PYTHON) scripts/check-c-warnings.py

blood-warnings: dirs ffi-thin-lib
	@$(PYTHON) scripts/check-blood-warnings.py --self-test
	@$(PYTHON) scripts/check-blood-warnings.py

# --- one-way dependency matrix ----------------------------------------------
dep-matrix:
	@$(PYTHON) scripts/check-dep-matrix.py --self-test
	@$(PYTHON) scripts/check-dep-matrix.py

# --- Blood: check, test, build ---------------------------------------------
blood-check: dirs ffi-thin-lib
	@$(BLOOD) check

blood-test: ffi-thin-lib
	@$(BLOOD) test

build: dirs ffi-thin-lib
	@$(BLOOD) build mc_cli.main -o $(MCBOT)

smoke: build
	@$(MCBOT) --version
	@$(MCBOT) --self-check

# --- incrementality ---------------------------------------------------------
incremental: ffi-thin-lib
	@$(PYTHON) scripts/check-incremental.py

# --- release packaging ------------------------------------------------------
# `make package` is what a release job runs. It produces the same artifacts on
# every platform, so the wheel and the images are auditable before anything is
# published:
#
#   dist/lib/libmcbot.<ext>            ffi-thin's C ABI library, release-only
#   dist/include/mcbot.h               the two public headers
#   dist/include/mcbot_shm.h
#   dist/lib/libmcbot_engine.<ext>     the Blood half of the C ABI (@export)
#   dist/include/mcbot_engine.h        generated by --emit-header
#   dist/mcbot                         the CLI binary
#   dist/mcbot_sdk-<v>-py3-none-*.whl  the SDK wheel carrying libmcbot + headers
#
# Nothing here builds a container image: `make package` only produces the
# artifacts the images copy in, so a release machine never needs a Docker
# daemon and this checkout never fills a system disk with layers.
PACKAGE_PLATFORM ?=
PACKAGE_TAG ?= $(if $(PACKAGE_PLATFORM),--platform-tag $(PACKAGE_PLATFORM),)

.PHONY: package package-libs package-engine package-wheel package-cli package-check \
        package-audit package-self-test package-verify image-smoke docker-context

package: package-libs package-engine package-wheel package-cli package-check
	@printf 'package: %s\n' "$$(cd $(DIST) && ls -1 lib/* include/* *.whl mcbot 2>/dev/null | tr '\n' ' ')"

package-libs: dirs
	@mkdir -p $(DIST_LIB) $(DIST_INCLUDE) $(PACKAGE_BUILD)
	@$(CC) $(RELEASE_CFLAGS) $(MCBOT_CFLAGS) -I$(ROOT)/ffi-thin/include \
		$(SHARED_FLAG) $(SHARED_INSTALL_NAME) \
		-o $(DIST_LIB)/$(SHARED_LIB) \
		$(ROOT)/ffi-thin/src/mcbot_shm.c $(ROOT)/ffi-thin/src/mcbot_version.c $(SHM_LIBS)
	@cp $(ROOT)/ffi-thin/include/mcbot.h $(ROOT)/ffi-thin/include/mcbot_shm.h $(DIST_INCLUDE)/
	@printf 'package-libs: %s + headers\n' "$(DIST_LIB)/$(SHARED_LIB)"

# The Blood half. `--emit cdylib` exports exactly the @export functions and
# hides the runtime, so a C or Python consumer gets the wire ABI revision, the
# frame table and the cross-process self check without a Blood toolchain.
package-engine: dirs ffi-thin-release
	@mkdir -p $(DIST_LIB) $(DIST_INCLUDE) $(PACKAGE_BUILD)
	@BLOOD_CPU=$(BLOOD_CPU_PACKAGE) $(BLOOD) build mc_cli --release --emit cdylib \
		--emit-header $(DIST_INCLUDE)/mcbot_engine.h \
		-o $(DIST_LIB)/libmcbot_engine$$( [ '$(UNAME_S)' = Darwin ] && printf .dylib || printf .so )
	@printf 'package-engine: %s/libmcbot_engine + mcbot_engine.h\n' "$(DIST_LIB)"

package-wheel: package-libs
	@$(PYTHON) packaging/build-wheel.py \
		--package $(ROOT)/sdk/python/src/mcbot_sdk \
		--library $(DIST_LIB)/$(SHARED_LIB) \
		--header $(DIST_INCLUDE)/mcbot.h \
		--header $(DIST_INCLUDE)/mcbot_shm.h \
		--pyproject $(ROOT)/sdk/python/pyproject.toml \
		--readme $(ROOT)/sdk/python/README.md \
		--out $(DIST) $(PACKAGE_TAG)

# The CLI binary the slim image runs. Built with the same CPU baseline as the
# libraries so one image is reproducible from another machine.
package-cli: dirs ffi-thin-release
	@BLOOD_CPU=$(BLOOD_CPU_PACKAGE) $(BLOOD) build mc_cli.main --release -o $(DIST)/mcbot
	@printf 'package-cli: %s\n' "$(DIST)/mcbot"

# The audit is two gates: the wheel's own content, and the images' contexts.
# Both refuse toolchain, internal documents, Mojang assets and host paths, and
# both prove they refuse them before they accept anything.
package-check: package-audit package-self-test

# Install the wheel into a throwaway venv and call the C ABI from it. Both the
# exported PYTHONPATH and $MCBOT_LIBRARY are removed for the run, so the only
# mcbot_sdk the interpreter can reach is the installed wheel and the only
# library is the one inside it. Reinstalling over a fresh venv keeps the check
# honest: nothing from a previous run or from build/ can satisfy it.
PACKAGE_VENV_ROOT ?= $(ROOT)/build/package-venv

package-verify: package-wheel
	@rm -rf $(PACKAGE_VENV_ROOT)
	@mkdir -p $(PACKAGE_VENV_ROOT)
	@$(PYTHON) -m venv $(PACKAGE_VENV_ROOT)/venv
	@# The wheel path is resolved here, not with $(wildcard): make expands a
	@# wildcard when it parses this file, which is before package-wheel writes
	@# dist/, so a clean run would install nothing and pip would refuse.
	@wheel=$$(ls $(DIST)/*.whl 2>/dev/null | head -1); \
	if [ -z "$$wheel" ]; then echo 'package-verify: no wheel in $(DIST)' >&2; exit 1; fi; \
	env -u PYTHONPATH $(PACKAGE_VENV_ROOT)/venv/bin/python -m pip install \
		--quiet --no-index --no-deps --disable-pip-version-check "$$wheel"
	@env -u PYTHONPATH -u MCBOT_LIBRARY \
		$(PACKAGE_VENV_ROOT)/venv/bin/python $(ROOT)/packaging/wheel-abi-check.py \
		--require-packaged

# The four scripts under docker/ are what the images run at build time, so they
# are the container acceptance path. This target runs them here, without Docker:
# a script that only executes inside `docker build` is a script nothing checks,
# and a wrong `consume_ready` comparison in one of them failed both image builds
# while every gate stayed green. Each script takes its artifact as an argument,
# so the image and this target exercise the same code.
image-smoke: package
	@$(PYTHON) $(ROOT)/packaging/image-smoke.py --dist $(DIST)

package-audit:
	@$(PYTHON) packaging/check-wheel.py $(DIST)/*.whl
	@$(PYTHON) packaging/check-artifacts.py --dist $(DIST) \
		--docker $(ROOT)/docker

package-self-test:
	@$(PYTHON) packaging/check-wheel.py --self-test
	@$(PYTHON) packaging/check-artifacts.py --self-test

# Prints the docker build context each image needs, so `docker buildx` in CI
# copies only what the image installs (never a checkout, never the store).
docker-context:
	@printf 'docker: build with -f docker/Dockerfile  (slim: dist artifacts only)\n'
	@printf 'docker: build with -f docker/Dockerfile.render (slim + mesa lavapipe)\n'

clean:
	@rm -rf $(BUILD) $(DIST) $(ROOT)/.tmp $(ROOT)/.blood $(ROOT)/packages/*/native
	@printf 'clean: removed build, dist, .tmp, .blood and packages/*/native\n'

# --- MCP transport end-to-end tests (phase 6) -------------------------------
# A dedicated server binary runs the real stdio and SSE transports against a
# deterministic backend; the Python tests are ordinary JSON-RPC/HTTP clients.
E2E_MCP := $(BIN)/mcp-e2e

build-mcp-e2e: dirs ffi-thin-lib
	@$(BLOOD) build mc_mcp_e2e.main -o $(E2E_MCP)

mcp-e2e: build-mcp-e2e
	@$(PYTHON) -m unittest discover -s tests/mcp-e2e -t tests/mcp-e2e -p 'test_*.py'

# --- cross-process shared-memory round trip (phase 0 acceptance) ------------
# These gates add themselves to verify as a second prerequisite list, so the
# verify rule above keeps its own line untouched.
verify: shm-contract shm-roundtrip shm-asan session-timeout shm-create-race mcp-e2e

# The layout contract needs no shared memory: it compares the numbers Python
# mirrors with the ones this build was compiled with.
shm-contract: dirs ffi-thin-dylib
	@$(PYTHON) -m unittest discover -s tests/shm-poc -t tests/shm-poc -p 'test_contract.py'

# Blood writes, an independent Python process reads and answers, Blood checks
# the answer, 100,000 times, plus the header-tampering negative cases.
shm-roundtrip: dirs ffi-thin-dylib build
	@$(PYTHON) tests/shm-poc/roundtrip.py --mcbot $(MCBOT)

# The same C code under AddressSanitizer, including the tampering cases.
shm-asan: dirs
	@mkdir -p $(BUILD)/ffi-thin
	@$(CC) $(CFLAGS) $(MCBOT_CFLAGS) $(C11_FEATURE_FLAGS) -fsanitize=address -I$(ROOT)/ffi-thin/include \
		$(ROOT)/tests/shm-poc/asan_driver.c $(ROOT)/ffi-thin/src/mcbot_shm.c $(SHM_LIBS) -o $(BUILD)/ffi-thin/shm_asan
	@$(BUILD)/ffi-thin/shm_asan
	@printf 'shm-asan: clean under AddressSanitizer\n'

# A real listener that accepts and then says nothing: neither the 30 s
# heartbeat budget nor `--duration-s` may leave the process waiting on it.
session-timeout: dirs build
	@$(PYTHON) tests/session-timeout/silent_server.py --mcbot $(MCBOT)

# Concurrent create() over one abandoned segment: a barrier starts N creators
# on the same dead-owner name in the same instant, then the same race with the
# creators arriving milliseconds apart. Both rounds are decided while every
# creator is still alive, so the claim on the dead owner has to leave exactly
# one of them with a channel.
shm-create-race: dirs
	@mkdir -p $(BUILD)/ffi-thin
	@$(CC) $(CFLAGS) $(MCBOT_CFLAGS) $(C11_FEATURE_FLAGS) -I$(ROOT)/ffi-thin/include \
		$(ROOT)/tests/shm/create_race.c $(ROOT)/ffi-thin/src/mcbot_shm.c $(SHM_LIBS) -o $(BUILD)/ffi-thin/shm_create_race
	@$(BUILD)/ffi-thin/shm_create_race
	@$(BUILD)/ffi-thin/shm_create_race --rounds 20 --racers 6 --stagger-us 8000
	@printf 'shm-create-race: one creator per round across concurrent creates\n'

# --- Python SDK (mcbot-sdk, phase 3) -----------------------------------------
# SDK_PYTHON must be an interpreter with numpy, torch and gymnasium installed.
SDK_PYTHON ?= $(PYTHON)

.PHONY: sdk-check sdk-test sdk-bench

# Layout contract against mcbot_shm.h and libmcbot; needs no shared memory.
sdk-check: dirs ffi-thin-dylib
	@$(SDK_PYTHON) -m unittest discover -s tests/phase3-sdk -t tests/phase3-sdk -p 'test_header_contract.py'

# Zero-copy address proof, decoder/action tests and live/train end-to-end
# tests. Shared memory must be available (MCBOT_REQUIRE_SHM=1 turns an
# unavailable shm_open into a failure instead of a skip).
sdk-test: dirs ffi-thin-dylib
	@MCBOT_REQUIRE_SHM=1 $(SDK_PYTHON) -m unittest discover -s tests/phase3-sdk -t tests/phase3-sdk

# Rerunnable 20 Hz round-trip latency measurement; fails if p95 >= 1 ms.
sdk-bench: dirs ffi-thin-dylib
	@$(SDK_PYTHON) tests/phase3-sdk/bench_latency.py --ticks 200 --hz 20 --threshold-us 1000
