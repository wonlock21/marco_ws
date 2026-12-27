#!/usr/bin/env python3
"""Record one isolated Gazebo localization drive in liftant-localization-recording-v1 format."""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path

RECORDING_SCHEMA = "liftant-localization-recording-v1"
STREAM_COLUMNS = [
    "t_ns",
    "wheel_stamp_ns", "wheel_x", "wheel_y", "wheel_yaw", "wheel_vx", "wheel_wz", "wheel_valid",
    "imu_stamp_ns", "imu_yaw", "imu_wz", "imu_valid",
    "ekf_stamp_ns", "ekf_x", "ekf_y", "ekf_yaw", "ekf_vx", "ekf_wz", "ekf_valid",
    "lidar_stamp_ns", "lidar_x", "lidar_y", "lidar_yaw", "lidar_valid",
    "gt_stamp_ns", "gt_x", "gt_y", "gt_yaw", "gt_valid",
    "cmd_vx", "cmd_wz",
]


def validate_no_ideal_odom_leak(wheel_topic: str, publish_ideal_odom: bool) -> None:
    """Reject recording configurations that can leak Gazebo physical pose."""
    if publish_ideal_odom:
        raise ValueError(
            "Leakage guard: publish_ideal_odom must be false during Kalman+LSTM dataset recording."
        )
    if wheel_topic.rstrip("/") == "/odom":
        raise ValueError(
            "Leakage guard: wheel_topic cannot be /odom in Gazebo mode; use /wheel_odom or /wheel_odom_noisy."
        )


def yaw_from_quaternion(q) -> float:
    return math.atan2(2.0 * (q.w * q.z + q.x * q.y), 1.0 - 2.0 * (q.y * q.y + q.z * q.z))


def build_manifest(
    *,
    source: str,
    drive_id: str,
    seed: int,
    profile: str,
    imu_enabled: bool,
    lidar_pose_source: str,
    wheel_topic: str,
    ekf_config: str,
    wheel_mu: float,
    wheel_error_params: dict,
    sample_rate_hz: float,
    num_samples: int,
) -> dict:
    return {
        "schema": RECORDING_SCHEMA,
        "source": source,
        "drive_id": drive_id,
        "seed": seed,
        "profile": profile,
        "imu_enabled": bool(imu_enabled),
        "lidar_pose_source": lidar_pose_source,
        "wheel_topic": wheel_topic,
        "ekf_config": ekf_config,
        "wheel_mu": float(wheel_mu),
        "wheel_error_params": wheel_error_params,
        "ground_truth_role": "label_and_eval_only",
        "leak_free_odom": True,
        "sample_rate_hz": float(sample_rate_hz),
        "num_samples": int(num_samples),
    }


def main(args=None) -> None:
    import rclpy
    from geometry_msgs.msg import PoseWithCovarianceStamped, Twist
    from nav_msgs.msg import Odometry
    from rclpy.duration import Duration
    from rclpy.node import Node
    from rclpy.qos import qos_profile_sensor_data
    from rclpy.time import Time
    from sensor_msgs.msg import Imu
    from std_msgs.msg import Bool
    from tf2_ros import Buffer, TransformException, TransformListener

    class KalmanLstmRecorder(Node):
        def __init__(self) -> None:
            super().__init__("kalman_lstm_recorder")
            self.declare_parameter("output_dir", "/tmp/kalman_lstm_run")
            self.declare_parameter("drive_id", "gazebo_run_0")
            self.declare_parameter("seed", 0)
            self.declare_parameter("profile", "mixed_loop")
            self.declare_parameter("imu_enabled", False)
            self.declare_parameter("publish_ideal_odom", False)
            self.declare_parameter("wheel_topic", "/wheel_odom")
            self.declare_parameter("ekf_topic", "/odometry/filtered")
            self.declare_parameter("ekf_config", "ekf_wheel_odom.yaml")
            self.declare_parameter("lidar_mode", "amcl")
            self.declare_parameter("lidar_topic", "/amcl_pose")
            self.declare_parameter("imu_topic", "/imu/data_raw")
            self.declare_parameter("gt_topic", "/ground_truth/odom")
            self.declare_parameter("wheel_mu", 1.2)
            self.declare_parameter("wheel_error_json", "{}")
            self.declare_parameter("sample_rate_hz", 50.0)

            self._wheel_topic = str(self.get_parameter("wheel_topic").value)
            validate_no_ideal_odom_leak(
                self._wheel_topic, bool(self.get_parameter("publish_ideal_odom").value)
            )
            self._output_dir = Path(str(self.get_parameter("output_dir").value)).expanduser()
            self._output_dir.mkdir(parents=True, exist_ok=True)
            self._imu_enabled = bool(self.get_parameter("imu_enabled").value)
            self._lidar_mode = str(self.get_parameter("lidar_mode").value)
            self._rate = float(self.get_parameter("sample_rate_hz").value)
            self._latest: dict[str, dict] = {}
            self._rows = 0
            self._cmd = (0.0, 0.0)

            self._csv_file = (self._output_dir / "streams.csv").open("w", newline="", encoding="utf-8")
            self._writer = csv.DictWriter(self._csv_file, fieldnames=STREAM_COLUMNS)
            self._writer.writeheader()

            self._tf_buffer = Buffer(cache_time=Duration(seconds=10.0))
            self._tf_listener = TransformListener(self._tf_buffer, self)

            self.create_subscription(Odometry, self._wheel_topic, self._wheel_cb, 30)
            self.create_subscription(Odometry, str(self.get_parameter("ekf_topic").value), self._ekf_cb, 30)
            self.create_subscription(Odometry, str(self.get_parameter("gt_topic").value), self._gt_cb, 30)
            self.create_subscription(Twist, "/cmd_vel", self._cmd_cb, 20)
            if self._imu_enabled:
                self.create_subscription(
                    Imu, str(self.get_parameter("imu_topic").value), self._imu_cb, qos_profile_sensor_data
                )
            if self._lidar_mode == "amcl":
                self.create_subscription(
                    PoseWithCovarianceStamped, str(self.get_parameter("lidar_topic").value), self._amcl_cb, 20
                )
            self.create_subscription(Bool, "/kalman_lstm_drive/completed", self._done_cb, 1)
            self.create_timer(1.0 / self._rate, self._tick)

        @staticmethod
        def _stamp_ns(msg) -> int:
            return int(msg.header.stamp.sec) * 1_000_000_000 + int(msg.header.stamp.nanosec)

        def _wheel_cb(self, msg: Odometry) -> None:
            self._latest["wheel"] = {
                "stamp_ns": self._stamp_ns(msg),
                "x": msg.pose.pose.position.x,
                "y": msg.pose.pose.position.y,
                "yaw": yaw_from_quaternion(msg.pose.pose.orientation),
                "vx": msg.twist.twist.linear.x,
                "wz": msg.twist.twist.angular.z,
            }

        def _ekf_cb(self, msg: Odometry) -> None:
            self._latest["ekf"] = {
                "stamp_ns": self._stamp_ns(msg),
                "x": msg.pose.pose.position.x,
                "y": msg.pose.pose.position.y,
                "yaw": yaw_from_quaternion(msg.pose.pose.orientation),
                "vx": msg.twist.twist.linear.x,
                "wz": msg.twist.twist.angular.z,
            }

        def _imu_cb(self, msg: Imu) -> None:
            self._latest["imu"] = {
                "stamp_ns": self._stamp_ns(msg),
                "yaw": yaw_from_quaternion(msg.orientation),
                "wz": msg.angular_velocity.z,
            }

        def _amcl_cb(self, msg: PoseWithCovarianceStamped) -> None:
            self._latest["lidar"] = {
                "stamp_ns": self._stamp_ns(msg),
                "x": msg.pose.pose.position.x,
                "y": msg.pose.pose.position.y,
                "yaw": yaw_from_quaternion(msg.pose.pose.orientation),
            }

        def _gt_cb(self, msg: Odometry) -> None:
            self._latest["gt"] = {
                "stamp_ns": self._stamp_ns(msg),
                "x": msg.pose.pose.position.x,
                "y": msg.pose.pose.position.y,
                "yaw": yaw_from_quaternion(msg.pose.pose.orientation),
            }

        def _cmd_cb(self, msg: Twist) -> None:
            self._cmd = (msg.linear.x, msg.angular.z)

        def _poll_slam_tf(self) -> None:
            if self._lidar_mode != "slam":
                return
            try:
                tf = self._tf_buffer.lookup_transform("map", "base_footprint", Time())
            except TransformException:
                return
            self._latest["lidar"] = {
                "stamp_ns": self._stamp_ns(tf),
                "x": tf.transform.translation.x,
                "y": tf.transform.translation.y,
                "yaw": yaw_from_quaternion(tf.transform.rotation),
            }

        def _tick(self) -> None:
            now_ns = self.get_clock().now().nanoseconds
            if now_ns == 0 or "wheel" not in self._latest or "ekf" not in self._latest:
                return
            self._poll_slam_tf()
            w = self._latest["wheel"]
            e = self._latest["ekf"]
            i = self._latest.get("imu")
            l = self._latest.get("lidar")
            g = self._latest.get("gt")
            row = {
                "t_ns": now_ns,
                "wheel_stamp_ns": w["stamp_ns"], "wheel_x": w["x"], "wheel_y": w["y"],
                "wheel_yaw": w["yaw"], "wheel_vx": w["vx"], "wheel_wz": w["wz"], "wheel_valid": 1,
                "imu_stamp_ns": i["stamp_ns"] if i else 0, "imu_yaw": i["yaw"] if i else 0.0,
                "imu_wz": i["wz"] if i else 0.0, "imu_valid": 1 if (self._imu_enabled and i) else 0,
                "ekf_stamp_ns": e["stamp_ns"], "ekf_x": e["x"], "ekf_y": e["y"],
                "ekf_yaw": e["yaw"], "ekf_vx": e["vx"], "ekf_wz": e["wz"], "ekf_valid": 1,
                "lidar_stamp_ns": l["stamp_ns"] if l else 0, "lidar_x": l["x"] if l else 0.0,
                "lidar_y": l["y"] if l else 0.0, "lidar_yaw": l["yaw"] if l else 0.0,
                "lidar_valid": 1 if l else 0,
                "gt_stamp_ns": g["stamp_ns"] if g else 0, "gt_x": g["x"] if g else 0.0,
                "gt_y": g["y"] if g else 0.0, "gt_yaw": g["yaw"] if g else 0.0,
                "gt_valid": 1 if g else 0,
                "cmd_vx": self._cmd[0], "cmd_wz": self._cmd[1],
            }
            self._writer.writerow(row)
            self._rows += 1
            if self._rows % 100 == 0:
                self._csv_file.flush()

        def _done_cb(self, msg: Bool) -> None:
            if msg.data:
                self._write_manifest()
                self.get_logger().info(f"Recording complete: {self._rows} rows -> {self._output_dir}")

        def _write_manifest(self) -> None:
            manifest = build_manifest(
                source="gazebo_fortress",
                drive_id=str(self.get_parameter("drive_id").value),
                seed=int(self.get_parameter("seed").value),
                profile=str(self.get_parameter("profile").value),
                imu_enabled=self._imu_enabled,
                lidar_pose_source=f"gazebo_{self._lidar_mode}",
                wheel_topic=self._wheel_topic,
                ekf_config=str(self.get_parameter("ekf_config").value),
                wheel_mu=float(self.get_parameter("wheel_mu").value),
                wheel_error_params=json.loads(str(self.get_parameter("wheel_error_json").value)),
                sample_rate_hz=self._rate,
                num_samples=self._rows,
            )
            (self._output_dir / "manifest.json").write_text(
                json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
            )

        def destroy_node(self) -> bool:
            self._write_manifest()
            self._csv_file.flush()
            self._csv_file.close()
            return super().destroy_node()

    rclpy.init(args=args)
    node = KalmanLstmRecorder()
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
