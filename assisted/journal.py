"""Evidence that Codex used a result and the guidance derived from it."""

import json
import time

from .storage import Unavailable, transaction


def statistics(db, project, category=None):
    conditions, args = [], []
    if project:
        conditions.append("t.project=?")
        args.append(project)
    if category is not None:
        conditions.append("t.category=?")
        args.append(category)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    return [dict(row) for row in db.execute(
        """SELECT t.category, count(*) AS tasks, sum(t.status='completed') AS completed,
                  sum(t.status='failed') AS failed, sum(t.status='cancelled') AS cancelled,
                  count(v.task) AS reviewed, sum(CASE WHEN v.decision='useful' THEN 1 ELSE 0 END) AS useful
           FROM assistant_tasks t LEFT JOIN assistant_verdicts v ON t.id=v.task"""
        + where + " GROUP BY t.category ORDER BY t.category", args)]


def recommendation(useful, reviewed, completed, failed):
    attempts = completed + failed
    if attempts >= 3 and failed * 2 >= attempts:
        return "delegate_selectively"
    if reviewed < 3:
        return "insufficient_evidence"
    if useful * 3 >= reviewed * 2:
        if attempts >= 3 and failed * 3 > attempts:
            return "mixed_results"
        return "prefer_when_relevant"
    if useful * 3 <= reviewed:
        return "delegate_selectively"
    return "mixed_results"


def recommend(row):
    return recommendation(row["useful"], row["reviewed"], row["completed"], row["failed"])


def routing(db, project):
    return [row | {"recommendation": recommend(row)}
            for row in statistics(db, project)]


def advice(project, overall):
    selected = {row["category"]: row for row in overall if row["recommendation"] != "insufficient_evidence"}
    selected.update({row["category"]: row for row in project if row["recommendation"] != "insufficient_evidence"})
    phrases = {
        "prefer_when_relevant": "Use Z.ai when the task fits these categories",
        "delegate_selectively": "Delegate these categories when there is a specific reason to expect value",
        "mixed_results": "Consider the details of the task before delegating these categories",
    }
    sentences = []
    for decision, phrase in phrases.items():
        names = sorted(category for category, row in selected.items() if row["recommendation"] == decision)
        if names:
            sentences.append(f"{phrase}: {json.dumps(names, ensure_ascii=False)}.")
    return " ".join(sentences)


def record(db, project, task, decision, evidence, review_seconds, saved_seconds, severity=None):
    decision = {"accepted": "useful", "known": "not_useful", "rejected": "not_useful",
                "false_positive": "not_useful"}.get(decision, decision)
    if decision not in ("useful", "not_useful") or not evidence.strip():
        raise Unavailable("verdict_required", "Use useful or not_useful and explain the observed outcome")
    if any(value is not None and (type(value) is not int or not 0 <= value <= 2**63 - 1)
           for value in (review_seconds, saved_seconds)):
        raise Unavailable("invalid_duration", "Durations must be nonnegative integers")
    values = (decision, evidence, review_seconds, saved_seconds)
    with transaction(db):
        row = db.execute("SELECT category, status FROM assistant_tasks WHERE id=? AND project=?",
                         (task, project)).fetchone()
        if row is None:
            raise Unavailable("unknown_task", task)
        if row["status"] != "completed":
            raise Unavailable("result_unavailable", f"Task {task} has status {row['status']}")
        category = row["category"]
        scopes = (project, "")
        previous = {}
        for scope in scopes:
            stats, = statistics(db, scope, category)
            previous[scope] = recommend(stats)
        old = db.execute("""SELECT decision, evidence, review_seconds, estimated_saved_seconds
                            FROM assistant_verdicts WHERE task=?""", (task,)).fetchone()
        old_details = db.execute("SELECT severity FROM assistant_verdict_details WHERE task=?", (task,)).fetchone()
        current_severity = old_details["severity"] if old_details else None
        if old and tuple(old) == values and (severity is None or current_severity == severity):
            return {"id": task, "decision": decision, "guidance_changes": []}
        now = time.time()
        if severity is not None:
            db.execute("""INSERT INTO assistant_verdict_details VALUES (?, ?)
                          ON CONFLICT(task) DO UPDATE SET severity=excluded.severity""", (task, severity))
        db.execute("""INSERT INTO assistant_verdicts VALUES (?, ?, ?, ?, ?, ?)
                      ON CONFLICT(task) DO UPDATE SET decision=excluded.decision, evidence=excluded.evidence,
                      review_seconds=excluded.review_seconds,
                      estimated_saved_seconds=excluded.estimated_saved_seconds, updated=excluded.updated""",
                   (task, *values, now))
        changes = []
        for scope in scopes:
            stats, = statistics(db, scope, category)
            after = recommend(stats)
            if after != previous[scope]:
                db.execute("""INSERT INTO assistant_guidance(project, category, at, task, previous, recommendation, useful, reviewed)
                              VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                           (scope, category, now, task, previous[scope], after, stats["useful"], stats["reviewed"]))
                changes.append({"project": scope or None, "category": category, "recommendation": after,
                                "useful": stats["useful"], "reviewed": stats["reviewed"]})
    return {"id": task, "decision": decision, "guidance_changes": changes}


def last_execution(db, project):
    where = " AND t.project=?" if project else ""
    args = (project,) if project else ()
    row = db.execute("""
        SELECT t.id, t.status, t.model AS requested_model, o.reported_models, t.exit_code, t.reason, t.ended
        FROM assistant_tasks t LEFT JOIN assistant_task_options o ON o.task=t.id
        WHERE t.ended IS NOT NULL AND t.status IN ('failed', 'completed')
    """ + where + " ORDER BY t.ended DESC, t.id DESC LIMIT 1", args).fetchone()
    if row is None:
        return None
    return dict(row) | {"reported_models": json.loads(row["reported_models"] or "[]")}


def impact(db, project, redact, limit=250, offset=0):
    if not 1 <= limit <= 2000 or not 0 <= offset <= 2**63 - 1:
        raise Unavailable("invalid_page", "Use a limit from 1 to 2000 and a nonnegative offset")
    condition, params = (" WHERE t.project=?", (project,)) if project else ("", ())
    page = [dict(row) for row in db.execute("""
        SELECT t.id,t.project,t.session,t.category,t.prompt,t.model,
               CASE WHEN o.cancel_requested IS NOT NULL AND t.status IN ('queued', 'running')
                 THEN 'cancelling' ELSE t.status END AS status,
               t.created,t.started,t.ended,t.reason,t.exit_code,
               o.independent,o.review_minutes,o.saved_minutes,o.reported_models,
               v.decision,v.evidence,v.review_seconds,v.estimated_saved_seconds,v.updated AS reviewed_at,
               d.severity AS verified_severity
        FROM assistant_tasks t LEFT JOIN assistant_verdicts v ON t.id=v.task
        LEFT JOIN assistant_task_options o ON t.id=o.task
        LEFT JOIN assistant_verdict_details d ON t.id=d.task
    """ + condition + " ORDER BY t.created, t.id LIMIT ? OFFSET ?", (*params, limit + 1, offset))]
    for row in page:
        row["prompt"] = redact(row["prompt"])
        row["evidence"] = redact(row["evidence"])
        row["verified_severity"] = redact(row["verified_severity"])
        row["independent"] = bool(row["independent"]) if row["independent"] is not None else None
        row["reported_models"] = json.loads(row["reported_models"] or "[]")
    guidance_condition, guidance_params = (" WHERE project IN ('',?)", (project,)) if project else ("", ())
    history = [dict(row) for row in db.execute("SELECT * FROM assistant_guidance" + guidance_condition +
                                               " ORDER BY id LIMIT ? OFFSET ?", (*guidance_params, limit + 1, offset))]
    return {"project_routing": routing(db, project), "global_routing": routing(db, ""),
            "tasks": page[:limit], "guidance_history": history[:limit],
            "next_offset": offset + limit if len(page) > limit or len(history) > limit else None}
