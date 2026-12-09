#include "MediaCopyPacing.h"

namespace ii::virtualizer::detail {
std::chrono::steady_clock::duration remainingMediaCopyDelay(
    std::chrono::steady_clock::duration minimum,
    std::chrono::steady_clock::duration elapsed) noexcept {
    const auto zero=std::chrono::steady_clock::duration::zero();
    if(minimum<=zero || elapsed>=minimum)return zero;
    return elapsed<=zero ? minimum : minimum-elapsed;
}
}
