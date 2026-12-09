#pragma once
#include <chrono>

namespace ii::virtualizer::detail {
// Compute the remaining delay for one caller-owned copy chunk. I/O time counts
// toward its minimum interval; surplus time is never carried into another
// chunk. The function has no effects or shared state and is thread-safe.
[[nodiscard]] std::chrono::steady_clock::duration remainingMediaCopyDelay(
    std::chrono::steady_clock::duration minimum,
    std::chrono::steady_clock::duration elapsed) noexcept;
}
