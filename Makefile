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

UNAME_S := $(shell uname -s)
MACOSX_DEPLOYMENT_TARGET ?= 15.0
CFLAGS ?= -std=c11 -O2 -g
ifeq ($(UNAME_S),Darwin)
MCBOT_CFLAGS ?= -Wall -Wextra -Werror -fPIC -mmacosx-version-min=$(MACOSX_DEPLOYMENT_TARGET)
else
MCBOT_CFLAGS ?= -Wall -Wextra -Werror -fPIC
endif
# glibc before 2.34 keeps shm_open/shm_unlink in librt, so every link this
# Makefile drives needs -lrt on Linux (see docs/blood-notes.md).
ifeq ($(UNAME_S),Linux)
SHM_LIBS ?= -lrt
else
SHM_LIBS ?=
endif
export CFLAGS MCBOT_CFLAGS MACOSX_DEPLOYMENT_TARGET SHM_LIBS

.PHONY: all verify dirs toolchain ffi-thin-lib ffi-thin-dylib codegen codegen-check unittest \
        c-warnings dep-matrix blood-check blood-warnings blood-test build smoke \
        incremental shm-contract shm-roundtrip shm-asan build-mcp-e2e mcp-e2e clean

all: verify

verify: dirs toolchain codegen codegen-check unittest c-warnings dep-matrix \
        ffi-thin-lib blood-check blood-warnings blood-test build smoke incremental
	@printf '\nverify: every Phase 0 gate passed\n'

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

ffi-thin-lib: $(FFI_THIN_LIB)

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

$(FFI_THIN_SO): $(FFI_THIN_OBJ)
	@$(CC) $(FFI_THIN_SO_FLAGS) -o $@ $(FFI_THIN_OBJ) $(SHM_LIBS)
	@printf 'ffi-thin: $@ (the ctypes peer loads this)\n'

$(FFI_THIN_LIB): $(FFI_THIN_OBJ)
	@rm -f $@
	@ar rcs $@ $(FFI_THIN_OBJ)
	@for pkg in $(FFI_LINK_PACKAGES); do \
		mkdir -p $(ROOT)/$$pkg/native && cp $@ $(ROOT)/$$pkg/native/libmcbot.a; \
	done
	@printf 'ffi-thin: %s -> %s/native/libmcbot.a\n' "$(FFI_THIN_LIB)" "$(FFI_LINK_PACKAGES)"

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

clean:
	@rm -rf $(BUILD) $(ROOT)/.tmp $(ROOT)/.blood $(ROOT)/packages/*/native
	@printf 'clean: removed build, .tmp, .blood and packages/*/native\n'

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
verify: shm-contract shm-roundtrip shm-asan mcp-e2e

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
	@$(CC) $(CFLAGS) $(MCBOT_CFLAGS) -fsanitize=address -I$(ROOT)/ffi-thin/include \
		$(ROOT)/tests/shm-poc/asan_driver.c $(ROOT)/ffi-thin/src/mcbot_shm.c $(SHM_LIBS) -o $(BUILD)/ffi-thin/shm_asan
	@$(BUILD)/ffi-thin/shm_asan
	@printf 'shm-asan: clean under AddressSanitizer\n'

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
