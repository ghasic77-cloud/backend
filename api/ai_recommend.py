import os
import re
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


# "관악구 청년 월세", "고흥군에 주민등록", "양산시 거주" 처럼 특정 지역 전용인지 찾기
PLACE_AT_START = re.compile(r"^\s*(?:\d{4}년\s*)?([가-힣]{1,4}(?:시|군|구))\s")
PLACE_IN_TEXT = re.compile(r"([가-힣]{1,4}(?:시|군|구))\s*(?:에\s*)?(?:주민등록|거주|관내)")


def is_other_region(row, keys):
    """지원금이 특정 시·군·구 전용인데, 그곳이 사용자 거주지가 아니면 True"""
    places = []
    m = PLACE_AT_START.match(row["name"] or "")
    if m:
        places.append(m.group(1))
    places += PLACE_IN_TEXT.findall(row["description"] or "")
    if not places or not keys:
        return False
    return not any(k in p for p in places for k in keys)


def rule_candidates(region: str, age: int, n: int):
    """기존 방식: 지역이 맞는 것 > 청년 관련 순으로 n개"""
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
    # 다른 지역 전용 지원금은 처음부터 후보에서 뺌
    rows = [r for r in rows if not is_other_region(r, keys)]
    for r in rows:
        text = f"{r['target_region'] or ''} {r['name'] or ''}"
        r["region_match"] = any(k in text for k in keys)
        r["youth"] = is_youth and ("청년" in text or "대학" in text or "장학" in text)
    rows.sort(key=lambda r: (r["region_match"], r["youth"]), reverse=True)
    result = rows[:n]
    for r in result:
        r.pop("youth", None)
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
    lines = [
        f"{c['id']} | {c['name']} | {(c['description'] or '')[:120]} | 지역: {c['target_region'] or '전국'}"
        for c in candidates
    ]
    prompt = (
        "너는 한국 청년에게 정부 지원금을 추천하는 복지 상담사야.\n\n"
        "[사용자]\n"
        f"- 나이: 만 {user['age']}세\n"
        f"- 거주지: {user['region']}\n"
        f"- 소득: {user['income']}분위 (1분위가 가장 낮음)\n"
        f"- 대학교 {user['year']}학년 재학 중\n\n"
        "[고르는 규칙]\n"
        "1. 이름이나 설명에 특정 시·군·구가 적혀 있고, 그곳이 사용자 거주지와 다르면 절대 고르지 마.\n"
        "2. 나이, 소득, 대학생 여부가 맞을 가능성이 높은 것을 우선해.\n"
        "3. 대학생에게 당장 도움 되는 것(등록금, 주거, 생활비, 취업 준비)을 앞에 둬.\n"
        "4. 확신이 없으면 고르지 마. 개수를 억지로 채우지 마.\n\n"
        "[이유 쓰는 법]\n"
        "- 25~40자 한국어 한 문장.\n"
        "- 지원금 이름을 그대로 반복하지 말고, 이 사용자의 조건(나이, 지역, 학년, 소득) 중 무엇이 맞는지 구체적으로 써.\n"
        "- 좋은 예: \"충남 거주 대학생이라 월세 이자 부담을 줄일 수 있어요\"\n"
        "- 나쁜 예: \"청년 주거비 지원\"\n\n"
        f"최대 {limit}개를 적합한 순서대로 골라.\n"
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


def ai_recommend(region: str, age: int, income: int, year: int, limit: int = 5):
    key = f"v4|{region}|{age}|{income}|{year}|{limit}"  # v4: 프롬프트 바뀌면 숫자 올리기

    # 1) 오늘 이미 같은 조건으로 물어봤으면 저장된 결과 사용 (AI 호출 안 함)
    try:
        cached = _cache_get(key)
        if cached:
            return cached
    except Exception as e:
        print(f"AI 캐시 오류: {e}")

    candidates = rule_candidates(region, age, 30)
    fallback = {"ai": False, "data": [dict(c, reason="") for c in candidates[:limit]]}

    if not (GROQ_API_KEY or GEMINI_API_KEY):
        return fallback

    # 2) AI에게 후보 30개 중에서 고르게 함
    try:
        user = {"region": region, "age": age, "income": income, "year": year}
        picks = _ask_ai(user, candidates, limit)
        by_id = {c["id"]: c for c in candidates}
        data = []
        for p in picks:
            c = by_id.get(int(p.get("id", -1)))
            if c and c not in data:
                data.append(dict(c, reason=str(p.get("reason", ""))[:80]))
        if not data:
            return fallback
        result = {"ai": True, "data": data[:limit]}
        _cache_set(key, result)
        return result
    except Exception as e:
        # 3) AI가 실패하면 기존 추천으로 대신 보여줌
        print(f"AI 추천 오류: {e}")
        return fallback
