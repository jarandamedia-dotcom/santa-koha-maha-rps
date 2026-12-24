# 산타 vs 코하·마하 가위바위보 (독립 웹 서버 배포 패키지)

피클 앱이 없는 일반 관중도 스마트폰 카메라로 **QR만 찍으면 바로 입장**할 수 있는 독립 Flask + SQLite 웹 서버입니다.

## 화면 주소
- **`/`** : 참가자 전용 화면 (참가자 ID **수동 직접 입력** 필수, 중복 방지, **선착순 10명 마감**)
- **`/admin`** : 관리자 **16:9 전광판 송출 화면** (하단 고정 10칸 슬롯, 기본 PIN: `1225`)
- **`/qr.png`** : **실제 배포 주소가 자동으로 박힌 인쇄용 QR 코드 PNG** (`/admin` 화면 우측 상단에도 자동 표시 + 다운로드 버튼 포함)

## 1. 현장 노트북 / 내부 와이파이 테스트 (가장 빠름)
```bash
pip install -r requirements.txt
export PUBLIC_URL="http://내노트북IP:5000"   # 예: http://192.168.0.10:5000
export ADMIN_PIN="1225"
python server.py
```
- 같은 와이파이에 연결된 휴대폰에서 `/qr.png` 스캔 → 바로 `/` 입장!

## 2. 인터넷 어디서나 접속 (Render / Railway 무료·저렴 배포)
1. 이 폴더를 GitHub 저장소에 업로드
2. [Render.com](https://render.com) → **New → Web Service** (포함된 `Dockerfile` / `render.yaml` 자동 인식)
3. 환경변수 설정:
   - `ADMIN_PIN`: 현장 관리자용 비밀번호 (기본 `1225`, 꼭 변경 권장)
   - `PUBLIC_URL`: 발급된 공개 주소 (예: `https://santa-rps.onrender.com`)
4. 배포 완료 후 **`https://발급된주소/qr.png`**를 저장·인쇄하거나 전광판에 띄우면 끝!
5. 관리자 PC에서는 **`https://발급된주소/admin`**을 전체화면(F11)으로 띄워 송출하세요.

## 보안 체크
- 참가자 ID는 XSS 방지를 위해 `textContent`로만 표시합니다.
- SQLite `BEGIN IMMEDIATE` 트랜잭션으로 동시 접속 시에도 선착순 10명 정원이 절대 초과되지 않습니다.
