"""Tests: quality tools, DoD gates, eval scoring, review risk/impact, comments + verdict API.
All data access goes through dbt (adapter) in the worktrees/_pytest worktree."""

import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "backend"))
sys.path.insert(0, ROOT)
import evals.scoring as S
from factory_tools import gates as G
from factory_tools import quality as Q
from factory_tools import review as R
from factory_tools import warehouse as W

WT = os.path.join(ROOT, "worktrees", "_pytest")  # demo worktree (see conftest.wt)
FAN = os.path.join(WT, "models", "fct_pytest_fanout.sql")
FAN_SQL = """-- intentionally fans out: one order can have many payments, grain claimed as order_id
select o.order_id, o.customer_id, p.payment_id, p.amount
from {{ ref('orders') }} o
join {{ ref('stg_payments') }} p on o.order_id = p.order_id
"""
FAN_YML = """version: 2
models:
  - name: fct_pytest_fanout
    description: test fan-out model (duplicated order_id after payments join)
    meta: {grain: [order_id]}
    columns:
      - name: order_id
        description: claimed grain (not unique after join)
        data_tests: [not_null]
"""


@pytest.fixture(scope="module")
def cwd(wt):
    return wt


@pytest.fixture(scope="module")
def fanout(cwd):
    open(FAN, "w").write(FAN_SQL)
    open(FAN.replace(".sql", ".yml"), "w").write(FAN_YML)
    p = W.run_dbt(["run", "--select", "fct_pytest_fanout", "--quiet"], cwd=cwd, timeout=300)
    assert p.returncode == 0, p.stdout + p.stderr
    yield "fct_pytest_fanout"
    for f in (FAN, FAN.replace(".sql", ".yml")):
        if os.path.exists(f):
            os.remove(f)


# ---------- pure ----------
def test_parse_waivers():
    w = G.parse_waivers(
        'x <waiver id="reconciles">new model, no prod</waiver> '
        '<waiver id="grain_unique">cannot waive</waiver> '
        '<waiver id="dbt_compile">cannot waive</waiver> '
        '<waiver id="dbt_build">cannot waive</waiver> '
        'y <waiver id="row_count_delta">ok</waiver>'
    )
    assert set(w) == {"reconciles", "row_count_delta"} and "new model" in w["reconciles"]


def test_grain_unique_cannot_be_waived(monkeypatch):
    assert set(G.NON_WAIVABLE) == {"dbt_compile", "dbt_build", "grain_unique"}
    fake_gate = {
        "grain": ["order_id"],
        "measures": ["amount"],
        "checks": [
            {"id": "grain_unique", "status": "fail", "detail": "duplicate order_id"},
            {"id": "row_count_delta", "status": "fail", "detail": "+42% rows vs prod"},
        ],
    }
    monkeypatch.setattr(Q, "data_quality_gate", lambda *a, **kw: fake_gate)
    res = G.data_gates(
        "fct_orders",
        waivers={"grain_unique": "try to bypass", "row_count_delta": "expected backfill"},
    )
    by_id = {c["id"]: c for c in res["checks"]}
    assert by_id["grain_unique"]["status"] == "fail"
    assert by_id["row_count_delta"]["status"] == "waived"
    assert res["passed"] is False
    assert res["failed"] == ["grain_unique"]


def test_atomic_save_and_cleanup(tmp_path, monkeypatch):
    import json

    import main

    monkeypatch.setattr(main, "STATE", str(tmp_path))
    main.save({"id": "atomic1", "status": "succeeded", "_lock": object()})
    dst = tmp_path / "atomic1.json"
    assert json.loads(dst.read_text(encoding="utf-8")) == {"id": "atomic1", "status": "succeeded"}
    assert [p.name for p in tmp_path.iterdir()] == ["atomic1.json"]

    # Failed serialization must leave the existing file intact and clean up temp files
    with pytest.raises(TypeError):
        main.save({"id": "atomic1", "status": "corrupt", "bad": object()})
    assert json.loads(dst.read_text(encoding="utf-8")) == {"id": "atomic1", "status": "succeeded"}
    assert [p.name for p in tmp_path.iterdir()] == ["atomic1.json"]


def test_mount_frontend_spa_fallback(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from static_ui import mount_frontend

    assert mount_frontend(FastAPI(), str(tmp_path / "nonexistent")) is False

    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html><body>dbt-factory-ui</body></html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("top-secret", encoding="utf-8")

    test_app = FastAPI()

    @test_app.get("/api/health")
    def _health():
        return {"ok": True}

    assert mount_frontend(test_app, str(dist)) is True
    client = TestClient(test_app)
    assert client.get("/").status_code == 200
    assert "dbt-factory-ui" in client.get("/").text
    assert client.get("/assets/app.js").text == "console.log('ok');"
    assert "dbt-factory-ui" in client.get("/tasks/abc123").text
    assert client.get("/api/health").json() == {"ok": True}
    assert client.get("/api/does-not-exist").status_code == 404
    assert "top-secret" not in client.get("/../secret.txt").text


def test_mcp_servers_uses_sys_executable(tmp_path):
    import engine_config as EC

    cfg = EC.mcp_servers(str(tmp_path))[EC.MCP_NAME]
    assert cfg["command"] == sys.executable
    assert os.path.dirname(sys.executable) in cfg["env"]["PATH"]


def test_evals_api_read_and_start(tmp_path, monkeypatch):
    import json
    import subprocess

    from fastapi.testclient import TestClient

    import main

    evals_dir = tmp_path / "evals"
    (evals_dir / "cases").mkdir(parents=True)
    (evals_dir / "results").mkdir(parents=True)
    (evals_dir / "cases" / "c1.yml").write_text("id: c1\nprompt: test\n", encoding="utf-8")
    (evals_dir / "results" / "r1.json").write_text(
        json.dumps({"run_id": "r1", "status": "done", "started": 1, "cases": []}), encoding="utf-8"
    )
    monkeypatch.setattr(main, "EVALS_DIR", str(evals_dir))

    seen = {}

    def fake_popen(cmd, **kw):
        seen["cmd"] = cmd
        return object()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    client = TestClient(main.app)
    assert client.get("/api/evals/cases").json() == [{"id": "c1", "prompt": "test"}]
    assert [r["run_id"] for r in client.get("/api/evals/runs").json()] == ["r1"]
    assert client.get("/api/evals/runs/r1").json()["run_id"] == "r1"
    res = client.post("/api/evals/run", json={"engine": "mock", "cases": ["c1"], "label": "ci"})
    assert res.status_code == 200 and "run_id" in res.json()
    assert seen["cmd"][0] == sys.executable and "--case" in seen["cmd"]


def test_layer_and_star_regex():
    from factory_tools import project_ctx as P

    layer = P.layer_re("/nonexistent")  # no project.json -> default convention
    assert layer.match("fct_monthly_revenue") and layer.match("dim_customer_ltv")
    assert not layer.match("monthly_rev") and not layer.match("orders")
    star = r"(?is)select\s+\*\s+from\s+(?!\{\{\s*(?:ref|source)\b)"
    assert re.search(star, "select * from foo") and not re.search(star, "select * from {{ ref('orders') }}")


def test_scoring_math():
    assert S.close(100, 100.05, 0.001) and not S.close(100, 110, 0.001) and S.close("a", "a")
    assert S.gate_rate({"checks": [{"status": "pass"}, {"status": "skip"}]}) == 1.0
    assert S.gate_rate({"checks": [{"status": "pass"}, {"status": "fail"}]}) == 0.5
    assert S.gate_rate({"checks": [{"status": "waived"}, {"status": "warn"}]}) == 0.5
    assert S.frac([{"passed": True}, {"passed": False, "weight": 2}]) == pytest.approx(0.333, abs=1e-3)
    assert S.overall(1, 1, 1) == 1.0
    assert S.overall(0.0, 1.0, None) == pytest.approx(0.667, abs=1e-3)  # data-only weight renormalises
    assert S.overall(1, 1, 1, judge=0.0) == pytest.approx(0.9)


# ---------- adapter-backed ----------
def test_grain_and_nulls_on_orders(cwd):
    assert Q.grain_check("orders", ["order_id"], cwd=cwd)["status"] == "pass"
    assert Q.grain_check("orders", ["customer_id"], cwd=cwd)["status"] == "fail"
    assert Q.null_check("orders", key_columns=["order_id"], cwd=cwd)["status"] in ("pass", "warn")


def test_fanout_detected(cwd, fanout):
    r = Q.fanout_check(fanout, grain=["customer_id"], cwd=cwd)
    assert r["status"] == "fail", r


def test_reconcile_reference_sql(cwd):
    ok = Q.reconcile("orders", ["amount"], reference_sql="select order_id, amount from {{ ref('orders') }}", cwd=cwd)
    assert ok["status"] == "pass", ok


def test_generate_tests(cwd):
    out = Q.generate_tests("orders", cwd=cwd)
    assert "order_id" in str(out)


def test_run_gates_and_golden(cwd, fanout):
    g = G.run_gates(fanout, cwd=cwd)
    ids = {c["id"]: c["status"] for c in g["checks"]}
    assert ids["dbt_compile"] == "pass" and ids["naming_layer"] == "pass"
    assert ids.get("no_fanout") == "fail" and g["passed"] is False
    # golden: fan-out model has more rows than distinct orders
    gold = S.golden(
        fanout,
        {
            "columns": ["order_id", "amount"],
            "key": ["order_id"],
            "reference_sql": "select order_id, amount from {{ ref('orders') }}",
        },
        cwd,
    )
    assert gold["passed"] is False


def test_review_risk_and_impact(cwd, fanout):
    rev = R.build_review(cwd, model=fanout, run_data=True)
    m = next(x for x in rev["models"] if x["model"] == fanout)
    assert m["risk"]["level"] in ("med", "high") and m["risk"]["reasons"]
    assert rev["summary"] and rev["risk"] in ("low", "med", "high")
    imp = R.impact("stg_orders", cwd)
    assert any("orders" in u for u in imp["downstream_models"])


# ---------- API: comments + verdict (no GitHub) ----------
def test_comments_and_verdict_api(cwd):
    from fastapi.testclient import TestClient

    import main

    tid = "pytestrv"
    main.TASKS[tid] = {
        "id": tid,
        "prompt": "t",
        "status": "succeeded",
        "worktree": cwd,
        "branch": "factory/_pytest",
        "events": [],
        "turns": [{"prompt": "t", "status": "succeeded"}],
        "engine": "mock",
        "comments": [],
    }
    try:
        c = TestClient(main.app)
        a = c.post(
            f"/api/tasks/{tid}/comments", json={"body": "use count distinct", "path": "models/x.sql", "line": 3}
        ).json()
        c.post(f"/api/tasks/{tid}/comments", json={"body": "general note"})
        assert len(c.get(f"/api/tasks/{tid}/comments").json()) == 2
        assert c.post(f"/api/tasks/{tid}/comments/{a['id']}/resolve?resolved=true").json()["resolved"] is True
        v = c.post(
            f"/api/tasks/{tid}/verdict", json={"verdict": "request_changes", "body": "fix", "post_to_github": False}
        ).json()
        assert v["verdict"] == "request_changes" and v["gh"] is None
        assert c.post(f"/api/tasks/{tid}/verdict", json={"verdict": "nope"}).status_code == 400
    finally:
        main.TASKS.pop(tid, None)
        p = os.path.join(main.STATE, f"{tid}.json")
        if os.path.exists(p):
            os.remove(p)
