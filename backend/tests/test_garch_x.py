"""분산식 외생변수 GARCH-X 추정기 검증."""
import asyncio
import math
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest
from arch import arch_model

from app.services.garch import fit_garch_x as fit_garch_ev, predict_all
from app.services.garch_x import fit_garch_x, to_unit


def _simulate_garch_x(n, c, seed, omega=0.05, alpha=0.08, beta=0.85, nu=6):
    """sigma_t^2 = omega + alpha*eps^2 + beta*sigma^2 + c*x_{t-1}, x ~ U(0,1)."""
    rng = np.random.default_rng(seed)
    x = rng.uniform(0, 1, n)
    z = rng.standard_t(nu, n) / math.sqrt(nu / (nu - 2))
    eps = np.zeros(n)
    s2 = omega / (1 - alpha - beta)
    for t in range(n):
        if t > 0:
            s2 = omega + alpha * eps[t - 1] ** 2 + beta * s2 + c * x[t - 1]
        eps[t] = math.sqrt(s2) * z[t]
    return eps, x


class TestAgainstArch:
    """외생변수가 없으면 arch 패키지와 같은 답을 내야 한다."""

    @pytest.mark.parametrize("asym", [False, True])
    def test_matches_arch(self, asym):
        rng = np.random.default_rng(7)
        y = rng.standard_t(6, 800) * 1.5
        ref = arch_model(y, vol="Garch", p=1, o=int(asym), q=1, dist="t", rescale=False).fit(disp="off")
        mine = fit_garch_x(y, asym=asym)
        assert abs(mine.loglik - ref.loglikelihood) < 0.5
        ref_sigma = math.sqrt(ref.forecast(horizon=1).variance.values[-1, 0])
        assert abs(mine.sigma_next / ref_sigma - 1) < 0.02


class TestExogInVariance:
    def test_detects_true_exog_effect(self):
        """분산식에 실제로 들어간 x는 우도비 검정에서 잡혀야 한다."""
        eps, x = _simulate_garch_x(1500, c=2.0, seed=1, omega=0.2, beta=0.7)
        l0 = fit_garch_x(eps).loglik
        fit = fit_garch_x(eps, x[:, None])
        assert fit.params["c0"] > 0
        assert 2 * (fit.loglik - l0) > 3.84

    def test_exog_moves_sigma_forecast(self):
        """회귀 방지: 예전 구현은 평균식에 넣어 마지막 x가 sigma를 거의 바꾸지 못했다."""
        eps, x = _simulate_garch_x(1500, c=2.0, seed=2, omega=0.2, beta=0.7)
        lo, hi = x.copy(), x.copy()
        lo[-1], hi[-1] = 0.0, 1.0
        s_lo = fit_garch_x(eps, lo[:, None]).sigma_next
        s_hi = fit_garch_x(eps, hi[:, None]).sigma_next
        assert s_hi > s_lo * 1.05

    def test_variance_stays_positive_with_negative_c(self):
        eps, _ = _simulate_garch_x(800, c=0.0, seed=3)
        x = np.linspace(1, 0, 800)  # 시간에 따라 줄어드는 변수 → 음의 c를 유도
        fit = fit_garch_x(eps, x[:, None], return_path=True)
        assert np.all(fit.sigma_path > 0)
        assert fit.sigma_next > 0


class TestToUnit:
    def test_range(self):
        u = to_unit([10, 20, 30])
        assert u.min() == 0 and u.max() == 1

    def test_log_scale_invariance(self):
        v = np.array([1e9, 3e9, 2e10])
        assert np.allclose(to_unit(v, log=True), to_unit(v * 1e6, log=True))

    def test_constant_is_zero(self):
        assert np.all(to_unit([50, 50, 50]) == 0)


class TestServiceModels:
    @staticmethod
    def _series(n=200, seed=0):
        rng = np.random.default_rng(seed)
        idx = pd.date_range("2024-01-01", periods=n, freq="D")
        returns = pd.Series(rng.normal(0, 0.03, n), index=idx)
        volume = pd.Series(rng.lognormal(23, 0.4, n), index=idx)
        fng = pd.Series(rng.integers(10, 90, n).astype(float), index=idx)
        return returns, volume, fng

    def test_garch_ev_uses_fng(self):
        """마지막 FNG만 바꿔도 GARCH+E.V 예측이 달라져야 한다 (c가 0이 아니면)."""
        returns, volume, fng = self._series()
        base = fit_garch_ev(returns, volume, fng)
        moved = fng.copy()
        moved.iloc[-1] = 95 if fng.iloc[-1] < 50 else 5
        assert 0 < base < 1
        assert fit_garch_ev(returns, volume, moved) != base

    def test_predict_all_without_fng_is_no_data(self):
        returns, volume, _ = self._series()
        res = {r["model"]: r for r in predict_all(returns, volume, None)}
        assert res["GARCH+E.V"]["status"] == "no_data"
        assert res["GARCH(1,1)"]["status"] == "ok"


class TestFillMissingFng:
    def test_fills_other_coins(self, db, monkeypatch):
        from app import scheduler
        from app.models.price import CoinDaily

        d0 = date.today() - timedelta(days=3)
        for sym in ("BTC", "ETH"):
            for i in range(3):
                db.add(CoinDaily(symbol=sym, date=d0 + timedelta(days=i), close=1.0,
                                 fng=40 if sym == "BTC" else None))
        db.commit()

        async def fake_history(days=365):
            return {d0 + timedelta(days=i): 40 + i for i in range(3)}

        monkeypatch.setattr(scheduler.coingecko, "get_fng_history", fake_history)
        monkeypatch.setattr(scheduler, "SessionLocal", lambda: db.__class__(bind=db.get_bind()))
        filled = asyncio.run(scheduler.fill_missing_fng())
        assert filled == 3
        db.expire_all()
        eth = db.query(CoinDaily).filter(CoinDaily.symbol == "ETH").order_by(CoinDaily.date).all()
        assert [r.fng for r in eth] == [40, 41, 42]


class TestHarTgarchScale:
    """회귀 방지: HAR-TGARCH가 r^2에 적합돼 연 3% 안팎(다른 모형의 1/20)이 나왔다."""

    def test_same_order_as_garch(self):
        from app.services.garch import fit_garch, fit_har_tgarch, fit_har_tgarch_x

        eps, _ = _simulate_garch_x(400, c=0.0, seed=5)
        idx = pd.date_range("2024-01-01", periods=400, freq="D")
        returns = pd.Series(eps / 100, index=idx)          # 일 수익률 ~1~3%
        rng = np.random.default_rng(5)
        volume = pd.Series(rng.lognormal(23, 0.4, 400), index=idx)
        fng = pd.Series(rng.integers(10, 90, 400).astype(float), index=idx)

        g = fit_garch(returns.values)
        for s in (fit_har_tgarch(returns), fit_har_tgarch_x(returns, volume, fng)):
            assert 0.5 < s / g < 2.0, f"HAR {s} vs GARCH {g}"

    def test_compare_window_is_enough(self):
        """compare는 WINDOW+30일을 넘긴다. 그 길이에서 0이 아니어야 한다."""
        from app.routers.volatility import WINDOW
        from app.services.garch import fit_har_tgarch

        rng = np.random.default_rng(0)
        idx = pd.date_range("2024-01-01", periods=WINDOW + 30, freq="D")
        assert fit_har_tgarch(pd.Series(rng.normal(0, 0.03, len(idx)), index=idx)) > 0
