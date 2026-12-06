#include "factories.h"

namespace mirror {
namespace {

class BudgetLimitedPolicy final : public LessBusyPolicy {
    unsigned permit_limit;
    unsigned alternate_threshold;
    bool release_on_win;
    bool cancel_win;

public:
    BudgetLimitedPolicy(unsigned limit, unsigned threshold, bool early_release, bool cancel)
        : permit_limit(limit), alternate_threshold(threshold),
          release_on_win(early_release), cancel_win(cancel) {}

    bool hedges() const override { return true; }
    bool releases_permit_on_win() const override { return release_on_win; }
    bool cancels_on_win() const override { return cancel_win; }

    Hedge hedge(unsigned held_permits, unsigned alternate_outstanding) const override {
        if (held_permits >= permit_limit ||
            (alternate_threshold != 0 && alternate_outstanding >= alternate_threshold))
            return Hedge::none;
        return Hedge::permit;
    }
};

}  // namespace

std::unique_ptr<ReadPolicy> make_budget_policy(unsigned permit_limit, unsigned alternate_threshold,
                                               bool release_on_win, bool cancel_on_win) {
    return std::make_unique<BudgetLimitedPolicy>(permit_limit, alternate_threshold,
                                                 release_on_win, cancel_on_win);
}

}  // namespace mirror
