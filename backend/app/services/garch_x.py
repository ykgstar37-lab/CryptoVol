"""분산식에 외생변수를 넣는 GARCH-X / GJR-GARCH-X 최대우도 추정.

논문 §3.1의 식을 그대로 구현한다.

    r_t      = mu + eps_t,            eps_t = sigma_t * z_t,  z_t ~ 표준화 Student-t(nu)
    sigma_t^2 = omega + (alpha + gamma * 1[eps_{t-1} < 0]) * eps_{t-1}^2
                + beta * sigma_{t-1}^2 + sum_k c_k * x_{k,t-1}

arch 패키지의 표준 변동성 프로세스는 분산식 외생변수를 받지 못해서, 예전 구현은
외생변수를 평균식(mean="LS")에 넣었다. 그러면 거래량 · FNG가 sigma 예측에 거의
영향을 주지 못한다. 이 모듈이 그 자리를 대신한다.

설계 메모
- 외생변수는 창(window) 안에서 [0, 1]로 맞춘다. 그러면 sigma^2 > 0 조건이
  "omega + c·v >= 하한, v는 [0,1]^k의 모든 꼭짓점"이라는 선형 제약으로 정확히
  표현돼, c의 부호를 미리 정하지 않고도 SLSQP로 풀 수 있다.
- 주어진 eps에서 sigma^2 재귀는 sigma^2에 대해 선형이라 scipy.signal.lfilter
  한 번으로 계산한다 (파이썬 루프 없음). 롤링 검증에서 수천 번 적합해도 빠르다.
- y는 내부에서 표준편차로 나눠 적합한다. 로그우도는 원래 단위로 되돌려 보고한다.
- x_{t-1}을 쓰므로 sigma_t 예측에 그날의 외생변수가 새어 들어가지 않는다.
"""
from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field

import numpy as np
from scipy.optimize import minimize
from scipy.signal import lfilter
from scipy.special import gammaln

_PERSIST_MAX = 0.999
_VAR_FLOOR = 1e-6  # 표준화된 단위에서 sigma^2 하한


@dataclass
class GarchXFit:
    sigma_next: float          # 다음 시점 조건부 표준편차 (입력 y의 단위)
    loglik: float              # 원래 단위 로그우도
    nobs: int
    params: dict = field(default_factory=dict)
    converged: bool = True
    sigma_path: np.ndarray | None = None  # 표본 내 sigma_t (입력 y의 단위)


def to_unit(col, log: bool = False) -> np.ndarray:
    """외생변수를 [0, 1]로 맞춘다. log=True면 양수일 때 먼저 로그를 취한다.

    거래량처럼 단위가 큰 변수는 log=True로 넘기면 단위(상수배)에 불변이다.
    값이 모두 같으면 정보가 없으므로 0으로 둔다.
    """
    col = np.asarray(col, dtype=float)
    if log and np.all(col > 0):
        col = np.log(col)
    lo, hi = np.nanmin(col), np.nanmax(col)
    if not np.isfinite(lo) or hi - lo <= 0:
        return np.zeros_like(col)
    return (col - lo) / (hi - lo)


def _backcast(resid: np.ndarray) -> float:
    """초기 분산 sigma_0^2. arch 패키지와 같은 방식(앞 75개에 0.94^i 가중)이다.

    표본분산을 쓰면 같은 모수에서도 로그우도가 arch와 1~2 차이 나서, arch로
    적합한 다른 모형과 로그우도를 비교할 수 없다.
    """
    tau = min(75, len(resid))
    w = 0.94 ** np.arange(tau)
    w = w / w.sum()
    return float(np.sum(resid[:tau] ** 2 * w))


def _unpack(theta: np.ndarray, asym: bool, k: int):
    i = 0
    mu = theta[i]; i += 1
    omega = theta[i]; i += 1
    alpha = theta[i]; i += 1
    gamma = 0.0
    if asym:
        gamma = theta[i]; i += 1
    beta = theta[i]; i += 1
    c = theta[i:i + k]; i += k
    nu = theta[i]
    return mu, omega, alpha, gamma, beta, c, nu


def _variance_path(eps, x, omega, alpha, gamma, beta, c, s0):
    """sigma_t^2 (t = 0..n)를 돌려준다. 마지막 원소가 다음 시점 예측이다."""
    n = len(eps)
    shock = (alpha + gamma * (eps < 0)) * eps ** 2
    if x is not None and len(c):
        shock = shock + x @ c
    drive = omega + shock  # drive[t]가 sigma_{t+1}^2에 들어간다
    out = np.empty(n + 1)
    out[0] = s0
    out[1:], _ = lfilter([1.0], [1.0, -beta], drive, zi=[beta * s0])
    return out


def _neg_loglik(theta, y, x, asym, k, s0):
    mu, omega, alpha, gamma, beta, c, nu = _unpack(theta, asym, k)
    eps = y - mu
    s2 = _variance_path(eps, x, omega, alpha, gamma, beta, c, s0)[:-1]
    if not np.all(np.isfinite(s2)):
        return 1e10
    s2 = np.maximum(s2, _VAR_FLOOR)
    const = gammaln((nu + 1) / 2) - gammaln(nu / 2) - 0.5 * math.log(math.pi * (nu - 2))
    ll = const - 0.5 * np.log(s2) - (nu + 1) / 2 * np.log1p(eps ** 2 / (s2 * (nu - 2)))
    total = ll.sum()
    return -total if np.isfinite(total) else 1e10


def filter_variance(y, exog, params: dict, asym: bool = False) -> np.ndarray:
    """주어진 모수(원래 단위)로 sigma_t^2 (t = 0..n)를 계산한다. 마지막이 다음 시점 예측.

    롤링 검증에서 며칠마다 한 번만 적합하고, 그 사이에는 모수를 고정한 채
    새 관측으로 분산만 갱신할 때 쓴다.
    """
    y = np.asarray(y, dtype=float)
    k = sum(1 for key in params if key.startswith("c"))
    x = None
    if k:
        x = np.asarray(exog, dtype=float)
        if x.ndim == 1:
            x = x[:, None]
    c = np.array([params[f"c{j}"] for j in range(k)])
    eps = y - params["mu"]
    s0 = _backcast(eps)
    path = _variance_path(eps, x, params["omega"], params["alpha"],
                          params.get("gamma", 0.0) if asym else 0.0, params["beta"], c, s0)
    return np.maximum(path, _VAR_FLOOR * float(np.var(y)))


def fit_garch_x(
    y,
    exog=None,
    asym: bool = False,
    return_path: bool = False,
) -> GarchXFit:
    """(GJR-)GARCH-X를 적합하고 다음 시점 sigma를 예측한다.

    y    : 1차원 관측치 (예: 수익률 × 100)
    exog : (n, k) 외생변수. 이미 [0, 1]이어야 한다 (to_unit 사용). 행 t는 t일 끝에
           알려진 값이고, sigma_{t+1}^2에만 들어간다. None이면 외생변수 없는 모형.
    asym : True면 GJR(TGARCH) 비대칭 항을 넣는다.
    """
    y = np.asarray(y, dtype=float)
    n = len(y)
    if n < 30:
        raise ValueError(f"관측치가 너무 적습니다: {n}")

    x = None
    k = 0
    if exog is not None:
        x = np.asarray(exog, dtype=float)
        if x.ndim == 1:
            x = x[:, None]
        if x.shape[0] != n:
            raise ValueError("exog 길이가 y와 다릅니다")
        if not np.all(np.isfinite(x)):
            raise ValueError("exog에 NaN/inf가 있습니다")
        k = x.shape[1]

    sd = float(np.std(y))
    if not sd > 0:
        raise ValueError("y의 분산이 0입니다")
    ys = y / sd
    s0 = _backcast(ys - ys.mean())

    # 경계: mu, omega, alpha, [gamma], beta, c..., nu
    bounds = [(-1.0, 1.0), (1e-6, 10.0), (0.0, 1.0)]
    if asym:
        bounds.append((0.0, 1.0))
    bounds.append((0.0, _PERSIST_MAX))
    bounds += [(-10.0, 10.0)] * k
    bounds.append((2.1, 100.0))

    def _idx(name):
        order = ["mu", "omega", "alpha"] + (["gamma"] if asym else []) + ["beta"]
        return order.index(name)

    ia, ib = _idx("alpha"), _idx("beta")
    ig = _idx("gamma") if asym else None
    ic0 = ib + 1

    cons = [{
        "type": "ineq",
        "fun": (lambda th: _PERSIST_MAX - th[ia] - th[ib] - (0.5 * th[ig] if asym else 0.0)),
    }]
    # [0,1]^k의 모든 꼭짓점에서 omega + c·v >= 하한  →  모든 x에서 sigma^2 >= 하한
    for v in itertools.product([0.0, 1.0], repeat=k):
        if not any(v):
            continue
        vv = np.array(v)
        cons.append({
            "type": "ineq",
            "fun": (lambda th, vv=vv: th[1] + th[ic0:ic0 + k] @ vv - _VAR_FLOOR),
        })

    starts = []
    for a, b in [(0.05, 0.90), (0.10, 0.80), (0.20, 0.60)]:
        g = 0.05 if asym else 0.0
        persist = a + b + g / 2
        th = [float(np.mean(ys)), s0 * (1 - persist), a]
        if asym:
            th.append(g)
        th.append(b)
        th += [0.0] * k
        th.append(8.0)
        starts.append(np.array(th))

    best = None
    for th0 in starts:
        res = minimize(
            _neg_loglik, th0, args=(ys, x, asym, k, s0), method="SLSQP",
            bounds=bounds, constraints=cons,
            options={"maxiter": 500, "ftol": 1e-9},
        )
        if best is None or res.fun < best.fun:
            best = res

    theta = best.x
    mu, omega, alpha, gamma, beta, c, nu = _unpack(theta, asym, k)
    path = _variance_path(ys - mu, x, omega, alpha, gamma, beta, c, s0)
    path = np.maximum(path, _VAR_FLOOR)

    params = {"mu": mu * sd, "omega": omega * sd ** 2, "alpha": alpha, "beta": beta, "nu": nu}
    if asym:
        params["gamma"] = gamma
    for j in range(k):
        params[f"c{j}"] = c[j] * sd ** 2

    return GarchXFit(
        sigma_next=math.sqrt(path[-1]) * sd,
        loglik=-best.fun - n * math.log(sd),
        nobs=n,
        params=params,
        converged=bool(best.success),
        sigma_path=(np.sqrt(path[:-1]) * sd) if return_path else None,
    )
