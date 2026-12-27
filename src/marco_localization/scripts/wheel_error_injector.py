#!/usr/bin/env python3
"""Inject reproducible wheel/encoder errors onto /wheel_odom while preserving original timestamps."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import random


def wrap_angle(angle: float) -> float:
    return math.atan2(math.sin(angle), math.cos(angle))


@dataclass(frozen=True)
class WheelErrorConfig:
    seed: int = 0
    scale_error_left: float = 0.0
    scale_error_right: float = 0.0
    wheel_separation_nominal: float = 0.460
    wheel_separation_actual: float = 0.460
    turn_slip_factor: float = 0.0
    longitudinal_slip_left: float = 0.0
    longitudinal_slip_right: float = 0.0
    slip_burst_prob: float = 0.0
    slip_burst_duration_s: float = 0.5
    slip_burst_scale: float = 0.15
    linear_noise_std: float = 0.0
    angular_noise_std: float = 0.0
    delay_samples: int = 0
    dropout_prob: float = 0.0


class WheelErrorInjectorCore:
    """Pure-Python wheel odometry error injector preserving original measurement stamps."""

    def __init__(self, config: WheelErrorConfig) -> None:
        if config.wheel_separation_nominal <= 0.0 or config.wheel_separation_actual <= 0.0:
            raise ValueError("wheel_separation values must be positive")
        if not 0.0 <= config.dropout_prob < 1.0:
            raise ValueError("dropout_prob must be in [0, 1)")
        if config.delay_samples < 0:
            raise ValueError("delay_samples must be non-negative")
        self.config = config
        self._rng = random.Random(config.seed)
        self._last_t: float | None = None
        self._x = 0.0
        self._y = 0.0
        self._yaw = 0.0
        self._burst_until = -math.inf
        self._delay_queue: deque[tuple[float, int, float, float, float, float, float]] = deque()

    def process(
        self,
        t_s: float,
        vx: float,
        wz: float,
        *,
        stamp_ns: int | None = None,
    ) -> tuple[float, float, float, float, float, float] | None:
        """Consume clean (t_s, vx, wz) and emit corrupted (orig_t_s, x, y, yaw, vx, wz)."""
        res = self.process_stamped(
            stamp_ns if stamp_ns is not None else int(round(t_s * 1e9)),
            vx,
            wz,
            t_s=t_s,
        )
        if res is None:
            return None
        orig_t_s, _orig_ns, x, y, yaw, mv, mw = res
        return (orig_t_s, x, y, yaw, mv, mw)

    def process_stamped(
        self,
        stamp_ns: int,
        vx: float,
        wz: float,
        *,
        t_s: float | None = None,
    ) -> tuple[float, int, float, float, float, float, float] | None:
        """Emit (orig_t_s, orig_stamp_ns, x, y, yaw, vx, wz) preserving exact original stamp_ns."""
        cur_t = float(t_s) if t_s is not None else stamp_ns * 1e-9
        if self._last_t is None or cur_t < self._last_t:
            self._last_t = cur_t
            self._x = 0.0
            self._y = 0.0
            self._yaw = 0.0
            self._burst_until = -math.inf
            self._delay_queue.clear()
            sample = (cur_t, int(stamp_ns), 0.0, 0.0, 0.0, 0.0, 0.0)
            if self.config.delay_samples > 0:
                self._delay_queue.append(sample)
                return None
            return sample

        dt = cur_t - self._last_t
        self._last_t = cur_t
        if dt <= 0.0:
            return None

        cfg = self.config
        if cfg.dropout_prob > 0.0 and self._rng.random() < cfg.dropout_prob:
            return None

        half_nom = 0.5 * cfg.wheel_separation_nominal
        v_left_true = vx - wz * half_nom
        v_right_true = vx + wz * half_nom

        burst = 0.0
        if cfg.slip_burst_prob > 0.0:
            if cur_t < self._burst_until:
                burst = cfg.slip_burst_scale
            elif self._rng.random() < cfg.slip_burst_prob * dt:
                self._burst_until = cur_t + cfg.slip_burst_duration_s
                burst = cfg.slip_burst_scale

        denom_l = max(0.2, 1.0 - cfg.longitudinal_slip_left - burst)
        denom_r = max(0.2, 1.0 - cfg.longitudinal_slip_right - burst)
        v_left_wheel = v_left_true / denom_l
        v_right_wheel = v_right_true / denom_r

        if cfg.turn_slip_factor > 0.0:
            rot = 0.5 * (v_right_wheel - v_left_wheel)
            inflated = rot / max(0.2, 1.0 - cfg.turn_slip_factor)
            mean = 0.5 * (v_left_wheel + v_right_wheel)
            v_left_wheel = mean - inflated
            v_right_wheel = mean + inflated

        v_left_meas = v_left_wheel * (1.0 + cfg.scale_error_left)
        v_right_meas = v_right_wheel * (1.0 + cfg.scale_error_right)

        v_meas = 0.5 * (v_left_meas + v_right_meas)
        w_meas = (v_right_meas - v_left_meas) / cfg.wheel_separation_actual

        if cfg.linear_noise_std > 0.0:
            v_meas += self._rng.gauss(0.0, cfg.linear_noise_std)
        if cfg.angular_noise_std > 0.0:
            w_meas += self._rng.gauss(0.0, cfg.angular_noise_std)

        d_dist = v_meas * dt
        d_yaw = w_meas * dt
        if abs(d_yaw) < 1e-9:
            self._x += d_dist * math.cos(self._yaw)
            self._y += d_dist * math.sin(self._yaw)
        else:
            radius = d_dist / d_yaw
            self._x += radius * (math.sin(self._yaw + d_yaw) - math.sin(self._yaw))
            self._y -= radius * (math.cos(self._yaw + d_yaw) - math.cos(self._yaw))
        self._yaw = wrap_angle(self._yaw + d_yaw)

        sample = (cur_t, int(stamp_ns), self._x, self._y, self._yaw, v_meas, w_meas)
        if cfg.delay_samples > 0:
            self._delay_queue.append(sample)
            if len(self._delay_queue) <= cfg.delay_samples:
                return None
            return self._delay_queue.popleft()
        return sample


def main(args=None) -> None:
    import rclpy
    from nav_msgs.msg import Odometry
    from rclpy.node import Node

    class WheelErrorInjectorNode(Node):
        def __init__(self) -> None:
            super().__init__("wheel_error_injector")
            self.declare_parameter("input_topic", "/wheel_odom")
            self.declare_parameter("output_topic", "/wheel_odom_noisy")
            self.declare_parameter("seed", 0)
            self.declare_parameter("scale_error_left", 0.0)
            self.declare_parameter("scale_error_right", 0.0)
            self.declare_parameter("wheel_separation_nominal", 0.460)
            self.declare_parameter("wheel_separation_actual", 0.460)
            self.declare_parameter("turn_slip_factor", 0.0)
            self.declare_parameter("longitudinal_slip_left", 0.0)
            self.declare_parameter("longitudinal_slip_right", 0.0)
            self.declare_parameter("slip_burst_prob", 0.0)
            self.declare_parameter("slip_burst_duration_s", 0.5)
            self.declare_parameter("slip_burst_scale", 0.15)
            self.declare_parameter("linear_noise_std", 0.0)
            self.declare_parameter("angular_noise_std", 0.0)
            self.declare_parameter("delay_samples", 0)
            self.declare_parameter("dropout_prob", 0.0)

            cfg = WheelErrorConfig(
                seed=int(self.get_parameter("seed").value),
                scale_error_left=float(self.get_parameter("scale_error_left").value),
                scale_error_right=float(self.get_parameter("scale_error_right").value),
                wheel_separation_nominal=float(self.get_parameter("wheel_separation_nominal").value),
                wheel_separation_actual=float(self.get_parameter("wheel_separation_actual").value),
                turn_slip_factor=float(self.get_parameter("turn_slip_factor").value),
                longitudinal_slip_left=float(self.get_parameter("longitudinal_slip_left").value),
                longitudinal_slip_right=float(self.get_parameter("longitudinal_slip_right").value),
                slip_burst_prob=float(self.get_parameter("slip_burst_prob").value),
                slip_burst_duration_s=float(self.get_parameter("slip_burst_duration_s").value),
                slip_burst_scale=float(self.get_parameter("slip_burst_scale").value),
                linear_noise_std=float(self.get_parameter("linear_noise_std").value),
                angular_noise_std=float(self.get_parameter("angular_noise_std").value),
                delay_samples=int(self.get_parameter("delay_samples").value),
                dropout_prob=float(self.get_parameter("dropout_prob").value),
            )
            self._core = WheelErrorInjectorCore(cfg)
            self._pub = self.create_publisher(
                Odometry, str(self.get_parameter("output_topic").value), 20
            )
            self.create_subscription(
                Odometry, str(self.get_parameter("input_topic").value), self._cb, 20
            )

        def _cb(self, msg: Odometry) -> None:
            stamp_ns = int(msg.header.stamp.sec) * 1_000_000_000 + int(msg.header.stamp.nanosec)
            result = self._core.process_stamped(
                stamp_ns, msg.twist.twist.linear.x, msg.twist.twist.angular.z
            )
            if result is None:
                return
            _, orig_stamp_ns, x, y, yaw, vx, wz = result
            out = Odometry()
            out.header.frame_id = msg.header.frame_id
            # Preserve exact original measurement timestamp (do NOT overwrite with arrival time).
            sec, nanosec = divmod(orig_stamp_ns, 1_000_000_000)
            out.header.stamp.sec = int(sec)
            out.header.stamp.nanosec = int(nanosec)
            out.child_frame_id = msg.child_frame_id
            out.pose.pose.position.x = x
            out.pose.pose.position.y = y
            out.pose.pose.orientation.z = math.sin(0.5 * yaw)
            out.pose.pose.orientation.w = math.cos(0.5 * yaw)
            out.pose.covariance = msg.pose.covariance
            out.twist.twist.linear.x = vx
            out.twist.twist.angular.z = wz
            out.twist.covariance = msg.twist.covariance
            self._pub.publish(out)

    rclpy.init(args=args)
    node = WheelErrorInjectorNode()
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
