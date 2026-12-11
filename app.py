"""WEZEST 10 CORE — shared stamp-card backend (standalone web app).

Runs on its own: Flask serves the page, the icons and the API, and everyone who
opens the link signs in with a name + the team's shared entrance code.
No Pickle app needed.
"""

import base64
import calendar
import hashlib
import hmac
import json
import os
import push_service
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from flask import Flask, Response, g, jsonify, request, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix

KST = timezone(timedelta(hours=9))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "data.sqlite3")

# ------------------------------------------------------------ 저장소(DB) 엔진
# DATABASE_URL 이 있으면 PostgreSQL(Neon·Supabase 같은 무료 DB)에 저장하고,
# 없으면 지금까지처럼 data/data.sqlite3 파일에 저장한다.
# 앱 코드는 SQLite 문법(? 플레이스홀더, AUTOINCREMENT …) 그대로 두고,
# 아래 얇은 껍데기가 같은 문장이 PostgreSQL 에서도 돌아가게 바꿔 준다.
DB_URL_RAW = (os.environ.get("DATABASE_URL") or "").strip()
DB_IS_POSTGRES = bool(DB_URL_RAW)

# 한 프로세스에서 구조(테이블) 점검을 마쳤는지.  요청마다 DDL 을 다시 돌리지 않게 한다.
_PG_STATE = {"ready": False}
# 여러 워커가 동시에 처음 켜질 때 테이블을 한 번만 만들게 잡는 잠금 번호
PG_INIT_LOCK = 918273645
PG_POOL_MAX = max(1, int(os.environ.get("PG_POOL_MAX", "8") or 8))

try:                              # psycopg 는 PostgreSQL 모드에서만 필요하다
    import psycopg
    from psycopg.rows import dict_row
    PG_DRIVER_ERRORS = (psycopg.Error,)
    PG_INTEGRITY = (psycopg.IntegrityError,)
except Exception:                 # SQLite 만 쓸 때는 없어도 그대로 돈다
    psycopg = None
    dict_row = None
    PG_DRIVER_ERRORS = ()
    PG_INTEGRITY = ()

# SQLite·PostgreSQL 어느 쪽이든 '중복' 오류로 같이 잡는 묶음
DB_INTEGRITY = (sqlite3.IntegrityError,) + PG_INTEGRITY
DB_READ_ERRORS = (sqlite3.DatabaseError, TypeError) + PG_DRIVER_ERRORS

# id 를 자동으로 매기는 테이블 — PostgreSQL 에서는 INSERT 뒤 RETURNING id 로 받는다.
_PG_ID_TABLES = ("comments", "zone_sessions", "zone_photos", "wishes", "album_photos",
                 "meeting_reviews", "board_events")


def _pg_dsn():
    """DATABASE_URL 을 psycopg 가 읽는 주소로 다듬는다."""
    url = DB_URL_RAW
    if url.startswith("postgres://"):          # 예전 형식(Heroku·Render) 정규화
        url = "postgresql://" + url[len("postgres://"):]
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        query = parts.query or ""
    except ValueError:
        return url
    if "sslmode=" not in query and host not in ("", "localhost", "127.0.0.1", "::1"):
        # Neon·Supabase 는 SSL 을 요구한다.  주소에 없으면 require 로 붙여 준다.
        url += ("&" if query else "?") + "sslmode=require"
    return url


def _pg_rewrite(sql):
    """SQLite 문법 한 문장을 PostgreSQL 에서 돌아가는 문장으로 고친다."""
    text = sql.strip()
    head = re.match(r"(?is)^insert\s+or\s+ignore\s+into\b", text)
    if head:
        text = "INSERT INTO " + text[head.end():].lstrip()
        if "on conflict" not in text.lower():
            text = text.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    text = re.sub(r"(?i)\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
                  "BIGSERIAL PRIMARY KEY", text)
    text = re.sub(r"(?i)\bBLOB\b", "BYTEA", text)
    return text


def _pg_bind(sql):
    """? 를 %s 로 바꾸고, 문자열 안의 % 는 psycopg 규칙(%%)에 맞춘다."""
    out = []
    in_str = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if in_str:
            if ch == "'":
                if i + 1 < len(sql) and sql[i + 1] == "'":
                    out.append("''")
                    i += 2
                    continue
                in_str = False
                out.append(ch)
            else:
                out.append("%%" if ch == "%" else ch)
        elif ch == "'":
            in_str = True
            out.append(ch)
        elif ch == "?":
            out.append("%s")
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


_PG_IDLE = []                     # 쉬고 있는 연결 (요청마다 새로 접속하지 않게)
_PG_LOCK = threading.Lock()


def _pg_raw_connect():
    raw = psycopg.connect(_pg_dsn(), row_factory=dict_row, connect_timeout=10)
    try:
        with raw.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS app_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        raw.commit()
    except psycopg.Error:         # 다른 워커가 먼저 만든 경우
        raw.rollback()
    return raw


def _pg_checkout():
    while True:
        with _PG_LOCK:
            raw = _PG_IDLE.pop() if _PG_IDLE else None
        if raw is None:
            return _pg_raw_connect()
        if not raw.closed and not getattr(raw, "broken", False):
            return raw
        try:
            raw.close()
        except Exception:
            pass


def _pg_checkin(raw):
    """쓰고 난 연결을 다음 요청이 이어 쓰게 돌려놓는다."""
    try:
        if raw.closed:
            return
        raw.rollback()            # 남아 있을 트랜잭션을 닫아 둔다
    except Exception:
        try:
            raw.close()
        except Exception:
            pass
        return
    with _PG_LOCK:
        if len(_PG_IDLE) < PG_POOL_MAX:
            _PG_IDLE.append(raw)
            return
    try:
        raw.close()
    except Exception:
        pass


class _PgRows:
    """이미 읽어 둔 결과를 sqlite3 커서처럼 다룰 수 있게 감싼다."""

    def __init__(self, rows, lastrowid=None, rowcount=0):
        self._rows = list(rows or [])
        self._i = 0
        self.lastrowid = lastrowid
        self.rowcount = rowcount

    def fetchone(self):
        if self._i >= len(self._rows):
            return None
        row = self._rows[self._i]
        self._i += 1
        return row

    def fetchall(self):
        rows = self._rows[self._i:]
        self._i = len(self._rows)
        return rows

    def __iter__(self):
        return iter(self.fetchall())


class PgConn:
    """psycopg 연결을 sqlite3.Connection 처럼 쓰게 해 주는 얇은 껍데기."""

    backend = "postgresql"

    def __init__(self, raw):
        self.raw = raw
        self._done = False

    # -- SQL 실행 ----------------------------------------------------
    def execute(self, sql, params=()):
        text = _pg_rewrite(sql)
        if re.match(r"(?is)^pragma\b", text):
            return self._pragma(text)
        want_id = False
        m = re.match(r"(?is)^insert\s+into\s+([a-z_][a-z0-9_]*)", text)
        if m and m.group(1).lower() in _PG_ID_TABLES and "returning" not in text.lower():
            text = text.rstrip().rstrip(";") + " RETURNING id"
            want_id = True
        params = tuple(params) if params else ()
        cur = self.raw.cursor()
        cur.execute(_pg_bind(text) if params else text, params or None)
        if want_id:
            row = cur.fetchone()
            cur.close()
            wid = int(row["id"]) if row else None
            return _PgRows([], lastrowid=wid, rowcount=1 if wid is not None else 0)
        rows = cur.fetchall() if cur.description is not None else []
        count = cur.rowcount
        cur.close()
        return _PgRows(rows, rowcount=count)

    def _pragma(self, text):
        """PostgreSQL 에는 없는 PRAGMA 중 앱이 쓰는 것만 흉내 낸다."""
        flat = text.lower().replace(" ", "")
        if "user_version" in flat:
            if "=" in text:                       # PRAGMA user_version=5
                val = re.sub(r"[^0-9]", "", text.split("=", 1)[1]) or "0"
                cur = self.raw.cursor()
                cur.execute(
                    "INSERT INTO app_meta(k, v) VALUES('schema_version', %s) "
                    "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (val,))
                cur.close()
                return _PgRows([], rowcount=1)
            try:                                  # PRAGMA user_version
                cur = self.raw.cursor()
                cur.execute("SELECT v FROM app_meta WHERE k='schema_version'")
                row = cur.fetchone()
                cur.close()
            except Exception:
                self.raw.rollback()
                row = None
            version = int(row["v"]) if row and row["v"] else 0
            return _PgRows([(version,)])
        if "table_info" in flat:
            found = re.search(r"\(([^)]*)\)", text)
            table = (found.group(1) if found else "").strip(" '\"")
            cur = self.raw.cursor()
            cur.execute(
                "SELECT column_name AS name, data_type AS type, "
                "is_nullable AS notnull, column_default AS dflt_value "
                "FROM information_schema.columns "
                "WHERE table_name = %s AND table_schema = current_schema()", (table,))
            rows = cur.fetchall()
            cur.close()
            return _PgRows(rows)
        return _PgRows([])            # busy_timeout·journal_mode 등은 할 일이 없다

    def executescript(self, script):
        """DDL 묶음.  한 문장씩 실행해서 어디서 틀렸는지도 알 수 있게 한다."""
        text = _pg_rewrite(script)
        for stmt in text.split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            cur = self.raw.cursor()
            cur.execute(stmt)
            cur.close()
        return _PgRows([])

    def commit(self):
        self.raw.commit()

    def rollback(self):
        try:
            self.raw.rollback()
        except Exception:
            pass

    def close(self):
        if self._done:
            return
        self._done = True
        _pg_checkin(self.raw)


def pg_db():
    """PostgreSQL 연결 하나 (다 쓰면 close() 로 풀에 돌려준다)."""
    if psycopg is None:
        raise RuntimeError(
            "DATABASE_URL 을 쓰려면 psycopg 가 필요해요. requirements.txt 를 설치해 주세요.")
    return PgConn(_pg_checkout())


# ---------------------------------------------------------------- 웹 로그인 설정
COOKIE_NAME = "wezest_session"
SESSION_DAYS = 90
# 팀 입장 코드: 기본 wezest10core.  대소문자 구분 없이 받는다(wezest10core / WEZEST10CORE).
# 비우면( TEAM_CODE= ) 코드 없이 이름만으로 입장.
TEAM_CODE = os.environ.get("TEAM_CODE", "wezest10core")
# 픽앱(미니앱) 프록시가 붙여 주는 X-User 헤더를 허용할지.  공개 웹에서는 꺼 둔다.
ALLOW_HEADER_AUTH = os.environ.get("ALLOW_HEADER_AUTH", "0") == "1"
# 이 이름으로 들어온 사람을 방장(owner)으로 둔다 (선택).
OWNER_NAME = os.environ.get("OWNER_NAME", "").strip()

GENDERS_DEFAULT = "female"  # 처음 가입한 사람의 캐릭터(프로필에서 바꿀 수 있다)

TOTAL = 10
EMOJIS = ["🔥", "🌟", "🌿", "🎀", "☀️", "💛", "🍀", "🌙", "⚡", "🌸", "🐣", "💎"]
REACTIONS = ["👏", "🔥", "💛"]
PHOTO_RE = re.compile(r"^data:image/(?:jpeg|jpg|png|webp);base64,[A-Za-z0-9+/=]+$")
LINK_BAD = set(" \t\r\n<>\"'`\\")

# 라운지 기분·동작 — 누르면 5초 동안 내 캐릭터가 그 동작을 하고
# 머리 위에 이모지가 뜬다.  다른 접속자 화면에도 같이 보인다.
EMOTES = [
    {"id": "cheer", "emoji": "🙌", "name": "만세"},
    {"id": "dance", "emoji": "💃", "name": "댄스"},
    {"id": "wave", "emoji": "👋", "name": "인사"},
    {"id": "heart", "emoji": "❤️", "name": "하트"},
    {"id": "clap", "emoji": "👏", "name": "박수"},
    {"id": "fire", "emoji": "🔥", "name": "열정"},
]
EMOTE_IDS = {e["id"] for e in EMOTES}
EMOTE_SECONDS = 5

# 암웨이 브랜드 센터(ABC) 안의 체험 존 (3D 실내에 자리를 잡고 있다)
ZONES = [
    {"id": "wish_tree", "name": "소원 트리", "emoji": "🎄",
     "sub": "2027 삿포로 · 소원을 달고 같이 기도해요"},
    {"id": "ride", "name": "25센트 라이드", "emoji": "🚴‍♀️",
     "sub": "10분 타고 10코어 채우는 라이드 존"},
    {"id": "derma", "name": "더마 아키텍트", "emoji": "✨",
     "sub": "10분 케어 · 피부 기록 존"},
    {"id": "shelf", "name": "Amway 제품 상담소", "emoji": "🤖",
     "sub": "AI 제품 상담 · 제품 존"},
    {"id": "cafe", "name": "것모닝 카페", "emoji": "🌅",
     "sub": "것모닝 인증 · 커피 한 잔"},
    {"id": "promo", "name": "프로모션 게시판", "emoji": "📋",
     "sub": "이번 달 암웨이 프로모션을 같이 보는 존"},
    {"id": "pv", "name": "내 사업현황 PV", "emoji": "📊",
     "sub": "암웨이 LOS MAP에서 이번 달 PV·후원 실적을 확인해요"},
    {"id": "soop", "name": "SOOP 미팅존", "emoji": "💻",
     "sub": "월·목 10:30~12:00 · 19:30~21:00 온라인 미팅"},
    {"id": "album", "name": "WEZEST 사진첩", "emoji": "📸",
     "sub": "우리가 같이 찍은 사진을 모아 두는 게시판"},
    {"id": "queen", "name": "퀸쿡존", "emoji": "🍳",
     "sub": "암웨이 퀸 냄비로 한 그릇 · 레시피 보고 같이 요리해요"},
    {"id": "sofa", "name": "중앙 소파", "emoji": "🛋️",
     "sub": "중앙 러그 위 · 여럿이 옹기종기 모여 앉는 자리"},
    {"id": "book", "name": "책읽기존", "emoji": "📖",
     "sub": "타이머 10분 이상 읽고 멈추면 책 읽기 도장 자동 체크"},
    {"id": "audio", "name": "음원듣기존", "emoji": "🎧",
     "sub": "타이머 20분 이상 들으면 음원듣기 도장 자동 체크"},
    {"id": "reflexer", "name": "리플렉서 발마사지존", "emoji": "🦶",
     "sub": "타이머 10분 이상이면 제품 애용 도장 자동 체크"},
    {"id": "event", "name": "이벤트존", "emoji": "💎",
     "sub": "이번달 10코어 1등에게는 한정판 다이아몬드 머리띠를 드려요"},
    {"id": "board", "name": "전광판", "emoji": "📺",
     "sub": "실시간 리더들의 10코어 현황 중계"},
]
ZONE_MAP = {z["id"]: z for z in ZONES}

# 앉을 수 있는 자리 (존 자리 + 중앙 소파 6석).  빈 문자열은 '서 있음'.
SEAT_IDS = {"ride", "ride1", "ride2", "ride3", "derma", "shelf", "cafe", "promo",
            "queen", "award", "wish_tree", "sofa", "book", "audio", "reflexer",
            "event", "board", "pv", "album"} | {"sofa%d" % i for i in range(1, 7)} \
           | {"soop%d" % i for i in range(1, 6)}

# 실시간 접속 — 마지막 신호(하트비트)가 이 시간 안이면 라운지에 있는 사람으로 본다.
# 앱이 0.5초마다 하트비트를 보내므로 접속 중인 사람은 끊기지 않고, 퇴장 신호가
# 유실돼도 8초 안에는 저절로 라운지에서 사라진다.
ONLINE_WINDOW = 8


def clean_seat(value):
    """lounge.seat 에 저장할 수 있는 자리 이름만 통과시킨다."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("자리를 읽지 못했어요")
    value = value.strip()
    if not value:
        return ""
    if value not in SEAT_IDS:
        raise ValueError("그 자리에는 앉을 수 없어요")
    return value
AWARD_ZONE = {"id": "award", "name": "명예의 단상", "emoji": "🏆",
              "sub": "이번 달 활동 점수 TOP 3"}

# 코인 상점: 의상(outfit) · 헤어(hair) · 악세서리(acc)
SHOP = [
    # 의상
    {"id": "tee_basic", "kind": "outfit", "name": "기본 티셔츠", "price": 0, "emoji": "👕", "gender": "unisex"},
    {"id": "shirt_white", "kind": "outfit", "name": "화이트 셔츠+슬랙스", "price": 1000, "emoji": "👔", "gender": "unisex"},
    {"id": "hoodie_coral", "kind": "outfit", "name": "코랄 후드", "price": 1200, "emoji": "🧥", "gender": "unisex"},
    {"id": "sweat_sport", "kind": "outfit", "name": "스포티 맨투맨", "price": 1400, "emoji": "🧢", "gender": "unisex"},
    {"id": "jersey_sport", "kind": "outfit", "name": "스포티 져지", "price": 1500, "emoji": "🏀", "gender": "unisex"},
    {"id": "blazer_navy", "kind": "outfit", "name": "네이비 블레이저", "price": 1800, "emoji": "🥼", "gender": "unisex"},
    {"id": "dress_aline", "kind": "outfit", "name": "A라인 원피스", "price": 1900, "emoji": "👗", "gender": "female"},
    {"id": "suit_dandy", "kind": "outfit", "name": "댄디 수트", "price": 2000, "emoji": "🤵", "gender": "unisex"},
    {"id": "dress_flower", "kind": "outfit", "name": "플라워 원피스", "price": 2200, "emoji": "🌸", "gender": "female"},
    {"id": "suit_gold", "kind": "outfit", "name": "골드 수트", "price": 2400, "emoji": "✨", "gender": "unisex"},
    # 의상 — 프리미엄 Amway 로고 복장 (옷장에서 가장 비싼 옷)
    {"id": "tee_gutmorning", "kind": "outfit", "name": "것모닝 로고 티셔츠", "price": 3000, "emoji": "☀️", "gender": "unisex", "brand": "Amway", "amway": True},
    {"id": "tee_ride25", "kind": "outfit", "name": "25센트 라이드 로고 티셔츠", "price": 3500, "emoji": "🚴", "gender": "unisex", "brand": "Amway", "amway": True},
    {"id": "apron_queen", "kind": "outfit", "name": "퀸 로고 빨간 앞치마", "price": 4000, "emoji": "🍳", "gender": "unisex", "brand": "Amway", "amway": True},
    {"id": "tee_wezest", "kind": "outfit", "name": "WEZEST 옐로 로고 티셔츠", "price": 3200, "emoji": "💛", "gender": "unisex", "brand": "Amway", "amway": True},
    # 의상 — 남자
    {"id": "polo_navy", "kind": "outfit", "name": "네이비 폴로 카라티", "price": 1000, "emoji": "👕", "gender": "male"},
    {"id": "jacket_denim", "kind": "outfit", "name": "데님 자켓", "price": 1200, "emoji": "🧥", "gender": "male"},
    {"id": "knit_gray", "kind": "outfit", "name": "그레이 니트+슬랙스", "price": 1300, "emoji": "🧶", "gender": "male"},
    {"id": "cardigan_charcoal", "kind": "outfit", "name": "차콜 가디건", "price": 1400, "emoji": "🧥", "gender": "male"},
    {"id": "turtleneck_black", "kind": "outfit", "name": "블랙 터틀넥", "price": 1500, "emoji": "🖤", "gender": "male"},
    # 헤어
    {"id": "hair_bob", "kind": "hair", "name": "단발 보브", "price": 0, "emoji": "💇‍♀️", "gender": "female"},
    {"id": "hair_m_short", "kind": "hair", "name": "단정 크롭컷", "price": 0, "emoji": "💇‍♂️", "gender": "male"},
    {"id": "hair_dandy", "kind": "hair", "name": "댄디 숏컷", "price": 0, "emoji": "🧑‍💼", "gender": "male"},
    {"id": "hair_short", "kind": "hair", "name": "시크 숏컷", "price": 1000, "emoji": "✂️", "gender": "female"},
    {"id": "hair_long", "kind": "hair", "name": "내추럴 롱헤어", "price": 1000, "emoji": "💁‍♀️", "gender": "female"},
    {"id": "hair_sidepart", "kind": "hair", "name": "가르마 펌", "price": 1200, "emoji": "🧑‍💼", "gender": "male"},
    {"id": "hair_pony", "kind": "hair", "name": "하이 포니테일", "price": 1300, "emoji": "🎀", "gender": "female"},
    {"id": "hair_wolf", "kind": "hair", "name": "스포티 리프컷", "price": 1300, "emoji": "🧑‍🎤", "gender": "male"},
    {"id": "hair_bun", "kind": "hair", "name": "똥머리", "price": 1400, "emoji": "🍡", "gender": "female"},
    {"id": "hair_twintail", "kind": "hair", "name": "리본 양갈래", "price": 1600, "emoji": "👧", "gender": "female"},
    {"id": "hair_wave", "kind": "hair", "name": "웨이브 펌", "price": 1800, "emoji": "🌊", "gender": "female"},
    # 헤어 — 남자
    {"id": "hair_m_buzz", "kind": "hair", "name": "깔끔 버즈컷", "price": 1000, "emoji": "💈", "gender": "male"},
    {"id": "hair_m_ash_twoblock", "kind": "hair", "name": "애쉬 브라운 투블럭", "price": 1100, "emoji": "💈", "gender": "male"},
    {"id": "hair_m_dark_comma", "kind": "hair", "name": "다크 쉼표머리", "price": 1200, "emoji": "💈", "gender": "male"},
    {"id": "hair_m_gold_regent", "kind": "hair", "name": "골드 리젠트 펌", "price": 1300, "emoji": "💈", "gender": "male"},
    {"id": "hair_m_silver_guys", "kind": "hair", "name": "실버 애쉬 애즈펌", "price": 1500, "emoji": "💈", "gender": "male"},
    {"id": "hair_m_burgundy_wave", "kind": "hair", "name": "버건디 댄디 웨이브", "price": 1700, "emoji": "💈", "gender": "male"},
    {"id": "hair_m_twoblock", "kind": "hair", "name": "투블럭 컷", "price": 1000, "emoji": "✂️", "gender": "male"},
    {"id": "hair_m_regent", "kind": "hair", "name": "리젠트 펌", "price": 1200, "emoji": "💈", "gender": "male"},
    {"id": "hair_m_guys", "kind": "hair", "name": "애즈 펌", "price": 1400, "emoji": "🧑‍🎤", "gender": "male"},
    {"id": "hair_m_slick", "kind": "hair", "name": "포마드 슬릭백", "price": 1500, "emoji": "🎩", "gender": "male"},
    # 악세서리
    {"id": "acc_none", "kind": "acc", "name": "꾸미지 않음", "price": 0, "emoji": "·", "gender": "unisex"},
    {"id": "ribbon_red", "kind": "acc", "name": "빨간 리본", "price": 1000, "emoji": "🎀", "gender": "female"},
    {"id": "glasses_sun", "kind": "acc", "name": "선글라스", "price": 1100, "emoji": "🕶️", "gender": "unisex"},
    {"id": "band_sport", "kind": "acc", "name": "운동 머리띠", "price": 1100, "emoji": "🥎", "gender": "unisex"},
    {"id": "beret_cream", "kind": "acc", "name": "크림 베레모", "price": 1200, "emoji": "🧢", "gender": "female"},
    {"id": "wings_angel", "kind": "acc", "name": "천사 날개", "price": 2000, "emoji": "🪽", "gender": "unisex"},
    {"id": "crown_diamond", "kind": "acc", "name": "다이아 왕관", "price": 2400, "emoji": "👑", "gender": "unisex"},
    # 악세서리 — 남자 · 공용
    {"id": "glasses_round_gold", "kind": "acc", "name": "골드 라운드 안경", "price": 1100, "emoji": "👓", "gender": "unisex"},
    {"id": "glasses_black", "kind": "acc", "name": "블랙 뿔테 안경", "price": 1000, "emoji": "👓", "gender": "male"},
    {"id": "glasses_gold", "kind": "acc", "name": "골드 메탈 안경", "price": 1100, "emoji": "👓", "gender": "male"},
    {"id": "glasses_silver", "kind": "acc", "name": "실버 안경", "price": 1100, "emoji": "👓", "gender": "male"},
    {"id": "sun_brown", "kind": "acc", "name": "브라운 선글라스", "price": 1300, "emoji": "🕶️", "gender": "male"},
    {"id": "cap_ball", "kind": "acc", "name": "볼캡 야구모자", "price": 1200, "emoji": "🧢", "gender": "male"},
    {"id": "cap_olive", "kind": "acc", "name": "올리브 볼캡", "price": 1200, "emoji": "🧢", "gender": "male"},
    {"id": "beanie_navy", "kind": "acc", "name": "네이비 비니", "price": 1200, "emoji": "🧶", "gender": "male"},
    {"id": "headset_bt", "kind": "acc", "name": "블루투스 헤드셋", "price": 1400, "emoji": "🎧", "gender": "male"},
    {"id": "headset_silver", "kind": "acc", "name": "실버 헤드셋", "price": 1400, "emoji": "🎧", "gender": "male"},
    {"id": "scarf_white", "kind": "acc", "name": "화이트 스카프", "price": 1200, "emoji": "🧣", "gender": "male"},
    {"id": "scarf_black", "kind": "acc", "name": "블랙 스카프", "price": 1200, "emoji": "🧣", "gender": "male"},
    {"id": "tiepin_gold", "kind": "acc", "name": "골드 넥타이 핀", "price": 1000, "emoji": "✨", "gender": "male"},
    # 악세서리 — 크리스마스 계절 이벤트 (공용)
    {"id": "santa_hat", "kind": "acc", "name": "크리스마스 산타모자", "price": 1200, "emoji": "🎅",
     "gender": "unisex", "event": "🎄 겨울 이벤트"},
    {"id": "tree_hat", "kind": "acc", "name": "크리스마스 트리모자", "price": 1400, "emoji": "🎄",
     "gender": "unisex", "event": "🎄 겨울 이벤트"},
    {"id": "rudolph_band", "kind": "acc", "name": "루돌프 머리띠", "price": 1100, "emoji": "🦌",
     "gender": "unisex", "event": "🎄 겨울 이벤트"},
    # 표정
    {"id": "face_bright", "kind": "face", "name": "초롱초롱", "price": 0, "emoji": "👀", "gender": "unisex"},
    {"id": "face_smile", "kind": "face", "name": "반달 눈웃음", "price": 1000, "emoji": "😊", "gender": "unisex"},
    {"id": "face_wink", "kind": "face", "name": "윙크", "price": 1200, "emoji": "😉", "gender": "unisex"},
    {"id": "face_chic", "kind": "face", "name": "시크 눈매", "price": 1200, "emoji": "😎", "gender": "unisex"},
    {"id": "face_grin", "kind": "face", "name": "활짝 웃음", "price": 1400, "emoji": "😄", "gender": "unisex"},
    {"id": "face_heart", "kind": "face", "name": "하트 눈빛", "price": 1500, "emoji": "😍", "gender": "unisex"},
    {"id": "face_fire", "kind": "face", "name": "불타는 눈빛", "price": 1500, "emoji": "🔥", "gender": "unisex"},
    # 가방
    {"id": "bag_none", "kind": "bag", "name": "가방 없음", "price": 0, "emoji": "—", "gender": "unisex"},
    {"id": "bag_eco", "kind": "bag", "name": "데일리 에코백", "price": 1000, "emoji": "🛍️", "gender": "unisex"},
    {"id": "bag_backpack", "kind": "bag", "name": "스포티 백팩", "price": 1200, "emoji": "🎒", "gender": "unisex"},
    {"id": "bag_cross", "kind": "bag", "name": "크로스백", "price": 1400, "emoji": "👝", "gender": "female"},
    {"id": "bag_tote", "kind": "bag", "name": "미니 토트백", "price": 1600, "emoji": "👛", "gender": "female"},
    {"id": "bag_chain", "kind": "bag", "name": "골드 체인백", "price": 2000, "emoji": "✨", "gender": "female"},
    # 가방 — 남자 · 공용
    {"id": "bag_tote_black", "kind": "bag", "name": "블랙 토트백", "price": 1400, "emoji": "👜", "gender": "unisex"},
    {"id": "bag_messenger", "kind": "bag", "name": "남자 메신저백", "price": 1200, "emoji": "💼", "gender": "male"},
    {"id": "bag_sling", "kind": "bag", "name": "블랙 슬링백", "price": 1300, "emoji": "👝", "gender": "male"},
    {"id": "bag_brief", "kind": "bag", "name": "가죽 브리프케이스", "price": 1600, "emoji": "💼", "gender": "male"},
    {"id": "bag_camel_tote", "kind": "bag", "name": "카멜 가죽 토트", "price": 1500, "emoji": "👜", "gender": "male"},
    {"id": "bag_navy_backpack", "kind": "bag", "name": "네이비 백팩", "price": 1300, "emoji": "🎒", "gender": "male"},
    {"id": "bag_olive_cross", "kind": "bag", "name": "올리브 카키 크로스백", "price": 1400, "emoji": "👝", "gender": "male"},
    {"id": "bag_silver_laptop", "kind": "bag", "name": "실버 그레이 노트북 백", "price": 1700, "emoji": "💻", "gender": "male"},
    {"id": "bag_burgundy_sling", "kind": "bag", "name": "버건디 슬링백", "price": 1200, "emoji": "👝", "gender": "male"},
    # 신발
    {"id": "shoes_basic", "kind": "shoes", "name": "기본 단화", "price": 0, "emoji": "👞", "gender": "unisex"},
    {"id": "shoes_sneaker", "kind": "shoes", "name": "화이트 스니커즈", "price": 1000, "emoji": "👟", "gender": "unisex"},
    {"id": "shoes_run", "kind": "shoes", "name": "코랄 러닝화", "price": 1200, "emoji": "🏃", "gender": "unisex"},
    {"id": "shoes_loafer", "kind": "shoes", "name": "클래식 로퍼", "price": 1400, "emoji": "🥿", "gender": "unisex"},
    {"id": "shoes_boots", "kind": "shoes", "name": "롱부츠", "price": 1600, "emoji": "👢", "gender": "female"},
    {"id": "shoes_gold", "kind": "shoes", "name": "골드 슈즈", "price": 1800, "emoji": "🥠", "gender": "female"},
    # 신발 — 남자
    {"id": "shoes_navy", "kind": "shoes", "name": "네이비 스니커즈", "price": 1100, "emoji": "👟", "gender": "male"},
    {"id": "shoes_chelsea", "kind": "shoes", "name": "첼시 부츠", "price": 1500, "emoji": "👢", "gender": "male"},
    # 손 소품 — 손에 들고 다니는 것 (공용)
    {"id": "hand_none", "kind": "hand", "name": "빈손", "price": 0, "emoji": "—", "gender": "unisex"},
    {"id": "hand_pencil", "kind": "hand", "name": "노란 연필", "price": 1000, "emoji": "✏️", "gender": "unisex"},
    {"id": "hand_derma", "kind": "hand", "name": "더마 아키텍트", "price": 1500, "emoji": "✨", "gender": "unisex", "brand": "Amway"},
    {"id": "hand_heart", "kind": "hand", "name": "분홍 하트봉", "price": 1200, "emoji": "💖", "gender": "unisex"},
    {"id": "hand_star", "kind": "hand", "name": "금빛 별봉", "price": 1200, "emoji": "⭐", "gender": "unisex"},
    # 것모닝 쉐이커 자리에 뉴트리라이트 푸로틴 통 (id는 입고 있던 사람 호환을 위해 그대로)
    {"id": "hand_shaker", "kind": "hand", "name": "뉴트리라이트 푸로틴", "price": 1300, "emoji": "🌿", "gender": "unisex", "brand": "Amway"},
    # 손 소품 — 국자 · 프리미엄 로고 풍선 4종 (2026-12)
    {"id": "hand_ladle", "kind": "hand", "name": "스테인리스 국자", "price": 1600, "emoji": "🥣", "gender": "unisex"},
    {"id": "hand_bal_amway", "kind": "hand", "name": "Amway 로고 풍선", "price": 2000, "emoji": "🎈", "gender": "unisex", "brand": "Amway", "amway": True},
    {"id": "hand_bal_gut", "kind": "hand", "name": "것모닝 로고 풍선", "price": 2000, "emoji": "🎈", "gender": "unisex", "brand": "Amway", "amway": True},
    {"id": "hand_bal_ride", "kind": "hand", "name": "25센트 라이드 풍선", "price": 2000, "emoji": "🎈", "gender": "unisex", "brand": "Amway", "amway": True},
    {"id": "hand_bal_wezest", "kind": "hand", "name": "WEZEST 로고 풍선", "price": 2000, "emoji": "🎈", "gender": "unisex", "brand": "Amway", "amway": True},
    # 2026-12 요청: 남녀 의상·소품 색/모양 다양화
    {"id": "dress_mint", "kind": "outfit", "name": "민트 플레어 원피스", "price": 2100, "emoji": "👗", "gender": "female"},
    {"id": "dress_lavender", "kind": "outfit", "name": "라벤더 롱드레스", "price": 2300, "emoji": "💜", "gender": "female"},
    {"id": "knit_pink", "kind": "outfit", "name": "핑크 니트+스커트", "price": 1700, "emoji": "🌸", "gender": "female"},
    {"id": "jacket_olive_m", "kind": "outfit", "name": "올리브 워크자켓", "price": 1600, "emoji": "🧥", "gender": "male"},
    {"id": "shirt_stripe_m", "kind": "outfit", "name": "스트라이프 셔츠", "price": 1400, "emoji": "👔", "gender": "male"},
    {"id": "hoodie_mustard", "kind": "outfit", "name": "머스타드 후드", "price": 1500, "emoji": "💛", "gender": "unisex"},
    {"id": "acc_pearl_pin", "kind": "acc", "name": "진주 헤어핀", "price": 1200, "emoji": "🤍", "gender": "female"},
    {"id": "acc_star_earring", "kind": "acc", "name": "별 귀걸이", "price": 1300, "emoji": "⭐", "gender": "female"},
    {"id": "acc_cap_red", "kind": "acc", "name": "레드 볼캡", "price": 1200, "emoji": "🧢", "gender": "unisex"},
    {"id": "acc_bucket_denim", "kind": "acc", "name": "데님 버킷햇", "price": 1400, "emoji": "👒", "gender": "unisex"},
    {"id": "bag_mint_cross", "kind": "bag", "name": "민트 크로스백", "price": 1500, "emoji": "👜", "gender": "female"},
    {"id": "shoes_red_run", "kind": "shoes", "name": "레드 러닝화", "price": 1300, "emoji": "👟", "gender": "unisex"},
    {"id": "hand_book", "kind": "hand", "name": "읽던 책", "price": 1100, "emoji": "📖", "gender": "unisex"},
    {"id": "hand_headphone", "kind": "hand", "name": "음원 헤드폰", "price": 1400, "emoji": "🎧", "gender": "unisex"},
    # 월말 이벤트 전용 — 상점에서 살 수 없고 1등에게만 지급된다
    {"id": "acc_diamond_headband", "kind": "acc", "name": "한정판 다이아몬드 머리띠", "price": 0, "emoji": "💎", "gender": "unisex", "event": "💎 월간 10코어 1등 한정판", "event_only": True},
]
SHOP_MAP = {i["id"]: i for i in SHOP}
FREE_ITEMS = ["tee_basic", "acc_none", "hair_bob", "hair_m_short", "hair_dandy",
              "face_bright", "bag_none", "shoes_basic", "hand_none"]
DEFAULT_HAIR = "hair_bob"
MALE_HAIR = "hair_m_short"
GENDERS = ("female", "male")
# 꾸미기 슬롯 — hand(손 소품)는 나중에 더한 슬롯이라 예전 저장값에는 키가 없다.
# fit_of()가 빠진 키를 기본값으로 채우므로 기존 사용자 데이터는 그대로 살아 있다.
FIT_DEFAULTS = {"outfit": "tee_basic", "acc": "acc_none", "hair": DEFAULT_HAIR,
                "face": "face_bright", "bag": "bag_none", "shoes": "shoes_basic",
                "hand": "hand_none"}
# 성별에 맞는 기본 아이템 (성별을 바꿀 때 안전하게 돌아갈 자리)
GENDER_FIT_DEFAULTS = {
    "outfit": {"female": "tee_basic", "male": "tee_basic"},
    "acc": {"female": "acc_none", "male": "acc_none"},
    "hair": {"female": DEFAULT_HAIR, "male": MALE_HAIR},
    "face": {"female": "face_bright", "male": "face_bright"},
    "bag": {"female": "bag_none", "male": "bag_none"},
    "shoes": {"female": "shoes_basic", "male": "shoes_basic"},
    "hand": {"female": "hand_none", "male": "hand_none"},
}


def item_fits_gender(item_id, gender):
    """male·female 전용 아이템은 그 성별만, unisex는 둘 다 쓸 수 있다."""
    item = SHOP_MAP.get(item_id)
    if not item:
        return False
    return item.get("gender", "unisex") in ("unisex", gender or "female")


def fit_for_gender(fit, gender):
    """지금 성별에 쓸 수 없는 아이템은 그 성별의 기본 아이템으로 바꾼다."""
    gender = gender if gender in GENDERS else "female"
    out = {}
    for kind, fallback in FIT_DEFAULTS.items():
        item = fit.get(kind) if isinstance(fit, dict) else None
        if item not in SHOP_MAP or SHOP_MAP[item]["kind"] != kind:
            item = GENDER_FIT_DEFAULTS[kind][gender]
        elif not item_fits_gender(item, gender):
            item = GENDER_FIT_DEFAULTS[kind][gender]
        out[kind] = item
    return out

# ------------------------------------------------------------ 프로모션 게시판
# 2026년 12월 한국암웨이 프로모션 — 코드에 그대로 넣어 두어서
# 인터넷이 막혀도(공유 모드·오프라인) 게시판이 늘 똑같이 보이게 한다.
PROMO_MONTH = "2026년 12월"
PROMOTIONS = [
    {
        "id": "echinacea",
        "emoji": "🌿",
        "tone": "green",
        "title": "이뮤니티 에키네시아",
        "badge": "12/3부터",
        "price": "168,000원",
        "pv": "85,840 PV",
        "period": "12월 3일 ~ 판매 종료까지",
        "point": "환절기 컨디션 관리로 가장 많이 찾는 기본템",
        "tip": "재고가 빨리 빠져요. 오전 9시 이후에 주문하는 게 안전해요.",
    },
    {
        "id": "core",
        "emoji": "💙",
        "tone": "blue",
        "title": "CORE 프로모션",
        "badge": "12/15 09:00",
        "price": "102,140 ~ 119,390 PV",
        "pv": "세트별 상이",
        "period": "12월 15일 09:00 ~",
        "point": "새해 컨디션 시즌, 가장 기다리는 CORE 세트",
        "tip": "오픈 시간에 맞춰 미리 담아 두면 좋아요.",
    },
    {
        "id": "core_challenge",
        "emoji": "🏅",
        "tone": "gold",
        "title": "CORE 챌린지",
        "badge": "12/15 ~ 1/4",
        "price": "스포츠타월 증정",
        "pv": "",
        "period": "12월 15일 ~ 1월 4일",
        "point": "CORE를 구매한 팀원에게 스포츠타월을 드려요",
        "tip": "CORE 프로모션과 같이 보면 좋아요.",
    },
    {
        "id": "airfilter",
        "emoji": "🌀",
        "tone": "sky",
        "title": "환승에어 필터",
        "badge": "상시",
        "price": "엣모스피어 334,000원 · 스카이 349,000원 · 블루 220,000원",
        "pv": "엣모스피어 153,200 PV · 스카이 160,900 PV",
        "period": "12월 상시",
        "point": "쓰던 공기청정기를 암웨이 필터로 바꾸는 혜택",
        "tip": "기존 청정기 고객님께 먼저 안내해 보세요.",
    },
    {
        "id": "optimist",
        "emoji": "💧",
        "tone": "mint",
        "title": "옵티미스트 안심촉촉",
        "badge": "필터 증정",
        "price": "450,000원",
        "pv": "183,880 PV",
        "period": "12월 상시 (재고 소진 시까지)",
        "point": "워셔블 필터 1개를 더 드려요",
        "tip": "건조한 겨울철 가습기 상담에 딱 맞아요.",
    },
    {
        "id": "milkthistle",
        "emoji": "🌾",
        "tone": "amber",
        "title": "밀크씨슬 이엑스",
        "badge": "12/15 종료 예정",
        "price": "138,000원",
        "pv": "70,440 PV",
        "period": "연말 프로모션 · 12월 15일 판매 종료 예정",
        "point": "연말 챙기기 좋은 간 건강 기본템",
        "tip": "종료 예고일과 실제 종료일이 다를 수 있어요. 미리 주문하세요.",
    },
    {
        "id": "hyundaicard",
        "emoji": "💳",
        "tone": "rose",
        "title": "현대카드 이벤트",
        "badge": "12월",
        "price": "무이자 할부",
        "pv": "",
        "period": "12월 1일 ~ 12월 31일",
        "point": "12월 결제하면 무이자 할부 혜택",
        "tip": "카드별 적용 기간은 결제 화면에서 한 번 더 확인해 주세요.",
    },
]
PROMO_CACHE = os.path.join(DATA_DIR, "promotions.json")
PROMO_LIVE_URL = "https://r.jina.ai/https://www.amway.co.kr/"
PROMO_KEYWORDS = ("프로모션", "이벤트", "증정", "공지", "쿠킹", "CORE", "에키네시아")
# 코인 규칙 (2026-12-10 사용자 확정)
#  · 도장 하나를 찍을 때마다 +1 (취소하면 -1, 잔액은 0 아래로 내려가지 않는다)
#  · 10개를 다 채우고 오늘 인증(피드)을 올렸을 때만 +10 (하루 한 번, 인증을 지우면 회수)
STAMP_COIN = 1
FEED_BONUS = 10
ZONE_COIN = 20

# 기본 자리: 라운지 맵 위에 처음 들어온 사람이 겹치지 않게 서는 자리 (x%, y%)
MOVE_SPOTS = [
    (50.0, 60.0), (43.0, 63.0), (57.0, 64.0), (37.0, 56.0),
    (63.0, 55.0), (50.0, 68.0), (34.0, 63.0), (66.0, 63.0),
    (45.0, 52.0), (55.0, 70.0),
]

# ------------------------------------------------------------ 제품 상담소
# 초보자도 바로 알아듣는 말로 답한다. 가격·PV는 2026년 12월 한국암웨이
# 주문 화면 기준으로 확인한 값이고, 바뀔 수 있어서 답변마다 한 번 더 확인하라고 알려 준다.
PRODUCTS = [
    {
        "id": "doublex",
        "name": "더블엑스",
        "emoji": "💊",
        "keys": ("더블엑스", "더블 엑스", "doublex", "double x", "종합비타민", "비타민", "기본 영양"),
        "lead": "하루 두 번, 한 포씩 먹는 뉴트리라이트 종합비타민·미네랄이에요. 처음 시작하는 분들이 가장 먼저 사는 기본템이에요.",
        "points": (
            "골드(비타민)·실버(미네랄)·그린(식물영양소) 세 팩으로 나뉘어 한 팩에 같이 들어 있어요.",
            "비타민 14종, 미네랄 10종에 식물 농축 성분을 더했어요.",
        ),
        "how": "1일 2회, 한 번에 골드·실버·그린 각 2정(총 6정)을 식사할 때 물과 함께 드세요. 아침·저녁 식사에 맞춰 두 번 먹으면 잊지 않기 쉬워요.",
        "price": "31일분(124정×3팩) 91,000원 · PV 46,460 / 10일분(20포) 32,000원 · PV 16,350",
        "caution": "다른 종합비타민을 같이 드신다면 비타민·미네랄이 겹치지 않는지 확인해 주세요. 임신·수유 중이거나 약을 드시면 먼저 전문가와 상담하세요.",
    },
    {
        "id": "gutmorning",
        "name": "것모닝 유산균",
        "emoji": "🌅",
        "keys": ("것모닝", "gut morning", "유산균", "프로바이오틱스", "밸런스 위드인", "마이크로바이옴", "장 건강", "장", "변비"),
        "lead": "'것모닝'은 아침 물 한 잔 + 유산균 + 단백질로 장 건강 루틴을 만드는 암웨이 캠페인이에요. 그 안에 쓰는 유산균이 밸런스 위드인·마이크로바이옴이고, 2026년 9월에 뉴트리라이트 프로바이오틱스가 새로 나왔어요.",
        "points": (
            "밸런스 위드인 더블유(30포)와 마이크로바이옴 1(30포), 뉴트리라이트 프로바이오틱스(90포) 중에서 고를 수 있어요.",
            "프로바이오틱스는 1일 섭취 기준 100억 CFU에, 뉴트리라이트 독점 균주 2종을 포함한 5종 유산균이에요.",
            "아침 단백질은 뉴트리 파이토 푸로틴을 같은 루틴에 넣으면 딱 맞아요.",
        ),
        "how": "아침에 일어나 물 한 잔 → 유산균 1포(찬물이나 찬 음료와 함께) → 푸로틴 한 잔 순서로 시작해 보세요. 유산균은 1일 1회 1포면 충분해요.",
        "price": "밸런스 위드인 더블유 30포 51,000원 · PV 26,070 / 마이크로바이옴 1 30포 52,000원 · PV 26,570 / 푸로틴 900g 85,000원 · PV 43,430",
        "caution": "질환이 있거나 약을 드시는 분, 알레르기 체질은 전문가와 상담 후 드세요. 유산균은 뜨거운 물에 타면 균이 약해질 수 있어 미지근하거나 찬물이 좋아요.",
    },
    {
        "id": "echinacea",
        "name": "이뮤니티 에키네시아",
        "emoji": "🌿",
        "keys": ("에키네시아", "이뮤니티", "면역", "환절기", "감기"),
        "lead": "환절기 면역 관리로 가장 많이 찾는 액상 스틱이에요. 물 없이 한 포 뜯어 먹으면 돼서 들고 다니기 좋아요.",
        "points": (
            "에키네시아추출물 200mg(하루 섭취 기준 100%)에 아연·셀레늄·망간, 비타민 B1·B2·B6·나이아신을 담았어요.",
            "새콤달콤한 엘더베리 맛 액상이라 부담 없이 먹을 수 있어요.",
        ),
        "how": "1일 1회 1포. 8주 이상은 연속으로 먹지 않는 게 제품 안내예요. 8주분을 다 드시면 한 번 쉬어 가세요.",
        "price": "14포(2주) 39,000원 · PV 19,940 / 56포(8주) 129,000원",
        "caution": "영·유아, 어린이, 임산부·수유부, 국화과 알레르기가 있거나 자가면역질환·면역억제제 복용 중이면 드시기 전에 꼭 전문가와 상담하세요.",
    },
    {
        "id": "milkthistle",
        "name": "밀크씨슬 이엑스",
        "emoji": "🌾",
        "keys": ("밀크씨슬", "실리마린", "간 건강", "간", "술"),
        "lead": "간 건강 관리로 찾는 밀크씨슬 제품이에요. 술자리나 야근이 잦은 분들이 기본템으로 많이 챙겨요.",
        "points": (
            "밀크씨슬 추출물(실리마린)을 담은 간 건강 기능성 제품이에요.",
            "한 통이 30일분이라 아침 루틴에 넣기 좋아요.",
        ),
        "how": "1일 1회, 식사 후 물과 함께 드시면 잊지 않기 쉬워요. 제품 라벨에 적힌 섭취량을 따라 주세요.",
        "price": "60정 30일분 46,000원 · PV 23,480 (묶음 프로모션은 게시판을 봐 주세요)",
        "caution": "간 질환이 있거나 약을 드시는 중이면 먼저 전문가와 상담하세요.",
    },
    {
        "id": "protein",
        "name": "뉴트리 파이토 푸로틴",
        "emoji": "🥛",
        "keys": ("푸로틴", "프로틴", "단백질", "쉐이크", "근육"),
        "lead": "아침 것모닝 루틴에 딱 맞는 식물성 단백질 파우더예요. 물이나 우유에 타서 마시면 한 끼가 든든해져요.",
        "points": (
            "900g(약 30일분)과 450g 두 가지예요.",
            "물·우유·두유에 타서 마시고, 요거트나 쉐이크에 넣어도 좋아요.",
        ),
        "how": "제품에 든 스푼으로 1회분을 물 200ml 정도에 타서 드세요. 운동 후나 아침 식사 대용으로 좋아요.",
        "price": "900g 85,000원 · PV 43,430 / 450g 47,000원 · PV 23,990",
        "caution": "우유·대두 알레르기가 있으면 원재료를 먼저 확인해 주세요.",
    },
    {
        "id": "calmag",
        "name": "칼맥 디",
        "emoji": "🦴",
        "keys": ("칼맥", "칼슘", "마그네슘", "뼈", "비타민d"),
        "lead": "칼슘·마그네슘·비타민D를 한 번에 챙기는 기본 제품이에요.",
        "points": (
            "뼈와 치아 형성, 근육·신경 기능에 필요한 칼슘과 마그네슘을 담았어요.",
            "비타민D가 칼슘 흡수를 도와줘요.",
        ),
        "how": "제품 라벨의 1일 섭취량을 식사와 함께 두세 번 나눠 드세요. 한 번에 몰아 먹기보다 나눠 먹는 편이 좋아요.",
        "price": "360정 90일분 82,000원 / 120정 30일분 34,000원",
        "caution": "신장 질환이 있거나 다른 칼슘제를 드신다면 전문가와 상담하세요.",
    },
    {
        "id": "omega3",
        "name": "오메가-3",
        "emoji": "🐟",
        "keys": ("오메가", "오메가3", "혈행", "눈 건강", "epa", "dha"),
        "lead": "혈행·눈 건강 관리로 많이 찾는 오메가-3예요.",
        "points": (
            "오메가-3 밸런스 90일분(360캡슐)과 뉴트리 마린 오메가-3 30일분(120캡슐)이 있어요.",
            "EPA·DHA를 담아 혈행 개선과 눈 건강에 도움을 줄 수 있어요.",
        ),
        "how": "1일 1회 또는 라벨 안내량을 식사 후에 드세요. 비린내가 부담되면 냉장 보관이 도움이 돼요.",
        "price": "오메가-3 밸런스 126,000원 · PV 64,330 / 뉴트리 마린 오메가-3 53,000원 · PV 27,080",
        "caution": "아스피린·항응고제를 드시거나 수술을 앞두고 있으면 먼저 의사와 상담하세요.",
    },
    {
        "id": "artistry",
        "name": "아티스트리 스킨 뉴트리션",
        "emoji": "🧴",
        "keys": ("아티스트리", "스킨 뉴트리션", "스킨케어", "화장품", "세럼", "크림", "피부"),
        "lead": "뉴트리라이트 식물영양을 담은 아티스트리 데일리 스킨케어 라인이에요.",
        "points": (
            "스킨 뉴트리션은 클렌저 → 토너 → 세럼 → 크림 순서의 기본 라인이에요.",
            "수분·탄력·톤처럼 피부 고민에 맞춰 제품을 고를 수 있어요.",
        ),
        "how": "세안 후 토너로 정돈하고 세럼 → 크림 순서로 발라 주세요. 아침에는 자외선 차단제를 꼭 덧발라 주세요.",
        "price": "제품별 가격이 달라요. 주문 화면에서 확인해 주세요.",
        "caution": "처음 쓰는 제품은 팔 안쪽에 소량 발라 24시간 반응을 살펴보세요.",
    },
    {
        "id": "derma",
        "name": "아티스트리 더마 아키텍트",
        "emoji": "✨",
        "keys": ("더마 아키텍트", "더마아키텍트", "디바이스", "뷰티 디바이스", "고주파", "탄력", "주름"),
        "lead": "집에서 탄력 케어를 하는 아티스트리 홈 뷰티 디바이스예요. 의료기기가 아닌 공산품이에요.",
        "points": (
            "스킨 피트니스(주 2회 5분)와 스킨 뉴트리션(매일 3분) 두 가지 모드예요.",
            "고주파·초음파로 탄력 케어를 하고, 스킨케어 성분 흡수를 도와요.",
            "카트리지 교체 없이 쓰고, 거치대에서 충전과 UV 살균을 해요.",
        ),
        "how": "스킨 피트니스는 부스팅 젤과 함께 주 2회 5분, 스킨 뉴트리션은 세럼과 함께 매일 3분(비타민C 모드 90초 + 스킨케어 모드 90초) 사용해요.",
        "price": "구성 전체 1,027,000원 · PV 475,510",
        "caution": "피부 시술 직후거나 피부 질환이 있으면 사용 전에 전문가와 상담하세요.",
    },
    {
        "id": "atmosphere",
        "name": "엣모스피어 스카이·드라이브",
        "emoji": "🌀",
        "keys": ("엣모스피어", "스카이", "드라이브", "공기청정기", "미세먼지", "필터", "환승"),
        "lead": "필터를 갈아 끼우며 쓰는 암웨이 공기청정기 라인이에요. 쓰던 청정기를 암웨이 필터로 바꾸는 '환승에어' 프로모션도 자주 있어요.",
        "points": (
            "스카이는 집진(헤파)필터와 탈취필터를 쓰는 모델이에요.",
            "환승에어 필터 패키지는 기존 공기청정기에 암웨이 필터를 맞춰 쓰는 구성이에요.",
        ),
        "how": "필터는 먼지가 많은 계절에 더 자주 확인해 주세요. 설치·수리는 고객센터(1588-0080)에 물어보면 안내받을 수 있어요.",
        "price": "엣모스피어 스카이 1,590,000원 · PV 812,080 / 환승에어 스카이 필터 패키지 349,000원(12월 프로모션)",
        "caution": "설치형 제품이라 방문 설치로 진행되고, 설치 장소에 콘센트가 없으면 전원선 연장 비용이 따로 들어요.",
    },
    {
        "id": "espring",
        "name": "이스프링 정수기",
        "emoji": "💧",
        "keys": ("이스프링", "정수기", "물"),
        "lead": "필터 성능으로 많이 알려진 암웨이 정수기예요.",
        "points": (
            "퍼싯형과 전환기형이 있어 집 구조에 맞춰 고를 수 있어요.",
            "설치형 제품이라 방문 설치로 진행돼요.",
        ),
        "how": "필터 교체 주기는 사용량에 따라 달라요. 표시등과 안내에 맞춰 교체해 주세요.",
        "price": "이스프링(퍼싯) 1,528,000원 · PV 749,160",
        "caution": "설치 장소에 콘센트가 없으면 전원선 연장 비용 25,000원이 더 들어요.",
    },
    {
        "id": "optimist",
        "name": "옵티미스트 가습기",
        "emoji": "🌫️",
        "keys": ("옵티미스트", "가습기", "건조"),
        "lead": "겨울철 건조한 방에 쓰는 가습기예요. 12월에는 워셔블 필터를 하나 더 주는 프로모션이 있어요.",
        "points": (
            "워셔블 필터를 쓰는 가습기라 관리가 간편해요.",
            "필터를 씻어서 다시 쓰는 방식이라 소모품 부담이 적어요.",
        ),
        "how": "물은 매일 갈아 주고, 필터는 안내에 따라 세척·건조해 주세요.",
        "price": "450,000원 · PV 183,880 (12월 필터 증정 프로모션)",
        "caution": "가습기는 물통을 자주 씻지 않으면 곰팡이가 생길 수 있어요.",
    },
    {
        "id": "queen",
        "name": "암웨이 퀸",
        "emoji": "🍳",
        "keys": ("암웨이 퀸", "퀸", "냄비", "프라이팬", "조리기구", "요리"),
        "lead": "오래 쓰는 조리기구로 알려진 암웨이 퀸 라인이에요.",
        "points": (
            "스테인리스 여러 겹 구조라 열이 고르게 퍼져요.",
            "세트 구성과 단품이 있어 필요한 것만 고를 수 있어요.",
        ),
        "how": "쓰기 전에 예열하고, 금속 수세미보다 부드러운 도구로 씻으면 오래 써요.",
        "price": "구성에 따라 가격이 달라요. 주문 화면에서 확인해 주세요.",
        "caution": "예열과 세척 안내를 지키면 눌어붙는 일이 줄어요.",
    },
    {
        "id": "loc",
        "name": "L.O.C. 다목적 세정제",
        "emoji": "🧽",
        "keys": ("l.o.c", "loc", "엘오씨", "세정제", "청소", "다목적", "표면"),
        "lead": "60년 넘게 팔린 암웨이의 고농축 다목적 세정제예요. 원액을 물에 희석해서 써요.",
        "points": (
            "스프레이는 10배 희석(물 9 : 원액 1)이 기본이에요.",
            "걸레질이나 바닥 청소는 더 묽게, 기름때는 조금 진하게 써요.",
        ),
        "how": "스프레이병에 물을 먼저 9만큼 넣고 원액 1을 넣어 흔들어 쓰세요. 부엌·욕실·바닥을 같은 원액으로 농도만 바꿔 쓸 수 있어요.",
        "price": "용량별 가격은 주문 화면에서 확인해 주세요.",
        "caution": "눈에 들어가지 않게 하고, 사용 후에는 물로 헹궈 주세요.",
    },
    {
        "id": "dishdrops",
        "name": "디쉬드랍스",
        "emoji": "🍽️",
        "keys": ("디쉬드랍스", "디쉬 드랍스", "주방세제", "설거지", "식기"),
        "lead": "1L 원액을 희석해 300ml 용기 20병 넘게 쓰는 고농축 주방 세정제예요.",
        "points": (
            "원액:물 1:5로 희석하면 300ml 용기 20병 분량이에요.",
            "기름기가 많을 땐 1:3으로 조금 진하게 써요.",
        ),
        "how": "300ml 희석용기에 물 250ml를 먼저 넣고 원액 50ml를 넣어 주세요. 뜨거운 물 5L에 원액 3ml(펌프 1회)도 같은 방법이에요.",
        "price": "가격은 주문 화면에서 확인해 주세요.",
        "caution": "희석한 세제는 오래 두지 말고 한 달 안에 쓰는 게 좋아요.",
    },
]
PRODUCT_MAP = {p["id"]: p for p in PRODUCTS}
PRODUCT_CHIPS = [
    "더블엑스 어떻게 먹나요?",
    "것모닝 유산균 특징",
    "에키네시아 추천 대상",
    "엣모스피어 스카이 필터",
    "L.O.C. 희석 비율",
]
PRODUCT_SITE_CACHE = os.path.join(DATA_DIR, "product_site.json")
PRODUCT_SITE_PAGES = (
    "https://r.jina.ai/https://www.amway.co.kr/category/nutrition",
    "https://r.jina.ai/https://www.amway.co.kr/category/home",
)
STOP_WORDS = ("어떻게", "어떤", "무엇", "뭐가", "뭐야", "뭐예요", "먹나요", "먹어요", "가격",
              "얼마", "알려줘", "알려", "좀", "그리고", "대해", "대한", "있나요", "있어요",
              "추천", "특징", "사용법", "섭취", "주의", "대상", "차이", "설명", "해줘")


def norm_text(value):
    return re.sub(r"\s+", "", str(value or "").lower())


def match_product(question):
    """질문에서 가장 잘 맞는 제품 하나를 고른다. (없으면 None)"""
    q = norm_text(question)
    best, best_score = None, 0
    for p in PRODUCTS:
        score = 0
        for key in p["keys"]:
            k = norm_text(key)
            if k and k in q:
                score += max(2, len(k) * 2)
        if p["name"] and norm_text(p["name"]) in q:
            score += 6
        if score > best_score:
            best, best_score = p, score
    return best if best_score >= 4 else None


def question_keyword(question):
    text = str(question or "")
    for w in STOP_WORDS:
        text = text.replace(w, " ")
    parts = [p for p in re.split(r"[\s,.;:!?~()'\"·/]+", text) if len(p) >= 2]
    if not parts:
        return ""
    parts.sort(key=len, reverse=True)
    return " ".join(parts[:3])[:30]


def _site_cache_read():
    try:
        with open(PRODUCT_SITE_CACHE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _site_cache_write(payload):
    try:
        if DATA_DIR and DATA_DIR != ".":
            os.makedirs(DATA_DIR, exist_ok=True)
        tmp = PRODUCT_SITE_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, PRODUCT_SITE_CACHE)
    except OSError:
        pass


def _fetch_site_lines(url):
    import urllib.request

    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)"},
    )
    with urllib.request.urlopen(req, timeout=3.2) as res:
        raw = res.read(200000).decode("utf-8", "replace")
    lines = []
    for line in raw.splitlines():
        text = " ".join(line.split()).strip("* ").strip()
        if text:
            lines.append(text[:120])
        if len(lines) >= 1500:
            break
    return {"at": now_kst().isoformat(timespec="seconds"), "lines": lines}


def site_products(keyword, limit=4):
    """한국암웨이 사이트에서 키워드가 들어간 제품 이름·가격만 골라 본다 (보조 조회)."""
    tokens = [norm_text(t) for t in str(keyword or "").split()]
    tokens = [t for t in tokens if len(t) >= 2][:4]
    if not tokens:
        return []
    cache = _site_cache_read()
    fresh = False
    for url in PRODUCT_SITE_PAGES:
        page = cache.get(url)
        stamp = page.get("at") if isinstance(page, dict) else None
        stale = True
        if stamp:
            try:
                stale = (now_kst() - datetime.fromisoformat(stamp)).total_seconds() > 6 * 3600
            except ValueError:
                stale = True
        if stale:
            try:
                page = _fetch_site_lines(url)
                cache[url] = page
                fresh = True
            except Exception:
                page = page if isinstance(page, dict) else None
        if not page:
            continue
    if fresh:
        _site_cache_write(cache)

    scored, seen = [], set()
    order = 0
    for url in PRODUCT_SITE_PAGES:
        page = cache.get(url) or {}
        lines = page.get("lines") or []
        for i, line in enumerate(lines):
            norm_line = norm_text(line)
            hit = sum(1 for t in tokens if t in norm_line)
            if not hit or len(line) > 70 or len(line) < 3:
                continue
            if line[0] in "#*|>![-_" or "http" in line or "Image" in line or "QUICK VIEW" in line:
                continue
            if line.startswith("가격") or line.startswith("VPS") or line.startswith("PV") or line.endswith(":"):
                continue
            price = ""
            for j in range(i, min(i + 6, len(lines))):
                if lines[j].startswith("가격"):
                    price = lines[j].lstrip("가격: ").strip()
                    break
            name = line
            if name in seen:
                continue
            seen.add(name)
            order += 1
            scored.append((hit, order, {"name": name, "price": price}))
    scored.sort(key=lambda s: (-s[0], s[1]))
    return [s[2] for s in scored[:limit]]


def product_answer(question):
    """제품 질문 → 초보자도 알아듣는 답변 한 벌."""
    q = str(question or "").strip()
    product = match_product(q)
    if product:
        return {
            "kind": "product",
            "emoji": product["emoji"],
            "title": product["name"],
            "lead": product["lead"],
            "points": list(product["points"]),
            "how": product["how"],
            "price": product["price"],
            "caution": product["caution"],
            "source": "builtin",
            "site": [],
            "chips": [c for c in PRODUCT_CHIPS if norm_text(product["name"]) not in norm_text(c)][:3],
        }

    keyword = question_keyword(q)
    hits = []
    try:
        hits = site_products(keyword, 3)
    except Exception:
        hits = []
    if hits:
        return {
            "kind": "site",
            "emoji": "🔎",
            "title": "사이트에서 찾은 제품",
            "lead": "‘%s’는 아직 제가 아는 제품 목록에 없어서, 한국암웨이 사이트에서 찾아봤어요." % (q[:40] or "질문"),
            "points": [],
            "how": "",
            "price": "",
            "caution": "가격·재고는 주문 화면에서 한 번 더 확인해 주세요.",
            "source": "live",
            "site": hits,
            "chips": PRODUCT_CHIPS[:3],
        }
    return {
        "kind": "unknown",
        "emoji": "🙋",
        "title": "이렇게 물어봐 주세요",
        "lead": "제가 아는 제품 중에는 ‘%s’가 잘 안 잡혀요. 제품 이름을 넣어 다시 물어봐 주시면 바로 알려 드릴게요." % (q[:40] or "질문"),
        "points": [],
        "how": "",
        "price": "",
        "caution": "가격·섭취 방법은 제품 라벨과 주문 화면이 가장 정확해요. 프로모션 게시판도 같이 봐 주세요.",
        "source": "builtin",
        "site": [],
        "chips": PRODUCT_CHIPS[:3],
    }


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024  # 선명한 사진(최대 약 460KB JSON) 수용
# Render·Railway 같은 프록시 뒤에서도 https·도메인·상대경로가 맞게 동작한다.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# ---------------------------------------------------------------- helpers

def now_kst():
    return datetime.now(KST)


def today_str():
    return now_kst().date().isoformat()


# DB 구조 판 — 파일에 이 값이 적혀 있으면 구조 점검·마이그레이션을 건너뛴다.
# (구조를 바꿀 때만 이 숫자를 올린다.)
SCHEMA_VERSION = 8


def db(fast=False):
    """DB 연결.

    fast=True 면 구조가 이미 최신일 때 테이블 점검·마이그레이션을 건너뛴다.
    미니앱 백엔드는 요청마다 새로 뜨기 때문에, 0.5초 폴링처럼 자주 부르는
    길에서는 점검(executescript + PRAGMA table_info 네 번)을 아예 하지 않는다.
    """
    if DB_IS_POSTGRES:
        conn = pg_db()
        if _PG_STATE["ready"]:
            return conn                # 이미 구조를 확인했으면 바로 쓴다
    else:
        if DATA_DIR and DATA_DIR != ".":
            os.makedirs(DATA_DIR, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=8.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=8000")
    if fast:
        try:
            if conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
                return conn
        except DB_READ_ERRORS:
            pass                    # 처음 만든 DB 면 아래에서 제대로 만든다
    if DB_IS_POSTGRES:
        # 여러 워커가 동시에 처음 켜져도 테이블을 한 번만 만들게 한다.
        conn.execute("SELECT pg_advisory_lock(%d)" % PG_INIT_LOCK)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS profiles (
            uid        TEXT PRIMARY KEY,
            name       TEXT NOT NULL,
            emoji      TEXT NOT NULL,
            gender     TEXT NOT NULL DEFAULT 'female',
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS checkins (
            uid        TEXT NOT NULL,
            day        TEXT NOT NULL,
            items      TEXT NOT NULL,
            n          INTEGER NOT NULL,
            memo       TEXT NOT NULL DEFAULT '',
            photo      TEXT,
            thumb      TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (uid, day)
        );
        CREATE TABLE IF NOT EXISTS reactions (
            uid        TEXT NOT NULL,
            target     TEXT NOT NULL,
            day        TEXT NOT NULL,
            emoji      TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (uid, target, day)
        );
        CREATE TABLE IF NOT EXISTS comments (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            target_uid  TEXT NOT NULL,
            target_date TEXT NOT NULL,
            author_uid  TEXT NOT NULL,
            text        TEXT NOT NULL,
            created_at  TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS lounge (
            uid        TEXT PRIMARY KEY,
            x          REAL NOT NULL,
            y          REAL NOT NULL,
            bubble     TEXT NOT NULL DEFAULT '',
            seat       TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            tx         REAL,
            tz         REAL,
            pose       TEXT NOT NULL DEFAULT '',
            last_seen  TEXT NOT NULL DEFAULT '',
            online     INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS settings (
            key        TEXT PRIMARY KEY,
            value      TEXT NOT NULL,
            by_uid     TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS zone_sessions (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            zone_id           TEXT NOT NULL,
            host_uid          TEXT NOT NULL,
            title             TEXT NOT NULL,
            time_text         TEXT NOT NULL,
            participants_json TEXT NOT NULL DEFAULT '[]',
            created_at        TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS zone_photos (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            zone_id    TEXT NOT NULL,
            uid        TEXT NOT NULL,
            photo      TEXT NOT NULL,
            thumb      TEXT,
            caption    TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS uploaded_files (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            filename   TEXT NOT NULL UNIQUE,
            mime_type  TEXT NOT NULL DEFAULT 'application/octet-stream',
            data       BLOB NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS cheers (
            week       TEXT NOT NULL,
            target_uid TEXT NOT NULL,
            by_uid     TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (week, target_uid, by_uid)
        );
        CREATE TABLE IF NOT EXISTS wallets (
            uid           TEXT PRIMARY KEY,
            coins         INTEGER NOT NULL DEFAULT 0,
            owned_json    TEXT NOT NULL DEFAULT '["tee_basic","acc_none"]',
            equipped_json TEXT NOT NULL DEFAULT '{"outfit":"tee_basic","acc":"acc_none","hair":"hair_bob"}',
            updated_at    TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS album_photos (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            uploader_uid  TEXT NOT NULL,
            uploader_name TEXT NOT NULL,
            title         TEXT NOT NULL DEFAULT '',
            photo         TEXT NOT NULL,
            thumb         TEXT,
            created_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS wishes (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    TEXT NOT NULL,
            user_name  TEXT NOT NULL,
            content    TEXT NOT NULL,
            created_at TEXT NOT NULL,
            month_key  TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS wish_prayers (
            wish_id    INTEGER NOT NULL,
            user_id    TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (wish_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS coin_log (
            uid        TEXT NOT NULL,
            day        TEXT NOT NULL,
            kind       TEXT NOT NULL,
            ref        TEXT NOT NULL DEFAULT '',
            amount     INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            PRIMARY KEY (uid, day, kind, ref)
        );
        CREATE TABLE IF NOT EXISTS auth_users (
            uid        TEXT PRIMARY KEY,
            name       TEXT NOT NULL,
            name_key   TEXT NOT NULL UNIQUE,
            pin_hash   TEXT NOT NULL,
            pin_salt   TEXT NOT NULL,
            created_at TEXT NOT NULL,
            seen_at    TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS auth_sessions (
            token      TEXT PRIMARY KEY,
            uid        TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS login_fails (
            name_key TEXT PRIMARY KEY,
            n        INTEGER NOT NULL DEFAULT 0,
            until    TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_auth_sessions_uid ON auth_sessions(uid);
        CREATE INDEX IF NOT EXISTS idx_checkins_day ON checkins(day);
        CREATE INDEX IF NOT EXISTS idx_reactions_day ON reactions(day);
        CREATE INDEX IF NOT EXISTS idx_comments_target ON comments(target_date, target_uid);
        CREATE INDEX IF NOT EXISTS idx_zone_sessions ON zone_sessions(zone_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_zone_photos ON zone_photos(zone_id, created_at);
        CREATE TABLE IF NOT EXISTS meeting_reviews (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            day        TEXT NOT NULL,
            uid        TEXT NOT NULL,
            text       TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_wishes_month ON wishes(month_key, id);
        CREATE INDEX IF NOT EXISTS idx_album_photos ON album_photos(id);
        CREATE INDEX IF NOT EXISTS idx_wish_prayers_wish ON wish_prayers(wish_id);
        CREATE TABLE IF NOT EXISTS board_events (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            kind       TEXT NOT NULL DEFAULT 'stamp',
            uid        TEXT NOT NULL DEFAULT '',
            name       TEXT NOT NULL DEFAULT '',
            text       TEXT NOT NULL,
            item       INTEGER NOT NULL DEFAULT -1,
            n          INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_board_events_id ON board_events(id);
        CREATE TABLE IF NOT EXISTS soop_attendance (
            day        TEXT NOT NULL,
            uid        TEXT NOT NULL,
            mode       TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (day, uid)
        );
        CREATE TABLE IF NOT EXISTS monthly_awards (
            month_key  TEXT PRIMARY KEY,
            uid        TEXT NOT NULL,
            name       TEXT NOT NULL DEFAULT '',
            score      INTEGER NOT NULL DEFAULT 0,
            item_id    TEXT NOT NULL DEFAULT 'acc_diamond_headband',
            granted_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS notify_log (
            key        TEXT PRIMARY KEY,
            sent_at    TEXT NOT NULL
        );
        """
    )
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(checkins)")}
    if "items_memo" not in cols:
        conn.execute("ALTER TABLE checkins ADD COLUMN items_memo TEXT NOT NULL DEFAULT '{}'")
    # 오늘 인증을 ‘피드에 올렸다’는 표시 (10코어 보너스는 이 표시가 있을 때만)
    if "posted" not in cols:
        conn.execute("ALTER TABLE checkins ADD COLUMN posted INTEGER NOT NULL DEFAULT 0")
    # 기존 DB 자동 마이그레이션: 성별(여자/남자 캐릭터) 칸
    pcols = {r["name"] for r in conn.execute("PRAGMA table_info(profiles)")}
    if "gender" not in pcols:
        conn.execute("ALTER TABLE profiles ADD COLUMN gender TEXT NOT NULL DEFAULT 'female'")
    # 기존 DB 자동 마이그레이션: 앉은 자리(seat) 칸
    lcols = {r["name"] for r in conn.execute("PRAGMA table_info(lounge)")}
    if "seat" not in lcols:
        conn.execute("ALTER TABLE lounge ADD COLUMN seat TEXT NOT NULL DEFAULT ''")
    # 기존 DB 자동 마이그레이션: 실시간 접속(last_seen·online)과 걸어가는 목적지(tx·tz)
    if "last_seen" not in lcols:
        conn.execute("ALTER TABLE lounge ADD COLUMN last_seen TEXT NOT NULL DEFAULT ''")
    if "online" not in lcols:
        conn.execute("ALTER TABLE lounge ADD COLUMN online INTEGER NOT NULL DEFAULT 0")
    if "tx" not in lcols:
        conn.execute("ALTER TABLE lounge ADD COLUMN tx REAL")
    if "tz" not in lcols:
        conn.execute("ALTER TABLE lounge ADD COLUMN tz REAL")
    if "pose" not in lcols:
        conn.execute("ALTER TABLE lounge ADD COLUMN pose TEXT NOT NULL DEFAULT ''")
    # 기분·동작 표현 (emote) — 누른 뒤 5초 동안 다른 사람 화면에도 보인다
    if "emote" not in lcols:
        conn.execute("ALTER TABLE lounge ADD COLUMN emote TEXT NOT NULL DEFAULT ''")
    if "emote_until" not in lcols:
        conn.execute("ALTER TABLE lounge ADD COLUMN emote_until TEXT NOT NULL DEFAULT ''")
    conn.execute("PRAGMA user_version=%d" % SCHEMA_VERSION)
    conn.commit()
    if DB_IS_POSTGRES:
        conn.execute("SELECT pg_advisory_unlock(%d)" % PG_INIT_LOCK)
        conn.commit()
        _PG_STATE["ready"] = True
    return conn


def name_key(value):
    """같은 이름인지 견줄 때 쓰는 열쇠: 띄어쓰기·대소문자를 지운다."""
    return re.sub(r"\s+", "", value or "").lower()


def hash_pin(pin, salt_hex):
    return hashlib.pbkdf2_hmac(
        "sha256", str(pin).encode("utf-8"), bytes.fromhex(salt_hex), 120000
    ).hex()


def _uid_from_cookie():
    token = request.cookies.get(COOKIE_NAME) or ""
    if not token or len(token) > 120:
        return ""
    conn = db()
    try:
        row = conn.execute(
            "SELECT uid, expires_at FROM auth_sessions WHERE token=?", (token,)
        ).fetchone()
        if not row:
            return ""
        if row["expires_at"] < now_kst().isoformat(timespec="seconds"):
            conn.execute("DELETE FROM auth_sessions WHERE token=?", (token,))
            conn.commit()
            return ""
        return row["uid"]
    finally:
        conn.close()


def uid_of():
    """이 요청을 보낸 사람.  로그인 쿠키 → (켜져 있으면) X-User 헤더 순서."""
    cached = getattr(g, "_uid", None)
    if cached is not None:
        return cached
    uid = _uid_from_cookie()
    if not uid and ALLOW_HEADER_AUTH:
        uid = (request.headers.get("X-User") or request.headers.get("X-User-Id") or "")
    g._uid = uid
    return uid


def role_of(conn=None, uid=None):
    """방장 여부.  OWNER_NAME 으로 지정한 이름, 또는 처음 가입한 사람이 방장."""
    if ALLOW_HEADER_AUTH and request.headers.get("X-User-Role") == "owner":
        return "owner"
    uid = uid if uid is not None else uid_of()
    if not uid:
        return "member"
    own = conn is None
    if own:
        conn = db()
    try:
        row = conn.execute(
            "SELECT value FROM settings WHERE key='owner_uid'"
        ).fetchone()
        return "owner" if row and row["value"] == uid else "member"
    finally:
        if own:
            conn.close()


def start_session(conn, uid):
    token = secrets.token_urlsafe(32)
    now = now_kst()
    conn.execute(
        "INSERT INTO auth_sessions(token, uid, created_at, expires_at) VALUES(?,?,?,?)",
        (token, uid, now.isoformat(timespec="seconds"),
         (now + timedelta(days=SESSION_DAYS)).isoformat(timespec="seconds")),
    )
    conn.execute(
        "DELETE FROM auth_sessions WHERE expires_at<?",
        (now.isoformat(timespec="seconds"),),
    )
    conn.commit()
    return token


def auth_user(conn, uid):
    return conn.execute(
        "SELECT uid, name, name_key, pin_hash, pin_salt, created_at FROM auth_users WHERE uid=?",
        (uid,),
    ).fetchone()


def signed_in_payload(conn, uid):
    prof = profile_of(conn, uid)
    if not prof:
        return {"logged_in": False}
    return {
        "logged_in": True,
        "key": uid,
        "name": prof["name"],
        "emoji": prof["emoji"],
        "gender": prof["gender"],
        "role": role_of(conn, uid),
    }


def fail(message, code=400):
    return jsonify(ok=False, error=message), code


def who_role(conn, uid):
    """방장 여부 — 웹에서는 DB 에 적힌 방장(owner)만 방장이다."""
    return role_of(conn, uid)


def clean_name(value):
    if not isinstance(value, str):
        return None
    name = " ".join(value.split())[:16].strip()
    return name or None


def clean_memo(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("소감을 읽지 못했어요")
    return " ".join(value.split())[:120]


def clean_comment(value):
    if not isinstance(value, str):
        raise ValueError("댓글을 한 글자 이상 적어 주세요")
    text = " ".join(value.split())[:120].strip()
    if not text:
        raise ValueError("댓글을 한 글자 이상 적어 주세요")
    return text


def clean_bubble(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("한 마디를 읽지 못했어요")
    return " ".join(value.split())[:40]


def clean_title(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("방 이름을 읽지 못했어요")
    return " ".join(value.split())[:20]


def clean_item_memo(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("메모를 읽지 못했어요")
    return " ".join(value.split())[:60].strip()


def clean_items(value):
    if not isinstance(value, list):
        raise ValueError("항목을 읽지 못했어요")
    out = []
    for v in value:
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("항목을 읽지 못했어요")
        if 0 <= v < TOTAL and v not in out:
            out.append(v)
    return sorted(out)


def memo_map(value):
    """{'0': '스쿼트 30분'} 형태로 저장된 도장별 메모를 안전하게 읽는다."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    if not isinstance(value, dict):
        return {}
    out = {}
    for k, v in value.items():
        try:
            i = int(k)
        except (TypeError, ValueError):
            continue
        if not isinstance(v, str) or not (0 <= i < TOTAL):
            continue
        text = " ".join(v.split())[:60].strip()
        if text:
            out[str(i)] = text
    return out


def clean_items_memo(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("도장 메모를 읽지 못했어요")
    return memo_map(value)


def clean_image(value, limit):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("사진을 읽지 못했어요")
    if len(value) > limit or not PHOTO_RE.match(value):
        raise ValueError("사진이 너무 크거나 형식이 맞지 않아요")
    return value


def safe_link(value):
    """https:// 로 시작하는 정상 주소만 돌려준다. javascript:·data: 등은 None."""
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url or len(url) > 480:
        return None
    if any(c in LINK_BAD for c in url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() != "https":
        return None
    if "@" in parts.netloc:          # 아이디·비밀번호를 끼워 넣은 주소는 거절
        return None
    host = parts.hostname or ""
    if "." not in host:
        return None
    return url


def profile_gender(conn, uid):
    """프로필의 성별 — 없거나 깨졌으면 여자."""
    row = conn.execute("SELECT gender FROM profiles WHERE uid=?", (uid,)).fetchone()
    gender = row["gender"] if row else "female"
    return gender if gender in GENDERS else "female"


def profile_of(conn, uid):
    row = conn.execute("SELECT name, emoji, gender FROM profiles WHERE uid=?", (uid,)).fetchone()
    if not row:
        return None
    gender = row["gender"] if "gender" in row.keys() else "female"
    if gender not in GENDERS:
        gender = "female"
    return {"name": row["name"], "emoji": row["emoji"], "gender": gender}


def month_start_str():
    """이번 달 1일 (KST) — 매월 1일에 도장·랭킹·단상·인증샷이 새로 시작된다."""
    return now_kst().date().replace(day=1).isoformat()


def month_prefix():
    return now_kst().date().strftime("%Y-%m")


def perfect_days(conn):
    """이번 달 완주한 날만 센다 (지난달 기록은 리셋)."""
    days = {}
    for row in conn.execute(
        "SELECT uid, day FROM checkins WHERE n>=? AND day>=? AND substr(day,1,7)=?",
        (TOTAL, month_start_str(), month_prefix()),
    ):
        days.setdefault(row["uid"], set()).add(row["day"])
    return days


def streak_of(days, today):
    have = days or set()
    cursor = today if today.isoformat() in have else today - timedelta(days=1)
    count = 0
    while cursor.isoformat() in have and count < 400:
        count += 1
        cursor -= timedelta(days=1)
    return count


def sums_from(conn, start):
    out = {}
    for row in conn.execute(
        "SELECT uid, SUM(n) AS s FROM checkins WHERE day>=? GROUP BY uid", (start,)
    ):
        out[row["uid"]] = int(row["s"] or 0)
    return out


def today_items(row):
    try:
        return clean_items(json.loads(row["items"])) if row else []
    except (ValueError, TypeError, json.JSONDecodeError):
        return []


def memos_of(row):
    if not row:
        return {}
    try:
        return memo_map(row["items_memo"])
    except (IndexError, KeyError, TypeError):
        return {}


def online_cutoff(seconds=None):
    """이 시각보다 최근에 신호를 보낸 사람만 지금 접속 중이다."""
    span = ONLINE_WINDOW if seconds is None else seconds
    return (now_kst() - timedelta(seconds=span)).isoformat(timespec="seconds")


def touch_lounge(conn, uid, online=1):
    """이 사람이 지금 라운지를 보고 있다는 신호(하트비트)를 남긴다.

    커밋은 부르는 쪽에서 한다.
    """
    ts = now_kst().isoformat(timespec="seconds")
    conn.execute(
        "UPDATE lounge SET last_seen=?, online=? WHERE uid=?",
        (ts, 1 if online else 0, uid),
    )
    return ts


def ensure_lounge(conn, uid):
    """이미 있으면 그대로, 없으면 빈 자리에 새 자리를 만들어 준다.

    새 자리는 오프라인(online=0)으로 만들어진다 — 라운지에 실제로 들어와
    신호를 보내야(api/lounge·api/lounge_move) 캐릭터가 뜬다.
    """
    row = conn.execute(
        "SELECT x, y, bubble, seat, pose, updated_at, tx, tz, last_seen, online, emote, emote_until "
        "FROM lounge WHERE uid=?", (uid,)
    ).fetchone()
    if row:
        return row
    used = [(r["x"], r["y"]) for r in conn.execute("SELECT x, y FROM lounge")]
    spot = MOVE_SPOTS[len(used) % len(MOVE_SPOTS)]
    for sx, sy in MOVE_SPOTS:
        if all((sx - ux) ** 2 + (sy - uy) ** 2 > 400 for ux, uy in used):
            spot = (sx, sy)
            break
    ts = now_kst().isoformat(timespec="seconds")
    conn.execute(
        "INSERT OR IGNORE INTO lounge(uid, x, y, bubble, seat, pose, updated_at, tx, tz, last_seen, online) "
        "VALUES(?,?,?,?,?,'',?,?,?,'',0)",
        (uid, spot[0], spot[1], "", "", ts, spot[0], spot[1]),
    )
    conn.commit()
    return conn.execute(
        "SELECT x, y, bubble, seat, pose, updated_at, tx, tz, last_seen, online, emote, emote_until "
        "FROM lounge WHERE uid=?", (uid,)
    ).fetchone()


# 꾸미기 슬롯: 의상 · 헤어 · 악세서리 · 표정 · 가방 · 신발
def fit_of(value, gender=None):
    """wallets.equipped_json → {outfit, acc, hair, face, bag, shoes, hand}. 깨진 값은 기본값.

    gender를 주면 그 성별이 쓸 수 없는 아이템도 기본값으로 바꾼다.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            value = {}
    if not isinstance(value, dict):
        value = {}
    out = {}
    for kind, fallback in FIT_DEFAULTS.items():
        item = value.get(kind)
        if item not in SHOP_MAP or SHOP_MAP[item]["kind"] != kind:
            item = fallback
        out[kind] = item
    if gender is not None:
        out = fit_for_gender(out, gender)
    return out


def outfit_of(value):
    """(outfit, acc, hair) — 예전 코드와의 호환용."""
    fit = fit_of(value)
    return fit["outfit"], fit["acc"], fit["hair"]


# 남자 기본 헤어는 단정 크롭컷, 여자 기본 헤어는 단발 보브


def default_hair_of(conn, uid):
    row = conn.execute("SELECT gender FROM profiles WHERE uid=?", (uid,)).fetchone()
    if row and row["gender"] == "male":
        return MALE_HAIR
    return DEFAULT_HAIR


def wallet_row(conn, uid):
    row = conn.execute(
        "SELECT coins, owned_json, equipped_json FROM wallets WHERE uid=?", (uid,)
    ).fetchone()
    if row:
        return row
    ts = now_kst().isoformat(timespec="seconds")
    conn.execute(
        "INSERT OR IGNORE INTO wallets(uid, coins, owned_json, equipped_json, updated_at) "
        "VALUES(?,?,?,?,?)",
        (uid, 0, json.dumps(FREE_ITEMS),
         json.dumps({"outfit": "tee_basic", "acc": "acc_none",
                     "hair": default_hair_of(conn, uid),
                     "face": "face_bright", "bag": "bag_none", "shoes": "shoes_basic",
                     "hand": "hand_none"}), ts),
    )
    conn.commit()
    return conn.execute(
        "SELECT coins, owned_json, equipped_json FROM wallets WHERE uid=?", (uid,)
    ).fetchone()


def adjust_coins(conn, uid, delta):
    """지갑 코인을 delta 만큼 옮긴다. 0 아래로는 내려가지 않는다."""
    if not delta:
        return 0
    ts = now_kst().isoformat(timespec="seconds")
    wallet_row(conn, uid)
    conn.execute(
        "UPDATE wallets SET coins = CASE WHEN coins + ? >= 0 THEN coins + ? ELSE 0 END, "
        "updated_at=? WHERE uid=?",
        (delta, delta, ts, uid),
    )
    return delta


def wallet_of(conn, uid):
    row = wallet_row(conn, uid)
    owned = [i for i in json_list(row["owned_json"]) if i in SHOP_MAP]
    for free in FREE_ITEMS:
        if free not in owned:
            owned.append(free)
    outfit, acc, hair = outfit_of(row["equipped_json"])
    fit = fit_of(row["equipped_json"], profile_gender(conn, uid))
    today = conn.execute(
        "SELECT COALESCE(SUM(amount),0) AS s FROM coin_log WHERE uid=? AND day=?",
        (uid, today_str()),
    ).fetchone()["s"]
    return {
        "coins": int(row["coins"]),
        "owned": owned,
        "outfit": outfit,
        "acc": acc,
        "hair": hair,
        "face": fit["face"],
        "bag": fit["bag"],
        "shoes": fit["shoes"],
        "hand": fit["hand"],
        "today": int(today or 0),
        "items": SHOP,
    }


def grant_coins(conn, uid, day, kind, ref, amount):
    """같은 날·같은 항목에는 한 번만 지급한다."""
    if amount <= 0:
        return 0
    ts = now_kst().isoformat(timespec="seconds")
    wallet_row(conn, uid)
    cur = conn.execute(
        "INSERT OR IGNORE INTO coin_log(uid, day, kind, ref, amount, created_at) "
        "VALUES(?,?,?,?,?,?)",
        (uid, day, kind, ref, 0, ts),
    )
    if cur.rowcount == 0:
        return 0
    conn.execute(
        "UPDATE coin_log SET amount=? WHERE uid=? AND day=? AND kind=? AND ref=?",
        (amount, uid, day, kind, ref),
    )
    conn.execute(
        "UPDATE wallets SET coins = coins + ?, updated_at=? WHERE uid=?", (amount, ts, uid)
    )
    return amount


def grant_core_coins(conn, uid, day, n):
    """옛 호출 호환용 — 코인은 이제 api/checkin 에서 도장·피드 규칙으로 계산한다."""
    return 0


def stamp_coin(conn, uid, day, item):
    """도장 하나를 찍으면 +1.  이미 준 날·도장이면 아무것도 하지 않는다."""
    return grant_coins(conn, uid, day, "stamp", str(int(item)), STAMP_COIN)


def unstamp_coin(conn, uid, day, item):
    """도장을 취소하면 그 도장의 코인을 돌려받는다 (잔액 0 미만으로는 안 내려간다).

    기록을 지워 두므로 다시 찍으면 +1 이 다시 들어온다.
    """
    ref = str(int(item))
    row = conn.execute(
        "SELECT amount FROM coin_log WHERE uid=? AND day=? AND kind='stamp' AND ref=?",
        (uid, day, ref),
    ).fetchone()
    if not row:
        return 0
    amount = int(row["amount"] or 0)
    conn.execute(
        "DELETE FROM coin_log WHERE uid=? AND day=? AND kind='stamp' AND ref=?",
        (uid, day, ref),
    )
    adjust_coins(conn, uid, -amount)
    return -amount


def feed_bonus(conn, uid, day):
    """10코어를 다 채우고 오늘 인증을 올렸을 때만, 하루 한 번 +10."""
    return grant_coins(conn, uid, day, "feed", "", FEED_BONUS)


def feed_bonus_off(conn, uid, day):
    """인증을 지우거나 조건이 깨지면 준 +10 을 회수한다."""
    row = conn.execute(
        "SELECT amount FROM coin_log WHERE uid=? AND day=? AND kind='feed' AND ref=''",
        (uid, day),
    ).fetchone()
    if not row:
        return 0
    amount = int(row["amount"] or 0)
    conn.execute(
        "DELETE FROM coin_log WHERE uid=? AND day=? AND kind='feed' AND ref=''", (uid, day)
    )
    adjust_coins(conn, uid, -amount)
    return -amount


def sync_stamp_coins(conn, uid, day, before, after):
    """찍은 도장·취소한 도장을 비교해 코인을 맞춘다.  (돌려준 코인, 새 도장 수, 취소 수)"""
    added = [i for i in after if i not in before]
    removed = [i for i in before if i not in after]
    earned = 0
    for i in added:
        earned += stamp_coin(conn, uid, day, i)
    for i in removed:
        earned += unstamp_coin(conn, uid, day, i)
    return earned, len(added), len(removed)


def lounge_list(conn, online_only=True):
    """라운지 바닥에 서 있는 사람들.

    online_only=True 면 지금 실제로 접속해 있는 사람(최근 ONLINE_WINDOW 초 안에
    하트비트가 있고 스스로 나가지 않은 사람)만 돌려준다.  명예의 단상(TOP 3)은
    점수 기록이라 이 목록과 상관없이 따로 나간다.
    """
    out = []
    sql = (
        "SELECT l.uid, l.x, l.y, l.tx, l.tz, l.bubble, l.seat, l.pose, l.updated_at, "
        "l.last_seen, l.online, l.emote, l.emote_until, p.name, p.emoji, p.gender, w.equipped_json "
        "FROM lounge l LEFT JOIN profiles p ON p.uid = l.uid "
        "LEFT JOIN wallets w ON w.uid = l.uid "
    )
    args = ()
    if online_only:
        sql += "WHERE l.online=1 AND l.last_seen>=? "
        args = (online_cutoff(),)
    sql += "ORDER BY l.updated_at DESC"
    for row in conn.execute(sql, args):
        fit = fit_of(row["equipped_json"], row["gender"] if row["gender"] in GENDERS else "female")
        gender = row["gender"] if row["gender"] in GENDERS else "female"
        out.append(
            {
                "key": row["uid"],
                "name": row["name"] or "파트너",
                "emoji": row["emoji"] or "🔥",
                "gender": gender,
                "x": round(float(row["x"]), 2),
                "y": round(float(row["y"]), 2),
                "tx": None if row["tx"] is None else round(float(row["tx"]), 2),
                "tz": None if row["tz"] is None else round(float(row["tz"]), 2),
                "bubble": row["bubble"] or "",
                "seat": row["seat"] or "",
                "pose": row["pose"] or "",
                "emote": row["emote"] or "",
                "emote_until": row["emote_until"] or "",
                "outfit": fit["outfit"],
                "acc": fit["acc"],
                "hair": fit["hair"],
                "face": fit["face"],
                "bag": fit["bag"],
                "shoes": fit["shoes"],
                "hand": fit["hand"],
                "updated_at": row["updated_at"],
                "last_seen": row["last_seen"] or "",
            }
        )
    return out


# ------------------------------------------------------- zones & awards

def clean_text(value, limit, what):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(what + "를 읽지 못했어요")
    return " ".join(value.split())[:limit].strip()


def json_list(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return []
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and v][:40]


def all_profiles(conn):
    return {
        r["uid"]: {"name": r["name"], "emoji": r["emoji"]}
        for r in conn.execute("SELECT uid, name, emoji FROM profiles")
    }


def session_of(row, profs, uid=""):
    parts = json_list(row["participants_json"])
    host = profs.get(row["host_uid"]) or {"name": "파트너", "emoji": "🔥"}
    people = []
    for k in parts:
        p = profs.get(k)
        if p:
            people.append({"key": k, "name": p["name"], "emoji": p["emoji"]})
    return {
        "id": int(row["id"]),
        "zone": row["zone_id"],
        "title": row["title"],
        "time": row["time_text"],
        "host": {"key": row["host_uid"], "name": host["name"], "emoji": host["emoji"]},
        "people": people,
        "count": len(people),
        "joined": bool(uid) and uid in parts,
        "mine": bool(uid) and row["host_uid"] == uid,
        "created_at": row["created_at"],
    }


def zone_sessions(conn, zone_id, profs, uid="", limit=6):
    rows = conn.execute(
        "SELECT * FROM zone_sessions WHERE zone_id=? ORDER BY id DESC LIMIT ?",
        (zone_id, limit),
    ).fetchall()
    return [session_of(r, profs, uid) for r in rows]


def zone_photos(conn, zone_id, limit=6):
    """이번 달에 올린 인증샷만 — 달이 바뀌면 새로 시작."""
    out = []
    for r in conn.execute(
        "SELECT * FROM zone_photos WHERE zone_id=? AND created_at>=? ORDER BY id DESC LIMIT ?",
        (zone_id, month_start_str(), limit),
    ):
        out.append(
            {
                "id": int(r["id"]),
                "zone": r["zone_id"],
                "by": r["uid"],
                "caption": r["caption"] or "",
                "thumb": "api/zone_photo?z=%s&p=%d&t=1" % (r["zone_id"], int(r["id"])),
                "url": "api/zone_photo?z=%s&p=%d&t=0" % (r["zone_id"], int(r["id"])),
                "created_at": r["created_at"],
            }
        )
    return out


def zone_board(conn, uid=""):
    profs = all_profiles(conn)
    out = []
    for z in ZONES:
        photos = zone_photos(conn, z["id"])
        for p in photos:
            who = profs.get(p["by"]) or {"name": "파트너", "emoji": "🔥"}
            p["name"] = who["name"]
            p["emoji"] = who["emoji"]
        sessions = zone_sessions(conn, z["id"], profs, uid)
        out.append(
            {
                "id": z["id"],
                "name": z["name"],
                "emoji": z["emoji"],
                "sub": z["sub"],
                "sessions": sessions,
                "photos": photos,
                "photo_count": len(photos),
            }
        )
    return out


def zone_summary(conn, uid=""):
    """api/load·api/lounge에 들어가는 가벼운 존 요약."""
    profs = all_profiles(conn)
    out = []
    for z in ZONES:
        rows = conn.execute(
            "SELECT * FROM zone_sessions WHERE zone_id=? ORDER BY id DESC LIMIT 1", (z["id"],)
        ).fetchall()
        nxt = session_of(rows[0], profs, uid) if rows else None
        photo = conn.execute(
            "SELECT id FROM zone_photos WHERE zone_id=? AND created_at>=? ORDER BY id DESC LIMIT 1",
            (z["id"], month_start_str()),
        ).fetchone()
        total = conn.execute(
            "SELECT COUNT(*) AS c FROM zone_sessions WHERE zone_id=?", (z["id"],)
        ).fetchone()["c"]
        photo_n = conn.execute(
            "SELECT COUNT(*) AS c FROM zone_photos WHERE zone_id=? AND created_at>=?",
            (z["id"], month_start_str()),
        ).fetchone()["c"]
        out.append(
            {
                "id": z["id"],
                "name": z["name"],
                "emoji": z["emoji"],
                "sub": z["sub"],
                "sessions": int(total),
                "next": nxt,
                "photo": ("api/zone_photo?z=%s&p=%d&t=1" % (z["id"], int(photo["id"]))) if photo else None,
                "photos": int(photo_n),
            }
        )
    return out


def week_start_str():
    today = now_kst().date()
    return (today - timedelta(days=today.weekday())).isoformat()


def awards_of(conn, uid=""):
    """이번 달 활동 점수 = 코어·모임 개설·모임 참여·인증샷·댓글·응원 합산.

    매월 1일에 0부터 새로 시작한다 (지난달 기록은 단상에 올라가지 않는다).
    """
    ws = month_start_str()
    profs = all_profiles(conn)
    parts = {}
    for k in profs:
        parts[k] = {"cores": 0, "hosted": 0, "joined": 0,
                    "photos": 0, "comments": 0, "reactions": 0}

    def bump(k, field, amount):
        if k in parts:
            parts[k][field] += amount

    for r in conn.execute(
        "SELECT uid, SUM(n) AS s FROM checkins WHERE day>=? GROUP BY uid", (ws,)
    ):
        bump(r["uid"], "cores", int(r["s"] or 0))
    for r in conn.execute(
        "SELECT host_uid FROM zone_sessions WHERE created_at>=?", (ws,)
    ):
        bump(r["host_uid"], "hosted", 1)
    for r in conn.execute(
        "SELECT participants_json FROM zone_sessions WHERE created_at>=?", (ws,)
    ):
        for k in json_list(r["participants_json"]):
            bump(k, "joined", 1)
    for r in conn.execute(
        "SELECT uid, COUNT(*) AS c FROM zone_photos WHERE created_at>=? GROUP BY uid", (ws,)
    ):
        bump(r["uid"], "photos", int(r["c"]))
    for r in conn.execute(
        "SELECT author_uid, COUNT(*) AS c FROM comments WHERE target_date>=? GROUP BY author_uid", (ws,)
    ):
        bump(r["author_uid"], "comments", int(r["c"]))
    for r in conn.execute(
        "SELECT uid, COUNT(*) AS c FROM reactions WHERE day>=? GROUP BY uid", (ws,)
    ):
        bump(r["uid"], "reactions", int(r["c"]))

    def total(p):
        return (p["cores"] * 2 + p["hosted"] * 5 + p["joined"] * 3
                + p["photos"] * 3 + p["comments"] * 2 + p["reactions"])

    cheers = {
        r["target_uid"]: int(r["c"])
        for r in conn.execute(
            "SELECT target_uid, COUNT(*) AS c FROM cheers WHERE week=? GROUP BY target_uid", (ws,)
        )
    }
    mine_cheer = {
        r["target_uid"]
        for r in conn.execute(
            "SELECT target_uid FROM cheers WHERE week=? AND by_uid=?", (ws, uid)
        )
    } if uid else set()

    rank = sorted(profs.keys(), key=lambda k: (-total(parts[k]), profs[k]["name"]))
    genders = {
        r["uid"]: (r["gender"] if r["gender"] in GENDERS else "female")
        for r in conn.execute("SELECT uid, gender FROM profiles")
    }
    fits = {}
    for r in conn.execute("SELECT uid, equipped_json FROM wallets"):
        fits[r["uid"]] = fit_of(r["equipped_json"], genders.get(r["uid"], "female"))
    top = []
    for k in rank:
        # 0점(이번 달에 아직 아무 활동도 없는 새 파트너)은 명예의 단상에 세우지 않는다.
        # 라운지 바닥에서 바로 보이게 하기 위해서다.
        if total(parts[k]) <= 0:
            continue
        if len(top) >= 3:
            break
        p = parts[k]
        fit = fits.get(k) or fit_of({})
        top.append(
            {
                "rank": len(top) + 1,
                "key": k,
                "name": profs[k]["name"],
                "emoji": profs[k]["emoji"],
                "gender": genders.get(k, "female"),
                "outfit": fit["outfit"],
                "acc": fit["acc"],
                "hair": fit["hair"],
                "face": fit["face"],
                "bag": fit["bag"],
                "shoes": fit["shoes"],
                "hand": fit["hand"],
                "score": total(p),
                "parts": p,
                "cheers": cheers.get(k, 0),
                "mine_cheer": k in mine_cheer,
            }
        )
    my = None
    if uid in parts:
        p = parts[uid]
        my = {
            "rank": rank.index(uid) + 1,
            "score": total(p),
            "parts": p,
            "cheers": cheers.get(uid, 0),
            "mine_cheer": uid in mine_cheer,
            "in_top": uid in [t["key"] for t in top],
        }
    return {"week_start": ws, "month_start": ws, "period": "month", "top": top, "my": my, "people": len(profs)}


def meeting_of(conn):
    row = conn.execute("SELECT value, by_uid, updated_at FROM settings WHERE key='meeting'").fetchone()
    if not row:
        return None
    try:
        data = json.loads(row["value"])
    except (ValueError, TypeError):
        return None
    url = safe_link(data.get("url")) if isinstance(data, dict) else None
    if not url:
        return None
    p = profile_of(conn, row["by_uid"]) if row["by_uid"] else None
    return {
        "url": url,
        "title": (data.get("title") or "")[:20],
        "by": row["by_uid"] or "",
        "by_name": (p or {}).get("name", ""),
        "updated_at": row["updated_at"],
    }


def comments_of(conn, day):
    out = {}
    for r in conn.execute(
        "SELECT c.id, c.target_uid, c.author_uid, c.text, c.created_at, p.name, p.emoji "
        "FROM comments c LEFT JOIN profiles p ON p.uid = c.author_uid "
        "WHERE c.target_date=? ORDER BY c.id ASC",
        (day,),
    ):
        bucket = out.setdefault(r["target_uid"], [])
        bucket.append(
            {
                "id": r["id"],
                "author": r["author_uid"],
                "name": r["name"] or "파트너",
                "emoji": r["emoji"] or "🔥",
                "text": r["text"],
                "created_at": r["created_at"],
            }
        )
    for bucket in out.values():
        if len(bucket) > 24:
            del bucket[:-24]
    return out


def promo_cache_read():
    try:
        with open(PROMO_CACHE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    notices = data.get("notices")
    if isinstance(notices, list):
        out["notices"] = [" ".join(n.split())[:140] for n in notices if isinstance(n, str) and n.strip()][:6]
    stamp = data.get("refreshed_at")
    if isinstance(stamp, str):
        out["refreshed_at"] = stamp
    month = data.get("month")
    if isinstance(month, str) and re.match(r"^\d{4}-\d{2}$", month):
        out["month"] = month
    return out


PROMO_CACHE_TTL = 12 * 3600          # 12시간마다 다시 읽는다
BUILTIN_MONTH = "2026-12"            # 코드에 든 기본 목록의 달


def promo_month_key():
    """지금(KST) 연월 — 2026-12 형식."""
    now = now_kst()
    return "%04d-%02d" % (now.year, now.month)


def promo_month_label(key=None):
    key = key or promo_month_key()
    try:
        year, month = key.split("-")
        return "%s년 %s월" % (int(year), int(month))
    except (ValueError, AttributeError):
        return PROMO_MONTH


def promo_cache_age(cache):
    stamp = cache.get("refreshed_at")
    if not stamp:
        return None
    try:
        when = datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=KST)
    return (now_kst() - when).total_seconds()


PROMO_REFRESH = {"busy": False}
PROMO_LOCK = None            # threading.Lock — 처음 쓸 때 만든다


def promo_refresh_async(month):
    """사이트 공지를 '뒤에서' 다시 읽는다.  기다리지 않고 바로 True 를 돌려준다.

    2026-12-10 사용자 요청: 게시판을 누르면 새로고침을 기다리느라 느렸다.
    이제 응답은 저장해 둔 목록으로 0.05초 안에 나가고, 새 목록은 다음
    호출 때 반영된다.
    """
    global PROMO_LOCK
    import threading

    try:
        if PROMO_LOCK is None:
            PROMO_LOCK = threading.Lock()
    except Exception:
        return False
    with PROMO_LOCK:
        if PROMO_REFRESH["busy"]:
            return False
        PROMO_REFRESH["busy"] = True

    def work():
        try:
            fresh = promo_live_notices()
            if fresh:
                stamped = now_kst().isoformat(timespec="seconds")
                promo_cache_write({"notices": fresh, "refreshed_at": stamped, "month": month})
        except Exception:
            pass
        finally:
            with PROMO_LOCK:
                PROMO_REFRESH["busy"] = False

    try:
        threading.Thread(target=work, name="promo-refresh", daemon=True).start()
    except Exception:
        with PROMO_LOCK:
            PROMO_REFRESH["busy"] = False
        return False
    return True


def promo_cache_write(payload):
    try:
        if DATA_DIR and DATA_DIR != ".":
            os.makedirs(DATA_DIR, exist_ok=True)
        tmp = PROMO_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, PROMO_CACHE)
    except OSError:
        pass


def promo_live_notices():
    """한국암웨이 홈페이지 공지를 읽어와 프로모션 관련 줄만골라 본다.

    사이트가 봇을 막기 때문에 리더 프록시(r.jina.ai)로 게스트 화면을 읽는다.
    실패하면 빈 목록을 돌려주고, 게시판은 코드에 든 12월 프로모션으로 채운다.
    """
    import urllib.request

    req = urllib.request.Request(
        PROMO_LIVE_URL,
        headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)"},
    )
    with urllib.request.urlopen(req, timeout=6) as res:
        raw = res.read(160000).decode("utf-8", "replace")
    out = []
    skip = ("Title:", "URL Source:", "Markdown Content:", "Published Time:", "Image",
            "추천검색어", "로그인", "장바구니", "전체메뉴")
    for line in raw.splitlines():
        text = " ".join(line.split())
        if not text:
            continue
        # 마크다운 이미지·링크·강조 기호는 글자만 남긴다
        text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
        text = re.sub(r"\[([^\]]{2,80})\]\([^)]*\)", r"\1", text)
        text = text.replace("**", "").replace("__", "").replace("|", " ")
        text = text.lstrip("#*-•>· ").strip()
        if len(text) < 8 or text.startswith(skip):
            continue
        if not any(k in text for k in PROMO_KEYWORDS):
            continue
        if any(k in text for k in ("후원수당", "이용약관", "개인정보", "고객센터", "전체 제품",
                                   "불편", "참고 부탁", "장시간", "문의해")):
            continue
        text = " ".join(text.split())[:120]
        if text in out:
            continue
        out.append(text)
        if len(out) >= 6:
            break
    return out


# ------------------------------------------------------- 전광판·월간 이벤트
# 2026-12 요청: 소원트리 자리에 실시간 전광판, 매일 우수자, 매월 부분별 1등,
# 월말 1등에게 한정판 다이아몬드 머리띠 지급, 기록 매월 리셋.
ITEM_NAMES = ["체력단련", "책읽기", "음원듣기", "미팅 참석", "제품 애용",
              "소비자 관리", "사업 설명", "상담", "신뢰 쌓기", "온라인 소통"]
DIAMOND_HEADBAND = "acc_diamond_headband"
AWARD_START_MONTH = "2026-12"   # 이 달부터 월말 머리띠 이벤트를 시작한다
PV_GOALS = [
    "opv없애기",
    "신규소비자에게 제품전달하기",
    "뉴핀달성하기",
    "빅제품 이스프링 전달하기",
    "빅제품 엣모스피어스카이 전달하기",
    "빅제품 더마아키텍트 전달하기",
    "빅제품 옵티미스트 전달하기",
    "빅제품 리플렉스1699 전달하기",
    "신규 소비자에게 제품 체험 약속잡기",
    "파트너와 함께 PV 점검하기",
]


def board_event(conn, kind, uid, name, text, item=-1, n=0):
    """전광판에 한 줄 남긴다. 커밋은 부르는 쪽에서 한다."""
    ts = now_kst().isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO board_events(kind, uid, name, text, item, n, created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (kind, uid or "", (name or "")[:30], text[:160], int(item), int(n), ts),
    )
    # 전광판 기록은 최근 300줄만 남긴다 (DB가 무한히 커지지 않게)
    conn.execute(
        "DELETE FROM board_events WHERE id NOT IN "
        "(SELECT id FROM board_events ORDER BY id DESC LIMIT 300)"
    )


def month_range(month_key):
    """'2026-12' → ('2026-12-01', '2027-01-01')"""
    year, month = [int(v) for v in month_key.split("-")]
    start = "%04d-%02d-01" % (year, month)
    if month == 12:
        end = "%04d-01-01" % (year + 1)
    else:
        end = "%04d-%02d-01" % (year, month + 1)
    return start, end


def month_leaders(conn, month_key=None):
    """이번 달(또는 지정한 달) 부분별 1등과 전체 1등. 기록은 매월 새로 센다."""
    month_key = month_key or month_prefix()
    start, end = month_range(month_key)
    profs = all_profiles(conn)
    per_item = [dict() for _ in range(TOTAL)]
    totals = {}
    for row in conn.execute(
        "SELECT uid, items, n FROM checkins WHERE day>=? AND day<?", (start, end)
    ):
        uid = row["uid"]
        totals[uid] = totals.get(uid, 0) + int(row["n"] or 0)
        for item in today_items(row):
            per_item[item][uid] = per_item[item].get(uid, 0) + 1

    def best(counts):
        if not counts:
            return None
        uid = sorted(counts, key=lambda k: (-counts[k], (profs.get(k) or {}).get("name", "")))[0]
        if counts[uid] <= 0:
            return None
        who = profs.get(uid) or {"name": "파트너", "emoji": "🔥"}
        return {"key": uid, "name": who["name"], "emoji": who["emoji"],
                "count": int(counts[uid])}

    leaders = []
    for item in range(TOTAL):
        leaders.append({"item": item, "name": ITEM_NAMES[item],
                        "leader": best(per_item[item])})
    return {"month": month_key, "leaders": leaders, "overall": best(totals)}


def board_of(conn):
    """전광판 데이터 — 실시간 중계 + 오늘 우수자 + 이번 달 부분별 1등."""
    profs = all_profiles(conn)
    events = []
    for r in conn.execute(
        "SELECT id, kind, uid, name, text, item, n, created_at "
        "FROM board_events ORDER BY id DESC LIMIT 30"
    ):
        events.append({
            "id": int(r["id"]), "kind": r["kind"], "key": r["uid"],
            "name": r["name"], "text": r["text"], "item": int(r["item"]),
            "n": int(r["n"]), "created_at": r["created_at"],
        })
    today = today_str()
    best_n = 0
    today_best = []
    for r in conn.execute(
        "SELECT uid, n FROM checkins WHERE day=? AND n>0 ORDER BY n DESC, updated_at ASC",
        (today,),
    ):
        n = int(r["n"] or 0)
        if n > best_n:
            best_n = n
            today_best = []
        if n == best_n and len(today_best) < 5:
            who = profs.get(r["uid"]) or {"name": "파트너", "emoji": "🔥"}
            today_best.append({"key": r["uid"], "name": who["name"],
                               "emoji": who["emoji"], "n": n})
    # 리더 전원의 오늘 10코어 현황 자체 (아직 시작 안 한 사람도 0/10으로 표시)
    today_rows = {
        r["uid"]: r
        for r in conn.execute(
            "SELECT uid, items, n FROM checkins WHERE day=?", (today,))
    }
    today_status = []
    for uid, who in profs.items():
        row = today_rows.get(uid)
        items = today_items(row) if row else []
        today_status.append({
            "key": uid, "name": who["name"], "emoji": who["emoji"],
            "n": len(items), "items": items,
            "item_names": [ITEM_NAMES[i] for i in items],
        })
    today_status.sort(key=lambda p: (-p["n"], p["name"]))
    monthly = month_leaders(conn)
    award = conn.execute(
        "SELECT month_key, uid, name, score, granted_at FROM monthly_awards "
        "ORDER BY month_key DESC LIMIT 1"
    ).fetchone()
    return {
        "events": events,
        "today_best": today_best,
        "today_best_n": best_n,
        "today_status": today_status[:30],
        "month": monthly["month"],
        "month_leaders": monthly["leaders"],
        "month_overall": monthly["overall"],
        "last_award": ({"month": award["month_key"], "key": award["uid"],
                        "name": award["name"], "score": int(award["score"]),
                        "granted_at": award["granted_at"]} if award else None),
        "event_notice": "이번달 10코어 1등에게는 한정판 다이아몬드 머리띠를 드려요!",
        "pv_goals": PV_GOALS,
    }


def grant_monthly_award(conn, month_key):
    """그 달 10코어 기록 1등 옷장에 다이아몬드 머리띠 지급 (중복 지급 방지).

    monthly_awards 에 먼저 한 줄을 차지한 쪽만 지급하므로, 워커가 여럿이어도
    한 번만 지급된다. 지급했으면 정보 dict, 이미 지급했거나 1등이 없으면 None.
    커밋은 이 함수 안에서 한다.
    """
    if month_key < AWARD_START_MONTH:
        return None
    overall = month_leaders(conn, month_key)["overall"]
    if not overall or overall["count"] <= 0:
        return None
    ts = now_kst().isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT OR IGNORE INTO monthly_awards(month_key, uid, name, score, item_id, granted_at) "
        "VALUES(?,?,?,?,?,?)",
        (month_key, overall["key"], overall["name"], overall["count"],
         DIAMOND_HEADBAND, ts),
    )
    if not cur.rowcount:
        conn.rollback()
        return None
    row = wallet_row(conn, overall["key"])
    owned = json_list(row["owned_json"])
    if DIAMOND_HEADBAND not in owned:
        owned.append(DIAMOND_HEADBAND)
        conn.execute(
            "UPDATE wallets SET owned_json=?, updated_at=? WHERE uid=?",
            (json.dumps(owned), ts, overall["key"]),
        )
    month_no = int(month_key.split("-")[1])
    text = "%d월 10코어 우수자 %s님이 한정판 다이아몬드 머리띠를 받았어요!" % (
        month_no, overall["name"])
    board_event(conn, "award", overall["key"], overall["name"], text)
    conn.commit()
    return {"month": month_key, "key": overall["key"], "name": overall["name"],
            "score": overall["count"], "text": text}


def announce_monthly_award(info):
    if not info:
        return
    push_service.notify_custom(
        "💎 한정판 다이아몬드 머리띠를 받았어요!",
        "축하해요! 옷장에 한정판 다이아몬드 머리띠가 들어갔어요.",
        kind="award", only_uid=info["key"])
    push_service.notify_custom(
        "💎 " + info["text"], "전광판에서 확인해 보세요.",
        kind="award", exclude_uid=info["key"])


def maybe_grant_monthly_awards(conn):
    """월말(달 끝나는 날 23:50 이후) 지급 + 서버가 자고 있어 놓쳤으면 다음 달에 따라잡기."""
    now = now_kst()
    granted = []
    # 지난달 따라잡기 — 월말 밤에 서버가 꺼져 있었어도 지급이 빠지지 않는다
    if now.month == 1:
        prev = "%04d-12" % (now.year - 1)
    else:
        prev = "%04d-%02d" % (now.year, now.month - 1)
    info = grant_monthly_award(conn, prev)
    if info:
        granted.append(info)
    last_day = calendar.monthrange(now.year, now.month)[1]
    if now.day == last_day and (now.hour, now.minute) >= (23, 50):
        info = grant_monthly_award(conn, month_prefix())
        if info:
            granted.append(info)
    for info in granted:
        announce_monthly_award(info)
    return granted


def soop_attendance_of(conn, uid=""):
    """오늘 soop미팅 참석 표시 — 오프라인 함께할 사람 / 온라인 참석."""
    profs = all_profiles(conn)
    out = {"day": today_str(), "offline": [], "online": [], "mine": ""}
    for r in conn.execute(
        "SELECT uid, mode FROM soop_attendance WHERE day=? ORDER BY updated_at",
        (today_str(),),
    ):
        who = profs.get(r["uid"]) or {"name": "파트너", "emoji": "🔥"}
        entry = {"key": r["uid"], "name": who["name"], "emoji": who["emoji"]}
        if r["mode"] in ("offline", "online"):
            out[r["mode"]].append(entry)
        if uid and r["uid"] == uid:
            out["mine"] = r["mode"]
    return out


# ------------------------------------------------------- 정기 알림 스케줄러
# 매일 08:00 굿모닝카페 인증 · 매일 22:00 텐코어 코인 ·
# soop미팅(월·목 10:30 / 19:30) 시작 10분 전 후기 +5코인 안내.
# 시간대는 Asia/Seoul(KST). notify_log 에 먼저 한 줄을 차지한 워커만 보내므로
# gunicorn 워커가 여럿이어도 중복 발송되지 않는다.
DAILY_NOTICES = [
    (8, 0, "morning", "🌅 굿모닝카페에 굿모닝 인증해요!",
     "것모닝카페에서 굿모닝 인증하고 하루를 시작해요."),
    (22, 0, "night", "🪙 텐코어 쓰고 코인 받아요!",
     "오늘 도장을 마저 찍고 코인을 받아 가세요."),
]
# (요일 Mon=0, 시, 분) — 미팅 시작 시각. 알림은 10분 전에 보낸다.
SOOP_MEETING_STARTS = [(0, 10, 30), (0, 19, 30), (3, 10, 30), (3, 19, 30)]
NOTICE_WINDOW_MIN = 30     # 서버가 잠깐 자고 있었어도 30분 안이면 따라 보낸다


def claim_notice(conn, key):
    cur = conn.execute(
        "INSERT OR IGNORE INTO notify_log(key, sent_at) VALUES(?,?)",
        (key, now_kst().isoformat(timespec="seconds")),
    )
    conn.commit()
    return bool(cur.rowcount)


def scheduler_tick(now=None):
    """정기 알림·월말 지급 점검 한 번. 보낸 알림 키 목록을 돌려준다 (테스트용)."""
    now = now or now_kst()
    sent = []
    conn = db()
    try:
        for hour, minute, kind, title, body in DAILY_NOTICES:
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            delta = (now - target).total_seconds()
            if 0 <= delta < NOTICE_WINDOW_MIN * 60:
                key = "%s:%s" % (kind, now.date().isoformat())
                if claim_notice(conn, key):
                    push_service.notify_custom(title, body, kind=kind)
                    sent.append(key)
        for weekday, hour, minute in SOOP_MEETING_STARTS:
            if now.weekday() != weekday:
                continue
            start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            target = start - timedelta(minutes=10)
            delta = (now - target).total_seconds()
            if 0 <= delta < NOTICE_WINDOW_MIN * 60:
                key = "soop:%s:%02d%02d" % (now.date().isoformat(), hour, minute)
                if claim_notice(conn, key):
                    push_service.notify_custom(
                        "💻 soop미팅 10분 전이에요!",
                        "미팅 듣고 후기를 남기면 +5코인을 드려요.",
                        kind="soop")
                    sent.append(key)
        maybe_grant_monthly_awards(conn)
    finally:
        conn.close()
    return sent


_SCHEDULER_STARTED = {"on": False}


def start_scheduler():
    """백그라운드 스레드로 30초마다 점검한다. WEZEST_SCHEDULER=0 이면 끈다."""
    if _SCHEDULER_STARTED["on"]:
        return
    if os.environ.get("WEZEST_SCHEDULER", "1") == "0":
        return
    _SCHEDULER_STARTED["on"] = True

    def loop():
        while True:
            try:
                scheduler_tick()
            except Exception:
                pass            # 점검 한 번 실패해도 다음 점검은 계속한다
            time.sleep(30)

    threading.Thread(target=loop, name="wezest-scheduler", daemon=True).start()


# ------------------------------------------------------- web page & icons

@app.get("/")
@app.get("/index.html")
def page_index():
    """앱 본문.  주소만 열면 바로 이 페이지가 뜬다."""
    resp = send_from_directory(BASE_DIR, "index.html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/manifest.json")
def page_manifest():
    resp = send_from_directory(BASE_DIR, "manifest.json", mimetype="application/manifest+json")
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


@app.get("/icon-192.png")
def page_icon_192():
    return send_from_directory(BASE_DIR, "icon-192.png", mimetype="image/png")


@app.get("/icon-512.png")
def page_icon_512():
    return send_from_directory(BASE_DIR, "icon-512.png", mimetype="image/png")


@app.get("/apple-touch-icon.png")
def page_apple_icon():
    return send_from_directory(BASE_DIR, "apple-touch-icon.png", mimetype="image/png")


@app.get("/apple-touch-icon-precomposed.png")
def page_apple_icon_pre():
    return send_from_directory(BASE_DIR, "apple-touch-icon.png", mimetype="image/png")


@app.get("/favicon.ico")
def page_favicon():
    return send_from_directory(BASE_DIR, "icon-192.png", mimetype="image/png")


# ------------------------------------------------------- 소리 파일 (BGM·효과음)
# 무음모드에서도 소리가 나오도록 BGM 은 <audio> 로 튼다 → 파일을 그대로 서빙한다.
AUDIO_MIME = {
    "bgm.mp3": "audio/mpeg",
    "sfx-tap.mp3": "audio/mpeg",
    "sfx-ding.mp3": "audio/mpeg",
    "sfx-stamp.mp3": "audio/mpeg",
    "sfx-shot.mp3": "audio/mpeg",
    "sfx-zone.mp3": "audio/mpeg",
}


def serve_audio(name):
    # 아이폰은 Range 요청으로 조금씩 받아 가므로 그대로 넘긴다.
    if name not in AUDIO_MIME or not os.path.isfile(os.path.join(BASE_DIR, name)):
        return jsonify(ok=False, error="그런 파일이 없어요"), 404
    resp = send_from_directory(BASE_DIR, name, mimetype=AUDIO_MIME[name], conditional=True)
    resp.headers["Cache-Control"] = "public, max-age=86400"
    resp.headers["Accept-Ranges"] = "bytes"
    return resp


def _audio_route(n):
    return lambda: serve_audio(n)


for _audio_name in AUDIO_MIME:
    app.add_url_rule(
        "/" + _audio_name,
        "page_audio_" + _audio_name.replace(".", "_").replace("-", "_"),
        _audio_route(_audio_name),
    )


@app.get("/sw.js")
def page_push_worker():
    """웹푸시 서비스 워커.  사이트 전체(/) 범위에서 동작하게 허용한다."""
    resp = send_from_directory(BASE_DIR, "sw.js", mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache, max-age=0"
    return resp


@app.get("/push-client.js")
def page_push_client():
    """🔔 알림 버튼의 브라우저 쪽 코드."""
    resp = send_from_directory(BASE_DIR, "push-client.js", mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-cache, max-age=0"
    return resp


# 웹푸시: VAPID 키 자동 생성·구독 보관·알림 발송 (/api/push/*)
push_service.install(db, profile_of, uid_of, now_kst)
push_service.register(app)
start_scheduler()


# ------------------------------------------------------- 업로드 사진 보관
# 인증샷·프로필 같은 이미지를 DB(uploaded_files)에도 넣어 둔다.  Render 무료
# 플랜은 다시 배포될 때 디스크(data/uploads)가 비워지지만, DB 에 들어간 사진은
# 서비스가 새로 뜰 때도 그대로 남는다.  화면은 지금처럼 base64 로 바로 보내도
# 되고(그러면 DB 의 checkins·zone_photos 에 저장된다), 파일로 올릴 때는
# POST /api/upload → GET /uploads/<파일이름> 을 쓰면 된다.
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
UPLOAD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
UPLOAD_MIME_RE = re.compile(r"^image/(?:jpeg|jpg|png|webp)$")
UPLOAD_EXT = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/webp": "webp"}
UPLOAD_MAX_BYTES = int(os.environ.get("UPLOAD_MAX_BYTES", str(380 * 1024)) or 380 * 1024)


def store_upload(conn, filename, mime_type, data):
    """업로드 파일을 DB 에 넣는다.  같은 파일이름이면 새 내용으로 바꾼다."""
    ts = now_kst().isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO uploaded_files(filename, mime_type, data, created_at) "
        "VALUES(?,?,?,?) ON CONFLICT(filename) DO UPDATE SET "
        "mime_type=excluded.mime_type, data=excluded.data, created_at=excluded.created_at",
        (filename, mime_type, data, ts),
    )
    return filename


@app.post("/api/upload")
def api_upload():
    """사진 한 장을 DB 에 보관하고 주소를 돌려준다.

    보내는 모양: {"data": "data:image/jpeg;base64,..."} 또는
                {"base64": "...", "mime": "image/jpeg", "filename": "인증샷.jpg"}
    """
    body = request.get_json(silent=True) or {}
    raw = body.get("data") or body.get("base64") or ""
    mime = str(body.get("mime") or body.get("mime_type") or "").strip().lower()
    name = str(body.get("filename") or "").strip()
    if isinstance(raw, str) and raw.startswith("data:"):
        head, _, b64 = raw.partition(",")
        raw = b64
        mime = (head[5:].split(";")[0] or mime).strip().lower()
    if not isinstance(raw, str) or not raw:
        return fail("사진을 읽지 못했어요")
    if not UPLOAD_MIME_RE.match(mime):
        return fail("사진 파일(jpg·png·webp)만 올릴 수 있어요")
    try:
        blob = base64.b64decode(raw, validate=True)
    except (ValueError, TypeError):
        return fail("사진을 읽지 못했어요")
    if not blob:
        return fail("사진을 읽지 못했어요")
    if len(blob) > UPLOAD_MAX_BYTES:
        return fail("사진이 너무 커요 (최대 %dKB)" % (UPLOAD_MAX_BYTES // 1024))
    if not UPLOAD_NAME_RE.match(name) or "." not in name:
        name = "%s_%s.%s" % (now_kst().strftime("%Y%m%d%H%M%S"),
                             secrets.token_hex(4), UPLOAD_EXT.get(mime, "jpg"))
    conn = db()
    try:
        store_upload(conn, name, mime, blob)
        conn.commit()
    finally:
        conn.close()
    return jsonify(ok=True, filename=name, url="uploads/" + name, bytes=len(blob))


@app.get("/uploads/<path:filename>")
def uploaded_file(filename):
    """업로드 사진.  DB 에 있으면 DB 에서, 없으면 예전처럼 디스크에서 읽는다."""
    if ".." in filename or not UPLOAD_NAME_RE.match(filename):
        return fail("그런 파일이 없어요", 404)
    conn = db()
    try:
        row = conn.execute(
            "SELECT mime_type, data FROM uploaded_files WHERE filename=?", (filename,)
        ).fetchone()
    finally:
        conn.close()
    if row:
        resp = Response(bytes(row["data"] or b""), mimetype=row["mime_type"] or "application/octet-stream")
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp
    if os.path.isfile(os.path.join(UPLOAD_DIR, filename)):
        resp = send_from_directory(UPLOAD_DIR, filename)
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp
    return fail("그런 파일이 없어요", 404)


@app.get("/api/health")
def api_health():
    """살아 있는지 + 지금 어느 DB 에 저장하는지 (주소·비밀번호는 안 보여 준다)."""
    return jsonify(ok=True, app="wezest-10core",
                   db=("postgresql" if DB_IS_POSTGRES else "sqlite"))


# ------------------------------------------------------------------ 로그인

AUTH_FREE = {"/api/health", "/api/auth/me", "/api/auth/check", "/api/auth/login", "/api/auth/logout"}


@app.after_request
def add_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return resp


@app.before_request
def gate_api():
    """웹에서는 로그인(이름+PIN)한 사람만 데이터 API를 쓸 수 있다."""
    if request.method == "OPTIONS":
        return None
    path = request.path
    if not path.startswith("/api/") or path in AUTH_FREE:
        return None
    if uid_of():
        return None
    return jsonify(ok=False, error="로그인이 필요해요", need_login=True), 401


@app.get("/api/auth/me")
def api_auth_me():
    """지금 이 브라우저가 누구로 들어와 있는지.  앱이 켜질 때 먼저 물어본다."""
    uid = uid_of()
    if not uid:
        return jsonify(ok=True, logged_in=False, team_code_needed=bool(TEAM_CODE))
    conn = db()
    try:
        data = signed_in_payload(conn, uid)
        if not data.get("logged_in"):
            return jsonify(ok=True, logged_in=False, team_code_needed=bool(TEAM_CODE))
        data.update(ok=True, team_code_needed=bool(TEAM_CODE))
        return jsonify(data)
    finally:
        conn.close()


def _set_session_cookie(resp, token):
    resp.set_cookie(
        COOKIE_NAME,
        token,
        max_age=SESSION_DAYS * 24 * 3600,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure,
        path="/",
    )
    return resp


def _make_account(conn, name, gender):
    """처음 보는 이름으로 들어온 사람의 계정을 만든다.  비밀번호는 두지 않는다."""
    key = name_key(name)
    uid = "u" + secrets.token_hex(6)
    salt = secrets.token_hex(16)
    ts = now_kst().isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO auth_users(uid, name, name_key, pin_hash, pin_salt, created_at, seen_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (uid, name, key, hash_pin(secrets.token_hex(16), salt), salt, ts, ts),
    )
    conn.execute(
        "INSERT INTO profiles(uid, name, emoji, gender, updated_at) VALUES(?,?,?,?,?) "
        "ON CONFLICT(uid) DO UPDATE SET name=excluded.name, gender=excluded.gender",
        (uid, name, EMOJIS[0], gender, ts),
    )
    wallet_row(conn, uid)
    ensure_lounge(conn, uid)
    if OWNER_NAME and name_key(OWNER_NAME) == key:
        owner = uid
    else:
        row = conn.execute("SELECT value FROM settings WHERE key='owner_uid'").fetchone()
        owner = row["value"] if row else uid
    conn.execute(
        "INSERT INTO settings(key, value, by_uid, updated_at) VALUES('owner_uid',?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (owner, uid, ts),
    )
    conn.commit()
    return uid


@app.get("/api/auth/check")
def api_auth_check():
    """이 이름이 이미 있는지.  처음 온 사람에게만 캐릭터를 물어보려고 미리 확인한다."""
    name = clean_name(request.args.get("name") or "")
    if not name:
        return jsonify(ok=True, exists=False)
    conn = db()
    try:
        row = conn.execute(
            "SELECT 1 FROM auth_users WHERE name_key=?", (name_key(name),)
        ).fetchone()
        return jsonify(ok=True, exists=bool(row))
    finally:
        conn.close()


@app.post("/api/auth/login")
def api_auth_login():
    """이름 + 팀 공통 입장코드로 입장.  처음 보는 이름이면 그 자리에서 가입한다.

    팀 코드가 맞으면 이름만으로 들어온다.  같은 이름은 늘 같은 계정(기록·코인·옷장)으로 이어진다.
    (예전 앱이 pin 을 보내면 팀 코드로 받아 준다.)
    """
    body = request.get_json(silent=True) or {}
    code = str(body.get("team_code") or body.get("pin") or "").strip()
    if TEAM_CODE and not hmac.compare_digest(
        code.lower().encode("utf-8"), TEAM_CODE.strip().lower().encode("utf-8")
    ):
        return fail("팀 입장코드가 맞지 않아요", 401)
    name = clean_name(body.get("name"))
    if not name:
        return fail("이름을 입력해 주세요")
    gender = body.get("gender")
    if gender not in GENDERS:
        gender = GENDERS_DEFAULT

    key = name_key(name)
    conn = db()
    try:
        now = now_kst()
        row = conn.execute(
            "SELECT uid FROM auth_users WHERE name_key=?", (key,)
        ).fetchone()
        if row:
            uid = row["uid"]
            conn.execute(
                "UPDATE auth_users SET seen_at=? WHERE uid=?",
                (now.isoformat(timespec="seconds"), uid),
            )
            conn.commit()
            fresh = False
        else:
            try:
                uid = _make_account(conn, name, gender)
                fresh = True
            except DB_INTEGRITY:
                # 같은 이름으로 두 사람이 동시에 들어온 경우 → 먼저 만들어진 계정으로 보낸다
                conn.rollback()
                row = conn.execute(
                    "SELECT uid FROM auth_users WHERE name_key=?", (key,)
                ).fetchone()
                if not row:
                    return fail("계정을 만들지 못했어요. 잠시 뒤 다시 해 주세요", 500)
                uid = row["uid"]
                fresh = False

        token = start_session(conn, uid)
        data = signed_in_payload(conn, uid)
        if data.get("logged_in"):
            # 🔔 누군가 앱에 새로 접속했다고 다른 팀원 기기에 알림 (같은 사람 10분 쿨다운)
            push_service.notify_join(uid, data.get("name", ""))
        resp = jsonify(ok=True, fresh=fresh, user=data)
        return _set_session_cookie(resp, token)
    finally:
        conn.close()


@app.post("/api/auth/logout")
def api_auth_logout():
    token = request.cookies.get(COOKIE_NAME) or ""
    if token:
        conn = db()
        try:
            conn.execute("DELETE FROM auth_sessions WHERE token=?", (token,))
            conn.commit()
        finally:
            conn.close()
    resp = jsonify(ok=True, logged_in=False)
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


# ------------------------------------------------------------------ routes

@app.get("/api/load")
def api_load():
    """What everybody opening the mini-app starts from. Shared by design."""
    conn = db()
    try:
        today = now_kst().date()
        t = today.isoformat()
        week_start = (today - timedelta(days=today.weekday())).isoformat()
        month_start = today.replace(day=1).isoformat()

        profs = {
            r["uid"]: {"name": r["name"], "emoji": r["emoji"]}
            for r in conn.execute("SELECT uid, name, emoji FROM profiles")
        }
        # 기록은 매월 리셋 — 주가 달을 넘어가도 이번 달 기록만 센다
        week = sums_from(conn, max(week_start, month_start))
        month = sums_from(conn, month_start)
        perfect = perfect_days(conn)
        comment_map = comments_of(conn, t)

        reacts = {}
        for r in conn.execute(
            "SELECT target, emoji, COUNT(*) AS c FROM reactions WHERE day=? GROUP BY target, emoji",
            (t,),
        ):
            reacts.setdefault(r["target"], {})[r["emoji"]] = int(r["c"])

        feed = []
        today_cores = 0
        for row in conn.execute(
            "SELECT uid, items, n, memo, items_memo, updated_at, posted, (thumb IS NOT NULL) AS has_photo "
            "FROM checkins WHERE day=? ORDER BY updated_at DESC LIMIT 60",
            (t,),
        ):
            p = profs.get(row["uid"]) or {"name": "파트너", "emoji": "🔥"}
            today_cores += int(row["n"] or 0)
            feed.append(
                {
                    "key": row["uid"],
                    "name": p["name"],
                    "emoji": p["emoji"],
                    "n": int(row["n"] or 0),
                    "items": today_items(row),
                    "items_memo": memos_of(row),
                    "memo": row["memo"] or "",
                    "posted": bool(row["posted"]),
                    "has_photo": bool(row["has_photo"]),
                    "updated_at": row["updated_at"],
                    "reacts": reacts.get(row["uid"], {}),
                    "comments": comment_map.get(row["uid"], []),
                }
            )

        # 피드 글은 한 달 동안 쌓이고 달이 바뀌면 리셋된다
        # (지난달 글은 지우지 않고 이번 달 피드에서만 빠진다)
        feed_month = []
        for row in conn.execute(
            "SELECT uid, day, items, n, memo, items_memo, updated_at, posted, "
            "(thumb IS NOT NULL) AS has_photo FROM checkins "
            "WHERE posted=1 AND day>=? ORDER BY day DESC, updated_at DESC LIMIT 200",
            (month_start,),
        ):
            p = profs.get(row["uid"]) or {"name": "파트너", "emoji": "🔥"}
            feed_month.append({
                "key": row["uid"], "name": p["name"], "emoji": p["emoji"],
                "day": row["day"], "n": int(row["n"] or 0),
                "items": today_items(row), "items_memo": memos_of(row),
                "memo": row["memo"] or "", "posted": True,
                "has_photo": bool(row["has_photo"]),
                "updated_at": row["updated_at"],
            })

        ranking = []
        for uid, p in profs.items():
            ranking.append(
                {
                    "key": uid,
                    "name": p["name"],
                    "emoji": p["emoji"],
                    "week": week.get(uid, 0),
                    "month": month.get(uid, 0),
                    "streak": streak_of(perfect.get(uid), today),
                    "today": 0,
                }
            )
        for entry in feed:
            for row in ranking:
                if row["key"] == entry["key"]:
                    row["today"] = entry["n"]
                    break
        ranking.sort(key=lambda r: (-r["week"], -r["month"], -r["today"], r["name"]))

        return jsonify(
            ok=True,
            day=t,
            week_start=week_start,
            month_start=month_start,
            total=TOTAL,
            feed=feed,
            feed_month=feed_month,
            board=board_of(conn),
            soop_attendance=soop_attendance_of(conn, uid_of()),
            pv_goals=PV_GOALS,
            ranking=ranking,
            lounge=lounge_list(conn),
            meeting=meeting_of(conn),
            soop=soop_of(conn),
            album=album_list(conn, uid_of()),
            zones=zone_summary(conn, uid_of()),
            wishes=wish_summary(conn, uid_of()),
            awards=awards_of(conn, uid_of()),
            wallet=wallet_of(conn, uid_of()) if profile_of(conn, uid_of()) else None,
            team={
                "week": sum(week.values()),
                "month": sum(month.values()),
                "people": len(profs),
                "today_people": len(feed),
                "today_cores": today_cores,
            },
        )
    finally:
        conn.close()


@app.get("/api/mine")
def api_mine():
    conn = db()
    try:
        uid = uid_of()
        today = now_kst().date()
        t = today.isoformat()
        week_start = (today - timedelta(days=today.weekday())).isoformat()
        month_start = today.replace(day=1).isoformat()

        row = conn.execute(
            "SELECT items, n, memo, items_memo, updated_at, posted, (thumb IS NOT NULL) AS has_photo "
            "FROM checkins WHERE uid=? AND day=?",
            (uid, t),
        ).fetchone()

        mine_reacts = {
            r["target"]: r["emoji"]
            for r in conn.execute(
                "SELECT target, emoji FROM reactions WHERE uid=? AND day=?", (uid, t)
            )
        }

        week = sums_from(conn, week_start)
        month = sums_from(conn, month_start)
        perfect = perfect_days(conn)

        prof = profile_of(conn, uid)
        spot = None
        if prof:
            lrow = ensure_lounge(conn, uid)
            if lrow:
                spot = {"x": round(float(lrow["x"]), 2), "y": round(float(lrow["y"]), 2),
                        "bubble": lrow["bubble"] or ""}

        return jsonify(
            ok=True,
            key=uid,
            role=who_role(conn, uid),
            profile=prof,
            day=t,
            today={
                "items": today_items(row),
                "n": int(row["n"] or 0) if row else 0,
                "memo": (row["memo"] or "") if row else "",
                "items_memo": memos_of(row),
                "posted": bool(row["posted"]) if row else False,
                "has_photo": bool(row["has_photo"]) if row else False,
                "updated_at": row["updated_at"] if row else None,
            },
            lounge=spot,
            streak=streak_of(perfect.get(uid), today),
            week=week.get(uid, 0),
            month=month.get(uid, 0),
            reactions=mine_reacts,
            wallet=wallet_of(conn, uid) if prof else None,
        )
    finally:
        conn.close()


@app.get("/api/photo")
def api_photo():
    uid = request.args.get("u") or ""
    day = request.args.get("d") or ""
    want_thumb = request.args.get("t") == "1"
    conn = db()
    try:
        row = conn.execute(
            "SELECT photo, thumb, updated_at FROM checkins WHERE uid=? AND day=?",
            (uid, day),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return Response(status=404)
    data = row["thumb"] if want_thumb and row["thumb"] else row["photo"]
    if not data:
        return Response(status=404)
    try:
        header, payload = data.split(",", 1)
        mime = header.split(";")[0].split(":")[1]
        raw = base64.b64decode(payload)
    except Exception:
        return Response(status=404)
    return Response(raw, mimetype=mime, headers={"Cache-Control": "no-store"})


@app.post("/api/profile")
def api_profile():
    body = request.get_json(silent=True) or {}
    name = clean_name(body.get("name"))
    if not name:
        return fail("이름을 한 글자 이상 적어 주세요")
    emoji = body.get("emoji")
    if emoji not in EMOJIS:
        emoji = "🔥"
    conn = db()
    try:
        uid = uid_of()
        before = profile_of(conn, uid)
        want_gender = body.get("gender")
        if want_gender not in GENDERS:
            want_gender = (before or {}).get("gender", "female")
        ts = now_kst().isoformat(timespec="seconds")
        # 로그인 이름도 같이 바꿔서, 다음에 새 이름 + 같은 PIN 으로 들어올 수 있게 한다.
        acct = auth_user(conn, uid)
        key = name_key(name)
        if acct and key != acct["name_key"]:
            clash = conn.execute(
                "SELECT uid FROM auth_users WHERE name_key=? AND uid<>?", (key, uid)
            ).fetchone()
            if clash:
                return fail("이미 다른 파트너가 쓰는 이름이에요. 조금 다르게 지어 주세요")
            conn.execute(
                "UPDATE auth_users SET name=?, name_key=? WHERE uid=?", (name, key, uid)
            )
        conn.execute(
            "INSERT INTO profiles(uid, name, emoji, gender, updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(uid) DO UPDATE SET name=excluded.name, emoji=excluded.emoji, "
            "gender=excluded.gender, updated_at=excluded.updated_at",
            (uid, name, emoji, want_gender, ts),
        )
        conn.commit()
        ensure_lounge(conn, uid)
        # 성별을 바꾸면 그 성별이 쓸 수 없는 아이템은 기본 아이템으로 안전하게 바꾼다.
        wr = wallet_row(conn, uid)
        fit = fit_for_gender(fit_of(wr["equipped_json"]), want_gender)
        if fit != fit_of(wr["equipped_json"]):
            conn.execute(
                "UPDATE wallets SET equipped_json=?, updated_at=? WHERE uid=?",
                (json.dumps(fit), ts, uid),
            )
            conn.commit()
        return jsonify(ok=True, profile={"name": name, "emoji": emoji, "gender": want_gender})
    finally:
        conn.close()


@app.post("/api/checkin")
def api_checkin():
    uid = uid_of()
    t = today_str()
    body = request.get_json(silent=True) or {}
    conn = db()
    try:
        row = conn.execute(
            "SELECT items, memo, items_memo, photo, thumb, posted FROM checkins WHERE uid=? AND day=?",
            (uid, t),
        ).fetchone()

        try:
            if "items" in body:
                items = clean_items(body["items"])
            else:
                items = today_items(row)
            if "memo" in body:
                memo = clean_memo(body["memo"])
            else:
                memo = (row["memo"] or "") if row else ""
            if "items_memo" in body:
                memos = clean_items_memo(body["items_memo"])
            else:
                memos = memos_of(row)
            if "photo" in body:
                photo = body["photo"]
                if photo is None:
                    photo_url, thumb_url = None, None
                elif isinstance(photo, dict):
                    photo_url = clean_image(photo.get("data"), 420000)
                    thumb_url = clean_image(photo.get("thumb"), 90000) or photo_url
                    if not photo_url:
                        raise ValueError("사진을 읽지 못했어요")
                else:
                    raise ValueError("사진을 읽지 못했어요")
            else:
                photo_url = row["photo"] if row else None
                thumb_url = row["thumb"] if row else None
        except ValueError as exc:
            return fail(str(exc))

        memos = {k: v for k, v in memos.items() if v and int(k) in items}
        n = len(items)
        ts = now_kst().isoformat(timespec="seconds")
        before = today_items(row)
        posted = 1 if (body.get("post") in (1, True, "1", "true")) else int((row["posted"] if row else 0) or 0)
        had_post = bool(row and int(row["posted"] or 0))

        if n == 0 and not memo and not photo_url:
            conn.execute("DELETE FROM checkins WHERE uid=? AND day=?", (uid, t))
            conn.execute("DELETE FROM reactions WHERE target=? AND day=?", (uid, t))
            conn.execute("DELETE FROM comments WHERE target_uid=? AND target_date=?", (uid, t))
            posted = 0
        elif row:
            conn.execute(
                "UPDATE checkins SET items=?, n=?, memo=?, items_memo=?, photo=?, thumb=?, posted=?, updated_at=? "
                "WHERE uid=? AND day=?",
                (json.dumps(items), n, memo, json.dumps(memos, ensure_ascii=False),
                 photo_url, thumb_url, posted, ts, uid, t),
            )
        else:
            conn.execute(
                "INSERT INTO checkins(uid, day, items, n, memo, items_memo, photo, thumb, posted, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (uid, t, json.dumps(items), n, memo, json.dumps(memos, ensure_ascii=False),
                 photo_url, thumb_url, posted, ts, ts),
            )
        # 📺 전광판 중계 — 새로 완료한 도장마다 한 줄 (10개 중 몇 번째인지 포함)
        added_items = [i for i in items if i not in before]
        if added_items:
            prof = profile_of(conn, uid)
            who = (prof or {}).get("name") or "파트너"
            base = len(before)
            for offset, item in enumerate(added_items, start=1):
                nth = base + offset
                board_event(
                    conn, "stamp", uid, who,
                    "%s님이 %s을(를) 완료하였습니다 · 10개 중 %d번째" % (
                        who, ITEM_NAMES[item], nth),
                    item=item, n=nth)
        conn.commit()

        # 🔔 새 인증 글을 '처음' 올린 순간이면 다른 팀원 기기로 알림
        if posted and not had_post:
            push_service.notify("post", uid)

        today = now_kst().date()
        perfect = perfect_days(conn)
        week = sums_from(conn, (today - timedelta(days=today.weekday())).isoformat())
        month = sums_from(conn, today.replace(day=1).isoformat())

        # 코인 규칙: 도장 1개 +1 · 취소하면 -1 · 10개 다 해서 인증을 올렸을 때만 +10
        earned = 0
        if profile_of(conn, uid):
            stamp_earned, added_n, removed_n = sync_stamp_coins(conn, uid, t, before, items)
            earned += stamp_earned
            if posted and n >= TOTAL:
                earned += feed_bonus(conn, uid, t)
            elif had_post or (not posted):
                earned += feed_bonus_off(conn, uid, t)
        conn.commit()

        return jsonify(
            ok=True,
            n=n,
            day=t,
            items_memo=memos,
            has_photo=bool(photo_url),
            stamps_added=added_n,
            stamps_removed=removed_n,
            posted=bool(posted),
            feed_bonus=bool(posted and n >= TOTAL),
            coins_earned=earned,
            wallet=wallet_of(conn, uid) if profile_of(conn, uid) else None,
            streak=streak_of(perfect.get(uid), today),
            week=week.get(uid, 0),
            month=month.get(uid, 0),
        )
    finally:
        conn.close()


@app.post("/api/checkin_delete")
def api_checkin_delete():
    """오늘 내 인증(피드 글) 지우기 — 받았던 10코어 보너스(+10)도 같이 회수한다.

    도장 코인(도장 1개 +1)은 도장을 취소할 때만 빠지므로 여기서는 건드리지 않는다.
    """
    uid = uid_of()
    t = today_str()
    conn = db()
    try:
        row = conn.execute(
            "SELECT items FROM checkins WHERE uid=? AND day=?", (uid, t)
        ).fetchone()
        if not row:
            return fail("지울 인증이 없어요", 404)
        taken = 0
        # 인증을 지우면 그날 찍었던 도장(+1씩)과 10코어 보너스(+10)도 같이 회수한다.
        for item in today_items(row):
            taken += unstamp_coin(conn, uid, t, item)
        taken += feed_bonus_off(conn, uid, t)
        conn.execute("DELETE FROM checkins WHERE uid=? AND day=?", (uid, t))
        conn.execute("DELETE FROM reactions WHERE target=? AND day=?", (uid, t))
        conn.execute("DELETE FROM comments WHERE target_uid=? AND target_date=?", (uid, t))
        conn.commit()
        return jsonify(ok=True, day=t, coins_taken=taken,
                       wallet=wallet_of(conn, uid) if profile_of(conn, uid) else None)
    finally:
        conn.close()


@app.post("/api/item_memo")
def api_item_memo():
    """도장 하나의 세부 메모만 저장한다. 도장을 찍은 항목에만 쓸 수 있다."""
    uid = uid_of()
    t = today_str()
    body = request.get_json(silent=True) or {}
    item = body.get("item")
    if isinstance(item, bool) or not isinstance(item, int) or not (0 <= item < TOTAL):
        return fail("어느 도장인지 찾지 못했어요")
    try:
        memo = clean_item_memo(body.get("memo"))
    except ValueError as exc:
        return fail(str(exc))

    conn = db()
    try:
        row = conn.execute(
            "SELECT items, n, memo, items_memo, updated_at FROM checkins WHERE uid=? AND day=?",
            (uid, t),
        ).fetchone()
        if not row:
            return fail("먼저 도장을 찍어 주세요", 404)
        items = today_items(row)
        if item not in items:
            return fail("먼저 도장을 찍어 주세요", 404)
        memos = memos_of(row)
        if memo:
            memos[str(item)] = memo
        else:
            memos.pop(str(item), None)
        conn.execute(
            "UPDATE checkins SET items_memo=? WHERE uid=? AND day=?",
            (json.dumps(memos, ensure_ascii=False), uid, t),
        )
        conn.commit()
        return jsonify(ok=True, items_memo=memos, item=item, memo=memos.get(str(item), ""))
    finally:
        conn.close()


@app.post("/api/react")
def api_react():
    uid = uid_of()
    t = today_str()
    body = request.get_json(silent=True) or {}
    target = body.get("target")
    emoji = body.get("emoji")
    if not isinstance(target, str) or not target:
        return fail("누구에게 응원할지 찾지 못했어요")
    if emoji not in REACTIONS:
        return fail("응원을 찾지 못했어요")

    conn = db()
    try:
        exists = conn.execute(
            "SELECT 1 FROM checkins WHERE uid=? AND day=?", (target, t)
        ).fetchone()
        if not exists:
            return fail("오늘 인증이 없어 응원할 수 없어요", 404)

        current = conn.execute(
            "SELECT emoji FROM reactions WHERE uid=? AND target=? AND day=?", (uid, target, t)
        ).fetchone()
        if current and current["emoji"] == emoji:
            conn.execute(
                "DELETE FROM reactions WHERE uid=? AND target=? AND day=?", (uid, target, t)
            )
            mine = None
        else:
            conn.execute(
                "INSERT INTO reactions(uid, target, day, emoji, created_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(uid, target, day) DO UPDATE SET emoji=excluded.emoji, "
                "created_at=excluded.created_at",
                (uid, target, t, emoji, now_kst().isoformat(timespec="seconds")),
            )
            mine = emoji
        conn.commit()

        counts = {
            r["emoji"]: int(r["c"])
            for r in conn.execute(
                "SELECT emoji, COUNT(*) AS c FROM reactions WHERE target=? AND day=? GROUP BY emoji",
                (target, t),
            )
        }
        return jsonify(ok=True, counts=counts, mine=mine)
    finally:
        conn.close()


@app.post("/api/comment")
def api_comment():
    uid = uid_of()
    t = today_str()
    body = request.get_json(silent=True) or {}
    target = body.get("target")
    if not isinstance(target, str) or not target:
        return fail("어느 인증에 남길지 찾지 못했어요")
    try:
        text = clean_comment(body.get("text"))
    except ValueError as exc:
        return fail(str(exc))

    conn = db()
    try:
        if not conn.execute(
            "SELECT 1 FROM checkins WHERE uid=? AND day=?", (target, t)
        ).fetchone():
            return fail("오늘 인증이 없어 댓글을 남길 수 없어요", 404)
        total = conn.execute(
            "SELECT COUNT(*) AS c FROM comments WHERE target_date=? AND target_uid=?",
            (t, target),
        ).fetchone()["c"]
        if int(total) >= 60:
            return fail("오늘 이 인증에는 댓글이 가득 찼어요", 429)
        mine = conn.execute(
            "SELECT COUNT(*) AS c FROM comments WHERE target_date=? AND target_uid=? AND author_uid=?",
            (t, target, uid),
        ).fetchone()["c"]
        if int(mine) >= 20:
            return fail("댓글은 조금 뒤에 더 남겨 주세요", 429)

        ts = now_kst().isoformat(timespec="seconds")
        cur = conn.execute(
            "INSERT INTO comments(target_uid, target_date, author_uid, text, created_at) "
            "VALUES(?,?,?,?,?)",
            (target, t, uid, text, ts),
        )
        conn.commit()
        p = profile_of(conn, uid) or {"name": "파트너", "emoji": "🔥"}
        return jsonify(
            ok=True,
            comment={
                "id": cur.lastrowid,
                "author": uid,
                "name": p["name"],
                "emoji": p["emoji"],
                "text": text,
                "created_at": ts,
            },
        )
    finally:
        conn.close()


@app.post("/api/comment_delete")
def api_comment_delete():
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    cid = body.get("id")
    if isinstance(cid, bool) or not isinstance(cid, int):
        return fail("어떤 댓글인지 찾지 못했어요")

    conn = db()
    try:
        row = conn.execute(
            "SELECT id, author_uid FROM comments WHERE id=?", (cid,)
        ).fetchone()
        if not row:
            return fail("이미 지워진 댓글이에요", 404)
        if row["author_uid"] != uid:
            return fail("내가 쓴 댓글만 지울 수 있어요", 403)
        conn.execute("DELETE FROM comments WHERE id=?", (cid,))
        conn.commit()
        return jsonify(ok=True, id=cid)
    finally:
        conn.close()


@app.get("/api/lounge")
def api_lounge():
    """라운지 폴링 — 부를 때마다 이 사람의 하트비트(last_seen)를 같이 남긴다.

    ?lite=1 은 0.5초 폴링용 초경량 응답이다.  하트비트 UPDATE 한 줄과 지금
    서 있는 사람 목록만 담고, 도장·피드·단상·존·지갑 같은 무거운 조회는
    하나도 하지 않는다.
    """
    conn = db(fast=True)
    try:
        uid = uid_of()
        lite = (request.args.get("lite") or "") in ("1", "true", "yes")
        # 하트비트를 남기기 *직전* 의 자리 상태 — 라운지에 '새로 들어왔는지' 판단에 쓴다
        row = conn.execute(
            "SELECT last_seen, online FROM lounge WHERE uid=?", (uid,)
        ).fetchone()
        if (not row) and profile_of(conn, uid):
            row = ensure_lounge(conn, uid)          # 처음 온 사람은 빈 자리를 만들어 준다
        # 하트비트: 자리가 있으면 UPDATE 한 줄로 끝난다
        ts = now_kst().isoformat(timespec="seconds")
        conn.execute(
            "UPDATE lounge SET last_seen=?, online=1 WHERE uid=?", (ts, uid)
        )
        conn.commit()
        if row:
            push_service.notify_entry(
                conn, uid, (row["last_seen"] or ""), int((row["online"] or 0))
            )
        people = lounge_list(conn)
        if lite:
            return jsonify(
                ok=True,
                day=today_str(),
                lite=True,
                lounge=people,
                online_count=len(people),
                meeting=meeting_of(conn),
            )
        return jsonify(
            ok=True,
            day=today_str(),
            lounge=people,
            online_count=len(people),
            meeting=meeting_of(conn),
            zones=zone_summary(conn, uid),
            awards=awards_of(conn, uid),
            award_zone=AWARD_ZONE,
            wallet=wallet_of(conn, uid) if profile_of(conn, uid) else None,
        )
    finally:
        conn.close()


@app.post("/api/lounge_leave")
def api_lounge_leave():
    """탭을 닫거나 앱을 내릴 때 — DB 한 줄 UPDATE로 바로 오프라인.

    응답을 기다리지 않는 퇴장 신호라서(keepalive) 목록 계산 없이 바로 끝낸다.
    """
    uid = uid_of()
    if not uid or uid == "guest":
        return Response(status=204)
    conn = db(fast=True)
    try:
        conn.execute("UPDATE lounge SET online=0, last_seen='' WHERE uid=?", (uid,))
        conn.commit()
        return Response(status=204)
    finally:
        conn.close()


@app.post("/api/lounge_move")
def api_lounge_move():
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    try:
        x = float(body.get("x"))
        y = float(body.get("y"))
    except (TypeError, ValueError):
        return fail("옮길 자리를 읽지 못했어요")
    if x != x or y != y:
        return fail("옮길 자리를 읽지 못했어요")
    x = min(94.0, max(6.0, x))
    y = min(92.0, max(18.0, y))

    # 걸어가는 목적지(있다면).  상댸는 이 좌표를 향해 같은 속도로 걸어간다.
    tx = body.get("tx")
    tz = body.get("tz")
    try:
        tx = None if tx is None else min(96.0, max(4.0, float(tx)))
        tz = None if tz is None else min(95.0, max(12.0, float(tz)))
    except (TypeError, ValueError):
        tx = tz = None
    if tx is None or tz is None or tx != tx or tz != tz:
        tx = tz = None

    conn = db(fast=True)
    try:
        if not profile_of(conn, uid):
            return fail("먼저 이름을 정해 주세요", 400)
        row = ensure_lounge(conn, uid)
        bubble = row["bubble"] or ""
        if "bubble" in body:
            try:
                bubble = clean_bubble(body.get("bubble"))
            except ValueError as exc:
                return fail(str(exc))
        # 자리(seat): 앉은 자리를 같이 보는 파트너에게도 남긴다
        seat = row["seat"] or ""
        if "seat" in body:
            try:
                seat = clean_seat(body.get("seat"))
            except ValueError as exc:
                return fail(str(exc))
        # 앉은 자세(자전거 앉아서/서서)
        pose = row["pose"] or ""
        if "pose" in body:
            pose = "stand" if body.get("pose") == "stand" else ""
        if not seat.startswith("ride"):
            pose = ""                 # 자전거 자리에서만 앉아서/서서
        ts = now_kst().isoformat(timespec="seconds")
        conn.execute(
            "UPDATE lounge SET x=?, y=?, tx=?, tz=?, bubble=?, seat=?, pose=?, updated_at=?, "
            "last_seen=?, online=1 WHERE uid=?",
            (x, y, tx, tz, bubble, seat, pose, ts, ts, uid),
        )
        conn.commit()
        p = profile_of(conn, uid) or {"name": "파트너", "emoji": "🔥"}
        # 라운지 탭을 열자마자 오는 신호 — 이때 '새로 들어왔다'를 다른 기기에 알린다
        push_service.notify_entry(
            conn, uid, (row["last_seen"] or ""), int((row["online"] or 0)), p["name"]
        )
        people = lounge_list(conn)
        return jsonify(
            ok=True,
            me={
                "key": uid,
                "name": p["name"],
                "emoji": p["emoji"],
                "x": round(x, 2),
                "y": round(y, 2),
                "tx": None if tx is None else round(tx, 2),
                "tz": None if tz is None else round(tz, 2),
                "bubble": bubble,
                "seat": seat,
                "pose": pose,
                "updated_at": ts,
            },
            lounge=people,
            online_count=len(people),
        )
    finally:
        conn.close()


# ----------------------------------------------------------------- zones

@app.get("/api/zones")
def api_zones():
    conn = db()
    try:
        uid = uid_of()
        return jsonify(
            ok=True,
            day=today_str(),
            zones=zone_board(conn, uid),
            board=board_of(conn),
            soop_attendance=soop_attendance_of(conn, uid),
            awards=awards_of(conn, uid),
            award_zone=AWARD_ZONE,
        )
    finally:
        conn.close()


@app.post("/api/zone_session")
def api_zone_session():
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    zone = body.get("zone")
    if zone not in ZONE_MAP:
        return fail("어느 존인지 찾지 못했어요")
    try:
        time_text = clean_text(body.get("time"), 20, "시간")
        title = clean_text(body.get("title"), 40, "한 마디")
    except ValueError as exc:
        return fail(str(exc))
    if not time_text:
        return fail("언제 모일지 적어 주세요")
    if not title:
        return fail("같이 뭘 할지 한 마디 적어 주세요")

    conn = db()
    try:
        if not profile_of(conn, uid):
            return fail("먼저 이름을 정해 주세요", 400)
        since = (now_kst() - timedelta(hours=12)).isoformat(timespec="seconds")
        recent = conn.execute(
            "SELECT COUNT(*) AS c FROM zone_sessions WHERE host_uid=? AND zone_id=? "
            "AND created_at>=?",
            (uid, zone, since),
        ).fetchone()["c"]
        if int(recent) >= 4:
            return fail("이 존에는 조금 뒤에 또 올려 주세요", 429)
        ts = now_kst().isoformat(timespec="seconds")
        cur = conn.execute(
            "INSERT INTO zone_sessions(zone_id, host_uid, title, time_text, "
            "participants_json, created_at) VALUES(?,?,?,?,?,?)",
            (zone, uid, title, time_text, json.dumps([uid]), ts),
        )
        sid = cur.lastrowid
        conn.execute(
            "DELETE FROM zone_sessions WHERE zone_id=? AND id NOT IN "
            "(SELECT id FROM zone_sessions WHERE zone_id=? ORDER BY id DESC LIMIT 30)",
            (zone, zone),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM zone_sessions WHERE id=?", (sid,)).fetchone()
        return jsonify(
            ok=True,
            session=session_of(row, all_profiles(conn), uid),
            zones=zone_summary(conn, uid),
        )
    finally:
        conn.close()


@app.post("/api/zone_join")
def api_zone_join():
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    sid = body.get("id")
    if isinstance(sid, bool) or not isinstance(sid, int):
        return fail("어느 모임인지 찾지 못했어요")

    conn = db()
    try:
        if not profile_of(conn, uid):
            return fail("먼저 이름을 정해 주세요", 400)
        row = conn.execute("SELECT * FROM zone_sessions WHERE id=?", (sid,)).fetchone()
        if not row:
            return fail("이미 지나간 모임이에요", 404)
        parts = json_list(row["participants_json"])
        if uid in parts:
            parts = [k for k in parts if k != uid]
        else:
            if len(parts) >= 30:
                return fail("이 모임은 자리가 가득 찼어요", 429)
            parts.append(uid)
        conn.execute(
            "UPDATE zone_sessions SET participants_json=? WHERE id=?",
            (json.dumps(parts), sid),
        )
        earned = 0
        if uid in parts:
            earned = grant_coins(conn, uid, today_str(), "zone", row["zone_id"], ZONE_COIN)
        conn.commit()
        row = conn.execute("SELECT * FROM zone_sessions WHERE id=?", (sid,)).fetchone()
        return jsonify(
            ok=True,
            session=session_of(row, all_profiles(conn), uid),
            zones=zone_summary(conn, uid),
            coins_earned=earned,
            wallet=wallet_of(conn, uid),
        )
    finally:
        conn.close()


@app.get("/api/promotions")
def api_promotions():
    """프로모션 게시판 — 저장해 둔 목록을 곧바로 돌려준다.

    사이트에서 새 공지를 읽는 일은 뒤(백그라운드)에서 하고, 이 응답은
    기다리지 않는다.  ?live=1 은 '지금 한 번 다시 읽어 달라'는 뜻이다.
    """
    want_live = request.args.get("live") == "1"
    month = promo_month_key()
    cache = promo_cache_read()
    notices = cache.get("notices") or []
    refreshed = cache.get("refreshed_at")
    cached_month = cache.get("month") or ""
    age = promo_cache_age(cache)
    stale = (not notices) or (cached_month != month) or (age is None) or (age > PROMO_CACHE_TTL)

    refreshing = False
    error = ""
    auto = False
    if want_live or stale:
        refreshing = promo_refresh_async(month)
        auto = not want_live
        if not refreshing and stale:
            error = "사이트에 잠시 연결하지 못했어요"

    builtin_ok = (month == BUILTIN_MONTH)
    items = PROMOTIONS if builtin_ok else []
    source = "live" if notices and cached_month == month else ("builtin" if builtin_ok else "none")

    if builtin_ok:
        note = "가격·PV는 2026년 12월 기준이에요. 재고와 주문 가능 여부는 주문할 때 한 번 더 확인해 주세요."
    else:
        note = ("%s 목록은 한국암웨이 사이트에서 매월 자동으로 다시 읽어요. "
                "아래 공지를 확인하고, 자세한 조건은 주문 화면에서 한 번 더 확인해 주세요."
                % promo_month_label(month))

    return jsonify(
        ok=True,
        month=promo_month_label(month),
        month_key=month,
        builtin_month=BUILTIN_MONTH,
        items=items,
        notices=notices,
        source=source,
        auto=auto,
        refreshing=refreshing,
        refreshed_at=refreshed,
        error=error,
        site="https://www.amway.co.kr/",
        note=note,
    )


@app.post("/api/product_ask")
def api_product_ask():
    """Amway 제품 상담소 — 외부 LLM 없이 내장 제품 정보로 바로 답한다."""
    body = request.get_json(silent=True) or {}
    question = clean_text(body.get("question"), 160, "질문")
    if not question:
        return fail("궁금한 걸 한 줄로 적어 주세요")
    return jsonify(ok=True, question=question, answer=product_answer(question),
                   chips=PRODUCT_CHIPS)


@app.get("/api/product_chips")
def api_product_chips():
    return jsonify(ok=True, chips=PRODUCT_CHIPS)


@app.post("/api/zone_session_delete")
def api_zone_session_delete():
    """잡아 둔 약속을 지운다. 올린 사람 본인이나 방장(owner)만 지울 수 있다."""
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    sid = body.get("id")
    if isinstance(sid, bool) or not isinstance(sid, int):
        return fail("어느 약속인지 찾지 못했어요")

    conn = db()
    try:
        row = conn.execute("SELECT * FROM zone_sessions WHERE id=?", (sid,)).fetchone()
        if not row:
            return fail("이미 지워진 약속이에요", 404)
        if row["host_uid"] != uid:
            return fail("약속을 올린 사람만 지울 수 있어요", 403)
        zone = row["zone_id"]
        # 모임 행과 함께 참여 명단(participants_json)도 같이 없어진다.
        conn.execute("DELETE FROM zone_sessions WHERE id=?", (sid,))
        conn.commit()
        return jsonify(ok=True, id=sid, zone=zone, zones=zone_summary(conn, uid))
    finally:
        conn.close()


@app.post("/api/zone_photo")
def api_zone_photo():
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    zone = body.get("zone")
    if zone not in ZONE_MAP:
        return fail("어느 존인지 찾지 못했어요")
    try:
        caption = clean_text(body.get("caption"), 40, "한 마디")
        photo = body.get("photo")
        if not isinstance(photo, dict):
            raise ValueError("사진을 읽지 못했어요")
        data = clean_image(photo.get("data"), 420000)
        thumb = clean_image(photo.get("thumb"), 90000) or data
        if not data:
            raise ValueError("사진을 읽지 못했어요")
    except ValueError as exc:
        return fail(str(exc))

    conn = db()
    try:
        if not profile_of(conn, uid):
            return fail("먼저 이름을 정해 주세요", 400)
        ts = now_kst().isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO zone_photos(zone_id, uid, photo, thumb, caption, created_at) "
            "VALUES(?,?,?,?,?,?)",
            (zone, uid, data, thumb, caption, ts),
        )
        conn.execute(
            "DELETE FROM zone_photos WHERE zone_id=? AND id NOT IN "
            "(SELECT id FROM zone_photos WHERE zone_id=? ORDER BY id DESC LIMIT 12)",
            (zone, zone),
        )
        earned = grant_coins(conn, uid, today_str(), "zone", zone, ZONE_COIN)
        conn.commit()
        return jsonify(
            ok=True,
            zones=zone_summary(conn, uid),
            coins_earned=earned,
            wallet=wallet_of(conn, uid),
        )
    finally:
        conn.close()


@app.get("/api/zone_photo")
def api_zone_photo_get():
    zone = request.args.get("z") or ""
    raw = request.args.get("p") or ""
    want_thumb = request.args.get("t") == "1"
    try:
        pid = int(raw)
    except (TypeError, ValueError):
        return Response(status=404)

    conn = db()
    try:
        row = conn.execute(
            "SELECT photo, thumb FROM zone_photos WHERE id=? AND zone_id=?", (pid, zone)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return Response(status=404)
    data = row["thumb"] if want_thumb and row["thumb"] else row["photo"]
    if not data:
        return Response(status=404)
    try:
        header, payload = data.split(",", 1)
        mime = header.split(";")[0].split(":")[1]
        raw_bytes = base64.b64decode(payload)
    except Exception:
        return Response(status=404)
    return Response(raw_bytes, mimetype=mime, headers={"Cache-Control": "no-store"})


@app.post("/api/cheer")
def api_cheer():
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    target = body.get("target")
    if not isinstance(target, str) or not target:
        return fail("누구를 축하할지 찾지 못했어요")

    conn = db()
    try:
        if not profile_of(conn, uid):
            return fail("먼저 이름을 정해 주세요", 400)
        if not profile_of(conn, target):
            return fail("그 파트너를 찾지 못했어요", 404)
        ws = month_start_str()
        row = conn.execute(
            "SELECT 1 FROM cheers WHERE week=? AND target_uid=? AND by_uid=?",
            (ws, target, uid),
        ).fetchone()
        if row:
            conn.execute(
                "DELETE FROM cheers WHERE week=? AND target_uid=? AND by_uid=?",
                (ws, target, uid),
            )
            mine = False
        else:
            conn.execute(
                "INSERT INTO cheers(week, target_uid, by_uid, created_at) VALUES(?,?,?,?)",
                (ws, target, uid, now_kst().isoformat(timespec="seconds")),
            )
            mine = True
        conn.commit()
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM cheers WHERE week=? AND target_uid=?", (ws, target)
        ).fetchone()["c"]
        return jsonify(
            ok=True,
            target=target,
            cheers=int(count),
            mine=mine,
            awards=awards_of(conn, uid),
        )
    finally:
        conn.close()


@app.get("/api/wallet")
def api_wallet():
    conn = db()
    try:
        uid = uid_of()
        if not profile_of(conn, uid):
            return jsonify(ok=True, wallet=None, shops=SHOP,
                           need="이름을 먼저 정해 주세요")
        return jsonify(ok=True, wallet=wallet_of(conn, uid), shops=SHOP,
                       rules={"stamp": STAMP_COIN, "feed": FEED_BONUS, "zone": ZONE_COIN})
    finally:
        conn.close()


@app.post("/api/shop_buy")
def api_shop_buy():
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    item_id = body.get("item")
    if not isinstance(item_id, str) or item_id not in SHOP_MAP:
        return fail("그 아이템을 찾지 못했어요")

    conn = db()
    try:
        if not profile_of(conn, uid):
            return fail("먼저 이름을 정해 주세요", 400)
        item = SHOP_MAP[item_id]
        if item.get("event_only"):
            return fail("이 아이템은 월간 10코어 1등에게만 지급돼요", 403)
        if not item_fits_gender(item_id, profile_gender(conn, uid)):
            return fail("지금 캐릭터 성별에는 살 수 없는 아이템이에요", 400)
        row = wallet_row(conn, uid)
        owned = json_list(row["owned_json"])
        if item_id in owned:
            return fail("이미 가지고 있어요", 409)
        price = int(item["price"])
        if int(row["coins"]) < price:
            return fail("코인이 모자라요", 400)
        owned.append(item_id)
        ts = now_kst().isoformat(timespec="seconds")
        conn.execute(
            "UPDATE wallets SET coins = coins - ?, owned_json=?, updated_at=? WHERE uid=?",
            (price, json.dumps(owned), ts, uid),
        )
        conn.commit()
        return jsonify(ok=True, bought=item_id, wallet=wallet_of(conn, uid))
    finally:
        conn.close()


@app.post("/api/shop_equip")
def api_shop_equip():
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    item_id = body.get("item")
    if not isinstance(item_id, str) or item_id not in SHOP_MAP:
        return fail("그 아이템을 찾지 못했어요")

    conn = db()
    try:
        if not profile_of(conn, uid):
            return fail("먼저 이름을 정해 주세요", 400)
        item = SHOP_MAP[item_id]
        if not item_fits_gender(item_id, profile_gender(conn, uid)):
            return fail("지금 캐릭터 성별에는 입을 수 없는 아이템이에요", 400)
        row = wallet_row(conn, uid)
        owned = json_list(row["owned_json"])
        if item_id not in owned and item_id not in FREE_ITEMS:
            return fail("먼저 상점에서 사야 해요", 403)
        fit = fit_of(row["equipped_json"])
        kind = item["kind"]
        if kind in fit:
            fit[kind] = item_id
        ts = now_kst().isoformat(timespec="seconds")
        conn.execute(
            "UPDATE wallets SET equipped_json=?, updated_at=? WHERE uid=?",
            (json.dumps(fit), ts, uid),
        )
        conn.commit()
        return jsonify(ok=True, equipped=fit,
                       wallet=wallet_of(conn, uid), lounge=lounge_list(conn))
    finally:
        conn.close()


@app.post("/api/meeting_link")
def api_meeting_link():
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    url = safe_link(body.get("url"))
    if not url:
        return fail("https://로 시작하는 화상방 링크만 넣을 수 있어요")
    try:
        title = clean_title(body.get("title"))
    except ValueError as exc:
        return fail(str(exc))

    conn = db()
    try:
        if not profile_of(conn, uid):
            return fail("먼저 이름을 정해 주세요", 400)
        ts = now_kst().isoformat(timespec="seconds")
        value = json.dumps({"url": url, "title": title}, ensure_ascii=False)
        conn.execute(
            "INSERT INTO settings(key, value, by_uid, updated_at) VALUES('meeting',?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, by_uid=excluded.by_uid, "
            "updated_at=excluded.updated_at",
            (value, uid, ts),
        )
        conn.commit()
        return jsonify(ok=True, meeting=meeting_of(conn))
    finally:
        conn.close()


@app.post("/api/meeting_clear")
def api_meeting_clear():
    uid = uid_of()
    conn = db()
    try:
        row = conn.execute(
            "SELECT by_uid FROM settings WHERE key='meeting'"
        ).fetchone()
        if not row:
            return jsonify(ok=True, meeting=None)
        if row["by_uid"] != uid:
            return fail("링크를 등록한 사람만 지울 수 있어요", 403)
        conn.execute("DELETE FROM settings WHERE key='meeting'")
        conn.commit()
        return jsonify(ok=True, meeting=None)
    finally:
        conn.close()


# ------------------------------------------------------------------ 소원 트리
# 2027 삿포로 비전트립을 향한 팀 소원.  트리에 소원을 달고(wishes),
# 서로의 소원에 "같이 기도하기"(wish_prayers)를 누른다.

WISH_MAX = 80              # 소원 한 줄 길이
WISH_MONTH_MAX = 5         # 한 사람이 한 달에 다는 소원 수


def wish_month_key():
    return now_kst().strftime("%Y-%m")


def wish_summary(conn, uid=""):
    """트리 위에 달린 소원 수 — 화면의 오너먼트 개수가 이 값을 따라간다."""
    key = wish_month_key()
    total = conn.execute(
        "SELECT COUNT(*) AS c FROM wishes WHERE month_key=?", (key,)
    ).fetchone()["c"]
    people = conn.execute(
        "SELECT COUNT(DISTINCT user_id) AS c FROM wishes WHERE month_key=?", (key,)
    ).fetchone()["c"]
    prayers = conn.execute(
        "SELECT COUNT(*) AS c FROM wish_prayers p JOIN wishes w ON w.id=p.wish_id "
        "WHERE w.month_key=?", (key,)
    ).fetchone()["c"]
    mine = 0
    prayed = 0
    if uid:
        mine = conn.execute(
            "SELECT COUNT(*) AS c FROM wishes WHERE user_id=? AND month_key=?", (uid, key)
        ).fetchone()["c"]
        prayed = conn.execute(
            "SELECT COUNT(*) AS c FROM wish_prayers p JOIN wishes w ON w.id=p.wish_id "
            "WHERE p.user_id=? AND w.month_key=?", (uid, key)
        ).fetchone()["c"]
    return {
        "month": key,
        "count": int(total),
        "people": int(people),
        "prayers": int(prayers),
        "mine": int(mine),
        "prayed": int(prayed),
        "max": WISH_MONTH_MAX,
    }


def wish_list(conn, uid=""):
    """이번 달 소원 목록 — 최근 것부터.  같이 기도한 사람 이름도 같이 준다."""
    key = wish_month_key()
    profs = all_profiles(conn)
    rows = conn.execute(
        "SELECT id, user_id, user_name, content, created_at FROM wishes "
        "WHERE month_key=? ORDER BY id DESC LIMIT 60",
        (key,),
    ).fetchall()
    names = {}
    for p in conn.execute(
        "SELECT p.wish_id AS wish_id, p.user_id AS user_id FROM wish_prayers p "
        "JOIN wishes w ON w.id=p.wish_id WHERE w.month_key=? ORDER BY p.created_at",
        (key,),
    ):
        names.setdefault(int(p["wish_id"]), []).append(p["user_id"])
    out = []
    for r in rows:
        who = names.get(int(r["id"]), [])
        out.append(
            {
                "id": int(r["id"]),
                "key": r["user_id"],
                "name": r["user_name"],
                "content": r["content"],
                "created_at": r["created_at"],
                "prayers": len(who),
                "prayed": bool(uid) and uid in who,
                "prayer_names": [
                    (profs.get(u) or {}).get("name") or "파트너" for u in who
                ][:10],
            }
        )
    return out


def wish_bonus(uid, day, lo, hi):
    """같은 사람·같은 날에는 늘 같은 보상이 나오게 (10~20 코인)."""
    s = sum(ord(c) for c in (str(uid) + str(day)))
    return lo + (s % (hi - lo + 1))


@app.get("/api/wishes")
def api_wishes():
    conn = db()
    try:
        uid = uid_of()
        return jsonify(
            ok=True,
            wishes=wish_list(conn, uid),
            summary=wish_summary(conn, uid),
            wallet=wallet_of(conn, uid) if profile_of(conn, uid) else None,
        )
    finally:
        conn.close()


@app.post("/api/wish")
def api_wish():
    """소원 달기 — 하루 첫 소원에는 코인 10~20을 드린다."""
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    conn = db()
    try:
        prof = profile_of(conn, uid)
        if not prof:
            return fail("먼저 이름을 정해 주세요")
        try:
            text = clean_text(body.get("content"), WISH_MAX, "소원")
        except ValueError as exc:
            return fail(str(exc))
        if not text:
            return fail("소원을 한 줄로 적어 주세요")
        key = wish_month_key()
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM wishes WHERE user_id=? AND month_key=?", (uid, key)
        ).fetchone()["c"]
        if int(n) >= WISH_MONTH_MAX:
            return fail("이번 달 소원은 %d개까지 달 수 있어요" % WISH_MONTH_MAX)
        ts = now_kst().isoformat(timespec="seconds")
        cur = conn.execute(
            "INSERT INTO wishes(user_id, user_name, content, created_at, month_key) "
            "VALUES(?,?,?,?,?)",
            (uid, prof["name"], text, ts, key),
        )
        wid = int(cur.lastrowid)
        coins = grant_coins(conn, uid, today_str(), "wish", today_str(),
                            wish_bonus(uid, today_str(), 10, 20))
        conn.commit()
        push_service.notify("wish", uid)
        return jsonify(
            ok=True,
            id=wid,
            coins_added=coins,
            wishes=wish_list(conn, uid),
            summary=wish_summary(conn, uid),
            wallet=wallet_of(conn, uid),
        )
    finally:
        conn.close()


@app.post("/api/wish_pray")
def api_wish_pray():
    """🙏 같이 기도하기 — 누르면 켜지고 다시 누르면 꺼진다.  하루 첫 기도에 +5 코인."""
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    try:
        wid = int(body.get("wish_id") or body.get("id") or 0)
    except (TypeError, ValueError):
        wid = 0
    conn = db()
    try:
        if not profile_of(conn, uid):
            return fail("먼저 이름을 정해 주세요")
        row = conn.execute("SELECT id FROM wishes WHERE id=?", (wid,)).fetchone()
        if not row:
            return fail("소원을 찾지 못했어요")
        ts = now_kst().isoformat(timespec="seconds")
        had = conn.execute(
            "SELECT 1 FROM wish_prayers WHERE wish_id=? AND user_id=?", (wid, uid)
        ).fetchone()
        coins = 0
        if had:
            conn.execute(
                "DELETE FROM wish_prayers WHERE wish_id=? AND user_id=?", (wid, uid)
            )
            prayed = False
        else:
            conn.execute(
                "INSERT INTO wish_prayers(wish_id, user_id, created_at) VALUES(?,?,?)",
                (wid, uid, ts),
            )
            prayed = True
            coins = grant_coins(conn, uid, today_str(), "wish_pray", today_str(), 5)
        conn.commit()
        return jsonify(
            ok=True,
            id=wid,
            prayed=prayed,
            coins_added=coins,
            wishes=wish_list(conn, uid),
            summary=wish_summary(conn, uid),
            wallet=wallet_of(conn, uid),
        )
    finally:
        conn.close()


# ---------------------------------------------------------------- SOOP 미팅존
# 25센트 라이드 오른쪽 책상 구역.  온라인 미팅 시간표는 고정이고,
# SOOP 방송·미팅 링크는 팀이 하나를 같이 쓰고 고칠 수 있다.

SOOP_TIMETABLE = [
    {"day": "월", "start": "10:30", "end": "12:00"},
    {"day": "월", "start": "19:30", "end": "21:00"},
    {"day": "목", "start": "10:30", "end": "12:00"},
    {"day": "목", "start": "19:30", "end": "21:00"},
]


def soop_of(conn):
    row = conn.execute(
        "SELECT value, by_uid, updated_at FROM settings WHERE key='soop'"
    ).fetchone()
    out = {"url": "", "title": "", "by": "", "by_name": "", "updated_at": "",
           "timetable": SOOP_TIMETABLE,
           "guide": "https://www.sooplive.co.kr"}
    if not row:
        return out
    try:
        data = json.loads(row["value"])
    except (ValueError, TypeError):
        data = {}
    if isinstance(data, dict):
        out["url"] = safe_link(data.get("url")) or ""
        out["title"] = (data.get("title") or "")[:30]
    out["by"] = row["by_uid"] or ""
    out["by_name"] = (profile_of(conn, row["by_uid"]) or {}).get("name", "")
    out["updated_at"] = row["updated_at"]
    return out


REVIEW_MAX = 100            # 후기 한 줄 길이
REVIEW_LIMIT = 60           # 목록에 보여 줄 최근 후기 수


def meeting_reviews_of(conn, uid=""):
    """미팅 후기 — 최근 것부터.  오늘 것인지 표시해서 화면이 오늘 것을 크게 보여 준다."""
    day = today_str()
    profs = all_profiles(conn)
    out = []
    for r in conn.execute(
        "SELECT id, day, uid, text, created_at, updated_at FROM meeting_reviews "
        "ORDER BY id DESC LIMIT ?", (REVIEW_LIMIT,)
    ):
        who = profs.get(r["uid"]) or {}
        out.append({
            "id": int(r["id"]),
            "key": r["uid"],
            "name": who.get("name") or "파트너",
            "emoji": who.get("emoji") or "🔥",
            "text": r["text"],
            "day": r["day"],
            "today": r["day"] == day,
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "mine": bool(uid) and r["uid"] == uid,
        })
    return out


@app.get("/api/meeting_reviews")
def api_meeting_reviews():
    conn = db()
    try:
        revs = meeting_reviews_of(conn, uid_of())
        return jsonify(ok=True, today=today_str(), reviews=revs,
                       today_count=sum(1 for r in revs if r["today"]))
    finally:
        conn.close()


@app.post("/api/meeting_review")
def api_meeting_review():
    """오늘의 미팅 후기 남기기."""
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    try:
        text = clean_text(body.get("text"), REVIEW_MAX, "후기")
    except ValueError as exc:
        return fail(str(exc))
    if not text:
        return fail("오늘 미팅 후기를 한 줄로 적어 주세요")
    conn = db()
    try:
        if not profile_of(conn, uid):
            return fail("먼저 이름을 정해 주세요", 400)
        ts = now_kst().isoformat(timespec="seconds")
        cur = conn.execute(
            "INSERT INTO meeting_reviews(day, uid, text, created_at, updated_at) "
            "VALUES(?,?,?,?,?)", (today_str(), uid, text, ts, ts)
        )
        # 미팅 듣고 후기 남기면 +5코인 (하루 한 번)
        coins = grant_coins(conn, uid, today_str(), "meeting_review", "", 5)
        conn.commit()
        revs = meeting_reviews_of(conn, uid)
        return jsonify(ok=True, today=today_str(), reviews=revs,
                       id=cur.lastrowid, coins_earned=coins,
                       wallet=wallet_of(conn, uid),
                       today_count=sum(1 for r in revs if r["today"]))
    finally:
        conn.close()


@app.post("/api/meeting_review_edit")
def api_meeting_review_edit():
    """내 후기 고치기 (본인만)."""
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    try:
        rid = int(body.get("id") or 0)
    except (TypeError, ValueError):
        rid = 0
    try:
        text = clean_text(body.get("text"), REVIEW_MAX, "후기")
    except ValueError as exc:
        return fail(str(exc))
    if not text:
        return fail("후기를 한 줄로 적어 주세요")
    conn = db()
    try:
        row = conn.execute("SELECT uid FROM meeting_reviews WHERE id=?", (rid,)).fetchone()
        if not row:
            return fail("후기를 찾지 못했어요", 404)
        if row["uid"] != uid:
            return fail("내가 쓴 후기만 고칠 수 있어요", 403)
        conn.execute(
            "UPDATE meeting_reviews SET text=?, updated_at=? WHERE id=?",
            (text, now_kst().isoformat(timespec="seconds"), rid),
        )
        conn.commit()
        revs = meeting_reviews_of(conn, uid)
        return jsonify(ok=True, reviews=revs,
                       today_count=sum(1 for r in revs if r["today"]))
    finally:
        conn.close()


@app.post("/api/meeting_review_delete")
def api_meeting_review_delete():
    """내 후기 지우기 (본인만)."""
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    try:
        rid = int(body.get("id") or 0)
    except (TypeError, ValueError):
        rid = 0
    conn = db()
    try:
        row = conn.execute("SELECT uid FROM meeting_reviews WHERE id=?", (rid,)).fetchone()
        if not row:
            return fail("이미 지운 후기예요", 404)
        if row["uid"] != uid:
            return fail("내가 쓴 후기만 지울 수 있어요", 403)
        conn.execute("DELETE FROM meeting_reviews WHERE id=?", (rid,))
        conn.commit()
        revs = meeting_reviews_of(conn, uid)
        return jsonify(ok=True, reviews=revs,
                       today_count=sum(1 for r in revs if r["today"]))
    finally:
        conn.close()


@app.post("/api/soop_link")
def api_soop_link():
    """SOOP 방송·미팅 링크 등록·수정."""
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    url = safe_link(body.get("url"))
    if not url:
        return fail("https://로 시작하는 SOOP 링크만 넣을 수 있어요")
    try:
        title = clean_title(body.get("title"))
    except ValueError as exc:
        return fail(str(exc))
    conn = db()
    try:
        if not profile_of(conn, uid):
            return fail("먼저 이름을 정해 주세요", 400)
        ts = now_kst().isoformat(timespec="seconds")
        value = json.dumps({"url": url, "title": title}, ensure_ascii=False)
        conn.execute(
            "INSERT INTO settings(key, value, by_uid, updated_at) VALUES('soop',?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, by_uid=excluded.by_uid, "
            "updated_at=excluded.updated_at",
            (value, uid, ts),
        )
        conn.commit()
        return jsonify(ok=True, soop=soop_of(conn))
    finally:
        conn.close()


@app.post("/api/soop_clear")
def api_soop_clear():
    uid = uid_of()
    conn = db()
    try:
        row = conn.execute("SELECT by_uid FROM settings WHERE key='soop'").fetchone()
        if not row:
            return jsonify(ok=True, soop=soop_of(conn))
        if row["by_uid"] != uid:
            return fail("링크를 등록한 사람만 지울 수 있어요", 403)
        conn.execute("DELETE FROM settings WHERE key='soop'")
        conn.commit()
        return jsonify(ok=True, soop=soop_of(conn))
    finally:
        conn.close()


@app.post("/api/soop_attendance")
def api_soop_attendance():
    """soop미팅 참석 표시 — 오프라인 함께할 사람 / 온라인 참석 (다시 누르면 취소)."""
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    mode = body.get("mode")
    if mode not in ("offline", "online", ""):
        return fail("오프라인/온라인 중 하나로 표시해 주세요")
    conn = db()
    try:
        if not profile_of(conn, uid):
            return fail("먼저 이름을 정해 주세요", 400)
        current = conn.execute(
            "SELECT mode FROM soop_attendance WHERE day=? AND uid=?",
            (today_str(), uid)).fetchone()
        if not mode or (current and current["mode"] == mode):
            conn.execute(
                "DELETE FROM soop_attendance WHERE day=? AND uid=?",
                (today_str(), uid))
        else:
            conn.execute(
                "INSERT INTO soop_attendance(day, uid, mode, updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(day, uid) DO UPDATE SET mode=excluded.mode, "
                "updated_at=excluded.updated_at",
                (today_str(), uid, mode, now_kst().isoformat(timespec="seconds")))
        conn.commit()
        return jsonify(ok=True, soop_attendance=soop_attendance_of(conn, uid))
    finally:
        conn.close()


@app.get("/api/board")
def api_board():
    """전광판만 가볍게 다시 읽는다 (실시간 중계 폴링용)."""
    conn = db(fast=True)
    try:
        return jsonify(ok=True, board=board_of(conn))
    finally:
        conn.close()


# ---------------------------------------------------------------- WEZEST 사진첩
# 명예의 단상 오른쪽 게시판에 우리가 같이 찍은 사진을 모아 둔다.

ALBUM_MAX = 60              # 사진첩에 남겨 두는 최대 장수


def album_list(conn, uid=""):
    out = []
    profs = all_profiles(conn)
    for r in conn.execute(
        "SELECT id, uploader_uid, uploader_name, title, created_at, updated_at, "
        "(thumb IS NOT NULL) AS has_thumb FROM album_photos ORDER BY id DESC LIMIT ?",
        (ALBUM_MAX,),
    ):
        who = profs.get(r["uploader_uid"]) or {}
        out.append(
            {
                "id": int(r["id"]),
                "key": r["uploader_uid"],
                "name": who.get("name") or r["uploader_name"] or "파트너",
                "emoji": who.get("emoji") or "🔥",
                "title": r["title"] or "",
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "mine": bool(uid) and r["uploader_uid"] == uid,
                "thumb": "api/album_photo?p=%d&t=1" % int(r["id"]),
                "url": "api/album_photo?p=%d&t=0" % int(r["id"]),
            }
        )
    return out


@app.get("/api/album")
def api_album():
    conn = db()
    try:
        return jsonify(ok=True, album=album_list(conn, uid_of()))
    finally:
        conn.close()


@app.get("/api/album_photo")
def api_album_photo_get():
    try:
        pid = int(request.args.get("p") or 0)
    except ValueError:
        return Response(status=404)
    want_thumb = request.args.get("t") == "1"
    conn = db()
    try:
        row = conn.execute(
            "SELECT photo, thumb FROM album_photos WHERE id=?", (pid,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return Response(status=404)
    data = row["thumb"] if want_thumb and row["thumb"] else row["photo"]
    if not data:
        return Response(status=404)
    try:
        header, payload = data.split(",", 1)
        mime = header.split(";")[0].split(":")[1]
        raw = base64.b64decode(payload)
    except Exception:
        return Response(status=404)
    return Response(raw, mimetype=mime, headers={"Cache-Control": "max-age=600"})


@app.post("/api/album_photo")
def api_album_photo():
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    conn = db()
    try:
        prof = profile_of(conn, uid)
        if not prof:
            return fail("먼저 이름을 정해 주세요", 400)
        photo = body.get("photo")
        if not isinstance(photo, dict):
            return fail("사진을 읽지 못했어요")
        try:
            data = clean_image(photo.get("data"), 420000)
            thumb = clean_image(photo.get("thumb"), 90000) or data
            title = clean_title(body.get("title")) if "title" in body else ""
        except ValueError as exc:
            return fail(str(exc))
        if not data:
            return fail("사진을 읽지 못했어요")
        ts = now_kst().isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO album_photos(uploader_uid, uploader_name, title, photo, thumb, "
            "created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
            (uid, prof["name"], title, data, thumb, ts, ts),
        )
        conn.execute(
            "DELETE FROM album_photos WHERE id NOT IN "
            "(SELECT id FROM album_photos ORDER BY id DESC LIMIT ?)",
            (ALBUM_MAX,),
        )
        conn.commit()
        push_service.notify("album", uid)
        return jsonify(ok=True, album=album_list(conn, uid))
    finally:
        conn.close()


@app.post("/api/album_edit")
def api_album_edit():
    """사진 제목·한마디 수정 (올린 사람 또는 방장)."""
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    try:
        pid = int(body.get("id") or 0)
    except (TypeError, ValueError):
        pid = 0
    conn = db()
    try:
        row = conn.execute(
            "SELECT uploader_uid FROM album_photos WHERE id=?", (pid,)
        ).fetchone()
        if not row:
            return fail("사진을 찾지 못했어요", 404)
        if row["uploader_uid"] != uid:
            return fail("올린 사람만 고칠 수 있어요", 403)
        try:
            title = clean_title(body.get("title"))
        except ValueError as exc:
            return fail(str(exc))
        ts = now_kst().isoformat(timespec="seconds")
        conn.execute(
            "UPDATE album_photos SET title=?, updated_at=? WHERE id=?", (title, ts, pid)
        )
        conn.commit()
        return jsonify(ok=True, album=album_list(conn, uid))
    finally:
        conn.close()


@app.post("/api/album_delete")
def api_album_delete():
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    try:
        pid = int(body.get("id") or 0)
    except (TypeError, ValueError):
        pid = 0
    conn = db()
    try:
        row = conn.execute(
            "SELECT uploader_uid FROM album_photos WHERE id=?", (pid,)
        ).fetchone()
        if not row:
            return fail("이미 지운 사진이에요", 404)
        if row["uploader_uid"] != uid:
            return fail("올린 사람만 지울 수 있어요", 403)
        conn.execute("DELETE FROM album_photos WHERE id=?", (pid,))
        conn.commit()
        return jsonify(ok=True, album=album_list(conn, uid))
    finally:
        conn.close()


# ---------------------------------------------------------------- 날씨 (창밖 풍경)
# 서울 기준 실시간 날씨.  백엔드는 요청마다 새로 뜼므로 15분 캐시는 DB(settings)에 둔다.

WEATHER_TTL = 15 * 60
WEATHER_URL = (
    "https://api.open-meteo.com/v1/forecast?latitude=37.5665&longitude=126.9780"
    "&current=temperature_2m,weather_code,is_day"
    "&daily=sunrise,sunset&timezone=Asia%2FSeoul&forecast_days=1"
)


def weather_kind(code):
    """WMO 날씨 코드 → 화면에 그릴 종류."""
    if code == 0:
        return "clear"
    if code in (1, 2):
        return "partly"
    if code in (3, 45, 48):
        return "cloudy"
    if 51 <= code <= 67 or 80 <= code <= 82:
        return "rain"
    if 71 <= code <= 77 or 85 <= code <= 86:
        return "snow"
    if 95 <= code <= 99:
        return "storm"
    return "cloudy"


WEATHER_LABEL = {
    "clear": "맑음", "partly": "구름 조금", "cloudy": "구름 많음",
    "rain": "비", "snow": "눈", "storm": "뇌우",
}


def weather_phase(hour):
    """KST 시각 → 창밖 빛.  08~16 낮 · 05~08 아침 · 17~19 저녁 · 19~05 밤."""
    if 5 <= hour < 8:
        return "dawn"
    if 8 <= hour < 17:
        return "day"
    if 17 <= hour < 19:
        return "sunset"
    return "night"


def weather_live():
    """open-meteo 에서 읽는다.  실패하면 None."""
    try:
        import urllib.request
        req = urllib.request.Request(WEATHER_URL, headers={"User-Agent": "wezest-10core"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        cur = data.get("current") or {}
        daily = data.get("daily") or {}
        code = int(cur.get("weather_code") or 0)
        return {
            "temp": round(float(cur.get("temperature_2m") or 0)),
            "code": code,
            "kind": weather_kind(code),
            "sunrise": (daily.get("sunrise") or [""])[0],
            "sunset": (daily.get("sunset") or [""])[0],
        }
    except Exception:
        return None


def weather_cached():
    row = conn = None
    try:
        conn = db(fast=True)
        row = conn.execute(
            "SELECT value, updated_at FROM settings WHERE key='weather'"
        ).fetchone()
    except Exception:
        row = None
    finally:
        if conn:
            conn.close()
    if row:
        try:
            cached = json.loads(row["value"])
            age = (now_kst() - datetime.fromisoformat(row["updated_at"])).total_seconds()
            if isinstance(cached, dict) and 0 <= age < WEATHER_TTL:
                return cached, True
        except (ValueError, TypeError):
            pass
    live = weather_live()
    if live:
        try:
            conn = db(fast=True)
            ts = now_kst().isoformat(timespec="seconds")
            conn.execute(
                "INSERT INTO settings(key, value, by_uid, updated_at) VALUES('weather',?,'',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (json.dumps(live, ensure_ascii=False), ts),
            )
            conn.commit()
        except Exception:
            pass
        finally:
            if conn:
                conn.close()
        return live, False
    if row:
        try:
            cached = json.loads(row["value"])
            if isinstance(cached, dict):
                return cached, True
        except (ValueError, TypeError):
            pass
    return None, False


@app.get("/api/weather")
def api_weather():
    """큰 창문 밖 풍경 — 서울 실시간 날씨 + KST 시각."""
    now = now_kst()
    live, cached = weather_cached()
    hour = now.hour + now.minute / 60.0
    live = live or {}
    kind = live.get("kind") or "clear"
    return jsonify(
        ok=True,
        place="서울",
        hour=now.hour,
        minute=now.minute,
        phase=weather_phase(now.hour),
        kind=kind,
        label=WEATHER_LABEL.get(kind, "맑음"),
        temp=live.get("temp"),
        code=live.get("code"),
        sunrise=live.get("sunrise", ""),
        sunset=live.get("sunset", ""),
        cached=cached,
        live=bool(live),
        time=now.strftime("%H:%M"),
    )


# ---------------------------------------------------------------- 라운지 기분·동작

@app.post("/api/lounge_emote")
def api_lounge_emote():
    """기분·동작 버튼 — 5초 동안 내 캐릭터가 동작하고 머리 위에 이모지가 뜼다."""
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    emote = body.get("emote")
    if emote not in EMOTE_IDS:
        return fail("그 동작은 없어요")
    conn = db(fast=True)
    try:
        if not profile_of(conn, uid):
            return fail("먼저 이름을 정해 주세요", 400)
        ensure_lounge(conn, uid)
        now = now_kst()
        ts = now.isoformat(timespec="seconds")
        until = (now + timedelta(seconds=EMOTE_SECONDS)).isoformat(timespec="seconds")
        conn.execute(
            "UPDATE lounge SET emote=?, emote_until=?, last_seen=?, online=1 WHERE uid=?",
            (emote, until, ts, uid),
        )
        conn.commit()
        return jsonify(ok=True, emote=emote, emote_until=until, lounge=lounge_list(conn))
    finally:
        conn.close()


# ---------------------------------------------------------------- 고치기·지우기

def can_touch(conn, owner_uid, uid, role):
    """올린 사람 본인만 고치고 지울 수 있다.

    2026-12-10 사용자 요청: 방장(owner)이라도 남이 올린 글은 손대지 못한다.
    """
    return bool(uid) and owner_uid == uid


@app.post("/api/comment_edit")
def api_comment_edit():
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    cid = body.get("id")
    if isinstance(cid, bool) or not isinstance(cid, int):
        return fail("어떤 댓글인지 찾지 못했어요")
    try:
        text = clean_comment(body.get("text"))
    except ValueError as exc:
        return fail(str(exc))
    if not text:
        return fail("댓글을 한 글자 이상 적어 주세요")
    conn = db()
    try:
        row = conn.execute(
            "SELECT id, author_uid FROM comments WHERE id=?", (cid,)
        ).fetchone()
        if not row:
            return fail("이미 지운 댓글이에요", 404)
        if row["author_uid"] != uid:
            return fail("내가 쓴 댓글만 고칠 수 있어요", 403)
        conn.execute("UPDATE comments SET text=? WHERE id=?", (text, cid))
        conn.commit()
        return jsonify(ok=True, id=cid, text=text)
    finally:
        conn.close()


@app.post("/api/zone_session_edit")
def api_zone_session_edit():
    """존 약속 고치기 — 연 사람(방장은 지우기까지)."""
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    sid = body.get("id")
    if isinstance(sid, bool) or not isinstance(sid, int):
        return fail("어느 모임인지 찾지 못했어요")
    try:
        time_text = clean_text(body.get("time"), 20, "시간")
        title = clean_text(body.get("title"), 40, "한 마디")
    except ValueError as exc:
        return fail(str(exc))
    if not time_text:
        return fail("언제 모일지 적어 주세요")
    if not title:
        return fail("같이 뭘 할지 한 마디 적어 주세요")
    conn = db()
    try:
        role = who_role(conn, uid)
        row = conn.execute("SELECT * FROM zone_sessions WHERE id=?", (sid,)).fetchone()
        if not row:
            return fail("이미 지나간 모임이에요", 404)
        if not can_touch(conn, row["host_uid"], uid, role):
            return fail("연 사람이나 방장만 고칠 수 있어요", 403)
        conn.execute(
            "UPDATE zone_sessions SET time_text=?, title=? WHERE id=?", (time_text, title, sid)
        )
        conn.commit()
        row = conn.execute("SELECT * FROM zone_sessions WHERE id=?", (sid,)).fetchone()
        return jsonify(
            ok=True,
            session=session_of(row, all_profiles(conn), uid),
            zones=zone_summary(conn, uid),
        )
    finally:
        conn.close()


@app.post("/api/wish_edit")
def api_wish_edit():
    """내 소원 고치기."""
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    try:
        wid = int(body.get("id") or 0)
    except (TypeError, ValueError):
        wid = 0
    conn = db()
    try:
        if not profile_of(conn, uid):
            return fail("먼저 이름을 정해 주세요", 400)
        row = conn.execute("SELECT * FROM wishes WHERE id=?", (wid,)).fetchone()
        if not row:
            return fail("소원을 찾지 못했어요", 404)
        if not can_touch(conn, row["user_id"], uid, who_role(conn, uid)):
            return fail("내 소원만 고칠 수 있어요", 403)
        try:
            text = clean_text(body.get("content"), WISH_MAX, "소원")
        except ValueError as exc:
            return fail(str(exc))
        if not text:
            return fail("소원을 한 줄로 적어 주세요")
        conn.execute("UPDATE wishes SET content=? WHERE id=?", (text, wid))
        conn.commit()
        return jsonify(ok=True, wishes=wish_list(conn, uid), summary=wish_summary(conn, uid))
    finally:
        conn.close()


@app.post("/api/wish_delete")
def api_wish_delete():
    """내 소원 지우기 — 같이 기도도 함께 사라진다."""
    uid = uid_of()
    body = request.get_json(silent=True) or {}
    try:
        wid = int(body.get("id") or 0)
    except (TypeError, ValueError):
        wid = 0
    conn = db()
    try:
        row = conn.execute("SELECT * FROM wishes WHERE id=?", (wid,)).fetchone()
        if not row:
            return fail("이미 지운 소원이에요", 404)
        if not can_touch(conn, row["user_id"], uid, who_role(conn, uid)):
            return fail("내 소원만 지울 수 있어요", 403)
        conn.execute("DELETE FROM wish_prayers WHERE wish_id=?", (wid,))
        conn.execute("DELETE FROM wishes WHERE id=?", (wid,))
        conn.commit()
        return jsonify(ok=True, wishes=wish_list(conn, uid), summary=wish_summary(conn, uid))
    finally:
        conn.close()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
