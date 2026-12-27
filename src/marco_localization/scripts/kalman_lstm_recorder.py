#!/usr/bin/env python3
"""Timestamp-synchronized, leak-free Gazebo localization recorder.

Key guarantees:
- Emits one row per EKF measurement timestamp once a bracketing GT sample exists.
- Ground truth is linearly interpolated in (x, y) and shortest-arc interpolated in yaw
  to the exact EKF stamp (never extrapolated; samples without a valid bracket are dropped).
- Wheel, IMU, and LiDAR measurements are matched strictly causally (stamp <= ekf_stamp)
  with explicit staleness bounds; stale/future/invalid measurements are never marked valid.
- Validates coordinate frames and cleanly stops, closes CSV, verifies row count, and
  atomically writes manifest.json when the drive completes.
"""

from __future__ import annotations

from collections import deque
import csv
import json
import math
import os
from pathlib import Path
import threading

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


def wrap_angle(angle: float) -> float:
    return math.atan2(math.sin(angle), math.cos(angle))


def _all_finite(*values: float) -> bool:
    return all(math.isfinite(v) for v in values)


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


def validate_frame_compatibility(
    *,
    wheel_frame_id: str,
    wheel_child_frame_id: str,
    ekf_frame_id: str,
    ekf_child_frame_id: str,
    gt_frame_id: str,
    lidar_frame_id: str | None = None,
    imu_frame_id: str | None = None,
) -> None:
    """Ensure every recorded stream matches the MarCO REP-105 frame contract."""
    if wheel_frame_id != "odom" or wheel_child_frame_id != "base_footprint":
        raise ValueError(
            f"Incompatible wheel_odom frames: {wheel_frame_id!r} -> {wheel_child_frame_id!r}"
        )
    if ekf_frame_id != "odom" or ekf_child_frame_id != "base_footprint":
        raise ValueError(
            f"Incompatible EKF frames: {ekf_frame_id!r} -> {ekf_child_frame_id!r}"
        )
    if gt_frame_id not in ("map", "odom"):
        raise ValueError(f"Incompatible ground_truth frame: {gt_frame_id!r}")
    if lidar_frame_id is not None and lidar_frame_id != "map":
        raise ValueError(f"Incompatible LiDAR pose frame: {lidar_frame_id!r} (expected 'map')")
    if imu_frame_id is not None and imu_frame_id not in ("imu_link", "base_footprint", "base_link"):
        raise ValueError(f"Incompatible IMU frame: {imu_frame_id!r}")


def yaw_from_quaternion(q) -> float:
    return math.atan2(2.0 * (q.w * q.z + q.x * q.y), 1.0 - 2.0 * (q.y * q.y + q.z * q.z))


def interpolate_pose(
    p0: tuple[int, float, float, float],
    p1: tuple[int, float, float, float],
    target_ns: int,
) -> tuple[float, float, float]:
    """Linearly interpolate (x, y) and shortest-arc interpolate yaw between p0 and p1."""
    t0, x0, y0, yaw0 = p0
    t1, x1, y1, yaw1 = p1
    if t1 <= t0:
        return x0, y0, wrap_angle(yaw0)
    alpha = (target_ns - t0) / float(t1 - t0)
    x = x0 + alpha * (x1 - x0)
    y = y0 + alpha * (y1 - y0)
    dyaw = wrap_angle(yaw1 - yaw0)
    yaw = wrap_angle(yaw0 + alpha * dyaw)
    return x, y, yaw


class TimestampedStreamSynchronizer:
    """Pure-Python causal stream synchronizer anchored on EKF timestamps."""

    def __init__(
        self,
        *,
        imu_enabled: bool,
        max_wheel_age_s: float = 0.10,
        max_imu_age_s: float = 0.10,
        max_lidar_age_s: float = 5.0,
        max_gt_bracket_gap_s: float = 0.20,
        buffer_size: int = 1000,
    ) -> None:
        self.imu_enabled = bool(imu_enabled)
        self.max_wheel_age_ns = int(round(max_wheel_age_s * 1e9))
        self.max_imu_age_ns = int(round(max_imu_age_s * 1e9))
        self.max_lidar_age_ns = int(round(max_lidar_age_s * 1e9))
        self.max_gt_bracket_gap_ns = int(round(max_gt_bracket_gap_s * 1e9))

        self._wheel: deque[tuple[int, float, float, float, float, float]] = deque(maxlen=buffer_size)
        self._imu: deque[tuple[int, float, float]] = deque(maxlen=buffer_size)
        self._lidar: deque[tuple[int, float, float, float]] = deque(maxlen=buffer_size)
        self._gt: deque[tuple[int, float, float, float]] = deque(maxlen=buffer_size)
        self._pending_ekf: deque[tuple[int, float, float, float, float, float, float, float]] = deque(maxlen=buffer_size)

        self.dropped_invalid = 0
        self.dropped_unbracketed_gt = 0
        self.dropped_stale_wheel = 0
        self.observed_frames: dict[str, str] = {}

    @staticmethod
    def _insert_sorted(buf: deque, item: tuple) -> None:
        stamp = item[0]
        if not buf or stamp >= buf[-1][0]:
            if buf and stamp == buf[-1][0]:
                buf[-1] = item
            else:
                buf.append(item)
            return
        # Out-of-order insert while keeping monotonic order.
        items = list(buf)
        pos = len(items)
        while pos > 0 and items[pos - 1][0] > stamp:
            pos -= 1
        if pos > 0 and items[pos - 1][0] == stamp:
            items[pos - 1] = item
        else:
            items.insert(pos, item)
        buf.clear()
        buf.extend(items[-buf.maxlen:])

    def add_wheel(
        self, stamp_ns: int, x: float, y: float, yaw: float, vx: float, wz: float,
        *, frame_id: str = "odom", child_frame_id: str = "base_footprint",
    ) -> None:
        if stamp_ns <= 0 or not _all_finite(x, y, yaw, vx, wz):
            self.dropped_invalid += 1
            return
        if frame_id != "odom" or child_frame_id != "base_footprint":
            raise ValueError(f"Invalid wheel_odom frame: {frame_id!r} -> {child_frame_id!r}")
        self.observed_frames["wheel_frame_id"] = frame_id
        self.observed_frames["wheel_child_frame_id"] = child_frame_id
        self._insert_sorted(self._wheel, (int(stamp_ns), x, y, wrap_angle(yaw), vx, wz))

    def add_imu(
        self, stamp_ns: int, yaw: float, wz: float, *, frame_id: str = "imu_link",
    ) -> None:
        if not self.imu_enabled:
            return
        if stamp_ns <= 0 or not _all_finite(yaw, wz):
            self.dropped_invalid += 1
            return
        if frame_id not in ("imu_link", "base_footprint", "base_link"):
            raise ValueError(f"Invalid IMU frame: {frame_id!r}")
        self.observed_frames["imu_frame_id"] = frame_id
        self._insert_sorted(self._imu, (int(stamp_ns), wrap_angle(yaw), wz))

    def add_lidar(
        self, stamp_ns: int, x: float, y: float, yaw: float, *, frame_id: str = "map",
    ) -> None:
        if stamp_ns <= 0 or not _all_finite(x, y, yaw):
            self.dropped_invalid += 1
            return
        if frame_id != "map":
            raise ValueError(f"Invalid LiDAR pose frame: {frame_id!r}")
        self.observed_frames["lidar_frame_id"] = frame_id
        self._insert_sorted(self._lidar, (int(stamp_ns), x, y, wrap_angle(yaw)))

    def add_gt(
        self, stamp_ns: int, x: float, y: float, yaw: float, *, frame_id: str = "map",
    ) -> None:
        if stamp_ns <= 0 or not _all_finite(x, y, yaw):
            self.dropped_invalid += 1
            return
        if frame_id not in ("map", "odom"):
            raise ValueError(f"Invalid ground truth frame: {frame_id!r}")
        self.observed_frames["gt_frame_id"] = frame_id
        self._insert_sorted(self._gt, (int(stamp_ns), x, y, wrap_angle(yaw)))

    def add_ekf(
        self, stamp_ns: int, x: float, y: float, yaw: float, vx: float, wz: float,
        cmd_vx: float = 0.0, cmd_wz: float = 0.0,
        *, frame_id: str = "odom", child_frame_id: str = "base_footprint",
    ) -> None:
        if stamp_ns <= 0 or not _all_finite(x, y, yaw, vx, wz, cmd_vx, cmd_wz):
            self.dropped_invalid += 1
            return
        if frame_id != "odom" or child_frame_id != "base_footprint":
            raise ValueError(f"Invalid EKF frame: {frame_id!r} -> {child_frame_id!r}")
        self.observed_frames["ekf_frame_id"] = frame_id
        self.observed_frames["ekf_child_frame_id"] = child_frame_id
        self._insert_sorted(
            self._pending_ekf, (int(stamp_ns), x, y, wrap_angle(yaw), vx, wz, cmd_vx, cmd_wz)
        )

    @staticmethod
    def _latest_causal(buf: deque, target_ns: int, max_age_ns: int):
        best = None
        for item in buf:
            if item[0] <= target_ns:
                best = item
            else:
                break
        if best is None or (target_ns - best[0]) > max_age_ns:
            return None
        return best

    def _interpolate_gt(self, target_ns: int) -> tuple[float, float, float] | None:
        if len(self._gt) < 1:
            return None
        prev = None
        nxt = None
        for item in self._gt:
            if item[0] <= target_ns:
                prev = item
            else:
                nxt = item
                break
        if prev is None:
            return None
        if prev[0] == target_ns:
            return prev[1], prev[2], prev[3]
        if nxt is None:
            return None
        if (nxt[0] - prev[0]) > self.max_gt_bracket_gap_ns:
            return None
        return interpolate_pose(prev, nxt, target_ns)

    def drain_ready(self, *, final_flush: bool = False) -> list[dict]:
        """Emit synchronized rows for every EKF stamp that has a GT bracket."""
        rows: list[dict] = []
        latest_gt_ns = self._gt[-1][0] if self._gt else -1
        while self._pending_ekf:
            ekf = self._pending_ekf[0]
            e_ns, ex, ey, eyaw, evx, ewz, cmd_vx, cmd_wz = ekf
            if not final_flush and latest_gt_ns < e_ns:
                # Wait for future GT sample to bracket e_ns (never extrapolate).
                break
            self._pending_ekf.popleft()
            gt_interp = self._interpolate_gt(e_ns)
            if gt_interp is None:
                self.dropped_unbracketed_gt += 1
                continue

            wheel = self._latest_causal(self._wheel, e_ns, self.max_wheel_age_ns)
            if wheel is None:
                self.dropped_stale_wheel += 1
                continue

            imu = self._latest_causal(self._imu, e_ns, self.max_imu_age_ns) if self.imu_enabled else None
            lidar = self._latest_causal(self._lidar, e_ns, self.max_lidar_age_ns)

            gx, gy, gyaw = gt_interp
            rows.append({
                "t_ns": e_ns,
                "wheel_stamp_ns": wheel[0], "wheel_x": wheel[1], "wheel_y": wheel[2],
                "wheel_yaw": wheel[3], "wheel_vx": wheel[4], "wheel_wz": wheel[5], "wheel_valid": 1,
                "imu_stamp_ns": imu[0] if imu else 0,
                "imu_yaw": imu[1] if imu else 0.0,
                "imu_wz": imu[2] if imu else 0.0,
                "imu_valid": 1 if imu else 0,
                "ekf_stamp_ns": e_ns, "ekf_x": ex, "ekf_y": ey,
                "ekf_yaw": eyaw, "ekf_vx": evx, "ekf_wz": ewz, "ekf_valid": 1,
                "lidar_stamp_ns": lidar[0] if lidar else 0,
                "lidar_x": lidar[1] if lidar else 0.0,
                "lidar_y": lidar[2] if lidar else 0.0,
                "lidar_yaw": lidar[3] if lidar else 0.0,
                "lidar_valid": 1 if lidar else 0,
                "gt_stamp_ns": e_ns, "gt_x": gx, "gt_y": gy, "gt_yaw": gyaw, "gt_valid": 1,
                "cmd_vx": cmd_vx, "cmd_wz": cmd_wz,
            })
        return rows


def verify_csv_row_count(csv_path: Path, expected_rows: int) -> int:
    """Re-open closed CSV and verify actual written data rows match expected_rows."""
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if header != STREAM_COLUMNS:
            raise ValueError(f"CSV header mismatch in {csv_path}")
        actual = sum(1 for _ in reader)
    if actual != expected_rows:
        raise ValueError(
            f"Manifest sample count mismatch for {csv_path}: expected {expected_rows}, found {actual}"
        )
    return actual


class RecordingSession:
    """Safe CSV writer + idempotent finalization + row-count verification."""

    def __init__(
        self,
        output_dir: Path,
        manifest_base: dict,
        synchronizer: TimestampedStreamSynchronizer,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.csv_path = self.output_dir / "streams.csv"
        self.manifest_path = self.output_dir / "manifest.json"
        self._manifest_base = dict(manifest_base)
        self.sync = synchronizer
        self._lock = threading.Lock()
        self._closed = False
        self._rows_written = 0
        self._fh = self.csv_path.open("w", newline="", encoding="utf-8")
        self._writer = csv.DictWriter(self._fh, fieldnames=STREAM_COLUMNS)
        self._writer.writeheader()
        self._fh.flush()

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def rows_written(self) -> int:
        return self._rows_written

    def flush_ready(self, *, final_flush: bool = False) -> int:
        with self._lock:
            if self._closed:
                return 0
            rows = self.sync.drain_ready(final_flush=final_flush)
            for row in rows:
                self._writer.writerow(row)
                self._rows_written += 1
            if rows:
                self._fh.flush()
            return len(rows)

    def finalize(self) -> dict:
        """Stop recording, drain remaining valid rows, close CSV, verify count, write manifest."""
        with self._lock:
            if self._closed:
                return json.loads(self.manifest_path.read_text(encoding="utf-8"))
            rows = self.sync.drain_ready(final_flush=True)
            for row in rows:
                self._writer.writerow(row)
                self._rows_written += 1
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._fh.close()
            self._closed = True

            verified_count = verify_csv_row_count(self.csv_path, self._rows_written)
            manifest = {
                **self._manifest_base,
                "num_samples": verified_count,
                "csv_row_count_verified": True,
                "sync_mode": "ekf_stamp_with_gt_interpolation",
                "frames": dict(self.sync.observed_frames),
                "dropped_counts": {
                    "invalid": self.sync.dropped_invalid,
                    "unbracketed_gt": self.sync.dropped_unbracketed_gt,
                    "stale_wheel": self.sync.dropped_stale_wheel,
                },
            }
            tmp_path = self.manifest_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_path, self.manifest_path)
            return manifest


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
    max_wheel_age_s: float = 0.10,
    max_imu_age_s: float = 0.10,
    max_lidar_age_s: float = 5.0,
    max_gt_bracket_gap_s: float = 0.20,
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
        "sync_thresholds_s": {
            "max_wheel_age_s": float(max_wheel_age_s),
            "max_imu_age_s": float(max_imu_age_s),
            "max_lidar_age_s": float(max_lidar_age_s),
            "max_gt_bracket_gap_s": float(max_gt_bracket_gap_s),
        },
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
            self.declare_parameter("stop_on_complete", True)

            self._wheel_topic = str(self.get_parameter("wheel_topic").value)
            validate_no_ideal_odom_leak(
                self._wheel_topic, bool(self.get_parameter("publish_ideal_odom").value)
            )
            self._imu_enabled = bool(self.get_parameter("imu_enabled").value)
            self._lidar_mode = str(self.get_parameter("lidar_mode").value)
            self._stop_on_complete = bool(self.get_parameter("stop_on_complete").value)
            self._cmd = (0.0, 0.0)
            self.completed = False

            sync = TimestampedStreamSynchronizer(imu_enabled=self._imu_enabled)
            manifest_base = build_manifest(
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
                sample_rate_hz=float(self.get_parameter("sample_rate_hz").value),
                num_samples=0,
            )
            self._session = RecordingSession(
                Path(str(self.get_parameter("output_dir").value)).expanduser(),
                manifest_base,
                sync,
            )

            self._tf_buffer = Buffer(cache_time=Duration(seconds=10.0))
            self._tf_listener = TransformListener(self._tf_buffer, self)

            self.create_subscription(Odometry, self._wheel_topic, self._wheel_cb, 50)
            self.create_subscription(Odometry, str(self.get_parameter("ekf_topic").value), self._ekf_cb, 50)
            self.create_subscription(Odometry, str(self.get_parameter("gt_topic").value), self._gt_cb, 50)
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
            self._timer = self.create_timer(0.05, self._drain_tick)

        @staticmethod
        def _stamp_ns(msg) -> int:
            return int(msg.header.stamp.sec) * 1_000_000_000 + int(msg.header.stamp.nanosec)

        def _wheel_cb(self, msg: Odometry) -> None:
            if self._session.is_closed:
                return
            self._session.sync.add_wheel(
                self._stamp_ns(msg),
                msg.pose.pose.position.x,
                msg.pose.pose.position.y,
                yaw_from_quaternion(msg.pose.pose.orientation),
                msg.twist.twist.linear.x,
                msg.twist.twist.angular.z,
                frame_id=msg.header.frame_id,
                child_frame_id=msg.child_frame_id,
            )

        def _ekf_cb(self, msg: Odometry) -> None:
            if self._session.is_closed:
                return
            self._session.sync.add_ekf(
                self._stamp_ns(msg),
                msg.pose.pose.position.x,
                msg.pose.pose.position.y,
                yaw_from_quaternion(msg.pose.pose.orientation),
                msg.twist.twist.linear.x,
                msg.twist.twist.angular.z,
                self._cmd[0],
                self._cmd[1],
                frame_id=msg.header.frame_id,
                child_frame_id=msg.child_frame_id,
            )

        def _imu_cb(self, msg: Imu) -> None:
            if self._session.is_closed:
                return
            self._session.sync.add_imu(
                self._stamp_ns(msg),
                yaw_from_quaternion(msg.orientation),
                msg.angular_velocity.z,
                frame_id=msg.header.frame_id,
            )

        def _amcl_cb(self, msg: PoseWithCovarianceStamped) -> None:
            if self._session.is_closed:
                return
            self._session.sync.add_lidar(
                self._stamp_ns(msg),
                msg.pose.pose.position.x,
                msg.pose.pose.position.y,
                yaw_from_quaternion(msg.pose.pose.orientation),
                frame_id=msg.header.frame_id,
            )

        def _gt_cb(self, msg: Odometry) -> None:
            if self._session.is_closed:
                return
            self._session.sync.add_gt(
                self._stamp_ns(msg),
                msg.pose.pose.position.x,
                msg.pose.pose.position.y,
                yaw_from_quaternion(msg.pose.pose.orientation),
                frame_id=msg.header.frame_id,
            )

        def _cmd_cb(self, msg: Twist) -> None:
            self._cmd = (msg.linear.x, msg.angular.z)

        def _poll_slam_tf(self) -> None:
            if self._lidar_mode != "slam" or self._session.is_closed:
                return
            try:
                tf = self._tf_buffer.lookup_transform("map", "base_footprint", Time())
            except TransformException:
                return
            self._session.sync.add_lidar(
                self._stamp_ns(tf),
                tf.transform.translation.x,
                tf.transform.translation.y,
                yaw_from_quaternion(tf.transform.rotation),
                frame_id=tf.header.frame_id,
            )

        def _drain_tick(self) -> None:
            if self._session.is_closed:
                return
            self._poll_slam_tf()
            self._session.flush_ready(final_flush=False)

        def _done_cb(self, msg: Bool) -> None:
            if not msg.data or self._session.is_closed:
                return
            self.completed = True
            self._timer.cancel()
            manifest = self._session.finalize()
            self.get_logger().info(
                f"Recording finalized & verified: {manifest['num_samples']} rows -> {self._session.output_dir}"
            )
            if self._stop_on_complete and rclpy.ok():
                rclpy.shutdown()

        def destroy_node(self) -> bool:
            if not self._session.is_closed:
                self._session.finalize()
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
