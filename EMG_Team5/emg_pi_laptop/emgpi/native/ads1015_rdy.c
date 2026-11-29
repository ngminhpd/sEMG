#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/gpio.h>
#include <linux/i2c-dev.h>
#include <linux/i2c.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

#ifndef GPIO_V2_GET_LINE_IOCTL
#error "GPIO v2 headers required (linux-libc-dev with Linux 5.10 or newer)"
#endif

/* Native Raspberry Pi Linux is little endian. Keep this in sync with
 * _NATIVE_RECORD in native_ads1015.py. Each burst fits in Linux PIPE_BUF. */
struct sample_record {
    uint64_t ready_ns, start_ns, finish_ns;
    uint32_t gpio_sequence, rejected, io_errors, recovered, early_edges;
    uint16_t word;
    uint8_t padding[2];
};

_Static_assert(sizeof(struct sample_record) == 48, "Unexpected sample record layout");

enum { SEND_BURST = 32, QUEUE_SIZE = 4096, NO_STARTUP_EDGE = 1 };
static volatile sig_atomic_t stop;
static struct {
    struct sample_record rows[QUEUE_SIZE];
    size_t first, size;
} out;

static void terminate(int sig)
{
    (void)sig;
    stop = 1;
}

static uint64_t now_ns(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000ULL + (uint64_t)t.tv_nsec;
}

static int send_records(int flush)
{
    while (out.size && (flush || out.size >= SEND_BURST)) {
        size_t count = out.size < SEND_BURST ? out.size : SEND_BURST;
        if (count > QUEUE_SIZE - out.first)
            count = QUEUE_SIZE - out.first;
        size_t bytes = count * sizeof(struct sample_record);
        ssize_t n = write(STDOUT_FILENO, out.rows + out.first, bytes);
        if (n < 0 && (errno == EAGAIN || errno == EINTR))
            return 0;
        if (n != (ssize_t)bytes) {
            fprintf(stderr, "Native sampler: pipe write failed (errno=%d)\n", errno);
            return -1;
        }
        out.first = (out.first + count) % QUEUE_SIZE;
        out.size -= count;
        if (!flush)
            break;  /* Bound work between consecutive GPIO edges. */
    }
    return 0;
}

static int queue_record(struct sample_record row)
{
    if (out.size == QUEUE_SIZE) {
        fprintf(stderr, "Native sampler: raw buffer full; Pi writer could not keep up\n");
        return -1;
    }
    out.rows[(out.first + out.size) % QUEUE_SIZE] = row;
    ++out.size;
    return 0;
}

static int write_register(int fd, uint8_t reg, uint16_t value)
{
    uint8_t data[3] = {reg, value >> 8, value & 255};
    return write(fd, data, sizeof(data)) == (ssize_t)sizeof(data) ? 0 : -1;
}

static int read_register(int fd, uint16_t address, uint8_t reg, uint16_t *value)
{
    uint8_t data[2];
    struct i2c_msg msgs[] = {
        {.addr = address, .len = 1, .buf = &reg},
        {.addr = address, .flags = I2C_M_RD, .len = 2, .buf = data},
    };
    struct i2c_rdwr_ioctl_data transfer = {.msgs = msgs, .nmsgs = 2};
    if (ioctl(fd, I2C_RDWR, &transfer) != 2)
        return -1;
    *value = (uint16_t)(data[0] << 8) | data[1];
    return 0;
}

static int wait_idle(int fd, uint16_t address)
{
    uint64_t deadline = now_ns() + 100000000ULL;
    struct timespec pause = {.tv_nsec = 200000};
    do {
        uint16_t word;
        if (read_register(fd, address, 1, &word) < 0)
            return -1;
        if (word & 0x8000)
            return 0;
        nanosleep(&pause, NULL);
    } while (!stop && now_ns() < deadline);
    errno = ETIMEDOUT;
    return -1;
}

static int request_ready(int chip, unsigned line)
{
    struct gpio_v2_line_request req = {
        .offsets = {line},
        .consumer = "emg-ads1015-rdy",
        .config = {.flags = GPIO_V2_LINE_FLAG_INPUT | GPIO_V2_LINE_FLAG_EDGE_FALLING},
        .num_lines = 1,
        .event_buffer_size = 512,
    };
    return ioctl(chip, GPIO_V2_GET_LINE_IOCTL, &req) < 0 ? -1 : req.fd;
}

static int select_conversion(int bus)
{
    uint8_t pointer = 0;
    return write(bus, &pointer, 1) == 1 ? 0 : -1;
}

static int wait_until_ns(uint64_t target)
{
    /* Sleep most of the guard, then use a short tail to reduce wake jitter. */
    uint64_t wake = target - 70000;
    struct timespec alarm = {.tv_sec = wake / 1000000000ULL, .tv_nsec = wake % 1000000000ULL};
    if (!stop && now_ns() < wake) {
        int result;
        do {
            result = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &alarm, NULL);
        } while (result == EINTR && !stop);
        if (result && result != EINTR) {
            errno = result;
            perror("Native sampler: paced sample clock");
            return -1;
        }
    }
    while (!stop && now_ns() < target)
        ;
    return 0;
}

static int acquire_paced(int bus, uint16_t address, uint16_t config,
                         unsigned rate, uint64_t configured_ns)
{
    /* Wait from the end of each transaction. Catch-up reads could repeat
     * the same conversion because this mode has no RDY signal. */
    uint64_t guard = 1200000000ULL / rate;
    uint64_t target = configured_ns + 2*guard;
    uint64_t config_check = configured_ns + 1000000000ULL;
    uint32_t errors = 0, failed = 0, recovered = 0;
    while (!stop) {
        if (send_records(0) < 0)
            return -1;
        if (now_ns() >= config_check) {
            uint16_t actual;
            if (read_register(bus, address, 1, &actual) < 0 || select_conversion(bus) < 0) {
                perror("Native sampler: paced ADC config readback");
                return -1;
            }
            if ((actual & 0x7fff) != config) {
                fprintf(stderr, "Native sampler: ADC continuous config changed; check other ADC processes\n");
                return -1;
            }
            config_check = now_ns() + 1000000000ULL;
        }
        if (wait_until_ns(target) < 0)
            return -1;
        if (stop)
            break;

        uint8_t data[2];
        uint64_t start = now_ns();
        ssize_t bytes = read(bus, data, sizeof(data));
        uint64_t finish = now_ns();
        int failure = errno;
        target = finish + guard;
        if (bytes != (ssize_t)sizeof(data)) {
            if (stop)
                break;
            ++errors;
            if (++failed >= 8) {
                fprintf(stderr, "Native sampler: 8 consecutive paced ADC read failures (errno=%d)\n", failure);
                return -1;
            }
            target = finish + 10000000ULL;
            continue;
        }
        recovered += failed;
        failed = 0;
        uint16_t word = (uint16_t)(data[0] << 8) | data[1];
        if (word & 15) {
            fprintf(stderr, "Native sampler: ADS1015 has nonzero reserved bits (0x%04x); verify IC and I2C ownership\n", word);
            return -1;
        }
        if (queue_record((struct sample_record){
                .ready_ns = start + (finish-start)/2, .start_ns = start, .finish_ns = finish,
                .io_errors = errors, .recovered = recovered, .word = word}) < 0)
            return -1;
    }
    return 0;
}

static int acquire(int bus, int gpio, unsigned rate, uint64_t configured_ns)
{
    uint64_t period_ns = 1000000000ULL / rate;
    /* TI specifies up to +10% rate. Finish inside a slightly shorter
     * interval than the fastest specified conversion, or reject the read. */
    uint64_t read_limit_ns = period_ns * 9 / 10;
    uint64_t last_accepted_ns = 0, last_attempt_edge_ns = 0, last_read_finish_ns = 0;
    uint64_t timeout_from = configured_ns;
    uint32_t rejected = 0, errors = 0, recovered = 0, failed = 0, edges_seen = 0, early_edges = 0;
    struct pollfd poll_gpio = {.fd = gpio, .events = POLLIN};

    while (!stop) {
        if (send_records(0) < 0)
            return -1;
        int available = poll(&poll_gpio, 1, 10);
        if (available < 0 && errno == EINTR)
            continue;
        if (available < 0 || (poll_gpio.revents & (POLLERR | POLLHUP | POLLNVAL))) {
            fprintf(stderr, "Native sampler: RDY poll failed (errno=%d)\n", errno);
            return -1;
        }
        if (now_ns() - timeout_from > 500000000ULL) {
            if (!last_accepted_ns && !edges_seen)
                return NO_STARTUP_EDGE;
            fprintf(stderr, "Native sampler: no valid RDY sample for 500 ms (GPIO edges=%" PRIu32
                            ", late=%" PRIu32 ", I2C errors=%" PRIu32 ").\n",
                    edges_seen, rejected, errors);
            return -1;
        }
        if (!available) {
            if (send_records(1) < 0)
                return -1;
            continue;
        }

        struct gpio_v2_line_event events[32];
        ssize_t n = read(gpio, events, sizeof(events));
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0 || (size_t)n % sizeof(*events) != 0) {
            fprintf(stderr, "Native sampler: invalid GPIO event read (errno=%d)\n", errno);
            return -1;
        }
        struct gpio_v2_line_event event = {0};
        uint64_t start = now_ns();
        size_t count = (size_t)n / sizeof(*events);
        for (size_t i = 0; i < count; ++i) {
            uint64_t stamp = events[i].timestamp_ns;
            if (stamp < configured_ns)
                continue;
            ++edges_seen;
            if (stamp > start) {
                ++rejected;
                continue;
            }
            /* Edges while the previous I2C transfer was in progress
             * cannot be associated with a fresh readable conversion.
             * Ignore faster edges before selecting the newest candidate. */
            if (stamp <= last_read_finish_ns ||
                (last_attempt_edge_ns && stamp < last_attempt_edge_ns + read_limit_ns)) {
                ++early_edges;
                continue;
            }
            if (event.timestamp_ns)
                ++rejected;
            event = events[i];
        }
        if (!event.timestamp_ns)
            continue;
        if (start - event.timestamp_ns >= read_limit_ns) {
            ++rejected;
            continue;
        }
        last_attempt_edge_ns = event.timestamp_ns;
        uint8_t data[2];
        ssize_t bytes = read(bus, data, sizeof(data));
        uint64_t finish = now_ns();
        last_read_finish_ns = finish;
        if (bytes != (ssize_t)sizeof(data)) {
            if (stop)
                break;
            int failure = errno;
            ++errors;
            if (++failed >= 8) {
                fprintf(stderr, "Native sampler: 8 consecutive ADC read failures (errno=%d)\n", failure);
                return -1;
            }
            continue;
        }
        recovered += failed;
        failed = 0;
        if (finish - event.timestamp_ns >= read_limit_ns) {
            ++rejected;
            continue;
        }
        uint16_t word = (uint16_t)(data[0] << 8) | data[1];
        if (word & 15) {
            fprintf(stderr, "Native sampler: ADS1015 has nonzero reserved bits (0x%04x); verify the IC and that no other process is accessing it\n", word);
            return -1;
        }
        if (queue_record((struct sample_record){
                .ready_ns = event.timestamp_ns, .start_ns = start, .finish_ns = finish,
                .gpio_sequence = event.line_seqno, .rejected = rejected,
                .io_errors = errors, .recovered = recovered, .early_edges = early_edges, .word = word,
            }) < 0)
            return -1;
        last_accepted_ns = event.timestamp_ns;
        timeout_from = finish;
    }
    return 0;
}

int main(int argc, char **argv)
{
    if (argc != 7) {
        fprintf(stderr, "usage: ads1015_rdy I2C_DEVICE ADDRESS GPIO_CHIP LINE_OR_NONE RATE CONFIG\n");
        return 2;
    }
    unsigned address = strtoul(argv[2], NULL, 0);
    int paced = strcmp(argv[4], "none") == 0;
    unsigned line = paced ? 0 : strtoul(argv[4], NULL, 0);
    unsigned rate = strtoul(argv[5], NULL, 0);
    unsigned config = strtoul(argv[6], NULL, 0);
    if (address < 0x48 || address > 0x4b || line > 53 || rate < 128 || rate > 3300 ||
        config > 0x7fff || (config & 0x0103) != (paced ? 3U : 0U)) {
        fprintf(stderr, "Native sampler: invalid address, line, rate or register configuration\n");
        return 2;
    }
    struct sigaction cancel = {.sa_handler = terminate};
    sigemptyset(&cancel.sa_mask);
    sigaction(SIGTERM, &cancel, NULL);
    sigaction(SIGINT, &cancel, NULL);
    signal(SIGPIPE, SIG_IGN);
    int flags = fcntl(STDOUT_FILENO, F_GETFL);
    if (flags < 0 || fcntl(STDOUT_FILENO, F_SETFL, flags | O_NONBLOCK) < 0) {
        perror("Native sampler: cannot open nonblocking output");
        return 2;
    }
    int status = 2;
    int bus = open(argv[1], O_RDWR | O_CLOEXEC);
    int chip = -1, gpio = -1, restore = 0;
    if (bus < 0 || ioctl(bus, I2C_SLAVE, address) < 0) {
        perror("Native sampler: cannot open I2C target");
        goto done;
    }
    if (!paced) {
        chip = open(argv[3], O_RDONLY | O_CLOEXEC);
        if (chip < 0 || (gpio = request_ready(chip, line)) < 0) {
            perror("Native sampler: GPIO v2 RDY request; check chip, line, permissions and kernel");
            goto done;
        }
    }
    int result = NO_STARTUP_EDGE;
    for (unsigned attempt = 0; attempt < 3 && !stop; ++attempt) {
        if (write_register(bus, 1, config | 0x0103) < 0 || wait_idle(bus, address) < 0) {
            perror("Native sampler: ADC idle configuration");
            goto done;
        }
        if (!paced && (write_register(bus, 2, 0) < 0 || write_register(bus, 3, 0x8000) < 0)) {
            perror("Native sampler: ADC RDY configuration");
            goto done;
        }
        restore = 1;
        uint16_t actual;
        if (write_register(bus, 1, config) < 0 || read_register(bus, address, 1, &actual) < 0) {
            perror("Native sampler: start continuous conversion");
            goto done;
        }
        if ((actual & 0x7fff) != config) {
            fprintf(stderr, "Native sampler: ADC register readback 0x%04x, expected 0x%04x\n", actual, config);
            goto done;
        }
        if (select_conversion(bus) < 0) {
            perror("Native sampler: select conversion register");
            goto done;
        }
        uint64_t configured_ns = now_ns();
        result = paced ? acquire_paced(bus, address, config, rate, configured_ns)
                       : acquire(bus, gpio, rate, configured_ns);
        if (result != NO_STARTUP_EDGE)
            break;
    }
    if (result == NO_STARTUP_EDGE && !stop)
        fprintf(stderr, "Native sampler: no GPIO ALRT/RDY edge after 3 start attempts. Check isolated ALRT and the GPIO line.\n");
    status = result == 0 || stop ? 0 : 2;
    if (send_records(1) < 0)
        status = 2;
done:
    if (restore)
        write_register(bus, 1, config | 0x0103);
    if (gpio >= 0)
        close(gpio);
    if (chip >= 0)
        close(chip);
    if (bus >= 0)
        close(bus);
    return status;
}
