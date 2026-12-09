#include "IoMode.h"
#include "Store.h"
#include <system_error>
#include <utility>

namespace ii::virtualizer {
namespace {
// Orchestration holds the same per-instance lock used by lifecycle commands,
// so another cooperating controller cannot start a VM during this change.
Result<Instance> changeMode(const fs::path& root,const Backend& backend,
                            std::string_view id,IoMode mode) {
    if(mode!=IoMode::direct && mode!=IoMode::buffered)
        return core::fail(core::ErrorCode::invalid_argument,"Unknown disk I/O mode");
    if(!backend.control)
        return core::fail(core::ErrorCode::invalid_argument,"An inspection backend is required");
    try {
        detail::Store store(root);
        detail::Store::Lock lock(store,id);
        auto vm=store.load(id);if(!vm)return vm;
        auto state=backend.control(*vm,Command::inspect);
        if(!state)return std::unexpected(state.error());
        if(*state!=State::stopped)
            return core::fail(core::ErrorCode::busy,"Stop the instance before changing disk I/O mode");
        auto changed=store.set_direct_io(*vm,mode==IoMode::direct);
        if(!changed)return std::unexpected(changed.error());
        auto result=store.load(id);if(!result)return result;
        if(result->uuid!=vm->uuid || result->spec.direct_io!=(mode==IoMode::direct))
            return core::fail(core::ErrorCode::failed,"Disk I/O policy update could not be verified");
        result->state=State::stopped;
        return result;
    } catch(const std::invalid_argument& error) {
        return core::fail(core::ErrorCode::invalid_argument,error.what());
    } catch(const std::system_error& error) {
        const bool busy=error.code()==std::errc::resource_unavailable_try_again ||
                        error.code()==std::errc::device_or_resource_busy;
        return core::fail(busy?core::ErrorCode::busy:core::ErrorCode::failed,error.what());
    } catch(const std::exception& error) {
        return core::fail(core::ErrorCode::failed,error.what());
    }
}
}

IoModeChange::IoModeChange(fs::path root,Backend backend)
    :root_(std::move(root)),backend_(std::move(backend)) {}
Result<Instance> IoModeChange::execute(std::string_view id,IoMode mode) const {
    return changeMode(root_,backend_,id,mode);
}
} // namespace ii::virtualizer
