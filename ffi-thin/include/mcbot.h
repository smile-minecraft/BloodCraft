#ifndef MCBOT_H
#define MCBOT_H

/*
 * ffi-thin: the only place in BloodCraft that is not Blood.
 *
 * This header and its implementation expose plain OS symbols (version
 * reporting and POSIX shared memory). Nothing here may know about packets,
 * sessions, gameplay or any other BloodCraft business logic: the package is
 * deliberately boring so it can be audited in one sitting.
 *
 * ABI rules for every function below:
 *   - parameters and results are fixed-width integers only, so no struct
 *     layout, string encoding or allocator crosses the FFI boundary;
 *   - 0 means "no handle" and a negative result is a small dev-facing code,
 *     never an OS errno that the Blood side would have to know;
 *   - callers own lifetime: whoever creates a handle destroys it exactly once.
 */

#include <stdint.h>

/* Bumped whenever an existing symbol changes meaning or signature. */
#define MCBOT_ABI_VERSION 1

#define MCBOT_VERSION_MAJOR 0
#define MCBOT_VERSION_MINOR 1
#define MCBOT_VERSION_PATCH 0

/* The ABI version this binary was compiled with. */
uint32_t mcbot_abi_version(void);

/* Static NUL-terminated "mcbot <major>.<minor>.<patch>" string. */
const char *mcbot_version_string(void);

#endif /* MCBOT_H */
