"""Apply POSIX limits in a separate interpreter; never use threaded preexec_fn."""
import math
import os
import resource
import sys

seconds, memory_mb = float(sys.argv[1]), int(sys.argv[2])
command = sys.argv[3:]
resource.setrlimit(resource.RLIMIT_CPU, (math.ceil(seconds) + 1, math.ceil(seconds) + 2))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024, 16 * 1024 * 1024))
if sys.platform.startswith('linux') and memory_mb:
    resource.setrlimit(resource.RLIMIT_AS, (memory_mb * 1024**2, memory_mb * 1024**2))
if command[0] == '--cpu-baseline':
    fd = int(command[1])
    command = command[2:]
    # The kernel's wait4 usage includes the CPU spent in this launcher.
    # Record that usage immediately before exec so it can be subtracted.
    usage = resource.getrusage(resource.RUSAGE_SELF)
    os.write(fd, str(usage.ru_utime + usage.ru_stime).encode('ascii'))
    os.close(fd)
os.execv(command[0], command)
