"""웹푸시(Web Push) 알림 — VAPID 키 자동 생성, 구독 보관, 알림 발송.

왜 따로 두는 파일인가:
  _test/rebuild_web.py 가 work_10core_app 의 app.py·index.html 을 다시 풀어
  work_10core_web 을 만들 때, 이 파일은 건드리지 않는다.  app.py 에는
  install(...) 과 몇 줄짜리 호출만 남겨 두어 재생성 뒤에도 같은 자리에 다시
  붙일 수 있게 한다.

하는 일
  · VAPID 키(ECDSA P-256)를 처음 쓸 때 만들어 settings 테이블에 저장하고,
    그다음부터는 그 키를 계속 쓴다.  (Render 환경변수를 따로 넣지 않아도 된다.)
  · 브라우저 구독(endpoint·p256dh·auth)을 push_subscriptions 테이블에 보관한다.
  · 새 소식이 생기면 구독한 '다른' 기기로 백그라운드 스레드에서 알림을 보낸다.
  · 만료된 구독(404·410 Gone)은 DB 에서 지운다.
"""

import base64
import json
import os
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

try:                                        # VAPID 키를 만들려면 필요하다
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    HAVE_CRYPTO = True
except Exception:                           # 없어도 나머지 앱은 그대로 돈다
    ec = None
    serialization = None
    HAVE_CRYPTO = False

try:                                        # 실제 발송 라이브러리
    from pywebpush import WebPushException, webpush
    HAVE_WEBPUSH = True
except Exception:
    webpush = None
    WebPushException = Exception
    HAVE_WEBPUSH = False


# ------------------------------------------------------------ 붙이는 자리
# app.py 가 자기 함수들을 넘겨 준다 (순환 import 를 피하려고).
_DEPS = {"db": None, "profile_of": None, "uid_of": None, "now": None,
         # Render 처럼 밖에서 정해 주는 값이 있으면 그대로 쓴다 (없으면 서버가 스스로 만든다).
         "public_key": os.environ.get("VAPID_PUBLIC_KEY", ""),
         "private_key": os.environ.get("VAPID_PRIVATE_KEY", ""),
         "claims_sub": os.environ.get("VAPID_CLAIMS_SUB", "")}


def install(db, profile_of, uid_of, now):
    """app.py 의 db() · profile_of() · uid_of() · now_kst() 를 기억해 둔다."""
    _DEPS.update(db=db, profile_of=profile_of, uid_of=uid_of, now=now)


def _now():
    fn = _DEPS.get("now")
    return fn() if fn else datetime.now(KST)


def _iso():
    return _now().isoformat(timespec="seconds")


def configured():
    """알림을 보낼 준비가 됐는지 (라이브러리 + 키를 만들 수 있는지)."""
    return HAVE_WEBPUSH and HAVE_CRYPTO


# ------------------------------------------------------------------ 테이블
DDL = """
CREATE TABLE IF NOT EXISTS push_subscriptions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    TEXT NOT NULL,
    endpoint   TEXT NOT NULL UNIQUE,
    p256dh     TEXT NOT NULL DEFAULT '',
    auth       TEXT NOT NULL DEFAULT '',
    ua         TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    seen_at    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_push_subs_user ON push_subscriptions(user_id);
"""

_TABLES = {"ok": False}
_LOCK = threading.Lock()


def ensure_tables(conn):
    """push_subscriptions 테이블이 없으면 만든다 (프로세스마다 한 번).

    여러 워커가 동시에 처음 켜질 때 PostgreSQL 이 '이미 있음' 오류를 낼 수
    있으므로, 문장마다 따로 실행하고 마지막에 테이블이 실제로 있는지 확인한다.
    """
    if _TABLES["ok"]:
        return
    with _LOCK:
        if _TABLES["ok"]:
            return
        for stmt in DDL.split(";"):
            if not stmt.strip():
                continue
            try:
                conn.execute(stmt + ";")
                conn.commit()
            except Exception:              # 다른 워커가 먼저 만든 경우
                try:
                    conn.rollback()
                except Exception:
                    pass
        conn.execute("SELECT 1 AS ok FROM push_subscriptions WHERE 1=0").fetchone()
        _TABLES["ok"] = True


# ------------------------------------------------------------- VAPID 키
PUB_KEY = "vapid_public_key"          # 예전 방식(낱개 행) — 읽기만 한다
PRIV_KEY = "vapid_private_key"
SUB_KEY = "vapid_claims_sub"
PAIR_KEY = "vapid_keypair"            # 지금 방식: 짝을 한 줄(JSON)로 — 한 번에 원자적으로 정해진다
DEFAULT_SUB = "mailto:wezest10core@example.com"   # VAPID 표준이 요구하는 연락처


def _b64(raw):
    """바이트 → base64url (패딩 없이)."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text):
    text = (text or "").strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _new_pair():
    """ECDSA P-256 키 한 쌍 — 공개키는 브라우저가 쓰는 65바이트 점 그대로."""
    key = ec.generate_private_key(ec.SECP256R1())
    priv = _b64(key.private_numbers().private_value.to_bytes(32, "big"))
    pub = _b64(key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    return priv, pub


def _public_of(priv_b64):
    """개인키에서 공개키를 다시 계산한다 (두 키가 짝이 맞는지 확인용)."""
    try:
        num = int.from_bytes(_unb64(priv_b64), "big")
        key = ec.derive_private_key(num, ec.SECP256R1())
        return _b64(key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    except Exception:
        return ""


def _settings_read(conn):
    rows = conn.execute(
        "SELECT key, value FROM settings WHERE key IN (?,?,?)", (PUB_KEY, PRIV_KEY, SUB_KEY)
    ).fetchall()
    return {r["key"]: (r["value"] or "") for r in rows}


def _pair_get(conn):
    """저장된 키 짝(JSON 한 줄)을 읽는다.  없거나 깨졌으면 None."""
    try:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (PAIR_KEY,)).fetchone()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    if not row or not row["value"]:
        return None
    try:
        data = json.loads(row["value"])
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    priv, pub = str(data.get("private") or ""), str(data.get("public") or "")
    if not priv or not pub:
        return None
    if _public_of(priv) != pub:          # 짝이 아긋난 줄은 믿지 않는다
        return None
    return {"private": priv, "public": pub, "sub": str(data.get("sub") or DEFAULT_SUB)}


def vapid(conn):
    """VAPID 키를 돌려준다.  처음이면 만들어 DB 에 저장한다.

    짝(비밀키+공개키)을 **settings 의 한 줄(JSON)** 로 넣고, 그 줄은 한 번 정해지면
    바꾸지 않는다.  두 워커가 동시에 처음 켜져도 INSERT ... ON CONFLICT DO NOTHING
    가 한쪽만 통과시키므로, 모두 같은 짝을 쓰게 된다.
    (낱개 행으로 따로 넣으면 서로 다른 워커의 공개키와 비밀키가 섞여,
      브라우저가 받은 공개키와 실제 서명 키가 달라져 알림이 거절될 수 있다.)

    환경변수(VAPID_PUBLIC_KEY · VAPID_PRIVATE_KEY · VAPID_CLAIMS_SUB)가 있으면
    그 값을 먼저 쓴다.
    """
    env_pub = (_DEPS.get("public_key") or "").strip()
    env_priv = (_DEPS.get("private_key") or "").strip()
    env_sub = (_DEPS.get("claims_sub") or "").strip()

    if env_priv and env_pub:
        return {"public": env_pub, "private": env_priv, "sub": env_sub or DEFAULT_SUB}

    saved = _pair_get(conn)
    if saved:
        return {"public": saved["public"], "private": saved["private"],
                "sub": env_sub or saved["sub"]}

    # 예전에 낱개 행으로 저장해 둔 짝이 있으면 그대로 이어서 쓴다
    legacy = _settings_read(conn)
    old_priv, old_pub = legacy.get(PRIV_KEY, ""), legacy.get(PUB_KEY, "")
    sub = env_sub or legacy.get(SUB_KEY, "") or DEFAULT_SUB
    if old_priv and old_pub and _public_of(old_priv) == old_pub:
        priv, pub = old_priv, old_pub
    else:
        if not HAVE_CRYPTO:
            raise RuntimeError("cryptography 가 없어 VAPID 키를 만들 수 없어요")
        priv, pub = _new_pair()

    blob = json.dumps({"private": priv, "public": pub, "sub": sub})
    conn.execute(
        "INSERT INTO settings(key, value, by_uid, updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(key) DO NOTHING",
        (PAIR_KEY, blob, "push", _iso()),
    )
    conn.commit()

    saved = _pair_get(conn)             # 다른 워커가 먼저 넣었으면 그 짝을 따른다
    if saved:
        return {"public": saved["public"], "private": saved["private"],
                "sub": env_sub or saved["sub"]}

    # 저장된 줄이 깨져 있던 경우에만 내가 만든 짝으로 고친다
    try:
        conn.execute(
            "UPDATE settings SET value=?, updated_at=? WHERE key=?", (blob, _iso(), PAIR_KEY)
        )
        conn.commit()
    except Exception:
        conn.rollback()
    return {"public": pub, "private": priv, "sub": sub}


# --------------------------------------------------------------- 구독 보관
MAX_ENDPOINT = 800


def valid_subscription(endpoint, p256dh, auth):
    """브라우저가 보낸 구독 값의 모양을 확인한다."""
    if not isinstance(endpoint, str) or not endpoint.startswith("https://"):
        return "구독 주소(endpoint)를 읽지 못했어요"
    if len(endpoint) > MAX_ENDPOINT:
        return "구독 주소가 너무 길어요"
    if not isinstance(p256dh, str) or not (20 <= len(p256dh) <= 200):
        return "구독 열쇠(p256dh)를 읽지 못했어요"
    if not isinstance(auth, str) or not (5 <= len(auth) <= 100):
        return "구독 열쇠(auth)를 읽지 못했어요"
    return ""


def save_subscription(conn, uid, endpoint, p256dh, auth, ua=""):
    """같은 주소의 구독은 새 값으로 바꾼다 (다른 사람이 다시 켜도 그 사람 것으로)."""
    ts = _iso()
    conn.execute(
        "INSERT INTO push_subscriptions(user_id, endpoint, p256dh, auth, ua, created_at, seen_at) "
        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(endpoint) DO UPDATE SET "
        "user_id=excluded.user_id, p256dh=excluded.p256dh, auth=excluded.auth, "
        "ua=excluded.ua, seen_at=excluded.seen_at",
        (uid, endpoint, p256dh, auth, (ua or "")[:200], ts, ts),
    )
    conn.commit()
    return device_count(conn, uid)


def drop_subscription(conn, uid, endpoint):
    cur = conn.execute(
        "DELETE FROM push_subscriptions WHERE endpoint=? AND user_id=?", (endpoint, uid)
    )
    conn.commit()
    return cur.rowcount or 0


def device_count(conn, uid):
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM push_subscriptions WHERE user_id=?", (uid,)
    ).fetchone()
    return int(row["c"] if row else 0)


# ------------------------------------------------------------------ 발송
TEXTS = {
    "enter": ("🟢 {name}님이 WEZEST 라운지에 들어왔어요!", "지금 라운지에서 만나요"),
    "post":  ("✍️ {name}님이 오늘 10코어 인증을 올렸어요!", "피드에서 확인해 보세요"),
    "wish":  ("🎄 {name}님이 소원 트리에 소원을 달았어요!", "어떤 소원인지 보러 가요"),
    "album": ("📸 {name}님이 WEZEST 사진첩에 새 사진을 올렸어요!", "사진첩에서 만나요"),
}
ENTRY_COOLDOWN = 600          # 같은 사람 입장 알림은 10분에 한 번만
_SENT_AT = {}                 # uid → 마지막으로 알린 시각 (같은 프로세스 안에서만)
_SEEN_LOCK = threading.Lock()


def _payload(kind, name):
    title, body = TEXTS.get(kind, ("WEZEST 10코어", "{name}님의 새 소식이 있어요"))
    return json.dumps({
        "title": title.format(name=name or "파트너"),
        "body": body,
        "url": "/",
        "kind": kind,
    }, ensure_ascii=False)


def notify(kind, actor_uid, actor_name=""):
    """새 소식 알림을 '구독한 다른 기기'로 보낸다.  요청은 기다리지 않는다."""
    if not configured():
        return False
    if not actor_uid or actor_uid == "guest":
        return False
    try:
        threading.Thread(
            target=_send_worker, args=(kind, actor_uid, actor_name or ""), daemon=True
        ).start()
        return True
    except Exception:
        traceback.print_exc()
        return False


def _mark_once(uid, seconds):
    """같은 사람에게 seconds 안에 한 번만 보내기로 표시한다."""
    now_ts = time.time()
    with _SEEN_LOCK:
        if now_ts - _SENT_AT.get(uid, 0) < seconds:
            return False
        _SENT_AT[uid] = now_ts
        return True


def notify_join(uid, name=""):
    """앱에 새로 접속한 순간(로그인) — 같은 사람은 10분에 한 번만 알린다."""
    if not configured() or not uid or uid == "guest":
        return False
    if not _mark_once(uid, ENTRY_COOLDOWN):
        return False
    return notify("enter", uid, name)


def notify_entry(conn, uid, prev_seen, prev_online, name=""):
    """라운지에 '새로 들어온' 순간인지 보고, 맞으면 알림을 예약한다.

    prev_seen·prev_online 은 하트비트를 남기기 직전의 값이고, name 이 비어 있으면
    보내는 스레드가 프로필에서 이름을 찾는다.
    """
    if not configured() or not uid or uid == "guest":
        return False

    # 새로 들어온 것으로 보는 때: 자리에서 나가 있었거나(online=0),
    # 신호가 끊긴 채 10분이 넘었거나, 아직 한 번도 신호가 없었을 때
    gap = ENTRY_COOLDOWN + 1
    if prev_seen:
        try:
            gap = (_now() - datetime.fromisoformat(prev_seen)).total_seconds()
        except (ValueError, TypeError):
            gap = ENTRY_COOLDOWN + 1
    if prev_online and gap <= ENTRY_COOLDOWN:
        return False
    if not _mark_once(uid, ENTRY_COOLDOWN):
        return False
    return notify("enter", uid, name)


def _subs(conn, exclude_uid=""):
    ensure_tables(conn)
    sql = "SELECT id, user_id, endpoint, p256dh, auth FROM push_subscriptions"
    params = ()
    if exclude_uid:
        sql += " WHERE user_id<>?"
        params = (exclude_uid,)
    return conn.execute(sql, params).fetchall()


def _send_one(sub, vapid_keys, payload, timeout=10):
    """한 구독으로 알림 한 번.  만료(404·410)면 True 를 돌려준다."""
    info = {
        "endpoint": sub["endpoint"],
        "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
    }
    try:
        webpush(
            subscription_info=info,
            data=payload,
            vapid_private_key=vapid_keys["private"],
            vapid_claims={"sub": vapid_keys["sub"]},
            timeout=timeout,
        )
        return False
    except WebPushException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", 0) or 0
        if status in (404, 410):
            return True
        print("[push] 발송 실패 %s %s" % (status, exc), flush=True)
        return False
    except Exception as exc:                        # 네트워크 등 — 구독은 살려 둔다
        print("[push] 발송 오류 %s" % exc, flush=True)
        return False


def _send_worker(kind, actor_uid, actor_name):
    conn = None
    try:
        db = _DEPS.get("db")
        if db is None:
            return
        conn = db()
        name = actor_name
        if not name:
            try:
                prof = _DEPS["profile_of"](conn, actor_uid) if _DEPS.get("profile_of") else None
                name = (prof or {}).get("name", "")
            except Exception:
                name = ""
        keys = vapid(conn)
        subs = _subs(conn, exclude_uid=actor_uid)
    except Exception:
        traceback.print_exc()
        return
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    if not subs:
        return
    payload = _payload(kind, name)
    dead = []
    for sub in subs:
        if _send_one(sub, keys, payload):
            dead.append(sub["endpoint"])
    if dead:
        _drop_dead(dead)


def notify_custom(title, body, kind="notice", exclude_uid="", only_uid=""):
    """제목·본문을 직접 정해 보내는 알림 (정기 알림·월말 이벤트용).

    exclude_uid 를 주면 그 사람만 빼고, only_uid 를 주면 그 사람에게만 보낸다.
    요청 흐름을 막지 않도록 백그라운드 스레드에서 보낸다.
    """
    if not configured():
        return False
    try:
        threading.Thread(
            target=_send_custom_worker,
            args=(str(title)[:120], str(body)[:200], str(kind)[:40],
                  exclude_uid or "", only_uid or ""),
            daemon=True,
        ).start()
        return True
    except Exception:
        traceback.print_exc()
        return False


def _send_custom_worker(title, body, kind, exclude_uid, only_uid):
    conn = None
    try:
        db = _DEPS.get("db")
        if db is None:
            return
        conn = db()
        ensure_tables(conn)
        keys = vapid(conn)
        if only_uid:
            subs = conn.execute(
                "SELECT id, user_id, endpoint, p256dh, auth FROM push_subscriptions "
                "WHERE user_id=?", (only_uid,)).fetchall()
        else:
            subs = _subs(conn, exclude_uid=exclude_uid)
    except Exception:
        traceback.print_exc()
        return
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    if not subs:
        return
    payload = json.dumps(
        {"title": title, "body": body, "url": "/", "kind": kind},
        ensure_ascii=False)
    dead = []
    for sub in subs:
        if _send_one(sub, keys, payload):
            dead.append(sub["endpoint"])
    if dead:
        _drop_dead(dead)


def _drop_dead(endpoints):
    """만료된 구독 정리 — 새 연결로 지운다 (방금 쓴 연결은 닫혔다)."""
    try:
        conn = _DEPS["db"]()
    except Exception:
        return
    try:
        for endpoint in endpoints:
            conn.execute("DELETE FROM push_subscriptions WHERE endpoint=?", (endpoint,))
        conn.commit()
    except Exception:
        traceback.print_exc()
    finally:
        try:
            conn.close()
        except Exception:
            pass


def send_test(uid):
    """내 기기로만 시험 발송.  (sent, failed) 를 돌려준다."""
    if not configured():
        return 0, 0
    conn = _DEPS["db"]()
    try:
        ensure_tables(conn)
        keys = vapid(conn)
        subs = conn.execute(
            "SELECT id, user_id, endpoint, p256dh, auth FROM push_subscriptions WHERE user_id=?",
            (uid,),
        ).fetchall()
    finally:
        conn.close()
    payload = json.dumps({
        "title": "🔔 알림이 잘 오고 있어요!",
        "body": "WEZEST 10코어 알림이 이 기기에 도착했어요.",
        "url": "/",
        "kind": "test",
    }, ensure_ascii=False)
    sent = failed = 0
    dead = []
    for sub in subs:
        if _send_one(sub, keys, payload, timeout=8):
            dead.append(sub["endpoint"])
            failed += 1
        else:
            sent += 1
    if dead:
        _drop_dead(dead)
    return sent, failed


# ------------------------------------------------------------------ 라우트
def register(app):
    """app.py 가 부르는 한 줄 — /api/push/* 라우트를 붙인다."""
    from flask import Blueprint, jsonify, request

    bp = Blueprint("push", __name__)

    def _uid():
        fn = _DEPS.get("uid_of")
        return (fn() if fn else "") or ""

    def _fail(message, code=400):
        return jsonify(ok=False, error=message), code

    @bp.get("/api/push/vapid_key")
    def api_push_vapid_key():
        """브라우저가 pushManager.subscribe 에 넣을 공개키."""
        if not configured():
            return jsonify(ok=False, error="알림 기능이 아직 준비되지 않았어요"), 503
        conn = _DEPS["db"]()
        try:
            ensure_tables(conn)
            keys = vapid(conn)
        except Exception:
            traceback.print_exc()
            return jsonify(ok=False, error="알림 열쇠를 만들지 못했어요"), 500
        finally:
            conn.close()
        return jsonify(ok=True, public_key=keys["public"])

    @bp.get("/api/push/status")
    def api_push_status():
        uid = _uid()
        conn = _DEPS["db"]()
        try:
            ensure_tables(conn)
            count = device_count(conn, uid)
        finally:
            conn.close()
        return jsonify(ok=True, enabled=configured(), devices=count)

    @bp.post("/api/push/subscribe")
    def api_push_subscribe():
        body = request.get_json(silent=True) or {}
        keys = body.get("keys") if isinstance(body.get("keys"), dict) else {}
        endpoint = body.get("endpoint") or ""
        p256dh = keys.get("p256dh") or ""
        auth = keys.get("auth") or ""
        problem = valid_subscription(endpoint, p256dh, auth)
        if problem:
            return _fail(problem)
        uid = _uid()
        conn = _DEPS["db"]()
        try:
            count = save_subscription(
                conn, uid, endpoint, p256dh, auth, str(body.get("ua") or "")
            )
        finally:
            conn.close()
        return jsonify(ok=True, devices=count)

    @bp.post("/api/push/unsubscribe")
    def api_push_unsubscribe():
        body = request.get_json(silent=True) or {}
        endpoint = body.get("endpoint") or ""
        if not isinstance(endpoint, str) or not endpoint:
            return _fail("구독 주소를 읽지 못했어요")
        uid = _uid()
        conn = _DEPS["db"]()
        try:
            removed = drop_subscription(conn, uid, endpoint)
            count = device_count(conn, uid)
        finally:
            conn.close()
        return jsonify(ok=True, removed=removed, devices=count)

    @bp.post("/api/push/test")
    def api_push_test():
        """내 기기로만 시험 알림 (잘 오는지 확인용)."""
        uid = _uid()
        if not configured():
            return jsonify(ok=False, error="알림 기능이 아직 준비되지 않았어요"), 503
        sent, failed = send_test(uid)
        if not sent and not failed:
            return jsonify(ok=False, error="이 계정에 켜 둔 알림이 없어요"), 400
        return jsonify(ok=True, sent=sent, failed=failed)

    app.register_blueprint(bp)
    return app
