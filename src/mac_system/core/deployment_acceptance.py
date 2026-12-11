"""Database handoff shared by deployment and the acceptance job."""

from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateTable
from sqlmodel import Session

from mac_system.models import DeploymentAcceptance


UI_CHECKS = ("result_card", "thread_continuation", "collaboration_progress", "mobile_dashboard")
DEFAULT_UI = UI_CHECKS[:2]


def publish_deployment(bind, project_id, operation_id, deployment):
    """Publish once. A repeat can recover the handoff without resetting results."""
    # The maintenance command can run against a server loaded before this table
    # existed. Provision only this additive table, even on a replay.
    with bind.begin() as connection:
        connection.execute(CreateTable(DeploymentAcceptance.__table__, if_not_exists=True))
    with Session(bind) as session:
        session.add(DeploymentAcceptance(
            project_id=project_id, operation_id=operation_id, deployment=deployment,
        ))
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            existing = session.get(DeploymentAcceptance, (project_id, operation_id))
            if existing is None:
                raise
            if existing.deployment != deployment:
                raise ValueError("The operation ID already belongs to a different deployment")
