"""
Neon PostgreSQL API layer for Cloudflare Python Workers.
All application API queries use Hyperdrive + asyncpg; Django ORM is not used here.
"""
import json, base64, hmac, hashlib, time, math
from datetime import datetime, date, time as dt_time, timedelta, timezone
from urllib.parse import urlsplit

SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_user (
 id BIGSERIAL PRIMARY KEY, password VARCHAR(128) NOT NULL, last_login TIMESTAMPTZ,
 is_superuser BOOLEAN NOT NULL DEFAULT FALSE, username VARCHAR(150) NOT NULL UNIQUE,
 first_name VARCHAR(150) NOT NULL DEFAULT '', last_name VARCHAR(150) NOT NULL DEFAULT '',
 email VARCHAR(254) NOT NULL DEFAULT '', is_staff BOOLEAN NOT NULL DEFAULT FALSE,
 is_active BOOLEAN NOT NULL DEFAULT TRUE, date_joined TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS health_healthprofile (
 id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL UNIQUE REFERENCES auth_user(id) ON DELETE CASCADE,
 full_name VARCHAR(150) NOT NULL DEFAULT '', birth_date DATE, gender VARCHAR(20) NOT NULL DEFAULT '',
 height_cm DOUBLE PRECISION, weight_kg DOUBLE PRECISION,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS health_waterlog (
 id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES auth_user(id) ON DELETE CASCADE,
 amount_ml INTEGER NOT NULL, recorded_at TIMESTAMPTZ NOT NULL, note VARCHAR(255) NOT NULL DEFAULT '',
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS health_sleeplog (
 id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES auth_user(id) ON DELETE CASCADE,
 sleep_hours DOUBLE PRECISION NOT NULL, sleep_date DATE NOT NULL, note VARCHAR(255) NOT NULL DEFAULT '',
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS health_activitylog (
 id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES auth_user(id) ON DELETE CASCADE,
 activity_type VARCHAR(20) NOT NULL DEFAULT 'walking', duration_minutes INTEGER NOT NULL,
 activity_date DATE NOT NULL, note VARCHAR(255) NOT NULL DEFAULT '', created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS health_reminder (
 id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES auth_user(id) ON DELETE CASCADE,
 title VARCHAR(150) NOT NULL, reminder_type VARCHAR(30) NOT NULL DEFAULT 'general',
 reminder_time TIME NOT NULL, repeat_daily BOOLEAN NOT NULL DEFAULT TRUE,
 enabled BOOLEAN NOT NULL DEFAULT TRUE, last_sent_on DATE, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS health_pushdevice (
 id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES auth_user(id) ON DELETE CASCADE,
 token TEXT NOT NULL UNIQUE, user_agent VARCHAR(500) NOT NULL DEFAULT '', active BOOLEAN NOT NULL DEFAULT TRUE,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS health_dailygoal (
 id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL UNIQUE REFERENCES auth_user(id) ON DELETE CASCADE,
 water_ml INTEGER NOT NULL DEFAULT 2000, sleep_hours DOUBLE PRECISION NOT NULL DEFAULT 8,
 activity_minutes INTEGER NOT NULL DEFAULT 30, alert_time TIME NOT NULL DEFAULT '21:00',
 last_alert_on DATE, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS health_chatconversation (
 id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL UNIQUE REFERENCES auth_user(id) ON DELETE CASCADE,
 title VARCHAR(200) NOT NULL DEFAULT 'Cuộc trò chuyện sức khỏe',
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS health_chatmessage (
 id BIGSERIAL PRIMARY KEY, conversation_id BIGINT NOT NULL REFERENCES health_chatconversation(id) ON DELETE CASCADE,
 role VARCHAR(10) NOT NULL, content TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_water_user_time ON health_waterlog(user_id, recorded_at DESC);
CREATE INDEX IF NOT EXISTS idx_sleep_user_date ON health_sleeplog(user_id, sleep_date DESC);
CREATE INDEX IF NOT EXISTS idx_activity_user_date ON health_activitylog(user_id, activity_date DESC);
CREATE INDEX IF NOT EXISTS idx_reminder_user_time ON health_reminder(user_id, reminder_time);
CREATE INDEX IF NOT EXISTS idx_chat_message_conv ON health_chatmessage(conversation_id, created_at, id);
"""

_pool = None
_schema_ready = False

def _b64u(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")

def _decode_b64u(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

def _secret(env):
    value = getattr(env, "DJANGO_SECRET_KEY", None) or getattr(env, "SECRET_KEY", None)
    if not value:
        raise RuntimeError("Thiếu DJANGO_SECRET_KEY trong Worker secrets.")
    return str(value).encode()

def _jwt(payload, secret):
    header = _b64u(json.dumps({"alg":"HS256","typ":"JWT"}, separators=(",",":")).encode())
    body = _b64u(json.dumps(payload, separators=(",",":")).encode())
    signing = (header+"."+body).encode()
    sig = _b64u(hmac.new(secret, signing, hashlib.sha256).digest())
    return header+"."+body+"."+sig

def _verify_jwt(token, secret, expected_type="access"):
    try:
        head, body, sig = token.split(".")
        signing = (head+"."+body).encode()
        expected = _b64u(hmac.new(secret, signing, hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected): return None
        payload = json.loads(_decode_b64u(body))
        if int(payload.get("exp", 0)) <= int(time.time()): return None
        if payload.get("token_type") != expected_type: return None
        return payload
    except Exception:
        return None

async def _connect(env):
    import asyncpg
    hd = env.HYPERDRIVE
    return await asyncpg.connect(
        host=hd.host, port=int(hd.port), user=hd.user,
        password=hd.password, database=hd.database, ssl=False,
        timeout=15, command_timeout=20
    )

async def _ensure_schema(conn):
    global _schema_ready
    if _schema_ready: return
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(7319042026)")
        await conn.execute(SCHEMA)
    _schema_ready = True

def _json(data, status=200):
    from workers import Response
    return Response(json.dumps(data, ensure_ascii=False, default=str),
        status=status, headers={"Content-Type":"application/json; charset=utf-8",
                                "Cache-Control":"no-store"})

async def _body(request):
    try:
        value = await request.json()
        return value if isinstance(value, dict) else None
    except Exception:
        return None

def _date(value, default=None):
    if value in (None, ""): return default
    return date.fromisoformat(str(value)[:10])

def _time(value, default="21:00"):
    return dt_time.fromisoformat(str(value or default)[:5])

async def _auth_user(request, conn, env):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "): return None
    payload = _verify_jwt(auth[7:].strip(), _secret(env), "access")
    if not payload: return None
    try: uid = int(payload["user_id"])
    except Exception: return None
    return await conn.fetchrow("SELECT id, username, email, is_active, password FROM auth_user WHERE id=$1", uid)

def _token_pair(uid, env):
    now = int(time.time())
    secret = _secret(env)
    jti = _b64u(hashlib.sha256((str(uid)+str(now)+str(time.time_ns())).encode()).digest()[:16])
    base = {"user_id": int(uid), "iat": now, "jti": jti}
    refresh = _jwt({**base, "token_type":"refresh", "exp":now+7*86400}, secret)
    access = _jwt({**base, "token_type":"access", "exp":now+3600}, secret)
    return {"refresh":refresh, "access":access}


def _optional_real(value, field, minimum=None, maximum=None):
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} phải là số hợp lệ.")
    if not math.isfinite(number):
        raise ValueError(f"{field} không hợp lệ.")
    if minimum is not None and number < minimum:
        raise ValueError(f"{field} phải lớn hơn hoặc bằng {minimum}.")
    if maximum is not None and number > maximum:
        raise ValueError(f"{field} không được vượt quá {maximum}.")
    return number

def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

async def _worker_fetch(url, options):
    from js import fetch, Object
    from pyodide.ffi import to_js
    response = await fetch(url, to_js(options, dict_converter=Object.fromEntries))
    raw = await response.text()
    try:
        payload = json.loads(raw) if raw else {}
    except Exception:
        payload = {"raw": raw[:500]}
    return int(response.status), payload

async def _fcm_access_token(env):
    encoded = getattr(env, "FCM_SERVICE_ACCOUNT_B64", None)
    if not encoded:
        raise RuntimeError("Thiếu FCM_SERVICE_ACCOUNT_B64 trong Worker secrets.")
    try:
        account = json.loads(base64.b64decode(str(encoded).strip()).decode("utf-8"))
        required = ("project_id", "client_email", "private_key")
        if not all(account.get(k) for k in required):
            raise ValueError("Service Account thiếu trường bắt buộc.")
    except Exception as exc:
        raise RuntimeError("FCM Service Account không hợp lệ: " + str(exc)[:180])

    now = int(time.time())
    header = _b64url(json.dumps({"alg":"RS256","typ":"JWT"},separators=(",",":")).encode())
    claims = _b64url(json.dumps({
        "iss": account["client_email"],
        "scope": "https://www.googleapis.com/auth/firebase.messaging",
        "aud": "https://oauth2.googleapis.com/token",
        "iat": now, "exp": now + 3600
    },separators=(",",":")).encode())
    signing_input = header + "." + claims

    pem = account["private_key"].replace("-----BEGIN PRIVATE KEY-----","").replace("-----END PRIVATE KEY-----","")
    der = base64.b64decode("".join(pem.split()))
    from js import crypto, Uint8Array, Object
    from pyodide.ffi import to_js
    key = await crypto.subtle.importKey(
        "pkcs8", Uint8Array.new(list(der)),
        to_js({"name":"RSASSA-PKCS1-v1_5","hash":"SHA-256"},dict_converter=Object.fromEntries),
        False, to_js(["sign"])
    )
    signature = await crypto.subtle.sign(
        to_js({"name":"RSASSA-PKCS1-v1_5"},dict_converter=Object.fromEntries),
        key, Uint8Array.new(list(signing_input.encode("ascii")))
    )
    sigbytes = Uint8Array.new(signature)
    binary = "".join(chr(int(x)) for x in sigbytes)
    from js import btoa
    sig = str(btoa(binary)).replace("+","-").replace("/","_").rstrip("=")
    assertion = signing_input + "." + sig
    from urllib.parse import urlencode
    status, result = await _worker_fetch("https://oauth2.googleapis.com/token", {
        "method":"POST",
        "headers":{"Content-Type":"application/x-www-form-urlencoded"},
        "body":urlencode({
            "grant_type":"urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion":assertion
        })
    })
    if status != 200 or not result.get("access_token"):
        raise RuntimeError("Google OAuth FCM thất bại HTTP " + str(status) + ": " +
                           str(result.get("error_description") or result.get("error") or "unknown")[:200])
    return account, result["access_token"]

async def _send_fcm(env, token, title, body):
    account, access = await _fcm_access_token(env)
    url = "https://fcm.googleapis.com/v1/projects/" + account["project_id"] + "/messages:send"
    status, result = await _worker_fetch(url, {
        "method":"POST",
        "headers":{"Authorization":"Bearer " + access, "Content-Type":"application/json"},
        "body":json.dumps({"message":{
            "token":token,
            "notification":{"title":str(title),"body":str(body)},
            "data":{"title":str(title),"body":str(body),"url":"/"},
            "webpush":{"headers":{"Urgency":"high","TTL":"86400"}}
        }},ensure_ascii=False)
    })
    if status not in (200,201):
        err = result.get("error",{})
        code = ""
        for detail in err.get("details",[]):
            if detail.get("errorCode"): code = detail["errorCode"]
        return False, code == "UNREGISTERED", str(err.get("message") or "FCM HTTP " + str(status))[:300]
    return True, False, None

async def handle_api(request, env):
    path = urlsplit(request.url).path
    method = request.method.upper()
    conn = None
    try:
        conn = await _connect(env)
        await _ensure_schema(conn)

        # Public auth endpoints
        if path == "/api/auth/register/" and method == "POST":
            data = await _body(request)
            if data is None: return _json({"detail":"Dữ liệu JSON không hợp lệ."},400)
            username = str(data.get("username") or "").strip()
            email = str(data.get("email") or "").strip()
            password = data.get("password")
            full_name = str(data.get("full_name") or "").strip()
            errors = {}
            if not username: errors["username"]=["Trường này là bắt buộc."]
            elif len(username)>150: errors["username"]=["Tên đăng nhập không được vượt quá 150 ký tự."]
            if not isinstance(password,str) or len(password)<8: errors["password"]=["Mật khẩu phải có ít nhất 8 ký tự."]
            if len(email)>254: errors["email"]=["Email quá dài."]
            if errors: return _json(errors,400)
            from worker import _make_password_hash
            hashed = await _make_password_hash(password)
            async with conn.transaction():
                exists = await conn.fetchval("SELECT 1 FROM auth_user WHERE username=$1", username)
                if exists: return _json({"username":["Tên đăng nhập đã tồn tại."]},400)
                user = await conn.fetchrow("""INSERT INTO auth_user(password,username,email)
                    VALUES($1,$2,$3) RETURNING id,username,email""", hashed, username, email)
                await conn.execute("INSERT INTO health_healthprofile(user_id,full_name) VALUES($1,$2)",user["id"],full_name)
            return _json({"id":user["id"],"username":user["username"],"email":user["email"],"full_name":full_name},201)

        if path == "/api/auth/token/" and method == "POST":
            data = await _body(request)
            if not data: return _json({"detail":"Vui lòng nhập tên đăng nhập và mật khẩu."},400)
            user = await conn.fetchrow("SELECT id,password,is_active FROM auth_user WHERE username=$1",str(data.get("username") or "").strip())
            if not user or not user["is_active"]:
                return _json({"detail":"No active account found with the given credentials"},401)
            from worker import _check_password
            if not await _check_password(str(data.get("password") or ""),user["password"]):
                return _json({"detail":"No active account found with the given credentials"},401)
            return _json(_token_pair(user["id"],env))

        if path == "/api/auth/token/refresh/" and method == "POST":
            data = await _body(request)
            payload = _verify_jwt(str((data or {}).get("refresh") or ""),_secret(env),"refresh")
            if not payload: return _json({"detail":"Token is invalid or expired"},401)
            return _json({"access":_jwt({"user_id":int(payload["user_id"]),"iat":int(time.time()),
                "exp":int(time.time())+3600,"jti":payload.get("jti"),"token_type":"access"},_secret(env))})

        user = await _auth_user(request,conn,env)
        if not user or not user["is_active"]: return _json({"detail":"Thông tin xác thực không hợp lệ."},401)
        uid = user["id"]

        if path == "/api/profile/" and method in ("GET","PATCH"):
            if method == "PATCH":
                d=await _body(request)
                if d is None:return _json({"detail":"Dữ liệu JSON không hợp lệ."},400)
                await conn.execute("""INSERT INTO health_healthprofile(user_id) VALUES($1)
                    ON CONFLICT(user_id) DO NOTHING""",uid)
                fields={"full_name":"full_name","birth_date":"birth_date","gender":"gender","height_cm":"height_cm","weight_kg":"weight_kg"}
                allowed={k:v for k,v in d.items() if k in fields}
                if allowed:
                    sets=[]; vals=[uid]
                    for key,val in allowed.items():
                        if key == "birth_date":
                            converted = _date(val)
                        elif key == "height_cm":
                            converted = _optional_real(val, "Chiều cao", 30, 250)
                        elif key == "weight_kg":
                            converted = _optional_real(val, "Cân nặng", 1, 500)
                        else:
                            converted = str(val or "").strip()
                        vals.append(converted)
                        sets.append(f"{key}=${len(vals)}")
                    await conn.execute("UPDATE health_healthprofile SET "+",".join(sets)+",updated_at=NOW() WHERE user_id=$1",*vals)
            row=await conn.fetchrow("""INSERT INTO health_healthprofile(user_id) VALUES($1)
                ON CONFLICT(user_id) DO UPDATE SET user_id=EXCLUDED.user_id
                RETURNING id,full_name,birth_date,gender,height_cm,weight_kg,created_at,updated_at""",uid)
            return _json({**dict(row),"username":user["username"],"email":user["email"]})

        if path == "/api/daily-goal/" and method in ("GET","PATCH"):
            if method=="PATCH":
                d=await _body(request)
                if d is None:return _json({"detail":"Dữ liệu JSON không hợp lệ."},400)
                current=await conn.fetchrow("SELECT * FROM health_dailygoal WHERE user_id=$1",uid)
                vals=[int(d.get("water_ml",current["water_ml"] if current else 2000)),
                      float(d.get("sleep_hours",current["sleep_hours"] if current else 8)),
                      int(d.get("activity_minutes",current["activity_minutes"] if current else 30)),
                      _time(d.get("alert_time"),str(current["alert_time"])[:5] if current else "21:00")]
                if vals[0]<1 or vals[0]>20000 or vals[1]<=0 or vals[1]>24 or vals[2]<1 or vals[2]>1440:
                    return _json({"detail":"Giá trị mục tiêu không hợp lệ."},400)
                await conn.execute("""INSERT INTO health_dailygoal(user_id,water_ml,sleep_hours,activity_minutes,alert_time)
                    VALUES($1,$2,$3,$4,$5) ON CONFLICT(user_id) DO UPDATE SET
                    water_ml=EXCLUDED.water_ml,sleep_hours=EXCLUDED.sleep_hours,
                    activity_minutes=EXCLUDED.activity_minutes,alert_time=EXCLUDED.alert_time,updated_at=NOW()""",uid,*vals)
            row=await conn.fetchrow("""INSERT INTO health_dailygoal(user_id) VALUES($1)
                ON CONFLICT(user_id) DO UPDATE SET user_id=EXCLUDED.user_id
                RETURNING water_ml,sleep_hours,activity_minutes,alert_time,last_alert_on,updated_at""",uid)
            return _json(dict(row))

        # Generic owned CRUD for health logs and reminders
        resources={
          "water-logs":("health_waterlog",["amount_ml","recorded_at","note"],"recorded_at DESC"),
          "sleep-logs":("health_sleeplog",["sleep_hours","sleep_date","note"],"sleep_date DESC"),
          "activity-logs":("health_activitylog",["activity_type","duration_minutes","activity_date","note"],"activity_date DESC"),
          "reminders":("health_reminder",["title","reminder_type","reminder_time","repeat_daily","enabled"],"reminder_time ASC")
        }
        parts=path.strip("/").split("/")
        if len(parts)>=2 and parts[1] in resources and parts[0]=="api":
            name=parts[1]; table,fields,ordering=resources[name]
            ident=int(parts[2]) if len(parts)>2 and parts[2].isdigit() else None
            if method=="GET":
                rows=await conn.fetch(f"SELECT * FROM {table} WHERE user_id=$1 ORDER BY {ordering} LIMIT 500",uid)
                return _json([dict(r) for r in rows])
            if method=="POST":
                d=await _body(request)
                if d is None:return _json({"detail":"Dữ liệu JSON không hợp lệ."},400)
                vals=[]
                for f in fields:
                    v=d.get(f)
                    if f in ("recorded_at",) and v: v=datetime.fromisoformat(str(v).replace("Z","+00:00"))
                    elif f in ("sleep_date","activity_date") and v: v=_date(v)
                    elif f=="reminder_time" and v: v=_time(v)
                    elif f in ("repeat_daily","enabled") and v is None: v=True
                    if v is None and f in ("note",):v=""
                    vals.append(v)
                cols="user_id,"+",".join(fields)
                placeholders=",".join(f"${i}" for i in range(1,len(vals)+2))
                row=await conn.fetchrow(f"INSERT INTO {table}({cols}) VALUES({placeholders}) RETURNING *",uid,*vals)
                return _json(dict(row),201)
            if ident and method=="DELETE" and name=="reminders":
                result=await conn.execute(f"DELETE FROM {table} WHERE id=$1 AND user_id=$2",ident,uid)
                return _json({}) if result.endswith("1") else _json({"detail":"Không tìm thấy dữ liệu."},404)
            if ident and method in ("PATCH","PUT") and name=="reminders":
                d=await _body(request)
                if d is None:return _json({"detail":"Dữ liệu JSON không hợp lệ."},400)
                allowed=[f for f in fields if f in d]
                if allowed:
                    vals=[_time(d[f]) if f=="reminder_time" else d[f] for f in allowed]
                    sets=[f"{f}=${i+3}" for i,f in enumerate(allowed)]
                    await conn.execute(f"UPDATE {table} SET "+",".join(sets)+f" WHERE id=$1 AND user_id=$2",ident,uid,*vals)
                row=await conn.fetchrow(f"SELECT * FROM {table} WHERE id=$1 AND user_id=$2",ident,uid)
                return _json(dict(row)) if row else _json({"detail":"Không tìm thấy dữ liệu."},404)

        if path == "/api/dashboard/" and method=="GET":
            # The dashboard date window is local Vietnam time (UTC+7).
            from urllib.parse import parse_qs
            q=parse_qs(urlsplit(request.url).query)
            today=datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=7))).date()
            try:
                start=_date(q.get("start_date",[ (today-timedelta(days=6)).isoformat() ])[0])
                end=_date(q.get("end_date",[today.isoformat()])[0])
            except Exception:return _json({"detail":"Định dạng ngày không hợp lệ. Dùng YYYY-MM-DD."},400)
            if start>end:return _json({"detail":"Ngày bắt đầu phải nhỏ hơn hoặc bằng ngày kết thúc."},400)
            if (end-start).days>89:return _json({"detail":"Khoảng thời gian thống kê tối đa là 90 ngày."},400)
            profile=await conn.fetchrow("SELECT weight_kg,height_cm FROM health_healthprofile WHERE user_id=$1",uid)
            weight=float(profile["weight_kg"]) if profile and profile["weight_kg"] else None
            height=float(profile["height_cm"]) if profile and profile["height_cm"] else None
            bmi=round(weight/((height/100)**2),2) if weight and height else None
            label=("Thiếu cân" if bmi<18.5 else "Khoảng bình thường" if bmi<25 else "Thừa cân" if bmi<30 else "Béo phì") if bmi is not None else None
            water_target=round(weight*35) if weight else None
            w=await conn.fetch("SELECT (recorded_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date d,SUM(amount_ml) total FROM health_waterlog WHERE user_id=$1 AND (recorded_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date BETWEEN $2 AND $3 GROUP BY d",uid,start,end)
            sl=await conn.fetch("SELECT sleep_date d,AVG(sleep_hours) v FROM health_sleeplog WHERE user_id=$1 AND sleep_date BETWEEN $2 AND $3 GROUP BY d",uid,start,end)
            ac=await conn.fetch("SELECT activity_date d,SUM(duration_minutes) v FROM health_activitylog WHERE user_id=$1 AND activity_date BETWEEN $2 AND $3 GROUP BY d",uid,start,end)
            wm={r["d"]:int(r["total"]) for r in w}; sm={r["d"]:round(float(r["v"]),1) for r in sl}; am={r["d"]:int(r["v"]) for r in ac}
            daily=[]; cur=start
            while cur<=end:
                daily.append({"date":cur.isoformat(),"total_water_ml":wm.get(cur,0),"sleep_hours":sm.get(cur),"activity_minutes":am.get(cur,0)})
                cur+=timedelta(days=1)
            return _json({"bmi":bmi,"bmi_label":label,"water_target_ml":water_target,
                "period":{"start_date":start.isoformat(),"end_date":end.isoformat()},"daily_data":daily})

        if path == "/api/chat/history/" and method in ("GET","POST"):
            conv=await conn.fetchrow("""INSERT INTO health_chatconversation(user_id)
                VALUES($1)
                ON CONFLICT(user_id) DO UPDATE SET user_id=EXCLUDED.user_id
                RETURNING id""",uid)
            if method=="POST":
                d=await _body(request); messages=(d or {}).get("messages",[])
                if not isinstance(messages,list) or len(messages)>500:return _json({"detail":"Danh sách tin nhắn không hợp lệ."},400)
                count=await conn.fetchval("SELECT COUNT(*) FROM health_chatmessage WHERE conversation_id=$1",conv["id"])
                if count:return _json({"detail":"Lịch sử trò chuyện đã tồn tại."},400)
                async with conn.transaction():
                    for item in messages:
                        if not isinstance(item,dict):continue
                        role=item.get("role"); content=str(item.get("text") or item.get("content") or "").strip()
                        if role in ("user","ai") and content and len(content)<=20000:
                            await conn.execute("INSERT INTO health_chatmessage(conversation_id,role,content) VALUES($1,$2,$3)",conv["id"],role,content)
                return _json({"imported":len(messages)})
            rows=await conn.fetch("SELECT id,role,content,created_at FROM health_chatmessage WHERE conversation_id=$1 ORDER BY created_at DESC,id DESC LIMIT 100",conv["id"])
            rows=list(reversed(rows))
            return _json({"conversation_id":conv["id"],"messages":[{"id":r["id"],"role":r["role"],"text":r["content"],"created_at":r["created_at"]} for r in rows]})

        if path == "/api/chat/" and method=="POST":
            d=await _body(request); message=str((d or {}).get("message") or "").strip()
            if not message:return _json({"detail":"Vui lòng nhập nội dung tin nhắn."},400)
            if len(message)>4000:return _json({"detail":"Tin nhắn quá dài."},400)
            conv=await conn.fetchrow("""INSERT INTO health_chatconversation(user_id)
                VALUES($1) ON CONFLICT(user_id) DO UPDATE SET user_id=EXCLUDED.user_id
                RETURNING id""",uid)
            await conn.execute("INSERT INTO health_chatmessage(conversation_id,role,content) VALUES($1,'user',$2)",conv["id"],message)

            # Build a structured health context only for the authenticated account.
            profile=await conn.fetchrow("""SELECT full_name,birth_date,gender,height_cm,weight_kg
                FROM health_healthprofile WHERE user_id=$1""",uid)
            today=date.today()
            age=None
            if profile and profile["birth_date"]:
                bd=profile["birth_date"]
                age=today.year-bd.year-((today.month,today.day)<(bd.month,bd.day))
            height=float(profile["height_cm"]) if profile and profile["height_cm"] is not None else None
            weight=float(profile["weight_kg"]) if profile and profile["weight_kg"] is not None else None
            bmi=round(weight/((height/100)**2),1) if height and height>0 and weight and weight>0 else None
            bmi_label=("Thiếu cân" if bmi is not None and bmi<18.5 else
                       "Bình thường" if bmi is not None and bmi<25 else
                       "Thừa cân" if bmi is not None and bmi<30 else
                       "Béo phì" if bmi is not None else None)

            # AI chỉ sử dụng hồ sơ cá nhân của tài khoản đang đăng nhập.
            # Không truy vấn nhật ký nước/ngủ/vận động hoặc mục tiêu hằng ngày.
            context={
                "ho_so_nguoi_dang_dang_nhap":{
                    "ten":profile["full_name"] if profile else None,
                    "tuoi":age,
                    "ngay_sinh":str(profile["birth_date"]) if profile and profile["birth_date"] else None,
                    "gioi_tinh":profile["gender"] if profile else None,
                    "chieu_cao_cm":height,
                    "can_nang_kg":weight,
                    "bmi":bmi,
                    "phan_loai_bmi_tham_khao":bmi_label
                },
                "ghi_chu":"Chỉ dùng thông tin hồ sơ hiện có; trường null là chưa được cung cấp, không tự suy đoán."
            }
            history=await conn.fetch("""SELECT role,content FROM health_chatmessage
                WHERE conversation_id=$1 ORDER BY created_at DESC,id DESC LIMIT 8""",conv["id"])
            history=list(reversed(history))
            system_prompt=(
                "Bạn là trợ lý sức khỏe HealthCare AI, giao tiếp bằng tiếng Việt tự nhiên, thân thiện. "
                "QUY TẮC TRẢ LỜI BẮT BUỘC:\\n"
                "1. Ưu tiên câu trả lời ngắn gọn, trực tiếp, dễ hiểu.\\n"
                "2. Câu hỏi thông thường: khoảng 3-5 câu.\\n"
                "3. Câu hỏi cần hướng dẫn: tối đa 5 ý chính.\\n"
                "4. Không tự ý viết bài dài, không lặp lại nội dung, không đưa bảng nếu không cần thiết.\\n"
                "5. Chỉ phân tích chuyên sâu khi người dùng yêu cầu.\\n"
                "6. Nếu câu hỏi đơn giản, trả lời thẳng vào trọng tâm.\\n"
                "7. Ưu tiên thông tin quan trọng và lời khuyên có thể áp dụng ngay.\\n"
                "8. Không chẩn đoán bệnh, không kê đơn, không thay thế bác sĩ.\\n"
                "9. Khi có dấu hiệu nguy hiểm, khuyến nghị đến cơ sở y tế.\\n"
                "10. Không tự bịa dữ liệu cá nhân hoặc suy diễn thông tin chưa được cung cấp.\\n"
                "11. Chỉ sử dụng hồ sơ của tài khoản đang đăng nhập bên dưới.\\n"
                "12. Chỉ nhắc dữ liệu cá nhân khi liên quan; không đọc lại toàn bộ hồ sơ trong mọi câu trả lời.\\n"
                "13. Nếu thiếu dữ liệu quan trọng, nói rõ dữ liệu còn thiếu thay vì đoán.\\n"
                "14. Khi đánh giá thể trạng, nêu ngắn gọn chiều cao, cân nặng, BMI (nếu tính được), nhận xét và 1-3 khuyến nghị.\\n"
                "15. BMI chỉ là chỉ số tham khảo, không phải chẩn đoán y khoa.\\n"
                "16. Định dạng câu trả lời bằng văn bản thuần: KHÔNG dùng Markdown, không dùng **, ##, bảng Markdown hoặc ký hiệu định dạng. "
                "Dùng tiêu đề ngắn và gạch đầu dòng đơn giản nếu cần.\\n"
                "HỒ SƠ SỨC KHỎE CỦA TÀI KHOẢN ĐANG ĐĂNG NHẬP: "
                +json.dumps(context,ensure_ascii=False,default=str)[:2500]
            )
            messages=[{"role":"system","content":system_prompt},
                      {"role":"user","content":message}]
            # Giống cấu hình AI ở bản tham chiếu: giới hạn đầu ra 600 tokens.
            output_tokens=600
            ai_base=getattr(env,"AI_API_BASE_URL",None); ai_key=getattr(env,"AI_API_KEY",None); ai_model=getattr(env,"AI_MODEL",None)
            if not (ai_base and ai_key and ai_model):
                return _json({"detail":"AI chưa được cấu hình đầy đủ."},503)
            payload={"model":str(ai_model),"messages":messages,"temperature":0.4,
                     "max_tokens":output_tokens}
            try:
                status,result=await _worker_fetch(str(ai_base).rstrip("/")+"/chat/completions",{
                    "method":"POST",
                    "headers":{"Authorization":"Bearer "+str(ai_key),"Content-Type":"application/json"},
                    "body":json.dumps(payload,ensure_ascii=False)
                })
                if status>=400:
                    detail=result.get("error",{}).get("message") or result.get("message") or "AI API HTTP "+str(status)
                    return _json({"detail":"Dịch vụ AI trả lỗi: "+str(detail)[:300]},502)
                reply=str(result["choices"][0]["message"]["content"])
            except Exception as exc:
                print("AI request error:",repr(exc))
                return _json({"detail":"Không thể kết nối dịch vụ AI. Kiểm tra cấu hình và log Worker."},502)
            await conn.execute("INSERT INTO health_chatmessage(conversation_id,role,content) VALUES($1,'ai',$2)",conv["id"],reply)
            return _json({"reply":reply,"configured":True,"conversation_id":conv["id"]})

        if path == "/api/push/register/" and method=="POST":
            d=await _body(request); token=str((d or {}).get("token") or "").strip()
            if not token:return _json({"detail":"Thiếu token thiết bị."},400)
            await conn.execute("""INSERT INTO health_pushdevice(user_id,token,user_agent,active)
                VALUES($1,$2,$3,TRUE) ON CONFLICT(token) DO UPDATE SET user_id=EXCLUDED.user_id,
                user_agent=EXCLUDED.user_agent,active=TRUE,updated_at=NOW()""",uid,token,str(d.get("user_agent") or "")[:500])
            return _json({"registered":True})
        if path == "/api/push/unregister/" and method=="POST":
            d=await _body(request); token=str((d or {}).get("token") or "").strip()
            await conn.execute("UPDATE health_pushdevice SET active=FALSE,updated_at=NOW() WHERE user_id=$1 AND token=$2",uid,token)
            return _json({"unregistered":True})
        if path == "/api/push/test/" and method=="POST":
            devices=await conn.fetch("SELECT id,token FROM health_pushdevice WHERE user_id=$1 AND active=TRUE",uid)
            if not devices:
                return _json({"sent":0,"failed":0,"detail":"Tài khoản chưa đăng ký thiết bị nhận thông báo."},400)
            sent=0; failed=0; errors=[]
            for device in devices:
                try:
                    ok,unregistered,error=await _send_fcm(env,device["token"],
                        "Kiểm tra thông báo","Thông báo từ HealthCareAI đã hoạt động.")
                    if ok:
                        sent+=1
                    else:
                        failed+=1
                        if unregistered:
                            await conn.execute("UPDATE health_pushdevice SET active=FALSE,updated_at=NOW() WHERE id=$1",device["id"])
                        if error: errors.append(error)
                except Exception as exc:
                    failed+=1
                    errors.append(str(exc)[:200])
            return _json({"sent":sent,"failed":failed,"detail":"; ".join(errors) if errors else "Đã gửi thông báo kiểm tra."},
                         200 if sent else 502)

        return _json({"detail":"Không tìm thấy endpoint."},404)
    except ValueError as exc:
        return _json({"detail":str(exc) or "Dữ liệu không hợp lệ."},400)
    except Exception as exc:
        try:
            print("Neon API error:",repr(exc))
        except Exception: pass
        return _json({"detail":"Lỗi máy chủ khi xử lý dữ liệu PostgreSQL."},500)
    finally:
        if conn is not None:
            try: await conn.close()
            except Exception: pass
