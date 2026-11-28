from __future__ import annotations

from pathlib import Path

from selfevo.agent.agent import AgentConfig, EvolveAgent
from selfevo.evolution import simulator as simulator_module
from selfevo.evolution.simulator import Fidelity


def _small_fidelities(monkeypatch):
    monkeypatch.setitem(
        simulator_module.FIDELITIES,
        "full",
        Fidelity("full", epochs=4, train_samples=1200, patience=2, cosine=True, measure_latency=True),
    )
    monkeypatch.setitem(
        simulator_module.FIDELITIES,
        "proxy",
        Fidelity("proxy", epochs=2, train_samples=800, patience=99, cosine=False),
    )
    monkeypatch.setitem(
        simulator_module.FIDELITIES,
        "probe",
        Fidelity("probe", epochs=1, train_samples=500, patience=99, cosine=False),
    )


def test_agent_runs_and_saves_artifacts(workload, tmp_out, monkeypatch):
    _small_fidelities(monkeypatch)
    out = tmp_out / "run"
    agent = EvolveAgent(
        workload,
        AgentConfig(
            max_rounds=1,
            proxy_top_k=2,
            verify_top_k=1,
            enable_prediction=False,
            use_pattern=False,
            save_models=False,
            output_dir=str(out),
            verbose=False,
        ),
    )
    run = agent.run()
    assert run.final["test_accuracy"] >= 0.0
    assert run.baseline["params"] > 0
    assert run.ledger["entries"]
    assert (out / "run.json").exists()
    assert (out / "ledger.json").exists()
    assert run.stop_reason
    assert run.cost["evaluations"] >= 1


def test_agent_config_quick():
    cfg = AgentConfig.quick(seed=2)
    assert cfg.max_rounds == 1
    assert cfg.verify_top_k == 1
    assert "seed2" in (cfg.output_dir or "")
