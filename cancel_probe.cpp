// Microbenchmark testing io_uring_prep_cancel (IORING_OP_ASYNC_CANCEL) efficacy
// on real storage (SATA HDDs vs NVMe SSDs): measures -ECANCELED vs -EALREADY rates
// and whether issuing cancels saves latency for subsequent victim reads.
#include <liburing.h>
#include <fcntl.h>
#include <linux/fs.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <iostream>
#include <memory>
#include <random>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

constexpr unsigned kBlock = 4096;
using Clock = std::chrono::steady_clock;

uint64_t get_size(int fd) {
    struct stat st{};
    if (fstat(fd, &st) < 0) throw std::runtime_error("fstat failed");
    if (S_ISREG(st.st_mode)) return static_cast<uint64_t>(st.st_size);
    if (S_ISBLK(st.st_mode)) {
        uint64_t bytes = 0;
        if (ioctl(fd, BLKGETSIZE64, &bytes) < 0) throw std::runtime_error("BLKGETSIZE64 failed");
        return bytes;
    }
    throw std::runtime_error("Unsupported target type");
}

struct ReadSlot;
struct CancelSlot;

struct Tag {
    bool is_cancel = false;
    ReadSlot* read = nullptr;
    CancelSlot* cancel = nullptr;
};

struct ReadSlot {
    Tag tag{false, this, nullptr};
    int64_t submit_ns = 0;
    int64_t cancel_submit_ns = -1;
    int64_t done_ns = 0;
    bool canceled = false;
    bool is_probe = false;
    alignas(kBlock) std::array<unsigned char, kBlock> buf;
};

struct CancelSlot {
    Tag tag{true, nullptr, this};
};

double pct(std::vector<double> vals, double q) {
    if (vals.empty()) return 0.0;
    std::sort(vals.begin(), vals.end());
    size_t idx = std::min(vals.size() - 1, static_cast<size_t>(std::ceil(vals.size() * q)) - 1);
    return vals[idx];
}

int main(int argc, char** argv) {
    if (argc < 5 || argc > 7) {
        std::cerr << "Usage: cancel_probe PATH BATCHES DEPTH CANCEL_DELAY_US [SEED] [--force-async]\n";
        return 1;
    }
    try {
        const char* path = argv[1];
        const unsigned batches = static_cast<unsigned>(std::stoul(argv[2]));
        const unsigned depth = static_cast<unsigned>(std::stoul(argv[3]));
        const unsigned cancel_delay_us = static_cast<unsigned>(std::stoul(argv[4]));
        unsigned seed = 720;
        bool force_async = false;
        for (int i = 5; i < argc; ++i) {
            if (std::string(argv[i]) == "--force-async") force_async = true;
            else seed = static_cast<unsigned>(std::stoul(argv[i]));
        }
        // Decorrelate LBAs across consecutive invocations with different depth/delay
        const uint64_t eff_seed = static_cast<uint64_t>(seed) ^
                                  (static_cast<uint64_t>(depth) * 0x9e3779b97f4a7c15ULL) ^
                                  (static_cast<uint64_t>(cancel_delay_us) * 0xbf58476d1ce4e5b9ULL);

        int fd = open(path, O_RDONLY | O_DIRECT | O_CLOEXEC);
        if (fd < 0) throw std::runtime_error(std::string("open: ") + std::strerror(errno));
        const uint64_t blocks = get_size(fd) / kBlock;
        if (blocks < 1) throw std::runtime_error("Target too small");

        io_uring ring{};
        if (io_uring_queue_init(std::max(64U, 4 * depth), &ring, 0) < 0)
            throw std::runtime_error("io_uring_queue_init failed");

        std::mt19937_64 rng(eff_seed);
        std::uniform_int_distribution<uint64_t> pick(0, blocks - 1);
        const auto t0 = Clock::now();
        auto now_ns = [&]() {
            return std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - t0).count();
        };

        uint64_t cancels_ok = 0, cancels_ealready = 0, cancels_enoent = 0, reads_ecanceled = 0;
        std::vector<double> drain_after_cancel_ms, probe_with_cancel_ms, probe_without_cancel_ms;

        for (unsigned pass = 0; pass < 2; ++pass) {
            const bool do_cancel = (pass == 1);
            for (unsigned b = 0; b < batches; ++b) {
                std::vector<std::unique_ptr<ReadSlot>> reads;
                std::vector<std::unique_ptr<CancelSlot>> cancels;
                for (unsigned i = 0; i < depth; ++i) {
                    auto slot = std::make_unique<ReadSlot>();
                    slot->submit_ns = now_ns();
                    auto* sqe = io_uring_get_sqe(&ring);
                    io_uring_prep_read(sqe, fd, slot->buf.data(), kBlock,
                                       static_cast<off_t>(pick(rng) * kBlock));
                    if (force_async) sqe->flags |= IOSQE_ASYNC;
                    io_uring_sqe_set_data(sqe, &slot->tag);
                    reads.push_back(std::move(slot));
                }
                io_uring_submit(&ring);

                if (cancel_delay_us > 0)
                    std::this_thread::sleep_for(std::chrono::microseconds(cancel_delay_us));

                if (do_cancel) {
                    const unsigned to_cancel = std::max(1U, depth / 2);
                    for (unsigned i = 0; i < to_cancel; ++i) {
                        auto c = std::make_unique<CancelSlot>();
                        auto* sqe = io_uring_get_sqe(&ring);
                        reads[i]->cancel_submit_ns = now_ns();
                        io_uring_prep_cancel(sqe, &reads[i]->tag, 0);
                        io_uring_sqe_set_data(sqe, &c->tag);
                        cancels.push_back(std::move(c));
                    }
                    io_uring_submit(&ring);
                }

                // Follow-up victim probe read queued right behind batch/cancels
                auto probe = std::make_unique<ReadSlot>();
                probe->is_probe = true;
                probe->submit_ns = now_ns();
                {
                    auto* sqe = io_uring_get_sqe(&ring);
                    io_uring_prep_read(sqe, fd, probe->buf.data(), kBlock,
                                       static_cast<off_t>(pick(rng) * kBlock));
                    io_uring_sqe_set_data(sqe, &probe->tag);
                    io_uring_submit(&ring);
                }

                unsigned remaining = depth + 1 + static_cast<unsigned>(cancels.size());
                while (remaining > 0) {
                    io_uring_cqe* cqe = nullptr;
                    int r = io_uring_wait_cqe(&ring, &cqe);
                    if (r == -EINTR) continue;
                    if (r < 0) throw std::runtime_error("io_uring_wait_cqe failed");
                    const auto done = now_ns();
                    auto* tag = static_cast<Tag*>(io_uring_cqe_get_data(cqe));
                    const int res = cqe->res;
                    io_uring_cqe_seen(&ring, cqe);
                    --remaining;

                    if (tag->is_cancel) {
                        if (res == 0) ++cancels_ok;
                        else if (res == -EALREADY) ++cancels_ealready;
                        else if (res == -ENOENT) ++cancels_enoent;
                    } else if (tag->read->is_probe) {
                        const double ms = (done - tag->read->submit_ns) / 1e6;
                        if (do_cancel) probe_with_cancel_ms.push_back(ms);
                        else probe_without_cancel_ms.push_back(ms);
                    } else if (tag->read->cancel_submit_ns >= 0) {
                        if (res == -ECANCELED) ++reads_ecanceled;
                        drain_after_cancel_ms.push_back((done - tag->read->cancel_submit_ns) / 1e6);
                    }
                }
            }
        }

        io_uring_queue_exit(&ring);
        close(fd);

        const uint64_t total_c = cancels_ok + cancels_ealready + cancels_enoent;
        std::cout << "async=" << (force_async ? 1 : 0) << " depth=" << depth
                  << " cancel_delay_us=" << cancel_delay_us
                  << " cancels=" << total_c
                  << " ok=" << cancels_ok
                  << " ealready=" << cancels_ealready
                  << " enoent=" << cancels_enoent
                  << " ecanceled_reaped=" << reads_ecanceled
                  << " cancel_ok_pct=" << (total_c ? 100.0 * cancels_ok / total_c : 0.0)
                  << " drain_p50_ms=" << pct(drain_after_cancel_ms, 0.50)
                  << " drain_p99_ms=" << pct(drain_after_cancel_ms, 0.99)
                  << " probe_nocancel_p50_ms=" << pct(probe_without_cancel_ms, 0.50)
                  << " probe_nocancel_p99_ms=" << pct(probe_without_cancel_ms, 0.99)
                  << " probe_cancel_p50_ms=" << pct(probe_with_cancel_ms, 0.50)
                  << " probe_cancel_p99_ms=" << pct(probe_with_cancel_ms, 0.99)
                  << '\n';
        return 0;
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
