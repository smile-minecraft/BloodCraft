#include "mcbot.h"

#define MCBOT_STRINGIFY_(x) #x
#define MCBOT_STRINGIFY(x) MCBOT_STRINGIFY_(x)

uint32_t mcbot_abi_version(void) {
    return (uint32_t)MCBOT_ABI_VERSION;
}

const char *mcbot_version_string(void) {
    return "mcbot " MCBOT_STRINGIFY(MCBOT_VERSION_MAJOR) "." MCBOT_STRINGIFY(
               MCBOT_VERSION_MINOR) "." MCBOT_STRINGIFY(MCBOT_VERSION_PATCH);
}
