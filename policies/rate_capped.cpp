#include "factories.h"

#include <algorithm>
#include <stdexcept>

namespace mirror {
namespace {

class RateCappedPolicy final : public LessBusyPolicy {
    double extra_load;
    double burst_cap;
    double tokens;
    bool cancel_win;
    uint64_t denied = 0;

public:
    RateCappedPolicy(double extra, double burst, bool cancel)
        : extra_load(extra), burst_cap(burst),
          tokens(extra > 0.0 ? std::min(burst, 1.0) : 0.0), cancel_win(cancel) {
        if (extra_load < 0.0 || burst_cap < 1.0)
            throw std::runtime_error("Invalid rate-cap parameters");
    }

    bool hedges() const override { return true; }
    bool cancels_on_win() const override { return cancel_win; }

    void on_admit_read() override {
        tokens = std::min(burst_cap, tokens + extra_load);
    }

    Hedge hedge(unsigned, unsigned) const override {
        return tokens >= 1.0 ? Hedge::unmetered : Hedge::none;
    }

    Hedge try_hedge(unsigned, unsigned, unsigned, bool* evaluated_once) override {
        *evaluated_once = true;
        if (tokens >= 1.0) {
            tokens -= 1.0;
            return Hedge::unmetered;
        }
        ++denied;
        return Hedge::none;
    }

    uint64_t rate_denials() const override { return denied; }
};

}  // namespace

std::unique_ptr<ReadPolicy> make_rate_capped_policy(double extra_load, double burst_cap,
                                                    bool cancel_on_win) {
    return std::make_unique<RateCappedPolicy>(extra_load, burst_cap, cancel_on_win);
}

}  // namespace mirror
