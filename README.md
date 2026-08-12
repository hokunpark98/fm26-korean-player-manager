# FM26 생성선수 관리자

FM26 `.fm` 세이브에서 선수 이름을 확인하고, 번역 CSV를 적용한 별도 한글화 세이브와
생성선수 전용 페이스팩을 만드는 macOS 데스크톱 앱입니다.

원본 세이브와 FM 설치 파일은 수정하지 않으며 모든 처리는 로컬에서 이루어집니다.
Football Manager는 Sports Interactive Limited의 상표입니다. 이 프로젝트는
Sports Interactive 또는 SEGA와 제휴하거나 보증받은 공식 도구가 아닙니다.

## 주요 기능

- FM26 `.fm` 세이브 선택 및 드래그 앤 드롭
- 세이브 버전과 macOS Steam 설치의 공식 데이터베이스 자동 대조
- 선수 고유번호, 원어 이름, 주국적, 성별 코드, 인종 코드와 생성선수 여부 확인
- 현재 한글 이름이 완성되지 않은 선수의 점검 CSV와 번역용 CSV 생성
- 번역 CSV의 원본 세이브, 고유번호와 원문 필드를 다시 검증한 뒤 별도 `.fm` 생성
- 프로젝트별 SQLite 데이터, 가져오기 이력과 이름 사전 관리
- 외부 PNG 얼굴 원본을 이용한 생성선수 전용 FM26 페이스팩 생성
- 같은 이미지의 중복 사용 방지 및 기존 페이스팩의 신규 생성선수 증분 추가
- 백그라운드 처리, 진행률, 최근 파일과 오류 로그

## 지원 환경

- macOS 13 이상
- Python 3.9 이상
- macOS 기본 Steam Library에 설치된 FM26
- 가져올 세이브와 일치하는 버전의 FM26 공식 데이터베이스

세이브 읽기와 한글화는 FM26 `26.2.0` 세이브와 공식 데이터베이스 조합에서 검증했습니다.
앱은 세이브에 기록된 버전과 설치된 공식 데이터베이스 버전이 정확히 일치할 때만
처리합니다. 현재 공식 데이터베이스는 다음 기본 Steam 설치 위치에서만 자동 탐색합니다.

```text
~/Library/Application Support/Steam/steamapps/common/Football Manager 26/
```

FM26을 다른 Steam Library로 옮겨 설치한 환경은 현재 자동 탐색 대상이 아닙니다.

FM26을 실행해 둘 필요는 없습니다. 세이브를 저장한 직후라면 자동저장이 끝났는지
확인하고, 가장 안전하게는 FM26을 종료한 뒤 가져오세요.

## 설치 및 실행

저장소를 내려받은 뒤 저장소 루트에서 다음 명령을 실행합니다.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python main.py
```

대형 세이브 검사 속도를 높이는 네이티브 스캐너는 선택 사항입니다. macOS Command
Line Tools의 `clang`이 설치된 경우 앱을 실행하기 전에 다음 명령으로 빌드할 수 있습니다.
빌드하지 않으면 동일 기능의 Python 스캐너를 사용합니다.

```bash
python tools/build_uint32_scanner.py
```

패키지를 개발 모드로 설치한 경우에는 다음 진입점도 사용할 수 있습니다.

```bash
python -m pip install -e .
fm26-manager
```

## 전체 사용 순서

1. 앱에서 작업 프로젝트를 새로 만들거나 기존 프로젝트를 선택합니다.
2. `FM26 세이브 가져오기`로 원본 `.fm`을 가져옵니다.
3. 이름을 바꾸려면 `선수 이름 CSV 내보내기`로 번역 템플릿을 만듭니다.
4. CSV의 한글 이름·성·호칭을 작성합니다.
5. `번역 CSV 적용하기`로 원본과 다른 경로에 새 `.fm`을 만듭니다.
6. 생성된 세이브를 FM26에서 불러와 이름을 확인합니다.
7. 생성선수 얼굴이 필요하면 외부 `faces` 원본을 준비하고 `페이스팩 만들기`를 실행합니다.
8. 다음 시즌에는 같은 프로젝트와 같은 페이스팩 출력 폴더를 사용해 신규 선수만 추가합니다.

## 세이브 가져오기

1. 앱에서 프로젝트를 선택하거나 `새 프로젝트…`를 누릅니다.
2. `FM26 세이브 가져오기`를 누릅니다.
3. FM26의 `games` 폴더에서 원본 `.fm`을 선택합니다.
4. 완료 로그에서 전체 선수 수, 가져온 선수 수와 필드 확인 결과를 확인합니다.
5. `CSV·JSON 폴더 열기`에서 프로젝트별 출력 파일을 확인할 수 있습니다.

같은 프로젝트에 SHA-256이 동일한 세이브를 다시 가져오면 중복 처리를 생략합니다.
가져오기는 원본 파일을 읽기만 하며 이름 변경은 별도의 출력 세이브를 만들 때만
수행됩니다. 번역 CSV 내보내기와 적용이 끝날 때까지 가져온 원본 `.fm`의 위치·파일명과
내용을 유지하세요. 원본을 이동하거나 이름을 바꾸거나 다시 저장하면 먼저 다시 가져와야
합니다.

## 번역 CSV로 한글화 세이브 만들기

세이브를 가져온 뒤 `선수 이름 CSV 내보내기`를 누르면 프로젝트 출력 폴더에 다음 두
파일이 생성됩니다.

- `*_untranslated_player_names.csv`: 아직 한글 이름이 완성되지 않은 선수 점검용
- `*_untranslated_name_translation.csv`: 세이브에 안전하게 반영할 수 있는 선수의 번역 템플릿

번역 템플릿에서는 다음 세 열을 함께 작성합니다.

- `korean_first_name`: 한글 이름
- `korean_surname`: 한글 성
- `korean_common_name`: FM 화면에 표시할 한글 호칭

`korean_common_name`은 국가에 맞춰 `이름 성` 또는 `성 이름` 순서로 직접 작성합니다.
한 선수를 번역하려면 세 열을 모두 채워야 합니다. 번역하지 않을 선수는 세 열을 모두
비워 두면 됩니다. `original_common_name`을 포함한 나머지 열은 원본 대조용이므로
수정하지 마세요.

CSV 편집기에서는 파일 형식을 CSV로 유지하고 **UTF-8 CSV**로 저장하세요. Numbers나
Excel에서 다른 형식으로 변환하지 말고, 열 이름과 열 순서 및 원본 대조용 열을 그대로
유지한 채 `korean_`으로 시작하는 세 열만 작성합니다.

### ChatGPT 같은 LLM으로 번역하기

직접 작성하는 대신 `*_untranslated_name_translation.csv`를 ChatGPT 같은 LLM에
첨부하고 한글 표기를 요청할 수 있습니다. 다음 요청문을 함께 전달하세요.

```text
첨부한 CSV는 FM26 선수 이름 번역 템플릿입니다.

1. 헤더, 행 순서와 행 개수는 절대 변경하지 마세요.
2. korean_first_name, korean_surname, korean_common_name 세 열만 작성하고 나머지 셀 값은
   절대 변경하지 마세요.
3. 이름의 뜻을 번역하지 말고 nationality를 참고해 원어 발음에 가까운 한글로 표기하세요.
4. korean_first_name에는 original_first_name, korean_surname에는 original_surname의
   한글 표기를 작성하세요.
5. korean_common_name에는 original_common_name이 있으면 그 이름의 한글 표기를 사용하고,
   없으면 해당 국가에서 자연스러운 이름 순서로 한글 이름과 성을 조합하세요.
6. 세 열에는 영문자를 남기지 마세요. 확신할 수 없는 행은 세 열을 모두 비워 두세요.
7. 설명이나 요약을 추가하지 말고, 원래 구조를 유지한 UTF-8 CSV 파일만 반환하세요.
```

LLM이 만든 결과도 바로 적용하지 말고 원본 열, 행 개수와 한글 표기를 직접 확인하세요.
번역 템플릿에는 세이브 해시, 선수 고유번호, 이름과 국적이 포함됩니다. 외부 서비스에
파일을 첨부하면 해당 서비스로 데이터가 전송되므로 이용약관과 개인정보 설정을 먼저
확인하세요. 원본 `.fm`, 전체 선수 내보내기, SQLite나 얼굴 원본은 첨부하지 마세요.

작성한 뒤 `번역 CSV 적용하기`에서 CSV를 선택하고 원본과 다른 새 `.fm` 경로를
지정합니다. 앱은 다음 항목을 다시 검사한 후에만 출력합니다.

- CSV가 현재 프로젝트의 원본 세이브에서 생성됐는지
- 고유번호, 원래 이름·성·호칭과 국적이 바뀌지 않았는지
- 한글 이름·성·호칭이 모두 입력됐는지
- 중복 고유번호나 영문이 섞인 번역이 없는지

공식 데이터베이스의 표시 이름만 있고 세이브 안에 수정 가능한 이름 참조가 없는 선수는
점검 CSV에는 표시되지만 번역 템플릿에서는 제외됩니다. 이미 한글인 선수와 이름이 빈
선수도 번역 대상에서 제외됩니다.

출력 파일은 임시 경로에서 재개방·구조 검증을 마친 뒤 게시됩니다. 원본 `.fm`은
덮어쓸 수 없습니다. 생성된 세이브는 FM26에서 직접 불러와 몇 명의 이름을 확인하고,
다시 저장한 뒤 재불러오기도 확인하세요.

## 생성선수 얼굴 원본 준비

이 앱은 cprrylow가 제작한
[NG_Regens Newgen Megapack](https://www.fmscout.com/a-diversity-newgen-megapack.html)의
PNG 얼굴 폴더 구조로 테스트했습니다. 링크된 배포 페이지에서 전체 이미지 팩을 내려받아
압축을 푼 뒤 `Anglosphere`, `CentralEurope`, `Korea`, `WF` 등이 들어 있는 폴더를
`faces`로 사용하세요. NG_Regens의 별도 관리 프로그램은 이 앱을 사용할 때 필요하지
않습니다. 얼굴 이미지 자체는 이 저장소와 앱에 포함되지 않습니다.

앱은 `faces` 폴더 아래의 첫 번째 폴더 이름을 남성 얼굴의 지역 카테고리로 사용합니다.
여성 얼굴은 `WF` 아래에 지역별 폴더를 둡니다. `Staff` 폴더와 숨김 파일·폴더,
심볼릭 링크는 선수 얼굴 원본에서 제외됩니다.

```text
faces/
├── Anglosphere/
│   ├── face-0001.png
│   └── ...
├── France/
│   └── ...
├── Korea/
│   └── ...
├── Spain/
│   └── ...
├── WF/
│   ├── England/
│   │   └── ...
│   ├── Korea/
│   │   └── ...
│   └── ...
└── Staff/
    └── ...                 # 선수 얼굴 배정에서는 사용하지 않음
```

지원하는 원본 형식은 PNG입니다. 앱은 이미지 크기·비율·배경을 변환하거나 보정하지 않고
원본 바이트를 그대로 복사하므로, FM에서 portrait로 바로 사용할 수 있는 PNG를
준비하세요.

국적·인종에 맞는 얼굴을 우선 배정하려면 카테고리 폴더명이 코드가 인식하는 이름과
대소문자까지 정확히 일치해야 합니다. 남성 폴더 예시는 `Anglosphere`, `CentralEurope`,
`Scandinavian`, `France`, `Spain`, `Portugal`, `Italia`, `Korea`, `Japan`, `China`,
`WestAfrica`, `SouthAsia`이며, 여성은 `WF/England`, `WF/Germany`, `WF/Sweden`,
`WF/France`, `WF/Spain`, `WF/Italy`, `WF/Korea`, `WF/Japan`, `WF/China`처럼 둡니다.
다른 폴더명도 성별 전체 풀에는 포함되지만 지역 우선 배정에는 사용되지 않을 수 있습니다.
지역 풀이 부족하거나 국적·인종 정보가 없으면 같은 성별의 전체 얼굴 풀에서 배정합니다.

개발 소스에서 실행할 때 가장 간단한 위치는 저장소 루트의 `faces/`입니다. 다른 위치를
사용하려면 앱을 실행하기 전에 절대경로를 지정합니다.

```bash
export FM26_MANAGER_FACES_DIR="/absolute/path/to/faces"
python main.py
```

앱은 환경변수 외에도 저장소 루트·실행 파일 주변의 `faces`와 `~/faces`를 자동으로
확인합니다. 원본 폴더는 읽기만 하며 파일을 수정하거나 삭제하지 않습니다.

첫 실행에서는 모든 원본 이미지의 SHA-256을 계산하므로 큰 라이브러리는 시간이 걸릴 수
있습니다. 이후에는 파일 크기와 수정 시각이 같은 이미지의 해시를 로컬 SQLite 캐시에서
재사용합니다. 파일명이 달라도 내용이 완전히 같으면 원본 하나만 사용합니다.

## 생성선수 페이스팩 처음 만들기

1. 현재 앱 버전으로 `.fm` 세이브 가져오기를 완료합니다.
2. `faces` 원본 폴더가 위 구조로 준비됐는지 확인합니다.
3. FM26 사용자 데이터의 `graphics` 아래에 새 빈 전용 폴더를 만듭니다.
4. 앱에서 `페이스팩 만들기`를 누르고 방금 만든 빈 폴더를 선택합니다.
5. 완료 후 선택한 폴더의 이미지 수와 미배정 선수 수를 확인합니다.
6. FM26이 실행 중이었다면 완전히 종료한 뒤 다시 실행합니다. FM26에는 이전 버전의
   `캐시 지우기`·`스킨 다시 불러오기` 버튼이 없으므로 재시작해야 새 그래픽이 반영됩니다.

예시 출력 위치:

```text
~/Library/Application Support/Sports Interactive/Football Manager 26/graphics/FM26Newgens/
```

`Library`가 Finder에 보이지 않으면 메뉴 막대의 `이동`을 열고 Option 키를 누른 채
`라이브러리`를 선택하세요. `graphics` 폴더가 없다면 직접 만들 수 있습니다.

선택한 폴더 안에는 다음 파일이 바로 만들어집니다.

```text
FM26Newgens/
├── r-2000000001.png
├── r-2000000002.png
├── ...
├── config.xml
└── facepack_manifest.json
```

얼굴은 이름이 확인되고 성별 코드와 생성선수 여부가 확인된 생성·커스텀 선수에게만
배정됩니다. 새로 배정하는 이미지의 내용은 한 페이스팩 안에서 중복 사용하지 않습니다.
성별에 맞는 원본이 부족하면 이미지를 재사용하지 않고 해당 선수를 미배정으로 남깁니다.

처음 만드는 출력 폴더는 비어 있어야 합니다. 심볼릭 링크, 일반 파일이 들어 있는 임의의
폴더 또는 다른 프로젝트가 만든 페이스팩은 기존 파일 보호를 위해 거부합니다.

## 다음 시즌에 신규 생성선수 얼굴 추가하기

1. 이전 시즌과 같은 앱 프로젝트를 선택합니다.
2. 새 시즌의 `.fm` 세이브를 가져옵니다.
3. `페이스팩 만들기`를 누릅니다.
4. 처음 만들 때 사용한 것과 동일한 페이스팩 출력 폴더를 선택합니다.
5. 완료 후 FM26을 완전히 종료했다가 다시 실행합니다.

기존 `r-고유번호.png`는 잠금 상태로 유지됩니다. 앱은 얼굴을 교체·재배정·삭제하지
않고, 이름이 있으며 아직 얼굴이 없는 신규 생성선수에게만 이미지를 추가합니다.
`config.xml`과 `facepack_manifest.json`은 기존 배정과 신규 배정을 합친 전체 누적
명단으로 갱신됩니다.

사용자가 앱 페이스팩에 직접 추가한 `r-고유번호.png`와 `config.xml` 매핑도 그대로
보존합니다. 반대로 manifest에 기록된 잠금 이미지가 사라졌거나 비어 있으면 임의의 다른
얼굴로 대체하지 않고 작업을 중단합니다.

## 로컬 데이터와 출력 위치

기본 저장 위치는 다음과 같습니다.

- SQLite: `~/Library/Application Support/FM26 Player Manager/fm26_manager.sqlite3`
- CSV·JSON: `~/Documents/FM26 Player Manager/<프로젝트 이름>/exports/`
- 얼굴 해시 캐시: SQLite 파일과 같은 앱 데이터 폴더
- 한글화 세이브: 사용자가 저장 대화상자에서 선택한 경로
- 페이스팩: 사용자가 선택한 FM26 `graphics` 하위 폴더

기본 저장 위치를 바꾸려면 환경변수로 앱 데이터와 내보내기 위치를 지정할 수 있습니다.

```bash
export FM26_MANAGER_DATA_DIR="/absolute/path/to/app-data"
export FM26_MANAGER_EXPORT_DIR="/absolute/path/to/exports"
```

프로젝트 초기화와 삭제는 앱의 SQLite 데이터만 정리합니다. 원본 세이브, 만든 한글화
세이브, CSV·JSON, 페이스팩 폴더와 전체 프로젝트가 공유하는 이름 사전은 삭제하지
않습니다.

## 직접 가져오는 데이터 범위

앱이 기능에 사용하는 세이브 데이터는 다음 범위로 제한합니다.

- 고유번호
- 원어 이름
- 주국적
- 성별 코드
- 인종 코드
- 생성선수 여부

선수 능력치, 몸값, 주급, 계약과 같은 항목은 현재 사용자 데이터로 저장하거나
내보내지 않습니다. 한글 이름과 얼굴 원본 상대경로는 앱이 만든 로컬 작업 상태로 별도
관리합니다.

## macOS 앱 빌드

Apple Silicon용 앱은 arm64 Python에서, Intel용 앱은 x86_64 Python에서 빌드하는 것이
안전합니다.

```bash
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
pyinstaller --noconfirm --clean fm26_manager.spec
```

결과는 `dist/FM26 Player Manager.app`에 생성됩니다. Finder와 메뉴 막대에는
`FM26 생성선수 관리자`로 표시됩니다. 이 절차는 로컬 빌드용입니다. 생성된 `.app`을
재배포하려면 Apple Developer 코드 서명·공증뿐 아니라 빌드에 사용한 Python과 Qt를
포함한 전체 번들 구성요소의 라이선스·고지·재링크 조건을 별도로 확인해야 합니다.
저장소의 로컬 `dist/` 결과물은 배포 준비가 끝난 바이너리로 간주하지 않습니다.

## 주요 모듈

```text
src/fm26_manager/
├── fm_save.py            # FMF 컨테이너와 세이브 데이터 읽기
├── fmf_writer.py         # 원본 항목을 보존하는 FMF 재패키징
├── uint32_scanner.py     # 선수 고유번호 검색용 네이티브·Python 스캐너
├── name_csv.py           # 이름 점검·번역 CSV 생성과 재입력 검증
├── save_localization.py  # 이름 슬롯과 선수 이름 참조의 보수적 변경·검증
├── facepack.py           # 얼굴 색인, 중복 제거, 배정과 FM config 생성
├── schema.py             # 프로젝트와 선수 데이터 모델
├── storage.py            # 프로젝트, 선수, 가져오기 이력과 이름 사전
├── exporters.py          # CSV·JSON 원자적 출력
├── service.py            # 가져오기, 한글화 세이브와 페이스팩 처리 흐름
├── paths.py              # macOS 데이터·출력 경로
└── ui.py                 # PySide6 UI와 백그라운드 작업
```

`tools/analyze_fm_save.py`는 `.fm` 파서의 읽기 전용 진단 도구이고,
`tools/create_localization_canary.py`는 지정한 한 선수만 바꾼 검증용 세이브를 만드는
개발 도구입니다. 일반 UI 사용에는 필요하지 않습니다.

## 라이선스

프로젝트 소스는 [MIT License](LICENSE)로 배포됩니다. 사용하는 패키지와 조사 참고
프로젝트에 관한 내용은 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)를 확인하세요.
