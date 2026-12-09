#include "DirectSparseCopy.h"
#include "MediaCopyPacing.h"

#if defined(__linux__)
#include <algorithm>
#include <bit>
#include <cerrno>
#include <chrono>
#include <cstdint>
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <thread>
#include <unistd.h>
#endif

namespace ii::virtualizer::detail {
#if defined(__linux__) && defined(STATX_DIOALIGN) && defined(O_DIRECT) && defined(SEEK_DATA) && defined(SEEK_HOLE)
namespace {
using Result=std::expected<DirectSparseCopyOutcome,std::error_code>;

// Unsupported direct-I/O operations are distinct from data or storage errors:
// only the former may safely retry through the caller's buffered copy path.
bool unsupported(int error) {
    return error==EINVAL || error==EOPNOTSUPP || error==ENOSYS || error==ENOTTY;
}

std::unexpected<std::error_code> failure(int error) {
    return std::unexpected(std::error_code(error,std::generic_category()));
}

// This mapping is private to the operation but shared across fork. Linux
// documents that direct I/O must not overlap fork on private memory mappings.
struct Buffer final {
    void* base=MAP_FAILED;
    std::size_t length=0;
    ~Buffer() {if(base!=MAP_FAILED)(void)::munmap(base,length);}
};

// Restore the caller's open-file status flags even when an error occurs.
struct Flags final {
    int descriptor=-1;
    int original=0;
    bool changed=false;
    ~Flags() {if(changed)(void)::fcntl(descriptor,F_SETFL,original);}
    std::error_code restore() {
        if(changed && ::fcntl(descriptor,F_SETFL,original)<0)
            return {errno,std::generic_category()};
        changed=false;
        return {};
    }
};

Result copy(int source,int destination,const struct stat& sourceInfo,unsigned rateMiBPerSecond) {
    constexpr std::size_t chunk=1024*1024;
    struct statx sourceAlignment{},destinationAlignment{};
    if(::statx(source,"",AT_EMPTY_PATH|AT_STATX_DONT_SYNC,STATX_DIOALIGN,&sourceAlignment)!=0 ||
       ::statx(destination,"",AT_EMPTY_PATH|AT_STATX_DONT_SYNC,STATX_DIOALIGN,&destinationAlignment)!=0 ||
       !(sourceAlignment.stx_mask&STATX_DIOALIGN) || !(destinationAlignment.stx_mask&STATX_DIOALIGN))
        return DirectSparseCopyOutcome::unavailable;
    const auto memoryAlignment=std::max(sourceAlignment.stx_dio_mem_align,destinationAlignment.stx_dio_mem_align);
    const auto offsetAlignment=std::max(sourceAlignment.stx_dio_offset_align,destinationAlignment.stx_dio_offset_align);
    if(!std::has_single_bit(memoryAlignment) || !std::has_single_bit(offsetAlignment) ||
       memoryAlignment>chunk || offsetAlignment>chunk || chunk%memoryAlignment || chunk%offsetAlignment ||
       sourceInfo.st_size%offsetAlignment)
        return DirectSparseCopyOutcome::unavailable;

    // Inspect every extent before issuing direct writes. A changed or
    // unsupported extent map is retried by the existing buffered path.
    const auto walk=[&](bool transfer,void* buffer) -> Result {
        off_t cursor=0;
        while(cursor<sourceInfo.st_size) {
            errno=0;
            const auto data=::lseek(source,cursor,SEEK_DATA);
            if(data<0) {
                if(errno==ENXIO)break;
                if(unsupported(errno))return DirectSparseCopyOutcome::unavailable;
                return failure(errno);
            }
            if(data<cursor || data>=sourceInfo.st_size)return failure(EIO);
            const auto hole=::lseek(source,data,SEEK_HOLE);
            if(hole<0) {
                if(unsupported(errno))return DirectSparseCopyOutcome::unavailable;
                return failure(errno);
            }
            if(hole<=data || hole>sourceInfo.st_size)return failure(EIO);
            if(data%offsetAlignment || hole%offsetAlignment)return DirectSparseCopyOutcome::unavailable;
            if(transfer) {
                for(off_t offset=data;offset<hole;) {
                    const auto wanted=static_cast<std::size_t>(std::min<off_t>(hole-offset,chunk));
                    const auto chunkStarted=std::chrono::steady_clock::now();
                    ssize_t count;
                    do {count=::pread(source,buffer,wanted,offset);} while(count<0 && errno==EINTR);
                    if(count<0) {
                        if(unsupported(errno))return DirectSparseCopyOutcome::unavailable;
                        return failure(errno);
                    }
                    if(count==0)return failure(EIO);
                    if(static_cast<std::size_t>(count)!=wanted)return DirectSparseCopyOutcome::unavailable;
                    ssize_t written;
                    do {written=::pwrite(destination,buffer,wanted,offset);} while(written<0 && errno==EINTR);
                    if(written<0) {
                        if(unsupported(errno))return DirectSparseCopyOutcome::unavailable;
                        return failure(errno);
                    }
                    if(written==0)return failure(EIO);
                    if(static_cast<std::size_t>(written)!=wanted)return DirectSparseCopyOutcome::unavailable;
                    offset+=written;
                    if(rateMiBPerSecond) {
                        const auto interval=std::chrono::duration_cast<std::chrono::steady_clock::duration>(
                            std::chrono::duration<double>(static_cast<double>(written)/(rateMiBPerSecond*1024.0*1024.0)));
                        const auto wait=remainingMediaCopyDelay(interval,std::chrono::steady_clock::now()-chunkStarted);
                        if(wait>std::chrono::steady_clock::duration::zero())std::this_thread::sleep_for(wait);
                    }
                }
            }
            cursor=hole;
        }
        return DirectSparseCopyOutcome::copied;
    };
    const auto preflight=walk(false,nullptr);
    if(!preflight || *preflight==DirectSparseCopyOutcome::unavailable)return preflight;

    Buffer mapping;
    mapping.length=chunk+memoryAlignment-1;
    mapping.base=::mmap(nullptr,mapping.length,PROT_READ|PROT_WRITE,MAP_SHARED|MAP_ANONYMOUS,-1,0);
    if(mapping.base==MAP_FAILED)return DirectSparseCopyOutcome::unavailable;
    const auto base=reinterpret_cast<std::uintptr_t>(mapping.base);
    void* buffer=reinterpret_cast<void*>((base+memoryAlignment-1)&~(static_cast<std::uintptr_t>(memoryAlignment)-1));
    Flags input{source,::fcntl(source,F_GETFL),false};
    Flags output{destination,::fcntl(destination,F_GETFL),false};
    if(input.original<0 || output.original<0)return failure(errno);
    if(::fcntl(source,F_SETFL,input.original|O_DIRECT)<0)
        return unsupported(errno) ? Result(DirectSparseCopyOutcome::unavailable) : Result(failure(errno));
    input.changed=true;
    Result result=DirectSparseCopyOutcome::unavailable;
    if(::fcntl(destination,F_SETFL,output.original|O_DIRECT)<0) {
        if(!unsupported(errno))result=failure(errno);
    } else {
        output.changed=true;
        result=walk(true,buffer);
        if(result && *result==DirectSparseCopyOutcome::copied && ::ftruncate(destination,sourceInfo.st_size)!=0)
            result=failure(errno);
    }
    if(auto error=output.restore())return std::unexpected(error);
    if(auto error=input.restore())return std::unexpected(error);
    if(result && *result==DirectSparseCopyOutcome::unavailable && ::ftruncate(destination,0)!=0)
        return failure(errno);
    return result;
}
}

std::expected<DirectSparseCopyOutcome,std::error_code> tryDirectSparseCopy(int source,int destination) {
    return tryDirectSparseCopy(source,destination,0);
}

std::expected<DirectSparseCopyOutcome,std::error_code> tryDirectSparseCopy(int source,int destination,unsigned rateMiBPerSecond) {
    struct stat input{},output{};
    if(::fstat(source,&input)!=0 || ::fstat(destination,&output)!=0)return failure(errno);
    if(!S_ISREG(input.st_mode) || !S_ISREG(output.st_mode) || input.st_size<0 || output.st_size!=0 ||
       (input.st_dev==output.st_dev && input.st_ino==output.st_ino))return failure(EINVAL);
    const auto cursor=::lseek(source,0,SEEK_CUR);
    if(cursor<0)return failure(errno);
    auto result=copy(source,destination,input,rateMiBPerSecond);
    if(::lseek(source,cursor,SEEK_SET)<0)return failure(errno);
    return result;
}
#else
std::expected<DirectSparseCopyOutcome,std::error_code> tryDirectSparseCopy(int,int) {
    return DirectSparseCopyOutcome::unavailable;
}
std::expected<DirectSparseCopyOutcome,std::error_code> tryDirectSparseCopy(int,int,unsigned) {
    return DirectSparseCopyOutcome::unavailable;
}
#endif
} // namespace ii::virtualizer::detail
