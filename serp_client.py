"""SERP 查询客户端，支持多数据源（SerpBase / Serper.dev / DataForSEO）。

使用策略：
1. config.json 中 `provider` 字段决定默认数据源（默认 serper）。
2. 每个 provider 可配置自己的 endpoint / api_key / 参数映射。
3. 如果默认 provider 失败，可尝试 fallback_providers 列表里的其他源。
4. 优先一次性抓取前 100 条（num=100），失败再降级为翻页。
"""
import base64
import json
import os
import time
import urllib.request
import urllib.error
from urllib.parse import urljoin


# DataForSEO 使用数字 location_code / language_code，这里做常见映射。
# 完整列表见 https://docs.dataforseo.com/v3/appendix/locations_codes/
DFS_LOCATION_CODES = {
    "us": 2840, "uk": 2826, "ca": 2124, "au": 2036, "de": 2015,
    "fr": 2250, "es": 2723, "it": 2280, "nl": 2276, "br": 2076,
    "jp": 2137, "ae": 2018, "sa": 2096, "in": 2096, "mx": 2180,
    "za": 2224,
}
# hl（界面语言）→ DataForSEO language_code。en-gb / zh-cn 等需规范化。
DFS_LANGUAGE_CODES = {
    "en": "en", "en-gb": "en", "de": "de", "fr": "fr", "es": "es",
    "pt": "pt", "pt-br": "pt", "nl": "nl", "it": "it", "ru": "ru",
    "ar": "ar", "ja": "ja", "zh-cn": "zh-CN", "zh-tw": "zh-TW",
}
# DataForSEO 的 device 只接受 desktop / mobile（default 不传，默认 desktop）
def _dfs_device(device):
    return "mobile" if device == "mobile" else "desktop"


from paths import app_dir


def _load_config():
    # 必须用 app_dir() 而不是 __file__ 目录，否则 PyInstaller onefile 会读到
    # 临时解压目录 (_MEIPASS) 里的空配置，导致 API key 永远为空。
    path = os.path.join(app_dir(), "config.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _normalize_domain(domain):
    d = (domain or "").lower().strip()
    if d.startswith("http://") or d.startswith("https://"):
        d = d.split("/", 2)[2]
    if d.startswith("www."):
        d = d[4:]
    return d.rstrip("/")


def _domain_in_link(domain, link):
    if not link:
        return False
    target = _normalize_domain(domain)
    link_norm = link.lower()
    # 支持 kcce-event.com 和 *.kcce-event.com 子域名
    if target in link_norm:
        return True
    # 也尝试匹配 www. 前缀
    if "www." + target in link_norm:
        return True
    return False


class SerpProvider:
    """通用 SERP provider 定义。"""

    name = "generic"

    def __init__(self, cfg):
        self.cfg = cfg
        self.provider_cfg = cfg.get("providers", {}).get(self.name, {})

    def api_key(self):
        # 优先读取 providers.<name>.api_key，兼容顶层 api_key
        key = self.provider_cfg.get("api_key")
        if not key:
            key = self.cfg.get("api_key")
        return (key or "").strip()

    def endpoint(self):
        return self.provider_cfg.get("endpoint") or self.default_endpoint()

    def default_endpoint(self):
        return ""

    def request(self, keyword, extra=None):
        """返回 (ok, result_dict_or_error_msg, raw_response_text)"""
        raise NotImplementedError

    def parse_organic(self, data):
        """从原始返回里解析出 [{'title', 'link', 'position'}, ...]"""
        raise NotImplementedError


class SerpBaseProvider(SerpProvider):
    name = "serpbase"

    def default_endpoint(self):
        return "https://api.serpbase.dev/google/search"

    def request(self, keyword, extra=None):
        extra = extra or {}
        endpoint = self.endpoint()
        api_key = self.api_key()
        if not api_key:
            return False, "API key not configured", ""

        # SerpBase 实测不支持 num 参数；传 num 会返回 1000 invalid request。
        # device 只接受 pc / mobile（不接受 desktop），默认不传入该字段。
        device = self.cfg.get("serp", {}).get("device", "default")
        if device == "desktop":
            device = "pc"

        payload = {
            "q": keyword,
            "hl": self.cfg.get("serp", {}).get("hl", "en"),
            "gl": self.cfg.get("serp", {}).get("gl", "us"),
        }
        if device and device != "default":
            payload["device"] = device
        if "page" in extra:
            payload["page"] = extra["page"]

        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-API-Key": api_key,
                # SerpBase 的 Cloudflare 会拦截无 User-Agent 的请求，返回 403 error code: 1010
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
                # SerpBase 有时 HTTP 200 但返回 status/error（如 1020 insufficient credits）。
                # 兼容两种成功标识：status=0（整数）或 status="ok"（字符串）。
                status = data.get("status")
                ok_status = status in (0, "ok", "OK", "success", "Success", None)
                if not ok_status:
                    err = data.get("error") or data.get("message") or "API error"
                    return False, f"API status {status}: {err}", raw
                return True, data, raw
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            return False, f"HTTP Error {e.code}: {e.reason} (body: {body[:500]})", body
        except Exception as e:
            return False, f"Request failed: {e}", ""

    def parse_organic(self, data):
        organic = data.get("organic") or []
        out = []
        for it in organic:
            link = it.get("link") or it.get("url") or ""
            out.append({
                "title": it.get("title") or "",
                "link": link,
                # 这里只用做去重/显示，全局排名由 check_rank 重新按顺序编号
                "position": it.get("rank") or it.get("position") or 0,
            })
        return out


class SerperProvider(SerpProvider):
    name = "serper"

    def default_endpoint(self):
        return "https://google.serper.dev/search"

    def request(self, keyword, extra=None):
        extra = extra or {}
        endpoint = self.endpoint()
        api_key = self.api_key()
        if not api_key:
            return False, "API key not configured", ""

        payload = {
            "q": keyword,
            "hl": self.cfg.get("serp", {}).get("hl", "en"),
            "gl": self.cfg.get("serp", {}).get("gl", "us"),
            "num": extra.get("num", 100),
        }
        # Serper 的 device 可传 desktop/mobile，默认不传即可
        device = self.cfg.get("serp", {}).get("device", "default")
        if device and device != "default":
            payload["device"] = device
        if "page" in extra:
            payload["page"] = extra["page"]

        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-API-KEY": api_key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
                return True, data, raw
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            return False, f"HTTP Error {e.code}: {e.reason} (body: {body[:500]})", body
        except Exception as e:
            return False, f"Request failed: {e}", ""

    def parse_organic(self, data):
        organic = data.get("organic") or []
        out = []
        for it in organic:
            link = it.get("link") or ""
            out.append({
                "title": it.get("title") or "",
                "link": link,
                "position": it.get("position") or 0,
            })
        return out


class DataForSEOProvider(SerpProvider):
    """DataForSEO Google Organic SERP API（Basic Auth / live/advanced）。

    凭据：DataForSEO 用 login:password 的 Basic Auth，不是单 key。
    这里兼容两种填法（都放进 api_key 字段）：
      1) 后台 API Access 页直接复制的「已 base64 编码」字符串（含 ':' 编码后不含冒号）；
      2) 直接填 'login:password'，本类会自动 base64 编码。
    判断依据：含 ':' 且不是纯 base64 字符 → 视为明文 login:password。
    """
    name = "dataforseo"

    def default_endpoint(self):
        return "https://api.dataforseo.com/v3/serp/google/organic/live/advanced"

    def _basic_token(self):
        key = self.api_key()
        if not key:
            return ""
        # 已编码的 base64 通常不含 ':'；含 ':' 视为明文 login:password
        if ":" in key:
            return base64.b64encode(key.encode("utf-8")).decode("ascii")
        return key

    def request(self, keyword, extra=None):
        extra = extra or {}
        endpoint = self.endpoint()
        token = self._basic_token()
        if not token:
            return False, "API credentials not configured (fill login:password or base64 token)", ""

        serp = self.cfg.get("serp", {})
        gl = (serp.get("gl") or "us").lower()
        hl = (serp.get("hl") or "en").lower()
        device = _dfs_device(self.cfg.get("serp", {}).get("device", "default"))

        task = {
            "keyword": keyword,
            "location_code": DFS_LOCATION_CODES.get(gl, 2840),
            "language_code": DFS_LANGUAGE_CODES.get(hl, "en"),
            "device": device,
            # depth = 本页期望的条数；live/advanced 一次可按 depth 返回，通常 10~100。
            "depth": extra.get("num", 10),
        }
        # 可选反投毒参数（DataForSEO 默认可能被 SERP 投毒）：
        # 用户在 providers.dataforseo.resolve_poisoned 设为 true 时开启。
        if self.provider_cfg.get("resolve_poisoned"):
            task["resolve_poisoned_results"] = True

        # DataForSEO 请求体是数组，即使只有一条任务。
        req = urllib.request.Request(
            endpoint,
            data=json.dumps([task]).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Basic " + token,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                raw = r.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
                # HTTP 200 也可能 task 级失败：status_code != 20000
                tasks = data.get("tasks") or []
                if not tasks:
                    return False, f"API error: {data.get('status_message') or 'no tasks'}", raw
                t0 = tasks[0]
                if t0.get("status_code") != 20000:
                    return False, f"Task status {t0.get('status_code')}: {t0.get('status_message')}", raw
                return True, data, raw
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            return False, f"HTTP Error {e.code}: {e.reason} (body: {body[:500]})", body
        except Exception as e:
            return False, f"Request failed: {e}", ""

    @staticmethod
    def _real_link(it):
        """取真实落地页 URL。

        开启 resolve_poisoned_results（反投毒）后，DataForSEO 返回的 url 会变成
        https://google.com/goto?url=<加密串>，domain 也变成 google.com，
        真实域名被移到 breadcrumb 字段，形如：
          https://www.example.com › collections › inflatable...
        若不还原，域名匹配会全部失败（查什么都显示"未上榜"）。
        这里优先用 breadcrumb 拼回真实 URL，拿不到再回退到 url。
        """
        url = it.get("url") or ""
        breadcrumb = it.get("breadcrumb") or ""
        dom = (it.get("domain") or "").lower()
        is_redirect = ("google.com/goto" in url) or dom in ("google.com", "www.google.com")
        if breadcrumb and (is_redirect or not url):
            parts = [p.strip() for p in breadcrumb.split("›") if p.strip()]
            if parts:
                head = parts[0].rstrip("/")
                rest = parts[1:]
                # 路径片段可能被 Google 截断成 "inflatab..."，仅影响展示，
                # 域名（head）足够用于命中判断。
                return head + ("/" + "/".join(rest) if rest else "")
        return url

    def parse_organic(self, data):
        # 结构：data.tasks[0].result[0].items[]，item.type == 'organic'
        tasks = data.get("tasks") or []
        if not tasks:
            return []
        result = tasks[0].get("result") or []
        if not result:
            return []
        items = result[0].get("items") or []
        out = []
        for it in items:
            if it.get("type") != "organic":
                continue  # 跳过 ai_overview / people_also_ask 等非自然结果
            out.append({
                "title": it.get("title") or "",
                "link": self._real_link(it),
                # 官方语义：rank_group 是「同类型结果内的排名」（SEO 认知的排名），
                # rank_absolute 包含 AI Overview/广告等元素，仅作兜底。
                "position": it.get("rank_group") or it.get("rank_absolute") or 0,
            })
        return out


PROVIDERS = {
    "serpbase": SerpBaseProvider,
    "serper": SerperProvider,
    "dataforseo": DataForSEOProvider,
}


def _get_provider(cfg, name=None):
    name = (name or cfg.get("provider", "serper")).lower()
    cls = PROVIDERS.get(name, SerperProvider)
    return cls(cfg)


def check_rank(keyword, domain=None, provider=None, max_results=100, max_pages=None, device=None):
    """查询 keyword 在指定 domain 的排名。

    参数：
      max_results: 最多检查多少条结果（向后兼容）
      max_pages: 用户选择的"前 N 页"；优先用此值控制 Serper/SerpBase 的实际请求页数。
                 若未传，则按 max_results 折算（每页约 10 条）。
      device: 设备类型，"desktop"（电脑端）/"mobile"（移动端）/"default"（按全局配置）。
              传入后会覆盖 config 中的 serp.device，实现单关键词/单次查询单独指定设备。

    返回 dict：
    {
        "provider": "serper",
        "keyword": "...",
        "domain": "...",
        "rank": 17,          # 未找到时为 None
        "found_url": "...",  # 命中链接
        "total_checked": 100,
        "raw_results": [...],# 前 N 条结果（用于调试）
        "error": None,       # 出错时填写
    }
    """
    # 用户前端选择"前 N 页"，后端应严格按 N 页控制 API 请求，避免多扣积分。
    if max_pages is None:
        max_pages = max(1, (max_results + 9) // 10)

    cfg = _load_config()
    # 单查询设备覆盖：传入的 device 优先生效，避免改动全局配置
    if device and device != "default":
        cfg.setdefault("serp", {})["device"] = device
    domain = domain or cfg.get("domain", "")
    target = _normalize_domain(domain)

    provider_name = (provider or cfg.get("provider", "serper")).lower()
    providers_to_try = [provider_name]
    fallback = cfg.get("fallback_providers") or []
    for p in fallback:
        if p not in providers_to_try:
            providers_to_try.append(p)

    # 收集每个 provider 各自的错误：避免 fallback 链里后一个源失败时
    # 把前一个源（用户真正在用的那个）的真实失败原因覆盖掉。
    errors = []
    for pname in providers_to_try:
        prov = _get_provider(cfg, pname)
        prov_api_key = prov.api_key()
        if not prov_api_key:
            errors.append(f"[{pname}] API key not configured")
            continue

        # 辅助：在 organic 列表中查找目标域名，命中即停以节省积分。
        def _find_hit(organic_list):
            for idx, it in enumerate(organic_list, start=1):
                if _domain_in_link(target, it.get("link", "")):
                    return idx, it.get("link")
            return None, None

        # 辅助：构造返回结果
        def _build_result(organic_list):
            hit, hit_url = _find_hit(organic_list)
            raw_trimmed = [
                {"position": i + 1, "title": it.get("title", ""), "link": it.get("link", "")}
                for i, it in enumerate(organic_list[:max_results])
            ]
            return {
                "provider": pname,
                "keyword": keyword,
                "domain": target,
                "rank": hit,
                "found_url": hit_url,
                "total_checked": len(organic_list),
                "raw_results": raw_trimmed,
                "error": None,
            }

        organic = []

        if pname == "serpbase":
            # SerpBase 不支持 num 参数，只能按 page 翻页，每页约 9-10 条。
            # 免费 tier 限速 1 QPS，翻页太快会返回 1029 rate limit exceeded。
            page = 1
            seen_links = set()
            request_failed = False
            page_error = None
            while len(organic) < max_results and page <= max_pages:
                if page > 1:
                    time.sleep(1.2)  # SerpBase free tier: 1 req/s
                ok, data, _ = prov.request(keyword, extra={"page": page})
                if not ok:
                    page_error = f"[{pname}] {data}"
                    request_failed = True
                    break
                page_organic = prov.parse_organic(data)
                if not page_organic:
                    break
                new_items = [it for it in page_organic if it.get("link") and it.get("link") not in seen_links]
                if not new_items:
                    break
                organic.extend(new_items)
                seen_links.update(it.get("link") for it in new_items)
                # 命中即停：已找到目标域名，不再浪费积分翻页
                if _find_hit(organic)[0]:
                    break
                page += 1
            if request_failed or not organic:
                errors.append(page_error or f"[{pname}] No organic results returned")
                continue
        elif pname == "dataforseo":
            # DataForSEO 按 task 计费（不是按页），live/advanced 一次可按 depth 返回多条，
            # 因此用单次请求拿够即可，比逐页更省钱。depth 受"前 N 页"和 max_results 共同约束。
            depth = max(10, min(100, max_pages * 10, max_results))
            ok, data, _ = prov.request(keyword, extra={"num": depth})
            if not ok:
                errors.append(f"[{pname}] {data}")
                continue
            organic = prov.parse_organic(data)
            if not organic:
                errors.append(f"[{pname}] No organic results returned")
                continue
            return _build_result(organic)
        else:
            # Serper：按 page 逐页抓取（每页 10 条），命中即停，避免浪费积分。
            # 一次性 num=50 的请求与后续 num=10/page 的翻页容易重叠且行为不可预测，
            # 因此采用固定 page size 的串行翻页。
            page = 1
            seen_links = set()
            request_failed = False
            page_error = None
            while page <= max_pages:
                ok, data, _ = prov.request(keyword, extra={"num": 10, "page": page})
                if not ok:
                    page_error = f"[{pname}] {data}"
                    request_failed = True
                    break
                page_organic = prov.parse_organic(data)
                if not page_organic:
                    break
                new_items = [it for it in page_organic if it.get("link") and it.get("link") not in seen_links]
                if not new_items:
                    break
                organic.extend(new_items)
                seen_links.update(it.get("link") for it in new_items)
                # 命中即停：翻页过程中找到目标域名，立即停止
                if _find_hit(organic)[0]:
                    break
                page += 1
            if request_failed or not organic:
                errors.append(page_error or f"[{pname}] No organic results returned")
                continue

        return _build_result(organic)

    # 说明 fallback 情况：让用户一眼看出「主数据源失败 → 备用源也失败」，
    # 而不是只看到备用源的报错（曾导致误判为主数据源没问题）。
    if len(errors) > 1:
        err_text = " | ".join(errors) + f"（主数据源 {provider_name} 未返回结果，已尝试备用源：{', '.join(providers_to_try[1:])}）"
    else:
        err_text = errors[0] if errors else "All providers failed"

    return {
        "provider": provider_name,
        "keyword": keyword,
        "domain": target,
        "rank": None,
        "found_url": None,
        "total_checked": 0,
        "raw_results": [],
        "error": err_text,
    }


if __name__ == "__main__":
    # 简单自测
    r = check_rank("inflatable beach tent")
    print(json.dumps(r, ensure_ascii=False, indent=2))
