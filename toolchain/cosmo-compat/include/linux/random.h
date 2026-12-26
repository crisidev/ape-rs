#ifndef COSMO_COMPAT_LINUX_RANDOM_H_
#define COSMO_COMPAT_LINUX_RANDOM_H_

#include <sys/ioctl.h>

#define RNDGETENTCNT _IOR('R', 0x00, int)

#endif
