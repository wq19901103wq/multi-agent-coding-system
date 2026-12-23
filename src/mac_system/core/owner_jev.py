"""Optional, project-scoped preference hints on ordinary Owner advice."""
from __future__ import annotations

import hashlib
import logging
import math
from pathlib import Path
from urllib.parse import unquote, urlsplit

from sqlalchemy import func, update
from sqlmodel import Session, select

from mac_system.models import Project, ProjectUser, UserIdentityLink

logger = logging.getLogger(__name__)
THRESHOLD_KEY = "owner_jev_threshold"


def threshold(project: Project) -> float:
    value = (project.context or {}).get(THRESHOLD_KEY)
    if type(value) in (int, float) and 0 <= value <= 1:
        return float(value)
    return 1.0


def threshold_label(project: Project) -> str:
    return str(threshold(project)).removesuffix(".0")


def set_threshold(session: Session, project: Project, value: float) -> None:
    if not 0 <= value <= 1:
        raise ValueError("JEV threshold must be between 0 and 1")
    path = f"$.{THRESHOLD_KEY}"
    context = (func.json_remove(Project.context, path) if value == 1
               else func.json_set(Project.context, path, float(value)))
    session.execute(update(Project).where(Project.id == project.id).values(
        context=context,
    ).execution_options(synchronize_session=False))
    session.commit()
    session.refresh(project, ["context"])


def _model_path(session: Session) -> Path | None:
    url = session.get_bind().url
    database = url.database
    if database and database.startswith("file:") and url.query.get("uri") == "true":
        if url.query.get("mode") == "memory":
            return None
        database = unquote(urlsplit(database).path)
    if not database or database == ":memory:":
        return None
    return Path(database).resolve().parent / ".mac/owner-jev-daily/current/model.npz"


def _ranker(session: Session, project: Project):
    """Match the same single-person private scope as the daily trainer."""
    path = _model_path(session)
    if project.feishu_chat_type != "p2p" or not path or not path.is_file():
        return None
    users = session.exec(select(ProjectUser).where(ProjectUser.project_id == project.id).limit(2)).all()
    if len(users) != 1 or users[0].role != "owner":
        return None
    human = session.exec(select(UserIdentityLink.human_id).where(
        UserIdentityLink.bot_account_id == project.bot_account_id,
        UserIdentityLink.open_id == users[0].open_id,
    )).first()
    if not human:
        return None
    import numpy as np
    from mac_system import owner_jev_model as scoring

    with np.load(path, allow_pickle=False) as model:
        samples = model["preference_samples"].item()
        if (model["version"].item() != scoring.VERSION
                or model["scope"].item() != hashlib.sha256(human.encode()).hexdigest()
                or type(samples) is not int or samples <= 0):
            return None
        rank = model["rank"]
        temp = float(model["rank_temp"].item())
        if (rank.shape != (scoring.DIM,) or not np.isfinite(rank).all()
                or not math.isfinite(temp) or temp <= 0):
            return None
        return {"rank": rank, "rank_temp": temp}


def available(session: Session, project: Project) -> bool:
    try:
        return _ranker(session, project) is not None
    except Exception:
        logger.warning("JEV preference model unavailable", exc_info=True)
        return False


def preference_hint(session: Session, project: Project, options: list[dict]) -> dict | None:
    """Score the displayed actions without changing the Owner order or permissions."""
    cutoff = threshold(project)
    if cutoff == 1 or len(options) < 2 or any(o.get("action") != "execute" for o in options):
        return None
    try:
        model = _ranker(session, project)
        if model is None:
            return None
        from mac_system import owner_jev_model as scoring

        items = scoring.buttons(options)
        if not items:
            return None
        card = scoring.Card("", "", items, 0, project.id, "")
        probs = scoring.preference_probabilities([card], model)[0]
        winner = scoring.unique_winner(probs)
        if winner is not None and cutoff < probs[winner] <= 1:
            return {"option": winner + 1, "probability": float(probs[winner]), "threshold": cutoff}
    except Exception:
        # A damaged or unavailable personal model must never lose a choice card.
        logger.warning("JEV preference unavailable for Owner advice", exc_info=True)
    return None
