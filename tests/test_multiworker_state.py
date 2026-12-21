"""P1-5 · 多 worker 状态外置回归：Redis 共享限流 + PostgreSQL LangGraph 检查点。

覆盖：
1. 未配置 Redis → 进程内限流（memory 后端）；
2. 配置 Redis（fakeredis 模拟共享实例）→ 两个「worker」共享同一限流窗口，超限返回 retry_after；
3. Redis 运行期异常 → 自动降级进程内限流（不抛异常、业务不中断）并计入降级指标；
4. Redis 连接失败（不可达 URL）→ 构建期降级为内存限流；
5. 检查点后端选择：SQLite 默认 / 显式 postgres 且 DSN 非法 fail-fast / 显式 postgres 不可达 fail-fast；
6. PostgreSQL 集成（`VALUATION_TEST_PG_DSN` 设置时）：PostgresSaver 初始化成功、Agent 黄金链路在 PG 检查点下端到端通过。
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import fakeredis
import pytest
from app import gateway, limiter, metrics, orchestrator
from app.main import create_app
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
SAMPLE = copy.deepcopy(GOLDEN["cases"][0]["input"])
EXPECTED_EVAL = str(GOLDEN["cases"][0]["expected"]["eval_value"])
ANALYST = {"Authorization": "Bearer dev-analyst-token"}
PG_DSN = os.environ.get("VALUATION_TEST_PG_DSN", "").strip()


def test_default_limiter_is_memory(monkeypatch):
    monkeypatch.delenv("VALUATION_REDIS_URL", raising=False)
    lim = limiter.build_limiter()
    assert isinstance(lim, limiter.SlidingWindowLimiter) and lim.backend == "memory"
    assert lim.allow("k", 2, 60)[0] is True
    assert lim.allow("k", 2, 60)[0] is True
    ok, retry = lim.allow("k", 2, 60)
    assert ok is False and retry > 0


def test_shared_redis_limiter_across_two_workers():
    """同一 Redis 实例上的两个限流器（模拟 2 个 worker）共享窗口：合计只放行 limit 次。"""
    client = fakeredis.FakeRedis(decode_responses=True)
    w1 = limiter.RedisSlidingWindowLimiter(client, prefix="test:rl:")
    w2 = limiter.RedisSlidingWindowLimiter(client, prefix="test:rl:")
    assert w1.backend == "redis" and w2.backend == "redis"
    key = "t_demo:u_analyst:history_query"
    assert w1.allow(key, 2, 60)[0] is True
    assert w2.allow(key, 2, 60)[0] is True
    ok1, retry1 = w1.allow(key, 2, 60)
    ok2, retry2 = w2.allow(key, 2, 60)
    assert ok1 is False and ok2 is False and retry1 > 0 and retry2 > 0
    w1.reset()
    assert w2.allow(key, 2, 60)[0] is True


def test_redis_error_degrades_to_memory_and_counts_metric():
    class BrokenRedis:
        def eval(self, *a, **k):
            raise ConnectionError("redis down")

    before = metrics.sample("valuation_rate_limit_degraded_total", {"reason": "redis_error"})
    lim = limiter.RedisSlidingWindowLimiter(BrokenRedis())
    assert lim.allow("k", 2, 60)[0] is True
    assert lim.allow("k", 2, 60)[0] is True
    ok, retry = lim.allow("k", 2, 60)
    assert ok is False and retry > 0
    assert lim.degraded_count == 3
    after = metrics.sample("valuation_rate_limit_degraded_total", {"reason": "redis_error"})
    assert after == before + 3


def test_redis_connect_failure_falls_back_to_memory():
    lim = limiter.build_limiter("redis://127.0.0.1:1/0")
    assert isinstance(lim, limiter.SlidingWindowLimiter)
    assert lim.allow("k", 1, 60)[0] is True
    assert lim.allow("k", 1, 60)[0] is False


def test_gateway_uses_redis_limiter_when_client_injected(monkeypatch, tmp_path):
    """网关走 Redis 限流器：两个 gateway 实例共享窗口，第三个调用返回 E4104。"""
    from app import db, tools

    client = fakeredis.FakeRedis(decode_responses=True)
    dsn = str(tmp_path / "gw.db")
    db.init_db(dsn)
    gw1 = gateway.ToolGateway(dsn)
    gw1.limiter = limiter.RedisSlidingWindowLimiter(client, prefix="gw:rl:")
    gw1.limiter_backend = "redis"
    gw2 = gateway.ToolGateway(dsn)
    gw2.limiter = limiter.RedisSlidingWindowLimiter(client, prefix="gw:rl:")
    gw2.limiter_backend = "redis"
    monkeypatch.setenv("VALUATION_TOOL_RATE_LIMIT", "2/60")
    ctx = tools.ToolContext(
        db_path=dsn, params_store=None, clean_doc=None,
        user_id="u_analyst", role="analyst", tenant_id="t_demo", run_id="run_mw", step_seq=1,
    )
    actor = gateway.Actor(user_id="u_analyst", role="analyst", tenant_id="t_demo", run_id="run_mw", step_seq=1)
    r1 = gw1.call("history_query", {}, actor=actor, ctx=ctx)
    r2 = gw2.call("history_query", {}, actor=actor, ctx=ctx)
    r3 = gw2.call("history_query", {}, actor=actor, ctx=ctx)
    assert r1.ok and r2.ok
    assert r3.status == "rate_limited" and r3.error_code == "E4104"


def test_checkpointer_selection_sqlite_default(tmp_path):
    saver, backend = orchestrator._build_checkpointer(db_path=str(tmp_path / "a.db"), checkpoint_path=str(tmp_path / "a.ckpt"))
    assert backend == "sqlite"
    saver._valuation_conn.close()


def test_checkpointer_explicit_postgres_invalid_dsn_fail_fast(tmp_path):
    with pytest.raises(orchestrator.RunStateError):
        orchestrator._build_checkpointer(
            db_path=str(tmp_path / "a.db"), checkpoint_path=str(tmp_path / "a.ckpt"),
            checkpoint_backend="postgres", checkpoint_dsn="not-a-dsn",
        )


def test_checkpointer_explicit_postgres_unreachable_fail_fast(tmp_path):
    with pytest.raises(RuntimeError):
        orchestrator._build_checkpointer(
            db_path=str(tmp_path / "a.db"), checkpoint_path=str(tmp_path / "a.ckpt"),
            checkpoint_backend="postgres", checkpoint_dsn="postgresql://u:p@127.0.0.1:1/none",
        )


@pytest.mark.skipif(not PG_DSN, reason="未设置 VALUATION_TEST_PG_DSN，跳过 PostgreSQL 检查点集成测试")
def test_pg_checkpointer_agent_end_to_end():
    from app import db

    with db.connect(PG_DSN) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
        conn.commit()
    app = create_app(db_path=PG_DSN, checkpoint_backend="postgres", checkpoint_dsn=PG_DSN)
    rt = app.state.agent_runtime
    assert rt.checkpointer_backend == "postgres"
    try:
        with TestClient(app) as c:
            r = c.post("/api/v1/agent/runs", json={"input": SAMPLE}, headers=ANALYST)
            assert r.status_code == 201, r.text
            body = r.json()
            assert body["status"] == "succeeded" and str(body["eval_value"]) == EXPECTED_EVAL and body["report_id"]
    finally:
        rt.close()