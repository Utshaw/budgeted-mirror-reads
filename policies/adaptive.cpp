#include "factories.h"

#include <algorithm>
#include <cmath>
#include <stdexcept>
#include <vector>

namespace mirror {
namespace {

class AdaptiveDelayPolicy final : public LessBusyPolicy {
    bool use_budget;
    unsigned permit_limit;
    unsigned alternate_threshold;
    bool cancel_win;
    double quantile;
    double mult;
    unsigned max_window;
    unsigned min_us;
    unsigned max_us;
    unsigned active_delay_us;
    std::vector<uint64_t> ring;
    size_t cursor = 0;
    size_t filled = 0;
    std::vector<uint64_t> scratch;

public:
    AdaptiveDelayPolicy(const PolicyOptions& opts, bool budget_mode)
        : use_budget(budget_mode),
          permit_limit(opts.permit_limit),
          alternate_threshold(opts.alternate_threshold),
          cancel_win(opts.cancel_on_win),
          quantile(opts.adapt_quantile),
          mult(opts.adapt_mult),
          max_window(opts.adapt_window),
          min_us(opts.adapt_min_us),
          max_us(opts.adapt_max_us),
          active_delay_us(opts.delay_us),
          ring(opts.adapt_window, 0) {
        if (quantile <= 0.0 || quantile >= 1.0 || mult <= 0.0 || max_window < 32 || min_us > max_us)
            throw std::runtime_error("Invalid adaptive delay parameters");
        scratch.reserve(max_window);
    }

    bool hedges() const override { return true; }
    bool cancels_on_win() const override { return cancel_win; }
    unsigned current_delay_us(unsigned) const override { return active_delay_us; }

    void on_primary_sample(uint64_t latency_ns) override {
        ring[cursor] = latency_ns;
        cursor = (cursor + 1) % max_window;
        if (filled < max_window) ++filled;
        if (filled < 32) return;

        scratch.assign(ring.begin(), ring.begin() + static_cast<ptrdiff_t>(filled));
        const size_t rank = static_cast<size_t>(std::ceil(static_cast<double>(filled) * quantile));
        const size_t idx = rank == 0 ? 0 : std::min(filled - 1, rank - 1);
        std::nth_element(scratch.begin(), scratch.begin() + static_cast<ptrdiff_t>(idx),
                         scratch.end());
        const double est_us = (static_cast<double>(scratch[idx]) / 1000.0) * mult;
        const unsigned rounded = static_cast<unsigned>(std::llround(est_us));
        active_delay_us = std::clamp(rounded, min_us, max_us);
    }

    Hedge hedge(unsigned held_permits, unsigned alternate_outstanding) const override {
        if (!use_budget) return Hedge::unmetered;
        if (held_permits >= permit_limit ||
            (alternate_threshold != 0 && alternate_outstanding >= alternate_threshold))
            return Hedge::none;
        return Hedge::permit;
    }
};

}  // namespace

std::unique_ptr<ReadPolicy> make_adaptive_policy(const PolicyOptions& options, bool use_budget) {
    return std::make_unique<AdaptiveDelayPolicy>(options, use_budget);
}

}  // namespace mirror
