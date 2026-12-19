import json, logging
log = logging.getLogger("strategy")

def decision(state, now, kind: str, **detail):
    """One auditable record per decision (signal, rejection, risk block). Goes to SQLite audit + strategy log."""
    state.audit(now, kind, detail)
    log.info("%s %s", kind, json.dumps(detail, default=str))
