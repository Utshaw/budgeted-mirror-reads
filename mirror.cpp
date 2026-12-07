#include "policies/policy.h"

#include <liburing.h>
#include <fcntl.h>
#include <linux/fs.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <csignal>
#include <cstring>
#include <fstream>
#include <iostream>
#include <limits>
#include <list>
#include <memory>
#include <random>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

constexpr unsigned block_size = 4096;
constexpr int64_t no_deadline = -1;
using Clock = std::chrono::steady_clock;
volatile std::sig_atomic_t stop_requested = 0;
void stop(int) { stop_requested = 1; }

template <typename T>
T parse_int(const char* value, T min, T max, const char* label) {
    T result = 0;
    const char* end = value + std::strlen(value);
    auto [last, error] = std::from_chars(value, end, result);
    if (error != std::errc{} || last != end || result < min || result > max)
        throw std::runtime_error(std::string("Invalid ") + label + ": " + value);
    return result;
}

double parse_double(const char* value, double min, double max, const char* label) {
    char* end = nullptr;
    errno = 0;
    const double result = std::strtod(value, &end);
    if (errno != 0 || end == value || *end != '\0' || !std::isfinite(result) ||
        result < min || result > max)
        throw std::runtime_error(std::string("Invalid ") + label + ": " + value);
    return result;
}

void check(int result, const char* operation) {
    if (result < 0)
        throw std::runtime_error(std::string(operation) + ": " + std::strerror(-result));
}

void fill_block_pattern(uint64_t block, std::array<unsigned char, block_size>& buffer) {
    std::array<unsigned char, 8> expected{};
    for (unsigned i = 0; i < expected.size(); ++i)
        expected[i] = static_cast<unsigned char>(block >> (8 * i));
    for (unsigned i = 0; i < block_size; i += expected.size())
        std::memcpy(buffer.data() + i, expected.data(), expected.size());
}

enum class ArrivalMode { periodic, poisson, burst };

struct File {
    int fd = -1;
    struct stat info{};
    uint64_t size_bytes = 0;
    bool is_block_device = false;

    File(const char* path, bool writable) {
        const int flags = (writable ? O_RDWR : O_RDONLY) | O_DIRECT | O_CLOEXEC;
        fd = open(path, flags);
        if (fd < 0) check(-errno, path);
        if (fstat(fd, &info) < 0) {
            int error = errno;
            close(fd);
            check(-error, "fstat");
        }
        if (S_ISREG(info.st_mode)) {
            size_bytes = static_cast<uint64_t>(info.st_size);
        } else if (S_ISBLK(info.st_mode)) {
            is_block_device = true;
            uint64_t bytes = 0;
            if (ioctl(fd, BLKGETSIZE64, &bytes) < 0) {
                int error = errno;
                close(fd);
                check(-error, "BLKGETSIZE64");
            }
            size_bytes = bytes;
        } else {
            close(fd);
            throw std::runtime_error(std::string("Unsupported file type: ") + path);
        }
    }
    ~File() {
        if (fd >= 0) close(fd);
    }
    File(const File&) = delete;
    File& operator=(const File&) = delete;
};

struct TraceEvent {
    int64_t start_ns;
    bool is_write;
    uint64_t block;
};

struct Replica;
struct CancelOp;

struct CqeTag {
    bool is_cancel = false;
    Replica* replica = nullptr;
    CancelOp* cancel = nullptr;
};

struct Request {
    unsigned id;
    uint64_t block;
    int64_t start;
    int64_t admitted;
    int64_t logical_end = -1;
    int64_t drained = -1;
    unsigned original;
    unsigned effective_delay_us = 0;
    unsigned pending = 0;
    unsigned issued = 0;
    int winner = -1;
    bool permit = false;
    bool permit_active = false;
    bool is_write = false;
    bool write_failed = false;
    bool hedge_evaluated = false;
};

struct Replica {
    CqeTag cqe_tag{false, this, nullptr};
    Request* request;
    unsigned disk;
    unsigned attempt;
    int64_t start;
    unsigned permits_at_submit;
    bool cancel_requested = false;
    bool is_write = false;
    alignas(block_size) std::array<unsigned char, block_size> data;
};

struct CancelOp {
    CqeTag cqe_tag{true, nullptr, this};
};

struct Completion {
    unsigned request_id, disk, attempt;
    int64_t done, start;
    int result;
    bool valid, winner, canceled;
    unsigned permits_at_submit, permits_after_completion;
};

struct WorkloadConfig {
    ArrivalMode arrival = ArrivalMode::periodic;
    unsigned rate = 0;
    unsigned burst_rate = 0;
    unsigned burst_ms = 500;
    unsigned burst_period_ms = 2000;
    unsigned write_pct = 0;
    unsigned warmup_reads = 0;
    bool force_async = false;
    bool verify_payload = true;
    bool allow_raw_write = false;
    std::string trace_path;
};

std::vector<TraceEvent> load_trace(const std::string& path, uint64_t blocks) {
    std::ifstream in(path);
    if (!in) throw std::runtime_error("Cannot open trace file: " + path);
    std::vector<TraceEvent> events;
    std::string line;
    int64_t last_ns = 0;
    while (std::getline(in, line)) {
        if (line.empty() || line[0] == '#') continue;
        if (line.rfind("start_ns", 0) == 0) continue;
        std::stringstream ss(line);
        std::string a, b, c;
        if (!std::getline(ss, a, ',') || !std::getline(ss, b, ',') || !std::getline(ss, c, ','))
            throw std::runtime_error("Malformed trace CSV row: " + line);
        const int64_t t_ns = std::stoll(a);
        const int wr = std::stoi(b);
        const uint64_t off = std::stoull(c);
        if (t_ns < last_ns) throw std::runtime_error("Trace timestamps must be non-decreasing");
        last_ns = t_ns;
        events.push_back({t_ns, wr != 0, (off / block_size) % blocks});
    }
    if (events.empty()) throw std::runtime_error("Empty trace file: " + path);
    return events;
}

bool trace_has_writes(const std::string& path) {
    for (const auto& ev : load_trace(path, 1))
        if (ev.is_write) return true;
    return false;
}

class Run {
    std::array<int, 2> files;
    uint64_t blocks;
    mirror::ReadPolicy& policy;
    unsigned count, depth, delay_us;
    WorkloadConfig cfg;
    uint64_t seed;
    std::vector<TraceEvent> trace;
    std::vector<Request> requests;
    std::vector<Completion> completions;
    std::list<Request*> waiting;
    std::vector<std::unique_ptr<Replica>> in_flight;
    std::vector<std::unique_ptr<CancelOp>> in_flight_cancels;
    mirror::OutstandingReads outstanding{};
    unsigned permits = 0;
    unsigned errors = 0;
    uint64_t bytes_read = 0;
    uint64_t cancels_issued = 0;
    uint64_t cancels_ok = 0;
    uint64_t cancels_ealready = 0;
    uint64_t cancels_enoent = 0;
    uint64_t ecanceled_reaped = 0;
    Clock::time_point origin = Clock::now();
    io_uring ring{};

    int64_t now() const {
        return std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - origin).count();
    }

    bool has_scheduled_arrivals() const { return cfg.rate > 0 || !cfg.trace_path.empty(); }
    bool has_replica_slot() const { return in_flight.size() < 4 * depth; }

    bool can_admit() const {
        return !stop_requested && requests.size() < count && waiting.size() < depth &&
               has_replica_slot();
    }

    void build_schedule() {
        trace.reserve(count);
        if (!cfg.trace_path.empty()) {
            auto loaded = load_trace(cfg.trace_path, blocks);
            if (loaded.size() < count)
                throw std::runtime_error("Trace file shorter than requested COUNT");
            trace.assign(loaded.begin(), loaded.begin() + static_cast<ptrdiff_t>(count));
            return;
        }

        std::mt19937_64 block_rng(seed);
        std::uniform_int_distribution<uint64_t> pick_block(0, blocks - 1);

        std::mt19937_64 rw_rng(seed ^ 0xbf58476d1ce4e5b9ULL);
        std::uniform_int_distribution<unsigned> pick_pct(0, 99);

        std::mt19937_64 arr_rng(seed ^ 0x9e3779b97f4a7c15ULL);
        const double base_rate = cfg.rate ? static_cast<double>(cfg.rate) : 1.0;
        const double b_rate = cfg.burst_rate ? static_cast<double>(cfg.burst_rate) : 3.0 * base_rate;

        int64_t cur_ns = 0;
        const int64_t period_ns = static_cast<int64_t>(cfg.burst_period_ms) * 1000000LL;
        const int64_t burst_ns = static_cast<int64_t>(cfg.burst_ms) * 1000000LL;
        const int64_t on_start = std::max<int64_t>(0, (period_ns - burst_ns) / 2);
        const int64_t on_end = std::min(period_ns, on_start + burst_ns);

        for (unsigned i = 0; i < count; ++i) {
            int64_t start_ns = 0;
            if (cfg.rate > 0) {
                if (cfg.arrival == ArrivalMode::periodic) {
                    start_ns = static_cast<int64_t>(i) * 1000000000LL / cfg.rate;
                } else if (cfg.arrival == ArrivalMode::poisson) {
                    if (i > 0) {
                        std::exponential_distribution<double> exp_dist(base_rate / 1e9);
                        cur_ns += std::max<int64_t>(1, static_cast<int64_t>(std::llround(exp_dist(arr_rng))));
                    }
                    start_ns = cur_ns;
                } else {
                    if (i > 0) {
                        const int64_t phase = period_ns > 0 ? (cur_ns % period_ns) : 0;
                        const bool in_burst = phase >= on_start && phase < on_end;
                        const double inst_rate = in_burst ? b_rate : base_rate;
                        std::exponential_distribution<double> exp_dist(inst_rate / 1e9);
                        cur_ns += std::max<int64_t>(1, static_cast<int64_t>(std::llround(exp_dist(arr_rng))));
                    }
                    start_ns = cur_ns;
                }
            }
            const bool wr = cfg.write_pct > 0 && pick_pct(rw_rng) < cfg.write_pct;
            trace.push_back({start_ns, wr, pick_block(block_rng)});
        }
    }

    void queue_io(Request& request, unsigned disk, bool is_write) {
        auto* sqe = io_uring_get_sqe(&ring);
        if (!sqe) throw std::runtime_error("Submission ring is full");
        auto replica = std::make_unique<Replica>();
        replica->request = &request;
        replica->disk = disk;
        replica->attempt = ++request.issued;
        replica->start = now();
        replica->permits_at_submit = permits;
        replica->is_write = is_write;
        if (is_write) {
            fill_block_pattern(request.block, replica->data);
            io_uring_prep_write(sqe, files[disk], replica->data.data(), block_size,
                                static_cast<off_t>(request.block * block_size));
        } else {
            io_uring_prep_read(sqe, files[disk], replica->data.data(), block_size,
                               static_cast<off_t>(request.block * block_size));
        }
        if (cfg.force_async) sqe->flags |= IOSQE_ASYNC;
        io_uring_sqe_set_data(sqe, &replica->cqe_tag);
        in_flight.push_back(std::move(replica));
        ++request.pending;
        ++outstanding[disk];
    }

    void queue_cancel_losers(const Request& request, const Replica* finished) {
        for (auto& entry : in_flight) {
            if (entry.get() == finished || entry->request != &request || entry->cancel_requested)
                continue;
            auto* sqe = io_uring_get_sqe(&ring);
            if (!sqe) {
                submit_queued_reads();
                sqe = io_uring_get_sqe(&ring);
            }
            if (!sqe) break;
            auto cancel = std::make_unique<CancelOp>();
            entry->cancel_requested = true;
            io_uring_prep_cancel(sqe, &entry->cqe_tag, 0);
            io_uring_sqe_set_data(sqe, &cancel->cqe_tag);
            in_flight_cancels.push_back(std::move(cancel));
            ++cancels_issued;
        }
    }

    bool valid_data(const Replica& replica) const {
        if (!cfg.verify_payload) return true;
        const uint64_t block = replica.request->block;
        std::array<unsigned char, 8> expected{};
        for (unsigned i = 0; i < expected.size(); ++i)
            expected[i] = static_cast<unsigned char>(block >> (8 * i));
        for (unsigned i = 0; i < block_size; i += expected.size())
            if (std::memcmp(replica.data.data() + i, expected.data(), expected.size()) != 0)
                return false;
        return true;
    }

    void remove_cancel(CancelOp* cancel) {
        for (auto& entry : in_flight_cancels) {
            if (entry.get() == cancel) {
                if (&entry != &in_flight_cancels.back()) entry = std::move(in_flight_cancels.back());
                in_flight_cancels.pop_back();
                return;
            }
        }
    }

    void complete(io_uring_cqe* cqe) {
        const auto done = now();
        auto* tag = static_cast<CqeTag*>(io_uring_cqe_get_data(cqe));
        const int result = cqe->res;
        io_uring_cqe_seen(&ring, cqe);

        if (tag->is_cancel) {
            if (result == 0) ++cancels_ok;
            else if (result == -EALREADY) ++cancels_ealready;
            else if (result == -ENOENT) ++cancels_enoent;
            remove_cancel(tag->cancel);
            return;
        }

        auto* replica = tag->replica;
        auto& request = *replica->request;
        --request.pending;
        --outstanding[replica->disk];

        const bool canceled = (!replica->is_write && result == -ECANCELED);
        if (canceled) ++ecanceled_reaped;
        if (!replica->is_write && result > 0) bytes_read += static_cast<unsigned>(result);

        bool valid = false;
        bool winner = false;
        if (replica->is_write) {
            valid = (result == static_cast<int>(block_size));
            if (!valid) request.write_failed = true;
            if (request.pending == 0) {
                request.logical_end = done;
                if (!request.write_failed) {
                    request.winner = static_cast<int>(replica->disk);
                    winner = true;
                } else {
                    ++errors;
                }
            }
        } else {
            valid = (result == static_cast<int>(block_size)) && valid_data(*replica);
            winner = valid && request.logical_end < 0;
            if (winner) request.winner = static_cast<int>(replica->disk);
            if (replica->attempt == 1 && valid)
                policy.on_primary_sample(static_cast<uint64_t>(done - replica->start));

            if (request.logical_end < 0 && (winner || request.pending == 0)) {
                request.logical_end = done;
                if (!winner) ++errors;
                if (policy.releases_permit_on_win() && request.permit_active) {
                    --permits;
                    request.permit_active = false;
                }
                if (winner && policy.cancels_on_win() && request.pending > 0)
                    queue_cancel_losers(request, replica);
            }
        }

        if (request.pending == 0) {
            request.drained = done;
            if (request.permit_active) {
                --permits;
                request.permit_active = false;
            }
        }

        completions.push_back({request.id, replica->disk, replica->attempt,
                               done, replica->start, result, valid, winner, canceled,
                               replica->permits_at_submit, permits});

        for (auto& entry : in_flight) {
            if (entry.get() == replica) {
                if (&entry != &in_flight.back()) entry = std::move(in_flight.back());
                in_flight.pop_back();
                break;
            }
        }
    }

    void reap_completions() {
        io_uring_cqe* cqe;
        while (io_uring_peek_cqe(&ring, &cqe) == 0) complete(cqe);
        waiting.remove_if([](const Request* request) { return request->logical_end >= 0; });
    }

    int64_t schedule_hedges() {
        if (stop_requested || !policy.hedges()) return no_deadline;

        int64_t next_due = no_deadline;
        for (auto* request : waiting) {
            if (!has_replica_slot()) break;
            if (request->is_write || request->issued == 2 || request->hedge_evaluated) continue;

            const auto due = request->admitted + 1000LL * request->effective_delay_us;
            const auto current = now();
            if (current < due) {
                if (next_due < 0 || due < next_due) next_due = due;
                continue;
            }

            // A visible completion takes precedence over a due hedge.
            io_uring_cqe* ready;
            if (io_uring_peek_cqe(&ring, &ready) == 0) return current;

            const unsigned alternate = 1 - request->original;
            bool evaluated_once = false;
            const auto hedge = policy.try_hedge(request->id, permits, outstanding[alternate],
                                                &evaluated_once);
            if (evaluated_once) request->hedge_evaluated = true;
            if (hedge == mirror::Hedge::none) continue;

            if (hedge == mirror::Hedge::permit) {
                ++permits;
                request->permit = true;
                request->permit_active = true;
            }
            queue_io(*request, alternate, false);
        }
        return next_due;
    }

    void admit_reads() {
        while (can_admit() && (!has_scheduled_arrivals() || trace[requests.size()].start_ns <= now())) {
            const auto id = static_cast<unsigned>(requests.size());
            const auto& ev = trace[id];
            const auto admitted = now();
            const unsigned eff_delay = ev.is_write ? 0 : policy.current_delay_us(delay_us);
            const unsigned primary = ev.is_write ? 0 : policy.choose_primary(id, outstanding);

            requests.push_back({
                .id = id,
                .block = ev.block,
                .start = has_scheduled_arrivals() ? ev.start_ns : admitted,
                .admitted = admitted,
                .original = primary,
                .effective_delay_us = eff_delay,
                .is_write = ev.is_write,
            });
            auto& request = requests.back();
            waiting.push_back(&request);
            if (ev.is_write) {
                queue_io(request, 0, true);
                queue_io(request, 1, true);
            } else {
                policy.on_admit_read();
                queue_io(request, request.original, false);
            }
        }
    }

    void submit_queued_reads() {
        for (;;) {
            const int submitted = io_uring_submit(&ring);
            if (submitted == -EINTR) continue;
            check(submitted, "io_uring_submit");
            if (!io_uring_sq_ready(&ring)) return;
        }
    }

    void wait_for_work(int64_t wake_at) {
        if (in_flight.empty() && in_flight_cancels.empty()) {
            if (wake_at >= 0)
                std::this_thread::sleep_until(origin + std::chrono::nanoseconds(wake_at));
            return;
        }

        io_uring_cqe* completion;
        int result;
        if (wake_at >= 0) {
            const auto remaining = wake_at - now();
            if (remaining <= 0) return;

            __kernel_timespec timeout{remaining / 1000000000, remaining % 1000000000};
            result = io_uring_wait_cqe_timeout(&ring, &completion, &timeout);
            if (result == -ETIME) return;
        } else {
            result = io_uring_wait_cqe(&ring, &completion);
        }
        if (result == -EINTR) return;

        check(result, "waiting for completions");
        complete(completion);
    }

public:
    Run(const File& a, const File& b, mirror::ReadPolicy& strategy, unsigned operations,
        unsigned concurrency, unsigned delay, unsigned rng_seed, const WorkloadConfig& config)
        : files{a.fd, b.fd}, blocks(a.size_bytes / block_size), policy(strategy),
          count(operations), depth(concurrency), delay_us(delay), cfg(config), seed(rng_seed) {
        build_schedule();
        requests.reserve(count);
        completions.reserve(2 * count);
        in_flight.reserve(4 * depth);
        const unsigned ring_entries = std::max(32U, 8 * depth);
        check(io_uring_queue_init(ring_entries, &ring, 0), "io_uring_queue_init");
    }
    ~Run() { io_uring_queue_exit(&ring); }

    void warmup() {
        if (cfg.warmup_reads == 0) return;
        std::mt19937_64 wrng(seed ^ 0x517cc1b727220a95ULL);
        std::uniform_int_distribution<uint64_t> pick(0, blocks - 1);
        std::vector<std::unique_ptr<Replica>> slots;
        const unsigned inflight_max = std::min(cfg.warmup_reads, std::max(4U, 2 * depth));
        unsigned submitted = 0, completed = 0;
        while (completed < cfg.warmup_reads && !stop_requested) {
            while (submitted < cfg.warmup_reads && slots.size() < inflight_max) {
                auto* sqe = io_uring_get_sqe(&ring);
                if (!sqe) break;
                auto slot = std::make_unique<Replica>();
                const unsigned disk = submitted % 2;
                const uint64_t blk = pick(wrng);
                io_uring_prep_read(sqe, files[disk], slot->data.data(), block_size,
                                   static_cast<off_t>(blk * block_size));
                io_uring_sqe_set_data(sqe, &slot->cqe_tag);
                slots.push_back(std::move(slot));
                ++submitted;
            }
            submit_queued_reads();
            io_uring_cqe* cqe = nullptr;
            const int r = io_uring_wait_cqe(&ring, &cqe);
            if (r == -EINTR) continue;
            check(r, "warmup io_uring_wait_cqe");
            auto* tag = static_cast<CqeTag*>(io_uring_cqe_get_data(cqe));
            const int res = cqe->res;
            io_uring_cqe_seen(&ring, cqe);
            if (res < 0) check(res, "warmup read");
            for (auto& entry : slots) {
                if (entry.get() == tag->replica) {
                    if (&entry != &slots.back()) entry = std::move(slots.back());
                    slots.pop_back();
                    break;
                }
            }
            ++completed;
        }
    }

    void execute() {
        warmup();
        origin = Clock::now();
        const auto origin_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
            origin.time_since_epoch()).count();
        std::cout << "Origin monotonic ns: " << origin_ns << std::endl;

        for (;;) {
            reap_completions();
            if ((stop_requested || requests.size() == count) &&
                in_flight.empty() && in_flight_cancels.empty())
                break;

            auto wake_at = schedule_hedges();
            admit_reads();
            const auto new_hedge_due = schedule_hedges();
            if (new_hedge_due >= 0 && (wake_at < 0 || new_hedge_due < wake_at))
                wake_at = new_hedge_due;

            submit_queued_reads();

            if (has_scheduled_arrivals() && can_admit()) {
                const auto next_arrival = trace[requests.size()].start_ns;
                if (wake_at < 0 || next_arrival < wake_at) wake_at = next_arrival;
            }
            wait_for_work(wake_at);
        }
    }

    int write_logs(const std::string& prefix) const {
        std::ofstream logical(prefix + "-logical.csv");
        std::ofstream replica(prefix + "-replica.csv");
        logical.exceptions(std::ios::failbit | std::ios::badbit);
        replica.exceptions(std::ios::failbit | std::ios::badbit);
        logical << "id,offset,start_ns,end_ns,drained_ns,winner,issued,permit,admitted_ns,is_write,delay_us\n";
        replica << "id,attempt,disk,start_ns,end_ns,result,valid,winner,permits_at_submit,permits_after_completion,canceled\n";
        for (const auto& r : requests)
            logical << r.id << ',' << r.block * block_size << ',' << r.start << ','
                    << r.logical_end << ',' << r.drained << ',' << r.winner << ','
                    << r.issued << ',' << r.permit << ',' << r.admitted << ','
                    << (r.is_write ? 1 : 0) << ',' << r.effective_delay_us << '\n';
        for (const auto& c : completions)
            replica << c.request_id << ',' << c.attempt << ',' << c.disk << ','
                    << c.start << ',' << c.done << ',' << c.result << ',' << c.valid << ','
                    << c.winner << ',' << c.permits_at_submit << ',' << c.permits_after_completion
                    << ',' << (c.canceled ? 1 : 0) << '\n';
        logical.close();
        replica.close();
        std::cout << "Logical reads: " << requests.size() << ", failed: " << errors
                  << ", replica reads drained: " << completions.size()
                  << ", replica bytes: " << bytes_read << '\n'
                  << "Policy stats: rate_denials=" << policy.rate_denials()
                  << " prob_denials=" << policy.prob_denials()
                  << " cancels_issued=" << cancels_issued
                  << " cancel_ok=" << cancels_ok
                  << " cancel_ealready=" << cancels_ealready
                  << " cancel_enoent=" << cancels_enoent
                  << " ecanceled=" << ecanceled_reaped << '\n';
        if (stop_requested) return 130;
        return errors == 0 ? 0 : 2;
    }
};

void usage() {
    std::cerr
        << "Usage: mirror A B MODE COUNT DEPTH DELAY_US PERMITS THRESHOLD SEED LOG_PREFIX [RATE] [OPTIONS...]\n"
        << "MODE: round-robin, less-busy, fixed, fixed-cancel, single-r, budget, budget-early,\n"
        << "      budget-cancel, rate-cap, adaptive, adaptive-budget, disk-a, disk-b\n"
        << "OPTIONS:\n"
        << "  --cancel                  Cancel losing reads on win via io_uring_prep_cancel\n"
        << "  --force-async             Set IOSQE_ASYNC on replica SQEs\n"
        << "  --hedge-prob Q            Reissue probability in [0,1] for fixed/single-r\n"
        << "  --extra-load F            Token refill per read in [0,2] for rate-cap (default 0.15)\n"
        << "  --rate-cap-burst B        Token bucket cap >= 1.0 for rate-cap (default 10.0)\n"
        << "  --adapt-quantile Q        Online quantile in (0,1) for adaptive (default 0.90)\n"
        << "  --adapt-mult K            Multiplier on adaptive quantile (default 1.0)\n"
        << "  --adapt-window W          Primary completion window size (default 256)\n"
        << "  --adapt-min-us US         Minimum adaptive delay in us (default 1000)\n"
        << "  --adapt-max-us US         Maximum adaptive delay in us (default 100000)\n"
        << "  --arrival MODE            periodic | poisson | burst (default periodic)\n"
        << "  --burst-rate R            Offered rate during burst ON phase (default 3*rate)\n"
        << "  --burst-ms MS             Burst duration in ms per period (default 500)\n"
        << "  --burst-period-ms MS      Burst cycle period in ms (default 2000)\n"
        << "  --write-pct PCT           Percentage [0,100] of mirrored writes (default 0)\n"
        << "  --warmup-reads N          Random reads across both disks before clock start (default 0)\n"
        << "  --trace PATH              External CSV trace: start_ns,is_write,offset_bytes\n"
        << "  --no-verify               Skip deterministic block-pattern payload check\n"
        << "  --allow-raw-write         Allow write_pct > 0 on block devices\n";
}

int main(int argc, char** argv) {
    if (argc < 11) {
        usage();
        return 1;
    }
    try {
        mirror::PolicyOptions opts;
        WorkloadConfig wcfg;

        const char* mode = argv[3];
        const unsigned count = parse_int<unsigned>(argv[4], 1, 10000000, "COUNT");
        const unsigned depth = parse_int<unsigned>(argv[5], 1, 1024, "DEPTH");
        opts.delay_us = parse_int<unsigned>(argv[6], 0, 10000000, "DELAY_US");
        opts.permit_limit = parse_int<unsigned>(argv[7], 0, 4096, "PERMITS");
        opts.alternate_threshold = parse_int<unsigned>(argv[8], 0, 4096, "THRESHOLD");
        opts.seed = parse_int<uint64_t>(argv[9], 0, UINT32_MAX, "SEED");
        const char* prefix = argv[10];

        int idx = 11;
        if (idx < argc && argv[idx][0] != '-') {
            wcfg.rate = parse_int<unsigned>(argv[idx], 1, 1000000, "RATE");
            ++idx;
        }
        auto need_val = [&](int& i, const char* flag) -> const char* {
            if (i + 1 >= argc) throw std::runtime_error(std::string("Missing value for ") + flag);
            return argv[++i];
        };
        for (; idx < argc; ++idx) {
            const std::string_view flag = argv[idx];
            if (flag == "--cancel") opts.cancel_on_win = true;
            else if (flag == "--force-async") wcfg.force_async = true;
            else if (flag == "--no-verify") wcfg.verify_payload = false;
            else if (flag == "--allow-raw-write") wcfg.allow_raw_write = true;
            else if (flag == "--hedge-prob")
                opts.hedge_prob = parse_double(need_val(idx, "--hedge-prob"), 0.0, 1.0, "--hedge-prob");
            else if (flag == "--extra-load")
                opts.extra_load = parse_double(need_val(idx, "--extra-load"), 0.0, 2.0, "--extra-load");
            else if (flag == "--rate-cap-burst")
                opts.rate_cap_burst = parse_double(need_val(idx, "--rate-cap-burst"), 1.0, 10000.0, "--rate-cap-burst");
            else if (flag == "--adapt-quantile")
                opts.adapt_quantile = parse_double(need_val(idx, "--adapt-quantile"), 0.01, 0.999, "--adapt-quantile");
            else if (flag == "--adapt-mult")
                opts.adapt_mult = parse_double(need_val(idx, "--adapt-mult"), 0.1, 10.0, "--adapt-mult");
            else if (flag == "--adapt-window")
                opts.adapt_window = parse_int<unsigned>(need_val(idx, "--adapt-window"), 32, 8192, "--adapt-window");
            else if (flag == "--adapt-min-us")
                opts.adapt_min_us = parse_int<unsigned>(need_val(idx, "--adapt-min-us"), 10, 1000000, "--adapt-min-us");
            else if (flag == "--adapt-max-us")
                opts.adapt_max_us = parse_int<unsigned>(need_val(idx, "--adapt-max-us"), 10, 10000000, "--adapt-max-us");
            else if (flag == "--arrival") {
                const std::string_view val = need_val(idx, "--arrival");
                if (val == "periodic") wcfg.arrival = ArrivalMode::periodic;
                else if (val == "poisson") wcfg.arrival = ArrivalMode::poisson;
                else if (val == "burst") wcfg.arrival = ArrivalMode::burst;
                else throw std::runtime_error("Unknown --arrival mode: " + std::string(val));
            } else if (flag == "--burst-rate")
                wcfg.burst_rate = parse_int<unsigned>(need_val(idx, "--burst-rate"), 1, 1000000, "--burst-rate");
            else if (flag == "--burst-ms")
                wcfg.burst_ms = parse_int<unsigned>(need_val(idx, "--burst-ms"), 1, 600000, "--burst-ms");
            else if (flag == "--burst-period-ms")
                wcfg.burst_period_ms = parse_int<unsigned>(need_val(idx, "--burst-period-ms"), 1, 600000, "--burst-period-ms");
            else if (flag == "--write-pct")
                wcfg.write_pct = parse_int<unsigned>(need_val(idx, "--write-pct"), 0, 100, "--write-pct");
            else if (flag == "--warmup-reads")
                wcfg.warmup_reads = parse_int<unsigned>(need_val(idx, "--warmup-reads"), 0, 100000, "--warmup-reads");
            else if (flag == "--trace")
                wcfg.trace_path = need_val(idx, "--trace");
            else
                throw std::runtime_error("Unknown option: " + std::string(flag));
        }

        const bool writable = wcfg.write_pct > 0 ||
                              (!wcfg.trace_path.empty() && trace_has_writes(wcfg.trace_path));
        File a(argv[1], writable), b(argv[2], writable);
        if ((a.is_block_device || b.is_block_device) && writable && !wcfg.allow_raw_write)
            throw std::runtime_error("Refusing raw block device writes without --allow-raw-write");
        if (a.size_bytes < block_size || a.size_bytes != b.size_bytes || a.size_bytes % block_size != 0)
            throw std::runtime_error("Replicas must be nonempty aligned files or equal-size block devices");
        if (a.info.st_dev == b.info.st_dev && a.info.st_ino == b.info.st_ino)
            throw std::runtime_error("Use two distinct replica files or devices");
        if (writable && !wcfg.verify_payload)
            throw std::runtime_error("--write-pct > 0 requires verified payload pattern");

        auto policy = mirror::make_policy(mode, opts);
        Run run(a, b, *policy, count, depth, opts.delay_us, static_cast<unsigned>(opts.seed), wcfg);
        std::signal(SIGINT, stop);
        std::signal(SIGTERM, stop);
        run.execute();
        return run.write_logs(prefix);
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
