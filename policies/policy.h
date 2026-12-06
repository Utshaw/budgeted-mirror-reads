#pragma once

#include <array>
#include <cstdint>
#include <memory>
#include <string_view>

namespace mirror {

using OutstandingReads = std::array<unsigned, 2>;

enum class Hedge { none, unmetered, permit };

struct PolicyOptions {
    unsigned permit_limit = 0;
    unsigned alternate_threshold = 0;
    unsigned delay_us = 0;
    double hedge_prob = 1.0;       // SingleR / probabilistic reissue in (0, 1]
    double extra_load = 0.15;      // Finagle maxExtraLoad token refill per read
    double rate_cap_burst = 10.0;  // Token-bucket burst capacity
    double adapt_quantile = 0.90;  // Online adaptive delay quantile
    double adapt_mult = 1.0;       // Multiplier applied to online quantile
    unsigned adapt_window = 256;   // Sliding window of primary completions
    unsigned adapt_min_us = 1000;
    unsigned adapt_max_us = 100000;
    bool cancel_on_win = false;    // Cancel in-flight loser via io_uring_prep_cancel
    uint64_t seed = 720;
};

class ReadPolicy {
public:
    virtual ~ReadPolicy() = default;
    virtual unsigned choose_primary(unsigned id, const OutstandingReads& outstanding) = 0;
    virtual bool hedges() const { return false; }
    virtual Hedge hedge(unsigned, unsigned) const { return Hedge::none; }
    virtual Hedge try_hedge(unsigned, unsigned held_permits, unsigned alternate_outstanding,
                            bool* evaluated_once) {
        *evaluated_once = false;
        return hedge(held_permits, alternate_outstanding);
    }
    virtual bool releases_permit_on_win() const { return false; }
    virtual bool cancels_on_win() const { return false; }
    virtual unsigned current_delay_us(unsigned base_delay_us) const { return base_delay_us; }
    virtual void on_admit_read() {}
    virtual void on_primary_sample(uint64_t) {}
    virtual uint64_t rate_denials() const { return 0; }
    virtual uint64_t prob_denials() const { return 0; }
};

class LessBusyPolicy : public ReadPolicy {
    unsigned next_tie = 0;

public:
    unsigned choose_primary(unsigned id, const OutstandingReads& outstanding) override;
};

std::unique_ptr<ReadPolicy> make_policy(std::string_view name, unsigned permit_limit,
                                        unsigned alternate_threshold);

std::unique_ptr<ReadPolicy> make_policy(std::string_view name, const PolicyOptions& options);

}  // namespace mirror
