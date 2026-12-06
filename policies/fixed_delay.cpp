#include "factories.h"

#include <stdexcept>

namespace mirror {
namespace {

double unit_hash(uint64_t seed, uint64_t id) {
    uint64_t z = (seed ^ 0x9e3779b97f4a7c15ULL) + (id * 0xbf58476d1ce4e5b9ULL);
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    z = z ^ (z >> 31);
    return static_cast<double>(z >> 11) * 0x1.0p-53;
}

class FixedDelayPolicy final : public LessBusyPolicy {
    double hedge_prob;
    bool cancel_win;
    uint64_t seed;
    uint64_t denied = 0;

public:
    FixedDelayPolicy(double prob, bool cancel, uint64_t rng_seed)
        : hedge_prob(prob), cancel_win(cancel), seed(rng_seed) {
        if (hedge_prob < 0.0 || hedge_prob > 1.0)
            throw std::runtime_error("Invalid --hedge-prob (expected [0, 1])");
    }

    bool hedges() const override { return true; }
    bool cancels_on_win() const override { return cancel_win; }
    Hedge hedge(unsigned, unsigned) const override { return Hedge::unmetered; }

    Hedge try_hedge(unsigned request_id, unsigned, unsigned, bool* evaluated_once) override {
        if (hedge_prob >= 1.0) {
            *evaluated_once = false;
            return Hedge::unmetered;
        }
        *evaluated_once = true;
        if (hedge_prob <= 0.0 || unit_hash(seed, request_id) >= hedge_prob) {
            ++denied;
            return Hedge::none;
        }
        return Hedge::unmetered;
    }

    uint64_t prob_denials() const override { return denied; }
};

}  // namespace

std::unique_ptr<ReadPolicy> make_fixed_policy(double hedge_prob, bool cancel_on_win, uint64_t seed) {
    return std::make_unique<FixedDelayPolicy>(hedge_prob, cancel_on_win, seed);
}

}  // namespace mirror
