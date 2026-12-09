#include "Store.h"
#include "MediaCopyPacing.h"
#include "DirectSparseCopy.h"
#include <iiFileProviderStorage.h>
#include <array>
#include <algorithm>
#include <cerrno>
#include <fstream>
#include <iomanip>
#include <random>
#include <sstream>
#include <stdexcept>
#include <system_error>
#include <thread>
#if defined(__unix__) || defined(__APPLE__)
#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>
#endif
#if defined(__APPLE__)
#include <sys/clonefile.h>
#endif
#if defined(__linux__)
#include <linux/fs.h>
#include <sys/ioctl.h>
#endif

namespace ii::virtualizer::detail {
std::string json_text(const Json& value) {
    auto result=ii::json::stringify(value);
    if (!result) throw std::runtime_error(result.error().message);
    return *result;
}
const Json& field(const Json& value, std::string_view key) {
    auto result=value.find(key);
    if (!result) throw std::runtime_error("Invalid JSON field: "+std::string(key));
    return result->get();
}
std::string text_field(const Json& value, std::string_view key) {
    auto result=field(value,key).get<std::string>();
    if (!result) throw std::runtime_error("Expected text: "+std::string(key));
    return result->get();
}
std::uint64_t integer_field(const Json& value, std::string_view key) {
    const auto& item=field(value,key);
    if (auto p=item.get<std::uint64_t>()) return p->get();
    if (auto p=item.get<std::int64_t>(); p && p->get()>=0) return static_cast<std::uint64_t>(p->get());
    throw std::runtime_error("Expected nonnegative integer: "+std::string(key));
}
Json instance_json(const Instance& vm) {
    Json::Array forwards;
    for (auto p:vm.spec.forwards) forwards.emplace_back(Json::Object{{"host",Json(p.host)},{"guest",Json(p.guest)}});
    return Json(Json::Object{{"schema",Json(1)}, {"id",Json(vm.spec.id)}, {"uuid",Json(vm.uuid)},
        {"architecture",Json(name(vm.spec.architecture))},{"accelerator",Json(name(vm.spec.accelerator))},
        {"cpus",Json(vm.spec.cpus)},{"cpu_model",Json(vm.spec.cpu_model)},{"memory_mib",Json(vm.spec.memory_mib)},{"disk_mib",Json(vm.spec.disk_mib)},
        {"kernel",Json(vm.spec.kernel.string())},{"initramfs",Json(vm.spec.initramfs.string())},
        {"initialize_disk",Json(vm.spec.initialize_disk)},
        {"kernel_command_line",Json(vm.spec.kernel_command_line)},{"graphics",Json(name(vm.spec.graphics))},
        {"boot_mode",Json(name(vm.spec.boot_mode))},{"disk_bus",Json(name(vm.spec.disk_bus))},
        {"guest_channel",Json(name(vm.spec.guest_channel))},{"boot_iso",Json(vm.spec.boot_iso.string())},
        {"payload_iso",Json(vm.spec.payload_iso.string())},{"firmware",Json(vm.spec.firmware.string())},{"firmware_vars",Json(vm.spec.firmware_vars.string())},
        {"allow_reboot",Json(vm.spec.allow_reboot)},{"external_tpm",Json(vm.spec.external_tpm)},{"boot_disk_first",Json(vm.spec.boot_disk_first)},
        {"direct_io",Json(vm.spec.direct_io)},
        {"network",Json(vm.spec.network)},{"forwards",Json(std::move(forwards))},
        {"state",Json(name(vm.state))},{"directory",Json(vm.paths.directory.string())},
        {"console",Json(vm.paths.console.string())}});
}
bool valid_uuid(std::string_view uuid) {
    if (uuid.size()!=36) return false;
    for (std::size_t i=0;i<uuid.size();++i) {
        if (i==8||i==13||i==18||i==23) { if(uuid[i]!='-') return false; }
        else if (!((uuid[i]>='0'&&uuid[i]<='9')||(uuid[i]>='a'&&uuid[i]<='f'))) return false;
    }
    return true;
}
static std::string new_uuid() {
    std::random_device random;
    std::array<unsigned char,16> bytes{};
    for(auto& b:bytes) b=static_cast<unsigned char>(random());
    bytes[6]=(bytes[6]&15)|64; bytes[8]=(bytes[8]&63)|128;
    std::ostringstream out;
    for(std::size_t i=0;i<bytes.size();++i) {
        if (i==4||i==6||i==8||i==10) out<<'-';
        out<<std::hex<<std::setw(2)<<std::setfill('0')<<static_cast<unsigned>(bytes[i]);
    }
    return out.str();
}
#if defined(__linux__) && defined(SEEK_DATA) && defined(SEEK_HOLE)
// The caller provides a new private staging path and retains ownership of
// both paths. Clone when explicitly requested; otherwise copy only reported
// data extents. Unsupported extent discovery returns false after removing the
// private output, so the provider's ordinary copy remains the fallback.
static bool copy_sparse_base_disk(const fs::path& source,const fs::path& destination,bool prefer_clone,bool prefer_direct) {
    struct Descriptor final {
        int value=-1;
        ~Descriptor() {if(value>=0)(void)::close(value);}
        void close() {if(value>=0) {(void)::close(value);value=-1;}}
    };
    Descriptor input{::open(source.c_str(),O_RDONLY|O_CLOEXEC)};
    if(input.value<0)throw std::system_error(errno,std::generic_category(),"open base disk");
    struct stat before{};
    if(::fstat(input.value,&before)!=0 || !S_ISREG(before.st_mode) || before.st_size<0)
        throw std::runtime_error("Base disk is not a regular file");
    Descriptor output{iiFileProvider::native::openFile(destination.c_str(),O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC,0600)};
    if(output.value<0)throw std::system_error(errno,std::generic_category(),"create base disk copy");
    const auto unchanged=[&] {
        struct stat after{};
        if(::fstat(input.value,&after)!=0 || before.st_dev!=after.st_dev || before.st_ino!=after.st_ino ||
           before.st_size!=after.st_size || before.st_mtim.tv_sec!=after.st_mtim.tv_sec ||
           before.st_mtim.tv_nsec!=after.st_mtim.tv_nsec)
            throw std::runtime_error("Source base disk changed during copying");
    };
    if(prefer_clone) {
        if(::ioctl(output.value,FICLONE,input.value)==0) {
            struct stat copied{};
            if(::fstat(output.value,&copied)!=0 || copied.st_size!=before.st_size)
                throw std::runtime_error("Cloned base disk has an unexpected size");
            unchanged();
            return true;
        }
        // A failed platform clone must not leave allocated or stale bytes in
        // the destination before holes are reconstructed below.
        if(::ftruncate(output.value,0)!=0)
            throw std::system_error(errno,std::generic_category(),"reset failed base disk clone");
    }
    if(prefer_direct) {
        const auto direct=tryDirectSparseCopy(input.value,output.value);
        if(!direct)throw std::system_error(direct.error(),"direct sparse copy");
        if(*direct==DirectSparseCopyOutcome::copied) {unchanged();return true;}
    }
    std::array<char,1024*1024> buffer{};
    off_t position=0;
    while(position<before.st_size) {
        errno=0;
        const auto data=::lseek(input.value,position,SEEK_DATA);
        if(data<0) {
            if(errno==ENXIO)break; // The remainder is a hole.
            if(position==0 && (errno==EINVAL || errno==EOPNOTSUPP || errno==ENOSYS)) {
                output.close();
                std::error_code error;fs::remove(destination,error);
                if(error)throw std::system_error(error,"remove unsupported sparse copy");
                return false;
            }
            throw std::system_error(errno,std::generic_category(),"find base disk data");
        }
        if(data<position || data>=before.st_size)throw std::runtime_error("Invalid base disk data extent");
        const auto hole=::lseek(input.value,data,SEEK_HOLE);
        if(hole<=data || hole>before.st_size)throw std::runtime_error("Invalid base disk hole extent");
        for(off_t offset=data;offset<hole;) {
            const auto wanted=static_cast<std::size_t>(std::min<off_t>(hole-offset,static_cast<off_t>(buffer.size())));
            ssize_t count;
            do {count=::pread(input.value,buffer.data(),wanted,offset);} while(count<0 && errno==EINTR);
            if(count<=0)throw std::system_error(count<0?errno:EIO,std::generic_category(),"read base disk extent");
            ssize_t written=0;
            while(written<count) {
                ssize_t next;
                do {next=::pwrite(output.value,buffer.data()+written,static_cast<std::size_t>(count-written),offset+written);}
                while(next<0 && errno==EINTR);
                if(next<=0)throw std::system_error(next<0?errno:EIO,std::generic_category(),"write base disk extent");
                written+=next;
            }
            offset+=count;
        }
        position=hole;
    }
    if(::ftruncate(output.value,before.st_size)!=0)
        throw std::system_error(errno,std::generic_category(),"size base disk copy");
    unchanged();
    return true;
}
#endif
static void copy_base_disk(const fs::path& source,const fs::path& destination,bool prefer_clone,bool prefer_direct) {
#if defined(__APPLE__)
    if(prefer_clone) {
        if(::clonefile(source.c_str(),destination.c_str(),0)==0)return;
        // The destination is in a new private staging directory. Do not let a
        // failed platform clone interfere with the provider-backed fallback.
        std::error_code error;fs::remove(destination,error);
        if(error)throw std::system_error(error,"remove incomplete clone");
    }
#elif defined(__linux__) && defined(SEEK_DATA) && defined(SEEK_HOLE)
    if(copy_sparse_base_disk(source,destination,prefer_clone,prefer_direct))return;
#else
    (void)prefer_clone;
    (void)prefer_direct;
#endif
#if defined(__APPLE__)
    (void)prefer_direct;
#endif
    if(!iiFileProvider::native::copyFile(source,destination))
        throw std::runtime_error("Cannot copy base disk");
}
// Copy installer inputs in bounded chunks when the caller requests a rate.
// Cache eviction is a best-effort hint, not a substitute for host monitoring.
static void copy_media(const fs::path& source,const fs::path& destination,unsigned rate,bool prefer_clone,bool prefer_direct) {
#if defined(__APPLE__)
    if(prefer_clone) {
        struct stat before{};
        if(::stat(source.c_str(),&before)!=0 || !S_ISREG(before.st_mode))
            throw std::runtime_error("Source media is not a regular file");
        if(::clonefile(source.c_str(),destination.c_str(),0)==0) {
            struct stat after{};
            if(::stat(source.c_str(),&after)!=0 || before.st_dev!=after.st_dev || before.st_ino!=after.st_ino ||
               before.st_size!=after.st_size || before.st_mtimespec.tv_sec!=after.st_mtimespec.tv_sec ||
               before.st_mtimespec.tv_nsec!=after.st_mtimespec.tv_nsec)
                throw std::runtime_error("Source media changed during cloning");
            fs::permissions(destination,fs::perms::owner_read|fs::perms::owner_write,fs::perm_options::replace);
            return;
        }
        // The target is inside a new owned staging directory. A failed clone
        // must not obstruct the same rate-limited fallback used without it.
        std::error_code error;fs::remove(destination,error);
        if(error)throw std::system_error(error,"remove incomplete media clone");
    }
#else
    (void)prefer_clone;
#endif
#if !defined(__linux__)
    // Direct sparse copies are currently available only on Linux.
    prefer_direct=false;
#endif
    if(!rate && !prefer_direct) {
        if(!iiFileProvider::native::copyFile(source,destination))throw std::runtime_error("Cannot copy media");
        return;
    }
#if defined(__unix__) || defined(__APPLE__)
    struct Descriptor final {
        int value;
        ~Descriptor() {if(value>=0)::close(value);}
        void close() {if(value>=0) {(void)::close(value);value=-1;}}
    };
    Descriptor input{::open(source.c_str(),O_RDONLY|O_CLOEXEC)};
    if(input.value<0)throw std::system_error(errno,std::generic_category(),"open source media");
    Descriptor output{iiFileProvider::native::openFile(destination.c_str(),O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC,0600)};
    if(output.value<0)throw std::system_error(errno,std::generic_category(),"create owned media");
    struct stat before{};
    if(::fstat(input.value,&before)!=0||!S_ISREG(before.st_mode))throw std::runtime_error("Source media is not a regular file");
    const auto unchanged=[&] {
        struct stat after{};
        if(::fstat(input.value,&after)!=0 || before.st_dev!=after.st_dev || before.st_ino!=after.st_ino ||
           before.st_size!=after.st_size || before.st_mtime!=after.st_mtime)
            throw std::runtime_error("Source media changed during copying");
    };
#if defined(__linux__)
    if(prefer_direct) {
        auto copied=tryDirectSparseCopy(input.value,output.value,rate);
        if(!copied)throw std::system_error(copied.error(),"direct media copy");
        if(*copied==DirectSparseCopyOutcome::copied) {
            if(rate && ::fsync(output.value)!=0)
                throw std::system_error(errno,std::generic_category(),"flush owned media");
            unchanged();
            return;
        }
    }
#endif
    if(!rate) {
        // The direct attempt leaves an empty owned destination on fallback.
        // Remove it before invoking the existing provider's create-only copy.
        input.close();output.close();
        std::error_code error;fs::remove(destination,error);
        if(error)throw std::system_error(error,"remove unavailable direct media copy");
        if(!iiFileProvider::native::copyFile(source,destination))throw std::runtime_error("Cannot copy media");
        return;
    }
#if defined(__APPLE__)
    (void)::fcntl(input.value,F_NOCACHE,1);
    (void)::fcntl(output.value,F_NOCACHE,1);
#endif
    std::vector<char> buffer(1024*1024);
    std::uint64_t copied=0,synced=0;
    for(;;) {
        const auto chunkStarted=std::chrono::steady_clock::now();
        auto count=::read(input.value,buffer.data(),buffer.size());
        if(count<0&&errno==EINTR)continue;
        if(count<0)throw std::system_error(errno,std::generic_category(),"read source media");
        if(!count)break;
        std::size_t offset=0;
        while(offset<static_cast<std::size_t>(count)) {
            auto written=::write(output.value,buffer.data()+offset,static_cast<std::size_t>(count)-offset);
            if(written<0&&errno==EINTR)continue;
            if(written<=0)throw std::system_error(written<0?errno:EIO,std::generic_category(),"write owned media");
            offset+=static_cast<std::size_t>(written);
        }
        copied+=static_cast<std::uint64_t>(count);
        if(copied-synced>=16*1024*1024) {
            if(::fsync(output.value)!=0)throw std::system_error(errno,std::generic_category(),"flush owned media");
#if defined(__linux__)
            (void)::posix_fadvise(input.value,static_cast<off_t>(synced),static_cast<off_t>(copied-synced),POSIX_FADV_DONTNEED);
            (void)::posix_fadvise(output.value,static_cast<off_t>(synced),static_cast<off_t>(copied-synced),POSIX_FADV_DONTNEED);
#endif
            synced=copied;
        }
        const auto interval=std::chrono::duration_cast<std::chrono::steady_clock::duration>(
            std::chrono::duration<double>(static_cast<double>(count)/(rate*1024.0*1024.0)));
        const auto wait=remainingMediaCopyDelay(interval,std::chrono::steady_clock::now()-chunkStarted);
        if(wait>std::chrono::steady_clock::duration::zero())std::this_thread::sleep_for(wait);
    }
    if(::fsync(output.value)!=0)throw std::system_error(errno,std::generic_category(),"flush owned media");
    unchanged();
    if(copied!=static_cast<std::uint64_t>(before.st_size))throw std::runtime_error("Source media changed during copying");
#else
    (void)source;(void)destination;
    throw std::runtime_error("Rate-limited media copy requires macOS or Linux");
#endif
}
Store::Store(fs::path path) {
    const bool created=iiFileProvider::native::createDirectories(path);
    root=fs::canonical(path);
    if(created)fs::permissions(root,fs::perms::owner_all,fs::perm_options::replace);
}
Store::Lock::Lock(Store& store,std::string_view id) {
    InstanceSpec key;key.id=id;key.kernel="kernel";key.initramfs="initramfs";
    if(auto checked=validate(key);!checked)throw std::invalid_argument(checked.error().message);
#if defined(__unix__) || defined(__APPLE__)
    // A stable lock file outside the VM directory survives remove/recreate.
    // Never wait here: repeated requests for one busy VM must not occupy all
    // executor workers and starve otherwise unrelated instances.
    int fd=iiFileProvider::native::openFile((store.root/(".vm-"+std::string(id)+".lock")).c_str(),O_CREAT|O_RDWR|O_CLOEXEC|O_NOFOLLOW,0600);
    if(fd<0) throw std::system_error(errno,std::generic_category(),"open store lock");
    handle_=fd;
    if(::flock(fd,LOCK_EX|LOCK_NB)!=0) { int e=errno;::close(fd);handle_=-1;throw std::system_error(e,std::generic_category(),"instance operation is busy"); }
#else
    throw std::runtime_error("Persistent host control currently requires macOS or Linux");
#endif
}
Result<std::vector<std::string>> Store::ids() const {
    std::vector<std::string> result;
    for(const auto& entry:fs::directory_iterator(root)) {
        auto id=entry.path().filename().string();
        if(id.empty()||id.front()=='.')continue;
        std::error_code error;
        if(entry.is_directory(error))result.push_back(std::move(id));
        else if(error&&error!=std::errc::no_such_file_or_directory)
            return core::fail(core::ErrorCode::failed,"Cannot enumerate instance: "+error.message());
    }
    std::sort(result.begin(),result.end());return result;
}
Store::Lock::~Lock() {
#if defined(__unix__) || defined(__APPLE__)
    if(handle_>=0) { ::flock(static_cast<int>(handle_),LOCK_UN);::close(static_cast<int>(handle_)); }
#endif
}
Result<Instance> Store::load(std::string_view id) const {
    InstanceSpec check; check.id=id;check.kernel="kernel";check.initramfs="initramfs";
    if (auto v=validate(check);!v) return std::unexpected(v.error());
    const auto paths=paths_for(root,id);
    if(!fs::exists(paths.directory)) return core::fail(core::ErrorCode::not_found,"Instance not found: "+std::string(id));
    if(fs::is_symlink(paths.directory)||fs::is_symlink(paths.manifest)) return core::fail(core::ErrorCode::invalid_argument,"Instance paths must not be symlinks");
    if(fs::file_size(paths.manifest)>65536) return core::fail(core::ErrorCode::invalid_argument,"Manifest exceeds 64 KiB");
    std::ifstream stream(paths.manifest,std::ios::binary);
    std::string content((std::istreambuf_iterator<char>(stream)),{});
    auto json=ii::json::parse(content);
    if(!json) return core::fail(core::ErrorCode::invalid_argument,"Invalid instance manifest: "+json.error().message);
    if(integer_field(*json,"schema")!=1 || text_field(*json,"id")!=id) return core::fail(core::ErrorCode::invalid_argument,"Manifest schema or identity mismatch");
    Instance vm;vm.paths=paths;vm.spec.id=id;vm.uuid=text_field(*json,"uuid");
    if(!valid_uuid(vm.uuid)) return core::fail(core::ErrorCode::invalid_argument,"Invalid instance UUID");
    auto arch=text_field(*json,"architecture"),accel=text_field(*json,"accelerator");
    if(arch!="aarch64"&&arch!="x86_64") return core::fail(core::ErrorCode::invalid_argument,"Invalid architecture");
    vm.spec.architecture=arch=="aarch64"?Architecture::aarch64:Architecture::x86_64;
    if(accel=="auto") vm.spec.accelerator=Accelerator::automatic;
    else if(accel=="hvf") vm.spec.accelerator=Accelerator::hvf;
    else if(accel=="kvm") vm.spec.accelerator=Accelerator::kvm;
    else if(accel=="tcg") vm.spec.accelerator=Accelerator::tcg;
    else return core::fail(core::ErrorCode::invalid_argument,"Invalid accelerator");
    const auto cpus=integer_field(*json,"cpus"), memory=integer_field(*json,"memory_mib");
    if(cpus>256 || memory>1048576) return core::fail(core::ErrorCode::invalid_argument,"Invalid resource size");
    vm.spec.cpus=static_cast<unsigned>(cpus);vm.spec.memory_mib=static_cast<unsigned>(memory);
    vm.spec.disk_mib=integer_field(*json,"disk_mib");
    if(json->find("cpu_model"))vm.spec.cpu_model=text_field(*json,"cpu_model");
    // Boot and disk paths are derived from owned storage, never trusted from JSON.
    if(json->find("boot_mode")) {
        auto boot=text_field(*json,"boot_mode");
        if(boot!="kernel"&&boot!="disk")return core::fail(core::ErrorCode::invalid_argument,"Invalid boot mode");
        vm.spec.boot_mode=boot=="disk"?BootMode::disk:BootMode::kernel;
    }
    if(vm.spec.boot_mode==BootMode::kernel) {vm.spec.kernel=paths.directory/"kernel";vm.spec.initramfs=paths.directory/"initramfs";}
    if(json->find("disk_bus")) {
        auto bus=text_field(*json,"disk_bus");if(bus!="virtio"&&bus!="sata"&&bus!="nvme")return core::fail(core::ErrorCode::invalid_argument,"Invalid disk bus");
        vm.spec.disk_bus=bus=="sata"?DiskBus::sata:bus=="nvme"?DiskBus::nvme:DiskBus::virtio;
    }
    if(json->find("guest_channel")) {
        auto channel=text_field(*json,"guest_channel");if(channel!="virtio"&&channel!="serial")return core::fail(core::ErrorCode::invalid_argument,"Invalid guest channel");
        vm.spec.guest_channel=channel=="serial"?GuestChannel::serial:GuestChannel::virtio;
    }
    for(auto pair:{std::pair{"boot_iso",&vm.spec.boot_iso},std::pair{"payload_iso",&vm.spec.payload_iso},std::pair{"firmware",&vm.spec.firmware},std::pair{"firmware_vars",&vm.spec.firmware_vars}})
        if(json->find(pair.first)&&!text_field(*json,pair.first).empty())*pair.second=paths.directory/pair.first;
    if(json->find("allow_reboot")) {
        auto allow=field(*json,"allow_reboot").get<bool>();if(!allow)return core::fail(core::ErrorCode::invalid_argument,"Invalid reboot policy");
        vm.spec.allow_reboot=allow->get();
    }
    if(json->find("boot_disk_first")) {
        auto first=field(*json,"boot_disk_first").get<bool>();if(!first)return core::fail(core::ErrorCode::invalid_argument,"Invalid disk-first boot policy");
        vm.spec.boot_disk_first=first->get();
    }
    if(json->find("direct_io")) {
        auto direct=field(*json,"direct_io").get<bool>();if(!direct)return core::fail(core::ErrorCode::invalid_argument,"Invalid direct I/O policy");
        vm.spec.direct_io=direct->get();
    }
    if(json->find("external_tpm")) {
        auto enabled=field(*json,"external_tpm").get<bool>();if(!enabled)return core::fail(core::ErrorCode::invalid_argument,"Invalid TPM setting");
        vm.spec.external_tpm=enabled->get();
    }
    auto network=field(*json,"network").get<bool>();
    if(!network) return core::fail(core::ErrorCode::invalid_argument,"Invalid network policy");
    vm.spec.network=network->get();
    auto initialize=field(*json,"initialize_disk").get<bool>();
    if(!initialize)return core::fail(core::ErrorCode::invalid_argument,"Invalid disk initialization policy");
    vm.spec.initialize_disk=initialize->get();
    // Existing schema-one iiOS manifests predate these optional boot fields.
    if(auto value=json->find("kernel_command_line")) {
        auto line=value->get().get<std::string>();
        if(!line)return core::fail(core::ErrorCode::invalid_argument,"Invalid kernel command line");
        vm.spec.kernel_command_line=line->get();
    }
    if(auto value=json->find("graphics")) {
        auto graphics=value->get().get<std::string>();
        if(!graphics || (graphics->get()!="none" && graphics->get()!="virtio-gpu" && graphics->get()!="vga" && graphics->get()!="ramfb"))
            return core::fail(core::ErrorCode::invalid_argument,"Invalid graphics device");
        vm.spec.graphics=graphics->get()=="virtio-gpu"?Graphics::virtio_gpu:graphics->get()=="vga"?Graphics::vga:graphics->get()=="ramfb"?Graphics::ramfb:Graphics::none;
    }
    auto ports=field(*json,"forwards").get<Json::Array>();
    if(!ports) return core::fail(core::ErrorCode::invalid_argument,"Invalid forwarding policy");
    for(const auto& port:ports->get()) {
        auto host=integer_field(port,"host"),guest=integer_field(port,"guest");
        if(host>65535||guest>65535) return core::fail(core::ErrorCode::invalid_argument,"Invalid forwarding port");
        vm.spec.forwards.push_back({static_cast<unsigned>(host),static_cast<unsigned>(guest)});
    }
    if(auto v=validate(vm.spec);!v) return std::unexpected(v.error());
    return vm;
}
Result<Instance> Store::create(const InstanceSpec& input) {
    if(auto v=validate(input);!v) return std::unexpected(v.error());
    if(input.boot_mode==BootMode::kernel && (!fs::is_regular_file(input.kernel)||!fs::is_regular_file(input.initramfs))) return core::fail(core::ErrorCode::not_found,"Kernel or initramfs is not a regular file");
    for(const auto& media:{input.boot_iso,input.payload_iso,input.firmware,input.firmware_vars})if(!media.empty()&&!fs::is_regular_file(media))
        return core::fail(core::ErrorCode::not_found,"Boot media is not a regular file");
    if(!input.base_disk.empty() && (!fs::is_regular_file(input.base_disk)||fs::file_size(input.base_disk)>input.disk_mib*1024*1024))
        return core::fail(core::ErrorCode::invalid_argument,"Base disk must be a raw file no larger than the requested volume");
    auto paths=paths_for(root,input.id);
    if(fs::exists(paths.directory)||fs::is_symlink(paths.directory)) return core::fail(core::ErrorCode::already_exists,"Instance already exists");
    // Build a complete directory before publishing its name. A failed creation
    // never exposes a partial manifest as a usable instance.
    auto staging=root/(".creating-"+new_uuid());
    iiFileProvider::native::createDirectory(staging);
    fs::permissions(staging,fs::perms::owner_all,fs::perm_options::replace);
    try {
        Instance vm{input,new_uuid(),paths,State::stopped};
        if(input.boot_mode==BootMode::kernel) {vm.spec.kernel=paths.directory/"kernel";vm.spec.initramfs=paths.directory/"initramfs";}
        vm.spec.base_disk.clear();
        vm.spec.clone_base_disk=false;
        vm.spec.clone_media=false;
        vm.spec.media_copy_mib_per_second=0;
        vm.spec.initialize_disk=input.boot_mode==BootMode::kernel&&input.base_disk.empty()&&input.initialize_disk;
        if(input.boot_mode==BootMode::kernel) {iiFileProvider::native::copyFile(input.kernel,staging/"kernel");iiFileProvider::native::copyFile(input.initramfs,staging/"initramfs");}
        for(auto pair:{std::pair{"boot_iso",&vm.spec.boot_iso},std::pair{"payload_iso",&vm.spec.payload_iso},std::pair{"firmware",&vm.spec.firmware},std::pair{"firmware_vars",&vm.spec.firmware_vars}})
            if(!pair.second->empty()) {copy_media(*pair.second,staging/pair.first,input.media_copy_mib_per_second,input.clone_media,input.direct_io);*pair.second=paths.directory/pair.first;}
        if(input.base_disk.empty()) { iiFileProvider::native::OutputFile file(staging/"data.raw",std::ios::binary);if(!file) throw std::runtime_error("Cannot create volume"); }
        else copy_base_disk(input.base_disk,staging/"data.raw",input.clone_base_disk,input.direct_io);
        fs::resize_file(staging/"data.raw",input.disk_mib*1024*1024);
        auto manifest=json_text(instance_json(vm))+"\n";
        { iiFileProvider::native::OutputFile out(staging/"instance.json",std::ios::binary);out<<manifest;out.flush();if(!out) throw std::runtime_error("Cannot write manifest"); }
#if defined(__unix__) || defined(__APPLE__)
        int fd=::open((staging/"instance.json").c_str(),O_RDONLY|O_CLOEXEC);
        if(fd<0) throw std::system_error(errno,std::generic_category(),"open manifest for flush");
        int sync=::fsync(fd);int error=errno;::close(fd);
        if(sync!=0) throw std::system_error(error,std::generic_category(),"flush manifest");
#endif
        iiFileProvider::native::renameFile(staging,paths.directory);
        return vm;
    } catch(...) { std::error_code ignored;fs::remove_all(staging,ignored);throw; }
}
Result<void> Store::replace_payload(const Instance& vm, const fs::path& source) {
    // A pre-existing owned payload slot is sufficient for either boot mode;
    // Runtime checks that this instance is stopped before reaching the store.
    if(vm.spec.payload_iso.empty())
        return core::fail(core::ErrorCode::invalid_argument,"Instance has no payload slot");
    if(fs::is_symlink(source) || !fs::is_regular_file(source) || fs::file_size(source)==0)
        return core::fail(core::ErrorCode::invalid_argument,"Payload must be a nonempty regular file");
    const auto target=vm.paths.directory/"payload_iso";
    if(fs::is_symlink(target) || !fs::is_regular_file(target))
        return core::fail(core::ErrorCode::invalid_argument,"Owned payload is missing or is a symlink");
    // The fresh staging name is inside the private VM directory. A failed copy
    // or sync cannot replace the current medium, and rename is atomic on POSIX.
    const auto staging=vm.paths.directory/(".payload-"+new_uuid());
    try {
        if(vm.spec.direct_io)copy_base_disk(source,staging,false,true);
        else if(!iiFileProvider::native::copyFile(source,staging))
            throw std::runtime_error("Cannot copy replacement payload");
#if defined(__unix__) || defined(__APPLE__)
        int fd=::open(staging.c_str(),O_RDONLY|O_CLOEXEC|O_NOFOLLOW);
        if(fd<0)throw std::system_error(errno,std::generic_category(),"open replacement payload");
        int sync=::fsync(fd);int error=errno;::close(fd);
        if(sync!=0)throw std::system_error(error,std::generic_category(),"flush replacement payload");
#endif
        iiFileProvider::native::renameFile(staging,target);
        return {};
    } catch(...) {
        std::error_code ignored;fs::remove(staging,ignored);throw;
    }
}
Result<void> Store::set_direct_io(const Instance& vm,bool direct) {
    // Runtime orchestration holds the instance lock and has already asked the
    // injected backend to confirm shutdown. Re-read the owned manifest so a
    // stale Instance cannot silently overwrite another controller's change.
    auto current=load(vm.spec.id);
    if(!current)return std::unexpected(current.error());
    if(current->uuid!=vm.uuid || current->spec.direct_io!=vm.spec.direct_io)
        return core::fail(core::ErrorCode::busy,"Instance identity or I/O policy changed");
    if(current->spec.direct_io==direct)return {};
#if defined(__unix__) || defined(__APPLE__)
    struct Descriptor final {
        int value=-1;
        ~Descriptor(){if(value>=0)(void)::close(value);}
    };
    Descriptor input{::open(vm.paths.manifest.c_str(),O_RDONLY|O_CLOEXEC|O_NOFOLLOW)};
    if(input.value<0)throw std::system_error(errno,std::generic_category(),"open instance manifest");
    struct stat original{};
    if(::fstat(input.value,&original)!=0 || !S_ISREG(original.st_mode) ||
       original.st_size<=0 || original.st_size>65536)
        return core::fail(core::ErrorCode::invalid_argument,"Invalid instance manifest file");
    const auto readSnapshot=[&]() {
        std::string bytes(static_cast<std::size_t>(original.st_size),'\0');
        std::size_t offset=0;
        while(offset<bytes.size()) {
            const auto count=::pread(input.value,bytes.data()+offset,bytes.size()-offset,static_cast<off_t>(offset));
            if(count<0 && errno==EINTR)continue;
            if(count<=0)throw std::runtime_error("Cannot read complete instance manifest");
            offset+=static_cast<std::size_t>(count);
        }
        char extra=0;
        const auto remaining=::pread(input.value,&extra,1,static_cast<off_t>(offset));
        if(remaining!=0)throw std::runtime_error("Instance manifest changed while reading");
        return bytes;
    };
    const auto originalBytes=readSnapshot();
    auto parsed=ii::json::parse(originalBytes);
    if(!parsed)return core::fail(core::ErrorCode::invalid_argument,"Invalid instance manifest JSON");
    auto object=parsed->get<Json::Object>();
    if(!object || integer_field(*parsed,"schema")!=1 || text_field(*parsed,"id")!=vm.spec.id ||
       text_field(*parsed,"uuid")!=vm.uuid)
        return core::fail(core::ErrorCode::invalid_argument,"Instance manifest identity changed");
    if(const auto item=parsed->find("direct_io")) {
        auto stored=item->get().get<bool>();
        if(!stored || stored->get()!=vm.spec.direct_io)
            return core::fail(core::ErrorCode::busy,"Instance I/O policy changed");
    } else if(vm.spec.direct_io) {
        return core::fail(core::ErrorCode::busy,"Instance I/O policy disappeared");
    }
    auto updated=object->get();
    updated.insert_or_assign("direct_io",Json(direct));
    auto replacement=json_text(Json(std::move(updated)))+"\n";
    if(replacement.size()>65536)
        return core::fail(core::ErrorCode::invalid_argument,"Updated instance manifest exceeds 64 KiB");
    const auto staging=vm.paths.directory/(".io-mode-"+new_uuid());
    bool stagingOwned=false;
    struct stat stagingIdentity{};
    try {
        Descriptor output{::open(staging.c_str(),O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC|O_NOFOLLOW,0600)};
        if(output.value<0)throw std::system_error(errno,std::generic_category(),"create I/O policy staging file");
        if(::fstat(output.value,&stagingIdentity)!=0 || !S_ISREG(stagingIdentity.st_mode))
            throw std::runtime_error("Cannot establish I/O policy staging identity");
        stagingOwned=true;
        if(::fchmod(output.value,original.st_mode&0777)!=0)
            throw std::system_error(errno,std::generic_category(),"preserve manifest permissions");
        std::size_t offset=0;
        while(offset<replacement.size()) {
            const auto count=::write(output.value,replacement.data()+offset,replacement.size()-offset);
            if(count<0 && errno==EINTR)continue;
            if(count<=0)throw std::runtime_error("Cannot write I/O policy staging file");
            offset+=static_cast<std::size_t>(count);
        }
        if(::fsync(output.value)!=0)throw std::system_error(errno,std::generic_category(),"flush I/O policy staging file");
        if(::close(output.value)!=0) {output.value=-1;throw std::system_error(errno,std::generic_category(),"close I/O policy staging file");}
        output.value=-1;
        struct stat linked{},staged{};
        if(::lstat(vm.paths.manifest.c_str(),&linked)!=0 || !S_ISREG(linked.st_mode) ||
           linked.st_dev!=original.st_dev || linked.st_ino!=original.st_ino || readSnapshot()!=originalBytes)
            throw std::runtime_error("Instance manifest changed before I/O policy commit");
        if(::lstat(staging.c_str(),&staged)!=0 || !S_ISREG(staged.st_mode) ||
           staged.st_dev!=stagingIdentity.st_dev || staged.st_ino!=stagingIdentity.st_ino)
            throw std::runtime_error("I/O policy staging identity changed before commit");
        iiFileProvider::native::renameFile(staging,vm.paths.manifest);
        stagingOwned=false;
        return {};
    } catch(...) {
        struct stat staged{};
        if(stagingOwned && ::lstat(staging.c_str(),&staged)==0 && S_ISREG(staged.st_mode) &&
           staged.st_dev==stagingIdentity.st_dev && staged.st_ino==stagingIdentity.st_ino) {
            std::error_code ignored;fs::remove(staging,ignored);
        }
        throw;
    }
#else
    (void)direct;
    return core::fail(core::ErrorCode::unsupported,"Atomic instance policy changes require POSIX storage");
#endif
}
Result<void> Store::erase(const Instance& vm) {
    auto current=load(vm.spec.id);
    if(!current) return std::unexpected(current.error());
    if(current->uuid!=vm.uuid) return core::fail(core::ErrorCode::invalid_argument,"Instance identity changed");
    fs::remove_all(current->paths.directory);
    return {};
}
} // namespace ii::virtualizer::detail
