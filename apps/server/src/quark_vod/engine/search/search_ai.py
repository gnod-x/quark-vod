"""On-demand AI semantic query rewriting, pinyin fallback, and candidate reranking."""
from collections import OrderedDict
from contextlib import closing
from difflib import SequenceMatcher
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request

from quark_vod.infrastructure.http import api_http
from quark_vod.infrastructure.config import config

CACHE_TTL_SECONDS = 7 * 86400
MAX_MEM_CACHE = 512
MAX_BATCH_CANDIDATES = 24
REWRITE_TIMEOUT = 8.0
RERANK_TIMEOUT = 10.0
_CACHE_LOCK = threading.RLock()
_MEM_CACHE: OrderedDict[tuple[str, str], tuple[int, dict]] = OrderedDict()
_CIRCUIT_LOCK = threading.Lock()
_FAIL_STREAK = 0
_COOLDOWN_UNTIL = 0.0
_NO_REASONING_EFFORT: set[tuple[str, str]] = set()

_ALLOWED_QUALITIES = {"4k_dv", "4k", "1080p", "unknown"}
_TRAILING_SEASON_RE = re.compile(
    r"(?:\s*[·•\-:：]?\s*(?:第\s*[0-9一二三四五六七八九十百]+\s*[季部期]|S\d{1,2}))+$",
    re.IGNORECASE,
)

_REWRITE_SYSTEM = (
    "你是中文影视与综艺片名纠错与别名助手。根据用户可能包含错别字、同音字、缩写、英文原名或季号的搜索词，"
    "推测最可能的标准官方中文片名或常见影视作品名。"
    "对多季剧集/综艺（如“花少5”“单身即地狱5”），canonical 填不含季号的基础剧名（如“花儿与少年”），"
    "season 填整数季号（如 5），并把基础剧名放在 queries 第一位。"
    "严格只输出合法 JSON 对象，禁止输出 markdown、解释或多余文字。"
    '格式: {"canonical":"基础标准片名","queries":["基础标准片名","常见别名或原名"],"season":整数或null,"reason":"15字以内简短说明"}'
)

_RERANK_SYSTEM = (
    "你是影视资源语义匹配助手。给定目标作品信息与一组网盘分享标题列表，判断每条资源是否确实属于该目标作品。"
    "严格保留防串片规则："
    "1) 真短剧/微短剧/剧场版/番外/OAD/OVA/幕后纪录片/头像壁纸 不是正片（除非目标本身就是）；"
    "2) 数字续集不同片（如《沙丘》与《沙丘2》不是同一部，但多季综艺如《单身即地狱5》或《全五季》可覆盖第5季）；"
    "3) 前缀带【标题】、【韩综】、#综艺、🗄或双名斜杠（如 哪吒2/哪吒之魔童闹海）但主体确为同一部作品时，same_work=true；"
    "4) 仅输出 JSON 数组，顺序与 i 一一对应，不漏项。"
    '每项格式: {"i":序号,"same_work":bool,"covers_season":bool,"is_junk":bool,"quality":"4k_dv|4k|1080p|unknown","confidence":0.0到1.0,"reason":"16字以内中文简述"}'
)


def reset_state():
    """Clear in-memory caches and circuit state (primarily for isolated tests)."""
    global _FAIL_STREAK, _COOLDOWN_UNTIL
    with _CIRCUIT_LOCK:
        _FAIL_STREAK = 0
        _COOLDOWN_UNTIL = 0.0
        _NO_REASONING_EFFORT.clear()
    with _CACHE_LOCK:
        _MEM_CACHE.clear()


def _circuit_open() -> bool:
    with _CIRCUIT_LOCK:
        return time.monotonic() < _COOLDOWN_UNTIL


def _record_success():
    global _FAIL_STREAK, _COOLDOWN_UNTIL
    with _CIRCUIT_LOCK:
        _FAIL_STREAK = 0
        _COOLDOWN_UNTIL = 0.0


def _record_failure():
    global _FAIL_STREAK, _COOLDOWN_UNTIL
    with _CIRCUIT_LOCK:
        _FAIL_STREAK += 1
        if _FAIL_STREAK >= config.AI_PARSE_MAX_FAILS:
            _COOLDOWN_UNTIL = time.monotonic() + config.AI_PARSE_COOLDOWN


def is_available() -> bool:
    return bool(config.AI_PARSE_ENABLED and config.AI_PARSE_BASE_URL and config.AI_PARSE_MODEL and not _circuit_open())


def _cache_db_path() -> Path:
    return Path(config.DATA_DIR) / "search_ai_cache.db"


def _connect_cache_db():
    path = _cache_db_path()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        os.close(fd)
    elif path.is_symlink():
        raise OSError("symlinked ai search cache rejected")
    con = sqlite3.connect(str(path), timeout=2.0)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    con.execute(
        "CREATE TABLE IF NOT EXISTS search_ai_cache ("
        "kind TEXT NOT NULL, cache_key TEXT NOT NULL, payload TEXT NOT NULL, updated_at INTEGER NOT NULL, "
        "PRIMARY KEY (kind, cache_key))"
    )
    return con


def _cache_get(kind: str, key: str) -> dict | None:
    now = int(time.time())
    with _CACHE_LOCK:
        hit = _MEM_CACHE.get((kind, key))
        if hit is not None:
            ts, payload = hit
            if now - ts <= CACHE_TTL_SECONDS:
                _MEM_CACHE.move_to_end((kind, key))
                return dict(payload)
            _MEM_CACHE.pop((kind, key), None)
        try:
            with closing(_connect_cache_db()) as con:
                row = con.execute(
                    "SELECT payload, updated_at FROM search_ai_cache WHERE kind=? AND cache_key=?",
                    (kind, key),
                ).fetchone()
                if row:
                    raw, updated_at = row
                    if now - int(updated_at) <= CACHE_TTL_SECONDS:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            _mem_set(kind, key, parsed, int(updated_at))
                            return dict(parsed)
                    con.execute("DELETE FROM search_ai_cache WHERE kind=? AND cache_key=?", (kind, key))
                    con.commit()
        except Exception:
            pass
    return None


def _mem_set(kind: str, key: str, payload: dict, ts: int):
    _MEM_CACHE[(kind, key)] = (ts, dict(payload))
    _MEM_CACHE.move_to_end((kind, key))
    while len(_MEM_CACHE) > MAX_MEM_CACHE:
        _MEM_CACHE.popitem(last=False)


def _cache_put(kind: str, key: str, payload: dict):
    now = int(time.time())
    with _CACHE_LOCK:
        _mem_set(kind, key, payload, now)
        try:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            with closing(_connect_cache_db()) as con:
                con.execute(
                    "INSERT INTO search_ai_cache (kind, cache_key, payload, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(kind, cache_key) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at",
                    (kind, key, raw, now),
                )
                con.commit()
        except Exception:
            pass


def _strip_fence(raw: str) -> str:
    text = (raw or "").strip()
    if "```json" in text:
        text = text.split("```json", 1)[1].split("```", 1)[0]
    elif "```" in text:
        text = text.split("```", 1)[1].split("```", 1)[0]
    return text.strip()


def _sanitize_short_text(value, limit=40) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()
    return cleaned[:limit]


def _chat_completion(messages: list[dict], *, max_tokens: int, timeout: float):
    deadline = time.monotonic() + timeout
    base = (config.AI_PARSE_BASE_URL or "").rstrip("/")
    model = (config.AI_PARSE_MODEL or "").strip()
    if not (base and model):
        raise ValueError("AI endpoint not configured")
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": int(max_tokens),
        "temperature": 0,
    }
    configured_effort = (getattr(config, "AI_PARSE_REASONING_EFFORT", "") or "").strip()
    auto_default = False
    if configured_effort:
        payload["reasoning_effort"] = configured_effort
    else:
        with _CIRCUIT_LOCK:
            unsupported = (base, model) in _NO_REASONING_EFFORT
        if not unsupported:
            payload["reasoning_effort"] = "none"
            auto_default = True

    tok = config.load_cliproxy_token()

    def _send(body: dict):
        req = urllib.request.Request(
            f"{base}/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            method="POST",
        )
        if tok:
            req.add_header("Authorization", f"Bearer {tok}")
        req.add_header("Content-Type", "application/json")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('AI request budget exhausted')
        with api_http.urlopen(req, timeout=remaining) as resp:
            return json.loads(resp.read(1024 * 1024).decode("utf-8"))

    try:
        data = _send(payload)
    except urllib.error.HTTPError as exc:
        if auto_default and exc.code in (400, 422):
            with _CIRCUIT_LOCK:
                _NO_REASONING_EFFORT.add((base, model))
            retry_payload = {k: v for k, v in payload.items() if k != "reasoning_effort"}
            data = _send(retry_payload)
        else:
            raise
    content = (data.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
    if not content:
        raise ValueError("empty AI response")
    return json.loads(_strip_fence(content))


def rewrite_query(raw_query: str) -> dict | None:
    """Use configured fast LLM to correct typos, homophones, or abbreviations."""
    query = _sanitize_short_text(raw_query, 100)
    if not query or not is_available():
        return None
    cached = _cache_get("rewrite", query)
    if cached is not None:
        return cached
    try:
        parsed = _chat_completion(
            [
                {"role": "system", "content": _REWRITE_SYSTEM},
                {"role": "user", "content": f"用户输入搜索词：{json.dumps(query, ensure_ascii=False)}"},
            ],
            max_tokens=512,
            timeout=REWRITE_TIMEOUT,
        )
        if not isinstance(parsed, dict):
            raise ValueError("rewrite response is not a dict")
        canonical = _sanitize_short_text(parsed.get("canonical"), 80)
        raw_queries = parsed.get("queries")
        parsed_queries = []
        if canonical:
            parsed_queries.append(canonical)
        if isinstance(raw_queries, list):
            for item in raw_queries[:5]:
                q = _sanitize_short_text(item, 80)
                if q and q not in parsed_queries:
                    parsed_queries.append(q)
        if canonical and _TRAILING_SEASON_RE.search(canonical):
            base_name = _TRAILING_SEASON_RE.sub("", canonical).strip()
            if len(base_name) >= 2:
                canonical = base_name
                queries = [base_name]
                for q in parsed_queries:
                    if q not in queries:
                        queries.append(q)
            else:
                queries = parsed_queries
        else:
            queries = parsed_queries
        season = parsed.get("season")
        if type(season) is not int or not (1 <= season <= 30):
            season = None
        reason = _sanitize_short_text(parsed.get("reason"), 36)
        if not canonical or not queries:
            raise ValueError("empty canonical query")
        result = {"canonical": canonical, "queries": queries[:4], "season": season, "reason": reason}
        _record_success()
        _cache_put("rewrite", query, result)
        return result
    except Exception:
        _record_failure()
        return None


def pinyin_split_queries(raw_query: str) -> list[str]:
    """Generate deterministic zero-AI fallback search queries for Chinese typo recovery."""
    query = _sanitize_short_text(raw_query, 100)
    if not query:
        return []
    zh = "".join(re.findall(r"[一-龥]", query))
    candidates = []
    if len(zh) >= 4:
        candidates.extend([zh[:2] + " " + zh[-2:], zh[:3], zh[-3:]])
    elif len(zh) == 3:
        candidates.extend([zh[0] + " " + zh[2], zh[:2], zh[1:]])
    elif len(zh) == 2:
        candidates.append(zh[0] + " " + zh[1])
    out = []
    for item in candidates:
        cleaned = item.strip()
        if cleaned and cleaned != query and cleaned not in out:
            out.append(cleaned)
    return out[:3]


def _to_pinyin_tokens(text: str) -> list[str]:
    cleaned = re.sub(r"[\s\W_]+", "", (text or "")).lower()
    if not cleaned:
        return []
    try:
        from pypinyin import Style, lazy_pinyin
        return lazy_pinyin(cleaned, style=Style.NORMAL)
    except Exception:
        return list(cleaned)


def rank_tmdb_by_pinyin(raw_query: str, items: list[dict]) -> list[dict]:
    """Rank TMDB multi-search items by phonetic (pinyin) + character similarity."""
    query = _sanitize_short_text(raw_query, 100)
    q_py = _to_pinyin_tokens(query)
    q_chars = re.sub(r"[\s\W_]+", "", query).lower()
    if not q_py or not isinstance(items, list):
        return []
    scored = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        best_py = 0.0
        best_ch = 0.0
        for field in (item.get("title"), item.get("name"), item.get("original_title")):
            if not isinstance(field, str) or not field.strip():
                continue
            t_py = _to_pinyin_tokens(field)
            t_chars = re.sub(r"[\s\W_]+", "", field).lower()
            if t_py:
                best_py = max(best_py, SequenceMatcher(None, q_py, t_py).ratio())
            if t_chars:
                best_ch = max(best_ch, SequenceMatcher(None, q_chars, t_chars).ratio())
        if best_py >= 0.65 or best_ch >= 0.50:
            rating = float(item.get("rating") or 0.0)
            scored.append((best_py, best_ch, rating, -idx, item))
    scored.sort(key=lambda row: (-row[0], -row[1], -row[2], -row[3]))
    return [row[4] for row in scored]


def _judge_cache_key(work_sig: str, cand_name: str) -> str:
    raw = f"{work_sig}|{cand_name.strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def rerank_candidates(work_info: dict, candidates: list[dict], *, max_items: int = MAX_BATCH_CANDIDATES) -> dict[str, dict]:
    """Evaluate ambiguous or unverified search candidates via one batched AI call."""
    if not candidates or not isinstance(work_info, dict):
        return {}
    work_sig = "|".join([
        str(work_info.get("title") or ""),
        str(work_info.get("year") or ""),
        str(work_info.get("media_type") or ""),
        str(work_info.get("cat") or ""),
        str(work_info.get("season") or 0),
        str(work_info.get("episode") or 0),
    ])

    results = {}
    uncached = []
    for row in candidates[:max_items]:
        cid = str(row.get("id") or "").strip()
        cname = _sanitize_short_text(row.get("name"), 200)
        if not cid or not cname:
            continue
        hit = _cache_get("judge", _judge_cache_key(work_sig, cname))
        if hit is not None:
            results[cid] = hit
        else:
            uncached.append({"id": cid, "name": cname})

    if not uncached or not is_available():
        return results

    prompt_work = {
        "title": work_info.get("title", ""),
        "year": work_info.get("year", ""),
        "type": work_info.get("media_type", "tv"),
        "category": work_info.get("cat", ""),
        "season": work_info.get("season", 0),
        "episode": work_info.get("episode", 0),
        "aliases": list(work_info.get("aliases") or ())[:5],
    }
    prompt_list = [{"i": idx, "name": item["name"]} for idx, item in enumerate(uncached)]
    try:
        parsed = _chat_completion(
            [
                {"role": "system", "content": _RERANK_SYSTEM},
                {
                    "role": "user",
                    "content": f"目标作品：{json.dumps(prompt_work, ensure_ascii=False)}\n"
                    f"候选列表：\n{json.dumps(prompt_list, ensure_ascii=False)}",
                },
            ],
            max_tokens=min(3600, max(1600, len(uncached) * 140)),
            timeout=RERANK_TIMEOUT,
        )
        if not isinstance(parsed, list):
            raise ValueError("rerank output is not list")
        by_idx = {}
        for item in parsed:
            if not isinstance(item, dict):
                continue
            idx = item.get("i")
            if type(idx) is not int or not (0 <= idx < len(uncached)) or idx in by_idx:
                continue
            conf = item.get("confidence", 0)
            if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not (0.0 <= float(conf) <= 1.0):
                continue
            qual = item.get("quality", "unknown")
            if qual not in _ALLOWED_QUALITIES:
                qual = "unknown"
            by_idx[idx] = {
                "same_work": bool(item.get("same_work")),
                "covers_season": bool(item.get("covers_season", True)),
                "is_junk": bool(item.get("is_junk")),
                "quality": qual,
                "confidence": round(float(conf), 3),
                "reason": _sanitize_short_text(item.get("reason"), 36),
            }
        _record_success()
        for idx, judgment in by_idx.items():
            item = uncached[idx]
            results[item["id"]] = judgment
            _cache_put("judge", _judge_cache_key(work_sig, item["name"]), judgment)
    except Exception:
        _record_failure()
    return results
