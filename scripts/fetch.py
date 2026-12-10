"""국토교통부 아파트 매매·전월세 실거래가를 받아 data/ 폴더에 저장합니다.

GitHub Actions가 매일 실행합니다. 필요한 것: 환경변수 MOLIT_API_KEY (Decoding 인증키)
- 처음 실행: 최근 BACKFILL_MONTHS 개월
- 이후 실행: 최근 DAILY_MONTHS 개월만 다시 받아서 덮어씀 (늦게 신고된 거래, 해제 반영)
- 전월세는 따로 기록해서, 전월세를 처음 받는 날에는 전월세만 BACKFILL_MONTHS 개월을 받습니다.

만드는 파일
- data/index.json   단지 목록 (+ 전월세 건수, 전세가율)
- data/recent.json  최근 매매
- data/rrecent.json 최근 전월세 (지역마다 RENT_RECENT_PER_REGION 건까지)
- data/c/<단지>.json 단지별 매매
- data/r/<단지>.json 단지별 전월세
"""
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev"
RENT_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptRent/getRTMSDataSvcAptRent"
BACKFILL_MONTHS = 24   # 처음에 받을 기간
DAILY_MONTHS = 3       # 매일 다시 받을 기간
KEEP_MONTHS = 36       # 매매 보관 기간 (이보다 오래된 건 삭제)
RENT_KEEP_MONTHS = 24  # 전월세 보관 기간 (전월세는 건수가 많아서 조금 짧게)
RECENT_DAYS = 45       # '새 거래' 목록에 보여줄 기간
RENT_RECENT_PER_REGION = 600  # 최근 전월세 목록에 지역마다 넣을 최대 건수

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
RAW = DATA / "raw"
RRAW = DATA / "rraw"
KST = dt.timezone(dt.timedelta(hours=9))
AUTH_CODES = ("30", "31", "32", "20", "22", "SERVICE_KEY_IS_NOT_REGISTERED_ERROR")


def months_back(n, today):
    y, m = today.year, today.month
    out = []
    for _ in range(n):
        out.append(f"{y}{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out


def text(item, tag):
    el = item.find(tag)
    return (el.text or "").strip() if el is not None and el.text else ""


def to_int(s, default=0):
    try:
        return int(str(s).replace(",", "").strip())
    except ValueError:
        return default


def call_api(url, key, code, ym, page):
    q = urllib.parse.urlencode({
        "serviceKey": key, "LAWD_CD": code, "DEAL_YMD": ym,
        "pageNo": page, "numOfRows": 1000,
    })
    last = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(f"{url}?{q}", timeout=60) as r:
                return r.read()
        except Exception as e:  # 네트워크 오류는 잠시 쉬고 다시
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"API 호출 실패 {code} {ym}: {last}")


def parse(xml_bytes):
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        body = xml_bytes[:300].decode("utf-8", "replace")
        if "SERVICE_KEY" in body or "Unauthorized" in body or "인증" in body:
            raise ApiError("30", body)
        raise ApiError("parse", body)
    code = text(root, ".//resultCode") or text(root, ".//returnReasonCode")
    msg = text(root, ".//resultMsg") or text(root, ".//returnAuthMsg") or text(root, ".//errMsg")
    if code not in ("", "00", "000"):
        raise ApiError(code, msg)
    total = to_int(text(root, ".//totalCount"), 0)
    return root.findall(".//items/item"), total


class ApiError(Exception):
    def __init__(self, code, msg):
        super().__init__(f"{code} {msg}")
        self.code, self.msg = code, msg

    def is_auth(self):
        return self.code in AUTH_CODES or "SERVICE_KEY" in str(self.msg)


def fallback_id(sgg, umd, jibun, name):
    return "h" + hashlib.md5(f"{sgg}|{umd}|{jibun}|{name}".encode()).hexdigest()[:10]


def normalize(item, label):
    y, m, d = text(item, "dealYear"), text(item, "dealMonth"), text(item, "dealDay")
    name = text(item, "aptNm")
    umd = text(item, "umdNm")
    jibun = text(item, "jibun")
    sgg = text(item, "sggCd")
    seq = text(item, "aptSeq")
    if not seq:
        seq = fallback_id(sgg, umd, jibun, name)
    return {
        "k": seq.replace("/", "-"),
        "n": name,
        "r": label,
        "u": umd,
        "j": jibun,
        "d": f"{y}-{to_int(m):02d}-{to_int(d):02d}",
        "a": to_int(text(item, "dealAmount")),
        "ar": round(float(text(item, "excluUseAr") or 0), 2),
        "f": to_int(text(item, "floor")),
        "dong": text(item, "aptDong"),
        "by": to_int(text(item, "buildYear")),
        "c": 1 if text(item, "cdealType") else 0,          # 계약 해제
        "g": 1 if "직거래" in text(item, "dealingGbn") else 0,  # 직거래
    }


def normalize_rent(item, label):
    y, m, d = text(item, "dealYear"), text(item, "dealMonth"), text(item, "dealDay")
    ct = text(item, "contractType")
    return {
        "q": text(item, "aptSeq").replace("/", "-"),  # 없으면 매매 단지와 주소로 맞춥니다
        "s": text(item, "sggCd"),
        "n": text(item, "aptNm"),
        "u": text(item, "umdNm"),
        "j": text(item, "jibun"),
        "d": f"{y}-{to_int(m):02d}-{to_int(d):02d}",
        "dep": to_int(text(item, "deposit")),                 # 보증금 (만원)
        "mr": to_int(text(item, "monthlyRent")),               # 월세 (만원), 0이면 전세
        "ar": round(float(text(item, "excluUseAr") or 0), 2),
        "f": to_int(text(item, "floor")),
        "by": to_int(text(item, "buildYear")),
        "ct": 1 if "신규" in ct else 2 if "갱신" in ct else 0,  # 신규 / 갱신
        "rr": 1 if "사용" in text(item, "useRRRight") else 0,   # 갱신요구권 사용
        "pd": to_int(text(item, "preDeposit")),               # 종전 보증금
        "pm": to_int(text(item, "preMonthlyRent")),            # 종전 월세
    }


def fetch_month(url, norm, key, code, label, ym):
    rows, page = [], 1
    while True:
        items, total = parse(call_api(url, key, code, ym, page))
        rows += [norm(i, label) for i in items]
        if len(rows) >= total or not items:
            return rows
        page += 1
        time.sleep(0.3)


def collect(key, regions, months, kind):
    url, norm, folder, name = (URL, normalize, RAW, "매매") if kind == "trade" else (RENT_URL, normalize_rent, RRAW, "전월세")
    calls = 0
    for reg in regions:
        for ym in months:
            try:
                rows = fetch_month(url, norm, key, reg["code"], reg["label"], ym)
            except ApiError as e:
                if e.is_auth():
                    if kind == "trade":
                        sys.exit(f"인증키 문제로 중단합니다: {e}. GitHub Settings > Secrets의 MOLIT_API_KEY를 확인하세요.")
                    # 전월세 API가 아직 승인 전이어도 매매는 계속 업데이트되게 합니다
                    print(f"!! 전월세 API 인증 문제로 전월세는 건너뜁니다: {e}")
                    print("   공공데이터포털에서 '국토교통부_아파트 전월세 실거래가 자료' 활용신청이 승인됐는지 확인하세요.")
                    return False
                print(f"  건너뜀 {name} {reg['code']} {ym}: {e}")
                continue
            calls += 1
            out = folder / reg["code"] / f"{ym}.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(rows, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            if rows:
                print(f"  {name} {reg['label']} {reg['code']} {ym}: {len(rows)}건")
            time.sleep(0.2)
    print(f"{name} API 조회 {calls}회 완료")
    return True


def nkey(s):
    return re.sub(r"[\s()（）\-·.,]", "", s or "").lower()


def mean(v):
    return sum(v) / len(v) if v else 0


def ratio_for(sales, jeonse, today):
    """전세가율(%) = 최근 전세 평균 보증금 / 최근 매매 평균가.
    sales, jeonse: [(날짜, 금액)] 같은 단지·같은 면적.
    전세는 최근 3개월(없으면 6개월), 매매는 최근 3개월(없으면 6개월, 12개월) 평균."""
    def win(rows, spans):
        for s in spans:
            cut = (today - dt.timedelta(days=s)).isoformat()
            v = [a for d, a in rows if d >= cut]
            if v:
                return v
        return []
    j = win(jeonse, (91, 182))
    s = win(sales, (91, 182, 365))
    if not j or not s:
        return 0
    return round(mean(j) / mean(s) * 100, 1)


def sale_ref(sales, today):
    """전세 한 건의 전세가율을 계산할 때 쓰는 기준 매매가: 최근 6개월(없으면 12개월) 평균"""
    for s in (182, 365):
        cut = (today - dt.timedelta(days=s)).isoformat()
        v = [a for d, a in sales if d >= cut]
        if v:
            return mean(v)
    return 0


def dump(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def build(today, regions):
    keep = set(months_back(KEEP_MONTHS, today))
    rkeep = set(months_back(RENT_KEEP_MONTHS, today))
    labels = {r["code"]: r["label"] for r in regions}

    # 1) 매매
    trades, seen = [], set()
    for f in sorted(RAW.glob("*/*.json")):
        if f.stem not in keep or f.parent.name not in labels:
            f.unlink()
            continue
        for t in json.loads(f.read_text(encoding="utf-8")):
            t["r"] = labels[f.parent.name]
            sig = (t["k"], t["d"], t["a"], t["ar"], t["f"], t["dong"], t["c"])
            if sig in seen:
                continue
            seen.add(sig)
            t["_code"] = f.parent.name
            trades.append(t)

    # 전월세를 매매 단지에 맞추기 위한 주소 목록 (지역코드 + 동 + 지번, 안 되면 동 + 단지명)
    by_addr, by_name, known = {}, {}, set()
    for t in trades:
        known.add(t["k"])
        if t["j"]:
            by_addr.setdefault((t["_code"], t["u"], t["j"]), t["k"])
        by_name.setdefault((t["_code"], t["u"], nkey(t["n"])), t["k"])

    # 2) 전월세
    rents, rseen, matched = [], set(), 0
    for f in sorted(RRAW.glob("*/*.json")):
        if f.stem not in rkeep or f.parent.name not in labels:
            f.unlink()
            continue
        code = f.parent.name
        for r in json.loads(f.read_text(encoding="utf-8")):
            k = r.get("q") if r.get("q") in known else None
            k = k or by_addr.get((code, r["u"], r["j"])) or by_name.get((code, r["u"], nkey(r["n"])))
            if k:
                matched += 1
            else:
                k = r.get("q") or fallback_id(r.get("s") or code, r["u"], r["j"], r["n"])
            r["k"], r["r"] = k, labels[code]
            sig = (k, r["d"], r["dep"], r["mr"], r["ar"], r["f"], r["ct"], r["pd"], r["pm"])
            if sig in rseen:
                continue
            rseen.add(sig)
            rents.append(r)

    by_cx, by_rcx = {}, {}
    for t in trades:
        by_cx.setdefault(t["k"], []).append(t)
    for r in rents:
        by_rcx.setdefault(r["k"], []).append(r)

    cdir, rdir = DATA / "c", DATA / "r"
    cdir.mkdir(parents=True, exist_ok=True)
    rdir.mkdir(parents=True, exist_ok=True)
    index, recent, rrecent = [], [], {}
    cutoff = (today - dt.timedelta(days=RECENT_DAYS)).isoformat()

    for k in list(by_cx) + [k for k in by_rcx if k not in by_cx]:
        ts = by_cx.get(k, [])
        rs = by_rcx.get(k, [])
        ts.sort(key=lambda t: (t["d"], t["a"]))
        rs.sort(key=lambda r: (r["d"], r["dep"], r["mr"]))

        # 매매 (예전과 같은 모양)
        top = {}
        for t in ts:
            if not t["c"]:
                top[round(t["ar"])] = max(top.get(round(t["ar"]), 0), t["a"])
        best = {}
        rows = []
        for t in ts:
            key = round(t["ar"])
            hi = 0
            if not t["c"]:
                if key in best and t["a"] > best[key]:
                    hi = 1
                best[key] = max(best.get(key, 0), t["a"])
            rows.append([t["d"], t["a"], t["ar"], t["f"], t["dong"], t["c"], t["g"], hi])
            if t["d"] >= cutoff:
                recent.append([k, t["n"], t["r"], t["u"], t["d"], t["a"], t["ar"], t["f"], t["c"], t["g"], hi, top.get(key, 0)])
        rows.reverse()

        # 면적별 매매·전세 목록 (전세가율 계산용)
        sales_by, jeonse_by = {}, {}
        for t in ts:
            if not t["c"]:
                sales_by.setdefault(round(t["ar"]), []).append((t["d"], t["a"]))
        for r in rs:
            if r["mr"] == 0 and r["dep"] > 0:
                jeonse_by.setdefault(round(r["ar"]), []).append((r["d"], r["dep"]))
        refs = {a: sale_ref(v, today) for a, v in sales_by.items()}

        # 전월세: [계약일, 보증금, 월세, 면적, 층, 신규1/갱신2, 갱신권, 종전보증금, 종전월세]
        rrows = [[r["d"], r["dep"], r["mr"], r["ar"], r["f"], r["ct"], r["rr"], r["pd"], r["pm"]] for r in rs]
        rrows.reverse()
        for r in rs:
            if r["d"] >= cutoff:
                ref = refs.get(round(r["ar"]), 0)
                pct = round(r["dep"] / ref * 100, 1) if r["mr"] == 0 and ref else 0
                rrecent.setdefault(r["r"], []).append(
                    [k, r["n"], r["r"], r["u"], r["d"], r["dep"], r["mr"], r["ar"], r["f"], r["ct"], r["rr"], r["pd"], r["pm"], pct])

        last = ts[-1] if ts else rs[-1]
        info = {"id": k, "n": last["n"], "r": last["r"], "u": last["u"], "j": last["j"], "by": last["by"] or (rs[-1]["by"] if rs else 0), "t": rows}
        dump(cdir / f"{k}.json", info)
        if rs:
            dump(rdir / f"{k}.json", {"id": k, "rt": rrows})

        # 대표 면적(매매가 가장 많은 면적, 매매가 없으면 전월세가 가장 많은 면적)의 전세가율
        cnt = {}
        for t in (ts or rs):
            cnt[round(t["ar"])] = cnt.get(round(t["ar"]), 0) + 1
        main_ar = max(cnt, key=lambda a: (cnt[a], a)) if cnt else 0
        pct = ratio_for(sales_by.get(main_ar, []), jeonse_by.get(main_ar, []), today)
        if ts:
            valid = [t for t in ts if not t["c"]] or ts
            lt = valid[-1]
            index.append([k, last["n"], last["r"], last["u"], len(ts), lt["d"], lt["a"], lt["ar"], len(rs), pct, main_ar])
        else:
            lr = rs[-1]
            index.append([k, last["n"], last["r"], last["u"], 0, lr["d"], 0, lr["ar"], len(rs), pct, main_ar])

    for folder, names in ((cdir, set(by_cx) | set(by_rcx)), (rdir, set(by_rcx))):
        alive = {f"{k}.json" for k in names}
        for f in folder.glob("*.json"):
            if f.name not in alive:
                f.unlink()

    index.sort(key=lambda r: (-r[4], -r[8]))
    recent.sort(key=lambda r: (r[4], r[5]), reverse=True)
    rr = []
    for lst in rrecent.values():
        lst.sort(key=lambda r: (r[4], r[5]), reverse=True)
        rr += lst[:RENT_RECENT_PER_REGION]
    rr.sort(key=lambda r: (r[4], r[5]), reverse=True)
    now = dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    dump(DATA / "index.json", {"updated": now, "c": index})
    dump(DATA / "recent.json", {"updated": now, "t": recent[:3000]})
    dump(DATA / "rrecent.json", {"updated": now, "t": rr})
    print(f"단지 {len(index)}곳, 매매 {len(trades)}건, 최근 {RECENT_DAYS}일 {len(recent)}건 저장")
    if rents:
        print(f"전월세 {len(rents)}건 (매매 단지와 맞춘 것 {matched}건), 최근 {RECENT_DAYS}일 목록 {len(rr)}건 저장")


def main():
    key = os.environ.get("MOLIT_API_KEY", "").strip()
    if not key:
        sys.exit("MOLIT_API_KEY가 없습니다. GitHub Settings > Secrets and variables > Actions에 등록하세요.")
    regions = json.loads((Path(__file__).parent / "regions.json").read_text(encoding="utf-8"))
    today = dt.datetime.now(KST).date()
    n = to_int(os.environ.get("MONTHS", "0"))
    tn = n if n > 0 else (DAILY_MONTHS if (DATA / "index.json").exists() else BACKFILL_MONTHS)
    rn = n if n > 0 else (DAILY_MONTHS if any(RRAW.glob("*/*.json")) else BACKFILL_MONTHS)
    rn = min(rn, RENT_KEEP_MONTHS)
    months = months_back(tn, today)
    print(f"매매: {len(regions)}개 지역 x {tn}개월 조회 ({months[-1]}~{months[0]})")
    collect(key, regions, months, "trade")
    rmonths = months_back(rn, today)
    print(f"전월세: {len(regions)}개 지역 x {rn}개월 조회 ({rmonths[-1]}~{rmonths[0]})")
    collect(key, regions, rmonths, "rent")
    build(today, regions)


if __name__ == "__main__":
    main()
