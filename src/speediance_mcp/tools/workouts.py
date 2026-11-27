from __future__ import annotations

from mcp.server.mcpserver.exceptions import ToolError

from ..library import accessory_names, summarize_exercise, variant_id
from ..speediance.client import Rejected
from ..speediance.writes import build_template, read_template, sets_for_kind, validate_sets, verify
from ._common import resolve_group

MAX_NAME = 60
# templatePresetId values whose stored weights are the real, explicit loads (lb: -1, kg: 1).
# Any other preset is a Speediance preset/RM load whose stored weights can't be rebuilt safely.
EXPLICIT_PRESETS = (-1, 0, 1)


def _explicit_preset(preset) -> bool:
    if preset is None or preset == "":
        return True
    try:
        return int(preset) in EXPLICIT_PRESETS
    except (TypeError, ValueError):
        return False


def _row_by_code(app, handle) -> dict:
    """A template by its `code` (preferred — it survives edits) or its current numeric id."""
    key = str(handle if handle is not None else "").strip()
    for row in app.api.templates():
        if row.get("code") == key or str(row.get("id")) == key:
            return row
    raise ToolError(f"No workout template {key!r}. Call list_my_workouts for current codes.")


def _by_variant(app) -> dict:
    out = {}
    for raw in app.api.library():
        for variant in raw.get("actionLibraryList") or []:
            out[variant.get("id")] = raw
    return out


def _custom_index(app) -> dict:
    """actionLibraryId -> the user's own custom movements, found inside their templates. Speediance
    has no known endpoint that lists them, and they are never in the library."""
    variants, out = _by_variant(app), {}
    for row in app.api.templates():
        for ex in read_template(app.api.template(row["code"]) or {})["exercises"]:
            vid = ex["actionLibraryId"]
            if vid is None or ex["groupId"] is None or (vid in variants and not ex["isCustom"]):
                continue
            entry = out.setdefault(vid, {"actionLibraryId": vid, "groupId": ex["groupId"], "name": ex["name"],
                                         "kind": ex["storedKind"], "custom": True, "templates": []})
            entry["unilateral"] = entry.get("unilateral") or any(s["side"] for s in ex["sets"])
            entry["templates"].append({"code": row.get("code"), "name": row.get("name")})
    return out


def list_custom_movements(app) -> dict:
    """The user's own custom movements (made in the Speediance app), with the workout templates that
    use them. Only movements already placed in at least one template can be found — Speediance has
    no known endpoint that lists them. Use the actionLibraryId with create/update_workout."""
    rows = list(_custom_index(app).values())
    return {"count": len(rows), "movements": rows,
            "note": "A custom movement that isn't in any template yet won't appear here; add it once in the app."}


def list_my_workouts(app) -> dict:
    """The user's saved custom workout templates. Use a template's `code` with get_workout,
    update_workout, delete_workout or schedule_workout."""
    rows = app.api.templates()
    return {"workouts": [{"id": r.get("id"), "code": r.get("code"), "name": r.get("name"),
                          "exercises": r.get("actionNum"), "durationMinute": r.get("durationMinute")} for r in rows],
            "slots": {"used": len(rows), "limit": None, "left": None},
            "note": "Speediance caps how many custom workouts an account holds, but no known endpoint reports the "
                    "cap. If a create is rejected for being over it, update or delete an existing template — "
                    "never delete one without asking the user."}


def get_workout(app, code: str) -> dict:
    """A template's full prescription: exercises in order, each set's reps (or seconds), weight,
    Vita level, side and rest. Weights are in displayUnit."""
    row = _row_by_code(app, code)
    detail = app.api.template(row["code"])
    if not detail:
        raise ToolError(f"Speediance returned no detail for template {code!r}.")
    workout = read_template(detail)
    variants = _by_variant(app)
    for exercise in workout["exercises"]:
        raw = variants.get(exercise["actionLibraryId"])
        stored, custom = exercise.pop("storedKind"), exercise.pop("isCustom") or raw is None
        exercise["kind"] = summarize_exercise(raw)["kind"] if raw else stored
        exercise["sets"] = sets_for_kind(exercise["kind"], exercise["sets"])
        if custom:
            exercise["custom"] = True
    return {**workout, "displayUnit": app.api.unit,
            "note": "Each exercise can be passed back to update_workout as-is (it carries actionLibraryId)."}


def _as_int(value, field: str, number: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ToolError(f"exercises[{number}].{field} must be a whole number.") from None


def _norm(text) -> str:
    return " ".join(str(text or "").lower().split())


def _resolve_one(app, exercise: dict, number: int, raw_by_id: dict, customs) -> tuple[dict, int]:
    """(movement, variant id) for one exercise spec: by actionLibraryId (as get_workout returns it),
    group_id or name — library first, then the user's custom movements."""
    vid = exercise.get("action_library_id") or exercise.get("actionLibraryId")
    if vid:
        vid = _as_int(vid, "actionLibraryId", number)
        raw = _by_variant(app).get(vid)
        if raw is not None:
            return summarize_exercise(raw, accessory_names(app.api.accessories())), vid
        if vid in customs():
            return customs()[vid], vid
        raise ToolError(f"exercises[{number}]: no library or custom movement with actionLibraryId {vid}.")
    group_id = _as_int(exercise.get("group_id") or exercise.get("groupId") or 0, "group_id", number)
    name = str(exercise.get("name") or "")
    custom = next((c for c in customs().values()
                   if (group_id and c["groupId"] == group_id) or (not group_id and _norm(c["name"]) == _norm(name))),
                  None) if (group_id or name) else None
    if custom:
        return custom, custom["actionLibraryId"]
    item = resolve_group(app, name, group_id)
    vid = variant_id(raw_by_id.get(item["groupId"]) or {})
    if vid is None:
        raise ToolError(f"{item['name']} has no playable variant in the library.")
    return item, vid


def _resolve_specs(app, exercises) -> list[dict]:
    if not isinstance(exercises, list) or not exercises:
        raise ToolError("exercises must be a non-empty list.")
    raw_by_id = {raw.get("id"): raw for raw in app.api.library()}
    cache: dict = {}
    customs = lambda: cache.setdefault("c", _custom_index(app))  # noqa: E731 — fetched only when needed
    specs = []
    for number, exercise in enumerate(exercises, 1):
        if not isinstance(exercise, dict):
            raise ToolError(f"exercises[{number}] must be an object.")
        item, vid = _resolve_one(app, exercise, number, raw_by_id, customs)
        raw_rest = exercise.get("rest_seconds")
        rest_seconds = 60 if raw_rest is None else _as_int(raw_rest, "rest_seconds", number)
        try:
            sets = validate_sets(item["kind"], exercise.get("sets"), rest_seconds)
        except ValueError as exc:
            raise ToolError(f"{item['name']}: {exc}.") from None
        specs.append({"groupId": item["groupId"], "variantId": vid, "name": item["name"], "kind": item["kind"],
                      "unilateral": item["unilateral"], "sets": sets,
                      "sportMode": exercise.get("sportMode"),
                      "selectCompletionMethod": exercise.get("selectCompletionMethod")})
    return specs


def _specs_from_stored(app, detail: dict) -> list[dict]:
    variants = _by_variant(app)
    names = accessory_names(app.api.accessories())
    specs = []
    for exercise in read_template(detail)["exercises"]:
        raw = variants.get(exercise["actionLibraryId"])
        if raw is not None:
            item = summarize_exercise(raw, names)
        elif exercise["groupId"] is not None:  # the user's custom movement: rebuild it from its own entry
            item = {"groupId": exercise["groupId"], "name": exercise["name"], "kind": exercise["storedKind"],
                    "unilateral": any(s["side"] for s in exercise["sets"])}
        else:
            raise ToolError(f"Can't rebuild '{exercise['name']}' — it's no longer in the library. "
                            "Pass the full exercises list instead.")
        preset_load = not _explicit_preset(exercise.get("presetId"))
        if item["kind"] == "reps" and not preset_load:
            preset_load = any(not s["weight"] for s in exercise["sets"])
        if preset_load:
            raise ToolError(f"Can't safely rebuild '{item['name']}' — it was built with a Speediance preset/RM load "
                            "(or has no stored weight), so a name-only update could zero its loads; "
                            "pass the full exercises list instead.")
        sets = sets_for_kind(item["kind"], exercise["sets"])
        try:
            validated = validate_sets(item["kind"], sets)
        except ValueError as exc:
            raise ToolError(f"Can't safely rebuild '{item['name']}' from its stored form ({exc}) — "
                            "pass the full exercises list instead.") from None
        specs.append({"groupId": item["groupId"], "variantId": exercise["actionLibraryId"], "name": item["name"],
                      "kind": item["kind"], "unilateral": item["unilateral"], "sets": validated,
                      "sportMode": exercise.get("sportMode"),
                      "selectCompletionMethod": exercise.get("selectCompletionMethod")})
    return specs


def _avoided_flags(app, specs: list[dict]) -> dict:
    """Any spec whose groupId the user has marked ⊘avoided, so the caller can tell them."""
    marks = app.memory.marks()
    avoided = [{"groupId": s["groupId"], "name": s["name"], "reason": marks[s["groupId"]]["reason"]}
              for s in specs if marks.get(s["groupId"], {}).get("mark") == "avoided"]
    if not avoided:
        return {}
    names = ", ".join(a["name"] for a in avoided)
    return {"avoidedExercises": avoided,
            "avoidedWarning": f"This workout includes exercises the user marked as avoided: {names}. "
                              "Tell the user."}


def _fact_guard(app) -> dict:
    """The user's hard constraints and uncurated legacy facts, so the caller re-checks the workout."""
    digest = app.memory.fact_digest()
    out = {}
    hard = [{"id": f["id"], "text": f["text"], **({"scope": f["scope"]} if f.get("scope") else {})}
            for f in digest["constraints"]["hard"]]
    if hard:
        out["hardConstraints"] = hard
    if digest["legacyUnreviewed"]:
        out["legacyUnreviewed"] = digest["legacyUnreviewed"]
    return out


def _verified(app, body: dict, row: dict) -> dict:
    mismatches = verify(body, app.api.template(row["code"]))
    out = {"id": row.get("id"), "code": row.get("code"), "name": row.get("name"),
           "verified": not mismatches, "exercises": len(body["actionLibraryList"])}
    if mismatches:
        out["mismatches"] = mismatches
        out["warning"] = "The saved template doesn't match what was sent — check it in the Speediance app before training."
    return out


def _clean_name(name) -> str:
    name = str(name or "").strip()
    if not name or len(name) > MAX_NAME:
        raise ToolError(f"name must be 1-{MAX_NAME} characters.")
    return name


def create_workout(app, name: str, exercises: list[dict]) -> dict:
    """Create a custom workout template. `exercises` is an ordered list of
    {"name": "..." or "group_id": N or "actionLibraryId": N, "sets": [...], "rest_seconds": 60}.
    Names and ids also match the user's custom movements (see list_custom_movements). Sets by movement kind:
    reps -> {"reps": 10, "weight": 50}; timed -> {"seconds": 45}; Vita (level) -> {"seconds": 30, "level": 12}.
    Optional per set: "side" 1=left / 2=right (unilateral moves alternate automatically), "rest".
    Weights are in displayUnit. The template is read back after saving; verified:false means Speediance
    stored something different — tell the user. Never program a ⊘avoided movement unless asked by name.
    The reply carries the user's hardConstraints and legacyUnreviewed facts when there are any.
    Re-check these against the workout before telling the user it's done."""
    name = _clean_name(name)
    specs = _resolve_specs(app, exercises)
    avoided = _avoided_flags(app, specs)
    before = {r.get("id") for r in app.api.templates()}
    body = build_template(name, specs, unit=app.api.unit, device_type=app.api.device_type)
    try:
        app.api.save_template(body)
    except Rejected as exc:
        raise ToolError(f"Speediance rejected the workout: {exc.api_message or f'code {exc.code}'}. "
                        "If your account is at its custom-workout limit, update or delete an existing template "
                        "(ask the user before deleting).") from None
    created = [r for r in app.api.templates() if r.get("id") not in before and r.get("name") == name]
    if not created:
        raise ToolError("Speediance accepted the workout but it isn't in your list yet — check list_my_workouts "
                        "before retrying, to avoid a duplicate.")
    return {**_verified(app, body, max(created, key=lambda r: r.get("id") or 0)), **avoided, **_fact_guard(app)}


def update_workout(app, template_id: str | int, name: str | None = None, exercises: list[dict] | None = None) -> dict:
    """Edit a template in place (an edit never uses a new slot). `template_id` is its `code` (preferred)
    or numeric id. Omitted fields keep their current value; `exercises`, when given, replaces the whole
    list (same format as create_workout) — start from get_workout: its exercises can be passed back
    unchanged (they carry actionLibraryId, custom movements included). To add one movement to several
    templates, use add_exercise_to_workouts instead. Verified by read-back.
    The reply carries the user's hardConstraints and legacyUnreviewed facts when there are any.
    Re-check these against the workout before telling the user it's done."""
    row = _row_by_code(app, template_id)
    if exercises is None:
        detail = app.api.template(row["code"])
        if not detail:
            raise ToolError(f"Speediance returned no detail for template {template_id!r}.")
        specs = _specs_from_stored(app, detail)
    else:
        specs = _resolve_specs(app, exercises)
    # Only a newly-supplied name is cleaned/validated; an unchanged existing name (possibly
    # longer than MAX_NAME, e.g. from the app) must not block an exercises-only update.
    new_name = _clean_name(name) if name is not None else str(row.get("name") or "")
    return _save_existing(app, row, specs, new_name)


def add_exercise_to_workouts(app, template_ids: list[str], exercise: dict, position: int | None = None,
                             skip_if_present: bool = True) -> dict:
    """Add ONE exercise to several saved templates at once (e.g. the same finisher at the end of
    every evening workout), keeping everything already in each template. `template_ids` are codes
    (preferred) or numeric ids. `exercise` uses the create_workout format, or an actionLibraryId from
    get_workout / list_custom_movements (custom movements work too). `position` is 1-based; omit it
    to append. Templates already containing the movement are skipped unless skip_if_present=false.
    Each template is saved and verified on its own; one failure doesn't stop the rest."""
    if not isinstance(template_ids, list) or not template_ids:
        raise ToolError("template_ids must be a non-empty list of template codes.")
    new = _resolve_specs(app, [exercise])[0]
    results = []
    for handle in template_ids:
        try:
            row = _row_by_code(app, handle)
            specs = _specs_from_stored(app, app.api.template(row["code"]) or {"actionLibraryList": []})
            if skip_if_present and any(s["variantId"] == new["variantId"] for s in specs):
                results.append({"code": row["code"], "name": row.get("name"), "skipped": "already contains it"})
                continue
            at = len(specs) if position is None else max(0, min(int(position) - 1, len(specs)))
            results.append(_save_existing(app, row, specs[:at] + [new] + specs[at:], str(row.get("name") or "")))
        except ToolError as exc:
            results.append({"template": str(handle), "error": str(exc)})
    failed = [r for r in results if r.get("error") or r.get("verified") is False]
    return {"exercise": new["name"], "results": results, "allVerified": not failed}


def _save_existing(app, row: dict, specs: list[dict], new_name: str) -> dict:
    """Save `specs` over an existing template in place, then verify by read-back."""
    avoided = _avoided_flags(app, specs)
    # An in-place edit keeps the code but re-inserts the row under a NEW numeric id (verified live
    # 2026-09-27), so a duplicate shows up as a new CODE, not a new id.
    before_codes = {r.get("code") for r in app.api.templates()}
    body = build_template(new_name, specs, unit=app.api.unit, device_type=app.api.device_type, template_id=row["id"])
    app.api.save_template(body)
    rows_after = app.api.templates()
    matching = next((r for r in rows_after if r.get("code") == row["code"]), None)
    new_rows = [r for r in rows_after if r.get("code") not in before_codes]

    problems = []
    if matching is None:
        problems.append(f"template {row['code']!r} is no longer listed after the update — it may have "
                        "been replaced.")
    elif matching.get("name") != new_name:
        problems.append(f"name sent {new_name!r} but Speediance shows {matching.get('name')!r}.")
    if new_rows:
        problems.append("Speediance created a new template instead of editing this one (new code "
                        f"{new_rows[0].get('code')}) — check list_my_workouts for a duplicate.")

    # Don't fabricate the name when the row is missing; report the mismatch instead.
    result_row = {"id": matching.get("id") if matching else row["id"], "code": row["code"],
                  "name": matching.get("name") if matching else None}
    out = {**_verified(app, body, result_row), **avoided, **_fact_guard(app)}
    if problems:
        out["verified"] = False
        out["mismatches"] = problems + out.get("mismatches", [])
        out["warning"] = ("The update didn't apply as expected — check list_my_workouts and the "
                          "Speediance app before training.")
    return out


def delete_workout(app, template_id: str | int) -> dict:
    """Permanently delete a custom template, by `code` (preferred) or numeric id. Not reversible —
    only when the user asked for it."""
    row = _row_by_code(app, template_id)
    app.api.delete_template(row["id"])
    return {"deleted": True, "code": row["code"], "name": row.get("name")}
