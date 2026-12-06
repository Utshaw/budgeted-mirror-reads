#pragma once

#include "policy.h"

namespace mirror {

std::unique_ptr<ReadPolicy> make_round_robin_policy();
std::unique_ptr<ReadPolicy> make_fixed_policy(double hedge_prob = 1.0, bool cancel_on_win = false,
                                              uint64_t seed = 720);
std::unique_ptr<ReadPolicy> make_budget_policy(unsigned permit_limit, unsigned alternate_threshold,
                                               bool release_on_win = false,
                                               bool cancel_on_win = false);
std::unique_ptr<ReadPolicy> make_rate_capped_policy(double extra_load, double burst_cap = 10.0,
                                                    bool cancel_on_win = false);
std::unique_ptr<ReadPolicy> make_adaptive_policy(const PolicyOptions& options, bool use_budget);
std::unique_ptr<ReadPolicy> make_single_disk_policy(unsigned disk);

}  // namespace mirror
