"""Record the owner's allocation separately from descriptive experiment evidence."""
import json

from yt_playlist.rec import rec_params, scorecard


def decisions(store):
    return json.loads(store.settings.get_setting("ppr_experiment_decisions") or "[]")


def last_decision(store):
    history = decisions(store)
    return history[-1] if history else {}


def lifecycle(store):
    share = float(rec_params.get_param(store, "ppr_ab_share"))
    decision = last_decision(store)
    state = ("diversity" if decision.get("decision") == "diversity" and decision["share"] == share else
             "retired" if share == 0 and decision.get("decision") == "retire" else
             "shadow" if share == 0 else "retained" if share == 1 else "live")
    return {"state": state, "share": share, "decision": decision}


def decide(store, decision, cohort, reason, now, *, share=None):
    if decision not in {"promote", "diversity", "retire"} or not isinstance(reason, str) or not reason.strip():
        raise ValueError("Choose promote, diversity or retire and supply a reason.")
    if len(reason) > 2000 or not isinstance(cohort, str) or len(cohort) > 100:
        raise ValueError("Decision fields are too long.")
    with store.read_snapshot() as snapshot:
        rows, record = _prepare_decision(snapshot.store, decision, cohort, reason, now, share)
        # Resolve cohorts and encode retained evidence off the serving lock.
        # Publication rejects a concurrent evidence/settings change atomically.
        def publish():
            store.settings.publish_values(dict(rows))
        if not snapshot.publish_ordered(publish, validate_inputs=True):
            raise ValueError("Listening evidence or experiment settings changed. Review the report and try again.")
    return {"state": {"promote": "retained", "diversity": "diversity", "retire": "retired"}[decision],
            "share": record["share"], "decision": record}


def _prepare_decision(store, decision, cohort, reason, now, share):
    # Guard a concurrent allocation edit as well as the evidence/history reads.
    store.settings.get_setting(rec_params.SETTING_PREFIX + "ppr_ab_share")
    report = scorecard.experiment_report(store, max(0, now - 90 * 86400), now, now)
    return decision_values(report, decisions(store), decision, cohort, reason, now, share=share)


def decision_values(report, history, decision, cohort, reason, now, *, share=None):
    """Evaluate captured live evidence and encode the bounded retained decision."""
    arms = report["live"]
    ppr, cosine = arms.get(cohort + ":ppr"), arms.get(cohort + ":cosine")
    if decision == "diversity":
        share = float(share) if isinstance(share, (str, int, float)) else None
        if share is None or not 0 < share < 1:
            raise ValueError("Supply a diversity share strictly between zero and one.")
    else:
        share = {"promote": 1., "retire": 0.}[decision]
    paired = all(arm and arm['clusters'] for arm in (ppr, cosine))
    controlled = paired and all(arm['assignment_provenance']['controlled'] == arm['impressions']
        and not arm['assignment_provenance']['uncontrolled'] and not arm['assignment_provenance']['legacy_cache']
        for arm in (ppr, cosine))
    basis = ("controlled assignments" if controlled else "observational assignments" if paired
             else "no paired live comparison")
    record = {"decision": decision, "cohort": cohort, "reason": reason.strip(), "at": now,
              "share": share, "live_evidence": {"ppr": ppr, "cosine": cosine},
              "basis": "Operator decision with " + basis}
    return [("ppr_experiment_decisions", json.dumps((history + [record])[-200:])),
            (rec_params.SETTING_PREFIX + "ppr_ab_share", str(share))], record
