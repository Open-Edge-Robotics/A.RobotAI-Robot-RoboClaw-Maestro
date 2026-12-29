# FleetControl 프로토콜

이 문서는 Robo-Claw robot이 Maestro로 outbound 연결하는 FleetControl v1 계약과 개발 환경 검증 방법을 설명합니다.

## 연결 방식

```protobuf
service FleetControl {
  rpc Connect(stream RobotToMaestro) returns (stream MaestroToRobot);
}
```

Robot은 연결 직후 반드시 첫 메시지로 `Register`를 보냅니다. Maestro는 protocol version과 robot identity를 검증한 뒤 `RegistrationResult`를 반환합니다.

현재 지원하는 robot 메시지는 다음과 같습니다.

- `Register`
- `Heartbeat`
- `Telemetry`
- `CommandAck`
- `TaskUpdate`

현재 지원하는 Maestro 명령은 다음과 같습니다.

- `ExecuteTaskCommand`
- `ExecuteSkillCommand`
- `CancelTaskCommand`
- `EmergencyStopCommand`
- `RequestSnapshotCommand`
- `QueryCommand` (실행 기록 조회, 아래 참고)

ACK는 명령 수락만 의미합니다. 완료 여부는 별도 `TaskUpdate`로 전달합니다. stream 단절 전송은 성공이나 실패로 단정하지 않고 호출 측에서 `UNKNOWN`으로 처리합니다.

## 진행 보고, 실행 기록 조회, 시계 (mission deadline 지원)

모든 필드는 추가만 했으므로 이전 버전과 호환됩니다. 새 필드가 0이거나 비어 있으면 "보고하지 않음"을 뜻합니다.

- **`TaskUpdate.status`**
  - `ACCEPTED`, `QUEUED`, `RUNNING`: 진행 보고. Maestro는 결과로 처리하지 않고 `FleetControlHub.command_progress`에 기록만 합니다(명령별 마지막 보고).
    - `QUEUED`: agent에 넘겼지만 agent 큐에서 기다리는 중. `started_at_ms`는 0입니다.
    - `RUNNING`: agent가 실제로 시작함. 자연어 `ExecuteTask`는 진행 중 `progress`(0–100)가 바뀔 때마다 `RUNNING`을 다시 보내고 `message`에 현재 단계를 넣습니다. `ExecuteSkill`은 진행 값 없이 0입니다.
    - 이전 로봇(시작 신호를 보내지 못하는 버전)은 `QUEUED` 없이 넘긴 시점에 `RUNNING`을 보냅니다.
  - `SUCCEEDED`, `FAILED`: 최종 결과.
  - `NOT_FOUND`: 조회한 명령을 로봇이 모를 때.
- **`TaskUpdate` 식별자와 시각**
  - 식별자: `idempotency_key`, `attempt_id`, `mission_id`. 늦게 온 결과나 다시 보낸 결과를 task에 연결하는 데 씁니다.
  - 시각: `accepted_at_ms`(수신), `started_at_ms`(agent가 큐에서 꺼내 실제로 시작한 시각, 이전 로봇은 agent에 넘긴 시각), `finished_at_ms`, `sent_at_ms`.
  - 대기 중인 요청이 없는 최종 결과(transport 오류 뒤 도착)는 `FleetControlHub.late_results`에 idempotency key별로 보관합니다.
- **`QueryCommand{idempotency_key|command_id}`**
  - 로봇이 journal의 상태(`RUNNING`/`SUCCEEDED`/`FAILED`/`NOT_FOUND`)를 `TaskUpdate`로 답합니다. `RUNNING`이어도 `started_at_ms`가 0이면 아직 큐에서 기다리는 중이고, `progress`는 마지막 보고 값입니다. 답의 `in_reply_to`는 query의 `command_id`입니다.
  - Maestro API는 `FleetControlHub.query_command(robot_id, idempotency_key=..., timeout_sec=τ_chk)`입니다. timeout 안에 답이 없으면 `RobotGatewayError`(check가 정보를 주지 못함)를 냅니다.
- **실행 중인 명령을 다시 보낼 때:** 응답 없이 끝나지 않고 진행 보고를 돌려줍니다(시작 전이면 `QUEUED`, 시작 후면 `RUNNING`).
- **시계**
  - `RegistrationResult.server_time_ms`는 Maestro 시계입니다. 로봇은 시계 차이(offset)를 추정해 `deadline_ms` 비교와 자신이 보내는 모든 시각을 Maestro 시계로 보정합니다. 차이가 2초를 넘으면 경고를 남기며, NTP/chrony 동기화가 필요합니다.
  - `ExecuteTask/SkillCommand.timeout_ms`는 보낸 시점 기준의 상대 예산입니다. 로봇은 `deadline_ms`와 `timeout_ms` 중 더 짧은 쪽을 씁니다.
- **실행 예산과 error_code** (로봇)
  - 남은 시간이 1초 미만이면 실행하지 않고 `DEADLINE_TOO_SHORT`, 이미 지났으면 `DEADLINE_EXPIRED`로 거부합니다.
  - agent 큐에서 기다린 시간은 skill과 자연어 task 모두 실행 예산에서 뺍니다. 기다리다 deadline이 지나면 실행하지 않고 `DEADLINE_EXPIRED`입니다.
  - skill timeout은 `SKILL_TIMEOUT`입니다(`cancel_confirmed` 포함).
  - deadline이 지난 뒤의 그 밖의 실패는 `DEADLINE_EXCEEDED`입니다.
- **`Telemetry`**
  - `current_task_id`, `current_skill`, `queue_depth`, `operational_state`를 connector가 실행 중인 명령으로 채웁니다.
  - `observed_at_ms`는 pose를 측정한 시각입니다. pose stamp가 wall clock이 아니면 보낸 시각을 씁니다.

## 개발 서버 활성화

```bash
export MAESTRO_FLEET_CONTROL_ENABLED=true
export MAESTRO_FLEET_CONTROL_HOST=0.0.0.0
export MAESTRO_FLEET_CONTROL_PORT=50053
.venv/bin/uvicorn robo_claw_maestro.main:app --port 8000
```

별도 터미널에서 outbound fake robot 두 대를 실행합니다.

```bash
.venv/bin/python scripts/run_fake_fleet_control_robot.py --robot-id fleet-robot-1
.venv/bin/python scripts/run_fake_fleet_control_robot.py --robot-id fleet-robot-2
```

Robot은 `MAESTRO_ROBOTS_JSON`에 미리 등록하지 않아도 Registry에 나타납니다.

```bash
curl -s http://127.0.0.1:8000/api/v1/robots
```

## mTLS

Maestro server 설정은 다음 환경 변수를 사용합니다.

```bash
export MAESTRO_FLEET_TLS_CERTIFICATE=/run/secrets/maestro.crt
export MAESTRO_FLEET_TLS_PRIVATE_KEY=/run/secrets/maestro.key
export MAESTRO_FLEET_TLS_CLIENT_CA=/run/secrets/robot-ca.crt
```

세 값 중 server certificate와 private key를 지정하면 TLS를 사용합니다. Client CA도 지정하면 client certificate를 필수로 검증합니다. 운영 환경에서는 세 값을 모두 설정합니다. mTLS 사용 시 client certificate의 peer identity(CN)가 등록하는 `robot_id`와 정확히 일치해야 합니다.

Fake robot client는 다음 옵션을 지원합니다.

```bash
.venv/bin/python scripts/run_fake_fleet_control_robot.py \
  --target maestro.example:50053 \
  --robot-id robot-1 \
  --ca /run/secrets/ca.crt \
  --certificate /run/secrets/robot-1.crt \
  --key /run/secrets/robot-1.key
```

## 세션과 중복 방지

- robot 재부팅마다 새로운 `session_id`를 생성합니다.
- 같은 robot ID의 새 session이 연결되면 이전 session pending command를 실패 처리합니다.
- 모든 명령은 `command_id`와 `idempotency_key`를 포함합니다.
- robot은 완료 결과를 idempotency key로 영속 보관하고 중복 물리 동작 없이 동일 결과를 반환해야 합니다.
- outbound queue가 가득 차면 새 명령을 거부합니다.

## Proto 갱신

`proto/fleet_control.proto` 또는 `proto/robo.proto` 변경 후 다음을 실행합니다.

```bash
./scripts/generate_protos.sh
.venv/bin/pytest -m contract
```
