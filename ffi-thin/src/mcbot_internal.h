#ifndef MCBOT_INTERNAL_H
#define MCBOT_INTERNAL_H

/*
 * What the files of ffi-thin share with each other. Not part of the ABI: no
 * Blood package may bind anything declared here.
 */

/*
 * The address of one function inside the libcrypto that mcbot_crypto bound, or
 * NULL when it bound none. It identifies the loaded image: another library uses
 * the same libcrypto exactly when it resolves OpenSSL_version_num to this.
 */
const void *mcbot_crypto_anchor(void);

#endif /* MCBOT_INTERNAL_H */
