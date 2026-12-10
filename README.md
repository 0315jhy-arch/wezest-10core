# WEZEST 10코어 라운지 — 웹사이트 배포판

피클 앱이 없어도 **링크만 열면** 들어와서 함께 쓰는 우리 팀 10코어 라운지예요.
이름과 우리 팀 공통 입장코드(`wezest10core`)만 넣으면 바로 입장되고, 아이폰 **홈 화면에 추가**하면 진짜 앱처럼 열려요.

- 도장판(10코어) · 오늘의 인증 · 랭킹
- 3D 라운지(캐릭터·자리·존) · 퀸쿡존 · AI 제품 상담소 · 프로모션 게시판
- 사진 인증, 라운지 사진 찍기, 옷장(코인)
- 모든 기록은 `DATABASE_URL`(무료 PostgreSQL — Neon·Supabase)에 저장해요. `DATABASE_URL` 이 없으면 예전처럼 서버의 `data/data.sqlite3` 한 파일에 저장돼요.

---

## 0. 폴더 안에 뭐가 들어 있나요?

| 파일 | 하는 일 |
| --- | --- |
| `app.py` | 서버 프로그램. 화면·아이콘·데이터를 모두 이 파일이 내보내요. |
| `index.html` | 앱 화면(한 파일에 다 들어 있어요). |
| `push_service.py` | 🔔 알림(웹푸시) 서버 쪽 — VAPID 열쇠 만들기, 기기 구독 보관, 알림 보내기. |
| `push-client.js` | 🔔 알림 버튼(헤더 오른쪽)의 브라우저 쪽 코드와 안내 창. |
| `sw.js` | 알림을 받아 띄우는 서비스 워커(앱이 닫혀 있어도 알림이 떠요). |
| `manifest.json` | 홈 화면에 추가할 때 쓰는 앱 정보(이름·색·아이콘). |
| `icon-192.png`, `icon-512.png` | 홈 화면 아이콘. |
| `apple-touch-icon.png` | 아이폰 홈 화면 아이콘(180×180). |
| `requirements.txt` | 서버에 설치할 프로그램 목록. |
| `Procfile`, `render.yaml` | Render·Railway 에 올릴 때 쓰는 설정. |
| `make_icons.py` | 아이콘을 다시 만들고 싶을 때만 쓰는 파일(배포에는 필요 없어요). |

> ⚠️ `data/` 폴더는 서버가 처음 켜질 때 자동으로 만들어져요. **도장·사진·계정 기록이 들어 있으니 절대 GitHub에 올리지 마세요.** (`.gitignore`가 이미 막아 두었어요.)

---

## 1. 내 컴퓨터에서 먼저 켜 보기 (5분)

1. 파이썬이 없으면 <https://www.python.org/downloads/> 에서 설치해요. (맥은 이미 들어 있어요.)
2. 터미널(윈도우는 명령 프롬프트)을 열고 이 폴더로 이동해요.

   ```bash
   cd wezest-10core-web
   ```

3. 필요한 프로그램을 설치해요. (처음 한 번만)

   ```bash
   pip install -r requirements.txt
   ```

4. 서버를 켜요.

   ```bash
   python app.py
   ```

5. 브라우저에서 <http://127.0.0.1:5000> 을 열어요.
   → 이름(예: 하연) + 팀 입장코드 `wezest10core` 를 넣고 **들어가기**.
   → 처음 보는 이름이면 그 자리에서 계정이 만들어져요. 같은 이름으로 다시 들어오면 기록·코인·옷장이 그대로 이어져요.

6. 끄고 싶으면 터미널에서 `Ctrl + C`.

> 같은 와이파이에 있는 사람은 `http://내 컴퓨터 IP:5000` 으로도 들어올 수 있어요. (예: `http://192.168.0.10:5000`)

---

## 2. 무료로 인터넷에 올리기

### 방법 A — Render (가장 쉬워요, 추천)

1. <https://render.com> 에서 **GitHub 계정으로 가입**해요. (무료)
2. 이 폴더를 GitHub에 올려요.
   - <https://github.com/new> 에서 새 저장소를 만들고, 이 폴더의 파일을 끌어다 놓으면 돼요.
   - `data/` 폴더는 올리지 마세요. (`.gitignore`가 자동으로 빼 줘요.)
3. Render에서 **New + → Blueprint** 를 누르고 방금 만든 저장소를 골라요.
   → `render.yaml` 을 읽어서 알아서 설정해요. **Apply** 만 누르면 끝!
   (또는 **New + → Web Service** 로 저장소를 고르고
   Build Command `pip install -r requirements.txt`,
   Start Command `gunicorn -w 2 -b 0.0.0.0:$PORT app:app` 를 넣어도 돼요.)
4. 2~3분 뒤 `https://wezest-10core.onrender.com` 같은 주소가 나와요. 그 주소를 카톡으로 공유하면 끝!

> **무료 플랜 주의**: Render 무료는 한동안 아무도 안 들어오면 잠들고, 다시 켜질 때 서버 안의 파일(`data/`)이 초기화될 수 있어요. 그러면 도장·사진 기록이 사라져요.
> **그래서 아래 2-1 처럼 무료 PostgreSQL(Neon)을 연결해 두세요.** DB 에 저장하면 서비스가 잠들었다 다시 켜지거나, 새로 배포돼도 기록이 그대로 남아요. (Starter 플랜으로 올려 `disk:` 주석을 푸는 예전 방법도 그대로 쓸 수 있어요.)

### 2-1. 기록이 절대 사라지지 않게 — 무료 PostgreSQL 연결 (5분)

Render 무료 플랜은 다시 배포할 때 서버 안의 파일을 비워요. 기록·사진을 DB 에 넣어 두면 그때도 그대로 남아요. **Neon** 은 무료로 쓰는 PostgreSQL 이에요.

1. <https://neon.tech> 에서 **Sign up**(GitHub 계정으로 바로 가입)해요.
2. **Create project** → 이름은 아무거나(예: `wezest`) → **Create**.
3. 화면에 나오는 **Connection string** 을 복사해요. 모양은 이래요.

   ```
   postgresql://아이디:비밀번호@ep-xxx.ap-southeast-1.aws.neon.tech/neondb?sslmode=require
   ```

   (`postgres://` 로 시작해도 괜찮아요. 앱이 알아서 맞춰요.)
4. Render → 내 서비스 → **Environment** → **Add Environment Variable**
   - Key: `DATABASE_URL`
   - Value: 방금 복사한 주소
5. **Save Changes** → 자동으로 다시 배포돼요. 1~2분 뒤 `https://내주소/api/health` 를 열어서 `"db":"postgresql"` 이 나오면 연결된 거예요 (`"db":"sqlite"` 면 아직 파일에 저장 중).

> **처음 연결하면 기록은 비어 있어요.** 지금까지 `data/data.sqlite3` 에 쌓인 기록은 서버 안에만 있어서 자동으로 옮겨지지 않아요. 예전 기록을 살려야 하면 그 파일을 먼저 내려받아 두고 알려 주세요(옮기는 스크립트는 `_test/migrate_sqlite_to_pg.py`).

> Supabase 도 똑같아요. Supabase → **Project Settings → Database → Connection string(URI)** 을 `DATABASE_URL` 에 넣으면 돼요. 무료 Neon 은 한동안 안 쓰면 잠들었다가 첫 접속에 다시 깨어나요(첫 화면이 몇 초 늦을 수 있어요).

### 방법 B — Railway

1. <https://railway.app> 에서 GitHub로 가입해요.
2. **New Project → Deploy from GitHub repo** 로 이 저장소를 골라요.
3. Settings → **Volumes** 에서 `wezest-data` 볼륨을 만들어 `/data` 에 붙이고,
   Variables 에 `DATA_DIR` = `/data` 를 넣어요. (그래야 기록이 안 사라져요.)
4. Settings → Networking → **Generate Domain** 을 누르면 주소가 나와요.

### 방법 C — PythonAnywhere (무료인데 기록이 계속 남아요)

1. <https://www.pythonanywhere.com> 에서 **Create a free account**.
2. **Files** 탭에서 `app.py`, `index.html`, `manifest.json`, `icon-192.png`, `icon-512.png`, `apple-touch-icon.png` 를 업로드해요. (폴더는 `/home/내아이디/wezest/` 를 만들어 그 안에)
3. **Consoles → Bash** 를 열고:

   ```bash
   pip3 install --user flask
   ```

4. **Web** 탭 → **Add a new web app** → **Manual configuration** → **Python 3.12** → Next.
5. **WSGI configuration file** 링크를 눌러 내용을 모두 지우고 아래를 붙여 넣어요. (경로의 `내아이디`만 바꾸세요)

   ```python
   import sys, os
   path = "/home/내아이디/wezest"
   if path not in sys.path:
       sys.path.insert(0, path)
   os.environ["DATA_DIR"] = path + "/data"
   os.environ["TEAM_CODE"] = "wezest10core"
   from app import app as application
   ```

6. **Web** 탭으로 돌아와 **Reload** 를 누르면 `https://내아이디.pythonanywhere.com` 으로 열려요.
   (무료 계정은 3개월마다 한 번 "Run until 3 months from today" 버튼을 눌러 연장해야 해요.)

---

## 3. 아이폰 홈 화면에 앱처럼 추가하기

1. **Safari** 로 주소를 열어요. (카톡·인스타 안에서 열린 화면은 홈 화면 추가가 안 돼요. 오른쪽 위 `···` → **Safari로 열기** 를 눌러 주세요.)
2. 아래쪽 **공유 버튼**(□에 ↑)을 눌러요.
3. **홈 화면에 추가** → 오른쪽 위 **추가**.
4. 홈 화면에 생긴 **WEZEST 10코어** 아이콘을 누르면 주소창 없이 앱처럼 열려요. 로그인도 그대로 유지돼요.

> 안드로이드 크롬은 오른쪽 위 ⋮ → **홈 화면에 추가** 예요.

---

## 3-1. 🔔 알림(웹푸시) 켜기 — 새 소식이 오면 핸드폰이 울려요

라운지에 누가 들어오거나, 인증 글·소원·사진첩 사진이 새로 올라오면 **내 기기 알림**으로 알려 줘요. (내가 한 일은 내 기기로 다시 알리지 않아요.)

**아이폰** — 알림은 **홈 화면에 추가한 앱에서만** 와요. (사파리 탭에서는 아이폰이 알림을 막아 두었어요.)

1. 위 **3번**처럼 홈 화면에 추가해요.
2. 홈 화면의 **WEZEST 10코어** 아이콘으로 열어요.
3. 화면 위쪽 **🔕 알림 켜기** → **허용**.
4. 버튼이 **🔔 알림 켜짐** 으로 바뀌면 끝이에요. 한 번만 켜 두면 계속 와요.

**안드로이드·컴퓨터(크롬)** — 주소창 옆 🔔 알림 켜기를 누르고 **허용**.

- 알림이 잘 오는지 보고 싶으면 **🔔 버튼 → 테스트 알림 보내기** 를 눌러요.
- 끄고 싶으면 **🔔 버튼 → 알림 끄기**.
- 열쇠(VAPID)는 서버가 처음 켜질 때 스스로 만들어 DB 에 저장해요. **따로 넣을 것은 없어요.**
- 알림은 같은 사람에게 10분에 한 번만 와요(너무 잦은 알림을 막으려고).

---

## 4. 팀 코드·방장 바꾸기 (선택)

Render·Railway 는 **Environment / Variables** 화면에서, PythonAnywhere 는 위 WSGI 파일에서 바꿔요.

| 이름 | 기본값 | 설명 |
| --- | --- | --- |
| `TEAM_CODE` | `wezest10core` | 입장할 때 넣는 팀 공통 코드(대소문자 구분 없이 `wezest10core`/`WEZEST10CORE`). 비워 두면(`""`) 코드 없이 이름만으로 들어와요. |
| `DATABASE_URL` | (없음) | 무료 PostgreSQL 주소(`postgresql://…`). 넣으면 모든 기록·사진이 이 DB 에 저장돼요. 비워 두면 `data/data.sqlite3` 파일에 저장해요. |
| `DATA_DIR` | `./data` | (SQLite 일 때) 기록 파일을 둘 폴더. 볼륨을 붙일 때 바꿔요. |
| `PG_POOL_MAX` | `8` | PostgreSQL 연결을 몇 개까지 같이 쓸지. 무료 DB 는 그대로 두세요. |
| `UPLOAD_MAX_BYTES` | `389120` | 업로드 사진 한 장의 최대 크기(바이트, 기본 380KB). |
| `OWNER_NAME` | (없음) | 이 이름으로 들어온 사람을 방장으로 고정해요. 비워 두면 **처음 가입한 사람**이 방장. |
| `ALLOW_HEADER_AUTH` | `0` | 피클 미니앱처럼 `X-User` 헤더를 주는 곳에 다시 올릴 때만 `1`. 공개 웹에서는 꼭 `0`. |
| `VAPID_PUBLIC_KEY` · `VAPID_PRIVATE_KEY` | (비움) | 🔔 알림 열쇠를 직접 정하고 싶을 때만 넣어요. 비워 두면 서버가 **처음 켜질 때 만들어 DB 에 저장**해요. |
| `VAPID_CLAIMS_SUB` | `mailto:wezest10core@example.com` | 알림 서비스에 알려 주는 연락처(VAPID 표준). 그대로 두어도 돼요. |

방장은 화상방 링크와 다른 사람이 올린 약속을 지울 수 있어요.

---

## 5. 자주 묻는 것

**Q. 입장코드가 기억나지 않아요.**
팀 공통 코드는 `wezest10core` 예요(대소문자 상관없어요).

**Q. 이름이 이미 누군가 쓰고 있어요.**
같은 이름은 같은 계정으로 이어져요. 다른 사람과 겹치지 않게 **이름을 조금 다르게** 넣어 주세요(예: `하연` → `하연2`).

**Q. 이름을 바꾸면 어떻게 되나요?**
앱 안 **내 이름** → 이름을 고치고 저장하면, 다음부터는 **새 이름 + 같은 팀 입장코드**로 들어와요. 기록은 그대로 남아요.

**Q. 사진이 안 올라가요.**
아이폰 설정 → Safari → 카메라/사진 접근이 허용되어 있는지 확인해 주세요. 사진은 자동으로 줄여서 저장돼요.

**Q. 기록을 백업하고 싶어요.**
`data/data.sqlite3` 파일 하나만 복사해 두면 돼요. (사진도 이 파일 안에 들어 있어요.)

**Q. 여러 명이 동시에 써도 괜찮나요?**
네. 10~30명 정도 함께 쓰는 데 맞춰져 있어요.

**Q. 🔔 알림이 안 와요.**
① 아이폰은 **홈 화면에 추가한 앱**에서 열어야 해요(사파리 탭은 안 돼요). ② 아이폰 **설정 → 알림 → WEZEST 10코어** 가 켜져 있는지 봐요. ③ 앱 위쪽 🔔 버튼이 **알림 켜짐**인지 확인하고, **테스트 알림 보내기** 로 확인해요. ④ 그래도 안 오면 그 화면에서 알림을 껐다가 다시 켜요.

**Q. 알림이 너무 자주 와요.**
누가 라운지에 들어올 때 알림은 **같은 사람 10분에 한 번**만 와요. 그보다 적게 받고 싶으면 🔔 버튼에서 **알림 끄기** 로 기기별로 끌 수 있어요.
