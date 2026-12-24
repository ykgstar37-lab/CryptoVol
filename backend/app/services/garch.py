import math
import time
import warnings

import numpy as np
import pandas as pd
from arch import arch_model
from scipy.stats import norm

from app.services.garch_x import fit_garch_x as fit_garch_x_mle, to_unit

warnings.filterwarnings("ignore")

MODEL_NAMES = [
    "GARCH(1,1)",
    "TGARCH",
    "GARCH+E.V",
    "HAR-GARCH",
    "HAR-TGARCH",
    "HAR-TGARCH-X",
]

_model_cache: dict[str, float] = {}

# Time-based result cache: key -> (timestamp, result)
_result_cache: dict[str, tuple[float, object]] = {}
_CACHE_TTL = 300  # 5 minutes


def _cache_get(key: str):
    if key in _result_cache:
        ts, result = _result_cache[key]
        if time.time() - ts < _CACHE_TTL:
            return result
    return None


def _cache_set(key: str, result):
    _result_cache[key] = (time.time(), result)


# HAR 구조의 주간 · 월간 실현변동성 창 (일 단위). 일간 성분은 GARCH의 eps^2 항이 맡는다.
_HAR_WEEK = 7
_HAR_MONTH = 30


def _har_frame(returns: pd.Series) -> pd.DataFrame:
    """수익률과 주간 · 월간 실현변동성(r^2의 이동평균)을 같은 행에 둔다.

    행 t의 rv_w · rv_m은 t일까지의 정보라, garch_x가 sigma_{t+1}^2에만 쓴다.
    월간 창이 차기 전 앞쪽 행은 버린다.
    """
    r = returns.dropna()
    rv = r ** 2
    return pd.DataFrame({
        "r": r,
        "rv_w": rv.rolling(_HAR_WEEK).mean(),
        "rv_m": rv.rolling(_HAR_MONTH).mean(),
    }).dropna()


def fit_garch(returns: np.ndarray) -> float:
    """GARCH(1,1) — basic conditional variance model."""
    r = returns * 100
    model = arch_model(r, vol="Garch", p=1, q=1, dist="t", rescale=False)
    res = model.fit(disp="off", show_warning=False)
    forecast = res.forecast(horizon=1)
    sigma2 = forecast.variance.values[-1, 0]
    return math.sqrt(sigma2) / 100


def fit_tgarch(returns: np.ndarray) -> float:
    """TGARCH (GJR-GARCH) — asymmetric leverage effect."""
    r = returns * 100
    model = arch_model(r, vol="Garch", p=1, o=1, q=1, dist="t", rescale=False)
    res = model.fit(disp="off", show_warning=False)
    forecast = res.forecast(horizon=1)
    sigma2 = forecast.variance.values[-1, 0]
    return math.sqrt(sigma2) / 100


def _exog_matrix(index, volume: pd.Series, fng: pd.Series) -> np.ndarray | None:
    """거래량 · FNG를 index에 맞추고 [0, 1]로 맞춘 (n, 2) 행렬. 결측이 남으면 None."""
    vol = volume.reindex(index).ffill()
    f = fng.reindex(index).ffill()
    if vol.isna().any() or f.isna().any():
        return None
    return np.column_stack([
        to_unit(vol.values, log=True),   # 거래량은 단위(상수배)에 불변이도록 로그
        to_unit(f.values),
    ])


def fit_garch_x(returns: pd.Series, volume: pd.Series, fng: pd.Series) -> float:
    """GARCH+E.V — 분산식에 외생변수(거래량, FNG)를 넣은 GARCH(1,1).

    논문 §3.1 식 그대로다:
        sigma_t^2 = a0 + a1*eps_{t-1}^2 + b1*sigma_{t-1}^2 + c·x_{t-1}
    arch 패키지는 분산식 외생변수를 받지 못해 예전에는 평균식에 넣었고, 그래서
    FNG가 sigma 예측에 거의 영향을 주지 못했다. 이제 garch_x 모듈이 직접 추정한다.
    """
    r = returns.dropna()
    exog = _exog_matrix(r.index, volume, fng)
    if exog is None or len(r) < 60:
        return 0.0
    fit = fit_garch_x_mle(r.values * 100, exog, asym=False)
    return fit.sigma_next / 100


def fit_har_garch(returns: np.ndarray) -> float:
    """HAR-GARCH — multi-scale (1,7,30) volatility structure."""
    r = returns * 100
    model = arch_model(r, vol="HARCH", lags=[1, 7, 30], dist="t", rescale=False)
    res = model.fit(disp="off", show_warning=False)
    forecast = res.forecast(horizon=1)
    sigma2 = forecast.variance.values[-1, 0]
    return math.sqrt(sigma2) / 100


def fit_har_tgarch(returns: pd.Series) -> float:
    """HAR-TGARCH — 주간 · 월간 실현변동성을 GJR-GARCH 분산식에 넣는다.

        sigma_t^2 = omega + (alpha + gamma*1[eps<0])*eps_{t-1}^2 + beta*sigma_{t-1}^2
                    + c_w*RV_w,{t-1} + c_m*RV_m,{t-1}

    일간 성분(RV_d = eps^2)은 alpha 항, 하락 비대칭은 gamma 항이 맡는다.
    예전 구현은 RV_w · RV_m을 계산만 하고 쓰지 않은 채 r^2 시계열에 GARCH를
    적합해, 결과가 "변동성"이 아니라 "r^2의 흔들림"(연 3% 안팎)이었다.
    """
    har = _har_frame(returns)
    if len(har) < 60:
        return 0.0
    exog = np.column_stack([to_unit(har["rv_w"].values), to_unit(har["rv_m"].values)])
    fit = fit_garch_x_mle(har["r"].values * 100, exog, asym=True)
    return fit.sigma_next / 100


def fit_har_tgarch_x(returns: pd.Series, volume: pd.Series, fng: pd.Series) -> float:
    """HAR-TGARCH-X — HAR-TGARCH 분산식에 외생변수(거래량, FNG)를 더한다."""
    har = _har_frame(returns)
    if len(har) < 60:
        return 0.0
    ext = _exog_matrix(har.index, volume, fng)
    if ext is None:
        return 0.0
    exog = np.column_stack([to_unit(har["rv_w"].values), to_unit(har["rv_m"].values), ext])
    fit = fit_garch_x_mle(har["r"].values * 100, exog, asym=True)
    return fit.sigma_next / 100


def predict_all(returns: pd.Series, volume: pd.Series | None = None, fng: pd.Series | None = None) -> list[dict]:
    """Run all 6 models and return predictions."""
    r_np = returns.values

    results = []
    fitters = [
        ("GARCH(1,1)", lambda: fit_garch(r_np)),
        ("TGARCH", lambda: fit_tgarch(r_np)),
        ("HAR-GARCH", lambda: fit_har_garch(r_np)),
        ("HAR-TGARCH", lambda: fit_har_tgarch(returns)),
    ]

    for name, fn in fitters:
        try:
            sigma = fn()
            ann = sigma * math.sqrt(365)
            results.append({"model": name, "sigma": round(sigma, 6), "annualized_vol": round(ann, 4), "status": "ok"})
        except Exception as e:
            results.append({"model": name, "sigma": 0.0, "annualized_vol": 0.0, "status": "error", "error": str(e)})

    # 외생변수(거래량, FNG)가 필요한 모형들
    exog_fitters = [
        ("GARCH+E.V", fit_garch_x),
        ("HAR-TGARCH-X", fit_har_tgarch_x),
    ]
    for name, fn in exog_fitters:
        try:
            sigma = fn(returns, volume, fng) if volume is not None and fng is not None else 0.0
            ann = sigma * math.sqrt(365)
            status = "ok" if sigma > 0 else "no_data"
            results.append({"model": name, "sigma": round(sigma, 6), "annualized_vol": round(ann, 4), "status": status})
        except Exception as e:
            results.append({"model": name, "sigma": 0.0, "annualized_vol": 0.0, "status": "error", "error": str(e)})

    # 논문의 전개 순서(GARCH → TGARCH → +외생변수 → HAR 계열)로 정렬한다.
    order = {name: i for i, name in enumerate(MODEL_NAMES)}
    results.sort(key=lambda r: order.get(r["model"], len(order)))

    # Cache results
    for r in results:
        _model_cache[r["model"]] = r["sigma"]

    return results


def get_cached_predictions() -> dict[str, float]:
    return _model_cache.copy()
