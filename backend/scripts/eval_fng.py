"""공포탐욕지수(FNG)가 변동성 예측을 개선하는지 검증한다.

질문: FNG를 GARCH의 **분산식**에 넣으면, 넣지 않은 모형보다 다음 날 변동성을
더 잘 맞히는가?

데이터
- 가격 · 거래량: Binance 일봉 (BTCUSDT, ETHUSDT, SOLUSDT), 공개 API
- FNG: alternative.me 전체 이력 (2018-02 시작)
  서비스가 쓰는 CoinGecko 무료 API는 365일까지만 줘서 검정력이 부족하다.

방법
1. 표본 내: 전체 기간 적합 → 계수 c와 우도비(LR) 검정 (외생변수 없는 같은 모형 대비)
2. 표본 외: 길이 WINDOW 롤링 창으로 REFIT일마다 다시 적합하고, 그 사이에는 모수를
   고정한 채 하루씩 앞으로 예측한다. 손실은 QLIKE(변동성 예측 비교의 표준)와 MSE,
   비교는 Diebold-Mariano 검정(Newey-West 분산).
   변동성 실측치(proxy)는 r^2와 Parkinson 고저 범위 두 가지로 본다.

모든 외생변수는 하루 늦춘 값(x_{t-1})만 쓴다 — 그날의 정보가 새어 들어가지 않는다.

실행: backend 폴더에서  python scripts/eval_fng.py  (몇 분 걸린다)
결과는 표준출력과 docs/research/fng-variance-eval.md 에 남는다.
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
from scipy.stats import chi2, norm

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.garch_x import filter_variance, fit_garch_x  # noqa: E402

SYMBOLS = {"BTC": "BTCUSDT", "ETH": "ETHUSDT", "SOL": "SOLUSDT"}
START = "2018-02-01"
WINDOW = 500   # 롤링 적합 창 (거래일, 코인은 매일)
REFIT = 5      # 며칠마다 다시 적합할지
DM_LAG = 5

# (이름, 외생변수 목록, 비대칭 여부)
VARIANTS = [
    ("GARCH", [], False),
    ("GARCH+FNG", ["fng"], False),
    ("GARCH+|FNG-50|", ["fng_ext"], False),
    ("GARCH+Vol", ["vol"], False),
    ("GARCH+Vol+FNG", ["vol", "fng"], False),
    ("GJR", [], True),
    ("GJR+FNG", ["fng"], True),
]
BASE = {False: "GARCH", True: "GJR"}

OUT = Path(__file__).resolve().parents[2] / "docs" / "research" / "fng-variance-eval.md"


# ---------------------------------------------------------------- 데이터
def _binance_daily(pair: str) -> pd.DataFrame:
    url = "https://api.binance.com/api/v3/klines"
    start = int(datetime.fromisoformat(START).replace(tzinfo=timezone.utc).timestamp() * 1000)
    rows = []
    with httpx.Client(timeout=30) as c:
        while True:
            batch = c.get(url, params={"symbol": pair, "interval": "1d",
                                       "startTime": start, "limit": 1000}).json()
            if not batch:
                break
            rows += batch
            start = batch[-1][0] + 86_400_000
            if len(batch) < 1000:
                break
    df = pd.DataFrame(rows).iloc[:, [0, 2, 3, 4, 7]]
    df.columns = ["t", "high", "low", "close", "qvol"]
    df["date"] = pd.to_datetime(df["t"], unit="ms", utc=True).dt.date
    df = df.set_index("date").drop(columns="t").astype(float)
    return df.iloc[:-1]  # 진행 중인 오늘 봉 제외


def _fng_history() -> pd.Series:
    data = httpx.get("https://api.alternative.me/fng/", params={"limit": 0}, timeout=30).json()
    s = {datetime.fromtimestamp(int(d["timestamp"]), tz=timezone.utc).date(): int(d["value"])
         for d in data["data"]}
    return pd.Series(s).sort_index().astype(float)


def load(symbol: str, fng: pd.Series) -> pd.DataFrame:
    px = _binance_daily(SYMBOLS[symbol])
    df = px.join(fng.rename("fng"), how="left")
    df["fng"] = df["fng"].ffill()
    df["r"] = np.log(df["close"]).diff() * 100           # % 로그수익률
    df["park"] = (np.log(df["high"] / df["low"]) * 100) ** 2 / (4 * math.log(2))
    df["fng_ext"] = (df["fng"] - 50).abs()
    df["vol"] = np.log(df["qvol"])
    return df.dropna(subset=["r", "fng", "vol"])


# ---------------------------------------------------------------- 적합 · 예측
def _scale(x: np.ndarray, lo: np.ndarray, hi: np.ndarray) -> np.ndarray:
    span = np.where(hi - lo > 0, hi - lo, 1.0)
    return (x - lo) / span


def in_sample(df: pd.DataFrame) -> list[dict]:
    y = df["r"].values
    fits = {}
    for name, cols, asym in VARIANTS:
        x = None
        if cols:
            raw = df[cols].values
            x = _scale(raw, raw.min(0), raw.max(0))
        fits[name] = (fit_garch_x(y, x, asym=asym), cols, asym)
    out = []
    for name, (fit, cols, asym) in fits.items():
        row = {"model": name, "loglik": fit.loglik, "params": fit.params}
        if cols:
            base = fits[BASE[asym]][0]
            lr = 2 * (fit.loglik - base.loglik)
            row["lr"] = lr
            row["p"] = float(chi2.sf(max(lr, 0.0), len(cols)))
        out.append(row)
    return out


def rolling_forecast(df: pd.DataFrame, cols: list[str], asym: bool) -> np.ndarray:
    """t = WINDOW..n-1 각각의 sigma_t^2 예측 (t-1일까지의 정보만 사용)."""
    y = df["r"].values
    raw = df[cols].values if cols else None
    n = len(y)
    preds = np.full(n, np.nan)
    for start in range(WINDOW, n, REFIT):
        lo_i = start - WINDOW
        x = None
        lo = hi = None
        if cols:
            win = raw[lo_i:start]
            lo, hi = win.min(0), win.max(0)
            x = _scale(win, lo, hi)
        fit = fit_garch_x(y[lo_i:start], x, asym=asym)
        stop = min(start + REFIT, n)
        # 모수를 고정하고 stop-1까지 관측을 넣어 분산을 갱신한다.
        # path[j]는 y[lo_i + j]의 분산 예측이다 (마지막 원소 = y[stop-1]).
        xs = _scale(raw[lo_i:stop - 1], lo, hi) if cols else None
        path = filter_variance(y[lo_i:stop - 1], xs, fit.params, asym=asym)
        preds[start:stop] = path[WINDOW:WINDOW + (stop - start)]
    return preds


# ---------------------------------------------------------------- 손실 · 검정
def qlike(proxy, s2):
    return np.log(s2) + proxy / s2


def mse(proxy, s2):
    return (proxy - s2) ** 2


def dm_test(loss_a, loss_b, lag=DM_LAG):
    """H0: 두 예측의 기대손실이 같다. d = a - b가 음수면 a가 낫다."""
    d = loss_a - loss_b
    d = d[np.isfinite(d)]
    n = len(d)
    dc = d - d.mean()
    gamma0 = dc @ dc / n
    lrv = gamma0 + 2 * sum((1 - k / (lag + 1)) * (dc[k:] @ dc[:-k] / n) for k in range(1, lag + 1))
    stat = d.mean() / math.sqrt(lrv / n)
    return float(d.mean()), float(stat), float(2 * norm.sf(abs(stat)))


# ---------------------------------------------------------------- 실행
def main():
    sys.stdout.reconfigure(encoding="utf-8")  # Windows cp949 콘솔에서도 출력되게
    t0 = time.time()
    fng = _fng_history()
    lines = [
        "# FNG를 분산식에 넣으면 변동성 예측이 나아지는가",
        "",
        f"생성: {date.today().isoformat()} · 스크립트: `backend/scripts/eval_fng.py`",
        "",
        f"- 데이터: Binance 일봉 {START} ~, alternative.me FNG. 수익률은 % 로그수익률.",
        f"- 표본 외: {WINDOW}일 롤링 창, {REFIT}일마다 재적합, 외생변수는 하루 늦춘 값.",
        "- 손실: QLIKE = log σ² + proxy/σ² (작을수록 좋음), MSE. proxy는 r²와 Parkinson 고저 범위.",
        f"- DM: Diebold-Mariano, Newey-West lag {DM_LAG}. Δ = 모형 손실 − 기준 손실 "
        "(음수면 FNG 등을 넣은 모형이 낫다). 기준은 같은 대칭성의 외생변수 없는 모형.",
        "",
    ]

    for sym in SYMBOLS:
        df = load(sym, fng)
        print(f"\n=== {sym}: {df.index[0]} ~ {df.index[-1]} ({len(df)}일) ===", flush=True)
        lines += [f"## {sym}  ({df.index[0]} ~ {df.index[-1]}, {len(df)}일)", ""]

        # 표본 내
        lines += ["### 표본 내 (전체 기간 적합)", "",
                  "| 모형 | 로그우도 | LR (vs 기준) | p | 외생변수 계수 c (x는 0~1) |",
                  "|---|---:|---:|---:|---|"]
        for row in in_sample(df):
            cs = ", ".join(f"{k}={v:.3f}" for k, v in row["params"].items() if k.startswith("c"))
            lr = f"{row['lr']:.2f}" if "lr" in row else "—"
            p = f"{row['p']:.3f}" if "p" in row else "—"
            lines.append(f"| {row['model']} | {row['loglik']:.1f} | {lr} | {p} | {cs or '—'} |")
            print(f"  IS  {row['model']:<16} ll={row['loglik']:.1f} LR={lr} p={p} {cs}", flush=True)
        lines.append("")

        # 표본 외
        preds = {}
        for name, cols, asym in VARIANTS:
            ts = time.time()
            preds[name] = rolling_forecast(df, cols, asym)
            print(f"  OOS {name:<16} done ({time.time() - ts:.0f}s)", flush=True)
        mask = np.all([np.isfinite(p) for p in preds.values()], axis=0)
        r2 = (df["r"].values ** 2)[mask]
        park = df["park"].values[mask]
        n_oos = int(mask.sum())

        lines += [f"### 표본 외 ({n_oos}일)", "",
                  "| 모형 | QLIKE(r²) Δ | DM p | QLIKE(Park) Δ | DM p | MSE(r²) Δ% | DM p |",
                  "|---|---:|---:|---:|---:|---:|---:|"]
        for name, cols, asym in VARIANTS:
            s2 = preds[name][mask]
            if not cols:
                lines.append(f"| {name} (기준) | QLIKE {qlike(r2, s2).mean():.4f} | | "
                             f"{qlike(park, s2).mean():.4f} | | MSE {mse(r2, s2).mean():.1f} | |")
                continue
            b = preds[BASE[asym]][mask]
            d1, _, p1 = dm_test(qlike(r2, s2), qlike(r2, b))
            d2, _, p2 = dm_test(qlike(park, s2), qlike(park, b))
            d3, _, p3 = dm_test(mse(r2, s2), mse(r2, b))
            d3pct = 100 * d3 / mse(r2, b).mean()
            lines.append(f"| {name} | {d1:+.4f} | {p1:.3f} | {d2:+.4f} | {p2:.3f} | {d3pct:+.2f}% | {p3:.3f} |")
            print(f"  OOS {name:<16} QLIKE Δ={d1:+.4f} p={p1:.3f} | Park Δ={d2:+.4f} p={p2:.3f} | "
                  f"MSE Δ={d3pct:+.2f}% p={p3:.3f}", flush=True)
        lines.append("")

    lines.append(f"_실행 시간 {time.time() - t0:.0f}초_")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n저장: {OUT}")


if __name__ == "__main__":
    main()
