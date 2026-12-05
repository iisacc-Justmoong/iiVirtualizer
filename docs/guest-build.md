# 게스트 OS 안에서 iiSDK 앱 빌드

아래의 실제 실행 기록과 명령은 2026-10-28 이전의 호스트 직접 실행을 포함한 이력이다. 앞으로 VM을 시작하는 검증은 자원 제한이 있는 전용 Linux 컨테이너 안에서 QEMU TCG로 수행한다. 이력에 있는 호스트 경로와 HVF 명령을 그대로 실행하지 않는다. 컨테이너에는 테스트 전용 입력과 출력만 연결한다.

현재 Mac에서 Windows x86_64와 Linux 게스트를 부팅하고 각 OS의 네이티브 컴파일러로 iiSDKCore와 앱을 빌드한 뒤 산출물을 회수하는 실행 계층이다. 서로 다른 CPU를 `auto`로 요청하면 QEMU TCG를 선택한다. 같은 CPU의 기존 하드웨어 가속 정책은 유지한다. 명시적으로 선택한 하드웨어 가속기는 아키텍처가 다르면 오류로 거부한다.

2026-12-03의 격리된 Windows Server 2022 시험에서는 게스트 작업자가 첫 컴파일러
명령을 시작했지만, Windows의 비중첩 프로세스 파이프에 필요한 명시적 폴링 간격이
없어 실패했다. 빌드 작업자는 Windows에서만 20 ms 간격을 전달하도록 수정했다.
Linux와 macOS의 이벤트 기반 대기는 유지한다. 이 수정의 실제 Windows 게스트
재검증과 전체 빌드 결과는 별도로 확인해야 한다.

## 부팅과 빌드의 분리

`InstanceSpec::boot_mode`의 기본값 `kernel`은 iiOS 및 Linux 직접 부팅을 유지한다. `disk`는 x86 q35의 BIOS·설치 디스크·OS 디스크 부팅을 사용한다. `--boot-iso`, `--payload-iso`와 선택적인 `--firmware`는 인스턴스 소유 복제본으로 보관한다. Windows 기본 드라이버로 설치할 수 있도록 `--disk-bus sata`와 `--graphics vga`를 제공한다. `--allow-reboot`는 설치 중 OS의 재부팅을 허용한다.

### Linux 직접 부팅의 데이터 매체 계약

직접 부팅하는 Linux 게스트에도 읽기 전용 `--payload-iso`를 하나 연결할 수 있다.
ARM64와 x86-64 모두 읽기 전용 virtio 블록 장치로 연결하며 커널·initramfs의 부팅
경로는 유지한다. Debian cloud 커널에는 USB 저장 장치가 없을 수 있으므로 직접 부팅의
데이터 매체가 USB 드라이버에 의존하지 않는다. 페이로드가 있는 정지된 인스턴스에서만 매체를 교체하고 인스턴스 UUID와
운영체제 디스크는 유지한다. 설치 부팅 매체와 펌웨어는 계속 디스크 부팅 전용이다.
설치 ISO 없이 virtio 디스크로 부팅하는 ARM64 게스트도 데이터 매체를 읽기 전용
virtio 블록 장치로 연결한다. 설치 ISO가 있는 기존 ARM 프로필은 USB 광학 매체
구성을 유지한다. 2026-12-03 Debian cloud 시험에서 해당 커널의 USB 지원이 꺼져
기존 USB 데이터 매체를 인식하지 못한 결과를 확인했고, 새 계획의 실제 게스트
재검증은 진행 중이다.
매체 연결은 게스트의 마운트, 패키지 설치 또는 실제 빌드 성공을 뜻하지 않는다.
직접 부팅 게스트의 정상 정지는 먼저 iiOS 게스트 종료 프로토콜을 요청한다. 해당
프로토콜을 사용할 수 없으면 가상 전원 버튼을 요청하고, 어느 경로에서든 VM이
실제로 정지했는지 별도로 확인한다. 게스트가 전원 버튼을 지원하지 않거나 종료하지
않으면 시간 초과로 실패하며 자동 강제 종료로 바꾸지 않는다. 디스크 부팅 게스트는
기존처럼 전원 버튼을 먼저 사용한다.
`tools/guest_build.py`는 Linux 인스턴스 생성 시에도 `--payload-iso`와 지정한
`--media-copy-rate`를 전달한다.
신규 Linux와 Windows VM의 `--cpus`, `--memory-mib`, `--disk-mib`는 각각
인스턴스 생성에 전달한다. 생략하면 Linux는 기존 3 vCPU·3,072 MiB 메모리·
16,384 MiB 디스크를, Windows는 기존 2 vCPU·4,096 MiB 메모리·49,152 MiB
디스크를 사용한다. `--reuse`에서는 저장된 인스턴스의 자원을 변경하지 않으며,
자원 인자를 명시했다면 저장된 값과 일치하지 않을 때 VM 시작 전에 거부한다.
Windows 작업 매체는 작업 ID마다 새 게스트 디렉터리를 만들며 기존 디렉터리를
덮어쓰지 않는다. 따라서 VM을 재사용할 때도 매번 새 작업 ID와 ISO를 준비한다.
이미 사용한 작업 ID를 제출하면 게스트 스테이징이 이벤트를 보내지 않고 종료할 수
있으며, 현재 실행기는 이를 미리 감지하지 못해 작업 시간 제한까지 기다릴 수 있다.
명시한 CPU·메모리는 생성된 QEMU 계획에서도 확인하고 페이로드 교체 뒤에는
반환된 자원 값을 다시 확인한다. 이는 각 시점의 일치 검사이며 별도 실행 사이의
인스턴스 잠금을 보유하지 않으므로 외부에서 동시 수정하지 않도록 조정해야 한다.
`--require-resource-match`는 재사용과 명시적 게스트 메모리를 함께 요구한다.
이 옵션을 모르는 이전 실행기는 인자 처리 단계에서 실패하므로 호출자가 새
자원 검사 없이 이전 실행기를 사용한 것을 성공으로 오인하지 않는다.
빌드 로그는 기존 32 MiB 한도를 유지하면서 수신 즉시 출력 파일에 기록한다.
필수 출력 표식은 UTF-8 문자와 표식이 서로 다른 이벤트에 걸쳐도 검사하며,
로그 기록 실패 시 이미 시작한 소유 VM의 정리 절차를 실행한다.
이 변경의 Python 계약 검사는 모의 실행기로 통과했다. 4 MiB 합성 로그에서 Python
추적 할당 최고치는 변경 전 약 16.8 MiB, 변경 후 약 0.61 MiB였다. 이 수치는
실행기 로그 처리만의 결과이며 VM 전체 사용량이 아니다. 새 실행기는 해시를 확인해
전용 Linux 시험 컨테이너에 배포하고 모의 실행기 회귀 검사를 통과했다.
오프라인 게스트가 필요한 작업은 `--offline-guest`를 명시한다. 이 옵션은 새 Linux
VM에 네트워크 장치를 추가하지 않으며, 재사용할 VM의 네트워크 설정과 QEMU 계획도
시작 전에 확인한다. QEMU 기본 장치가 켜져 있거나 NIC 백엔드가 있거나 장치 종류가
현재 런타임의 비네트워크 목록에 속하지 않으면 실행을 거부한다. 기존 Linux 작업의
기본 네트워크 동작은 유지한다. 이 검사는 컨테이너의 네트워크 격리와 별개다.
선택적 `--container-memory-limit-mib`는 게스트 시작 전 cgroup v2의 `memory.max`가
유한하고 지정한 상한 이하며 게스트 메모리보다 512 MiB 이상 큰지 확인한다.
같은 옵션은 `memory.swap.max`가 0이어야 하며 두 제한 파일의 누락·무제한·잘못된
값을 거부한다. 이는 명시한 컨테이너 자원 조건의 검사이며 네트워크·마운트·capability
검사나 호스트 메모리 감시를 대체하지 않는다. 옵션을 지정하지 않은 기존 호출의
컨테이너 메모리 판정은 유지한다.
정지된 실제 Linux·Windows 인스턴스의 계획을 읽기 전용으로 확인하고, 생성·재사용의
거부 조건은 모의 프로세스로 검사했다. 변경 후 iiSDKBuilder 빌드와 전체 자동 검사에서
42개가 통과했고, 전용 컨테이너가 필요한 TPM·감시기 검사 두 개는 건너뛰었다.
새 옵션을 적용한 실제 게스트 부팅은 아직 검증하지 않았다.
인스턴스 생성의 `--clone-media`는 macOS에서 설치·페이로드·펌웨어 파일을
독립적인 쓰기 시 복사본으로 먼저 복제한다. 복제가 불가능한 경우 선택한
`--media-copy-rate`로 일반 복사하며, 원본의 변경 시각 메타데이터가 바뀔 수 있다.
복사 속도 제한은 청크마다 읽기·쓰기와 동기화에 걸린 시간을 포함해 적용한다.
해당 작업만으로 이미 최소 시간이 지났다면 고정 지연을 추가하지 않는다. 한 청크의
대기 시간은 다음 청크에 적립하지 않으며 파일시스템이나 cgroup이 더 느릴 수 있다.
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
이전 종료로 `dpkg` 설정이 중단된 경우 오프라인 저장소만 사용해 설정과 필요한
의존성을 복구한 뒤 설치를 계속한다. 복구가 실패하면 빌드와 작업자를 시작하지 않는다.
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

오프라인 부트스트랩은 모든 도구의 설치가 끝난 뒤 게스트 파일시스템을 동기화하고
준비 표식을 기록한 다음 한 번 더 동기화한다. 어느 동기화가 실패해도 준비 표식을
남기지 않고 작업자를 시작하지 않는다. 강제 종료 뒤 표식은 남았지만 작업자 실행
파일이 없거나 비어 있으면 표식을 제거하고 해당 CMake 빌드 트리의 작업자와 의존성을
다시 빌드한 후 같은 절차로 표식을 복구한다. 이 검사는 비어 있지 않은 파일의 모든
손상이나 외부 하드웨어의 저장 보장을 검증하지는 않는다.
이후 정지한 VM의 페이로드를 새 Linux 작업 ISO로 교체해 다시 부팅하면, 기존 도구를
재설치하지 않고 작업별로 격리된 소스 사본과 argv 기반 작업 명세를 실행한다.
작업 ISO는 신뢰된 빌드 프로필의 입력이며 임의의 신뢰할 수 없는 코드를 안전하게
실행하는 샌드박스를 뜻하지 않는다. 작업 완료와 산출물 회수는 게스트의 실제 실행으로
검증해야 한다.

작업 명세에는 `steps`의 argv 배열과 제한 시간, 그리고 작업 디렉터리에서의 상대
경로인 `artifacts`를 넣는다. 도구는 소스를 동결하고 `IIVJOB` 매체와 고유한 게스트
작업 디렉터리를 만든다. 기존 빌드 결과와 심볼릭 링크는 소스 사본에서 제외한다.
작업 명령은 셸 문장으로 합치지 않는다.

Linux와 Windows 작업은 선택적으로 `shutdown` 객체에 해당 VM의 `uuid`와 게스트 내부 종료
프로그램의 `argv`를 명시할 수 있다. 작업자는 결과 전송 뒤 기존 채널에서 일치하는
`IIV1 <uuid> shutdown` 요청만 수락하고 확인 응답을 보낸 후 지정된 argv를 실행한다.
종료 프로그램은 부모 환경변수를 상속하지 않는다. 필요한 환경변수는 선택적인
`environment` 객체에 이름과 값을 명시하며, 허용한 이름 형식·크기 및 대소문자를
무시한 중복을 검사한다. 다른 UUID나 명령은 종료 권한이
없으며 이 기능은 신뢰된 작업 명세와 게스트 채널의
권한 경계를 전제로 한다. `stdio` 시험과 `shutdown`이 없는 기존 작업은 이전 동작을
유지한다. Windows 작업 생성기는 `--shutdown`으로 UUID와 종료 argv가 들어 있는
JSON 파일을 명시적으로 받는다. Windows 실행기는 VM을 시작하기 전에 작업 UUID를
저장된 VM UUID와 대조하며, 기존 이벤트 채널이 닫힌 뒤 같은 직렬 채널에서 일치하는
`STOPPING` 응답만 받는다. 요청을 수락했다는 응답은 종료 성공의 증거가 아니므로
호스트는 VM이 실제로 정지했는지 별도로 확인하고 강제 종료 여부를 기록한다.
`--guest-shutdown-grace-seconds`는 확인 응답 뒤 가상 전원 버튼을 누르기 전에
동일 UUID의 VM이 스스로 정지하는지 제한된 시간 동안 관찰한다. 이 별도 관측 결과는
`guest_shutdown_without_power_button`에 기록한다.
게스트 종료 프로그램이 실패하면 작업자는 제한된 출력과 종료 사유·코드를 진단에
남긴다. 실행기에 `--no-force-stop`을 지정하면 정상 정지가 확인되지 않았을 때
강제 정지를 보내지 않고 `stop-unconfirmed.json`에 관측 상태를 남긴다. 이 경우
호출자는 계속 실행 중일 수 있는 자신 소유 VM을 직접 관리해야 한다.
종료 기능은 갱신된 게스트 작업자가 필요하며, 미갱신 Windows 작업에는 기존 가상
전원 버튼 경로가 유지된다. Windows UART 경로의 실제 게스트 검증은 별도 작업
결과를 확인해야 한다.
후속 Linux·Windows 작업 명세의 단계별 `timeout_ms`는 1부터 86,400,000까지
허용한다. 느린 TCG 빌드를 위해 한 시간보다 긴 제한을 명시할 수 있지만 무제한
실행은 허용하지 않는다. 호스트 작업 생성기와 게스트 작업자 모두 같은 상한을
검사한다. 이 계약은 새 작업 명세와 새로 빌드한 작업자에 적용된다. 기존 게스트에
설치된 이전 작업자는 그대로 남으므로 긴 제한의 작업을 보내기 전에 작업자를 갱신해야
한다. 최초 부트스트랩 페이로드 생성기의 `--build-timeout-ms` 상한은 여전히 한
시간이다. 호스트 회귀 검사로 새 경계·실패 처리를 확인했으며 실제 게스트의 장시간
빌드는 아직 검증하지 않았다.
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

수신기는 이벤트 원문을 순서대로 `events.jsonl`에 스트리밍한다. 각 행은 다음
이벤트를 받기 전에 기록하며 작업이 실패해도 이미 기록된 행을 보존한다. 산출물
청크를 포함한 전체 이벤트를 메모리에 누적하지 않는다. 로그의 기존 32 MiB 제한,
산출물 검증과 강제 종료를 포함한 정리 계약은 그대로 유지한다. 이 기록 방식은
QEMU 게스트 메모리나 호스트 전체 메모리의 상한을 뜻하지 않는다.
로그와 산출물 청크를 받는 동안 진행 상태 파일은 최대 5초 간격으로 갱신하고,
단계·산출물의 시작과 완료 같은 상태 전이는 즉시 기록한다. 원본 스트림과 이벤트
저널에는 각 청크가 순서대로 기록되며 기존 이벤트 크기·작업 시간 제한을 따른다.
Windows PE 아키텍처 검사는 파일 전체를 메모리에 읽지 않고 DOS 헤더와 PE 서명·
머신 필드만 읽는다. 이 검사는 파일 전체의 실행 가능성을 보증하지 않는다.
실행기는 같은 `tools/`의 `windows_native_proof.py` 판독기를 사용하므로 일부
도구만 별도로 전달하는 경우 이 파일도 함께 제공해야 한다.

가짜 소켓을 사용한 자동 검사에서 4 MiB 산출물을 512개 청크로 전달했다.
Python 할당 추적의 최고치는 약 1.5 MiB였고, 6초 경과를 모의한 동안 진행 파일은
5회 갱신됐다. 이전 구현은 같은 청크에 대해 진행 파일을 516회 갱신했다.
이 검사는 전송 계약과 검사 프로세스의 Python 할당에 관한 증거이며 VM 전체나
macOS 물리 메모리의 절감량은 측정하지 않았다.

## 게스트의 빈 페이지 보고

QEMU 실행 정책 `QemuMemoryOptions::free_page_reporting`을 선택하면 실행 계획 끝에
`virtio-balloon-pci,free-page-reporting=on`을 한 번 추가한다. 기존 C++ 실행 정책과
함수는 기본적으로 장치를 추가하지 않으며, 새 오버로드를 통해 정책을 명시한다.
CLI의 `--free-page-reporting`, Python `Virtualizer(..., free_page_reporting=True)`,
게이트웨이 런타임의 `free_page_reporting`은 같은 실행 정책이다. 이 값은 인스턴스
설정에 저장되지 않으므로 계획과 시작에 같은 값을 전달해야 한다.

이 장치는 게스트가 사용하지 않는 페이지를 보고하도록 요청하며, 게스트 메모리
상한을 바꾸거나 호스트 메모리 여유율로 시작·중단하지 않는다. QEMU의 해당 장치
속성과 게스트 드라이버 지원이 필요하다. 지원하지 않는 게스트에서 회수나 성능
개선을 보장하지 않으며, 별도 가상화 호스트에 중첩된 경우 바깥 호스트로 메모리가
돌아오는지도 별도 검증해야 한다. 격리 빌드 실행기는 옵션을 요청했을 때 오프라인
계획에 해당 장치가 정확히 한 번 있는지 검사한다.

2026-12-04의 격리 Linux 합성 게스트 실험에서는 장치를 시험용 래퍼로 추가했고,
게스트가 페이지 보고 기능을 협상한 것을 확인했다. 게스트가 512 MiB를 해제한 뒤
약 0.74초에서 10.75초 사이 QEMU RSS가 정확히 512 MiB 줄었다. 같은 실험에서
바깥 macOS VZ 프로세스의 개별 메모리 표본은 줄지 않았다. 단일 합성 실행이므로
실제 iiSDK 빌드나 VirtualBox 비교 결과는 아니며, 호스트 압력 상황의 회수 가능성을
판정하지 않는다. 게스트는 정상 종료됐으나 바깥 호스트 정리에는 강제 정지 요청이 필요했다.

## 빌드 출력 파일의 선택적 기록 회수

격리 빌드 실행기의 `--stream-writeback`은 Linux에서 선택할 수 있는 출력 파일
캐시 정책이다. 생략하면 기존 버퍼 쓰기 동작을 유지한다. 이 옵션은 원본 스트림,
이벤트 저널, 빌드 로그 및 각 산출물의 바이트와 이벤트 순서를 변경하지 않는다.
완료된 구간의 쓰기를 시작하고 이전 구간의 완료를 기다린 뒤 해당 구간을 캐시에서
제외해도 된다고 운영체제에 알린다. 정렬되지 않은 마지막 부분은 일반 쓰기로 남는다.

이 정책은 파일시스템과 운영체제의 지원이 필요하며 요청한 시스템 호출이 실패하면
오류를 전파한다. 회수는 운영체제에 대한 힌트이므로 캐시 상한이나 Mac 호스트의
메모리 반환은 보장하지 않는다. 이 동작은 `fsync`와 같은 장애 복구용 영속성
보장이 아니다. 쓰기 완료를 기다리므로 버퍼 기본값보다 느릴 수 있다. VM 종료 및
기존 실패 처리 계약은 유지하며, 호스트 여유 메모리에 따른 중단 기준은 추가하지 않는다.
실행기를 갱신할 때 `tools/guest_build.py`와 `tools/stream_writeback.py`를 함께
배치해야 한다. 보조 파일이 없으면 옵션을 사용하지 않는 호출도 시작되지 않는다.
Linux의 [범위 기록 호출](https://man7.org/linux/man-pages/man2/sync_file_range.2.html)과
[캐시 힌트](https://man7.org/linux/man-pages/man2/posix_fadvise.2.html)의
계약을 따른다. 이 호출은 파일 메타데이터나 저장장치의 휘발성 캐시를 동기화하지 않는다.

2026-12-04의 격리 Debian ARM64 게스트에서 빈 페이지 보고와 출력 기록 회수를
함께 선택해 iiSDKBuilder Hello의 구성·빌드·CTest·실행을 수행했다. 4단계가
통과했고 회수한 ELF의 SHA-256을 Mac에서 다시 계산해 게스트 보고와 대조했다.
게스트는 강제 종료 없이 정지했다. 단일 작업의 실행기 시간은 157.88초였으며
VirtualBox 또는 macOS 물리 메모리와의 비교값이 아니다.

Windows x86-64 격리 복제본에서는 같은 출력 정책을 선택하고 CMake 버전 확인과
8 MiB 산출물 회수를 수행했다. 원본·게스트 보고·Mac 회수본의 해시가 일치했다.
게스트 종료 요청에 대한 확인 응답을 받았지만 120초 관찰 안에 전원 종료는
확인되지 않아 가상 전원 버튼을 사용했으며 강제 종료는 없었다. 이는 Windows
애플리케이션 빌드나 VirtualBox 성능 비교가 아니다.

앞선 일회용 Windows 시험은 `cmd.exe` 시험 명령이 구문 오류로 실패해 산출물을
전송하지 못했다. 이때 종료 요청 확인 응답을 받지 못했고 가상 전원 버튼으로
정지했다. 실패 기록은 성공한 재시험과 별도로 보존했다.

## Windows 동적 메모리 장치의 현재 지원 범위

전용 Linux 컨테이너에서 사용하는 Debian QEMU 10.0.13의 x86-64 실행 파일은
`hv-balloon`과 `vmbus-bridge` 장치를 제공하지 않았다. 디스크와 네트워크가 없는
128 MiB 일시정지 TCG 구성에서 두 장치 조합과 단일 장치를 검사했을 때 장치
모델을 찾지 못했다. Windows 게스트를 부팅한 시험은 아니다. QEMU 10.0 소스의
[Hyper-V 장치 구성](https://github.com/qemu/qemu/blob/v10.0.0/hw/hyperv/Kconfig)은
Hyper-V를 KVM 구성에 의존하게 한다. 이 관측은 다른 빌드나 향후 QEMU 버전의
TCG 지원 불가능을 증명하지 않는다.

Windows virtio 풍선 드라이버의 빈 페이지 보고는 별도
[기능 요청](https://github.com/virtio-win/kvm-guest-drivers-windows/issues/899)으로
남아 있다. 현재 Windows 빌드 요청에서 Linux용 빈 페이지 보고를 임의로 활성화하지
않는다. 이 기록은 Windows 메모리 회수 구현이나 VirtualBox와의 비교가 아니다.

## VirtualBox의 macOS 메모리 기능 범위

[VirtualBox 7.2 문서](https://docs.oracle.com/en/virtualization/virtualbox/7.2/user/guestadditions.html)는
macOS에서 메모리 ballooning과 Page Fusion을 지원하지 않는다고 설명한다. 지원되는
다른 호스트의 ballooning은 VirtualBox 내부 재사용을 위한 것으로, 호스트 자유
메모리 반환과는 다르다. [Apple Silicon 제한](https://docs.oracle.com/en/virtualization/virtualbox/7.2/user/Troubleshooting.html)은
AArch64 게스트만 지원하고 x86 게스트를 실행하지 않는다고 명시한다. 이 문서상
기능 범위는 실측 메모리 사용량이나 속도 비교를 대신하지 않는다.

## 격리 Linux TCG 캐시 A–B–A 관찰

2026-12-04에 네트워크가 차단된 전용 Linux 컨테이너에서 Debian ARM64 게스트의
iiSDKBuilder Hello를 같은 소스와 새 작업 공간으로 세 번 빌드했다. 게스트에는
2 vCPU와 1,536 MiB를 할당했고 컨테이너 메모리 상한은 4 GiB였다. TCG 캐시를
차례로 64, 256, 64 MiB로 지정한 실행의 전체 시간은 각각 192.527초, 111.522초,
113.628초였으며 세 빌드의 CTest, 실행 출력과 회수한 AArch64 ELF 해시가 일치했다.

각 실행에서 관측한 QEMU RSS 표본의 최대치는 각각 649.57, 860.79, 650.16 MiB였다.
마지막으로 수집한 변환 블록 캐시 비우기 횟수는 19, 1, 19였다. 마지막 표본은
종료 직전 변화까지 포착하지 못할 수 있다. 컨테이너 메모리와 QEMU RSS는 겹치며
서로 더할 수 없고, 어느 값도 Mac의 물리 메모리 사용량을 나타내지 않는다.

게스트 디스크 상태와 호스트 부하는 실행 사이에 초기화하지 않았고 첫 번째 실행에는
추가 QMP 조회가 한 번 있었다. 마지막 64 MiB 실행의 시간이 256 MiB 실행과 비슷해
이 표본만으로 캐시 증가에 따른 일반적인 속도 향상을 결론낼 수 없다. Windows나
VirtualBox와의 실측 비교도 아니다. 기존의 선택적 TCG 캐시 설정은 유지하며 이
관찰만으로 기본값을 변경하지 않았다. 결과와 회수 파일의 해시는 Virtual Devices의
`resources/benchmarks/linux-tcg-cache-aba-20261204/evidence.json`에 있다.

세 빌드 후 정리 작업은 완료 표식을 남겼지만 정상 종료 확인에 실패했다. 정리
스크립트가 자신의 작업 공간을 삭제해 종료 명령의 작업 경로가 없어지는 문제를
별도의 자동 검사에서 재현했다. 이후 생성하는 정리 스크립트는 해당 작업 공간을
남기며, 이 수정은 가짜 작업 공간에서 검사했고 실제 게스트 재실행은 하지 않았다.
당시 생성된 정리 ISO와 종료 실패 기록은 원본 증거로 보존했으며 재사용하지 않는다.

복구 중 가상 전원 버튼 요청은 수락됐지만 게스트 종료는 확인되지 않았다. 게스트를
일시정지하고 원본 전용 호스트 디스크를 APFS로 복제했다. 강제 종료를 시도한 제어
명령도 응답 제한을 넘겼고, 이후 별도 상태 조회에서는 정지를 확인했다. 원래
페이로드 ISO는 백업과 복원본의 SHA-256 일치로 복원을 확인했으며 백업도 남겼다.
전용 컨테이너를 정지한 뒤 Lima 호스트는 강제 요청 없이 정지했고, 정지 후 디스크
복제본을 추가했다. 복제본은 Virtual Devices의
`resources/benchmarks/linux-tcg-cache-aba-recovery-20261204/`에 있다. 게스트의
정상 종료나 파일시스템 무결성은 확인되지 않았으며 종료 전 호스트 복제본은
호스트가 실행 중인 상태에서 얻은 복구 자료다.

정리 작업 생성기와 QMP 표본 판독기의 비가상머신 자동 검사 6개가 통과했다.
이후 Virtual Devices의 기존 `build/`에서 iiSDKBuilder로 앱과 검사 실행 파일 등
20개 타깃을 빌드하고 산출물을 검증했으며 CTest 50개가 통과했다. 최초 빌드
요청은 잘못 추정된 `App` 타깃 때문에 실패했고, 다음 요청은 패키징 기본값 때문에
정적 SDK 연결 정책에서 실패했다. 실제 타깃 목록과 패키징 비활성화를 명시한
마지막 빌드가 통과했다. 이 자동 검사는 수정된 정리 작업의 실제 게스트 실행이나
VirtualBox 실측을 대체하지 않는다.

## 게스트 종료 사전 확인 계약

신뢰된 빌드 작업의 게스트 종료 요청은 일치하는 UUID를 수신한 뒤 종료 명령의
작업 디렉터리가 실제 디렉터리인지 확인한다. 디렉터리가 없거나 조회할 수 없으면
`IIV1 <uuid> REJECTED`를 응답하고 종료 명령을 실행하지 않는다. 존재하면 기존처럼
`STOPPING`을 보낸 다음 명시된 종료 명령을 실행한다. 조회 후 경로 변경이나 명령
실패는 여전히 가능하므로 `STOPPING`은 종료 성공의 증거가 아니다.

런타임은 종료 요청의 응답이 정확히 `IIV1 <uuid> STOPPING`일 때만 수락한다.
거부, 다른 응답 또는 통신 실패는 기존 가상 전원 버튼 대체 경로로 전달한다.
Windows 빌드 실행기 역시 일치하는 `STOPPING`만 수락한다. 어느 경우에도
확인 응답이나 전원 버튼 요청만으로 게스트 정지를 주장하지 않으며, 기존 명시적
강제 종료 정책과 독립적인 종료 관찰을 유지한다.

앱의 빌드 결과는 검증된 Windows 실행기 보고서가 종료 정보를 제공하면
`guest_shutdown_acknowledged`, `guest_shutdown_without_power_button`,
`guest_shutdown_error`를 함께 반환한다. 세 필드가 없던 이전 보고서나 Linux 보고서,
검증되지 않은 결과에서는 해당 값을 `null`로 둔다. 일부 필드만 있거나 형식과
종료 상태가 모순되면 보고서 검증을 거부한다. 이 정보는 실제 게스트 정지의 독립
증거나 Mac의 메모리 절감 증거가 아니다.

## 후속 종료 검증과 디스크 복구 사본

종료 계약 변경 후 iiSDKBuilder로 macOS 모듈을 빌드했고 CTest 46개가 통과하고
컨테이너 전용 검사 2개는 건너뛰었다. Virtual Devices 앱은 20개 타깃을 빌드하고
CTest 50개가 통과했다. 동일 소스의 Linux ARM64 격리 컨테이너 빌드도 성공했으며
BuildAgent와 GuestBuildRunner 검사가 통과했다. Cli 검사는 긴 AF_UNIX 소켓 경로로
처음 실패했고, 같은 검사 스크립트를 짧은 전용 리소스 경로에서 다시 실행해 통과했다.
이는 게스트 부팅이나 VirtualBox 실측이 아니라 컨테이너 네이티브 실행 검증이다.
최초 Linux 빌드 구성은 `IISOCIETYCONTAINER_SOURCE` 누락으로 실패했고 기존 픽스처를
명시한 재시도가 통과했다. 예약된 `CMAKE_PREFIX_PATH` 계획도 거부되어 kit의 `prefixes`를 사용했다.

기존 Linux 시험 디스크의 읽기 전용 `e2fsck -f -n`은 종료 코드 0이었지만 저널
복구를 건너뛰었고 블록·아이노드 수 오류와 거절된 수정 항목이 있었다. 따라서 이를
정상 파일시스템으로 판정하지 않았다. 원본의 메타데이터를 유지한 채 독립 raw 사본을
만들고 수리 전 `qemu-img compare`로 내용이 동일함을 확인했다. 원본은 수리하지 않았고
사본에만 `e2fsck -f -p`를 실행해 저널을 재생했다. 사본의 후속 읽기 전용 검사에서는
종료 코드 0, 거절된 수정 없음, `needs_recovery=false`와 clean 상태를 확인했다.
사본은 부팅하거나 VM으로 등록하지 않았다. 원본과 사본은 정지된 전용 컨테이너의
`/work/iiVirtualizer/resources/platform-guests/` 볼륨에 남겨 두었고, 실행 중 얻은
호스트 APFS 복제 자료도 별도로 보존한다.

[Apple의 VZ balloon 장치](https://developer.apple.com/documentation/virtualization/vzvirtiotraditionalmemoryballoondevice?changes=l_3&language=objc)는
VM 소유자가 목표를 지정하고 게스트가 협력하는 방식이다. 현재 iiVirtualizer와 Lima의
외부 제어 경로는 그 목표를 설정하지 않으며, 기존 관찰에서 바깥 VZ balloon은 빈 페이지
보고 기능 비트를 협상하지 않았다. 이는 안쪽 QEMU의 페이지 보고와 별개의 계층이다.
[libkrun 릴리스](https://github.com/libkrun/libkrun/releases)는 free-page-reporting 모드와
메모리 교체 구현을 열거하고 관련 [krunkit 변경 제안](https://github.com/libkrun/krunkit/pull/122)은
2026-12-04에 초안 상태였다. 이는 미구현 조사 결과이며 대체 백엔드를 채택하거나
macOS 물리 메모리 절감을 확인한 것은 아니다.

## 인덱스 기반 빌드 이벤트 저널 계약

빌드 실행기의 `--event-journal indexed`와 앱 요청의 `launch.event_journal: "indexed"`는
원본 `stream.bin`을 그대로 기록하고 전체 `events.jsonl` 대신 각 이벤트의 원본 위치,
길이와 SHA-256을 `events.index.jsonl`에 기록한다. `full` 또는 옵션 생략은 기존처럼
전체 이벤트 저널을 기록한다. 새 방식의 인덱스는 각 이벤트를 받는 즉시 기록하며
빌드 로그, 산출물의 바이트와 해시, VM 수명주기 및 강제 종료 정책을 바꾸지 않는다.

별도 복원 도구는 명시된 원본 스트림과 인덱스의 위치·순서·길이·SHA-256 및 이벤트
형식을 검사해 기존 전체 `events.jsonl`과 같은 바이트를 새 출력에 생성한다. 기존
출력을 덮어쓰지 않고 원본의 개행으로 끝나는 각 행에서 첫 `IIVB1 ` 이벤트를 찾아 인덱스와 일대일로 대조한다.
한정된 버퍼로 행의 누락·중복·역순과 바이트의 손상·잘림을 거부하고 마지막의 개행 없는 부분 행은 무시한다.
원본과 인덱스가 모두 필요하며 이 검사는 서명이 아니다. 원본에 기록되기 전의 이벤트 누락이나 양쪽 파일의 공동 변조는 검출하지 못한다.
기록량 감소가 운영체제 캐시 회수, macOS 물리 메모리 절감 또는 속도 향상을 보장하지
않으며 선택하지 않은 기존 호출의 출력 계약은 유지한다.

인덱스를 선택하려면 실행기와 같은 `tools/`에 `build_event_journal.py`를 함께 둔다.
파일이 없으면 게스트 시작 전에 요청이 실패한다. 기존 전체 저널 호출은 이 선택적
파일에 의존하지 않는다. 앱은 인덱스 모드를 요청한 경우 실행기 결과가 해당 모드를
확인할 때만 보고서를 수락하고, 검증된 명령 결과의 `event_journal`에 모드를 표시한다.

복원 명령은 `python3 -B tools/build_event_journal.py --stream 경로/stream.bin
--index 경로/events.index.jsonl --output 새경로/events.jsonl`이다. 출력 경로는
기존 파일이 아니어야 한다. 도구는 같은 디렉터리의 임시 파일에 전체 검사를 마친 뒤
새 이름을 원자적으로 게시하며, 실패 시 기존 파일을 바꾸지 않는다. 갑작스러운 프로세스
종료에서는 임시 파일이 남을 수 있다.

## 인덱스 저널의 격리 합성 측정

2026-12-04에 네트워크가 없는 전용 Linux 컨테이너에서 실제 수신기와 가짜 게스트
스트림을 사용해 동일한 32 MiB 산출물을 전체·인덱스·전체·인덱스 순서로 받았다.
4,100개 이벤트의 전체 저널은 45,149,167바이트, 인덱스는 474,565바이트였다.
컨테이너 파일 캐시 증가의 관측값은 전체 방식이 124,084,224·123,899,904바이트,
인덱스 방식이 두 번 모두 79,224,832바이트였다. 각 수치는 수신 중 표본과 수신 직후
값 중 큰 값에서 시작값을 뺀 것이다.

네 실행의 원본 스트림과 산출물 해시가 같았고 인덱스에서 복원한 전체 저널의 해시도
기존 방식과 일치했다. 원시 측정과 해시는 Virtual Devices의
`resources/benchmarks/indexed-build-journal-20261204/evidence.json`에 보존한다.
공유 저장장치 부하는 통제하지 않았고 실제 게스트나 VirtualBox는 실행하지 않았다.
이는 컨테이너 파일 캐시 관찰이지 macOS의 물리 메모리 절감이나 일반적인 속도 향상
증거가 아니다.

## 인덱스 저널의 실제 Linux 게스트 검증

전용 Linux 컨테이너의 Debian ARM64 빌드 게스트에서 인덱스 모드로 iiSDKBuilder
예제를 구성·빌드·CTest·실행하고 산출물을 회수했다. 다섯 단계가 통과했고 게스트는
강제 종료 없이 정지했다. Mac에서 회수한 ARM64 ELF의 SHA-256을 다시 확인했으며,
원본 스트림과 18,034바이트 인덱스에서 159개 이벤트를 복원했다. 복원 저널은
1,451,535바이트이고 작업 ID와 다섯 단계의 종료 이벤트가 일치했다. 빈 페이지 보고는
QEMU 계획에 있었으나 이 검증은 Mac 메모리 회수나 VirtualBox 비교를 뜻하지 않는다.
독립 회수와 해시는 Virtual Devices의
`resources/benchmarks/indexed-build-journal-20261204/real-linux/evidence.json`에 있다.

## 앱 run-build의 실제 인덱스 검증

Virtual Devices의 실제 `run-build`에도 새 작업 ID와 `event_journal: "indexed"`를
전달했다. 5 GiB 전용 호스트, 4 GiB 컨테이너와 1,536 MiB Linux ARM64 게스트에서
다섯 단계가 통과했고 앱은 인덱스 모드 보고서를 검증했다. 게스트와 전용 호스트는
모두 강제 종료 요청 없이 정지했다. 별도로 회수한 ELF의 크기와 SHA-256은 앱·게스트
보고와 일치하고 출력의 `Hello, World!`도 확인했다. 앱 자체의
`artifact_independently_verified`는 여전히 `false`이며 이 재검증은 별도 작업이다.

원본 스트림에서 복원한 160개 이벤트를 원본 전체를 다시 읽어 비교했다. 스트림은
1,451,186바이트, 인덱스는 18,144바이트, 복원 저널은 1,451,618바이트였다.
실행 중 식별된 macOS 가상화 프로세스와 Lima 전경 프로세스의 단일 합산 footprint
표본은 1,643,466,544바이트였으며 압축 또는 스왑된 페이지를 포함할 수 있다. 서로
다른 시점의 관측으로 VirtualBox와 비교하거나 물리 메모리 절감량을 계산하지 않는다.
앱 실행·독립 회수 기록은 Virtual Devices의
`resources/benchmarks/indexed-build-journal-20261204/app-real/evidence.json`에 있다.

## macOS 27 사용자 Virtio 장치 조사

현재 Mac은 macOS 27.2.1, 설치된 macOS SDK는 27.2이다. [Apple 사용자 Virtio 장치](https://developer.apple.com/documentation/virtualization/vzcustomvirtiodeviceconfiguration)는
macOS 27부터 장치 ID, 큐와 기능을 구성해 VM 생성 시 사용자 구현 장치를 연결한다.
[게스트 메모리 매핑](https://developer.apple.com/documentation/virtualization/vzguestmemorymapping)은
장치가 게스트 메모리에 접근할 수 있게 하지만, 문서에서 그 매핑에 대한 `madvise`가
호스트 물리 메모리를 반환한다고 보장하지 않는다. 매핑 수명은 게스트 재부팅과 종료를
넘길 수 없다. 현재 Lima 프로세스가 VM을 소유하므로 외부의 기존 앱 제어 경로에서
이 장치를 이미 생성된 VM에 추가하는 기능은 구현돼 있지 않다. 이는 자체 호스트 및
메모리 회수 장치의 조사 결과이며, 실제 장치 구현이나 메모리 절감 검증이 아니다.

별도로 2026-12-04 Mac에서 vCPU를 만들지 않은 HVF 인스턴스에 128 MiB 익명
메모리를 매핑한 뒤 가운데 64 MiB를 재사용 가능으로 표시했다. 매핑을 유지한 경우와
해당 구간을 매핑 해제한 후 다시 연결한 경우를 각각 두 번 시험했다. 두 경우 모두
프로세스 footprint는 약 64 MiB 감소하고 reusable 회계는 64 MiB 증가했지만 resident
크기는 거의 변하지 않았다. 나머지 구간과 재사용 후 다시 쓴 구간의 각 페이지에서
검사한 바이트는 일치했다. 게스트를 시작하거나 VZ 매핑을 사용하지 않았으며 VM의 페이지 회수·동시 접근
안전성 또는 시스템의 실제 여유 메모리 증가를 입증하지 않는다. 입력과 결과는
`resources/benchmarks/hvf-memory-mapping-20261204/`에 있다.

## Mac 호스트 매체 복사 반복 관찰

동일한 128 MiB 생성 입력으로 정지된 인스턴스의 작업 매체를 직접·일반·일반·직접
순서로 교체했다. 각 실행은 전용 호스트를 새로 시작했고 복사 전후 동일한 VZ 및 Lima
프로세스의 중복을 제거한 footprint를 측정했다. 각 변화량은 순서대로 2.36, 144.31,
155.59, 0.09 MiB였다. 컨테이너 파일 캐시의 최고 증가량은 각각 1.43, 256.44,
256.50, 1.50 MiB였다. 직접 모드의 두 파일 디스크립터에서 직접 I/O 플래그를
관찰했고 네 출력의 SHA-256은 동일한 입력과 일치했다. 게스트는 시작하지 않았다.

복사 시간은 각각 11.12, 16.60, 20.59, 41.27초였다. 호스트와 저장소의 다른 부하를
통제하지 않았으므로 이 표본으로 일반적인 속도 우열을 결론 내리지 않는다. footprint는
압축·스왑 회계를 포함할 수 있는 두 프로세스의 시점 표본이며 Mac 전체의 자유 물리
메모리나 최대 사용량이 아니다. 호스트와 컨테이너 수치는 겹치므로 더하지 않는다.
각 기준 표본은 같은 입력을 생성한 뒤 수집했다. 네 번의 실행 사이에 Linux 런타임
바이너리의 해시를 다시 측정하지 않았고, 이는 빌드 게스트 실행이나 VirtualBox 비교도
아니다. 상세 기록은 Virtual Devices의 `resources/benchmarks/host-payload-replicated-20261204/evidence.json`에 있다.

## 직접 I/O 이중 버퍼 탐색

2026-12-04 전용 Linux 컨테이너에서 128 MiB의 밀집 파일을 1 MiB 단위로
직렬·이중 버퍼·이중 버퍼·직렬 순서로 복사했다. 읽기와 쓰기는 모두 직접 I/O를
사용했고 장치 읽기·쓰기 제한은 각각 초당 16 MiB였다. 네 결과의 SHA-256이
입력과 일치했다. 이는 게스트를 시작하지 않은 Python 시험 구현이다.

직렬 실행은 29.80초와 27.98초, 이중 버퍼 실행은 69.05초와 21.41초였다.
공유 호스트와 저장장치 부하는 통제하지 않았으며 모드당 두 표본은 성능 우열을
판정하기에 부족하다. 실제 sparse 구간과 속도 제한 처리는 이 시험에 포함되지
않는다. 따라서 기존 제품 복사 구현은 변경하지 않았다. 컨테이너 회계는 Mac의
물리 메모리 사용량이 아니며 VirtualBox 또는 실제 iiSDK 빌드와 비교한 결과도 아니다.
상세 결과와 정리 확인은 Virtual Devices의
`resources/benchmarks/direct-pipeline-20261204/evidence.json`에 있다.

## 가상 호스트 메모리 설정의 의미

[Apple의 VZ memorySize 설명](https://developer.apple.com/documentation/virtualization/vzvirtualmachineconfiguration/memorysize)에 따르면
설정된 게스트 메모리 크기는 호스트 가상 메모리 예약을 뜻하며, 해당 크기를
즉시 전부 물리 메모리로 할당한다는 뜻은 아니다. 실제 물리 메모리 점유와
회수는 별도로 계측해야 하며 이 설명 자체는 VirtualBox와의 실측 비교가 아니다.

## 직접 I/O 제한 비교

2026-12-04 하나의 전용 Linux 호스트에서 직렬 직접 I/O로 같은 128 MiB 입력을
복사했다. 장치 읽기·쓰기 상한은 각각 16·64·64·16 MiB/s 순서였고 걸린 시간은
각각 38.89·34.14·26.88·32.34초였다. 모든 출력 해시가 입력과 일치했고 각
컨테이너의 실제 `io.max`, 네트워크 차단, 메모리·스왑 제한을 확인했다.

컨테이너의 I/O 대기 `some` 누적 시간은 복사 시간 대비 대략 97·7·69·97%였다.
두 제한은 서로 다른 전용 볼륨을 사용했고 공유 호스트·저장소 부하는 통제하지
않았다. CPU 스케줄링과 쓰로틀링도 기록하지 않았으므로 이 수치는 지연 원인을
특정하지 않는다. 표본 범위가 겹치므로 제품의 기존 제한을 변경하지 않았다.
실제 희소 매체·빌드 게스트·VirtualBox 비교는 아니다. 원본과 자원 정리 기록은
Virtual Devices의 `resources/benchmarks/direct-io-cap-20261204/evidence.json`에 있다.

## 직렬 콘솔 로그 기록 회수 계약

Windows 직렬 게스트에서 선택적 `stream_writeback`을 사용하면 원본 콘솔 로그도
완료된 구간에 한해 기존 범위 기록·캐시 반환 정책을 적용한다. VM 디렉터리의
`console.log`를 별도 읽기 전용 파일 기술자로 열고 일반 파일·단일 링크와 디렉터리
및 파일 식별자를 확인한다. 관찰 도중 파일 교체나 크기 감소가 확인되면 실패하고
기존 소유 VM 정리 절차를 수행한다. 아직 쓰이는 마지막 부분 페이지는 반환 요청에
포함하지 않는다. 직렬 채널이 아닌 게스트와 옵션을 생략한 호출은 기존 동작을 유지한다.

콘솔 로그, 원본 스트림, 이벤트와 산출물은 보존한다. 기록 회수는 동기화에 따른
지연이 생길 수 있고 운영체제의 캐시 힌트이므로 물리 메모리 회수나 데이터 영속성을
보장하지 않는다. 성공 보고서에는 관찰한 파일 크기와 캐시 반환을 요청한 완전한
구간의 바이트 수를 별도로 기록한다. 이전 실행기의 누락은 알 수 없음으로 취급하며,
이 값은 실제 회수된 메모리의 양이 아니다. 앱은 선택되지 않았거나 이전 실행기가
수치를 제공하지 않은 경우 해당 필드를 null로 표시한다.

이 실행기와 `stream_writeback.py` 보조 파일은 함께 배포한다. Windows에서 해당
옵션을 선택했는데 보조 기능이 없으면 VM을 시작하기 전에 실패한다. 파일의 축소나
교체는 관찰한 시점에만 감지하며 두 관찰 사이에 줄었다가 다시 커진 경우의 감지는
보장하지 않는다. 식별자 검사와 캐시 반환 요청은 원자적이지 않다. 마지막 관찰
이후 추가된 바이트는 성공 보고서의 관찰량에 포함되지 않을 수 있다.

2026-12-04 별도 기록자와 관찰자 파일 기술자를 사용한 32 MiB 합성 시험에서
컨테이너 파일 캐시의 최고 증가량은 일반·반환 요청·반환 요청·일반 순서로 각각
약 64·40·40·64 MiB였고 출력 해시는 보존됐다. 이 시험의 일반 모드는 측정 뒤
동기화를 포함하지 않으므로 시간이나 영속성을 동등하게 비교하지 않는다. 공유
부하는 통제하지 않았고 이 수치는 Mac 물리 메모리 절감량이 아니다. 원본 결과는
Virtual Devices의 `resources/benchmarks/windows-serial-cache-20261204/evidence.json`에 있다.

별도 전용 컨테이너의 Windows x86-64 TCG 게스트에서 사전 준비 작업을 실행했다.
8,388,623바이트 산출물은 원본과 Mac에서 독립 재독한 SHA-256이 일치했다.
실행기의 콘솔 관찰량은 11,315,988바이트, 반환 요청량은 11,313,152바이트였고
게스트와 전용 호스트는 강제 정지 없이 종료됐다. 앱의 증거 검증기는 보존된 실제
보고서를 수용하고 다른 작업 ID는 거부했다. 이는 보고서의 오프라인 검증이며 앱
전체 실행, 실제 애플리케이션 빌드, VirtualBox 비교 또는 실제 게스트 전후 메모리
비교는 아니다. 상세 결과는 Virtual Devices의
`resources/benchmarks/windows-serial-cache-20261204/real-windows-output/evidence.json`과
같은 디렉터리의 `app-evidence-validation.json`에 있다.

## Windows TCG 캐시 예비 관찰

2026-12-04 격리 Windows x86-64 게스트에서 같은 사전 준비 산출물 전송을
TCG 캐시 256 MiB와 64 MiB로 각각 한 번 수행했다. 두 게스트는 2 vCPU와
3,072 MiB를 사용했고 컨테이너 상한은 4 GiB였다. QEMU 실행 계획은 캐시
크기만 달랐으며 두 산출물의 크기와 SHA-256이 일치했다. 두 게스트는 강제
종료 없이 정지했고 기존 부팅 매체는 해시를 재확인하여 복원했다.

컨테이너 `memory.current` 최고 표본은 256 MiB 설정에서 3,579.16 MiB,
64 MiB 설정에서 3,344.82 MiB로 차이는 234.34 MiB였다. 이전 표본에는 QEMU
프로세스 RSS가 없어 프로세스별 차이는 계산하지 않는다. 설정별 한 번의
관찰이고 호스트 부하와 게스트 디스크 상태를 초기화하지 않았다. 이 수치는
Mac 물리 메모리 절감량, 속도 우열, 실제 앱 빌드 또는 VirtualBox 비교를
뜻하지 않는다. QEMU 기본 캐시 크기와도 비교하지 않았으므로 기본값은 유지한다.
상세 결과는 Virtual Devices의
`resources/benchmarks/windows-tcg-cache64-20261204/comparison.json`에 있다.

64 MiB 설정의 추가 Windows 네이티브 빌드 작업은 준비됐으나 사용자의 마무리
요청에 따라 시작하지 않았다. 기존에 별도로 수행한 Windows x86-64와 Linux
ARM64 iiSDKBuilder Hello 빌드는 각각 PE와 ELF 산출물을 반환하고 테스트 및
출력을 확인했다. 이 결과는 모든 애플리케이션과 아키텍처의 빌드를 보증하지 않는다.
