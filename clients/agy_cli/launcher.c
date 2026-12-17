/* Minimal macOS launchd exec wrapper for com.boiser.hakimi-memory-agy.
 *
 * Allows macOS Login Items ("Allow in the Background") to display
 * "HakimiMemoryAGY" instead of generic "python3", while preserving PID,
 * launchd socket activation (launch_activate_socket("AGY")), and strict
 * `/usr/bin/python3 -I -B` isolation.
 */

#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

int main(int argc, char *argv[]) {
    if (argc != 2 || argv[1] == NULL || argv[1][0] != '/') {
        return 2;
    }

    const char *worker = argv[1];
    const char *suffix = "/worker.py";
    size_t len = strlen(worker);
    size_t slen = strlen(suffix);
    if (len <= slen || strcmp(worker + len - slen, suffix) != 0) {
        return 2;
    }

    struct stat st;
    if (lstat(worker, &st) != 0 || !S_ISREG(st.st_mode)) {
        return 2;
    }

    char *exec_argv[] = {
        "/usr/bin/python3",
        "-I",
        "-B",
        (char *)worker,
        NULL,
    };
    execv("/usr/bin/python3", exec_argv);
    return 127;
}
