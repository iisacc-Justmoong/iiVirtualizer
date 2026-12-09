#include <iiVirtualizer/Runtime.h>
#include <iiVirtualizer/Qemu.h>
#include <iiVirtualizer/IoMode.h>
#include <iiVirtualizer/GuestProtocol.h>
#include "../src/Runtime/MediaCopyPacing.h"
#include <fstream>
#include <algorithm>
#include <iostream>
#include <map>
#include <stdexcept>

using namespace ii::virtualizer;
namespace core=ii::core;
void check(bool condition, const char* message) { if (!condition) throw std::runtime_error(message); }
template<class T> T take(Result<T> value) {
    if (!value) throw std::runtime_error(value.error().message);
    return std::move(*value);
}
int main(int argc, char** argv) {
    try {
        using namespace std::chrono_literals;
        using ii::virtualizer::detail::remainingMediaCopyDelay;
        check(remainingMediaCopyDelay(1s, 0ms)==1s, "copy pacing skipped its minimum interval");
        check(remainingMediaCopyDelay(1s, 400ms)==600ms, "copy pacing ignored time spent on I/O");
        check(remainingMediaCopyDelay(1s, 1500ms)==0ms, "copy pacing delayed an already slow chunk");
        check(remainingMediaCopyDelay(1s, -1ms)==1s, "copy pacing accepted negative elapsed time");
        check(argc == 2, "test requires an explicit build directory");
        fs::path root = fs::absolute(argv[1]) / ("r"+std::to_string(std::chrono::steady_clock::now().time_since_epoch().count()%1000000));
        fs::create_directories(root);
        const std::string uuid="00000000-0000-4000-8000-000000000001";
        check(take(guest_request("IIV1 "+uuid+" info",uuid))==GuestCommand::info,"guest info parser");
        check(!guest_request("IIV1 wrong shutdown",uuid),"foreign guest identity accepted");
        check(!guest_request("IIV1 "+uuid+" exec",uuid),"unknown guest command accepted");
        check(!guest_request(std::string(5000,'x'),uuid),"unbounded guest command accepted");
        auto kernel = root / "kernel", initrd = root / "initrd";
        std::ofstream(kernel) << "fixture";
        std::ofstream(initrd) << "fixture";
        std::map<std::string, State> states;
        bool refuse = false;
        bool refuse_inspect = false;
        bool refuse_guest_shutdown = false;
        bool refuse_power_button = false;
        bool ignore_power_button = false;
        unsigned launches = 0;
        unsigned powerdowns = 0;
        Backend backend {
            [&](const Instance& vm) -> Result<void> {
                if (refuse) return core::fail(core::ErrorCode::failed, "launch refused");
                ++launches; states[vm.uuid] = State::running; return {};
            },
            [&](const Instance& vm, Command command) -> Result<State> {
                if (command == Command::inspect && refuse_inspect)
                    return core::fail(core::ErrorCode::failed, "state unavailable");
                auto& state = states.try_emplace(vm.uuid, State::stopped).first->second;
                if (command == Command::pause) state = State::paused;
                if (command == Command::resume) state = State::running;
                if (command == Command::power_button) {
                    ++powerdowns;
                    if (refuse_power_button) return core::fail(core::ErrorCode::failed, "power button refused");
                    if (ignore_power_button) return state;
                    state = State::stopped;
                }
                if (command == Command::terminate) state = State::stopped;
                return state;
            },
            [&](const Instance& vm, std::string_view command) -> Result<std::string> {
                if (command == "shutdown") {
                    if (refuse_guest_shutdown) return core::fail(core::ErrorCode::failed, "guest protocol unavailable");
                    states[vm.uuid] = State::stopped;
                }
                return "IIV1 INFO pid=1 runtime=iiSDKCore";
            }
        };
        Runtime runtime(root / "state", backend);
        InstanceSpec spec{.id="demo", .kernel=kernel, .initramfs=initrd};
        for (const auto* id : {"", "../outside", "bad/id", ".", "UPPER", "has space"}) {
            auto bad=spec; bad.id=id; check(!runtime.create(bad), "unsafe id accepted");
        }
        auto bad=spec; bad.cpus=0; check(!runtime.create(bad), "zero CPU accepted");
        bad=spec; bad.memory_mib=0; check(!runtime.create(bad), "zero memory accepted");
        bad=spec; bad.network=false; bad.forwards={{8080,80}};
        check(!runtime.create(bad), "forward without network accepted");
        auto created=take(runtime.create(spec));
        check(created.state==State::stopped, "initial state");
        check(fs::file_size(created.paths.disk)==128ULL*1024*1024, "disk size");
        check(!runtime.create(spec), "duplicate overwrote instance");
        check(take(runtime.list()).size()==1, "list inventory");
        refuse=true; check(!runtime.start("demo"), "launch failure swallowed"); refuse=false;
        check(take(runtime.describe("demo")).state==State::stopped, "failed launch state");
        check(take(runtime.start("demo")).state==State::running, "start");
        check(!runtime.start("demo"), "duplicate launch accepted");
        check(launches==1, "duplicate backend launch");
        check(!runtime.remove("demo"), "removed live VM");
        check(take(runtime.pause("demo")).state==State::paused, "pause");
        check(take(runtime.resume("demo")).state==State::running, "resume");
        check(take(runtime.guest_info("demo")).find("iiSDKCore")!=std::string::npos, "guest contract");
        { Runtime reopened(root / "state", backend); check(take(reopened.describe("demo")).uuid==created.uuid, "persistent identity"); }
        auto args=take(qemu_arguments(created));
        QemuOptions invalid_deadline;invalid_deadline.startup_timeout=std::chrono::milliseconds(0);
        check(!qemu_arguments(created,invalid_deadline),"nonpositive launch deadline accepted");
        auto tcg_vm=created;tcg_vm.spec.accelerator=Accelerator::tcg;
        QemuOptions bounded_cache;bounded_cache.tcg_cache_mib=64;
        auto bounded_args=take(qemu_arguments(tcg_vm,bounded_cache));
        check(std::find(bounded_args.begin(),bounded_args.end(),"tcg,tb-size=64")!=bounded_args.end(),"TCG cache limit not forwarded");
        const std::string reporting_device="virtio-balloon-pci,free-page-reporting=on";
        check(std::count(bounded_args.begin(),bounded_args.end(),reporting_device)==0,
              "free-page reporting changed the default QEMU plan");
        const QemuMemoryOptions reclaim{.free_page_reporting=true};
        auto reporting_args=take(qemu_arguments(tcg_vm,bounded_cache,reclaim));
        auto reporting=std::find(reporting_args.begin(),reporting_args.end(),reporting_device);
        check(reporting!=reporting_args.end() && reporting!=reporting_args.begin() &&
              *std::prev(reporting)=="-device" && std::count(reporting_args.begin(),reporting_args.end(),reporting_device)==1,
              "explicit free-page reporting did not add exactly one device");
        check(take(qemu_arguments(tcg_vm,bounded_cache,QemuMemoryOptions{}))==bounded_args,
              "disabled free-page reporting changed the legacy plan");
        (void)qemu_backend(bounded_cache,reclaim); // Construct only; no VM is launched.
        bounded_cache.tcg_cache_mib=1025;
        check(!qemu_arguments(tcg_vm,bounded_cache),"oversized TCG cache accepted");
        check(std::find(args.begin(),args.end(),"-daemonize")!=args.end(), "persistent QEMU invocation");
        check(std::find(args.begin(),args.end(),"-nodefaults")!=args.end(), "implicit devices");
        check(std::find(args.begin(),args.end(),"-nic")!=args.end(), "network policy");
        check(take(runtime.stop("demo")).state==State::stopped, "graceful stop");
        check(powerdowns==0, "successful guest shutdown also pressed the power button");
        check(take(runtime.start("demo")).state==State::running, "restart");
        refuse_guest_shutdown=true;refuse_power_button=true;
        check(!runtime.stop("demo"), "failed graceful shutdown was reported as stopped");
        check(take(runtime.describe("demo")).state==State::running, "failed fallback terminated the guest");
        refuse_power_button=false;
        ignore_power_button=true;
        check(!runtime.stop("demo",false,std::chrono::milliseconds(0)), "ignored power button was reported as stopped");
        check(take(runtime.describe("demo")).state==State::running, "ignored power button terminated the guest");
        ignore_power_button=false;
        check(take(runtime.stop("demo")).state==State::stopped, "guest protocol failure did not try the power button");
        check(powerdowns==3, "shutdown fallback did not send the expected power-button requests");
        refuse_guest_shutdown=false;
        check(take(runtime.start("demo")).state==State::running, "restart after fallback");
        check(take(runtime.stop("demo",true)).state==State::stopped, "force stop");
        // A new build payload can only replace an existing slot on an owned,
        // confirmed stopped VM. Failed updates leave the original bytes intact.
        auto original_payload=root/"original.iso", replacement_payload=root/"replacement.iso";
        std::ofstream(original_payload) << "first job";
        std::ofstream(replacement_payload) << "second job";
        InstanceSpec disk_spec;
        disk_spec.id="windows-build";
        disk_spec.architecture=Architecture::x86_64;
        disk_spec.boot_mode=BootMode::disk;
        disk_spec.payload_iso=original_payload;
        auto disk_vm=take(runtime.create(disk_spec));
        IoModeChange mode_change(root / "state",backend);
        auto content=[](const fs::path& path) {
            std::ifstream file(path, std::ios::binary);
            return std::string(std::istreambuf_iterator<char>(file), {});
        };
        auto owned_payload=disk_vm.paths.directory/"payload_iso";
        check(!runtime.replace_payload("demo",replacement_payload), "accepted VM without payload slot");
        check(!runtime.replace_payload("windows-build",root/"missing.iso"), "accepted missing payload");
        auto empty_payload=root/"empty.iso";
        { std::ofstream empty(empty_payload); }
        check(!runtime.replace_payload("windows-build",empty_payload), "accepted empty payload");
#if defined(__unix__) || defined(__APPLE__)
        auto linked_payload=root/"linked.iso";
        fs::create_symlink(replacement_payload,linked_payload);
        check(!runtime.replace_payload("windows-build",linked_payload), "accepted linked payload");
#endif
        check(content(owned_payload)=="first job", "failed replacement changed payload");
        refuse_inspect=true;
        check(!runtime.replace_payload("windows-build",replacement_payload), "accepted unknown VM state");
        check(!mode_change.execute("windows-build",IoMode::direct), "changed I/O mode with unknown VM state");
        refuse_inspect=false;
        check(content(owned_payload)=="first job", "unknown state changed payload");
        check(take(runtime.start("windows-build")).state==State::running, "start payload fixture");
        check(!runtime.replace_payload("windows-build",replacement_payload), "replaced live payload");
        check(!mode_change.execute("windows-build",IoMode::direct), "changed I/O mode of a running VM");
        check(take(runtime.pause("windows-build")).state==State::paused, "pause I/O fixture");
        check(!mode_change.execute("windows-build",IoMode::direct), "changed I/O mode of a paused VM");
        check(take(runtime.resume("windows-build")).state==State::running, "resume I/O fixture");
        check(content(owned_payload)=="first job", "live replacement changed payload");
        check(take(runtime.stop("windows-build")).state==State::stopped, "graceful disk guest shutdown");
        check(powerdowns==4, "disk guest did not receive ACPI shutdown");
        auto manifest=disk_vm.paths.manifest;
        auto original_manifest=content(manifest);
        auto end=original_manifest.rfind('}');check(end!=std::string::npos,"invalid fixture manifest");
        original_manifest.insert(end,",\"future_metadata\":{\"keep\":true}");
        {std::ofstream out(manifest,std::ios::trunc);out<<original_manifest;check(bool(out),"fixture manifest update failed");}
        check(!mode_change.execute("windows-build",static_cast<IoMode>(99)),"invalid I/O mode accepted");
#if defined(__unix__) || defined(__APPLE__)
        const auto saved_manifest=manifest.parent_path()/"fixture-manifest.saved";
        fs::rename(manifest,saved_manifest);
        fs::create_symlink(saved_manifest,manifest);
        check(!mode_change.execute("windows-build",IoMode::direct),"linked manifest accepted for I/O policy change");
        fs::remove(manifest);fs::rename(saved_manifest,manifest);
#endif
        auto direct=take(mode_change.execute("windows-build",IoMode::direct));
        check(direct.uuid==disk_vm.uuid && direct.spec.direct_io && direct.state==State::stopped,
              "direct mode changed VM identity or state");
        check(content(manifest).find("future_metadata")!=std::string::npos,"unknown manifest metadata lost");
        check(take(runtime.describe("windows-build")).spec.direct_io,"direct mode did not persist");
        const auto aligned_payload=root/"aligned-payload.iso";
        const std::string aligned_bytes(8192,'P');
        {std::ofstream out(aligned_payload,std::ios::binary);out.write(aligned_bytes.data(),aligned_bytes.size());}
        check(take(runtime.replace_payload("windows-build",aligned_payload)).uuid==disk_vm.uuid,
              "direct-mode payload replacement changed identity");
        check(content(owned_payload)==aligned_bytes && content(aligned_payload)==aligned_bytes,
              "direct-mode payload replacement changed bytes or source");
        check(bool(runtime.replace_payload("windows-build",original_payload)) && content(owned_payload)=="first job",
              "unaligned direct-mode payload replacement did not fall back safely");
        auto buffered=take(mode_change.execute("windows-build",IoMode::buffered));
        check(buffered.uuid==disk_vm.uuid && !buffered.spec.direct_io && !take(runtime.describe("windows-build")).spec.direct_io,
              "buffered mode did not persist on the same stopped VM");
        check(content(manifest).find("future_metadata")!=std::string::npos && content(owned_payload)=="first job",
              "I/O policy change modified unrelated instance data");
        auto swapped=take(runtime.replace_payload("windows-build",replacement_payload));
        check(swapped.uuid==disk_vm.uuid && swapped.state==State::stopped, "replacement changed instance identity");
        check(content(owned_payload)=="second job", "new payload not installed");
        check(content(original_payload)=="first job" && content(replacement_payload)=="second job", "source payload changed");
        check(bool(runtime.remove("windows-build")), "remove payload fixture");
        const auto base_disk=root/"base.raw";
        {std::ofstream out(base_disk,std::ios::binary);out.seekp(1024*1024-1);out.put('X');}
        InstanceSpec base_spec{.id="direct-base",.kernel=kernel,.initramfs=initrd};
        base_spec.base_disk=base_disk;base_spec.direct_io=true;
        auto base_vm=take(runtime.create(base_spec));
        std::ifstream copied_disk(base_vm.paths.disk,std::ios::binary);
        copied_disk.seekg(1024*1024-1);char copied_byte=0;copied_disk.get(copied_byte);
        check(copied_byte=='X' && content(base_disk).back()=='X',"direct base copy changed source or bytes");
        check(bool(runtime.remove("direct-base")),"remove direct base fixture");
        // Creating a direct-I/O VM must copy both installer and job media
        // without changing their sources, while respecting the requested rate.
        // The small payload deliberately requires the ordinary fallback.
        const auto installer=root/"direct-installer.iso";
        const std::string installerBytes(2*1024*1024,'I');
        {std::ofstream out(installer,std::ios::binary);out.write(installerBytes.data(),installerBytes.size());}
        InstanceSpec installSpec;
        installSpec.id="direct-installer";
        installSpec.architecture=Architecture::x86_64;
        installSpec.boot_mode=BootMode::disk;
        installSpec.boot_iso=installer;
        installSpec.payload_iso=original_payload;
        installSpec.direct_io=true;
        installSpec.media_copy_mib_per_second=16;
        const auto copyStart=std::chrono::steady_clock::now();
        auto installVm=take(runtime.create(installSpec));
        const auto copyElapsed=std::chrono::steady_clock::now()-copyStart;
        check(copyElapsed>=std::chrono::milliseconds(100),"Installer copy ignored its media rate");
        check(content(installVm.spec.boot_iso)==installerBytes && content(installer)==installerBytes,
              "Installer copy changed source or destination bytes");
        check(content(installVm.spec.payload_iso)=="first job","Unaligned installer payload fallback failed");
        check(bool(runtime.remove("direct-installer")),"remove direct installer fixture");
        // Zero means no rate limit. The unaligned installer must still use
        // the original provider fallback, while the aligned payload remains
        // eligible for a direct copy in the same newly created instance.
        installSpec.id="unlimited-installer";
        installSpec.boot_iso=original_payload;
        installSpec.payload_iso=installer;
        installSpec.media_copy_mib_per_second=0;
        auto unlimitedVm=take(runtime.create(installSpec));
        check(content(unlimitedVm.spec.boot_iso)=="first job" && content(original_payload)=="first job",
              "Unlimited unaligned installer fallback failed");
        check(content(unlimitedVm.spec.payload_iso)==installerBytes && content(installer)==installerBytes,
              "Unlimited aligned payload copy changed bytes");
        check(bool(runtime.remove("unlimited-installer")),"remove unlimited installer fixture");
        take(runtime.create(InstanceSpec{.id="persist",.kernel=kernel,.initramfs=initrd}));
        auto removed=runtime.remove("demo"); check(bool(removed), "remove stopped");
        check(!fs::exists(created.paths.directory), "instance storage remains");
        check(fs::exists(kernel), "removed source kernel");
        check(!runtime.describe("demo"), "missing instance accepted");
        std::cout << "iiVirtualizer contracts passed\n";
        return 0;
    } catch(const std::exception& e) { std::cerr<<e.what()<<'\n'; return 1; }
}
