#!/bin/sh
# First boot of an isolated Debian build guest. The caller owns and verifies
# the DVD and tools before adding them to this private guest image. All writes
# below remain inside the guest; the DVD is mounted read-only.
set -eu
IIV_BASE=${IIV_BOOTSTRAP_ROOT:-/opt/iiv}
IIV_ROOT_DISK=${IIV_ROOT_DISK:-/dev/vda}
IIV_DVD_DEVICE=${IIV_DVD_DEVICE:-/dev/vdb}
IIV_AGENT_PORT=${IIV_AGENT_PORT:-/dev/virtio-ports/org.iisacc.agent}
IIV_CONSOLE=${IIV_CONSOLE:-/dev/ttyAMA0}
[ -c "$IIV_CONSOLE" ] || IIV_CONSOLE=/dev/ttyS0
IIV_WORK="$IIV_BASE/work"
IIV_PREFIX="$IIV_BASE/sdk"
IIV_AGENT_BUILD="$IIV_WORK/source/iiVirtualizer/src/builder/build"
IIV_AGENT="$IIV_AGENT_BUILD/iiv-build-agent"
mkdir -p "$IIV_WORK/build" "$IIV_BASE/dvd" "$IIV_BASE/tools/bin" "$IIV_BASE/tools/cmake"
exec > "$IIV_WORK/build/bootstrap.log" 2>&1
trap 'status=$?; if [ "$status" -ne 0 ]; then tail -100 "$IIV_WORK/build/bootstrap.log" > "$IIV_CONSOLE"; fi' EXIT
echo IIV_OFFLINE_BOOTSTRAP_START > "$IIV_CONSOLE"
export DEBIAN_FRONTEND=noninteractive
# A ready marker must never become durable ahead of the installed toolchain
# and worker. The guest owns both barriers; failure leaves no ready marker.
mark_ready() {
    sync
    touch "$IIV_BASE/ready"
    if ! sync; then
        rm -f "$IIV_BASE/ready"
        return 1
    fi
}
resize2fs "$IIV_ROOT_DISK"
# Generated job media use UDF so source filename case and long names survive
# macOS ISO creation. The official Debian DVD can instead provide ISO9660.
if ! mount -t udf -o ro "$IIV_DVD_DEVICE" "$IIV_BASE/dvd"; then
    mount -t iso9660 -o ro "$IIV_DVD_DEVICE" "$IIV_BASE/dvd"
fi
if [ -f "$IIV_BASE/ready" ]; then
    if [ ! -s "$IIV_AGENT" ] || [ ! -x "$IIV_AGENT" ]; then
        # A forced shutdown can leave a zero-length worker even when an old
        # readiness marker survived. Rebuild this owned target and its CMake
        # dependencies instead of attempting to execute an empty file.
        rm -f "$IIV_BASE/ready"
        export PATH="$IIV_BASE/tools/cmake/bin:$IIV_BASE/tools/bin:$PATH"
        export CMAKE_PREFIX_PATH="$IIV_PREFIX"
        cmake --build "$IIV_AGENT_BUILD" --target clean
        cmake --build "$IIV_AGENT_BUILD" --target iiv-build-agent --parallel 1
        if [ ! -s "$IIV_AGENT" ] || [ ! -x "$IIV_AGENT" ]; then
            echo 'The guest build agent repair did not produce an executable' >&2
            exit 1
        fi
        mark_ready
    fi
    if [ -f "$IIV_BASE/dvd/IIVJOB/stage.sh" ]; then
        # A generated, trusted job medium stages a unique workspace and
        # invokes the already installed worker with an argv manifest.
        export IIV_BOOTSTRAP_ROOT="$IIV_BASE" IIV_AGENT_PORT
        exec /bin/sh "$IIV_BASE/dvd/IIVJOB/stage.sh"
    fi
    if [ ! -d "$IIV_BASE/dvd/dists/trixie" ]; then
        echo 'The payload is neither a prepared job nor the Debian DVD' >&2
        exit 1
    fi
    exec "$IIV_AGENT" "$IIV_BASE/job.json" "$IIV_AGENT_PORT"
fi

# A previously verified DVD is the sole package source. apt's normal remote
# lists are explicitly excluded for both metadata refresh and installation.
printf 'deb [trusted=yes] file:%s trixie main\n' "$IIV_BASE/dvd" > "$IIV_BASE/dvd.sources.list"
apt-get -o Dir::Etc::sourcelist="$IIV_BASE/dvd.sources.list" -o Dir::Etc::sourceparts=- \
    -o Acquire::Languages=none update
# An interrupted earlier package transaction must be completed before apt can
# continue. If configuration needs dependencies, resolve them only from this
# same offline repository and require the subsequent configuration to succeed.
if ! dpkg --configure -a; then
    apt-get -o Dir::Etc::sourcelist="$IIV_BASE/dvd.sources.list" -o Dir::Etc::sourceparts=- \
        -o Acquire::Languages=none -f install -y --no-install-recommends
    dpkg --configure -a
fi
apt-get -o Dir::Etc::sourcelist="$IIV_BASE/dvd.sources.list" -o Dir::Etc::sourceparts=- \
    -o Acquire::Languages=none \
    install -y --no-install-recommends g++ python3

# CMake and Ninja are caller-supplied and SHA-256 checked before inclusion.
tar --no-same-owner -xzf "$IIV_BASE/cmake.tar.gz" -C "$IIV_BASE/tools/cmake" --strip-components=1
install -m 0755 "$IIV_BASE/ninja" "$IIV_BASE/tools/bin/ninja"
export PATH="$IIV_BASE/tools/cmake/bin:$IIV_BASE/tools/bin:$PATH"
export CMAKE_PREFIX_PATH="$IIV_PREFIX"
tar --no-same-owner -xzf "$IIV_BASE/sources.tar.gz" -C "$IIV_WORK"
cd "$IIV_WORK"

# Build trees belong to their respective projects. A single worker keeps the
# bootstrap's memory demand bounded; a failed step prevents the agent launch.
cmake -S source/iiSDKCore -B source/iiSDKCore/build -G Ninja \
    -DCMAKE_BUILD_TYPE=Release '-DCMAKE_CXX_FLAGS_RELEASE=-O0 -DNDEBUG' \
    -DCMAKE_POSITION_INDEPENDENT_CODE=ON -DBUILD_SHARED_LIBS=OFF -DBUILD_TESTING=OFF \
    -DIISDKCORE_BUILD_EXAMPLES=OFF -DCMAKE_INSTALL_PREFIX="$IIV_PREFIX"
cmake --build source/iiSDKCore/build --target install --parallel 1
echo IIV_OFFLINE_CORE_INSTALLED > "$IIV_CONSOLE"
cmake -S source/iiFileProvider/Native -B source/iiFileProvider/Native/build -G Ninja \
    -DCMAKE_BUILD_TYPE=Release '-DCMAKE_CXX_FLAGS_RELEASE=-O0 -DNDEBUG' \
    '-DCMAKE_C_FLAGS_RELEASE=-O0 -DNDEBUG' -DBUILD_SHARED_LIBS=ON -DBUILD_TESTING=OFF \
    -DIIFILEPROVIDER_USE_BUNDLED_SQLITE=ON -DCMAKE_INSTALL_PREFIX="$IIV_PREFIX"
cmake --build source/iiFileProvider/Native/build --target install --parallel 1
cmake -S source/iiSDKBuilder -B source/iiSDKBuilder/build -G Ninja \
    -DCMAKE_BUILD_TYPE=Release '-DCMAKE_CXX_FLAGS_RELEASE=-O0 -DNDEBUG' \
    -DBUILD_SHARED_LIBS=ON -DBUILD_TESTING=OFF \
    -DCMAKE_INSTALL_PREFIX="$IIV_PREFIX"
cmake --build source/iiSDKBuilder/build --target install --parallel 1
echo IIV_OFFLINE_BUILDER_INSTALLED > "$IIV_CONSOLE"
cmake -S source/iiVirtualizer/src/builder -B source/iiVirtualizer/src/builder/build -G Ninja \
    -DCMAKE_BUILD_TYPE=Release '-DCMAKE_CXX_FLAGS_RELEASE=-O0 -DNDEBUG' \
    -DIIJSON_SOURCE="$IIV_WORK/source/iiJson"
cmake --build source/iiVirtualizer/src/builder/build --parallel 1
mark_ready
echo IIV_OFFLINE_AGENT_READY > "$IIV_CONSOLE"
exec "$IIV_AGENT" "$IIV_BASE/job.json" "$IIV_AGENT_PORT"
