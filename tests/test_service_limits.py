import json
from pathlib import Path

import pytest

from lib.service_limits import Budget, probe_presigned_expiry


def test_budget_fails_before_exceeding_any_ceiling() -> None:
    budget = Budget(max_requests=6, max_bytes=10, max_cost_usd=0.001)
    budget.consume(bytes=10)
    with pytest.raises(RuntimeError, match="BudgetExceeded"):
        budget.consume()
    assert budget.requests == 1
    assert budget.bytes == 10


def test_cleanup_can_use_reserved_requests_after_primary_budget_exhaustion() -> None:
    budget = Budget(max_requests=6, max_bytes=10, max_cost_usd=0.001)
    budget.consume()
    with pytest.raises(RuntimeError, match="BudgetExceeded"):
        budget.consume()
    budget.consume(cleanup=True)
    assert budget.requests == 2


def test_cleanup_cost_is_reserved_from_primary_work() -> None:
    budget = Budget(max_requests=10, max_bytes=10, max_cost_usd=0.00003)
    budget.consume()
    with pytest.raises(RuntimeError, match="BudgetExceeded"):
        budget.consume()
    budget.consume(cleanup=True)
    assert budget.estimated_cost_usd == pytest.approx(0.00001)


def test_dry_run_makes_zero_provider_calls(tmp_path: Path, monkeypatch) -> None:
    import service_limits_test
    monkeypatch.setattr("sys.argv", ["service_limits_test.py", "--provider", "fixture", "--dry-run", "--output-dir", str(tmp_path)])
    monkeypatch.setattr(service_limits_test.boto3, "client", lambda *_a, **_k: pytest.fail("provider call in dry run"))
    assert service_limits_test.main() == 0
    result_path = next(tmp_path.glob("*_service_limits_report.json"))
    result = json.loads(result_path.read_text())
    assert result["summary"]["not_tested"] == 8
    internal = json.loads((tmp_path / "service-limits-internal.json").read_text())
    assert internal["audience"] == "internal"


class _FakeClient:
    def generate_presigned_url(self, operation, Params, ExpiresIn):
        return f"https://example.invalid/{Params['Key']}?expires={ExpiresIn}"


class _FakeSession:
    statuses: dict[str, int] = {}
    def __init__(self):
        self.trust_env = True
    def get(self, url, timeout):
        expires = url.rsplit("=", 1)[1]
        return type("Response", (), {"status_code": self.statuses[expires]})()


def _run_probe(monkeypatch, statuses: dict[str, int]) -> tuple[dict, Budget]:
    monkeypatch.setattr("lib.service_limits.requests.Session", _FakeSession)
    monkeypatch.setattr("lib.service_limits.time.sleep", lambda _s: None)
    _FakeSession.statuses = statuses
    budget = Budget(max_requests=10, max_bytes=10, max_cost_usd=0.001)
    return probe_presigned_expiry(_FakeClient(), "bucket", "run/key", budget), budget


def test_presigned_expiry_requires_passing_control_fetch(monkeypatch) -> None:
    check, budget = _run_probe(monkeypatch, {"60": 403, "1": 403})
    assert (check["state"], check["error_code"]) == ("error", "ControlFetchFailed")
    assert budget.requests == 1


def test_presigned_expiry_passes_only_when_expired_url_is_rejected(monkeypatch) -> None:
    check, budget = _run_probe(monkeypatch, {"60": 200, "1": 403})
    assert (check["state"], check["error_code"]) == ("passed", "ExpiredRejected")
    assert budget.requests == 2
    check, _ = _run_probe(monkeypatch, {"60": 200, "1": 200})
    assert (check["state"], check["error_code"]) == ("failed", "ExpiredAccepted")
