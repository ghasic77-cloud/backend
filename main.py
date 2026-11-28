from apscheduler.schedulers.background import BackgroundScheduler
from api.volunteer_api import get_volunteer_posts
from api.welfare_local_api import get_local_welfare
from api.welfare_central_api import get_central_welfare
from api.scholarship_api import get_scholarship
from api.public_service_api import get_public_service
from api.ai_recommend import ai_recommend, is_other_region, is_scholarship, KOSAF_URL

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from psycopg2.extras import RealDictCursor
from database import get_connection
from dotenv import load_dotenv
import threading

load_dotenv()

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

collect_lock = threading.Lock()

def update_all():
    # 이미 수집 중이면 또 시작하지 않음
    if not collect_lock.acquire(blocking=False):
        print("이미 수집 중이라 건너뜀")
        return
    try:
        print("데이터 수집 시작")
        get_volunteer_posts()
        print("봉사 완료")
        get_local_welfare()
        print("지자체 완료")
        get_central_welfare()
        print("중앙 완료")
        get_scholarship()
        print("장학금 완료")
        get_public_service()
        print("공공서비스 완료")
    except Exception as e:
        print(f"데이터 수집 오류: {e}")
    finally:
        collect_lock.release()

scheduler = BackgroundScheduler()
scheduler.add_job(update_all, 'cron', hour=0, minute=0)
scheduler.start()

threading.Thread(target=update_all, daemon=True).start()


def region_keywords(region: str):
    # "서울특별시 종로구" -> ["서울", "종로"]
    return [w[:2] for w in region.split() if len(w) >= 2]


@app.get("/")
def root():
    return {"message": "지원금 캘린더 AI 서버 작동 중"}

@app.get("/db-test")
def db_test():
    try:
        conn = get_connection()
        conn.close()
        return {"message": "DB 연결 성공"}
    except Exception as e:
        return {"message": f"DB 연결 실패: {str(e)}"}

@app.get("/subsidies")
def get_subsidies(page: int = 1, region: str = "", size: int = 20):
    conn = get_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(
        "SELECT id, name, description, apply_url, source, target_region "
        "FROM subsidies WHERE name IS NOT NULL ORDER BY id")
    rows = cur.fetchall()
    cur.close()
    conn.close()

    if region:
        # 다른 지역 전용 지원금은 빼기
        rows = [r for r in rows if not is_other_region(r, region)]
        keys = [w[:2] for w in region.split() if len(w) >= 2]
        # 장학금 → 우리 지역 → 나머지 순
        rows.sort(key=lambda r: (
            is_scholarship(r),
            any(k in f"{r['target_region'] or ''} {r['name'] or ''}" for k in keys),
        ), reverse=True)

    for r in rows:
        # 장학재단 데이터는 신청 링크가 비어 있음 → 장학재단 홈페이지로
        if not r["apply_url"] and is_scholarship(r):
            r["apply_url"] = KOSAF_URL

    start = (page - 1) * size
    return {"page": page, "total": len(rows), "data": rows[start:start + size]}

@app.get("/subsidies/recommend")
def recommend_subsidies(region: str = "", age: int = 0, limit: int = 5):
    conn = get_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(
        "SELECT id, name, description, apply_url, source, target_region "
        "FROM subsidies WHERE name IS NOT NULL")
    rows = cur.fetchall()
    cur.close()
    conn.close()

    keys = region_keywords(region)
    is_youth = 19 <= age <= 34

    for r in rows:
        text = f"{r['target_region'] or ''} {r['name'] or ''}"
        r["region_match"] = any(k in text for k in keys)
        r["youth"] = is_youth and ("청년" in text or "대학" in text or "장학" in text)

    rows.sort(key=lambda r: (r["region_match"], r["youth"]), reverse=True)
    result = rows[:limit]
    for r in result:
        r.pop("youth", None)
    return {"data": result}

@app.get("/subsidies/ai-recommend")
def ai_recommend_subsidies(region: str = "", age: int = 0, income: int = 0,
                           year: int = 0, limit: int = 5,
                           refresh: bool = False, exclude: str = "",
                           enrollment: str = "", housing: str = "", military: str = ""):
    return ai_recommend(region, age, income, year, limit, refresh, exclude,
                        enrollment, housing, military)

@app.get("/volunteers")
def get_volunteers(region: str = "", page: int = 1):
    keys = region_keywords(region)
    pattern = f"%{keys[0]}%" if keys else "%"
    conn = get_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    offset = (page - 1) * 20
    # 모집 마감일(없으면 활동 종료일)이 오늘 이후이고, 모집완료가 아닌 공고만
    cur.execute(
        "SELECT id, title, organization, region, apply_url, source, "
        "       start_date, end_date, notice_end, start_hour, end_hour, status "
        "FROM volunteer_posts "
                "WHERE notice_end > (now() AT TIME ZONE 'Asia/Seoul')::date "
        "  AND COALESCE(status, '') <> '모집완료' "
        "ORDER BY (region ILIKE %s) DESC, notice_end, id "
        "LIMIT 20 OFFSET %s",
        (pattern, offset))
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return {"page": page, "data": rows}

@app.get("/fetch-data")
def fetch_data():
    threading.Thread(target=update_all, daemon=True).start()
    return {"message": "데이터 수집 시작됨"}

@app.get("/cleanup")
def cleanup():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        DELETE FROM subsidies a USING subsidies b
        WHERE a.id > b.id AND a.name = b.name AND a.source = b.source
    """)
    deleted_subsidies = cur.rowcount
    cur.execute("""
        DELETE FROM volunteer_posts a USING volunteer_posts b
        WHERE a.id > b.id AND a.title = b.title AND a.organization = b.organization
    """)
    deleted_volunteers = cur.rowcount
    conn.commit()

    for sql in [
        "ALTER TABLE subsidies ADD CONSTRAINT subsidies_unique UNIQUE (name, source)",
        "ALTER TABLE volunteer_posts ADD CONSTRAINT volunteer_unique UNIQUE (title, organization)",
    ]:
        try:
            cur.execute(sql)
            conn.commit()
        except Exception:
            conn.rollback()

    cur.close()
    conn.close()
    return {
        "message": "중복 정리 완료",
        "지원금 삭제": deleted_subsidies,
        "봉사 삭제": deleted_volunteers,
    }
