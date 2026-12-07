# Behavior Tree 1단계: 반응형 실행 수정 내역

이 문서는 「Maestro BT 고도화 로드맵」 1단계(반응형 실행 + 명시적 성공조건)를 Maestro에 구현한 내역을 정리합니다. 이론 근거는 Colledanchise & Ögren, 『Behavior Trees in Robotics and AI』의 해당 절입니다.

- 작업일: 2026-12-07
- 범위: Maestro 저장소(`A.RobotAI-Robot-RoboClaw-Maestro`), 로봇 측 취소는 Robo-Claw 저장소(§5)
- 검증: Maestro `pytest` 187건 통과(기존 165건 + 신규 22건), `ruff check`·`ruff format --check` 통과 / Robo-Claw 커넥터 테스트 23건 통과

## 1. 요약

| 개선 항목 | 이전 | 1단계 후 | 근거 |
| --- | --- | --- | --- |
| 실행 엔진 | 트리를 1회 순회하며 Action 완료까지 `await` (non-reactive BT, Remark 1.1) | 루트를 `poll_sec`마다 tick, Action은 백그라운드 실행 중 `RUNNING` 반환 | §1.3 |
| 조건 재평가 | 사이클 시작 시 1회 | 매 tick 재평가, 실패 시 오른쪽의 실행 중 Action halt | §1.3, §3.4 |
| 실행 중 안전 | 없음 (dispatch 직전 1회 검사) | 명령 실행 중 매 tick E-Stop·센서 이상·배터리 중단 기준 확인 | §3.4, §5.3 |
| 배터리 chattering | 대응 없음 | 시작 20% / 중단 15% 밴드, `CheckBatterySufficient`의 `resume_pct` | §3.4 |
| 중단(halt) | 없음 | halt 시 로봇에 `cancel_task` 전송, 결과를 이벤트로 기록 | §1.3 halt |
| 미션 취소 | 실행 중 Action이 끝날 때까지 대기 | 실행 중 Action halt + 원격 취소 | §1.3 |
| 성공조건 | Action 결과로만 판단 | `params.postcondition` → PPA `Fallback[사후조건, Action]` | §3.1, §3.5 |
| UNKNOWN | 재전송 금지·수동 처리 | 사후조건이 참이면 자동으로 성공 처리 | §3.1 |
| rerun·반복 | 끝난 일도 다시 수행 가능 | 사후조건이 참이면 실행 생략 | §3.2 |

## 2. 동작 변경 상세

### 2.1 반응형 tick 엔진 (`application/bt_runner.py`)

- `_run_cycle`이 루트를 tick하고, 결과가 `RUNNING`이면 `poll_sec`만큼 쉰 뒤 다시 tick합니다. `SUCCESS`/`FAILURE`가 되면 남은 Action을 halt하고 끝날 때까지 기다린 뒤(`_drain`) 사이클을 마칩니다.
- `Action` leaf는 처음 tick될 때 `ActionHandle`을 만들고 기존 실행 로직(`_action` → `_run_task`)을 백그라운드 `Future`로 시작합니다. 실행 중에는 `RUNNING`을 반환합니다. 끝난 결과는 사이클이 끝날 때까지 `memo`에 남아서 다시 보내지 않습니다.
- `Sequence`는 `SUCCESS`가 아닌 자식에서, `Fallback`은 `FAILURE`가 아닌 자식에서 멈춥니다. 그 오른쪽에서 실행 중인 Action은 halt합니다(`_halt_after`).
- `Parallel`은 모든 자식을 tick하고, 실행 중인 자식이 없을 때 `success_count`로 결과를 정합니다. 독립 체인끼리 서로 취소하지 않는 기존 설계를 유지하려는 것입니다. 실패가 확정되면 나머지를 halt하는 책의 threshold Parallel과는 의도적으로 다릅니다.
- `SleepBetweenCycles`는 tick마다 남은 시간을 `poll_sec`만큼 줄이는 leaf가 되었습니다. 대기 횟수는 이전과 같습니다.
- 일시정지 중에는 tick하지 않으므로 새 Action이 시작되지 않습니다. 이미 로봇에서 실행 중인 명령은 계속됩니다.
- 노드 상태 표기는 그대로 `RUNNING`, `SUCCESS`, `FAILURE`, `WAITING_APPROVAL`입니다. 매 tick 표시가 바뀌어도 `started_at`과 승인 대기 표시는 덮어쓰지 않습니다(`TreeRun.mark_running`).

### 2.2 halt와 원격 취소

- `_halt`는 Action에 중단 표시를 하고 `behavior_tree.action_halted` 이벤트를 남깁니다.
- 명령이 로봇에서 실행 중이면 Task를 `CANCEL_REQUESTED`로 바꾸고 `TaskDispatcher.cancel` → `RobotGateway.cancel_task`를 보냅니다. 응답은 `task.cancel_requested` 이벤트(`accepted`, `message`, `error_code`)로 남습니다.
- 아직 로봇에 보내기 전(승인 대기, 로봇 lock 대기, 재시도 사이)이면 보내지 않고 바로 실패합니다.
- Task의 최종 상태는 로봇 결과가 정합니다. 취소가 받아들여져 `CANCELLED` 코드가 오거나 결과가 성공이면 `CANCELLED`, 그 외에는 `FAILED`입니다.
- `MissionTreeRunner.cancel`은 이제 실행 중인 Action을 halt하고 원격 취소를 보냅니다.

### 2.3 실행 중 안전 모니터 (`domain/policies.py`)

- `SchedulingSafetyPolicy.evaluate_running(robot, task)`를 추가했습니다. 명령이 실행 중인 Action은 매 tick 이 검사를 받습니다.
  - `ESTOPPED`이면 중단합니다.
  - 필요 센서(`Capability.requirements`)가 `health_issues`에 있으면 중단합니다.
  - 이동 스킬이고 배터리가 **중단 기준** 미만이면 중단합니다. 기본값은 시작 기준 − 5%(20% → 15%)이며 `running_battery_halt_pct`로 바꿀 수 있습니다. `MAESTRO_BATTERY_EXEMPT_ROBOTS`에 있는 로봇은 이 검사도 건너뜁니다.
  - `OFFLINE`은 중단 사유가 아닙니다. 연결이 끊기면 전송 계층이 이미 `UNKNOWN`으로 처리합니다.
- `battery_guard()`는 히스테리시스 배터리 조건을 계산하는 순수 함수입니다. 실패하기 전에는 `min_pct`, 한 번 실패한 뒤에는 `resume_pct` 이상이어야 통과합니다.

### 2.4 조건 노드 (`agent/behavior_tree.py`, `bt_runner._check_condition`)

| 조건 | 파라미터 | 의미 |
| --- | --- | --- |
| `CheckBatterySufficient` | `min_pct`, 선택 `resume_pct` | 히스테리시스 배터리 조건. 노드별 실패 상태는 사이클이 바뀌어도 유지됩니다. |
| `RobotOnline` | `robot_id` | `connection_state == ONLINE` |
| `RobotAtPose` | `robot_id`, `x`, `y`, 선택 `radius`(기본 0.5m)·`map_id` | 로봇 위치가 목표 반경 안에 있으면 참. ONLINE 로봇의 pose만 근거로 씁니다. |

- `plan_to_tree`의 배터리 guard에 `resume_pct = min_pct + 10`을 넣습니다.
- `validate_tree`가 새 조건의 파라미터를 검사합니다: `robot_id` 필수, 숫자 `x`·`y`, 양수 `radius`, `resume_pct ≥ min_pct`.

### 2.5 PPA 사후조건

- Task `params.postcondition`(예: `{"condition": "RobotAtPose", "robot_id": "cloid01", "params": {"x": 1, "y": 2}}`)은 다음 구조로 변환됩니다.

  ```text
  Fallback(<task>-ppa)
  ├─ Condition(<task> 사후조건, satisfies=<task>)
  └─ Action(<task>, postcondition=...)
  ```

- 사후조건이 이미 참이면 `Task.mark_satisfied()`가 Task를 dispatch 없이 `SUCCEEDED`로 바꾸고(`result.satisfied_by_postcondition = true`), `task.satisfied_by_postcondition` 이벤트를 남깁니다.
- 연결된 Action이 실행 중일 때는 사후조건을 판정하지 않습니다. 거의 끝난 물리 동작을 조건 때문에 끊지 않으려는 것입니다.
- dispatch 결과가 `UNKNOWN`이면 사후조건을 확인해, 참이면 성공으로 해소(`task.unknown_resolved`)하고 거짓이면 그대로 둡니다(`task.unknown_unresolved`, 재전송하지 않음).
- `postcondition`은 `_ROUTING_PARAMS`에 추가되어 로봇 스킬 인자로 보내지 않습니다.

### 2.6 Task 상태 전이 (`domain/task.py`)

- `READY → SUCCEEDED` 전이를 추가했습니다. 사후조건 충족으로 실행 없이 끝나는 경우에만 쓰입니다.
- `Task.mark_satisfied(reason)`
  - `CREATED`, `BLOCKED`, `FAILED`, `TIMED_OUT`이면 `READY`를 거쳐 `SUCCEEDED`로 바꿉니다.
  - `UNKNOWN`이면 바로 `SUCCEEDED`로 바꿉니다.
  - 실행 중인 Task는 `InvalidTaskTransition`을 발생시킵니다.

### 2.7 게이트웨이 `cancel_task`

| 구현 | 동작 |
| --- | --- |
| `RobotGateway` Protocol | `cancel_task(robot_id, task_id, *, reason="")` 추가 |
| `FleetControlHub` | `CancelTaskCommand(task_id)` 전송, `TaskUpdate`를 결과로 매핑 |
| `FleetPreferredGateway`, `MultiRobotGateway`, `LazyRosGrpcRobotGateway` | 하위 게이트웨이로 위임 |
| `RosGrpcRobotGateway` | cancel RPC가 없어 `CANCEL_UNSUPPORTED` 반환 |
| `FakeRobotGateway` | `hold_commands_for`, `release()`, `cancel_supported`, `cancelled_tasks` 추가 (테스트용) |

`TaskDispatcher.cancel()`은 전송 오류도 예외로 올리지 않고 `CANCEL_TRANSPORT_ERROR` 결과로 돌려줍니다.

## 3. 변경 파일

| 파일 | 내용 |
| --- | --- |
| `src/robo_claw_maestro/application/bt_runner.py` | 반응형 tick 엔진, `ActionHandle`, halt·원격 취소, 실행 중 안전 모니터, 조건 평가, UNKNOWN 해소 |
| `src/robo_claw_maestro/domain/policies.py` | `evaluate_running`, `running_battery_halt_pct`, `battery_guard` |
| `src/robo_claw_maestro/domain/task.py` | `READY → SUCCEEDED`, `mark_satisfied` |
| `src/robo_claw_maestro/agent/behavior_tree.py` | 새 조건, PPA 변환, guard `resume_pct`, 조건 파라미터 검증 |
| `src/robo_claw_maestro/application/task_dispatcher.py` | `cancel()`, 취소 결과 매핑, `postcondition` 라우팅 파라미터 |
| `src/robo_claw_maestro/application/scheduler.py` | `evaluate_running` 위임 |
| `src/robo_claw_maestro/ports/robot_gateway.py` | Protocol·Fake에 `cancel_task` |
| `src/robo_claw_maestro/adapters/grpc/fleet_control_server.py` | `FleetControlHub.cancel_task`, `FleetPreferredGateway.cancel_task` |
| `src/robo_claw_maestro/adapters/grpc/multi_robot.py` | `cancel_task` 위임 |
| `src/robo_claw_maestro/adapters/grpc/ros_grpc_client.py` | `cancel_task` (미지원 응답) |
| `README.md`, `docs/TECHNICAL_DOCUMENT.md` | 조건 노드, 반응형 실행, 실행 중 안전 검사, 취소 동작 설명 갱신 |

## 4. 테스트

| 파일 | 신규 테스트 |
| --- | --- |
| `tests/component/test_bt_reactive.py` (신규) | 배터리 중단 기준 미만이면 실행 중 이동 halt·취소 / 히스테리시스 밴드(18%)에서는 halt하지 않음 / 실행 중 Action 왼쪽 Condition 매 tick 재평가 / 미션 취소 시 원격 취소 / 원격 취소 미지원 기록 후 완료 대기 / 사후조건 충족 시 실행 생략 / UNKNOWN 사후조건 해소 / 사후조건 거짓이면 UNKNOWN 유지·재전송 없음 / `RobotOnline` 조건 |
| `tests/unit/test_safety_policy.py` | `evaluate_running` 배터리·면제·비이동·E-Stop·센서·연결 끊김, 중단 기준 검증, `battery_guard` 히스테리시스 |
| `tests/unit/test_behavior_tree.py` | PPA 변환, guard `resume_pct`, 새 조건 파라미터 검증 |
| `tests/unit/test_task.py` | `mark_satisfied` 정상·FAILED·UNKNOWN·실행 중 거부 |
| `tests/integration/test_fleet_control.py` | `cancel_task`가 `CancelTaskCommand`를 보내고 `CANCEL_UNSUPPORTED` 응답을 매핑 |
| `tests/component/test_bt_reactive.py` (추가) | Robo-Claw가 보내는 `error_code=CANCELLED` 결과가 Task를 `CANCELLED`로 매핑 |

기존 BT 테스트 21건(승인 대기, 일시정지, 취소, 반복, rerun, 동료 작업 등)은 수정 없이 통과합니다.

```bash
.venv/bin/python -m pytest -q          # 187 passed
.venv/bin/ruff check src tests          # All checks passed
.venv/bin/ruff format --check src tests # 93 files already formatted
```

## 5. 로봇 측 취소 구현 (Robo-Claw, 후속 작업)

Maestro가 보내는 `CancelTaskCommand`를 로봇이 실제로 처리하도록 Robo-Claw FleetControl 커넥터를 수정했습니다. 변경 이력은 Robo-Claw `CHANGE_LOG.md`의 2026-12-07 항목에 있습니다.

### 5.1 동작

| 단계 | 내용 |
| --- | --- |
| 실행 중 명령 추적 | 커넥터가 `execute_task`·`execute_skill` handler에 task_id를 넘기고, handler는 실행 중인 명령을 task_id로 기록합니다. 자연어 Task는 수락된 ExecuteTask goal handle도 함께 저장합니다. |
| goal 취소 | 자연어 Task면 `RoboClawGrpcNode.cancel_execute_task_goal`로 action goal을 cancel합니다. 에이전트 action 서버는 cancel을 받아들이고, 플래너는 다음 라운드 시작 시 중단합니다. |
| 정지 스킬 | `ExecuteSkill`은 ROS 서비스라 호출 자체를 취소할 수 없습니다. 그래서 큐를 우회하는 선점 정지 스킬로 하위 동작을 멈춥니다. 순서는 실행 중 행동별 정지(`autonomous_act`→`stop_autonomous`, `patrol`→`stop_patrol`, `explore`→`stop_explore`, `monitor_detection`→`stop_monitor`), `stop_cloid_motion`, `stop`(Nav2 goal·회전 취소)입니다. `query_state` 스킬 목록에 있는 것만 실행하며, 목록을 모르면 행동별 정지와 `stop`만 시도합니다. |
| 응답 | 한 단계라도 효과가 있으면 성공(`steps`에 단계별 결과)입니다. 실행 중인 명령이 없으면 `TASK_NOT_RUNNING`, 효과가 없으면 `CANCEL_FAILED`입니다. |
| 최종 결과 | 취소가 효과를 본 명령이 실패로 끝나면 `error_code=CANCELLED`를 붙입니다. Maestro `TaskDispatcher`가 이를 보고 Task를 `CANCELLED`로 기록합니다. |

### 5.2 변경 파일 (Robo-Claw)

| 파일 | 내용 |
| --- | --- |
| `src/robo_claw_grpc/robo_claw_grpc/fleet_connector/handlers.py` | 실행 중 명령 추적, `cancel_task` 구현, 정지 스킬 선택, `CANCELLED` 결과 표시 |
| `src/robo_claw_grpc/robo_claw_grpc/fleet_connector/client.py` | handler에 task_id 전달 |
| `src/robo_claw_grpc/robo_claw_grpc/nodes/main_node.py` | `call_execute_task(on_goal=...)`, `cancel_execute_task_goal()` |
| `src/robo_claw_grpc/tests/test_fleet_connector_cancel.py` (신규) | 실행 중 skill 취소 / 실행 중 task의 goal cancel / 로봇별 정지 스킬 선택 / 실행 중 명령 없음 / 끝난 명령 / 취소 실패 시 결과 유지 / 커넥터 end-to-end 7건 |
| `src/robo_claw_grpc/tests/test_fleet_connector*.py` | fake handler가 task_id 인자를 받도록 수정 |
| `docs/TECHNICAL_DOCUMENT.md`, `CHANGE_LOG.md` | 취소 동작과 제한 기록 |

검증: Robo-Claw 워크스페이스가 빌드되지 않아 `fleet_control_pb2`가 없으므로, 소스를 임시 디렉터리에 복사하고 같은 proto로 pb2를 생성해 커넥터 테스트 23건(기존 16 + 신규 7)을 통과시켰습니다. 저장소에는 생성 파일을 추가하지 않았습니다. ruff check는 통과했습니다. `main_node.py`의 기존 포맷 경고는 이번 변경과 무관해 그대로 두었습니다.

## 6. 남은 과제와 주의사항

- **로봇 측 취소의 한계**: 정지 스킬이 없는 동작(매니퓰레이션 등)은 끝날 때까지 기다립니다. 실행 중인 스킬 스레드를 강제로 끝내지는 않으므로, 정지 스킬로 Nav2 goal·회전·모션이 끝나야 결과가 돌아옵니다. 실제 ROS action cancel과 실기 정지는 검증하지 않았습니다.
- **안전 검사 설정 노출**: `running_battery_halt_pct`는 생성자 인자로만 바꿀 수 있습니다. 운영 설정(env)으로 노출할지 결정이 필요합니다.
- **실행 중 halt의 영향**: 이동 스킬 실행 중 배터리가 15% 아래로 내려가면 이제 Action이 중단되고 Mission이 실패할 수 있습니다. 이전에는 끝까지 기다렸습니다. 운영 시나리오에서 확인해야 합니다.
- **tick 주기**: 기본 `poll_sec=1.0`이므로 조건 변화에 반응하기까지 최대 약 1초가 걸립니다(로봇 telemetry 주기와 별개).
- **사후조건 공급원**: 지금은 Task `params.postcondition`으로만 지정할 수 있습니다. LLM Plan과 Behavior Tree 편집기에서 사후조건을 만드는 기능은 후속 작업입니다. Web Console UI는 변경하지 않았습니다.
- **실기기 검증 미실시**: 모든 검증은 fake gateway와 로컬 gRPC loopback 테스트로만 했습니다.
