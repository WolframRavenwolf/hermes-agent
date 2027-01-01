"""Whether a person's own model switch is why a messaging chat no longer fits its model.

A chat that outgrew its model moves to a fresh session and is answered there (#9893, #137565). One that only a
switch to a smaller model made too big fits again after switching back, so it stays. The mark lives in the chat's
metadata: it survives a restart and compaction, and goes with ``/new``, ``/resume`` and an automatic reset. Only a
switch and a turn that ran out of context touch it."""

import logging
from typing import Any, Optional

from gateway.slash_access import is_peer_bot

logger = logging.getLogger("gateway.run")

_KEY = "person_model_switch"


def _last_answer(store: Any, session_key: Any) -> Optional[list]:
    """``[model, provider, address, calls]`` of the route that answered this chat last, as the agent ran it."""
    entry = store.lookup_by_session_key(session_key)
    usage = entry and store._persistence_for_session_id(entry.session_id).usage.recent_route(entry.session_id)
    if not usage:
        return None
    route = usage.route
    return [route.model, route.billing_provider or "", (route.billing_base_url or "").rstrip("/"), usage.api_call_count]


def mark_switch(runner: Any, session_key: str, source: Any = None) -> None:
    """A person switched this chat's model: remember what had answered it until then (blocking). *source* is the
    sender of a ``/model`` in the chat; a bot's switch removes the mark."""
    try:
        store = runner.session_store
        store.set_session_metadata(session_key, _KEY, None if is_peer_bot(source) else _last_answer(store, session_key))
    except Exception:  # health: allow BLE001 -- the switch itself stands; unmarked, the chat resets as any other
        logger.warning("Could not record the model switch of %s", session_key, exc_info=True)


def switch_state(runner: Any, session_key: Optional[str]) -> tuple[Optional[list], bool]:
    """The route before a pending switch, or whether a marked switch has been answered (blocking)."""
    try:
        store = runner.session_store
        mark = store.get_session_metadata(session_key, _KEY) if session_key else None
        if isinstance(mark, list) and len(mark) == 4:
            if mark == (latest := _last_answer(store, session_key)):
                return mark[:3], False
            return None, latest is not None
    except Exception:  # health: allow BLE001 -- an unreadable mark leaves the normal session behavior in place
        logger.warning("Could not read the model switch of %s", session_key, exc_info=True)
    return None, False


def switch_unanswered(runner: Any, session_key: Optional[str], failed_route: Any) -> bool:
    """Whether the failed route differs from the one that answered before a still-pending switch."""
    if not failed_route or not (previous := switch_state(runner, session_key)[0]):
        return False
    model, provider, address = failed_route
    return [model, provider or "", (address or "").rstrip("/")] != previous
