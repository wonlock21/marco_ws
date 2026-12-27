#!/usr/bin/env python3
"""Repeatable, leak-free >= 10 m driving profiles for Kalman + LSTM Gazebo data runs.

Never subscribes to /ground_truth/* or ideal /odom. Uses /scan for obstacle
safety stop and deterministic multi-leg open-loop profiles sized >= 10.5 m.
"""

from __future__ import annotations

import math
import random


def planned_distance_m(segments: list[tuple[float, float, float]]) -> float:
    """Compute nominal linear travel distance of a segment schedule."""
    return sum(abs(v) * d for d, v, _ in segments)


def build_segments(profile: str, seed: int, speed_scale: float = 1.0) -> list[tuple[float, float, float]]:
    """Return list of (duration_s, linear_mps, angular_radps) segments with >= 10.5 m travel."""
    rng = random.Random(seed)
    v = max(0.14, min(0.42, 0.28 * speed_scale))
    w = max(0.22, min(0.55, 0.40 * speed_scale))
    turn_90 = (0.5 * math.pi) / w
    turn_180 = math.pi / w

    if profile == "straight":
        # Three safe straight legs inside 14 m x 10 m marco_test room: 4.5 + 4.5 + 2.5 = 11.5 m.
        return [
            (4.5 / v, v, 0.0), (0.6, 0.0, 0.0),
            (turn_180, 0.0, w), (0.6, 0.0, 0.0),
            (4.5 / v, v, 0.0), (0.6, 0.0, 0.0),
            (turn_180, 0.0, -w), (0.6, 0.0, 0.0),
            (2.5 / v, v, 0.0), (1.5, 0.0, 0.0),
        ]
    if profile == "in_place_turns":
        # 4 x 2.8 m = 11.2 m linear travel interleaved with +/-90 deg and 180 deg turns.
        return [
            (2.8 / v, v, 0.0), (0.5, 0.0, 0.0), (turn_90, 0.0, w), (0.5, 0.0, 0.0),
            (2.8 / v, v, 0.0), (0.5, 0.0, 0.0), (turn_90, 0.0, -w), (0.5, 0.0, 0.0),
            (2.8 / v, v, 0.0), (0.5, 0.0, 0.0), (turn_180, 0.0, w), (0.5, 0.0, 0.0),
            (2.8 / v, v, 0.0), (1.5, 0.0, 0.0),
        ]
    if profile == "s_curve":
        # Alternating arcs totaling >= 11.5 m.
        leg = 3.0 / v
        return [
            (leg, v, 0.24),
            (leg, v, -0.24),
            (leg, v, 0.20),
            (leg, v, -0.20),
            (1.5, 0.0, 0.0),
        ]
    if profile == "stop_and_go":
        segs: list[tuple[float, float, float]] = []
        traveled = 0.0
        while traveled < 11.2:
            lv = rng.uniform(max(0.16, 0.7 * v), min(0.40, 1.3 * v))
            dur = rng.uniform(3.5, 5.5)
            segs.append((dur, lv, rng.uniform(-0.18, 0.18)))
            segs.append((0.9, 0.0, 0.0))
            traveled += lv * dur
        segs.append((1.5, 0.0, 0.0))
        return segs
    if profile == "umbmark_cw":
        side_t = 3.0 / v  # 4 x 3.0 m = 12.0 m
        segs = []
        for _ in range(4):
            segs.extend([(side_t, v, 0.0), (0.6, 0.0, 0.0), (turn_90, 0.0, -w), (0.6, 0.0, 0.0)])
        segs.append((1.5, 0.0, 0.0))
        return segs
    if profile == "umbmark_ccw":
        side_t = 3.0 / v  # 4 x 3.0 m = 12.0 m
        segs = []
        for _ in range(4):
            segs.extend([(side_t, v, 0.0), (0.6, 0.0, 0.0), (turn_90, 0.0, w), (0.6, 0.0, 0.0)])
        segs.append((1.5, 0.0, 0.0))
        return segs
    if profile == "mixed_loop":
        segs = []
        traveled = 0.0
        while traveled < 11.5:
            lv = rng.uniform(max(0.18, 0.7 * v), min(0.38, 1.25 * v))
            dur = rng.uniform(3.5, 5.5)
            segs.append((dur, lv, rng.uniform(-0.28, 0.28)))
            traveled += lv * dur
            if rng.random() < 0.35:
                segs.append((rng.uniform(1.2, 2.2), 0.0, rng.choice((-1.0, 1.0)) * rng.uniform(0.25, 0.50)))
        segs.append((1.5, 0.0, 0.0))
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
