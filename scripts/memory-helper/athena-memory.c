/* athena-memory: what takes this Mac's memory, one line every 5 seconds, for after a crash.
 *
 * It runs as root for one reason: only root may read the memory of system extensions, such as an endpoint security agent, and of other
 * accounts' processes.
 * It takes no arguments, reads no file, no environment and no input, starts no program, opens no connection, and signals and
 * changes nothing. It writes one file, LOG, readable by all and writable by root alone, and one older file beside it.
 *
 * A line: {"v":1,"at":<seconds>,"extension":{"name","pid","mb","cpu"},"swap_mb","compressed_mb","free_mb","free","procs","started",
 * "top":[["<program>",<count>,<mb>],...]}: `extension` is the system extension that holds the most, null when none runs, `cpu` and
 * `started` are null until there is a look to compare with, `free` is percent as memory_pressure says it,
 * whatever could not be read is null, `started` is processes started each second, `top` the programs with the most memory in all
 * their processes together, by name alone, never an argument.
 *
 * Built with -DATHENA_TEST (never by install.sh) it takes <file> <pid of a stand-in for the extension> <lines> <bytes to rotate at>.
 */
#include <fcntl.h>
#include <libproc.h>
#include <mach/mach.h>
#include <mach/mach_time.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <time.h>
#include <unistd.h>

#define EXTENSIONS "/Library/SystemExtensions/" /* where macOS keeps them, each in a folder only it can write */
#define EVERY 5
#define MAX_PIDS 20000
#define TOP 6
#define MB (1024.0 * 1024.0)

#ifdef ATHENA_TEST
static const char *LOG_FILE, *LOG_OLD;
static off_t ROTATE_AT;
static pid_t stand_in;
#else
static const char LOG_FILE[] = "/var/log/athena-memory.log", LOG_OLD[] = "/var/log/athena-memory.log.1";
static const off_t ROTATE_AT = 5 * 1024 * 1024; /* both files together: about a day and a half */
#endif

struct unique_info { /* sys/proc_info.h's proc_uniqidentifierinfo, which the SDK leaves out */
	uint8_t uuid[16];
	uint64_t unique, parent_unique;
	uint64_t reserved[3];
};
#define UNIQUE_FLAVOR 17

struct program {
	char name[2 * MAXCOMLEN + 1];
	int count;
	uint64_t bytes;
};

static pid_t pids[MAX_PIDS];
static struct program programs[MAX_PIDS];
static mach_timebase_info_data_t timebase;

static double seconds(void) { return (double)clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1e9; }

static int number(const char *name, uint64_t *value) {
	size_t size = sizeof *value;
	*value = 0;
	return !sysctlbyname(name, value, &size, NULL, 0);
}

/* A program's name in letters that need no escaping: whoever wrote the program chose it. */
static void plain(char *name) {
	for (; *name; name++)
		if (!strchr("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._+- ()", *name))
			*name = '_';
}

static int by_name(const void *a, const void *b) { return strcmp(((const struct program *)a)->name, ((const struct program *)b)->name); }

static int by_bytes(const void *a, const void *b) {
	uint64_t x = ((const struct program *)a)->bytes, y = ((const struct program *)b)->bytes;
	return x < y ? 1 : x > y ? -1 : 0;
}

/* The processes grouped by name, the largest first: how many groups. */
static int grouped(int count) {
	int groups = 0;
	qsort(programs, (size_t)count, sizeof *programs, by_name);
	for (int i = 0; i < count; i++) {
		if (groups && !strcmp(programs[groups - 1].name, programs[i].name)) {
			programs[groups - 1].count += programs[i].count;
			programs[groups - 1].bytes += programs[i].bytes;
		} else
			programs[groups++] = programs[i];
	}
	qsort(programs, (size_t)groups, sizeof *programs, by_bytes);
	return groups;
}

static int is_extension(pid_t pid) {
#ifdef ATHENA_TEST
	return pid == stand_in;
#else
	static char path[PROC_PIDPATHINFO_MAXSIZE];
	return proc_pidpath(pid, path, sizeof path) > 0 && !strncmp(path, EXTENSIONS, sizeof EXTENSIONS - 1);
#endif
}

/* One line, on the disk itself before this returns: the next thing that happens may be the crash. */
static void put(const char *line, size_t length) {
	struct stat now;
	if (!stat(LOG_FILE, &now) && now.st_size + (off_t)length > ROTATE_AT)
		rename(LOG_FILE, LOG_OLD);
	int fd = open(LOG_FILE, O_WRONLY | O_APPEND | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0644);
	if (fd < 0)
		return;
	if (write(fd, line, length) == (ssize_t)length && fcntl(fd, F_FULLFSYNC))
		fsync(fd);
	close(fd);
}

static void look(void) {
	static uint64_t last_newest, extension, extension_cpu; /* by the number the kernel gives each process once */
	static double last_at;
	double at = seconds();
	int count = proc_listallpids(pids, sizeof pids), kept = 0, pid = 0;
	uint64_t newest = 0, largest = 0, unique = 0, cpu = 0;
	char extension_part[256] = "null", cpu_part[32] = "null", free_part[32] = "null", free_mb[32] = "null", swap_mb[32] = "null", compressed_mb[32] = "null", name[2 * MAXCOMLEN + 1] = "", started[32] = "null";

	for (int i = 0; i < count && i < MAX_PIDS; i++) {
		struct unique_info who;
		struct rusage_info_v4 use;
		if (pids[i] <= 0 || proc_pidinfo(pids[i], UNIQUE_FLAVOR, 0, &who, sizeof who) != sizeof who)
			continue;
		if (who.unique > newest)
			newest = who.unique;
		if (proc_pid_rusage(pids[i], RUSAGE_INFO_V4, (rusage_info_t *)&use))
			continue;
		struct program *p = &programs[kept++];
		memset(p, 0, sizeof *p);
		if (proc_name(pids[i], p->name, sizeof p->name) <= 0)
			strlcpy(p->name, "unnamed", sizeof p->name);
		plain(p->name);
		p->count = 1;
		p->bytes = use.ri_phys_footprint;
		if (use.ri_phys_footprint >= largest && is_extension(pids[i])) {
			pid = pids[i], unique = who.unique, largest = use.ri_phys_footprint;
			cpu = (use.ri_user_time + use.ri_system_time) * timebase.numer / timebase.denom;
			strlcpy(name, p->name, sizeof name);
		}
	}
	if (pid) {
		if (unique == extension && at > last_at && cpu >= extension_cpu)
			snprintf(cpu_part, sizeof cpu_part, "%.2f", (double)(cpu - extension_cpu) / 1e9 / (at - last_at));
		snprintf(extension_part, sizeof extension_part, "{\"name\":\"%s\",\"pid\":%d,\"mb\":%.0f,\"cpu\":%s}", name, pid, (double)largest / MB, cpu_part);
	}
	extension = unique, extension_cpu = cpu;
	if (last_newest && newest >= last_newest && at > last_at)
		snprintf(started, sizeof started, "%.1f", (double)(newest - last_newest) / (at - last_at));
	last_newest = newest, last_at = at;

	struct xsw_usage swap = {0};
	size_t size = sizeof swap;
	if (!sysctlbyname("vm.swapusage", &swap, &size, NULL, 0))
		snprintf(swap_mb, sizeof swap_mb, "%.0f", (double)swap.xsu_used / MB);
	vm_statistics64_data_t vm = {0};
	mach_msg_type_number_t words = HOST_VM_INFO64_COUNT;
	mach_port_t host = mach_host_self();
	if (host_statistics64(host, HOST_VM_INFO64, (host_info64_t)&vm, &words) == KERN_SUCCESS)
		snprintf(compressed_mb, sizeof compressed_mb, "%.0f", (double)vm.compressor_page_count * (double)vm_kernel_page_size / MB);
	mach_port_deallocate(mach_task_self(), host);
	uint64_t level, total;
	if (number("kern.memorystatus_level", &level)) {
		snprintf(free_part, sizeof free_part, "%llu", level);
		if (number("hw.memsize", &total))
			snprintf(free_mb, sizeof free_mb, "%.0f", (double)total * (double)level / 100 / MB);
	}

	static char line[2048];
	int length = snprintf(line, sizeof line,
		"{\"v\":1,\"at\":%ld,\"extension\":%s,\"swap_mb\":%s,\"compressed_mb\":%s,\"free_mb\":%s,\"free\":%s,\"procs\":%d,\"started\":%s,\"top\":[",
		(long)time(NULL), extension_part, swap_mb, compressed_mb,
		free_mb, free_part, count, started);
	int groups = grouped(kept);
	for (int i = 0; i < groups && i < TOP; i++)
		length += snprintf(line + length, sizeof line - (size_t)length, "%s[\"%s\",%d,%.0f]", i ? "," : "", programs[i].name, programs[i].count,
			(double)programs[i].bytes / MB);
	length += snprintf(line + length, sizeof line - (size_t)length, "]}\n");
	put(line, (size_t)length);
}

int main(int argc, char **argv) {
	umask(022);
	mach_timebase_info(&timebase);
#ifdef ATHENA_TEST
	if (argc != 5 || !geteuid())
		return 2;
	static char old[1024];
	snprintf(old, sizeof old, "%s.1", argv[1]);
	LOG_FILE = argv[1], LOG_OLD = old, stand_in = atoi(argv[2]), ROTATE_AT = atoll(argv[4]);
	for (int left = atoi(argv[3]); left > 0; left--) {
		look();
		usleep(200000);
	}
#else
	(void)argv;
	if (argc != 1 || geteuid()) {
		fputs("athena-memory: launchd runs this as root, with no arguments (scripts/memory-helper/install.sh)\n", stderr);
		return 1;
	}
	for (;;) {
		look();
		sleep(EVERY);
	}
#endif
	return 0;
}
