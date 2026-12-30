from __future__ import annotations

import datetime
import hashlib
import json
import math
from pathlib import Path
from typing import Any

import fastjsonschema
import yaml


MEASURED_FIELDS = {"sha256", "bytes", "durationSeconds", "width", "height", "fps", "codec"}


def _json_compatible(value: Any, where: str = "<root>") -> Any:
    """Normalize YAML values into JSON-compatible types or reject them.

    Unquoted YAML dates become ISO strings; non-finite floats and other
    non-JSON types are rejected here instead of crashing canonical hashing.
    """
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{where}: non-finite number cannot be canonically encoded")
        return value
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{where}: non-string key {key!r} cannot be canonically encoded")
            out[key] = _json_compatible(item, f"{where}.{key}")
        return out
    if isinstance(value, (list, tuple)):
        return [_json_compatible(item, f"{where}[{index}]") for index, item in enumerate(value)]
    raise ValueError(f"{where}: {type(value).__name__} cannot be canonically encoded")


def load_reference(path: Path) -> dict[str, Any]:
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path}: motion reference must be a mapping")
    return _json_compatible(value)


def canonical_json(value: Any) -> str:
    return json.dumps(_json_compatible(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def canonical_sha256(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _schema(root: Path) -> dict[str, Any]:
    return json.loads((root / "schemas" / "motion-reference-analysis.schema.json").read_text(encoding="utf-8"))


def _duplicates(values: list[str]) -> list[str]:
    seen: set[str] = set()
    dupes: set[str] = set()
    for value in values:
        if value in seen:
            dupes.add(value)
        seen.add(value)
    return sorted(dupes)


def _all_events(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [event for scene in data.get("scenes", []) for event in scene.get("movementEvents", [])]


def validate_motion_reference(path: Path, root: Path) -> list[str]:
    try:
        data = load_reference(path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return [str(exc)]

    try:
        fastjsonschema.compile(_schema(root))(data)
    except fastjsonschema.JsonSchemaException as exc:
        location = "/".join(str(part) for part in getattr(exc, "path", []) if part != "data") or "<root>"
        return [f"schema {location}: {exc.message}"]

    errors: list[str] = []
    observations = data.get("observations", [])
    scenes = data.get("scenes", [])
    events = _all_events(data)
    interpretations = data.get("interpretations", [])
    controls = data.get("directorControls", [])
    candidates = data.get("candidatePrimitives", [])
    subjects = data.get("subjectContinuity", [])

    analysis_runs = data.get("analysisRuns", [])
    id_groups = {
        "analysis run": [item["id"] for item in analysis_runs],
        "observation": [item["id"] for item in observations],
        "scene": [item["id"] for item in scenes],
        "movement event": [item["id"] for item in events],
        "subject continuity": [item["id"] for item in subjects],
        "interpretation": [item["id"] for item in interpretations],
        "director control": [item["id"] for item in controls],
        "candidate primitive": [item["id"] for item in candidates],
    }
    for label, values in id_groups.items():
        duplicate_ids = _duplicates(values)
        if duplicate_ids:
            errors.append(f"duplicate {label} ids: {duplicate_ids}")

    observation_by_id = {item["id"]: item for item in observations}
    observation_ids = set(observation_by_id)
    scene_ids = {item["id"] for item in scenes}
    event_ids = {item["id"] for item in events}
    control_ids = {item["id"] for item in controls}
    candidate_by_id = {item["id"]: item for item in candidates}
    analysis_run_ids = {item["id"] for item in analysis_runs}
    event_owner = {
        event["id"]: scene["id"]
        for scene in scenes for event in scene.get("movementEvents", [])
    }

    source = data.get("source", {})
    if source.get("mediaMeasurementStatus") != "measured":
        for field in sorted(MEASURED_FIELDS):
            if field in source:
                errors.append(f"unmeasured source cannot claim measured field {field}")
        # Nested sections (scene spans, event timing, ...) must not smuggle
        # exact measurements past the unmeasured gate either.
        def _measured_keys(value: Any, where: str) -> None:
            if isinstance(value, dict):
                for key, item in value.items():
                    if key in MEASURED_FIELDS:
                        errors.append(
                            f"unmeasured source cannot claim measured field {key} at {where}"
                        )
                    _measured_keys(item, f"{where}.{key}")
            elif isinstance(value, list):
                for index, item in enumerate(value):
                    _measured_keys(item, f"{where}[{index}]")
        _measured_keys(scenes, "scenes")
        _measured_keys(observations, "observations")

    def _check_provenance(owner: str, provenance: Any) -> None:
        if not isinstance(provenance, dict):
            return
        if provenance.get("kind") == "model-derived-observation" and provenance.get("sourceRef") not in analysis_run_ids:
            errors.append(f"{owner}: model provenance references unknown analysis run {provenance.get('sourceRef')}")

    for scene in scenes:
        _check_provenance(scene["id"], scene.get("provenance"))
        span_ref = (scene.get("temporalSpan") or {}).get("provenanceRef")
        if span_ref not in analysis_run_ids:
            errors.append(f"{scene['id']}: temporalSpan references unknown analysis run {span_ref}")
        for event in scene.get("movementEvents", []):
            _check_provenance(event["id"], event.get("provenance"))
    for observation in observations:
        _check_provenance(observation["id"], observation.get("provenance"))
    for subject in subjects:
        for state in subject.get("states", []):
            _check_provenance(state["id"], state.get("provenance"))

    for subject in subjects:
        if subject.get("sceneRef") not in scene_ids:
            errors.append(f"{subject['id']}: unknown scene {subject.get('sceneRef')}")
        state_ids = [state["id"] for state in subject.get("states", [])]
        duplicate_states = _duplicates(state_ids)
        if duplicate_states:
            errors.append(f"{subject['id']}: duplicate subject state ids: {duplicate_states}")

    for observation in observations:
        scene_ref = observation.get("sceneRef")
        event_ref = observation.get("eventRef")
        if scene_ref and scene_ref not in scene_ids:
            errors.append(f"{observation['id']}: unknown scene {scene_ref}")
        if event_ref and event_ref not in event_ids:
            errors.append(f"{observation['id']}: unknown event {event_ref}")
        elif scene_ref and event_ref and event_owner.get(event_ref) != scene_ref:
            errors.append(
                f"{observation['id']}: scene {scene_ref} disagrees with event {event_ref} "
                f"in scene {event_owner.get(event_ref)}"
            )

    for interpretation in interpretations:
        for ref in interpretation.get("evidence", []):
            if ref not in observation_ids:
                errors.append(f"{interpretation['id']}: unknown observation {ref}")

    for control in controls:
        for ref in control.get("evidence", []):
            if ref not in observation_ids:
                errors.append(f"{control['id']}: unknown observation {ref}")
        value_type = control.get("valueType")
        default = control.get("defaultValue")
        if value_type == "enum":
            allowed = control.get("allowedValues") or []
            if not allowed:
                errors.append(f"{control['id']}: enum control requires allowedValues")
            elif default is not None and default not in allowed:
                errors.append(f"{control['id']}: defaultValue {default!r} not in allowedValues")
        elif value_type == "number":
            low, high = control.get("min"), control.get("max")
            if not isinstance(low, (int, float)) or not isinstance(high, (int, float)):
                errors.append(f"{control['id']}: number control requires min and max")
            elif low > high:
                errors.append(f"{control['id']}: number control min {low} exceeds max {high}")
            elif default is not None and not (isinstance(default, (int, float)) and low <= default <= high):
                errors.append(f"{control['id']}: defaultValue {default!r} outside [{low}, {high}]")
        elif value_type == "boolean" and default is not None and not isinstance(default, bool):
            errors.append(f"{control['id']}: boolean control defaultValue must be boolean")
        elif value_type == "text" and default is not None and not isinstance(default, str):
            errors.append(f"{control['id']}: text control defaultValue must be text")

    paper_fold = data.get("paperFoldEvidence", {})
    if paper_fold.get("classification") == "true-origami-verified":
        verified_structural = False
        for ref in paper_fold.get("structuralEvidenceRefs", []):
            observation = observation_by_id.get(ref)
            if observation and observation.get("verificationStatus") == "human-verified":
                verified_structural = True
                break
        if not verified_structural:
            errors.append("true-origami-verified requires human-verified structural evidence")

    for candidate in candidates:
        for ref in candidate.get("evidence", []):
            if ref not in observation_ids:
                errors.append(f"{candidate['id']}: unknown observation {ref}")
        for control_ref in candidate.get("directorControls", []):
            if control_ref not in control_ids:
                errors.append(f"{candidate['id']}: unknown director control {control_ref}")
        if candidate.get("status") == "approved":
            approval = candidate.get("approval") or {}
            if not all(approval.get(key) for key in ("approvedBy", "approvedAt", "evidenceRefs")):
                errors.append(f"{candidate['id']}: approved primitive requires approval receipt")
            receipt_refs = approval.get("evidenceRefs")
            if not isinstance(receipt_refs, list) or not receipt_refs:
                errors.append(f"{candidate['id']}: approval receipt requires non-empty evidenceRefs")
                receipt_refs = []
            for ref in receipt_refs:
                if ref not in observation_ids:
                    errors.append(f"{candidate['id']}: approval receipt references unknown observation {ref}")
            for ref in [*candidate.get("evidence", []), *receipt_refs]:
                status = observation_by_id.get(ref, {}).get("verificationStatus")
                if status in {"rejected", "contested"}:
                    errors.append(f"{candidate['id']}: approved primitive cannot rely on {status} observation {ref}")

    gate = data.get("experimentGate", {})
    for ref in gate.get("candidatePrimitiveRefs", []):
        if ref not in candidate_by_id:
            errors.append(f"experiment gate references unknown candidate primitive {ref}")
    if gate.get("status") in {"executable", "completed"}:
        blocked = [
            ref for ref in gate.get("candidatePrimitiveRefs", [])
            if candidate_by_id.get(ref, {}).get("status") != "approved"
        ]
        if blocked:
            errors.append(
                f"experiment gate cannot be {gate['status']} while candidate primitives are unapproved: {blocked}"
            )

    return errors


def build_review_payload(data: dict[str, Any]) -> dict[str, Any]:
    guide = data.get("humanGuide", {})
    source = data.get("source", {})
    return {
        "canonicalDigest": canonical_sha256(data),
        "referenceId": data["referenceId"],
        "title": source.get("title", data["referenceId"]),
        "creator": source.get("creator"),
        "platform": source.get("platform"),
        "canonicalUrl": source.get("canonicalUrl"),
        "rightsStatus": source.get("rightsStatus"),
        "measurementStatus": source.get("mediaMeasurementStatus"),
        "point": guide.get("point", "Recover how the motion works, not just what it resembles."),
        "proofChain": guide.get(
            "proofChain",
            ["reference", "subject states", "scenes", "observations", "movement quality", "manner", "hypothesis", "director controls", "test"],
        ),
        "analysisRuns": data.get("analysisRuns", []),
        "directorVocabulary": data.get("directorVocabulary", []),
        "paperFoldEvidence": data.get("paperFoldEvidence", {}),
        "subjectContinuity": data.get("subjectContinuity", []),
        "scenes": data.get("scenes", []),
        "observations": data.get("observations", []),
        "interpretations": data.get("interpretations", []),
        "directorControls": data.get("directorControls", []),
        "candidatePrimitives": data.get("candidatePrimitives", []),
        "experimentGate": data.get("experimentGate", {}),
        "blockers": guide.get("blockers", []),
    }


def validate_standalone_motion_artifacts(root: Path) -> list[str]:
    """Validate standalone candidate/experiment/profile artifacts against
    their schemas and the embedded reference record they claim to mirror."""
    errors: list[str] = []
    references: dict[str, dict[str, Any]] = {}
    for path in sorted((root / "fixtures" / "motion-references").glob("*.yaml")):
        try:
            data = load_reference(path)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            errors.append(str(exc))
            continue
        references[data.get("referenceId", "")] = data

    candidate_schema = json.loads(
        (root / "schemas" / "motion-primitive-candidate.schema.json").read_text(encoding="utf-8")
    )
    validate_candidate = fastjsonschema.compile(candidate_schema)
    candidates: dict[str, dict[str, Any]] = {}
    for path in sorted((root / "motion-primitives" / "candidates").glob("*.yaml")):
        try:
            data = _json_compatible(yaml.safe_load(path.read_text(encoding="utf-8")))
            validate_candidate(data)
        except Exception as exc:  # schema/load boundary reports every artifact
            errors.append(f"{path.relative_to(root)}: {exc}")
            continue
        candidates[data["primitiveId"]] = data
        reference = references.get(data["sourceReference"])
        if reference is None:
            errors.append(f"{path.relative_to(root)}: unknown sourceReference {data['sourceReference']}")
            continue
        embedded = {item["id"]: item for item in reference.get("candidatePrimitives", [])}
        record = embedded.get(data["primitiveId"])
        if record is None:
            errors.append(f"{path.relative_to(root)}: primitive not embedded in {data['sourceReference']}")
            continue
        if data["status"] != record.get("status"):
            errors.append(f"{path.relative_to(root)}: status {data['status']} drifts from embedded {record.get('status')}")
        if set(data["evidenceRefs"]) != set(record.get("evidence", [])):
            errors.append(f"{path.relative_to(root)}: evidenceRefs drift from embedded candidate evidence")
        if set(data["directorControlRefs"]) != set(record.get("directorControls", [])):
            errors.append(f"{path.relative_to(root)}: directorControlRefs drift from embedded candidate controls")
        if data["status"] == "approved" and (data.get("promotionGate") or {}).get("status") != "approved":
            errors.append(f"{path.relative_to(root)}: approved primitive requires approved promotionGate")

    for path in sorted((root / "experiments" / "wan").glob("*.yaml")):
        try:
            data = _json_compatible(yaml.safe_load(path.read_text(encoding="utf-8")))
        except Exception as exc:
            errors.append(f"{path.relative_to(root)}: {exc}")
            continue
        for key in ("schemaVersion", "experimentId", "status", "primitiveRef", "sourceReference", "purpose", "blockers"):
            if not data.get(key):
                errors.append(f"{path.relative_to(root)}: missing {key}")
        if data.get("primitiveRef") not in candidates:
            errors.append(f"{path.relative_to(root)}: unknown primitiveRef {data.get('primitiveRef')}")
        elif data.get("sourceReference") != candidates[data["primitiveRef"]]["sourceReference"]:
            errors.append(f"{path.relative_to(root)}: sourceReference drifts from candidate")
        if data.get("status") not in {"planned", "planned-blocked", "blocked", "executable", "completed"}:
            errors.append(f"{path.relative_to(root)}: unknown status {data.get('status')}")
        if data.get("status") in {"executable", "completed"} and candidates.get(data.get("primitiveRef"), {}).get("status") != "approved":
            errors.append(f"{path.relative_to(root)}: {data['status']} experiment requires approved primitive")

    for path in sorted((root / "config" / "motion-analysis-profiles").glob("*.yaml")):
        try:
            data = _json_compatible(yaml.safe_load(path.read_text(encoding="utf-8")))
        except Exception as exc:
            errors.append(f"{path.relative_to(root)}: {exc}")
            continue
        for key in ("schemaVersion", "profileId", "title", "purpose", "questions"):
            if not data.get(key):
                errors.append(f"{path.relative_to(root)}: missing {key}")
        questions = data.get("questions") or {}
        if isinstance(questions, dict):
            for name, question in questions.items():
                if not isinstance(question, dict) or not question.get("prompt") or not question.get("whyItMatters"):
                    errors.append(f"{path.relative_to(root)}: question {name} requires prompt and whyItMatters")
    return errors
