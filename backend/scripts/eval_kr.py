"""미국의 밤사이 공포(VIX · S&P500 충격)가 다음 날 한국 주식 변동성을 예측하는가.

eval_fng.py와 같은 틀이다: 외생변수를 GARCH **분산식**에 넣고, 표본 외 롤링 예측을
Diebold-Mariano 검정으로 비교한다.

왜 VIX인가 — FNG는 과거 가격으로 만든 지수라 GARCH에 새 정보를 주지 못했다
(docs/research/fng-variance-eval.md). VIX는 옵션 가격에 담긴 "앞으로 30일" 기대
변동성이라 성격이 다르다. VKOSPI가 더 직접적이지만 KRX 로그인 없이는 받을 수 없다.

시점 정렬 (정보 누수 방지)
- 미국 정규장은 한국 시간 다음 날 06:00(서머타임 05:00)에 끝난다.
- 그래서 미국 날짜 d의 VIX 종가 · S&P500 수익률은 한국 d+1일 장 시작(09:00) 전에 알려진다.
- 행 t(한국 날짜 t)에는 "미국 날짜 t 이하의 마지막 값"을 둔다. garch_x는 행 t를
  sigma_{t+1}^2에만 쓰므로, 한국 t+1일 변동성 예측에 그 전에 알려진 미국 정보만 들어간다.

데이터: Yahoo Finance 일봉 (^KS11, 005930.KS, ^VIX, ^GSPC), 공개 API.
실행: backend 폴더에서  python scripts/eval_kr.py   (20~30분)
결과: docs/research/kr-us-spillover-eval.md
"""
from __future__ import annotations

import math
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
from scipy.stats import chi2

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.services.garch_x import fit_garch_x  # noqa: E402
from eval_fng import DM_LAG, REFIT, WINDOW, _scale, dm_test, mse, qlike, rolling_forecast  # noqa: E402

START = "2009-01-01"
TARGETS = {"KOSPI": "^KS11", "삼성전자": "005930.KS"}

# (이름, 외생변수, 비대칭)
VARIANTS = [
    ("GARCH", [], False),
    ("GARCH+VIX", ["vix2"], False),
    ("GJR", [], True),
    ("GJR+VIX", ["vix2"], True),
    ("GJR+US충격", ["us_r2"], True),
    ("GJR+VIX+US충격", ["vix2", "us_r2"], True),
]
BASE = {False: "GARCH", True: "GJR"}

OUT = Path(__file__).resolve().parents[2] / "docs" / "research" / "kr-us-spillover-eval.md"


def _yahoo_daily(symbol: str) -> pd.DataFrame:
    p1 = int(datetime.fromisoformat(START).replace(tzinfo=timezone.utc).timestamp())
    p2 = int(time.time())
    r = httpx.get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
        params={"period1": p1, "period2": p2, "interval": "1d"},
        headers={"User-Agent": "Mozilla/5.0"}, timeout=30,
    )
    res = r.json()["chart"]["result"][0]
    tz = res["meta"]["exchangeTimezoneName"]
    q = res["indicators"]["quote"][0]
    idx = pd.to_datetime(res["timestamp"], unit="s", utc=True).tz_convert(tz).date
    df = pd.DataFrame({"high": q["high"], "low": q["low"], "close": q["close"]}, index=idx)
    df = df[~df.index.duplicated(keep="last")].dropna()
    return df[df["close"] > 0]


def load(target: str, vix: pd.DataFrame, spx: pd.DataFrame) -> pd.DataFrame:
    df = _yahoo_daily(TARGETS[target])
    df["r"] = np.log(df["close"]).diff() * 100
    df["park"] = (np.log(df["high"] / df["low"]) * 100) ** 2 / (4 * math.log(2))
    # 거래정지 · 고저가 결측일은 고저가 0이 되어 Parkinson이 0이 된다. QLIKE엔 문제없다.

    # 미국 날짜 <= 한국 날짜 t 의 마지막 값 (asof). 위 docstring의 시점 정렬 참고.
    us = pd.DataFrame({
        "vix2": vix["close"] ** 2,
        "us_r2": (np.log(spx["close"]).diff() * 100) ** 2,
    })
    us.index = pd.to_datetime(us.index)
    kr_idx = pd.to_datetime(df.index)
    aligned = us.sort_index().reindex(kr_idx, method="ffill")
    df["vix2"] = aligned["vix2"].values
    df["us_r2"] = aligned["us_r2"].values
    return df.dropna(subset=["r", "vix2", "us_r2"])


def in_sample(df: pd.DataFrame) -> list[dict]:
    y = df["r"].values
    fits = {}
    for name, cols, asym in VARIANTS:
        x = None
        if cols:
            raw = df[cols].values
            x = _scale(raw, raw.min(0), raw.max(0))
        fits[name] = (fit_garch_x(y, x, asym=asym), cols, asym)
    rows = []
    for name, (fit, cols, asym) in fits.items():
        row = {"model": name, "loglik": fit.loglik, "params": fit.params}
        if cols:
            lr = 2 * (fit.loglik - fits[BASE[asym]][0].loglik)
            row["lr"], row["p"] = lr, float(chi2.sf(max(lr, 0.0), len(cols)))
        rows.append(row)
    return rows


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    t0 = time.time()
    vix, spx = _yahoo_daily("^VIX"), _yahoo_daily("^GSPC")
    lines = [
        "# 미국의 밤사이 공포(VIX · S&P500 충격)가 다음 날 한국 주식 변동성을 예측하는가",
        "",
        f"생성: {date.today().isoformat()} · 스크립트: `backend/scripts/eval_kr.py`",
        "",
        f"- 데이터: Yahoo Finance 일봉 {START} ~. 수익률은 % 로그수익률.",
        "- 외생변수: VIX² (옵션 내재 기대분산), US충격 = S&P500 일수익률². 미국 날짜 d의 값은 "
        "한국 d+1일 장 시작 전에 알려지므로, 한국 t+1일 분산 예측에는 미국 t일까지의 값만 쓴다.",
        f"- 표본 외: {WINDOW}일 롤링 창, {REFIT}일마다 재적합. 손실 QLIKE · MSE, "
        f"Diebold-Mariano (Newey-West lag {DM_LAG}).",
        "- Δ = 모형 손실 − 기준 손실 (음수면 외생변수를 넣은 모형이 낫다). 기준은 같은 대칭성의 "
        "외생변수 없는 모형.",
        "",
    ]
    for target in TARGETS:
        df = load(target, vix, spx)
        print(f"\n=== {target}: {df.index[0]} ~ {df.index[-1]} ({len(df)}일) ===", flush=True)
        lines += [f"## {target}  ({df.index[0]} ~ {df.index[-1]}, {len(df)}거래일)", "",
                  "### 표본 내 (전체 기간 적합)", "",
                  "| 모형 | 로그우도 | LR (vs 기준) | p | 외생변수 계수 c (x는 0~1) |",
                  "|---|---:|---:|---:|---|"]
        for row in in_sample(df):
            cs = ", ".join(f"{k}={v:.3f}" for k, v in row["params"].items() if k.startswith("c"))
            lr = f"{row['lr']:.2f}" if "lr" in row else "—"
            p = f"{row['p']:.4f}" if "p" in row else "—"
            lines.append(f"| {row['model']} | {row['loglik']:.1f} | {lr} | {p} | {cs or '—'} |")
            print(f"  IS  {row['model']:<14} ll={row['loglik']:.1f} LR={lr} p={p} {cs}", flush=True)
        lines.append("")

        preds = {}
        for name, cols, asym in VARIANTS:
            ts = time.time()
            preds[name] = rolling_forecast(df, cols, asym)
            print(f"  OOS {name:<14} done ({time.time() - ts:.0f}s)", flush=True)
        mask = np.all([np.isfinite(p) for p in preds.values()], axis=0)
        r2 = (df["r"].values ** 2)[mask]
        park = df["park"].values[mask]
        lines += [f"### 표본 외 ({int(mask.sum())}거래일)", "",
                  "| 모형 | QLIKE(r²) Δ | DM p | QLIKE(Park) Δ | DM p | MSE(r²) Δ% | DM p |",
                  "|---|---:|---:|---:|---:|---:|---:|"]
        for name, cols, asym in VARIANTS:
            s2 = preds[name][mask]
            if not cols:
                lines.append(f"| {name} (기준) | QLIKE {qlike(r2, s2).mean():.4f} | | "
                             f"{np.nanmean(qlike(park, s2)):.4f} | | MSE {mse(r2, s2).mean():.2f} | |")
                continue
            b = preds[BASE[asym]][mask]
            d1, _, p1 = dm_test(qlike(r2, s2), qlike(r2, b))
            d2, _, p2 = dm_test(qlike(park, s2), qlike(park, b))
            d3, _, p3 = dm_test(mse(r2, s2), mse(r2, b))
            d3pct = 100 * d3 / mse(r2, b).mean()
            lines.append(f"| {name} | {d1:+.4f} | {p1:.4f} | {d2:+.4f} | {p2:.4f} | {d3pct:+.2f}% | {p3:.4f} |")
            print(f"  OOS {name:<14} QLIKE Δ={d1:+.4f} p={p1:.4f} | Park Δ={d2:+.4f} p={p2:.4f} | "
                  f"MSE Δ={d3pct:+.2f}% p={p3:.4f}", flush=True)
        lines.append("")

    lines.append(f"_실행 시간 {time.time() - t0:.0f}초_")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n저장: {OUT}")


if __name__ == "__main__":
    main()
