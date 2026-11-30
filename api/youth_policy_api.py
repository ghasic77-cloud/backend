import os
import re
import requests
from datetime import date, datetime, timedelta, timezone
from dotenv import load_dotenv
import sys
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from database import get_connection

load_dotenv()
# Render 환경변수 YOUTH_API_KEY (온통청년 마이페이지 > OPEN API에서 발급)
YOUTH_API_KEY = os.getenv("YOUTH_API_KEY")
URL = "https://www.youthcenter.go.kr/go/ythip/getPlcy"
DETAIL_URL = "https://www.youthcenter.go.kr/youthPolicy/ythPlcyTotalSearch/ythPlcyDetail/"
MAX_PAGES = 60  # 100개씩 → 최대 6,000개

# 법정 시군구코드 앞 2자리 → 시·도
SIDO_CODE = {
    "11": "서울특별시", "26": "부산광역시", "27": "대구광역시", "28": "인천광역시",
    "29": "광주광역시", "30": "대전광역시", "31": "울산광역시", "36": "세종특별자치시",
    "41": "경기도", "42": "강원특별자치도", "51": "강원특별자치도", "43": "충청북도",
    "44": "충청남도", "45": "전북특별자치도", "52": "전북특별자치도", "46": "전라남도",
    "47": "경상북도", "48": "경상남도", "50": "제주특별자치도",
}

# 온통청년 대분류 → 앱 탭
CATEGORY_MAP = [
    ("일자리", "취업"), ("주거", "주거"), ("교육", "교육"),
    ("금융", "재정"), ("복지", "재정"), ("문화", "생활"), ("참여", "생활"),
]


def today_kst():
    return datetime.now(timezone(timedelta(hours=9))).date()


def clean(v):
    """빈 칸이 공백 여러 개로 오는 경우가 있어서 정리"""
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def first(item, *keys):
    for k in keys:
        v = clean(item.get(k))
        if v:
            return v
    return None


def parse_period(text, today):
    """'20260101 ~ 20261231' (회차가 여러 개면 줄바꿈으로 구분) → 오늘 이후 가장 가까운 회차"""
    if not text:
        return None, None
    best = None
    for start_s, end_s in re.findall(r"(\d{8})\s*~\s*(\d{8})", text):
        try:
            s = datetime.strptime(start_s, "%Y%m%d").date()
            e = datetime.strptime(end_s, "%Y%m%d").date()
        except ValueError:
            continue
        if e < today:
            continue
        if best is None or e < best[1]:
            best = (s, e)
    return best if best else (None, None)


def region_of(zip_codes):
    """정책이 적용되는 시군구 코드들 → 전국이면 None, 한 시·도면 그 이름"""
    codes = [c.strip() for c in (zip_codes or "").split(",") if c.strip()]
    if not codes or len(codes) >= 200:
        return None
    sidos = {SIDO_CODE.get(c[:2]) for c in codes} - {None}
    return sidos.pop() if len(sidos) == 1 else None


def clean_region(agency, region):
    """'경상북도 청송군 기획감사실' → '경상북도 청송군', '서울특별시 주택실' → '서울특별시'
    (기관 이름에서 시·도 + 시·군·구까지만 남김)"""
    words = (agency or "").split()
    if not words or not re.search(r"(시|도)$", words[0]):
        return region
    out = [words[0]]
    if len(words) > 1 and re.search(r"(시|군|구)$", words[1]):
        out.append(words[1])
    return " ".join(out)


def category_of(lclsf):
    text = lclsf or ""
    for word, cat in CATEGORY_MAP:
        if word in text:
            return cat
    return None


def prepare_table(cur):
    for col, typ in [
        ("apply_start", "DATE"), ("apply_end", "DATE"), ("apply_type", "TEXT"),
        ("support_content", "TEXT"), ("apply_method", "TEXT"), ("documents", "TEXT"),
        ("min_age", "INT"), ("max_age", "INT"), ("agency", "TEXT"),
        ("extra_condition", "TEXT"), ("category", "TEXT"),
    ]:
        cur.execute(f"ALTER TABLE subsidies ADD COLUMN IF NOT EXISTS {col} {typ}")
    cur.connection.commit()
    try:
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS subsidies_name_source_idx "
                    "ON subsidies (name, source)")
    except Exception as e:
        print(f"온통청년 인덱스 만들기 실패(무시): {e}")
        cur.connection.rollback()


def get_youth_policies():
    if not YOUTH_API_KEY:
        print("YOUTH_API_KEY 없음 → 온통청년 수집 건너뜀")
        return

    today = today_kst()
    conn = get_connection()
    cur = conn.cursor()
    prepare_table(cur)
    conn.commit()

    saved, seen, seen_set, seen_keys = 0, [], set(), set()
    for page in range(1, MAX_PAGES + 1):
        try:
            res = requests.get(URL, params={
                "apiKeyNm": YOUTH_API_KEY, "pageNum": page, "pageSize": 100,
                "pageType": 1, "rtnType": "json",
            }, timeout=30)
            body = res.json()
        except Exception as e:
            print(f"온통청년 {page}페이지 오류: {e}")
            break

        items = (body.get("result") or {}).get("youthPolicyList") or []
        if not items:
            break

        for it in items:
            name = first(it, "plcyNm")
            if not name:
                continue
            agency = first(it, "sprvsnInstCdNm", "operInstCdNm", "rgtrInstCdNm")
            zips = [c for c in (it.get("zipCd") or "").split(",") if c.strip()]
            nationwide = not zips or len(zips) >= 200
            region = region_of(it.get("zipCd"))
            # 지역 정책이면 기관 이름에서 '시·도 시·군·구'만 뽑아서 씀
            # (시·도가 새로 바뀐 곳(예: 전남광주통합특별시)도 기관 이름으로 잡힘)
            if not nationwide:
                region = clean_region(agency, region)
            # 같은 이름 + 같은 기관 = 완전히 같은 정책 → 건너뜀
            key = (name, agency)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            # 지역마다 이름이 같은 정책(예: '청년 월세 지원')이 많음 → 지역/기관을 붙여 구분
            if name in seen_set:
                name = f"{name} ({region or agency or clean(it.get('plcyNo'))})"
            if name in seen_set:
                continue
            apply_type = {"0057001": "특정기간", "0057002": "상시", "0057003": "마감"} \
                .get(clean(it.get("aplyPrdSeCd")) or "", None)
            if apply_type == "마감":
                continue
            start, end = parse_period(first(it, "aplyYmd"), today)
            if apply_type == "특정기간" and end is None:
                continue  # 기간이 다 지남

            no_age_limit = clean(it.get("sprtTrgtAgeLmtYn")) == "Y"
            def age(k):
                v = clean(it.get(k))
                return int(v) if (v and v.isdigit() and int(v) > 0 and not no_age_limit) else None

            plcy_no = clean(it.get("plcyNo"))
            apply_url = first(it, "aplyUrlAddr", "refUrlAddr1", "refUrlAddr2") \
                or (DETAIL_URL + plcy_no if plcy_no else None)
            if apply_url and not apply_url.startswith("http"):
                apply_url = "https://" + apply_url  # 'www.xxx.kr' → 'https://www.xxx.kr'
            support = first(it, "plcySprtCn")
            description = first(it, "plcyExplnCn") or support

            cur.execute("""
                INSERT INTO subsidies (name, description, apply_url, target_region, source,
                    apply_start, apply_end, apply_type, support_content, apply_method, documents,
                    min_age, max_age, agency, extra_condition, category)
                VALUES (%s,%s,%s,%s,'온통청년',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (name, source) DO UPDATE SET
                    description = EXCLUDED.description, apply_url = EXCLUDED.apply_url,
                    target_region = EXCLUDED.target_region, apply_start = EXCLUDED.apply_start,
                    apply_end = EXCLUDED.apply_end, apply_type = EXCLUDED.apply_type,
                    support_content = EXCLUDED.support_content, apply_method = EXCLUDED.apply_method,
                    documents = EXCLUDED.documents, min_age = EXCLUDED.min_age,
                    max_age = EXCLUDED.max_age, agency = EXCLUDED.agency,
                    extra_condition = EXCLUDED.extra_condition, category = EXCLUDED.category
            """, (
                name, description, apply_url, region,
                start, end, apply_type, support,
                first(it, "plcyAplyMthdCn"), first(it, "sbmsnDcmntCn"),
                age("sprtTrgtMinAge"), age("sprtTrgtMaxAge"),
                agency,
                first(it, "earnEtcCn", "addAplyQlfcCndCn"),
                category_of(first(it, "lclsfNm")),
            ))
            saved += 1
            seen.append(name)
            seen_set.add(name)
        conn.commit()

    # 이번에 안 들어온 것(마감·삭제된 정책)은 지움
    if saved > 0:
        cur.execute("DELETE FROM subsidies WHERE source = '온통청년' AND NOT (name = ANY(%s))",
                    (seen,))
        cur.execute("DELETE FROM subsidies WHERE source = '온통청년' AND apply_end < %s",
                    (today,))
        conn.commit()

    cur.close()
    conn.close()
    print(f"온통청년 정책 {saved}개 저장")
