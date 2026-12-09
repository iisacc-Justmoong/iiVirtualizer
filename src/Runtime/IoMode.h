#pragma once
#include <iiVirtualizer/Types.h>

namespace ii::virtualizer {

// Selects whether QEMU bypasses its Linux host's file cache. Both modes retain
// guest flush requests; buffered mode can consume reclaimable file cache.
enum class IoMode { direct, buffered };

// Owns only explicitly supplied storage and backend capabilities. execute
// changes one confirmed stopped instance under its normal persistent lock;
// it never starts a VM or changes the guest disk and returns the updated VM.
// Overlapping operations on the same VM fail as busy. Callers own backend
// thread safety and must keep the object alive throughout each invocation.
class IoModeChange final {
public:
    IoModeChange(fs::path root, Backend backend);
    [[nodiscard]] Result<Instance> execute(std::string_view id, IoMode mode) const;
private:
    fs::path root_;
    Backend backend_;
};

} // namespace ii::virtualizer
