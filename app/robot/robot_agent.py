import asyncio
import contextlib
import enum
import datetime
import json
import logging
import math
from typing import Any, Dict, Optional
import websockets
from websockets.exceptions import ConnectionClosed

from app.config import DEFAULT_SERVER_URL, logger
from app.communication.message_protocol import SocketMessageType, format_message
from app.robot.robot_state import build_initial_robot_state, RobotStatus
from app.handlers.message_handler import extract_robot_id, parse_move_pose
from app.navigation.navigation_interface import NavigationInterface
from app.navigation.mock_navigation import MockNavigation
from app.navigation.ros2_navigation import ROS2Navigation
from app.navigation.ros2.topics import DEFAULT_ROBOT_NAMESPACE, RobotTopics


class RobotAgent:
    """
    Robot Agent client that interfaces between Fleet Backend and robot hardware/simulation.

    Registration flow:
    1. Connect to Fleet Backend WebSocket endpoint.
    2. Send 'RegisterClient' with ClientType = 'Robot' so the backend tracks this socket as a robot socket.
    3. Send 'RegisterRobot' with initial robot state; the backend binds the assigned RobotId to that socket.
    4. Receive assigned 'RobotId' (ServerResponse). In Simulation mode the backend drops robot
       messages, so the RobotId arrives only after it broadcasts SetSystemMode (Operation).
    """

    def __init__(
        self,
        server_url: str = DEFAULT_SERVER_URL,
        navigation: Optional[NavigationInterface] = None,
        node: Optional[Any] = None,
        robot_namespace: str = DEFAULT_ROBOT_NAMESPACE,
    ) -> None:
        self.server_url: str = server_url
        self.node = node
        self.robot_namespace = RobotTopics(robot_namespace).namespace
        self.navigation: NavigationInterface = navigation or self._resolve_default_navigation()
        self.robot_id: Optional[str] = None
        self.is_client_registered: bool = False
        self.ws: Optional[Any] = None
        self._registration_event: asyncio.Event = asyncio.Event()
        self._current_move_task: Optional[asyncio.Task] = None
        self._floor_change_timeout = 100.0
        self._state_publisher_task: Optional[asyncio.Task] = None
        self.robot_state: Dict[str, Any] = build_initial_robot_state()

    def _resolve_default_navigation(self) -> NavigationInterface:
        """Prefer ROS2 navigation when a ROS2 node is available; otherwise keep mock navigation for tests."""
        if self.node is not None:
            try:
                return ROS2Navigation(node=self.node, robot_namespace=self.robot_namespace)
            except ValueError:
                logger.warning("ROS2Navigation requires a valid ROS2 node; falling back to MockNavigation.")
        return MockNavigation()

    async def send_message(
        self,
        message_type: SocketMessageType,
        payload: Optional[Any] = None,
        request_id: Optional[str] = None,
    ) -> None:
        """Constructs and sends a standardized JSON message over the WebSocket connection."""
        if self.ws is None:
            raise RuntimeError("WebSocket connection is not established.")

        message = format_message(
            message_type=message_type,
            payload=payload,
            robot_id=self.robot_id,
            request_id=request_id,
        )

        raw_payload = json.dumps(message)
        await self.ws.send(raw_payload)
        # logger.info(f"Sent [{message_type}] (RequestId: {message['RequestId']}): {raw_payload}")

    async def register_robot(self) -> None:
        logger.info("RegisterRobot request")
        self.robot_state["RobotId"] = self.robot_id or ""
        await self.send_message(
            message_type=SocketMessageType.RegisterRobot,
            payload=self.robot_state,
        )

    async def register_client(self) -> None:
        logger.info(f"RegisterClient")
        await self.send_message(
            message_type=SocketMessageType.RegisterClient,
            payload="Robot",
        )
        self.is_client_registered = True

    def _extract_robot_id(self, data: Dict[str, Any]) -> Optional[str]:
        """Extracts RobotId from data or payload with case-insensitivity."""
        return extract_robot_id(data)

    async def _cancel_current_motion(self) -> None:
        """Finish cancellation before allowing another motion command."""
        task = self._current_move_task
        try:
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await self.navigation.cancel()
        except Exception:
            self.robot_state["Status"] = RobotStatus.Error.value
            raise
        self._current_move_task = None

    async def stop(self) -> None:
        """Stops any active navigation task and commands navigation interface to cancel."""
        logger.info("Stopping robot navigation...")
        await self._cancel_current_motion()
        self.robot_state["Status"] = RobotStatus.Idle.value
        logger.info("Robot stopped successfully.")

    def _approach_yaw(self, x: float, y: float) -> float:
        """Face the goal from the current pose, so Nav2 need not spin in place on arrival."""
        cur_x, cur_y, cur_yaw, _ = self.navigation.get_current_pose()
        # shortcut: straight-line bearing, not the planned path's final heading; use the path end if curved routes still jitter.
        if math.hypot(x - cur_x, y - cur_y) < 0.05:
            return cur_yaw
        return math.atan2(y - cur_y, x - cur_x)

    async def _execute_move(self, x: float, y: float, yaw: float = 0.0) -> None:
        """Executes navigation to (x, y, yaw radians) asynchronously."""
        try:
            self.robot_state["Status"] = RobotStatus.DoingTask.value
            success = await self.navigation.navigate_to(x, y, yaw)
            if success:
                logger.info(f"Robot successfully arrived at ({x}, {y}).")
                self.robot_state["Status"] = RobotStatus.Idle.value
                # Send arrival notification to Backend if connected
                if self.ws:
                    with contextlib.suppress(Exception):
                        await self.send_message(
                            message_type=SocketMessageType.RobotArrived,
                            payload=True,
                        )
        except asyncio.CancelledError:
            logger.info(f"Navigation to ({x}, {y}) was cancelled.")
        except Exception as e:
            logger.error(f"Error during navigation to ({x}, {y}): {e}", exc_info=True)
        finally:
            if self.robot_state["Status"] == RobotStatus.DoingTask.value:
                self.robot_state["Status"] = RobotStatus.Idle.value

    async def _execute_charge(self) -> None:
        """Executes charging sequence asynchronously."""
        try:
            self.robot_state["Status"] = RobotStatus.DoingTask.value
            success = await self.navigation.go_charge()
            if success:
                logger.info("Robot successfully docked and started charging.")
                self.robot_state["Status"] = RobotStatus.Charging.value
            else:
                self.robot_state["Status"] = RobotStatus.Idle.value
        except asyncio.CancelledError:
            logger.info("Charging sequence was cancelled.")
        except Exception as e:
            logger.error(f"Error during charging sequence: {e}", exc_info=True)
            self.robot_state["Status"] = RobotStatus.Error.value
        finally:
            if self.robot_state["Status"] == RobotStatus.DoingTask.value:
                self.robot_state["Status"] = RobotStatus.Idle.value

    async def _change_robot_floor(self, data: Dict[str, Any]) -> None:
        request_id = data.get("RequestId") if "RequestId" in data else data.get("requestId")
        robot_id = data.get("RobotId") if "RobotId" in data else data.get("robotId")
        if not isinstance(request_id, str) or not request_id.strip() or robot_id != self.robot_id or not self.robot_id:
            logger.warning("Ignored ChangeRobotFloor with missing correlation or incorrect RobotId.")
            return

        payload = data.get("Payload") if "Payload" in data else data.get("payload")
        if not isinstance(payload, dict):
            logger.warning("Ignored ChangeRobotFloor with non-object payload.")
            return
        elevator_id = payload.get("ElevatorId") if "ElevatorId" in payload else payload.get("elevatorId")
        target_floor = payload.get("TargetFloor") if "TargetFloor" in payload else payload.get("targetFloor")
        if not isinstance(elevator_id, str) or not elevator_id.strip() or type(target_floor) is not int:
            logger.warning("Ignored ChangeRobotFloor with invalid ElevatorId or TargetFloor.")
            return

        ready = False
        error = None
        try:
            # Include cancellation in the deadline so the backend receives a result
            # before its default 120-second readiness timeout.
            async def change() -> bool:
                await self._cancel_current_motion()
                return await self.navigation.change_floor(elevator_id, target_floor)

            ready = (await asyncio.wait_for(change(), timeout=self._floor_change_timeout)) is True
            if ready:
                self.robot_state["Floor"] = target_floor
            else:
                error = "Navigation could not prepare the target floor/map."
        except asyncio.TimeoutError:
            error = "Floor/map switching timed out."
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            logger.exception("Floor/map switching failed.")

        if not ready:
            self.robot_state["Status"] = RobotStatus.Error.value
        await self.send_message(
            SocketMessageType.RobotFloorReady,
            payload={"ElevatorId": elevator_id, "TargetFloor": target_floor,
                     "IsReady": ready, "ErrorMessage": error},
            request_id=request_id,
        )

    async def handle_message(self, raw_msg: str) -> None:
        """Parses and handles incoming JSON messages from the Fleet Backend."""
        try:
            data = json.loads(raw_msg)
        except Exception:
            logger.warning(f"Ignored non-JSON incoming message: {raw_msg}")
            return

        if not isinstance(data, dict):
            return

        msg_type = data.get("Type") or data.get("type") or "Unknown"
        logger.info(f"Received message [{msg_type}]: {raw_msg}")

        # Check for RobotId assignment if not yet received (during registration flow)
        if msg_type in (SocketMessageType.ServerResponse.value, "ServerResponse"):
            extracted_id = self._extract_robot_id(data)
            if extracted_id:
                self.robot_id = extracted_id
                self.robot_state["RobotId"] = self.robot_id
                self._registration_event.set()
                logger.info(f"Received assigned RobotId: '{self.robot_id}'")

        # Handle MoveRobot command
        if msg_type in (SocketMessageType.MoveRobot.value, "MoveRobot"):
            payload = data.get("Payload") if "Payload" in data else data.get("payload")
            coords = parse_move_pose(payload)
            if coords is not None:
                x, y, yaw = coords
                if yaw is None:
                    yaw = self._approach_yaw(x, y)
                logger.info(f"Received MoveRobot command -> target: ({x}, {y}), yaw={yaw}. Starting navigation...")
                # Cancel existing movement task if running
                await self._cancel_current_motion()
                self._current_move_task = asyncio.create_task(self._execute_move(x, y, yaw))
            else:
                logger.warning(f"Unable to parse MoveRobot coordinates from payload: {payload}")

        elif msg_type == SocketMessageType.ChangeRobotFloor.value:
            await self._change_robot_floor(data)

        # Handle ChargeRobot command
        elif msg_type in (SocketMessageType.ChargeRobot.value, "ChargeRobot"):
            logger.info("Received ChargeRobot command from backend. Starting charging sequence...")
            # Cancel existing task if running
            await self._cancel_current_motion()
            self._current_move_task = asyncio.create_task(self._execute_charge())

        # Handle StopRobot command
        elif msg_type in (SocketMessageType.StopRobot.value, "StopRobot"):
            logger.info("StopRobot")
            await self.stop()
            
        elif msg_type in (SocketMessageType.SetSystemMode.value, "SetSystemMode"):
            await self.register_robot()

    async def publish_state(self) -> None:
        """Continuously publishes the robot state to the backend."""
        while True:
            await self._registration_event.wait()
            
            if self.ws and self.is_client_registered:
                try:
                    # Update pose from navigation
                    x, y, rotation, battery = self.navigation.get_current_pose()
                    self.robot_state["X"] = x
                    self.robot_state["Y"] = y
                    self.robot_state["Rotation"] = rotation
                    self.robot_state["Battery"] = battery
                    self.robot_state["LastHeartbeat"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                    
                    await self.send_message(
                        message_type=SocketMessageType.RobotState,
                        payload=self.robot_state,
                    )
                except Exception as e:
                    logger.error(f"Error publishing robot state: {e}")
            
            await asyncio.sleep(0.5)

    async def listen(self) -> None:
        """Listens for incoming messages until connection closes."""
        if not self.ws:
            return

        try:
            async for raw_msg in self.ws:
                await self.handle_message(str(raw_msg))
        except ConnectionClosed as e:
            logger.info(f"WebSocket connection closed: {e}")
        except Exception as e:
            logger.error(f"Error during message receiving: {e}", exc_info=True)

    async def run(self) -> None:
        """Main lifecycle loop of the Robot Agent."""
        logger.info(f"Connecting to Fleet Backend at {self.server_url}...")

        try:
            async with websockets.connect(self.server_url) as websocket:
                self.ws = websocket
                logger.info("Connected to Fleet Backend.")

                # Start listener and publisher before registration so the backend can
                # respond with the assigned RobotId and we can publish state immediately.
                listener_task = asyncio.create_task(self.listen())
                self._state_publisher_task = asyncio.create_task(self.publish_state())

                # RegisterClient must come first: the backend only binds RobotId to sockets
                # already registered as Robot, otherwise commands fail with "not connected".
                await self.register_client()
                await self.register_robot()

                try:
                    await websocket.wait_closed()
                    logger.info("Connection closed by Fleet Backend.")
                except asyncio.CancelledError:
                    logger.info("Shutdown requested. Closing connection...")
                    await websocket.close()
                    logger.info("Disconnected cleanly.")
                finally:
                    listener_task.cancel()
                    if self._state_publisher_task:
                        self._state_publisher_task.cancel()
                    await self._cancel_current_motion()
                    with contextlib.suppress(asyncio.CancelledError):
                        await listener_task
                    if self._state_publisher_task:
                        with contextlib.suppress(asyncio.CancelledError):
                            await self._state_publisher_task

        except (ConnectionRefusedError, OSError) as e:
            logger.error(f"Connection failed: {e}")
        except ConnectionClosed as e:
            logger.warning(f"Connection closed unexpectedly: {e}")
        except Exception as e:
            logger.error(f"Unexpected error: {e}", exc_info=True)
        finally:
            self.ws = None
