#pragma once
#include <iiVirtualizer/Types.h>

namespace ii::virtualizer {
struct QemuOptions final {
    fs::path aarch64_executable = "qemu-system-aarch64";
    fs::path x86_64_executable = "qemu-system-x86_64";
    std::chrono::milliseconds timeout = std::chrono::seconds(5);
    std::chrono::milliseconds startup_timeout = std::chrono::seconds(30);
    // Maximum TCG translation-cache size in MiB; zero keeps QEMU's default.
    unsigned tcg_cache_mib = 0;
};
// Optional execution policy owned by the caller. The device only asks a
// cooperating guest to report unused pages; it does not change the configured
// memory size or guarantee that a nested host returns memory to its host.
// This separate value keeps the existing QemuOptions layout and ABI intact.
struct QemuMemoryOptions final {
    bool free_page_reporting = false;
};
[[nodiscard]] Result<std::vector<std::string>> qemu_arguments(const Instance&, const QemuOptions& = {});
[[nodiscard]] Result<std::vector<std::string>> qemu_arguments(const Instance&, const QemuOptions&, QemuMemoryOptions);
[[nodiscard]] Backend qemu_backend(QemuOptions = {});
[[nodiscard]] Backend qemu_backend(QemuOptions, QemuMemoryOptions);
} // namespace ii::virtualizer
