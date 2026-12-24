import asyncio
import math
import logging
from datetime import date, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import SessionLocal, engine
from app.models.price import CoinDaily, Base
from app.models.precomputed import PrecomputedResult  # noqa: F401 — register for create_all
from app.services import coingecko

logger = logging.getLogger(__name__)

SUPPORTED_COINS = ["BTC", "ETH", "SOL"]

# 백필 재시도 라운드 수 (라운드 간 60s → 120s → ... 최대 900s)
_BACKFILL_ROUNDS = 5


async def backfill_coin(symbol: str, days: int = 365) -> bool:
    """Fetch historical data for a single coin. Returns True if the DB has data after."""
    db = SessionLocal()
    try:
        # 행 개수가 아니라 "마지막 날짜"로 판단한다. 무료 플랜은 접속이 없으면 잠들어
        # 00:05 크론이 돌지 않으므로, 개수만 보면 공백이 생겨도 영원히 건너뛴다.
        latest = (
            db.query(func.max(CoinDaily.date)).filter(CoinDaily.symbol == symbol).scalar()
        )
        if latest is not None:
            gap = (date.today() - latest).days
            if gap <= 1:
                logger.info(f"{symbol}: DB is up to date ({latest}), skipping backfill")
                return True
            # 하루 겹쳐 받아 첫 신규 행의 log_return 계산에 쓸 직전 종가를 확보한다
            days = min(days, gap + 2)
            logger.info(f"{symbol}: DB ends at {latest}, filling {gap} missing days")

        logger.info(f"{symbol}: Backfilling {days} days of data...")
        chart = await coingecko.get_market_chart(days=days, symbol=symbol)

        # FNG는 암호화폐 시장 전체 지수라 모든 코인에 같은 값을 저장한다.
        # (예전에는 BTC에만 저장해 ETH · SOL의 외생변수 모형이 FNG 없이 돌았다.)
        fng_map = await coingecko.get_fng_history(days=days)

        # Deduplicate by date
        seen = set()
        unique_chart = []
        for item in chart:
            d = item["date"]
            if d not in seen:
                seen.add(d)
                unique_chart.append(item)

        prev_close = None
        for item in unique_chart:
            d = item["date"]
            existing_row = db.query(CoinDaily).filter(
                CoinDaily.symbol == symbol, CoinDaily.date == d
            ).first()
            if existing_row:
                prev_close = existing_row.close
                continue

            row = CoinDaily(
                symbol=symbol,
                date=d,
                close=item["close"],
                volume=item["volume"],
                fng=fng_map.get(d),
            )
            if prev_close:
                row.compute_log_return(prev_close)
            prev_close = item["close"]

            db.add(row)

        db.commit()
        count = db.query(CoinDaily).filter(CoinDaily.symbol == symbol).count()
        logger.info(f"{symbol}: Backfilled {count} total rows")
        return count > 0
    except Exception as e:
        logger.error(f"{symbol} backfill error: {e}")
        db.rollback()
        return False
    finally:
        db.close()


async def warm_caches():
    """무거운 계산(compare · accuracy · leaderboard)을 백그라운드 스레드에서 미리 채운다."""
    import os

    if os.environ.get("TESTING"):
        return
    from app.services.precompute import warm_all

    try:
        # 백그라운드 갱신과 같은 워커 1개에서 순서대로 돌려 CPU를 나눠 쓰지 않게 한다
        from app.services.precompute import _executor

        await asyncio.wrap_future(_executor.submit(warm_all))
    except Exception as e:
        logger.error(f"Precompute failed: {e}")


async def fill_missing_fng() -> int:
    """FNG가 빈 행을 채운다. 채운 행 수를 돌려준다.

    예전 수집기는 BTC에만 FNG를 저장했고, 백필은 이미 있는 행을 건너뛰므로
    ETH · SOL의 기존 행은 새 수집기로도 채워지지 않는다. 빈 행이 있을 때만
    FNG 전체 이력을 한 번 받아 날짜로 맞춘다.
    """
    db = SessionLocal()
    try:
        missing = db.query(CoinDaily).filter(CoinDaily.fng.is_(None)).all()
        if not missing:
            return 0
        oldest = min(r.date for r in missing)
        days = (date.today() - oldest).days + 2
        fng_map = await coingecko.get_fng_history(days=days)
        filled = 0
        for row in missing:
            value = fng_map.get(row.date)
            if value is not None:
                row.fng = value
                filled += 1
        db.commit()
        logger.info(f"FNG filled for {filled}/{len(missing)} rows")
        return filled
    except Exception as e:
        logger.error(f"FNG fill error: {e}")
        db.rollback()
        return 0
    finally:
        db.close()


async def startup_sync(days: int = 365):
    """기동 시 데이터 공백을 채운 뒤 무거운 결과를 미리 계산한다."""
    await backfill_data(days=days)
    await fill_missing_fng()
    await warm_caches()


async def daily_sync():
    """일일 수집 후 바뀐 데이터 버전으로 미리 계산을 갱신한다."""
    await daily_fetch()
    await fill_missing_fng()
    await warm_caches()


async def backfill_data(days: int = 365):
    """Backfill all supported coins, retrying coins that failed.

    CoinGecko가 클라우드 IP를 rate-limit 하면 첫 시도가 통째로 실패한다.
    재시도가 없으면 다음 크론(내일 00:05, days=2)까지 DB가 빈 채로 남아
    모든 차트가 no_data가 되므로, 실패한 코인만 backoff를 두고 다시 받는다.
    """
    pending = list(SUPPORTED_COINS)
    delay = 60

    for round_no in range(1, _BACKFILL_ROUNDS + 1):
        failed = []
        for symbol in pending:
            if not await backfill_coin(symbol, days):
                failed.append(symbol)
            await asyncio.sleep(1)  # Rate limit courtesy

        if not failed:
            logger.info(f"Backfill complete for all coins (round {round_no})")
            return

        pending = failed
        if round_no < _BACKFILL_ROUNDS:
            logger.warning(
                f"Backfill failed for {pending} (round {round_no}/{_BACKFILL_ROUNDS}), "
                f"retrying in {delay}s"
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, 900)

    logger.error(f"Backfill gave up after {_BACKFILL_ROUNDS} rounds: {pending}")


async def daily_fetch():
    """Fetch yesterday's data for all coins."""
    # FNG는 시장 전체 지수라 한 번만 받아 모든 코인에 쓴다
    try:
        fng_map = {f["date"]: f["value"] for f in await coingecko.get_fng(limit=2)}
    except Exception as e:
        logger.warning(f"FNG fetch failed: {e}")
        fng_map = {}

    for symbol in SUPPORTED_COINS:
        db = SessionLocal()
        try:
            chart = await coingecko.get_market_chart(days=2, symbol=symbol)

            last_row = (
                db.query(CoinDaily)
                .filter(CoinDaily.symbol == symbol)
                .order_by(CoinDaily.date.desc())
                .first()
            )
            prev_close = last_row.close if last_row else None

            for item in chart:
                d = item["date"]
                if db.query(CoinDaily).filter(
                    CoinDaily.symbol == symbol, CoinDaily.date == d
                ).first():
                    continue

                row = CoinDaily(
                    symbol=symbol,
                    date=d,
                    close=item["close"],
                    volume=item["volume"],
                    fng=fng_map.get(d),
                )
                if prev_close:
                    row.compute_log_return(prev_close)
                prev_close = item["close"]
                db.add(row)

            db.commit()
            logger.info(f"{symbol}: Daily fetch complete")
        except Exception as e:
            logger.error(f"{symbol} daily fetch error: {e}")
            db.rollback()
        finally:
            db.close()
        await asyncio.sleep(1)


def init_db():
    """Run Alembic migrations to ensure schema is up to date."""
    import os

    # Skip Alembic in test environments — tests manage their own schema
    if os.environ.get("TESTING"):
        Base.metadata.create_all(bind=engine)
        return

    alembic_ini = os.path.join(os.path.dirname(__file__), "..", "alembic.ini")
    if os.path.exists(alembic_ini):
        from alembic.config import Config
        from alembic import command

        alembic_cfg = Config(alembic_ini)
        # fileConfig()가 root 로거를 WARNING으로 되돌리지 않도록 한다.
        alembic_cfg.attributes["configure_logger"] = False
        command.upgrade(alembic_cfg, "head")
    else:
        Base.metadata.create_all(bind=engine)
