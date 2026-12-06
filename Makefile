CXXFLAGS ?= -O2 -g -Wall -Wextra -Wpedantic -std=c++20
LDLIBS += -luring

POLICY_SOURCES := policies/policy.cpp policies/round_robin.cpp policies/less_busy.cpp \
                  policies/fixed_delay.cpp policies/budget_limited.cpp \
                  policies/rate_capped.cpp policies/adaptive.cpp policies/single_disk.cpp
SOURCES := mirror.cpp $(POLICY_SOURCES)

all: mirror cancel_probe prep_fast

mirror: $(SOURCES) policies/policy.h policies/factories.h
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) $(LDFLAGS) -o $@ $(SOURCES) $(LDLIBS)

cancel_probe: cancel_probe.cpp
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) $(LDFLAGS) -o $@ cancel_probe.cpp $(LDLIBS)

prep_fast: prep_fast.cpp
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) $(LDFLAGS) -o $@ prep_fast.cpp

.PHONY: all test clean
test: mirror
	python3 tools.py smoke --binary ./mirror

clean:
	$(RM) mirror cancel_probe prep_fast
