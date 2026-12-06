// Fast sequential C++ initializer for large deterministic mirror/noise files.
// Writes identical 4 KiB block-index patterns (<uint64_t block_idx> * 512) in 4 MiB chunks.
#include <fcntl.h>
#include <unistd.h>

#include <array>
#include <cerrno>
#include <cstdint>
#include <cstring>
#include <iostream>
#include <stdexcept>
#include <string>
#include <vector>

constexpr size_t kBlock = 4096;
constexpr size_t kBlocksPerChunk = 1024;  // 4 MiB chunks

int main(int argc, char** argv) {
    if (argc < 3) {
        std::cerr << "Usage: prep_fast SIZE_MIB PATH [PATH...]\n";
        return 1;
    }
    try {
        const uint64_t mib = std::stoull(argv[1]);
        if (mib < 1) throw std::runtime_error("SIZE_MIB must be >= 1");
        const uint64_t total_blocks = mib * 256ULL;
        std::vector<int> fds;
        for (int i = 2; i < argc; ++i) {
            int fd = open(argv[i], O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0644);
            if (fd < 0) throw std::runtime_error(std::string("open ") + argv[i] + ": " + std::strerror(errno));
            fds.push_back(fd);
        }

        std::vector<unsigned char> buf(kBlocksPerChunk * kBlock);
        uint64_t written = 0;
        while (written < total_blocks) {
            const size_t nblocks = static_cast<size_t>(
                std::min<uint64_t>(kBlocksPerChunk, total_blocks - written));
            for (size_t b = 0; b < nblocks; ++b) {
                const uint64_t blk_id = written + b;
                std::array<unsigned char, 8> pat{};
                for (unsigned i = 0; i < 8; ++i)
                    pat[i] = static_cast<unsigned char>(blk_id >> (8 * i));
                unsigned char* dst = buf.data() + b * kBlock;
                for (size_t k = 0; k < kBlock; k += 8)
                    std::memcpy(dst + k, pat.data(), 8);
            }
            const size_t bytes = nblocks * kBlock;
            for (int fd : fds) {
                size_t off = 0;
                while (off < bytes) {
                    ssize_t r = write(fd, reinterpret_cast<const char*>(buf.data()) + off, bytes - off);
                    if (r < 0) throw std::runtime_error(std::string("write: ") + std::strerror(errno));
                    off += static_cast<size_t>(r);
                }
            }
            written += nblocks;
        }
        for (int fd : fds) {
            if (fsync(fd) < 0) throw std::runtime_error("fsync failed");
            close(fd);
        }
        std::cout << "Prepared " << mib << " MiB across " << fds.size() << " file(s).\n";
        return 0;
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
