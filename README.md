# 🎭 PuppetMaker — 음플릭스 [10분오페라] 코드 기반 자동 제작 스튜디오

투명 배경 캐릭터 그림 한 장으로 인형을 자동 조립하고, **관절·자세·연속 행동(Action)을 등록할수록 내 연출 데이터가 온라인에 누적 동기화**되며, **여러 개의 퍼펫메이커 인스턴스가 각 배역을 독립적으로 연기**하여 음성 자동 컷편집·자막·1080p MP4 영상까지 코드로 완성하는 스튜디오입니다.

- 🌐 **GitHub Pages 바로 열기**: `https://eumflix.github.io/puppetmaker/`
  - **스튜디오 허브**: [`index.html`](./index.html)
  - **캐릭터·관절·행동 제작 & 클라우드 동기화**: [`인형 공방.html`](./인형%20공방.html)
  - **멀티 퍼펫 10분오페라 통합 연출**: [`무대 감독.html`](./무대%20감독.html)

---

## ✨ 핵심 구조 및 기능

### 1. 누적 학습 & 다른 PC 100% 온라인 동기화 (`library/shared-library.json`)
- **누적 관절 학습 (`jointPriors`)**: `인형 공방.html`에서 관절 위치나 그리는 순서를 수정·저장할 때마다 부위별 해부학 비율(`roles[role].ux, uy`)이 누적 학습되어, 다음 새 캐릭터를 자동 조립할 때 점점 내 손맛과 동일한 위치에 관절이 자동으로 잡힙니다.
- **연속 행동 (`actions`) & 자연 탄성 물리 (`springAmt`)**: 단일 정지 포즈뿐 아니라 예비동작(Anticipation) → 본동작 → 잔여 탄성(Overshoot) → 팔꿈치·손목 순차 지연(Follow-through)이 적용된 다단계 연속 행동을 등록하고 AI 프롬프트에 자동 포함합니다.
- **멀티 PC 동기화 3중 지원**:
  1. **어느 PC에서든 무설정 즉시 읽기**: 브라우저로 열기만 해도 GitHub 저장소의 최신 [`library/shared-library.json`](./library/shared-library.json)과 [`characters/`](./characters/) 배역들을 자동으로 불러옵니다.
  2. **브라우저 직접 원격 저장**: `인형 공방.html` 상단 `☁️ 동기화` 버튼에 GitHub Fine-grained Token(`Contents: Read & Write`)을 한 번 입력해 두면 서버 없이 웹에서 수정 즉시 GitHub에 자동 커밋·동기화됩니다.
  3. **로컬 스튜디오 서버 (`tools/studio_server.py`)**: 내 PC에서 아래 명령으로 열면 토큰 입력 없이 로컬 파일 반영 + 자동 `git commit & push`까지 수행합니다.
     ```bash
     python3 tools/studio_server.py --git-push
     ```

### 2. 멀티 퍼펫 무대 감독 (`무대 감독.html`)
- 각 배역마다 독립된 `인형 공방.html?actor=1` 인스턴스를 띄워 한 무대(`1920×1080`)에서 합성합니다.
- **음플릭스 [10분오페라] 방송 규격 HUD 내장**:
  - 좌상단 `음플릭스` 로고, 우상단 `♪ BGM : '...'` 아리아 배지, 우하단 나무 장소 팻말(`마을광장`, `아디나의 농장` 등)
  - 하단 배역별 시그니처 컬러 이름표 + **실시간 연기 중인 인형 얼굴 초상화**가 팝업되는 RPG형 대사·자막 바
  - 말하지 않는 상대 배역의 **자동 시선·호흡 리액션** 및 머리 위 **속마음 구름 말풍선 (`bubble 속마음 ...`)**
  - 장면 전환 인터타이틀 카드 (`잠시 후... / A FEW MOMENTS LATER`) 및 카메라 줌·패닝 (`@cam`)
- **기본 등록된 '사랑의 묘약' 배역 프리셋 (`characters/*.json`)**:
  - `dulcamara` (둘카마라 · 보라 연미복 + 실크해트 + 묘약병)
  - `nemorino` (네모리노 · 시골 베레모 + 갈색 조끼)
  - `adina` (아디나 · 황금빛 드레스 + 핑크 리본)
  - `belcore` (벨코레 · 붉은 장교 군복 + 깃털 군모)
  - `narrator` (해설자 · 마에스트로 기본 인형)

### 3. 목소리 자동 컷편집(절은 부분 삭제) + BGM 덕킹 + 자막 (`tools/voice_editor.py`)
원테이크로 녹음하다 더듬거나 `"아 다시"` 하고 다시 읽은 구간을 `faster-whisper` 단어 타임스탬프와 대본 유사도 분석으로 자동 제거합니다.
```bash
python3 tools/voice_editor.py raw_voice.m4a \
  --script lines.txt \
  --bgm aria_bgm.mp3 \
  -o output/voice_edit
```
- **출력물**:
  - `edited_voice.m4a`: 실수 테이크 삭제 + 긴 침묵 자동 압축 + 20ms 코사인 크로스페이드 + `-16 LUFS` 음량 정규화 + 대사 구간 BGM 자동 볼륨 덕킹 완료 오디오
  - `subtitles.srt`: 편집된 오디오 타이밍에 정확히 맞춘 SRT 자막
  - `voice_report.json`: 삭제된 실수 구간 리포트 + 타임라인 + 100Hz 립싱크 엔벨로프

### 4. 프레임 드랍 0% 1080p MP4 렌더링 (`tools/render_opera.py`)
브라우저 실시간 녹화(`MediaRecorder`)의 프레임 저하 없이 정확한 `t = frame / fps` 결정론적 렌더링으로 방송용 `1920×1080` H.264 MP4를 생성합니다.
```bash
python3 tools/render_opera.py examples/elixir_of_love_demo.opera.json \
  -o output/elixir_demo.mp4 \
  --fps 30
```
> `.opera.json` 안에 `"raw_audio"`, `"voice_script"`, `"bgm"` 경로를 적어 두면 `render_opera.py`가 음성 자동 컷편집부터 자막·립싱크·1080p MP4 합성까지 한 번에 실행합니다.

---

## 🤖 클로드 / 제미나이 4 네온(Neon) / 카본(Carbon) 활용 가이드

- **`무대 감독.html` 상단 `[📋 클로드·네온·카본 연출 프롬프트 복사]`** 버튼을 누르면 현재 온라인 라이브러리에 누적된 모든 `배역`, `연속 행동(action)`, `자세(pose)`, `표정(face)`, `내 연출 규칙`이 포함된 프롬프트가 복사됩니다.
- Google Antigravity에서 **네온(Gemini 4 Neon)** 또는 **카본(Gemini 4 Carbon)** 에게 이 저장소를 열고 *"이 녹음 파일과 대본으로 사랑의 묘약 1막 영상 렌더링해 줘"* 라고 지시하면, 터미널에서 `voice_editor.py` → `.opera.json` 연출 생성 → `render_opera.py` 실행까지 전자동으로 수행할 수 있습니다.
