import os
import json
import requests
from psycopg2.extras import RealDictCursor, Json
from dotenv import load_dotenv
import sys
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from database import get_connection

load_dotenv()
# Render 환경변수에 GROQ_API_KEY가 있으면 Groq, 없고 GEMINI_API_KEY가 있으면 Gemini 사용
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")


def region_keywords(region: str):
    # "서울특별시 종로구" -> ["서울", "종로"]
    return [w[:2] for w in (region or "").split() if len(w) >= 2]


# ───── 지역 판별 ─────
SIDO_ALIASES = {
    "서울특별시": ["서울"], "부산광역시": ["부산"], "대구광역시": ["대구"], "인천광역시": ["인천"],
    "광주광역시": ["광주"], "대전광역시": ["대전"], "울산광역시": ["울산"], "세종특별자치시": ["세종"],
    "경기도": ["경기"], "강원특별자치도": ["강원"], "충청북도": ["충북", "충청북도"],
    "충청남도": ["충남", "충청남도"], "전북특별자치도": ["전북", "전라북도"],
    "전라남도": ["전남", "전라남도"], "경상북도": ["경북", "경상북도"],
    "경상남도": ["경남", "경상남도"], "제주특별자치도": ["제주"],
    # 2026년 통합된 곳 (기관 이름에 이렇게 나옴)
    "전남광주통합특별시": ["전남", "전라남도", "광주"],
}

SIGUNGU = """
강남구 강동구 강북구 강서구 관악구 광진구 구로구 금천구 노원구 도봉구 동대문구 동작구 마포구 서대문구
서초구 성동구 성북구 송파구 양천구 영등포구 용산구 은평구 종로구 중랑구 금정구 기장군 동래구 부산진구
사상구 사하구 수영구 연제구 영도구 해운대구 군위군 달서구 달성군 수성구 강화군 검단구 계양구 남동구
미추홀구 부평구 연수구 영종구 옹진군 제물포구 광산구 대덕구 유성구 울주군 가평군 고양시 과천시 광명시
광주시 구리시 군포시 김포시 남양주시 동두천시 부천시 성남시 수원시 시흥시 안산시 안성시 안양시 양주시
양평군 여주시 연천군 오산시 용인시 의왕시 의정부시 이천시 파주시 평택시 포천시 하남시 화성시 강릉시
고성군 동해시 삼척시 속초시 양구군 양양군 영월군 원주시 인제군 정선군 철원군 춘천시 태백시 평창군
홍천군 화천군 횡성군 괴산군 단양군 보은군 영동군 옥천군 음성군 제천시 증평군 진천군 청주시 충주시
계룡시 공주시 금산군 논산시 당진시 보령시 부여군 서산시 서천군 아산시 예산군 천안시 청양군 태안군
홍성군 고창군 군산시 김제시 남원시 무주군 부안군 순창군 완주군 익산시 임실군 장수군 전주시 정읍시
진안군 강진군 고흥군 곡성군 광양시 구례군 나주시 담양군 목포시 무안군 보성군 순천시 신안군 여수시
영광군 영암군 완도군 장성군 장흥군 진도군 함평군 해남군 화순군 경산시 경주시 고령군 구미시 김천시
문경시 봉화군 상주시 성주군 안동시 영덕군 영양군 영주시 영천시 예천군 울릉군 울진군 의성군 청도군
청송군 칠곡군 포항시 거제시 거창군 김해시 남해군 밀양시 사천시 산청군 양산시 의령군 진주시 창녕군
창원시 통영시 하동군 함안군 함양군 합천군 서귀포시 제주시
""".split()

# 이름(제목)에서는 "포천"처럼 시·군·구 글자 없이 써도 찾고,
# 설명에서는 "포천시"처럼 정확한 이름만 찾음 (설명엔 '예산', '부여', '고령' 같은 일반 단어가 많아서)
AMBIGUOUS = {"예산", "부여", "고령", "영양", "음성", "장수", "상주", "영광", "구미", "고성",
             "양산", "진도", "보은", "화성", "동해", "안성", "광명", "의성", "청도", "신안"}
SIGUNGU_BASE = sorted({n[:-1] for n in SIGUNGU if len(n) >= 3} - AMBIGUOUS, key=len, reverse=True)
SIDO_TITLE = sorted({w for v in SIDO_ALIASES.values() for w in v}, key=len, reverse=True)
SIDO_DESC = sorted(set(SIDO_ALIASES) | ({w for v in SIDO_ALIASES.values() for w in v} - {"경기"}),
                   key=len, reverse=True)


def _found(words, text):
    return {w for w in words if w in text}


def _base(name):
    return name[:-1] if len(name) >= 3 else name


def user_places(region: str):
    """'충청남도 천안시' -> ({'충남','충청남도'}, {'천안'})"""
    parts = (region or "").split()
    sido = set(SIDO_ALIASES.get(parts[0], [parts[0][:2]])) if parts else set()
    sigungu = {_base(parts[1])} if len(parts) >= 2 else set()
    return sido, sigungu


def is_other_region(row, region: str):
    """지원금 이름·설명에 나온 지역이 사용자 거주지와 다르면 True"""
    my_sido, my_sigungu = user_places(region)
    if not my_sido:
        return False
    # 온통청년·지자체 데이터는 적용 지역(target_region)이 따로 있어서 같이 봄
    title = f"{row['name'] or ''} {row.get('target_region') or ''}"
    desc = (row["description"] or "")[:150]

    sigungu_in_text = _found(SIGUNGU_BASE, title)
    sigungu_in_text |= {_base(n) for n in _found(SIGUNGU, title + " " + desc) if len(n) >= 3}
    if sigungu_in_text:
        # 시·군·구가 적혀 있으면: 내 시·군·구가 그중에 있어야 함
        if my_sigungu:
            return not (sigungu_in_text & my_sigungu)
        return True

    sido_in_text = _found(SIDO_TITLE, title) | _found(SIDO_DESC, desc)
    if sido_in_text:
        # 시·도만 적혀 있으면: 내 시·도여야 함
        return not (sido_in_text & my_sido)
    return False  # 지역 언급 없음 = 전국 대상으로 봄


# 대학생보다는 직장인·창업자·구직자에게 맞는 지원금 (뒤로 보냄)
NOT_STUDENT_WORDS = ["노동자", "근로자", "재직", "직장인", "창업", "사업자", "소상공인", "기업"]


def is_not_for_student(row):
    text = f"{row['name'] or ''} {(row['description'] or '')[:80]}"
    return any(w in text for w in NOT_STUDENT_WORDS)


# 대학생이면 거의 다 해당되는 핵심 장학금 (후보에 꼭 넣고 앞에 둠)
CORE_SCHOLARSHIP_WORDS = ["국가장학금", "근로장학", "주거안정장학", "다자녀"]
KOSAF_URL = "https://www.kosaf.go.kr"


def is_scholarship(row):
    return row.get("source") == "한국장학재단" or "장학" in (row.get("name") or "")


SUBSIDY_COLUMNS = ("id, name, description, apply_url, source, target_region, "
                   "apply_start, apply_end, apply_type, support_content, apply_method, "
                   "documents, min_age, max_age, agency, extra_condition, category")


def ensure_columns():
    """온통청년 수집 전에도 SELECT가 깨지지 않게 컬럼 미리 만들기"""
    conn = get_connection()
    cur = conn.cursor()
    for col, typ in [
        ("apply_start", "DATE"), ("apply_end", "DATE"), ("apply_type", "TEXT"),
        ("support_content", "TEXT"), ("apply_method", "TEXT"), ("documents", "TEXT"),
        ("min_age", "INT"), ("max_age", "INT"), ("agency", "TEXT"),
        ("extra_condition", "TEXT"), ("category", "TEXT"),
    ]:
        cur.execute(f"ALTER TABLE subsidies ADD COLUMN IF NOT EXISTS {col} {typ}")
    conn.commit()
    cur.close()
    conn.close()


def load_subsidies(age: int = 0):
    """지원금 전체 (마감 지난 것·나이 안 맞는 것 제외, 날짜는 글자로)"""
    conn = get_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(
        f"SELECT {SUBSIDY_COLUMNS} FROM subsidies "
        "WHERE name IS NOT NULL "
        "  AND (apply_end IS NULL OR apply_end >= (now() AT TIME ZONE 'Asia/Seoul')::date)")
    rows = cur.fetchall()
    cur.close()
    conn.close()
    result = []
    for r in rows:
        if age and ((r["min_age"] and age < r["min_age"]) or (r["max_age"] and age > r["max_age"])):
            continue
        for k in ("apply_start", "apply_end"):
            if r[k] is not None:
                r[k] = r[k].isoformat()
        result.append(r)
    return result


def rule_candidates(region: str, age: int, n: int):
    """지역이 맞는 것 > 청년 관련 순으로 n개 + 장학금 후보는 따로 꼭 챙김"""
    rows = load_subsidies(age)

    keys = region_keywords(region)
    is_youth = 19 <= age <= 34
    # 다른 지역 전용 지원금은 처음부터 후보에서 뺌
    rows = [r for r in rows if not is_other_region(r, region)]
    for r in rows:
        text = f"{r['target_region'] or ''} {r['name'] or ''}"
        r["region_match"] = any(k in text for k in keys)
        r["youth"] = is_youth and (r["source"] == "온통청년" or "청년" in text
                                   or "대학" in text or "장학" in text)
        r["student_ok"] = not is_not_for_student(r)
    rows.sort(key=lambda r: (r["region_match"], r["student_ok"], r["youth"]), reverse=True)

    # 장학금은 지역 정보가 없어서 정렬하면 뒤로 밀림 → 따로 최대 10개 확보
    scholarships = [r for r in rows if is_scholarship(r) and r["student_ok"]]
    scholarships.sort(
        key=lambda r: any(w in (r["name"] or "") for w in CORE_SCHOLARSHIP_WORDS),
        reverse=True)
    scholarships = scholarships[:10]
    others = [r for r in rows if r not in scholarships][: max(n - len(scholarships), 0)]
    result = scholarships + others

    for r in result:
        r.pop("youth", None)
        r.pop("student_ok", None)
        # 장학재단 데이터는 신청 링크가 비어 있음 → 장학재단 홈페이지로
        if not r.get("apply_url") and is_scholarship(r):
            r["apply_url"] = KOSAF_URL
    return result


def _cache_get(key):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ai_cache (
            cache_key TEXT PRIMARY KEY,
            result JSONB,
            created_on DATE
        )""")
    conn.commit()
    cur.execute(
        "SELECT result FROM ai_cache WHERE cache_key = %s "
        "AND created_on = (now() AT TIME ZONE 'Asia/Seoul')::date", (key,))
    row = cur.fetchone()
    cur.close()
    conn.close()
    return row[0] if row else None


def _cache_set(key, result):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO ai_cache (cache_key, result, created_on)
        VALUES (%s, %s, (now() AT TIME ZONE 'Asia/Seoul')::date)
        ON CONFLICT (cache_key) DO UPDATE
        SET result = EXCLUDED.result, created_on = EXCLUDED.created_on
    """, (key, Json(result)))
    conn.commit()
    cur.close()
    conn.close()


def _parse_items(text):
    """AI 답에서 JSON 부분만 꺼내기 (앞뒤에 다른 글이나 ```json 이 붙어도 처리)"""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise Exception(f"JSON 없음: {text[:200]}")
    return json.loads(text[start:end + 1]).get("items", [])


def _ask_ai(user, candidates, limit):
    def info(c):
        # 온통청년은 지원 내용(금액 등)을 앞에 붙여서 AI가 '무엇을 받는지' 쓸 수 있게
        text = " ".join(x for x in [c.get("support_content"), c.get("description")] if x)
        if c.get("apply_end"):
            text = f"(마감 {c['apply_end']}) " + text
        return text[:160]

    lines = [
        f"{c['id']} | {c['name']} | {info(c)} | 지역: {c['target_region'] or '전국'}"
        for c in candidates
    ]
    prompt = (
        "너는 한국 청년에게 정부 지원금을 추천하는 복지 상담사야.\n\n"
        "[사용자]\n"
        f"- 나이: 만 {user['age']}세\n"
        f"- 거주지: {user['region']}\n"
        f"- 소득: {user['income']}분위 (1분위가 가장 낮음)\n"
        f"- 대학교 {user['year']}학년 ({user.get('enrollment') or '재학생'})\n"
        f"- 거주 형태: {user.get('housing') or '모름'}\n"
        f"- 군 복무: {user.get('military') or '모름'}\n\n"
        "[고르는 규칙]\n"
        "1. 이름이나 설명에 특정 시·군·구가 적혀 있고, 그곳이 사용자 거주지와 다르면 절대 고르지 마.\n"
        "2. 나이, 소득, 대학생 여부가 맞을 가능성이 높은 것을 우선해.\n"
        "3. 대학생에게 당장 도움 되는 것(등록금, 장학금, 주거, 생활비, 교통비)을 앞에 둬.\n"
        "4. 노동자·근로자·직장인·창업자·사업자 대상은 대학생과 맞지 않으니 고르지 마.\n"
        "5. 지역이 안 맞거나 대상이 확실히 다른 것만 빼고, 맞을 가능성이 있는 것은 골라도 돼.\n"
        "6. 사용자는 대학생이야. 후보에 장학금(특히 국가장학금·근로장학금)이 있으면 1~2개는 꼭 포함해.\n"
        "7. 이유에 '장학금 대신'처럼 다른 지원과 비교하는 말은 쓰지 마.\n"
        "8. 독립 거주면 월세·주거 지원을, 부모님과 거주면 등록금·생활비 지원을 더 앞에 둬. 휴학생이면 재학생 전용은 빼.\n\n"
        "[이유 쓰는 법]\n"
        "- 40~60자 한국어, 1~2문장. 두 가지를 꼭 담아: ① 왜 이 사용자에게 맞는지 ② 무엇을 받는지.\n"
        "- ① 이 사용자의 조건(나이, 학년, 소득) 중 무엇이 맞는지 구체적으로 써. 지원금 이름을 그대로 반복하지 마.\n"
        "- ② 금액·횟수는 후보 설명에 숫자가 적혀 있을 때만 그대로 써. 없으면 숫자를 지어내지 말고 혜택 종류만 써.\n"
        "- 지역은 후보의 이름이나 설명에 사용자 지역이 실제로 적혀 있을 때만 이유로 써. 적혀 있지 않으면 지역 이야기를 하지 마.\n"
        "- 좋은 예 (설명에 금액 있음): \"소득 3분위 대학생이라 대상이에요. 자격증 응시료를 연 최대 10만 원까지 지원받아요\"\n"
        "- 좋은 예 (설명에 금액 없음): \"충남 거주 대학생이라 대상이에요. 월세 대출 이자 일부를 지원받을 수 있어요\"\n"
        "- 나쁜 예: \"청년 주거비 지원\"\n\n"
        f"반드시 {limit}개를 적합한 순서대로 골라.\n"
        '반드시 JSON으로만 답해: {"items": [{"id": 숫자, "reason": "이유"}]}\n\n'
        "[후보] (id | 이름 | 설명 | 지역)\n" + "\n".join(lines)
    )
    if GROQ_API_KEY:
        res = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            json={
                "model": GROQ_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "reasoning_effort": "low",
                "max_completion_tokens": 2000,
                "temperature": 0.3,
            },
            timeout=40,
        )
        if res.status_code != 200:
            raise Exception(f"Groq {res.status_code}: {res.text[:300]}")
        text = res.json()["choices"][0]["message"]["content"] or ""
        return _parse_items(text)

    res = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": GEMINI_API_KEY},
        json={
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        },
        timeout=40,
    )
    if res.status_code != 200:
        raise Exception(f"Gemini {res.status_code}: {res.text[:300]}")
    text = res.json()["candidates"][0]["content"]["parts"][0]["text"]
    return _parse_items(text)


def ai_recommend(region: str, age: int, income: int, year: int, limit: int = 5,
                 refresh: bool = False, exclude: str = "",
                 enrollment: str = "", housing: str = "", military: str = ""):
    """refresh=True: '다시 추천받기' → 캐시 무시하고 새로 고름
    exclude: 방금 보여준 지원금 id들 (보여준 순서대로 "12,34,56")
      → 1등과 장학금은 남기고(최대 2개), 나머지만 새 후보로 교체"""
    key = (f"v10|{region}|{age}|{income}|{year}|{enrollment}|{housing}|{military}|{limit}")
    # v10: 프롬프트·데이터 바뀌면 숫자 올리기

    # 1) 오늘 이미 같은 조건으로 물어봤으면 저장된 결과 사용 (AI 호출 안 함)
    cached = None
    try:
        cached = _cache_get(key)
    except Exception as e:
        print(f"AI 캐시 오류: {e}")
    if cached and not refresh:
        return cached

    all_candidates = rule_candidates(region, age, 40)
    by_id_all = {c["id"]: c for c in all_candidates}

    # 2) 다시 추천: 직전 결과 중 1등 + 장학금은 그대로 두기 (최대 2개)
    keep = []
    prev_ids = [int(x) for x in exclude.split(",") if x.strip().isdigit()] if refresh else []
    if prev_ids:
        prev_items = {d["id"]: d for d in (cached or {}).get("data", [])}
        for i, pid in enumerate(prev_ids):
            item = prev_items.get(pid) or by_id_all.get(pid)
            if item and (i == 0 or is_scholarship(item)):
                keep.append(dict(item))
            if len(keep) >= 2:
                break

    candidates = all_candidates
    if prev_ids:
        rest = [c for c in candidates if c["id"] not in set(prev_ids)]
        if len(rest) >= limit:  # 남은 게 너무 적으면 그냥 전체에서 고름
            candidates = rest
    candidates = candidates[:30]
    need = limit - len(keep)

    fallback_new = [dict(c, reason="") for c in candidates
                    if all(c["id"] != k["id"] for k in keep)][:need]
    fallback = {"ai": False, "data": keep + fallback_new}

    if not (GROQ_API_KEY or GEMINI_API_KEY):
        return fallback

    # 3) AI에게 후보 중에서 고르게 함
    try:
        user = {"region": region, "age": age, "income": income, "year": year,
                "enrollment": enrollment, "housing": housing, "military": military}
        picks = _ask_ai(user, candidates, need)
        by_id = {c["id"]: c for c in candidates}
        data = list(keep)
        for p in picks:
            c = by_id.get(int(p.get("id", -1)))
            if c and all(c["id"] != d["id"] for d in data):
                data.append(dict(c, reason=str(p.get("reason", ""))[:120]))
        if len(data) == len(keep):
            return fallback
        # AI가 덜 골랐으면 나머지는 규칙 기반 후보로 채워서 항상 limit개
        for c in candidates:
            if len(data) >= limit:
                break
            if all(c["id"] != d["id"] for d in data):
                data.append(dict(c, reason=""))
        result = {"ai": True, "data": data[:limit]}
        _cache_set(key, result)
        return result
    except Exception as e:
        # 4) AI가 실패하면 기존 추천으로 대신 보여줌
        print(f"AI 추천 오류: {e}")
        return fallback
