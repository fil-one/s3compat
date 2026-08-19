from pathlib import Path


def test_enterprise_workflow_is_manual_pinned_and_disabled_by_default() -> None:
    workflow = Path(".github/workflows/enterprise-validation.yml").read_text()
    assert "workflow_dispatch:" in workflow
    assert "schedule:" not in workflow
    assert "cron:" not in workflow
    assert "ENTERPRISE_VALIDATION_ENABLED == 'true'" in workflow
    assert "permissions:\n  contents: read" in workflow
    assert "cancel-in-progress: false" in workflow
    uses = [line.split("#", 1)[0].strip() for line in workflow.splitlines() if "uses:" in line]
    assert uses and all("@" in line and len(line.rsplit("@", 1)[1]) == 40 for line in uses)
    unit_section = workflow.split("- name: Unit tests", 1)[1].split("- name: Transport security validation", 1)[0]
    assert "secrets." not in unit_section
    transport_section = workflow.split("- name: Transport security validation", 1)[1].split("- name: Selected credentialed validation", 1)[0]
    assert "secrets." not in transport_section


def test_enterprise_readme_documents_gate_and_artifact_handling() -> None:
    readme = Path("enterprise/README.md").read_text()
    assert "ENTERPRISE_VALIDATION_ENABLED" in readme
    assert "## Artifact handling" in readme
