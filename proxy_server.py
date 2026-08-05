"""
Google Trends 中转代理服务 — 部署在 Railway.app（美国节点）
接收本地客户端的请求，在美国服务器端访问 Google Trends，返回数据

启动: uvicorn proxy_server:app --host 0.0.0.0 --port 8080
"""

import json
import io
import time
from typing import Optional
from fastapi import FastAPI, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
import requests
import pandas as pd

app = FastAPI(title="Google Trends Proxy", version="1.0")

# 允许跨域
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# ================================================================
# Google Trends 内部配置
# ================================================================
BASE_URL = "https://trends.google.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

_session: Optional[requests.Session] = None


def get_session() -> requests.Session:
    """获取或创建带 cookie 的 session"""
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers.update(HEADERS)
        try:
            _session.get(f"{BASE_URL}/trends/", timeout=10)
        except Exception:
            pass
    return _session


def google_explore(keywords: list, timeframe: str, geo: str) -> tuple:
    """
    获取 Google Trends 的 explore token
    返回 (token, request_obj) 或 (None, None)
    """
    comparison_items = [{"keyword": kw, "geo": geo, "time": timeframe} for kw in keywords]
    req_payload = json.dumps({"comparisonItem": comparison_items, "category": 0, "property": ""})

    session = get_session()
    r = session.get(
        f"{BASE_URL}/trends/api/explore",
        params={"hl": "en-US", "tz": "360", "req": req_payload},
        timeout=25,
    )

    if r.status_code != 200:
        return None, None

    text = r.text
    if text.startswith(")]}'"):
        text = text[5:] if len(text) > 4 and text[4] == "\n" else text[4:]

    data = json.loads(text)
    widgets = data.get("widgets", [])
    if not widgets:
        return None, None

    # 找 TIMESERIES widget
    for w in widgets:
        if w.get("id") == "TIMESERIES":
            return w.get("token"), w.get("request", {})

    # 备用：取第一个
    return widgets[0].get("token"), widgets[0].get("request", {})


# ================================================================
# API 端点
# ================================================================

@app.get("/health")
def health():
    """健康检查"""
    return {"status": "ok", "service": "Google Trends Proxy"}


@app.get("/trends/interest_over_time")
def interest_over_time(
    keywords: str = Query(..., description="逗号分隔的关键词，最多5个"),
    timeframe: str = Query("today 5-y"),
    geo: str = Query("US"),
):
    """
    获取趋势时间序列（CSV 格式，直接返回原始字符串）
    """
    kw_list = [k.strip() for k in keywords.split(",")][:5]

    for attempt in range(3):
        try:
            token, ts_req = google_explore(kw_list, timeframe, geo)

            if not token:
                if attempt < 2:
                    time.sleep(3)
                    global _session
                    _session = None  # 重建 session
                    continue
                raise HTTPException(500, "无法获取 Google Trends token")

            # 下载 CSV 数据
            csv_req = json.dumps(ts_req)
            session = get_session()
            r = session.get(
                f"{BASE_URL}/trends/api/widgetdata/multiline/csv",
                params={"req": csv_req, "token": token, "tz": "360"},
                timeout=25,
            )

            if r.status_code == 429 and attempt < 2:
                time.sleep(30)
                _session = None
                continue

            if r.status_code != 200:
                raise HTTPException(502, f"Google 返回 {r.status_code}")

            return {"csv": r.text, "keywords": kw_list}

        except HTTPException:
            raise
        except Exception as e:
            if attempt < 2:
                time.sleep(5)
                _session = None
            else:
                raise HTTPException(500, str(e))


@app.get("/trends/related_queries")
def related_queries(
    keyword: str = Query(...),
    timeframe: str = Query("today 5-y"),
    geo: str = Query("US"),
):
    """获取关联查询（Top + Rising）"""
    try:
        token, _ = google_explore([keyword], timeframe, geo)
        if not token:
            raise HTTPException(500, "无法获取 token")

        # 获取 related queries — 通过 explore 的 widgets
        session = get_session()
        req_payload = json.dumps({
            "comparisonItem": [{"keyword": keyword, "geo": geo, "time": timeframe}],
            "category": 0,
            "property": "",
        })
        r = session.get(
            f"{BASE_URL}/trends/api/explore",
            params={"hl": "en-US", "tz": "360", "req": req_payload},
            timeout=25,
        )

        text = r.text
        if text.startswith(")]}'"):
            text = text[5:] if len(text) > 4 and text[4] == "\n" else text[4:]

        data = json.loads(text)
        widgets = data.get("widgets", [])

        result = {"rising": [], "top": []}

        for w in widgets:
            if w.get("id") == "RELATED_QUERIES":
                rq_token = w.get("token")
                rq_req = w.get("request", {})

                r_rq = session.get(
                    f"{BASE_URL}/trends/api/widgetdata/relatedsearches",
                    params={"req": json.dumps(rq_req), "token": rq_token, "tz": "360"},
                    timeout=25,
                )

                if r_rq.status_code == 200:
                    rq_text = r_rq.text
                    if rq_text.startswith(")]}'"):
                        rq_text = rq_text[5:] if len(rq_text) > 4 and rq_text[4] == "\n" else rq_text[4:]

                    rq_data = json.loads(rq_text)
                    for rank in rq_data.get("default", {}).get("rankedList", []):
                        title = rank.get("title", "").lower()
                        items = [{"query": x.get("query", ""), "value": x.get("value", 0)}
                                for x in rank.get("rankedKeyword", [])]
                        if "rising" in title:
                            result["rising"] = items
                        elif "top" in title:
                            result["top"] = items
                break

        return result

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


@app.get("/trends/trending_searches")
def trending_searches(geo: str = Query("united_states")):
    """获取每日飙升搜索"""
    try:
        session = get_session()
        r = session.get(
            f"{BASE_URL}/trends/api/dailytrends",
            params={"hl": "en-US", "tz": "360", "geo": geo},
            timeout=15,
        )

        text = r.text
        if text.startswith(")]}'"):
            text = text[5:] if len(text) > 4 and text[4] == "\n" else text[4:]

        data = json.loads(text)
        days = data.get("default", {}).get("trendingSearchesDays", [])
        keywords = []
        for day in days:
            for s in day.get("trendingSearches", []):
                kw = s.get("title", {}).get("query", "")
                if kw:
                    keywords.append(kw)

        return {"keywords": list(dict.fromkeys(keywords))}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


# ================================================================
# Railway 启动入口
# ================================================================
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8080)
