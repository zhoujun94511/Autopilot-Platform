"""Revision identity across design, artifact selection, retry and report synchronization."""
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from autopilot_platform.platform.auth import AuthContext
from autopilot_platform.platform.core.db import Base
from autopilot_platform.platform.core.models import ArtifactRow, JobRow, ProjectRow
from autopilot_platform.platform.design.design_schemas import LogicalCaseCreate, LogicalCaseEnqueueJobIn, LogicalCaseUpdate
from autopilot_platform.platform.services.design.automation_sync import apply_result_json_to_logical_cases
from autopilot_platform.platform.services.design.cases.crud import (
    RevisionConflict, create_logical_case, get_logical_case, update_logical_case,
)
from autopilot_platform.platform.services.design.enqueue import AmbiguousEntries, enqueue_approved_cases_job
from autopilot_platform.platform.services.execution.jobs.lifecycle import retry_job


@pytest.fixture
def design(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path/'design.db'}")
    Base.metadata.create_all(engine)
    root = tmp_path / "artifact"
    root.mkdir()
    admin = AuthContext(kind="user", user_id="admin", username="admin", role="admin")
    with Session(engine) as db:
        db.add_all([ProjectRow(id="p"), ArtifactRow(id="a", project_id="p", extract_path=str(root), manifest_status="valid")])
        db.commit()
        case = create_logical_case(db, LogicalCaseCreate(
            project_id="p", title="Checkout", logical_steps=["Submit"],
            review_status="APPROVED", automation_status="EXECUTABLE",
        ), admin)
        yield db, admin, case, root
    engine.dispose()


def body(case, **extra):
    return LogicalCaseEnqueueJobIn(project_id="p", artifact_id="a", platform="http",
                                   logical_case_ids=[case.logical_case_id], **extra)


def write_case(root, path, case, revision):
    (root/path).write_text(json.dumps({"name": path, "logical_case_id": case.logical_case_id,
                                       "revision_id": revision}), encoding="utf-8")


def test_content_review_and_evidence_are_revision_scoped(design):
    db, admin, original, root = design
    cid, rev = original.logical_case_id, original.revision_id
    write_case(root, "checkout.tc.yaml", original, rev)
    queued = enqueue_approved_cases_job(db, body(original), admin)
    assert db.get(JobRow, queued.id).design_case_revisions == {cid: rev}
    unchanged = update_logical_case(db, cid, LogicalCaseUpdate(priority="P1", review_status="APPROVED"), admin)
    assert unchanged.revision_id == rev
    edited = update_logical_case(db, cid, LogicalCaseUpdate(expected_results=["Receipt shown"], expected_revision_id=rev), admin)
    assert edited.revision_id != rev and edited.review_status == "AI_DRAFT"
    assert edited.automation_status == "PENDING_VERIFY"
    for status in ["passed", "failed"]:
        payload = {"cases": [{"logical_case_id": cid, "revision_id": rev, "status": status}]}
        for pin in (None, {cid: rev}, {cid: edited.revision_id}):
            assert apply_result_json_to_logical_cases(db, payload, project_id="p", pinned_revisions=pin)["updated"] == 0
        payload["cases"][0].pop("revision_id")
        assert apply_result_json_to_logical_cases(db, payload, project_id="p")["updated"] == 0
    with pytest.raises(RevisionConflict):
        update_logical_case(db, cid, LogicalCaseUpdate(review_status="APPROVED", expected_revision_id=rev), admin)
    update_logical_case(db, cid, LogicalCaseUpdate(review_status="APPROVED", expected_revision_id=edited.revision_id), admin)
    with pytest.raises(ValueError, match="修订"):
        enqueue_approved_cases_job(db, body(original), admin)
    write_case(root, "current.tc.yaml", original, edited.revision_id)
    current = enqueue_approved_cases_job(db, body(original), admin)
    assert current.entry_paths == ["current.tc.yaml"]
    report = {"cases": [{"logical_case_id": cid, "revision_id": edited.revision_id, "status": "passed"}]}
    for steps in ([], [{"status": "PASS", "expected_result": "Receipt shown"}],
                  [{"status": "SKIP", "expected_result": "Receipt shown", "verification_status": "passed"}],
                  [{"status": "PASS", "expected_result": "Other check", "verification_status": "passed"}]):
        report["cases"][0].update(steps=steps, automation_status_evidence="EXECUTABLE")
        apply_result_json_to_logical_cases(db, report, project_id="p", pinned_revisions={cid: edited.revision_id})
        assert get_logical_case(db, cid).automation_status == "PENDING_VERIFY"
    report["cases"][0]["steps"] = [
        {"status": "PASS", "expected_result": "Receipt shown", "verification_status": "passed"}
    ]
    assert apply_result_json_to_logical_cases(db, report, project_id="p", pinned_revisions={cid: edited.revision_id})["updated"] == 1
    assert get_logical_case(db, cid).automation_status == "EXECUTABLE"
    job = db.get(JobRow, queued.id)
    job.status = "failed"
    db.commit()
    retry = retry_job(db, queued.id, auth=admin)
    assert db.get(JobRow, retry.id).design_case_revisions == {cid: rev}


def test_binding_coverage_and_ambiguous_entry_selection(design):
    db, admin, case, root = design
    cid, rev = case.logical_case_id, case.revision_id
    for name in ("first.tc.yaml", "second.tc.yaml"):
        write_case(root, name, case, rev)
    with pytest.raises(AmbiguousEntries) as error:
        enqueue_approved_cases_job(db, body(case), admin)
    assert error.value.choices == {cid: ["first.tc.yaml", "second.tc.yaml"]}
    (root/"bindings").mkdir()
    bind_path = root/"bindings"/f"{cid}.json"
    bind_path.write_text(json.dumps({"revision_id": rev, "steps": {}}))
    selected = body(case, entry_paths_by_case={cid: "second.tc.yaml"})
    job = enqueue_approved_cases_job(db, selected, admin)
    assert job.entry_paths == ["second.tc.yaml"] and any("0/1" in w for w in job.warnings)
    iid = case.intent_steps[0]["id"]
    bind_path.write_text(json.dumps({"revision_id": rev, "steps": {iid: {"revision_id": rev, "resolver": "manual", "keyword_id":"http_request"}}}))
    assert not any("Binding" in w for w in enqueue_approved_cases_job(db, selected, admin).warnings)
    write_case(root, "first.tc.yaml", case, "")
    write_case(root, "second.tc.yaml", case, "unrelated")
    legacy = enqueue_approved_cases_job(db, body(case), admin)
    assert legacy.entry_paths == ["first.tc.yaml"] and any("旧制品" in w for w in legacy.warnings)
    evidence = {"cases": [{"logical_case_id": cid, "status": "passed", "revision_id": rev}]}
    assert apply_result_json_to_logical_cases(db, evidence, project_id="p",
        pinned_revisions=db.get(JobRow, legacy.id).design_case_revisions)["updated"] == 0
    newer = update_logical_case(db, cid, LogicalCaseUpdate(expected_results=["Changed"]), admin)
    update_logical_case(db, cid, LogicalCaseUpdate(review_status="APPROVED", expected_revision_id=newer.revision_id), admin)
    with pytest.raises(AmbiguousEntries) as result:
        enqueue_approved_cases_job(db, body(case), admin)
    assert result.value.choices[cid] == ["first.tc.yaml"]
    picked_legacy = enqueue_approved_cases_job(db, body(case, entry_paths_by_case={cid:"first.tc.yaml"}), admin)
    assert db.get(JobRow, picked_legacy.id).design_case_revisions == {cid: ""}


@pytest.mark.parametrize("zip_only", [False, True])
def test_enqueue_counts_selected_artifact_assertions_and_nested_steps(design, zip_only, monkeypatch):
    from zipfile import ZipFile
    from autopilot_platform.ap.mgmt.binding_coverage import binding_coverage

    db, admin, case, root = design
    cid, rev = case.logical_case_id, case.revision_id
    node = {"step": "intent_act", "params": {"intent_id": "s1", "action": "click", "target":"Pay", "text":"Pay"}}
    oracle = {"step": "intent_act", "params": {"intent_id":"expect-1", "action":"assert", "target":"Receipt"}}
    manual = {"step":"intent_act", "params":{"intent_id":"expect-2", "manual_expectation":"Reconcile"}}
    actual = {"logical_case_id":cid, "revision_id":rev, "shells":{"case":[node,
        {"step":"group","children":[oracle,manual]}, {"step":"group","is_run":False,"children":[oracle]}]}}
    (root/"run.tc.yaml").write_text(json.dumps(actual))
    (root/"bindings").mkdir()
    (root/"bindings"/f"{cid}.json").write_text(json.dumps({"revision_id":rev, "steps":{
        "s1":{"resolver":"manual","keyword_id":"web_element_click","revision_id":rev},
        "expect-1":{"resolver":"manual","keyword_id":"web_verify_text","revision_id":rev,"provisional":True},
    }}))
    assert binding_coverage(root,cid,actual) == (3,1)
    if zip_only:
        monkeypatch.setenv("MC_ARTIFACTS_DIR", str(root.parent))
        archive_path = root.parent/"artifact.zip"
        with ZipFile(archive_path,"w") as archive:
            for path in root.rglob("*"):
                if path.is_file():
                    archive.write(path, str(path.relative_to(root)))
        art = db.get(ArtifactRow,"a")
        art.extract_path=""
        art.stored_path=str(archive_path)
        db.commit()
    queued = enqueue_approved_cases_job(db, body(case), admin)
    assert any("1/3" in w and "临时绑定 1" in w for w in queued.warnings)
