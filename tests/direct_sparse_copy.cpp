#include "../src/Runtime/DirectSparseCopy.h"
#include <algorithm>
#include <chrono>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <stdexcept>
#include <string>
#include <system_error>
#include <vector>
#if defined(__unix__) || defined(__APPLE__)
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#endif

namespace fs=std::filesystem;
using ii::virtualizer::detail::DirectSparseCopyOutcome;
using ii::virtualizer::detail::tryDirectSparseCopy;

static void check(bool value,const char* message) {
    if(!value)throw std::runtime_error(message);
}

static std::vector<char> bytes(const fs::path& path) {
    std::ifstream input(path,std::ios::binary);
    return {std::istreambuf_iterator<char>(input),{}};
}

int main(int argc,char** argv) {
    try {
        check(argc==2,"A private resource workspace is required");
#if defined(__linux__)
        const fs::path root=fs::path(argv[1])/"direct-copy";
        fs::create_directory(root);
        const auto source=root/"source",target=root/"target";
        constexpr off_t size=8*1024*1024;
        int in=::open(source.c_str(),O_RDWR|O_CREAT|O_EXCL|O_CLOEXEC,0600);
        check(in>=0,"Cannot create source fixture");
        int out=::open(target.c_str(),O_RDWR|O_CREAT|O_EXCL|O_CLOEXEC,0600);
        check(out>=0,"Cannot create target fixture");
        check(::ftruncate(in,size)==0,"Cannot size source fixture");
        std::vector<char> block(4096,'a');
        check(::pwrite(in,block.data(),block.size(),4096)==static_cast<ssize_t>(block.size()),"Cannot write first extent");
        std::fill(block.begin(),block.end(),'z');
        check(::pwrite(in,block.data(),block.size(),size-4096)==static_cast<ssize_t>(block.size()),"Cannot write final extent");
        check(::fsync(in)==0,"Cannot sync source fixture");
        const auto original=bytes(source);
        const int sourceFlags=::fcntl(in,F_GETFL),targetFlags=::fcntl(out,F_GETFL);
        check(sourceFlags>=0 && targetFlags>=0,"Cannot inspect descriptor flags");
        check(::lseek(in,123,SEEK_SET)==123,"Cannot set source cursor");
        auto copied=tryDirectSparseCopy(in,out);
        check(bool(copied),"Direct sparse copy returned an error");
        check(::fcntl(in,F_GETFL)==sourceFlags && ::fcntl(out,F_GETFL)==targetFlags,
              "Direct sparse copy changed caller descriptor flags");
        check(::lseek(in,0,SEEK_CUR)==123,"Direct sparse copy changed caller source cursor");
        struct stat info{};check(::fstat(out,&info)==0,"Cannot inspect target");
        if(*copied==DirectSparseCopyOutcome::copied) {
            check(info.st_size==size,"Direct sparse copy changed logical size");
            check(bytes(target)==original,"Direct sparse copy changed bytes or holes");
            check(bytes(source)==original,"Direct sparse copy changed source");
            std::cout<<"Direct sparse copy completed and preserved the byte stream\n";
        } else {
            check(*copied==DirectSparseCopyOutcome::unavailable && info.st_size==0,
                  "Unavailable direct copy modified the target");
            std::cout<<"Direct sparse copy unavailable on this filesystem\n";
        }
        check(::ftruncate(out,1)==0,"Cannot prepare nonempty target");
        auto nonempty=tryDirectSparseCopy(in,out);
        check(!nonempty,"A nonempty destination was accepted");
        check(::fstat(out,&info)==0 && info.st_size==1,"Rejected destination changed");
        check(!tryDirectSparseCopy(-1,out),"An invalid source descriptor was accepted");
        ::close(in);::close(out);

        // A direct media copy must still honor the caller's explicit rate.
        // Use a dense fixture so sparse holes cannot make the time assertion
        // depend on how this filesystem reports its allocated extents.
        const auto denseSource=root/"dense-source",denseTarget=root/"dense-target";
        int denseIn=::open(denseSource.c_str(),O_RDWR|O_CREAT|O_EXCL|O_CLOEXEC,0600);
        int denseOut=::open(denseTarget.c_str(),O_RDWR|O_CREAT|O_EXCL|O_CLOEXEC,0600);
        check(denseIn>=0 && denseOut>=0,"Cannot create paced copy fixture");
        std::vector<char> denseBlock(1024*1024,'p');
        for(off_t offset=0;offset<2*1024*1024;offset+=denseBlock.size())
            check(::pwrite(denseIn,denseBlock.data(),denseBlock.size(),offset)==static_cast<ssize_t>(denseBlock.size()),
                  "Cannot write paced copy fixture");
        check(::fsync(denseIn)==0,"Cannot sync paced copy fixture");
        const auto start=std::chrono::steady_clock::now();
        auto paced=tryDirectSparseCopy(denseIn,denseOut,16);
        const auto elapsed=std::chrono::steady_clock::now()-start;
        check(bool(paced),"Paced direct copy returned an error");
        if(*paced==DirectSparseCopyOutcome::copied) {
            check(elapsed>=std::chrono::milliseconds(100),"Paced direct copy exceeded the requested rate");
            check(bytes(denseTarget)==bytes(denseSource),"Paced direct copy changed bytes");
        } else {
            check(::fstat(denseOut,&info)==0 && info.st_size==0,"Unavailable paced copy changed destination");
        }
        ::close(denseIn);::close(denseOut);
#else
        auto unsupported=tryDirectSparseCopy(-1,-1);
        check(unsupported && *unsupported==DirectSparseCopyOutcome::unavailable,
              "Unsupported hosts must use the existing copy path");
        auto unsupportedPaced=tryDirectSparseCopy(-1,-1,16);
        check(unsupportedPaced && *unsupportedPaced==DirectSparseCopyOutcome::unavailable,
              "Unsupported hosts must use the existing paced copy path");
#endif
        return 0;
    } catch(const std::exception& error) {
        std::cerr<<error.what()<<'\n';return 1;
    }
}
