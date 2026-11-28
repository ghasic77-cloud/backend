import requests
import os
import xml.etree.ElementTree as ET
from datetime import datetime
from dotenv import load_dotenv
import sys
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from database import get_connection

load_dotenv()
API_KEY = os.getenv("PUBLIC_API_KEY")

STATUS = {"1": "모집대기", "2": "모집중", "3": "모집완료"}


def to_date(text):
    """'20261130' -> date, 없거나 이상하면 None"""
    try:
        return datetime.strptime((text or "").strip()[:8], "%Y%m%d").date()
    except ValueError:
        return None


def to_hour(text):
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def prepare_table(cur):
    # 날짜·시간·모집상태 칸이 없으면 추가
    for sql in [
        "ALTER TABLE volunteer_posts ADD COLUMN IF NOT EXISTS start_date DATE",
        "ALTER TABLE volunteer_posts ADD COLUMN IF NOT EXISTS end_date DATE",
        "ALTER TABLE volunteer_posts ADD COLUMN IF NOT EXISTS notice_end DATE",
        "ALTER TABLE volunteer_posts ADD COLUMN IF NOT EXISTS start_hour INT",
        "ALTER TABLE volunteer_posts ADD COLUMN IF NOT EXISTS end_hour INT",
        "ALTER TABLE volunteer_posts ADD COLUMN IF NOT EXISTS status TEXT",
        "CREATE UNIQUE INDEX IF NOT EXISTS volunteer_title_org_idx ON volunteer_posts (title, organization)",
    ]:
        cur.execute(sql)


def get_volunteer_posts():
    url = "https://apis.data.go.kr/1741000/volunteerPartcptnService/getVltrSearchWordList"
    conn = get_connection()
    cur = conn.cursor()
    prepare_table(cur)
    conn.commit()

    saved = 0
    for page in range(1, 6):
        try:
            params = {"serviceKey": API_KEY, "numOfRows": "100", "pageNo": str(page), "schSign": "1"}
            response = requests.get(url, params=params, timeout=15)
            root = ET.fromstring(response.text)
            items = root.findall('.//item')
            if not items:
                break
            for item in items:
                cur.execute("""
                    INSERT INTO volunteer_posts
                        (title, organization, region, apply_url, source,
                         start_date, end_date, notice_end, start_hour, end_hour, status)
                    VALUES (%s, %s, %s, %s, '1365', %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (title, organization) DO UPDATE SET
                        region = EXCLUDED.region,
                        apply_url = EXCLUDED.apply_url,
                        start_date = EXCLUDED.start_date,
                        end_date = EXCLUDED.end_date,
                        notice_end = EXCLUDED.notice_end,
                        start_hour = EXCLUDED.start_hour,
                        end_hour = EXCLUDED.end_hour,
                        status = EXCLUDED.status
                """, (
                    item.findtext('progrmSj'),
                    item.findtext('nanmmbyNm'),
                    item.findtext('actPlace'),
                    item.findtext('url'),
                    to_date(item.findtext('progrmBgnde')),
                    to_date(item.findtext('progrmEndde')),
                    to_date(item.findtext('noticeEndde')),
                    to_hour(item.findtext('actBeginTm')),
                    to_hour(item.findtext('actEndTm')),
                    STATUS.get((item.findtext('progrmSttusSe') or "").strip(), ""),
                ))
                saved += 1
            conn.commit()
        except Exception as e:
            conn.rollback()
            print(f"봉사 오류: {e}")
            break

    # 새로 받아온 게 있을 때만, 기간 지난 공고와 날짜 없는 옛날 공고 삭제
    if saved > 0:
        cur.execute("""
            DELETE FROM volunteer_posts
            WHERE COALESCE(notice_end, end_date) IS NULL
               OR COALESCE(notice_end, end_date) < (now() AT TIME ZONE 'Asia/Seoul')::date
        """)
        print(f"봉사 공고 {saved}개 저장, 지난 공고 {cur.rowcount}개 삭제")
        conn.commit()

    cur.close()
    conn.close()
