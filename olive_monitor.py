"""
올리브영 재고 / 랭킹 모니터 → 슬랙 알림
MODE=stock : 상품별 재고(옵션별 품절 + 남은 수량 + 예약판매) 체크
MODE=rank  : 랭킹 페이지에서 상품 순위 체크

환경변수
  MODE               (필수) stock 또는 rank
  SLACK_WEBHOOK_URL  (필수) 슬랙 Incoming Webhook 주소
  GOODS_NO           (필수) 상품번호, 쉼표로 여러 개
  RANK_URLS          (선택) 랭킹 페이지, "이름|URL" 을 쉼표로 여러 개. 안 넣으면 전체 랭킹만
  ALWAYS_NOTIFY      (선택) 1이면 변화 없어도 매번 상품별 요약 알림
  NOTIFY_NO_CHANGE   (선택) 1이면 '변경점 없음' 알림도 보냄 (기본 0 = 안 보냄)
  LOW_STOCK          (선택) 구매수량 칸에 이 숫자를 넣어 보고, 안 들어가면 재고 부족 알림 (기본 20)
  SUMMARY_FILE       (선택) 재고 모드에서 지정하면 '변경점 없음'은 보내지 않고 이 파일에 결과를 기록
                            (여러 묶음을 합쳐 한 번에 보내는 통합 job 용)
"""
import json
import os
import random
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

from playwright.sync_api import sync_playwright

MODE = os.environ.get("MODE", "stock").strip().lower()
WEBHOOK = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
RAW_GOODS = os.environ.get("GOODS_NO", "")
GOODS = list(dict.fromkeys(g.strip() for g in RAW_GOODS.split(",") if g.strip()))
ALWAYS = os.environ.get("ALWAYS_NOTIFY") == "1"
NOTIFY_NO_CHANGE = os.environ.get("NOTIFY_NO_CHANGE", "0") == "1"
SUMMARY_FILE = os.environ.get("SUMMARY_FILE", "").strip()
LOW_STOCK = int(os.environ.get("LOW_STOCK", "20"))   # 이 수량이 안 들어가면 재고 부족

DEFAULT_RANK = "전체|https://www.oliveyoung.co.kr/store/main/getBestList.do"
MAIN_URL = "https://www.oliveyoung.co.kr/store/main/main.do"
BASE_DIR = Path(__file__).parent
STATE_FILE = BASE_DIR / f"olive_{MODE}_state.json"
STOCK_STATE_FILE = BASE_DIR / "olive_stock_state.json"   # 랭킹 모드에서 상품명 참고용
SLACK_CHUNK = 3000

NAV_TIMEOUT = 25000      # 페이지 하나를 여는 데 기다리는 최대 시간(ms)
TIME_LIMIT = 9 * 60      # 전체 실행 최대 시간(초)
MAX_CONSEC_FAIL = 4      # 연속 실패가 이만큼이면 접속 차단으로 보고 중단
RANK_RETRY = 3           # 랭킹 페이지 최대 시도 횟수
RETRY_429 = 2            # 429가 뜨면 같은 상품을 최대 몇 번 다시 시도할지
WAIT_429 = (20, 40)      # 429가 떴을 때 기다리는 시간 범위(초)
GAP = (1.0, 2.0)         # 평소 상품 사이 대기 시간 범위(초)
MAX_OPT_REMAIN = 15      # 상품 하나에서 남은 수량을 확인할 옵션 최대 개수
MAX_OPT_SELECT_FAIL = 2  # 옵션 선택이 처음부터 이만큼 연속 실패하면 그 상품은 남은 수량 확인 포기

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
STEALTH_JS = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined}); Object.defineProperty(navigator, 'languages', {get: () => ['ko-KR', 'ko', 'en-US']}); window.chrome = {runtime: {}};"
KST = timezone(timedelta(hours=9))

T0 = time.time()
PRICE_RE = re.compile(r"\d[\d,]*\s*원")
NOISE_RE = re.compile(r"^(예약|일시품절|품절|재입고|오늘드림|옵션을 선택|배송|구매수량|총\s)|배송시작|^\d+\s*%|^\(")
REMAIN_RE = re.compile(r"재고가\s*([\d,]+)\s*개\s*남았")
LIMIT_RE = re.compile(r"최대|제한|1인|구매\s*가능")
# 옵션 칸 안에서 쓰는 느슨한 기준
PREORDER_RE = re.compile(r"예약\s*(?:판매|배송|구매|주문|\d{1,2}\s*[./월])|순차\s*(?:적으로\s*)?(?:배송|발송|출고)")
# 페이지 전체에서 쓰는 엄격한 기준 (날짜나 '예약'이 있어야 함)
PAGE_PREORDER_RE = re.compile(r"\d{1,2}\s*[./월]\s*\d{1,2}.{0,12}순차\s*(?:배송|발송|출고)|예약\s*(?:판매|배송|구매|주문|\d{1,2}\s*[./월])")
PRICE_START_RE = re.compile(r"^(?:\d+\s*%|\d[\d,]*\s*원)")
DIALOGS = []             # 브라우저 기본 알림창 문구 기록

# 화면에 잠깐 뜨는 안내 문구를 기록해 두는 감시 장치
WATCH_JS = r"""() => {
  window.__remain = [];
  window.__msgs = [];
  if (window.__remainObs) window.__remainObs.disconnect();
  const re = /재고가\s*([\d,]+)\s*개\s*남았/;
  const kw = /재고|최대|제한|1인|구매\s*가능/;
  const check = node => {
    const el = node && node.nodeType === 3 ? node.parentElement : node;
    if (!el || el.nodeType !== 1) return;
    if ((el.textContent || '').length > 300) return;
    if (!el.getClientRects || el.getClientRects().length === 0) return;
    const txt = (el.innerText || el.textContent || '').trim();
    const m = txt.match(re);
    if (m) window.__remain.push(m[1]);
    if (txt.length < 120 && kw.test(txt)) window.__msgs.push(txt);
  };
  window.__remainObs = new MutationObserver(list => {
    for (const m of list) {
      if (m.type === 'childList') m.addedNodes.forEach(check);
      else check(m.target);
    }
  });
  window.__remainObs.observe(document.body, {childList: true, subtree: true, characterData: true,
                                             attributes: true, attributeFilter: ['class', 'style']});
}"""

# 화면에 보이는 구매수량 칸(값이 1인 입력칸)을 찾아 표시하고 번호를 돌려준다 (없으면 -1)
MARK_QTY_JS = """() => {
  document.querySelectorAll('[data-qty-target]').forEach(e => e.removeAttribute('data-qty-target'));
  const skip = ['checkbox', 'radio', 'hidden', 'button', 'submit'];
  const all = [...document.querySelectorAll('input')];
  const idx = all.findIndex(i => i.offsetParent !== null && !skip.includes(i.type) && (i.value || '').trim() === '1');
  if (idx < 0) return -1;
  all[idx].setAttribute('data-qty-target', '1');
  return idx;
}"""

READ_INPUT_JS = """(i) => { const el = document.querySelectorAll('input')[i]; return el ? el.value : null; }"""

# 옵션 글자를 감싼 클릭 가능한 칸을 자바스크립트로 클릭
JS_CLICK = """(el) => {
  const t = el.closest('li, button, a, label, [role=option], [onclick]') || el;
  t.click();
  return true;
}"""

# 옵션 선택이 안 될 때 원인을 알기 위한 진단 정보
DIAG_JS = """(name) => {
  const skip = ['checkbox', 'radio', 'hidden', 'button', 'submit'];
  const inputs = [...document.querySelectorAll('input')]
    .filter(i => i.offsetParent !== null && !skip.includes(i.type))
    .map(i => i.type + ':' + i.value).slice(0, 6);
  const leaves = [...document.querySelectorAll('body *')]
    .filter(e => e.children.length === 0 && (e.textContent || '').trim() === name);
  const shown = leaves.filter(e => e.getClientRects().length > 0).length;
  let html = '';
  if (leaves.length) {
    const box = leaves[0].closest('li, button, a, [role=option]') || leaves[0].parentElement || leaves[0];
    html = box.outerHTML.replace(/\\s+/g, ' ').slice(0, 300);
  }
  const sel = document.querySelectorAll('select').length;
  return {inputs, total: leaves.length, shown, html, sel};
}"""


def log(msg):
    print(f"[{time.time() - T0:6.1f}s] {msg}", flush=True)


def now_ts():
    return datetime.now(KST).strftime("%m/%d %H:%M")


def load_state(path):
    """상태 파일 형식: {"items": {상품번호: {...}}, "errors": {키: 메시지}}"""
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict) and "items" in data:
            data.setdefault("errors", {})
            return data
    except Exception:
        pass
    return {"items": {}, "errors": {}}


def parse_rank_urls():
    raw = os.environ.get("RANK_URLS") or DEFAULT_RANK
    pages = []
    for item in raw.split(","):
        if not item.strip():
            continue
        if "|" in item:
            name, url = item.split("|", 1)
        else:
            name, url = item, item
        pages.append((name.strip(), url.strip()))
    return pages


def detail_url(goods_no):
    return f"https://www.oliveyoung.co.kr/store/goods/getGoodsDetail.do?goodsNo={goods_no}"


def open_page(page, url):
    """페이지를 열고 HTTP 상태코드를 돌려준다. 400 이상이면 예외."""
    resp = page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
    status = resp.status if resp else None
    if status and status >= 400:
        raise RuntimeError(f"HTTP {status}")
    page.wait_for_timeout(2000)
    return status


def on_dialog(dialog):
    DIALOGS.append(dialog.message or "")
    try:
        dialog.accept()
    except Exception:
        pass


# ---------- 슬랙 ----------

def post_slack(text):
    if not WEBHOOK:
        log("[경고] SLACK_WEBHOOK_URL 이 비어 있어 슬랙 대신 로그에 출력합니다.")
        print(text)
        return
    req = urllib.request.Request(WEBHOOK, data=json.dumps({"text": text}).encode("utf-8"), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as res:
        log(f"[슬랙] 전송 완료 ({res.status})")


def send_slack(header, blocks):
    chunks, cur = [], header
    for b in blocks:
        if len(cur) + len(b) > SLACK_CHUNK and cur != header:
            chunks.append(cur)
            cur = header
        cur += "\n\n" + b
    chunks.append(cur)
    for c in chunks:
        post_slack(c)
        time.sleep(1)


# ======================================================================
# 랭킹
# ======================================================================

def collect_goods(page):
    """페이지에 보이는 상품번호를 순서대로, 그리고 링크 글자(상품명 후보)를 수집"""
    pairs = page.eval_on_selector_all("a[href*='goodsNo=']", "els => els.map(e => [e.href, (e.innerText || '').trim()])")
    ids, names = [], {}
    for href, text in pairs:
        m = re.search(r"goodsNo=([A-Za-z0-9]+)", href)
        if not m:
            continue
        g = m.group(1)
        if g not in ids:
            ids.append(g)
        line = max(text.split("\n"), key=len).strip() if text else ""
        if len(line) > len(names.get(g, "")):
            names[g] = line[:60]
    return ids, names


def fetch_ranking(page, url):
    """403이 와도 보안 확인이 자동 통과될 수 있으므로 기다려 보고, 실패하면 메인 페이지를 거쳐 재시도"""
    last_err = None
    for attempt in range(1, RANK_RETRY + 1):
        try:
            if attempt > 1:
                log(f"랭킹 재시도 {attempt}/{RANK_RETRY} - 메인 페이지 경유")
                try:
                    page.goto(MAIN_URL, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
                except Exception as e:
                    log(f"메인 페이지 열기 실패(무시): {str(e)[:60]}")
                page.wait_for_timeout(random.randint(3000, 6000))

            resp = page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
            status = resp.status if resp else None

            ids = []
            for _ in range(15):
                page.wait_for_timeout(1000)
                ids, _ = collect_goods(page)
                if ids:
                    break
            if not ids:
                raise RuntimeError(f"HTTP {status}, 제목 '{page.title()[:30]}'")

            for _ in range(4):
                page.mouse.wheel(0, 4000)
                page.wait_for_timeout(400)
            ids, names = collect_goods(page)
            if attempt > 1:
                log(f"랭킹 재시도 {attempt}회차에 성공")
            return ids, names
        except Exception as e:
            last_err = e
            log(f"랭킹 시도 {attempt}/{RANK_RETRY} 실패: {str(e)[:80]}")
    raise RuntimeError(str(last_err)[:100])


def rank_text(r):
    return f"{r}위" if r else "권 밖"


def run_rank(page, prev):
    rank_pages = parse_rank_urls()
    log(f"[랭킹 모드] 상품 {len(GOODS)}개, 랭킹 {len(rank_pages)}개")

    rankings, rank_names, fails = {}, {}, {}
    for name, url in rank_pages:
        try:
            ids, names = fetch_ranking(page, url)
            rankings[name] = ids
            for g, n in names.items():
                rank_names.setdefault(g, n)
            log(f"랭킹 '{name}' 완료 ({len(ids)}개 상품 보임)")
        except Exception as e:
            fails[f"랭킹 '{name}'"] = str(e)[:100]
            log(f"랭킹 '{name}' 최종 실패: {str(e)[:100]}")
        time.sleep(random.uniform(1.0, 2.0))

    stock_names = {g: v.get("name", "") for g, v in load_state(STOCK_STATE_FILE)["items"].items()}
    old_items = prev["items"]

    now_items, blocks = {}, []
    rank_changed = False
    for g in GOODS:
        old = old_items.get(g, {})
        old_ranks = old.get("ranks", {})
        ranks, diffs = {}, []
        for name, _ in rank_pages:
            if name in rankings:
                lst = rankings[name]
                r = lst.index(g) + 1 if g in lst else None
                ranks[name] = r
                if g in old_items and old_ranks.get(name) != r:
                    diffs.append(f"  · {name}: {rank_text(old_ranks.get(name))} → *{rank_text(r)}*")
                    rank_changed = True
                elif g not in old_items and r:
                    diffs.append(f"  · {name}: *{rank_text(r)}*")
                    rank_changed = True
                elif ALWAYS:
                    diffs.append(f"  · {name}: {rank_text(r)}")
            else:
                ranks[name] = old_ranks.get(name)
        pname = stock_names.get(g) or old.get("name") or rank_names.get(g, "")
        now_items[g] = {"name": pname, "ranks": ranks}
        if diffs:
            title = f"{pname} ({g})" if pname else g
            blocks.append(title + "\n" + "\n".join(diffs) + f"\n  {detail_url(g)}")

    # 오류: 새로 생긴 것만 알림, 복구되면 알림
    prev_errors = prev["errors"]
    err_lines = []
    for k, msg in fails.items():
        if k not in prev_errors:
            err_lines.append(f"❗ {k} 확인 실패: {msg} (이전 순위 유지)")
    for k in prev_errors:
        if k not in fails and k.replace("랭킹 '", "").rstrip("'") in rankings:
            err_lines.append(f"✅ {k} 다시 정상 확인됨")
    if err_lines:
        blocks.append("\n".join(err_lines))

    ts = now_ts()
    if rank_changed or err_lines:
        send_slack(f"📊 [올리브영 랭킹 {ts}] 순위 변동", blocks)
    elif ALWAYS or NOTIFY_NO_CHANGE:
        in_rank = sum(1 for v in now_items.values() if any(v["ranks"].values()))
        note = f" (확인 실패 중: {', '.join(fails)})" if fails else ""
        msg = f"✅ [올리브영 랭킹 {ts}] 순위 변동 없음. 랭킹 내 상품 {in_rank}개{note}"
        if ALWAYS:
            lines = []
            for g in GOODS:
                it = now_items[g]
                rs = ", ".join(f"{n} {rank_text(r)}" for n, r in it["ranks"].items())
                lines.append(f"· {it['name'] or g}: {rs}")
            msg += "\n" + "\n".join(lines)
        post_slack(msg)
    else:
        log("변화 없음 (알림 생략)")

    return {"items": now_items, "errors": fails}


# ======================================================================
# 재고
# ======================================================================

def clean_name(title):
    t = (title or "").strip()
    t = re.sub(r"\s*[|\-–—:]\s*(올리브영|OLIVE\s*YOUNG).*$", "", t, flags=re.I)
    t = re.sub(r"^\[?(올리브영|OLIVE\s*YOUNG)\]?\s*[|\-–—:]?\s*", "", t, flags=re.I)
    return t.strip()[:60]


def get_name(page):
    try:
        og = page.evaluate("() => (document.querySelector('meta[property=\"og:title\"]') || {}).content || ''")
    except Exception:
        og = ""
    return clean_name(og or page.title())


def parse_options(text, preorders=None):
    """{옵션이름: 품절여부} 를 반환하고, preorders 에는 {옵션이름: 예약 문구}를 채운다."""
    marker = "옵션을 선택해"
    if marker in text:
        rest = text.split(marker, 1)[1]
        text = rest.split("\n", 1)[1] if "\n" in rest else ""
    text = text.split("구매수량")[0]

    src = [l.strip() for l in text.splitlines() if l.strip()]
    rows, cur = [], None
    for i, line in enumerate(src):
        next_is_price = i + 1 < len(src) and bool(PRICE_START_RE.search(src[i + 1]))
        is_pre = bool(PREORDER_RE.search(line))
        is_note = bool(PRICE_RE.search(line) or NOISE_RE.search(line))
        # 바로 다음 줄이 가격이면 '예약' 글자가 있어도 옵션 이름
        if is_pre and not PRICE_RE.search(line):
            is_note = not next_is_price
        if is_note:
            if cur is not None:
                cur["lines"].append(line)
        else:
            cur = {"name": line, "lines": []}
            rows.append(cur)

    options = {}
    if preorders is not None:
        preorders.clear()
    for r in rows:
        joined = " ".join(r["lines"])
        if not PRICE_RE.search(joined):
            continue
        options[r["name"]] = ("품절" in joined) or ("재입고" in joined)
        if preorders is not None:
            notes = [l for l in [r["name"], *r["lines"]] if PREORDER_RE.search(l)]
            if notes:
                preorders[r["name"]] = " / ".join(notes)
    return options


def find_option_header(page):
    loc = page.get_by_text("옵션을 선택해")
    for i in range(min(loc.count(), 5)):
        if loc.nth(i).is_visible():
            return loc.nth(i)
    return None


def read_options(page, preorders):
    """옵션 상품이면 ({옵션: 품절여부}, 디버그글자), 옵션 없는 상품이면 None."""
    header = find_option_header(page)
    if header is None:
        return None

    def box_text():
        box = header.locator("xpath=ancestor::*[contains(., '원')][1]")
        return box.inner_text() if box.count() else ""

    text = box_text()
    options = parse_options(text, preorders)
    if options:
        return options, text[:80]

    header.click()
    page.wait_for_timeout(700)
    text = box_text()
    options = parse_options(text, preorders)
    if options:
        return options, text[:80]

    body = page.inner_text("body")
    return parse_options(body, preorders), text[:80]


# ---------- 남은 수량 ----------
# 결과 형식: {"low": False, "n": None}  → LOW_STOCK개 이상 (충분)
#            {"low": True,  "n": 15}    → 부족 (안내에서 읽은 숫자, 못 읽었으면 None)
#            None                       → 판단 못 함

def start_watch(page):
    try:
