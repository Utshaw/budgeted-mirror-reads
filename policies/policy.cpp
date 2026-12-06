#include "factories.h"

#include <stdexcept>
#include <string>

namespace mirror {

std::unique_ptr<ReadPolicy> make_policy(std::string_view name, unsigned permit_limit,
                                        unsigned alternate_threshold) {
    PolicyOptions opts;
    opts.permit_limit = permit_limit;
    opts.alternate_threshold = alternate_threshold;
    return make_policy(name, opts);
}

std::unique_ptr<ReadPolicy> make_policy(std::string_view name, const PolicyOptions& options) {
    if (name == "round-robin") return make_round_robin_policy();
    if (name == "less-busy") return std::make_unique<LessBusyPolicy>();
    if (name == "fixed" || name == "single-r")
        return make_fixed_policy(options.hedge_prob, options.cancel_on_win, options.seed);
    if (name == "fixed-cancel")
        return make_fixed_policy(options.hedge_prob, true, options.seed);
    if (name == "budget")
        return make_budget_policy(options.permit_limit, options.alternate_threshold, false,
                                  options.cancel_on_win);
    if (name == "budget-cancel")
        return make_budget_policy(options.permit_limit, options.alternate_threshold, false, true);
    if (name == "budget-early")
        return make_budget_policy(options.permit_limit, options.alternate_threshold, true,
                                  options.cancel_on_win);
    if (name == "rate-cap")
        return make_rate_capped_policy(options.extra_load, options.rate_cap_burst,
                                       options.cancel_on_win);
    if (name == "adaptive")
        return make_adaptive_policy(options, false);
    if (name == "adaptive-budget")
        return make_adaptive_policy(options, true);
    if (name == "disk-a") return make_single_disk_policy(0);
    if (name == "disk-b") return make_single_disk_policy(1);
    throw std::runtime_error("Unknown policy: " + std::string(name));
}

}  // namespace mirror
