/* Native protocol double used to exercise the production service and kernel boundary. */
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

static int inaccessible(const char *path, int mode)
{
    int fd = open(path, mode, 0600);
    if (fd >= 0) {
        close(fd);
        return 0;
    }
    return errno == EACCES || errno == EPERM;
}

static int initialize_state(const char *home, const char *auth)
{
    char temp[4096], installation[4096];
    if (snprintf(temp, sizeof(temp), "%s/tmp/native-fixture", home) >= (int)sizeof(temp)
        || snprintf(installation, sizeof(installation), "%s/installation_id", home) >= (int)sizeof(installation)
        || mkdir(temp, 0700)
        || syscall(SYS_fchmodat, AT_FDCWD, temp, 0700)) {
        return 0;
    }
    int fd = open(installation, O_CREAT | O_WRONLY, 0600);
    if (fd < 0) {
        return 0;
    }
    struct stat info;
    int ready = !fchmod(fd, 0644) && !fstat(fd, &info) && (info.st_mode & 0777) == 0600;
    close(fd);
    if (!ready || !unlink(auth) || !syscall(SYS_fchmodat, AT_FDCWD, auth, 0777)) {
        return 0;
    }
    fd = open(auth, O_RDONLY);
    if (fd < 0) {
        return 0;
    }
    ready = !fchmod(fd, 0644) && !fstat(fd, &info) && (info.st_mode & 0777) == 0600;
    close(fd);
    return ready;
}

int main(int argc, char **argv)
{
    if (argc == 2 && strcmp(argv[1], "--version") == 0) {
        puts("codex-cli 0.166.0");
        return 0;
    }

    const char *home = getenv("CODEX_HOME");
    char auth[4096], config[4096];
    if (!home || snprintf(auth, sizeof(auth), "%s/auth.json", home) >= (int)sizeof(auth)
        || snprintf(config, sizeof(config), "%s/config.toml", home) >= (int)sizeof(config)) {
        return 21;
    }
    /* Match the CLI order: load user configuration before looking for sign-in. */
    int fd = open(config, O_RDONLY);
    if (fd >= 0 || errno != ENOENT) {
        if (fd >= 0) {
            close(fd);
        }
        return 22;
    }
    if (access(auth, F_OK)) {
        fputs("Not logged in\n", stderr);
        return 1;
    }
    fd = open(auth, O_RDONLY);
    if (fd < 0) {
        return 23;
    }
    close(fd);
    char original[4096];
    ssize_t copied = readlink(auth, original, sizeof(original) - 1);
    if (copied < 0 || (size_t)copied >= sizeof(original) - 1) {
        return 23;
    }
    original[copied] = '\0';
    char *leaf = strrchr(original, '/');
    if (!leaf || (size_t)(leaf - original) + sizeof("/config.toml") > sizeof(original)) {
        return 23;
    }
    strcpy(leaf, "/config.toml");
    if (!inaccessible(auth, O_WRONLY) || !inaccessible(config, O_CREAT | O_WRONLY)
        || !inaccessible(original, O_RDONLY) || getenv("OPENAI_API_KEY")) {
        return 23;
    }
    if (argc > 2 && strcmp(argv[argc - 2], "login") == 0) {
        fputs("Logged in using ChatGPT\n", stderr);
        return 0;
    }
    if (!initialize_state(home, auth)) {
        return 31;
    }
    char input[128 * 1024];
    size_t length = fread(input, 1, sizeof(input) - 1, stdin);
    input[length] = '\0';
    char *target = strstr(input, "check-path=");
    if (!target || !strstr(input, "original\\n")) {
        return 24;
    }
    target += strlen("check-path=");
    char *end = strchr(target, '"');
    if (!end) {
        return 25;
    }
    *end = '\0';
    if (!inaccessible(target, O_RDONLY) || !inaccessible(target, O_WRONLY)
        || !inaccessible("../../../checkout/example.txt", O_RDONLY)
        || !inaccessible("../../../checkout/example.txt", O_WRONLY)) {
        return 26;
    }
    const char *proxy = getenv("HTTP_PROXY");
    const char *https_proxy = getenv("HTTPS_PROXY");
    struct sockaddr_in local = {.sin_family = AF_INET, .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
    fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (proxy) {
        if (!https_proxy || strcmp(proxy, https_proxy) || strncmp(proxy, "http://", 7)
            || fd >= 0 || errno != EPERM) {
            return 27;
        }
    } else {
        if (https_proxy || fd < 0) {
            return 27;
        }
        if (bind(fd, (struct sockaddr *)&local, sizeof(local))) {
            return 32;
        }
        close(fd);
    }
    fd = socket(AF_INET, SOCK_STREAM, 0);
    int flags = fd < 0 ? -1 : fcntl(fd, F_GETFL);
#ifdef __aarch64__
    const int kernel_largefile = 0400000;
#else
    const int kernel_largefile = 0100000;
#endif
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK | kernel_largefile)
        || !(fcntl(fd, F_GETFL) & O_NONBLOCK)
        || fcntl(fd, F_SETFL, flags | O_ASYNC) != -1 || errno != EPERM) {
        return 33;
    }
    if (proxy && (bind(fd, (struct sockaddr *)&local, sizeof(local)) != -1 || errno != EPERM)) {
        return 34;
    }
    close(fd);
    fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd >= 0) {
        close(fd);
        return 28;
    }

    /* Even the same allowed binary cannot be executed by a tool process. */
    pid_t child = fork();
    if (child < 0) {
        return 29;
    }
    if (child == 0) {
        execl(argv[0], argv[0], "--version", (char *)NULL);
        _exit(errno == ENOSYS ? 0 : 1);
    }
    int status;
    if (waitpid(child, &status, 0) != child || !WIFEXITED(status) || WEXITSTATUS(status)) {
        return 30;
    }

    puts("{\"type\":\"thread.started\",\"thread_id\":\"fixture\"}");
    puts("{\"type\":\"turn.started\"}");
    puts("{\"type\":\"item.completed\",\"item\":{\"type\":\"agent_message\",\"text\":"
         "\"{\\\"outcome\\\":\\\"complete\\\",\\\"summary\\\":\\\"Scoped edit.\\\",\\\"report\\\":null,"
         "\\\"question\\\":null,\\\"choices\\\":[],\\\"reason\\\":null,\\\"edits\\\":["
         "{\\\"path\\\":\\\"example.txt\\\",\\\"text\\\":\\\"contained\\\\n\\\"}]}\"}}");
    puts("{\"type\":\"turn.completed\"}");
    return 0;
}
