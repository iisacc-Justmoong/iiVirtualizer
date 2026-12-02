# 게스트 OS 안에서 iiSDK 앱 빌드

아래의 실제 실행 기록과 명령은 2026-10-28 이전의 호스트 직접 실행을 포함한 이력이다. 앞으로 VM을 시작하는 검증은 자원 제한이 있는 전용 Linux 컨테이너 안에서 QEMU TCG로 수행한다. 이력에 있는 호스트 경로와 HVF 명령을 그대로 실행하지 않는다. 컨테이너에는 테스트 전용 입력과 출력만 연결한다.

현재 Mac에서 Windows x86_64와 Linux 게스트를 부팅하고 각 OS의 네이티브 컴파일러로 iiSDKCore와 앱을 빌드한 뒤 산출물을 회수하는 실행 계층이다. 서로 다른 CPU를 `auto`로 요청하면 QEMU TCG를 선택한다. 같은 CPU의 기존 하드웨어 가속 정책은 유지한다. 명시적으로 선택한 하드웨어 가속기는 아키텍처가 다르면 오류로 거부한다.

## 부팅과 빌드의 분리

`InstanceSpec::boot_mode`의 기본값 `kernel`은 iiOS 및 Linux 직접 부팅을 유지한다. `disk`는 x86 q35의 BIOS·설치 디스크·OS 디스크 부팅을 사용한다. `--boot-iso`, `--payload-iso`와 선택적인 `--firmware`는 인스턴스 소유 복제본으로 보관한다. Windows 기본 드라이버로 설치할 수 있도록 `--disk-bus sata`와 `--graphics vga`를 제공한다. `--allow-reboot`는 설치 중 OS의 재부팅을 허용한다.

### Linux 직접 부팅의 데이터 매체 계약

직접 부팅하는 Linux 게스트에도 읽기 전용 `--payload-iso`를 하나 연결할 수 있다.
ARM64와 x86-64 모두 읽기 전용 virtio 블록 장치로 연결하며 커널·initramfs의 부팅
경로는 유지한다. Debian cloud 커널에는 USB 저장 장치가 없을 수 있으므로 직접 부팅의
데이터 매체가 USB 드라이버에 의존하지 않는다. 페이로드가 있는 정지된 인스턴스에서만 매체를 교체하고 인스턴스 UUID와
운영체제 디스크는 유지한다. 설치 부팅 매체와 펌웨어는 계속 디스크 부팅 전용이다.
매체 연결은 게스트의 마운트, 패키지 설치 또는 실제 빌드 성공을 뜻하지 않는다.
`tools/guest_build.py`는 Linux 인스턴스 생성 시에도 `--payload-iso`와 지정한
`--media-copy-rate`를 전달한다.
인스턴스 생성의 `--clone-media`는 macOS에서 설치·페이로드·펌웨어 파일을
독립적인 쓰기 시 복사본으로 먼저 복제한다. 복제가 불가능한 경우 선택한
`--media-copy-rate`로 일반 복사하며, 원본의 변경 시각 메타데이터가 바뀔 수 있다.
이 선택은 생성에만 적용하며 기존 인스턴스의 부팅 설정에는 저장하지 않는다.
Python의 `Virtualizer.create_linux`도 커널, initramfs, 선택적인 베이스 디스크와
페이로드를 명시적으로 받아 정지된 인스턴스를 만든다. `replace_payload`로 정지된
인스턴스의 기존 매체를 교체할 수 있으며 이 어댑터는 OS를 설치하거나 시작하지 않는다.
호스트 계약 테스트에서 두 아키텍처의 읽기 전용 장치 계획, 독립 복사와 정지 상태
교체를 확인했다. 이번 변경에 대한 실제 게스트 부팅과 ISO 마운트는 검증하지 않았다.

### 격리된 Debian의 오프라인 준비 계약

선택적인 오프라인 초기화는 사용자가 무결성을 확인한 Debian 13 DVD를 읽기 전용
virtio 페이로드로 연결하고, 그 DVD의 `trixie main` 패키지만 사용한다. 별도로
검증한 ARM64 CMake 압축 파일과 Ninja 실행 파일을 개인 디스크에 넣는다. 준비 도구는
두 도구의 명시적인 SHA-256과 필수 소스 묶음을 출력 생성 전에 검사한다. 이 모드에는
iiSDKCore, iiJson, iiFileProvider Native, iiSDKBuilder와 빌드 작업자의 소스가 필요하다.
게스트는 순서대로 Core, Native, Builder와 작업자를 빌드하고 개인 prefix에 설치한다.
초기 설치 빌드는 제한된 메모리와 TCG 실행 시간을 고려해 worker 하나와 최적화 수준
`-O0`을 사용한다. 이는 이후 사용자가 제출하는 앱의 빌드 설정을 고정하지 않는다.
DVD의 패키지는 미리 검증된 설치 이미지에 포함된 로컬 입력으로 신뢰하며 네트워크
저장소를 활성화하지 않는다. 도구 검증과 이미지 준비는 실제 게스트 부팅이나 패키지
설치 성공의 증거가 아니다.

오프라인 이미지 준비에는 다음 추가 인자를 사용한다. `NINJA_BINARY`는 ZIP에서 꺼낸
ARM64 실행 파일이며, 두 해시는 각 파일 자체의 SHA-256이다. 소스 묶음의
`sources.tar.gz`는 위에서 열거한 다섯 프로젝트를 `source/` 아래에 포함해야 한다.
생성한 인스턴스에는 별도로 검증한 Debian DVD를 `--payload-iso`로 연결한다.

```sh
python3 -B tools/prepare_linux_build_guest.py --image "$IIV_DEBIAN_IMAGE" \
  --payload "$IIV_OFFLINE_PAYLOAD" --output "$IIV_PRIVATE_IMAGE" --offline-dvd \
  --cmake-archive "$IIV_CMAKE_ARCHIVE" --cmake-sha256 "$IIV_CMAKE_SHA256" \
  --ninja-binary "$IIV_NINJA_BINARY" --ninja-sha256 "$IIV_NINJA_SHA256"
```

초기 작업의 명령과 산출물 경로는 게스트의 개인 설치 위치 `/opt/iiv/sdk`와
프로젝트별 `build/`를 기준으로 작성한다. 서비스는 네트워크 준비를 기다리지 않는다.

오프라인 부트스트랩은 모든 도구의 설치가 끝난 경우에만 준비 표식을 기록한다.
이후 정지한 VM의 페이로드를 새 Linux 작업 ISO로 교체해 다시 부팅하면, 기존 도구를
재설치하지 않고 작업별로 격리된 소스 사본과 argv 기반 작업 명세를 실행한다.
작업 ISO는 신뢰된 빌드 프로필의 입력이며 임의의 신뢰할 수 없는 코드를 안전하게
실행하는 샌드박스를 뜻하지 않는다. 작업 완료와 산출물 회수는 게스트의 실제 실행으로
검증해야 한다.

작업 명세에는 `steps`의 argv 배열과 제한 시간, 그리고 작업 디렉터리에서의 상대
경로인 `artifacts`를 넣는다. 도구는 소스를 동결하고 `IIVJOB` 매체와 고유한 게스트
작업 디렉터리를 만든다. 기존 빌드 결과와 심볼릭 링크는 소스 사본에서 제외한다.
작업 명령은 셸 문장으로 합치지 않는다.
작업 매체에는 UDF를 포함하고 게스트는 UDF를 먼저 마운트한다. UDF가 없는 Debian
DVD는 ISO9660으로 다시 시도한다. 이 구분은 macOS의 기본 ISO9660 이름 변환으로
`CMakeLists.txt` 등 소스 파일의 대소문자가 바뀌는 것을 막는다. 사용 중인 Linux
커널은 작업 매체를 위해 UDF 파일시스템을 제공해야 한다.

```sh
python3 -B tools/linux_build_job.py --source "$IIV_PROJECT" \
  --recipe "$IIV_JOB_RECIPE" --output "$IIV_JOB_OUTPUT"
iivirtualizer set-payload "$IIV_VM_ID" --root "$IIV_VM_ROOT" \
  --payload-iso "$IIV_JOB_OUTPUT/linux-job.iso"
```

매체 교체는 정지된 VM에만 허용한다. 새 작업은 다음 시작 시 실행하며 기존 첫 부팅
결과와 구분한다. 호스트 테스트는 작업 격리와 부트스트랩 분기만 확인했다.

Windows는 `--guest-channel serial`로 COM1을 빌드 작업자에 연결한다. Linux는 virtio 포트를 사용한다. iiOS의 Files·프로세스 게스트 프로토콜과 별개의 신뢰된 빌드 프로필이다. 빌드 VM에는 호스트 디렉터리를 쓰기 가능 공유하지 않는다.

Linux 작업에 `--verify-elf`로 선언한 산출물을 지정하면 완료 전에 64비트
리틀엔디언 ELF 헤더와 게스트 아키텍처의 머신 코드를 확인한다. 이 검사는 헤더의
형식과 대상만 확인하며 프로그램 실행이나 전체 파일 내용의 무결성을 대신하지 않는다.

## 구성 요소

- `src/builder/`: iiSDKCore Process로 argv 배열을 실행하는 C++23 작업자이다. 작업별 제한 시간, 실행 결과, 로그, 상대 경로 산출물을 전달한다. 외부 셸 명령문을 해석하지 않는다.
- `tools/prepare_build_payload.py`: SDK 작업 트리의 소스를 동결하여 Windows/Linux 빌드 작업과 도구 ISO를 만든다. 원본 SDK 빌드나 설치본을 수정하지 않는다.
- `tools/prepare_linux_build_guest.py`: 개인 Debian 이미지에 패키지 설치와 네이티브 빌드 부트스트랩을 추가한다.
- `tools/guest_build.py`: iiVirtualizer CLI로 VM을 생성·부팅하고 작업 ID와 OS/아키텍처, 단계 종료 코드, 산출물 크기를 확인한다. 선택한 출력 표식과 x86-64 PE 형식도 검사할 수 있으며 일시 정지·재개 확인 후 VM을 정지한다. 반복 작업의 현재 계약은 [Windows 빌드 작업 안내](windows-build-workflow.md)를 따른다.
- `example/guest-build/`: CMake 네이티브 빌드를 요구하는 iiSDKCore 앱이다. 실제 Runtime 작업자와 Concurrent/Future 연산을 실행해 5050을 확인한다.

호스트 빌드에서 작업자 옵션 `IIVIRTUALIZER_BUILD_BUILDER_AGENT`는 기본 활성화이며 iiSDKCore 0.20을 요구한다. 작업자를 제외한 기존 호스트 런타임만 필요하면 이 옵션을 `OFF`로 설정할 수 있으며 이때의 Core 최소 버전은 0.18이다.

Windows는 공식 Windows Server 평가판의 Server Core 설치와 별도 휴대용 Clang/LLVM-MinGW, CMake, Ninja를 사용한다. Windows PE는 OS 설치 단계로만 사용하며 실제 SDK·앱 컴파일은 설치된 Windows 안에서 수행한다. Linux는 Debian의 g++, CMake, Ninja를 게스트 안에 설치하여 사용한다. 부트스트랩 작업자 바이너리와 실제 게스트가 빌드하는 앱의 빌드 출처를 구분한다.

## 소스 동결과 실행

작업 디렉터리는 현재 체크아웃한 `iiVirtualizer` 루트이다. 현재 준비 도구가 생성하는 실행 입력과 VM 상태는 `resources/` 하위에 둔다. 같은 명령을 반복할 때에는 기존 결과를 지우지 않고 출력 경로와 인스턴스 ID를 새로 정한다. SDK 원본 대신 `source-manifest.json`으로 해시를 기록한 동결 소스를 게스트에 전달한다.

실행 입력과 VM 상태의 작업 경로 및 ARM64 UEFI 디스크 옵션은 [아키텍처별 게스트 안내](platform-guests.md)를 따른다. 아래의 `build/` 경로와 명령은 이전 호스트 직접 검증의 기록으로, 현재 경로와 격리 정책에 맞지 않으므로 그대로 실행하지 않는다.

Linux 준비에는 [Debian 부팅 가이드](guest-os-boot.md)의 이미지와 네이티브 `debugfs`가 필요하다. 다음은 동결 소스, Debian 빌드 이미지, 실행 결과를 분리했던 과거 명령 기록이다.

```sh
python3 -B tools/prepare_build_payload.py --sources-only \
  --output build/build-layer/linux-payload
python3 -B tools/prepare_linux_build_guest.py \
  --image build/os-boot/repro/debian-v2/image.json \
  --payload build/build-layer/linux-payload \
  --output build/build-layer/linux-image
python3 -B tools/guest_build.py --guest linux --id linux-build \
  --image build/build-layer/linux-image/image.json \
  --job build/build-layer/linux-payload/linux-job.json \
  --qemu resources/dependencies/qemu-11.1.2/build/qemu-system-aarch64 \
  --output build/build-layer/linux-result
```

Linux의 시스템 서비스는 첫 부팅에서 게스트 패키지 저장소에 접속하여 g++, CMake, Ninja를 설치한다. iiSDKCore와 빌드 작업자를 게스트 안에서 먼저 빌드한 다음 앱 작업을 시작한다. 해당 준비 과정도 `build/bootstrap.log` 산출물로 회수한다. 앱이 사용하는 SDK 설치 위치는 게스트 내부 `/opt/iiv/work/build/install`이다.

Windows에는 공식 [Windows Server 2025 평가판](https://www.microsoft.com/en-us/evalcenter/download-windows-server-2025)의 x86_64 ISO와 Windows용 도구 세 개가 필요하다. 현재 준비 도구는 세 도구 압축 파일을 `resources/build-layer/downloads/`에서 읽으며, 준비 스크립트에 고정한 SHA-256과 일치해야 한다.

- 파일: `llvm-mingw-20260922-ucrt-x86_64.zip`; 공식 배포처: [LLVM-MinGW 릴리스](https://github.com/mstorsjo/llvm-mingw/releases/tag/20260922); SHA-256: `e3ad77d117a4bea19a7a3b333341824d79a5a371004a10e25b8504e7b3047666`
- 파일: `cmake-3.31.8-windows-x86_64.zip`; 공식 배포처: [CMake 3.31.8](https://github.com/Kitware/CMake/releases/tag/v3.31.8); SHA-256: `81aa9964dbabd71fe02e7ec50472fd3ad56138c49944515ece9001efbff8d719`
- 파일: `ninja-win.zip`; 공식 배포처: [Ninja 1.12.1](https://github.com/ninja-build/ninja/releases/tag/v1.12.1); SHA-256: `f550fec705b6d6ff58f2db3c374c2277a37691678d6aba463adcbb129108467a`

설치를 시작하는 작업자는 미리 Windows 실행 파일로 부트스트랩한다. 2026-10 검증은 기존 Mac용 LLVM-MinGW 도구를 읽기 전용으로 사용하고, iiSDKCore 0.20의 별도 Windows 설치를 `build/build-layer/windows-core/install`에 만들었다. 이 설치본은 작업자 실행에만 사용했다. Windows가 앱에 링크할 iiSDKCore는 게스트 내부 `C:/iiv/work/build/install`에 새로 컴파일한다. `src/builder/`는 독립 CMake 프로젝트이며 `iiSDKCore_DIR`, `IIJSON_SOURCE`, Windows 크로스 컴파일러를 지정하여 작업자를 만들 수 있다. 다음 명령은 해당 검증의 과거 기록이다.

```sh
python3 -B tools/prepare_build_payload.py \
  --source-snapshot build/build-layer/linux-payload/windows/Payload/source \
  --agent build/build-layer/windows-bootstrap/build/iiv-build-agent.exe \
  --output build/build-layer/windows-payload
python3 -B tools/guest_build.py --guest windows --id win-build \
  --job build/build-layer/windows-payload/windows/Payload/job.json \
  --boot-iso build/build-layer/downloads/windows-server-2025.iso \
  --payload-iso build/build-layer/windows-payload/windows-payload.iso \
  --qemu build/qemu-display/build/qemu-system-x86_64 \
  --output build/build-layer/windows-result --timeout 7200 --expect-output IIV_GUEST_APP_OK --verify-pe build/app/iiv-guest-app.exe
```

무인 설치는 생성한 VM의 Disk 0만 초기화하며, 호스트 물리 디스크를 연결하지 않는다. Server Core 설치, 도구와 동결 소스 복사, 첫 관리자 로그인, 작업 스케줄러 등록·실행을 순서대로 진행한다. 설치 응답 파일에 생성한 시험용 관리자 암호가 있으므로 해당 VM의 개인 빌드 디렉터리를 공개 배포물에 포함하지 않는다. `iiVirtualizerBuild` 작업은 SYSTEM 계정으로 실행한다. 현재 시작 스크립트는 후속 작업 매체가 연결되어 있으면 그 작업을 실행하고, 없으면 최초 설치 작업을 실행한다.

시작 배치파일은 `example/guest-build/windows-*.cmd`에서 읽어 CRLF와 ASCII로 직렬화하고 게스트에 그대로 복사한다. 중첩된 `echo`와 리다이렉션으로 명령을 조립하지 않는다. 초기 실험에서 `2>&1` 뒤에 파일 추가 리다이렉션을 붙이면서 마지막 `1`이 파일 디스크립터로 소비되어 시작이 실패했기 때문이다. 회귀 검증은 준비된 시작 파일의 완전한 리다이렉션, CRLF, 등록 작업과 설치 응답 파일의 연결을 확인한다. 2026-10 Windows 검증에서는 배치파일을 수정하고 작업 스케줄러로 실행하여 네이티브 컴파일러와 Python의 정상 종료를 확인한 뒤 SDK 빌드를 이어갔다.

Windows에서는 LLVM-MinGW가 포함한 `python/bin/python3.exe`를 SDK 구조 검증에 사용한다. C++ 모듈 자동 스캔은 끄고 C++23 헤더 기반 앱을 빌드한다. TCG 검증 시간을 줄이기 위해 Core의 최적화 수준은 `-O0`으로 지정하며 앱은 Release로 빌드한다. Windows 네트워크는 연결하지 않는다.

## 실제 Linux 빌드 결과

2026-10-26 Apple M1 Max Mac에서 Debian 13 ARM64/HVF 게스트의 g++ 14.2.0으로 iiSDKCore 0.20을 빌드·설치하고, 예제 앱의 CTest 1개와 실제 실행을 통과했다. 앱 출력은 다음과 같다.

```text
IIV_GUEST_APP_OK os=Linux arch=aarch64 result=5050 nonce=40c6213ecd654b40a8bca3d893d6ae5f-linux
```

`build/build-layer/linux-result/`에는 게스트 빌드 로그, 부트스트랩 로그, JSON 이벤트, 각 CLI 명령, 산출물 해시와 최종 정지 상태가 있다. 앱은 ELF64 AArch64 실행 파일이며 필요한 `libiiSDKCoreObservation.so.0`과 함께 회수했다. 부팅부터 빌드·산출물 전송·일시 정지와 재개 검증까지 238.611초를 관측했다. 다운로드와 이미지 준비 시간은 포함하지 않는다.

## 실제 Windows 빌드 결과

2026-10-27 한국 시각에 같은 Mac의 Windows Server 2025 Standard Evaluation Core x86_64/TCG 게스트에서 Clang 23.1.2와 Python 3.14.5를 실행했다. Windows PE 설치 단계를 지나 설치된 OS의 관리자 로그인과 `IIV-WINBUILD` 컴퓨터 이름을 확인했다. SYSTEM 계정의 `iiVirtualizerBuild` 작업에서 iiSDKCore 0.20을 새로 빌드·설치하고 앱을 컴파일했다. SDK 경계 검사와 24개 번역 단위의 전처리·상속 정책 검사도 통과했다.

앱 CTest 1개가 통과했으며, 같은 실행 파일을 작업별 식별값과 함께 다시 실행했다.

```text
IIV_GUEST_APP_OK os=Windows arch=AMD64 result=5050 nonce=947712ab31b9459a8e18f46603b3ec58-win
```

회수한 `iiv-guest-app.exe`는 2,124,800바이트의 PE32+ x86-64 콘솔 실행 파일이며, `libiiSDKCoreObservation.dll`은 516,096바이트의 x86-64 DLL이다. 게스트의 8단계 작업이 모두 정상 종료하고, 호스트의 PE 머신 코드 검사와 산출물 수신 검사를 통과했다. 로그·이벤트·명령·해시는 `build/build-layer/windows-result/`에 보관한다. OS 설치, 최초 시작 스크립트 수정, SDK·앱 빌드와 회수, 일시 정지·재개 확인까지의 이번 실행 시간은 6,098.794초이다. 다운로드·미디어 준비·인스턴스 복제 시간은 제외하며 성능 벤치마크로 해석하지 않는다.

처음 사용한 설치 페이로드는 `windows-payload-v2.iso`이며 시작 배치파일 수정은 설치된 VM에 적용했다. 게스트의 `Get-FileHash`로 확인한 수정 파일 99바이트의 SHA-256은 `3a492e4555586709b398eeefe086e22409bd6c91b914ed2ee548cdc68d79f8c1`로 새 소스 템플릿과 일치했다. 수정된 준비 도구로 `windows-payload-v3.iso`도 생성했고, 이 ISO의 SHA-256은 `69591103e4754cf0ddbb575d898a2727f530dc3f71c92b390bd30e38b2cd8866`이다. 수정한 ISO로 Windows 전체를 다시 설치한 검증은 포함하지 않는다. 배치파일과 작업 등록·실행은 실제 설치된 Windows에서 확인했다.

## 전달 산출물과 검증 범위

통합 보고서는 `build/build-layer/verification.json`이다. 두 OS에 전달한 SDK·앱 동결 소스 260개 파일의 해시가 같으며, 회수한 모든 파일을 다시 해시하여 보고서와 대조했다. 네이티브 호스트 테스트는 17/17, 설치 패키지 소비자는 1/1, 각 게스트 앱 CTest는 1/1이다. 별도 설치된 작업자의 Process·바이너리 전송·실패·제한 시간 검증도 통과했다.

- Windows 묶음: `build/build-layer/artifacts/windows-x86_64.zip`
- Linux 묶음: `build/build-layer/artifacts/linux-aarch64.tar.gz`

각 묶음에는 실행 파일, 같은 폴더에 두어야 할 Observation 동적 라이브러리, 실행 안내가 있다. Linux 실행 파일의 실행 권한도 묶음에 포함한다. 검증한 앱은 Runtime 작업자와 Concurrent/Future를 사용하는 C++23 콘솔 앱이다. 현재 Apple Silicon Mac에서 Windows x86_64와 Debian ARM64의 빌드 계층을 실제로 확인한 결과이며, GUI 앱이나 모든 호스트·CPU 조합의 실행 검증을 뜻하지 않는다.

최종 상태는 두 VM 모두 `stopped`이다. Windows의 설치된 OS 디스크는 `build/gb/win-build/data.raw`, Linux의 빌드 디스크는 `build/gb/linux-build/data.raw`에 보존한다. 인스턴스 소유 UUID와 QMP 응답을 확인하고 `paused → running → running → stopped` 상태 전이를 기록했다. 설치 진단용으로 Mac에 읽기 전용 마운트했던 ISO는 해제했다.

## Windows 설치 진단용 QEMU

기본 헤드리스 엔진은 그대로 두고, pixman/VNC 진단 기능을 갖춘 별도 엔진을 만들 수 있다. 현재 검증에서는 Windows 설치 화면을 QMP로 캡처할 수 있도록 이 엔진을 사용한다.

```sh
python3 -B tools/bootstrap_qemu.py --with-display \
  --output resources/dependencies/qemu-display/build --targets x86_64
```

이 경로에는 `pixman-1` 개발 패키지가 필요하다. 이미 헤드리스 엔진으로 설정한 디렉터리를 `--with-display`로 조용히 재사용하지 않으며, 새 출력 경로를 요구한다. 기존 VM이 사용하는 엔진을 덮어쓰지 않는다.

빌드 작업자의 C++23 프로토콜은 `IIVB1` JSON 이벤트로 작업 ID를 바인딩한다. 로그와 산출물은 크기가 제한된 base64 청크로 전달한다. 수신 측은 허용한 상대 경로, 총 크기, 청크 오프셋과 모든 단계의 정상 종료를 확인한다. `--expect-output`과 `--verify-pe`를 지정한 경우에는 각각 출력 표식과 x86-64 PE 형식도 확인한다. 실패·시간 초과·경로 이탈은 성공 보고서 생성 전에 거부한다. OS 내부의 모든 컴파일 명령은 argv 배열이며, Windows 무인 설치의 고정된 부트스트랩 명령은 별도 설치 응답 파일에 둔다.
