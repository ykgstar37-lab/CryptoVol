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


def _compute_har_features(returns: pd.Series) -> pd.DataFrame:
    """Compute HAR realized volatility features: daily, weekly, monthly."""
    rv = returns ** 2
    df = pd.DataFrame({"rv": rv})
    df["rv_d"] = rv
    df["rv_w"] = rv.rolling(7).mean()
    df["rv_m"] = rv.rolling(30).mean()
    df["neg"] = (returns < 0).astype(float) * rv
    df["sigma_lag"] = rv.rolling(5).mean().shift(1)
    return df.dropna()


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


# HAR 계열은 수익률이 아니라 실현변동성(rv_d, std~0.0016)에 적합한다.
# 관례대로 ×100만 하면 std가 0.16이라 MLE 옵티마이저가 반복 한계에 걸려
# 수렴하지 못한다(convergence_flag=9). ×1000이면 std~1.6으로 수렴한다.
_HAR_SCALE = 1000


def fit_har_tgarch(returns: pd.Series) -> float:
    """HAR-TGARCH — HAR features + asymmetric GARCH."""
    har = _compute_har_features(returns)
    if len(har) < 60:
        return 0.0

    r = (har["rv_d"] * _HAR_SCALE).values
    model = arch_model(r, vol="Garch", p=1, o=1, q=1, dist="t", rescale=False)
    res = model.fit(disp="off", show_warning=False)
    forecast = res.forecast(horizon=1)
    sigma2 = forecast.variance.values[-1, 0]
    return math.sqrt(sigma2) / _HAR_SCALE


def fit_har_tgarch_x(returns: pd.Series, volume: pd.Series, fng: pd.Series) -> float:
    """HAR-TGARCH-X — HAR-TGARCH의 분산식에 외생변수(거래량, FNG)를 넣는다."""
    har = _compute_har_features(returns)
    if len(har) < 60:
        return 0.0
    exog = _exog_matrix(har.index, volume, fng)
    if exog is None:
        return 0.0
    fit = fit_garch_x_mle(har["rv_d"].values * _HAR_SCALE, exog, asym=True)
    return fit.sigma_next / _HAR_SCALE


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
