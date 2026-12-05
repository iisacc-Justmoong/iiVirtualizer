#include <iiSDKCore/Process/Process.h>
#include <iiJson/Json.h>
#include <array>
#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cstddef>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <optional>
#include <set>
#include <stdexcept>
#include <thread>
#include <vector>
#if defined(_WIN32)
#if !defined(NOMINMAX)
#define NOMINMAX
#endif
#include <windows.h>
#else
#include <fcntl.h>
#include <poll.h>
#include <unistd.h>
#include <sys/utsname.h>
#endif

namespace fs=std::filesystem;
using Json=ii::json::Value;
const Json& field(const Json& v,std::string_view k) {auto p=v.find(k);if(!p)throw std::runtime_error("Missing job field: "+std::string(k));return p->get();}
std::string text(const Json& v,std::string_view k) {auto p=field(v,k).get<std::string>();if(!p)throw std::runtime_error("Expected job text");return p->get();}
std::uint64_t number(const Json& v,std::string_view k) {const auto& f=field(v,k);if(auto n=f.get<std::uint64_t>())return n->get();if(auto n=f.get<std::int64_t>();n&&n->get()>=0)return static_cast<std::uint64_t>(n->get());throw std::runtime_error("Expected nonnegative job integer");}
std::string b64(const void* raw,std::size_t size) {
    static constexpr char alphabet[]="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    const auto* p=static_cast<const unsigned char*>(raw);std::string out;out.reserve((size+2)/3*4);
    for(std::size_t i=0;i<size;i+=3) {auto n=std::min<std::size_t>(3,size-i);unsigned v=unsigned(p[i])<<16;if(n>1)v|=unsigned(p[i+1])<<8;if(n>2)v|=p[i+2];out+=alphabet[v>>18];out+=alphabet[(v>>12)&63];out+=n>1?alphabet[(v>>6)&63]:'=';out+=n>2?alphabet[v&63]:'=';}
    return out;
}
class Transport final {
public:
    explicit Transport(const fs::path& endpoint) {
        if(endpoint=="stdio")return;
#if defined(_WIN32)
        handle_=CreateFileW(endpoint.c_str(),GENERIC_READ|GENERIC_WRITE,0,nullptr,OPEN_EXISTING,0,nullptr);
        if(handle_==INVALID_HANDLE_VALUE)throw std::runtime_error("Open build UART failed");
        DCB dcb{};dcb.DCBlength=sizeof(dcb);if(!GetCommState(handle_,&dcb))throw std::runtime_error("Query UART failed");
        dcb.BaudRate=CBR_115200;dcb.ByteSize=8;dcb.Parity=NOPARITY;dcb.StopBits=ONESTOPBIT;dcb.fBinary=TRUE;
        dcb.fOutxCtsFlow=FALSE;dcb.fOutxDsrFlow=FALSE;dcb.fOutX=FALSE;dcb.fInX=FALSE;
        if(!SetCommState(handle_,&dcb))throw std::runtime_error("Configure UART failed");
#else
        // The trusted job may explicitly authorize a later shutdown request
        // on the same guest-owned channel; output-only jobs retain the same
        // event protocol and do not acquire a shutdown action implicitly.
        descriptor_=::open(endpoint.c_str(),O_RDWR|O_CLOEXEC);
        if(descriptor_<0)throw std::runtime_error("Open build channel failed");
#endif
    }
    ~Transport() {
#if defined(_WIN32)
        if(handle_!=INVALID_HANDLE_VALUE)CloseHandle(handle_);
#else
        if(descriptor_>=0)::close(descriptor_);
#endif
    }
    void send(const Json& value) {
        auto encoded=ii::json::stringify(value);if(!encoded)throw std::runtime_error(encoded.error().message);
        std::string line="IIVB1 "+*encoded+"\n";
        if(line.size()>32768)throw std::runtime_error("Build event exceeds bound");
        write(line);
    }
    // Wait for the exact authorized request. Before acknowledging, validate
    // the explicitly supplied working directory that the caller will use for
    // the shutdown command. The check is a snapshot, not a guarantee against
    // later path changes or command failure.
    void await_shutdown(const std::string& uuid,const fs::path& workspace) {
#if defined(_WIN32)
        if(handle_==INVALID_HANDLE_VALUE)throw std::runtime_error("Shutdown requires a guest channel");
        COMMTIMEOUTS timeouts{};
        if(!GetCommTimeouts(handle_,&timeouts))throw std::runtime_error("Query UART timeout failed");
        // A finite read wait allows the controller to reconnect after the
        // event stream. The UUID check below still grants all authority.
        timeouts.ReadIntervalTimeout=MAXDWORD;
        timeouts.ReadTotalTimeoutMultiplier=0;
        timeouts.ReadTotalTimeoutConstant=1000;
        if(!SetCommTimeouts(handle_,&timeouts))throw std::runtime_error("Configure UART timeout failed");
#else
        if(descriptor_<0)throw std::runtime_error("Shutdown requires a guest channel");
#endif
        std::string pending;bool discard=false;
        for(;;) {
#if defined(_WIN32)
            std::array<char,512> input{};DWORD count=0;
            if(!ReadFile(handle_,input.data(),static_cast<DWORD>(input.size()),&count,nullptr))
                throw std::runtime_error("Read build UART failed");
            if(count==0)continue;
#else
            pollfd ready{descriptor_,POLLIN,0};
            const auto status=::poll(&ready,1,1000);
            if(status<0) {if(errno==EINTR)continue;throw std::runtime_error("Poll build channel failed");}
            if(status==0)continue;
            if(ready.revents&POLLNVAL)throw std::runtime_error("Read build channel failed");
            if(!(ready.revents&POLLIN)) {std::this_thread::sleep_for(std::chrono::milliseconds(50));continue;}
            std::array<char,512> input{};const auto count=::read(descriptor_,input.data(),input.size());
            if(count<0) {
                if(errno==EINTR)continue;
                // Virtio serial may report a temporary I/O error while the
                // host changes from the result stream to the control client.
                if(errno==EAGAIN || errno==EIO) {std::this_thread::sleep_for(std::chrono::milliseconds(50));continue;}
                throw std::runtime_error("Read build channel failed");
            }
            if(count==0) {std::this_thread::sleep_for(std::chrono::milliseconds(50));continue;}
#endif
            for(std::size_t i=0;i<static_cast<std::size_t>(count);++i) {
                if(input[i]=='\n') {
                    if(!pending.empty()&&pending.back()=='\r')pending.pop_back();
                    if(!discard && pending=="IIV1 "+uuid+" shutdown") {
                        std::error_code error;
                        if(!fs::is_directory(workspace,error)) {
                            write("IIV1 "+uuid+" REJECTED\n");
                            throw std::runtime_error("Guest shutdown working directory is unavailable");
                        }
                        write("IIV1 "+uuid+" STOPPING\n");return;
                    }
                    pending.clear();discard=false;
                } else if(!discard) {
                    if(pending.size()>=4096) {pending.clear();discard=true;}
                    else pending.push_back(input[i]);
                }
            }
        }
    }
private:
    // The caller supplies the complete bounded protocol record. A successful
    // return means all bytes were handed to the explicitly opened channel.
    void write(std::string_view line) {
        std::string_view left=line;
        while(!left.empty()) {
#if defined(_WIN32)
            if(handle_==INVALID_HANDLE_VALUE) {std::cout<<left<<std::flush;break;}
            DWORD done=0;if(!WriteFile(handle_,left.data(),static_cast<DWORD>(left.size()),&done,nullptr)||!done)throw std::runtime_error("Write build UART failed");
#else
            if(descriptor_<0) {std::cout<<left<<std::flush;break;}
            auto done=::write(descriptor_,left.data(),left.size());if(done<0&&errno==EINTR)continue;if(done<=0)throw std::runtime_error("Write build channel failed");
#endif
            left.remove_prefix(static_cast<std::size_t>(done));
        }
    }
#if defined(_WIN32)
    HANDLE handle_=INVALID_HANDLE_VALUE;
#else
    int descriptor_=-1;
#endif
};

struct ShutdownSpec final {
    std::string uuid;
    std::vector<std::string> arguments;
    ii::process::EnvironmentPatch environment;
};

// A job is trusted input, but the shutdown authority is opt-in and bounded.
// The UUID is compared as an exact token before the supplied argv is run.
std::optional<ShutdownSpec> shutdown_spec(const Json& job) {
    const auto value=job.find("shutdown");if(!value)return std::nullopt;
    const auto object=value->get().get<Json::Object>();
    if(!object || object->get().size()<2 || object->get().size()>3 ||
       !object->get().contains("uuid") || !object->get().contains("argv") ||
       (object->get().size()==3 && !object->get().contains("environment")))
        throw std::runtime_error("Invalid shutdown fields");
    ShutdownSpec result;result.uuid=text(value->get(),"uuid");
    if(result.uuid.size()!=36)throw std::runtime_error("Invalid shutdown UUID");
    for(std::size_t i=0;i<result.uuid.size();++i) {
        const char c=result.uuid[i];const bool separator=i==8||i==13||i==18||i==23;
        if(separator ? c!='-' : !((c>='0'&&c<='9')||(c>='a'&&c<='f')))
            throw std::runtime_error("Invalid shutdown UUID");
    }
    auto arguments=field(value->get(),"argv").get<Json::Array>();
    if(!arguments || arguments->get().empty() || arguments->get().size()>16)
        throw std::runtime_error("Invalid shutdown argv");
    for(const auto& item:arguments->get()) {
        auto value=item.get<std::string>();
        if(!value || value->get().empty() || value->get().size()>4096 || value->get().find('\0')!=std::string::npos)
            throw std::runtime_error("Invalid shutdown argument");
        result.arguments.push_back(value->get());
    }
    if(!fs::path(result.arguments.front()).is_absolute())throw std::runtime_error("Shutdown executable must be absolute");
    if(const auto provided=value->get().find("environment")) {
        const auto environment=provided->get().get<Json::Object>();
        if(!environment || environment->get().size()>32)throw std::runtime_error("Invalid shutdown environment");
        std::set<std::string> names;
        for(const auto& [name,item]:environment->get()) {
            auto text=item.get<std::string>();std::string folded;
            if(name.empty() || name.size()>128 || !text || text->get().size()>4096 || text->get().find('\0')!=std::string::npos)
                throw std::runtime_error("Invalid shutdown environment entry");
            for(std::size_t i=0;i<name.size();++i) {
                const char c=name[i];const bool alpha=(c>='a'&&c<='z')||(c>='A'&&c<='Z');
                if(!(alpha||c=='_'||(i && c>='0'&&c<='9')))
                    throw std::runtime_error("Invalid shutdown environment name");
                folded.push_back(c>='A'&&c<='Z' ? static_cast<char>(c-'A'+'a') : c);
            }
            if(!names.insert(folded).second)throw std::runtime_error("Duplicate shutdown environment name");
            result.environment.emplace(name,text->get());
        }
    }
    return result;
}

// The command and working directory come from the trusted job. The guest
// supervisor owns execution and the finite wait; an accepted request alone is
// not proof that the operating system subsequently powered off.
void perform_shutdown(Transport& transport,const ShutdownSpec& spec,const fs::path& workspace) {
    transport.await_shutdown(spec.uuid,workspace);
    ii::process::Launch launch;launch.working_directory=workspace;launch.arguments=spec.arguments;
    launch.inherit_environment=false;launch.environment=spec.environment;launch.input=ii::process::Input::closed;
    launch.error=ii::process::ErrorOutput::merge_output;
    auto child=ii::process::Process::start(launch);if(!child)throw std::runtime_error(child.error().message);
    ii::process::CommunicationOptions options;options.deadline=ii::core::Deadline::after(std::chrono::seconds(30));
#if defined(_WIN32)
    // Windows child pipes are synchronous, so explicit polling is required.
    options.polling_interval=std::chrono::milliseconds(20);
#endif
    options.output_limit=4096;options.error_limit=4096;
    auto result=child->communicate({},options);
    if(!result)throw std::runtime_error("Guest shutdown communication failed: "+result.error().message);
    if(result->exit.reason!=ii::process::ExitReason::exited || result->exit.code!=0) {
        // Preserve bounded command diagnostics so a failed shutdown is not
        // mistaken for a channel or ACPI failure. The job explicitly supplied
        // the command; its output remains guest data, encoded for the event.
        throw std::runtime_error("Guest shutdown command failed: reason "+
            std::to_string(static_cast<int>(result->exit.reason))+" code "+std::to_string(result->exit.code)+
            " output(base64) "+b64(result->output.data(),result->output.size()));
    }
}
fs::path relative_file(const fs::path& root,const std::string& input) {
    fs::path path(input);if(path.empty()||path.is_absolute()||path.has_root_name())throw std::runtime_error("Artifact must be relative");
    for(const auto& part:path)if(part=="..")throw std::runtime_error("Artifact escapes build workspace");
    auto full=fs::weakly_canonical(root/path);auto base=fs::canonical(root);
    auto [a,b]=std::mismatch(base.begin(),base.end(),full.begin(),full.end());
    if(a!=base.end())throw std::runtime_error("Artifact link escapes build workspace");
    return full;
}
int main(int argc,char** argv) {
    std::unique_ptr<Transport> output;std::string identity;
    std::optional<ShutdownSpec> shutdown;fs::path workspace;
    bool shutdownAttempted=false;
    try {
        if(argc!=3)throw std::runtime_error("Usage: iiv-build-agent JOB.json CHANNEL|stdio");
        std::ifstream input(argv[1],std::ios::binary);std::string data((std::istreambuf_iterator<char>(input)),{});
        if(!input||data.size()>65536)throw std::runtime_error("Invalid or oversized build job");
        auto parsed=ii::json::parse(data);if(!parsed)throw std::runtime_error(parsed.error().message);
        const auto job=text(*parsed,"job");if(job.empty()||job.size()>64)throw std::runtime_error("Invalid job identity");identity=job;
        shutdown=shutdown_spec(*parsed);
        if(shutdown && std::string_view(argv[2])=="stdio")throw std::runtime_error("Shutdown requires a guest channel");
        workspace=text(*parsed,"workspace");fs::create_directories(workspace);
        output=std::make_unique<Transport>(argv[2]);auto& transport=*output;
        auto send=[&](std::string kind,Json::Object values={}) {values.emplace("job",Json(job));values.emplace("kind",Json(std::move(kind)));transport.send(Json(std::move(values)));};
#if defined(_WIN32)
        SYSTEM_INFO system{};GetNativeSystemInfo(&system);
        std::string os="windows",arch=system.wProcessorArchitecture==PROCESSOR_ARCHITECTURE_AMD64?"x86_64":system.wProcessorArchitecture==PROCESSOR_ARCHITECTURE_ARM64?"aarch64":"other";
#else
        utsname system{};if(::uname(&system)!=0)throw std::runtime_error("Query guest OS failed");
        std::string os=system.sysname,arch=system.machine;
#endif
        send("started",{{"os",Json(os)},{"architecture",Json(arch)},{"workspace",Json(workspace.string())}});
        const auto steps=field(*parsed,"steps").get<Json::Array>();if(!steps||steps->get().size()>32)throw std::runtime_error("Invalid step count");
        unsigned index=0;
        for(const auto& step:steps->get()) {
            ii::process::Launch launch;launch.working_directory=workspace;
            if(step.find("cwd"))launch.working_directory=relative_file(workspace,text(step,"cwd"));
            auto args=field(step,"argv").get<Json::Array>();if(!args||args->get().empty()||args->get().size()>256)throw std::runtime_error("Invalid build argv");
            for(const auto& arg:args->get()) {auto value=arg.get<std::string>();if(!value)throw std::runtime_error("Invalid build argument");launch.arguments.push_back(value->get());}
            if(step.find("path"))launch.environment["PATH"]=text(step,"path");
            launch.input=ii::process::Input::closed;launch.error=ii::process::ErrorOutput::merge_output;
            // One software-emulated compiler step can exceed an hour. This
            // bounded deadline matches the host's job-recipe validation.
            constexpr std::uint64_t maximum_step_ms=24ULL*60*60*1000;
            const auto deadline=number(step,"timeout_ms");if(!deadline||deadline>maximum_step_ms)throw std::runtime_error("Invalid step deadline");
            send("step",{{"index",Json(index)},{"executable",Json(launch.arguments.front())}});
            auto child=ii::process::Process::start(launch);
            if(!child)throw std::runtime_error(child.error().message);
            ii::process::CommunicationOptions options;options.deadline=ii::core::Deadline::after(std::chrono::milliseconds(deadline));
#if defined(_WIN32)
            // iiSDKCore's Windows child pipes are non-overlapped. Explicitly
            // authorize bounded readiness polling so streamed output and the
            // deadline work there; POSIX keeps its event-driven wait.
            options.polling_interval=std::chrono::milliseconds(20);
#endif
            options.output_limit=65536;options.error_limit=65536;
            options.receive=[&](ii::process::Stream,ii::core::ByteView bytes) {
                while(!bytes.empty()) {auto count=std::min<std::size_t>(8192,bytes.size());send("log",{{"index",Json(index)},{"data",Json(b64(bytes.data(),count))}});bytes=bytes.subspan(count);}
            };
            auto result=child->communicate({},options);
            if(!result)throw std::runtime_error(result.error().message);
            send("exit",{{"index",Json(index)},{"code",Json(result->exit.code)},{"reason",Json(static_cast<int>(result->exit.reason))}});
            if(result->exit.reason!=ii::process::ExitReason::exited||result->exit.code!=0) {
                send("failed",{{"step",Json(index)}});
                if(shutdown) {shutdownAttempted=true;perform_shutdown(transport,*shutdown,workspace);}
                return 1;
            }
            ++index;
        }
        auto artifacts=field(*parsed,"artifacts").get<Json::Array>();if(!artifacts||artifacts->get().size()>64)throw std::runtime_error("Invalid artifact count");
        for(const auto& artifact:artifacts->get()) {
            auto name=artifact.get<std::string>();if(!name)throw std::runtime_error("Invalid artifact name");
            auto path=relative_file(workspace,name->get());if(!fs::is_regular_file(path)||fs::file_size(path)>32*1024*1024)throw std::runtime_error("Invalid artifact file");
            std::ifstream file(path,std::ios::binary);std::array<char,8192> bytes{};std::uint64_t offset=0;
            send("artifact",{{"path",Json(name->get())},{"size",Json(fs::file_size(path))}});
            while(file) {file.read(bytes.data(),bytes.size());auto count=static_cast<std::size_t>(file.gcount());if(!count)break;send("chunk",{{"path",Json(name->get())},{"offset",Json(offset)},{"data",Json(b64(bytes.data(),count))}});offset+=count;}
            send("artifact-end",{{"path",Json(name->get())},{"size",Json(offset)}});
        }
        send("complete",{{"steps",Json(index)}});
        // Keep the OS alive for independent QMP lifecycle verification. The
        // controller owns VM termination; no host filesystem is mounted here.
        if(argc==3&&std::string_view(argv[2])!="stdio") {
            if(shutdown) {shutdownAttempted=true;perform_shutdown(transport,*shutdown,workspace);return 0;}
            for(;;)std::this_thread::sleep_for(std::chrono::seconds(1));
        }
        return 0;
    }catch(const std::exception& error) {
        if(output)try {output->send(Json(Json::Object{{"job",Json(identity)},{"kind",Json("error")},{"message",Json(error.what())}}));}catch(...) {}
        // A malformed artifact or other job error still leaves the guest
        // running until its owner requests the explicitly authorized stop.
        if(output && shutdown && !shutdownAttempted)try {perform_shutdown(*output,*shutdown,workspace);}catch(...) {}
        std::cerr<<"iiv-build-agent: "<<error.what()<<'\n';return 2;
    }
}
