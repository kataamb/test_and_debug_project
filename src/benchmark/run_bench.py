import argparse
import asyncio
import csv
import os
import statistics
import time
from pathlib import Path
from typing import Union
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from benchmark.adverts_repo_orm import OrmAdvertsRepository
from models.advert import Advert
from repositories.advert_repository import AdvertsRepository
from sql_builders.advert_sql_builder import AdvertsSqlBuilder

TEST_PROFILE_ID = UUID("11111111-1111-1111-1111-111111111111")
TEST_SELLER_ID = UUID("22222222-2222-2222-2222-222222222222")
TEST_CATEGORY_ID = UUID("33333333-3333-3333-3333-333333333333")

RepoType = Union[AdvertsRepository, OrmAdvertsRepository]


def measure_timer_overhead(iterations: int = 10_000) -> float:
    samples = []
    for _ in range(iterations):
        t0 = time.perf_counter_ns()
        t1 = time.perf_counter_ns()
        samples.append(t1 - t0)
    return statistics.median(samples)


async def setup_test_entities(session: AsyncSession) -> None:
    await session.execute(
        text("""
            INSERT INTO adv_uuid.profiles (id, nickname, fio, email, password)
            VALUES (:pid, 'bench_user', 'Benchmark User', 'bench@test.local', 'bench_pass')
            ON CONFLICT (id) DO NOTHING
        """),
        {"pid": TEST_PROFILE_ID},
    )
    await session.execute(
        text("""
            INSERT INTO adv_uuid.sellers (id, profile_id)
            VALUES (:sid, :pid)
            ON CONFLICT (id) DO NOTHING
        """),
        {"sid": TEST_SELLER_ID, "pid": TEST_PROFILE_ID},
    )
    await session.execute(
        text("""
            INSERT INTO adv_uuid.categories (id, name)
            VALUES (:cid, 'Benchmark Category')
            ON CONFLICT (id) DO NOTHING
        """),
        {"cid": TEST_CATEGORY_ID},
    )
    await session.commit()


async def cleanup_test_adverts(session: AsyncSession) -> None:
    await session.execute(
        text("DELETE FROM adv_uuid.adverts WHERE id_seller = :sid"),
        {"sid": TEST_SELLER_ID},
    )
    await session.commit()


def make_sample_advert(idx: int) -> Advert:
    return Advert(
        id=uuid4(),
        content=f"Benchmark Advert #{idx}",
        description="Performance test description payload for SQL vs ORM comparison",
        id_category=TEST_CATEGORY_ID,
        price=1000 + idx,
        id_seller=TEST_PROFILE_ID,
    )


async def _run_warmup(repo: RepoType, warmup_iters: int) -> None:
    warmup_ids = []
    for i in range(warmup_iters):
        created = await repo.create(make_sample_advert(i))
        if created:
            warmup_ids.append(created.id)
            await repo.get_by_id(created.id)
    for aid in warmup_ids:
        await repo.delete_advert(aid, TEST_SELLER_ID)


async def _prepare_read_ids(repo: RepoType, count: int) -> list[UUID]:
    read_ids: list[UUID] = []
    for i in range(count):
        created = await repo.create(make_sample_advert(i))
        if created:
            read_ids.append(created.id)
    return read_ids


async def _measure_write_only(repo: RepoType, count: int) -> list[int]:
    durations_ns = []
    for i in range(count):
        adv = make_sample_advert(i)
        t0 = time.perf_counter_ns()
        await repo.create(adv)
        t1 = time.perf_counter_ns()
        durations_ns.append(t1 - t0)
    return durations_ns


async def _measure_read_only(repo: RepoType, read_ids: list[UUID]) -> list[int]:
    durations_ns = []
    for target_id in read_ids:
        t0 = time.perf_counter_ns()
        await repo.get_by_id(target_id)
        t1 = time.perf_counter_ns()
        durations_ns.append(t1 - t0)
    return durations_ns


async def _measure_mixed(repo: RepoType, count: int) -> list[int]:
    durations_ns = []
    for i in range(count):
        adv = make_sample_advert(100_000 + i)
        t0 = time.perf_counter_ns()
        created = await repo.create(adv)
        if created:
            await repo.get_by_id(created.id)
            await repo.delete_advert(created.id, TEST_SELLER_ID)
        t1 = time.perf_counter_ns()
        durations_ns.append(t1 - t0)
    return durations_ns


def _save_results_to_csv(
    impl: str,
    scenario: str,
    count: int,
    durations_ns: list[int],
    overhead_ns: float,
) -> None:
    out_file = Path("benchmark/results_scaling.csv")
    write_header = not out_file.exists()
    with open(out_file, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(
                ["impl", "scenario", "count", "iteration", "duration_ns", "duration_ms", "overhead_ns"]
            )
        for idx, dur_ns in enumerate(durations_ns, start=1):
            writer.writerow(
                [impl, scenario, count, idx, dur_ns, f"{dur_ns / 1_000_000:.4f}", f"{overhead_ns:.1f}"]
            )


async def run_single_case(impl: str, scenario: str, count: int, warmup_iters: int = 30) -> None:
    db_url = os.getenv(
        "DATABASE_URL",
        "postgresql+asyncpg://postgres:1234@localhost:5438/adverts_db",
    )
    engine = create_async_engine(db_url, echo=False)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    overhead_ns = measure_timer_overhead()

    async with session_factory() as session:
        await setup_test_entities(session)
        await cleanup_test_adverts(session)

        repo: RepoType = (
            AdvertsRepository(session, AdvertsSqlBuilder())
            if impl == "sql"
            else OrmAdvertsRepository(session)
        )

        await _run_warmup(repo, warmup_iters)
        read_ids = await _prepare_read_ids(repo, count) if scenario == "read_only" else []

        t_total_start = time.perf_counter_ns()
        if scenario == "write_only":
            durations_ns = await _measure_write_only(repo, count)
        elif scenario == "read_only":
            durations_ns = await _measure_read_only(repo, read_ids)
        else:
            durations_ns = await _measure_mixed(repo, count)
        total_ms = (time.perf_counter_ns() - t_total_start) / 1_000_000

        await cleanup_test_adverts(session)

    await engine.dispose()
    _save_results_to_csv(impl, scenario, count, durations_ns, overhead_ns)
    print(f"[{impl.upper()} | {scenario} | N={count}] Done in {total_ms:.1f} ms (overhead={overhead_ns:.1f} ns)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--impl", choices=["sql", "orm"], required=True)
    parser.add_argument("--scenario", choices=["write_only", "read_only", "mixed"], required=True)
    parser.add_argument("--count", type=int, required=True)
    args = parser.parse_args()
    asyncio.run(run_single_case(args.impl, args.scenario, args.count))
