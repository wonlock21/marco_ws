#!/usr/bin/env python3
"""Repeatable, leak-free driving profiles for Kalman + LSTM Gazebo data runs.

Never subscribes to /ground_truth/* or ideal /odom. Uses /scan for obstacle
safety stop and open-loop timed command profiles seeded deterministically.
"""

from __future__ import annotations

import math
import random


def build_segments(profile: str, seed: int, speed_scale: float = 1.0) -> list[tuple[float, float, float]]:
    """Return list of (duration_s, linear_mps, angular_radps) segments."""
    rng = random.Random(seed)
    v = max(0.08, min(0.45, 0.25 * speed_scale))
    w = max(0.15, min(0.55, 0.40 * speed_scale))
    if profile == "straight":
        return [(12.0, v, 0.0), (2.0, 0.0, 0.0)]
    if profile == "in_place_turns":
        return [
            (2.0, v, 0.0),
            (4.0, 0.0, w),
            (2.0, 0.0, 0.0),
            (4.0, 0.0, -w),
            (4.0, 0.0, w),
            (2.0, 0.0, 0.0),
        ]
    if profile == "s_curve":
        return [
            (6.0, v, 0.28),
            (6.0, v, -0.28),
            (6.0, v * 0.85, 0.22),
            (6.0, v * 0.85, -0.22),
            (2.0, 0.0, 0.0),
        ]
    if profile == "stop_and_go":
        segs: list[tuple[float, float, float]] = []
        for _ in range(6):
            segs.append((3.0, rng.uniform(0.12, 0.35), rng.uniform(-0.20, 0.20)))
            segs.append((1.2, 0.0, 0.0))
        return segs
    if profile == "umbmark_cw":
        side_t = 3.0 / max(v, 0.1)
        turn_t = (0.5 * math.pi) / max(w, 0.1)
        segs = []
        for _ in range(4):
            segs.extend([(side_t, v, 0.0), (0.8, 0.0, 0.0), (turn_t, 0.0, -w), (0.8, 0.0, 0.0)])
        return segs
    if profile == "umbmark_ccw":
        side_t = 3.0 / max(v, 0.1)
        turn_t = (0.5 * math.pi) / max(w, 0.1)
        segs = []
        for _ in range(4):
            segs.extend([(side_t, v, 0.0), (0.8, 0.0, 0.0), (turn_t, 0.0, w), (0.8, 0.0, 0.0)])
        return segs
    if profile == "mixed_loop":
        segs = []
        for _ in range(10):
            segs.append((rng.uniform(2.5, 5.0), rng.uniform(0.12, 0.36), rng.uniform(-0.32, 0.32)))
            if rng.random() < 0.3:
                segs.append((1.0, 0.0, rng.choice((-1.0, 1.0)) * rng.uniform(0.25, 0.50)))
        segs.append((2.0, 0.0, 0.0))
        return segs
    raise ValueError(f"Unsupported profile: {profile}")


def main(args=None) -> None:
    import rclpy
    from geometry_msgs.msg import Twist
    from rclpy.node import Node
    from rclpy.qos import qos_profile_sensor_data
    from sensor_msgs.msg import LaserScan
    from std_msgs.msg import Bool

    class KalmanLstmDrive(Node):
        def __init__(self) -> None:
            super().__init__("kalman_lstm_drive")
            self.declare_parameter("profile", "mixed_loop")
            self.declare_parameter("seed", 0)
            self.declare_parameter("speed_scale", 1.0)
            self.declare_parameter("safety_distance", 0.65)
            self._segments = build_segments(
                str(self.get_parameter("profile").value),
                int(self.get_parameter("seed").value),
                float(self.get_parameter("speed_scale").value),
            )
            self._safety_dist = float(self.get_parameter("safety_distance").value)
            self._front_range = math.inf
            self._index = 0
            self._seg_start_ns: int | None = None
            self._finished = False
            self._pub = self.create_publisher(Twist, "/cmd_vel", 10)
            self._done_pub = self.create_publisher(Bool, "/kalman_lstm_drive/completed", 1)
            self.create_subscription(LaserScan, "/scan", self._scan_cb, qos_profile_sensor_data)
            self.create_timer(0.05, self._tick)

        def _scan_cb(self, msg: LaserScan) -> None:
            half = math.radians(25.0)
            front = [
                r for i, r in enumerate(msg.ranges)
                if math.isfinite(r) and abs(math.atan2(
                    math.sin(msg.angle_min + i * msg.angle_increment),
                    math.cos(msg.angle_min + i * msg.angle_increment),
                )) <= half
            ]
            self._front_range = min(front) if front else math.inf

        def _send(self, v: float, w: float) -> None:
            msg = Twist()
            msg.linear.x = float(v)
            msg.angular.z = float(w)
            self._pub.publish(msg)

        def _tick(self) -> None:
            if self._finished:
                self._send(0.0, 0.0)
                return
            now_ns = self.get_clock().now().nanoseconds
            if now_ns == 0:
                return
            if self._seg_start_ns is None:
                self._seg_start_ns = now_ns
            dur_s, v, w = self._segments[self._index]
            if v > 0.0 and self._front_range < self._safety_dist:
                # Avoid colliding during open-loop profile by turning in place.
                v = 0.0
                w = 0.35 if w >= 0.0 else -0.35
            self._send(v, w)
            if (now_ns - self._seg_start_ns) * 1e-9 >= dur_s:
                self._index += 1
                self._seg_start_ns = now_ns
                if self._index >= len(self._segments):
                    self._finished = True
                    for _ in range(8):
                        self._send(0.0, 0.0)
                    self._done_pub.publish(Bool(data=True))

    rclpy.init(args=args)
    node = KalmanLstmDrive()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
