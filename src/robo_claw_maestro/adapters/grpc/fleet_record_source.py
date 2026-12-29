"""Execution-record source backed by the FleetControl hub (paper §4.4 check by record)."""

from __future__ import annotations

from robo_claw_maestro.ports.evidence import (
    RECORD_NONE,
    RecordAnswer,
    map_record_status,
)
from robo_claw_maestro.ports.robot_gateway import RobotGatewayError

from .fleet_control_server import CommandRecord, FleetControlHub


def _answer(record: CommandRecord) -> RecordAnswer:
    return RecordAnswer(
        map_record_status(record.status),
        record.message,
        record.error_code,
        dict(record.result),
    )


class FleetControlRecordSource:
    """Robot execution records over FleetControl: QueryCommand, late results, progress."""

    def __init__(self, hub: FleetControlHub) -> None:
        self._hub = hub

    async def query(self, robot_id: str, idempotency_key: str, timeout_sec: float) -> RecordAnswer:
        try:
            record = await self._hub.query_command(
                robot_id, idempotency_key=idempotency_key, timeout_sec=timeout_sec
            )
        except (RobotGatewayError, KeyError, ValueError) as exc:
            return RecordAnswer(RECORD_NONE, str(exc))
        return _answer(record)

    def late_result(self, robot_id: str, idempotency_key: str) -> RecordAnswer | None:
        for record in self._hub.late_results(robot_id):
            if record.idempotency_key == idempotency_key and record.terminal:
                return _answer(record)
        return None

    def acknowledged(self, robot_id: str, idempotency_key: str) -> bool:
        return self._hub.progress_for_key(robot_id, idempotency_key) is not None
