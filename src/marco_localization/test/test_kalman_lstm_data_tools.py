"""Pure-Python regression tests for Kalman + LSTM Gazebo data collection tools."""

import csv
import importlib.util
import json
import math
from pathlib import Path
import py_compile
import sys
import xml.etree.ElementTree as ET

import pytest
import yaml

PKG = Path(__file__).resolve().parents[1]
SIM = PKG.parent / "marco_simulation"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


injector = _load(PKG / "scripts" / "wheel_error_injector.py", "wheel_error_injector")
drive = _load(PKG / "scripts" / "kalman_lstm_drive.py", "kalman_lstm_drive")
recorder = _load(PKG / "scripts" / "kalman_lstm_recorder.py", "kalman_lstm_recorder")


def test_wheel_error_injector_nominal_matches_straight_line():
    core = injector.WheelErrorInjectorCore(injector.WheelErrorConfig(seed=7))
    assert core.process(0.0, 0.2, 0.0) == (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    out = None
    for i in range(1, 101):
        out = core.process(i * 0.02, 0.25, 0.0)
    _, x, y, yaw, vx, wz = out
    assert math.isclose(x, 0.5, abs_tol=1e-6)
    assert math.isclose(y, 0.0, abs_tol=1e-6)
    assert math.isclose(yaw, 0.0, abs_tol=1e-6)
    assert math.isclose(vx, 0.25, abs_tol=1e-6)
    assert math.isclose(wz, 0.0, abs_tol=1e-6)


def test_wheel_error_injector_preserves_original_timestamp_when_delayed():
    """Regression for PR review #4: delayed samples must keep original measurement stamp."""
    cfg = injector.WheelErrorConfig(
        seed=42, scale_error_left=0.04, scale_error_right=0.04,
        longitudinal_slip_left=0.1, longitudinal_slip_right=0.1,
        turn_slip_factor=0.15, delay_samples=3,
    )
    core = injector.WheelErrorInjectorCore(cfg)
    stamps_ns = [1_000_000_000 + i * 20_000_000 for i in range(6)]
    # First 3 samples buffered -> None
    assert core.process_stamped(stamps_ns[0], 0.0, 0.0) is None
    assert core.process_stamped(stamps_ns[1], 0.2, 0.1) is None
    assert core.process_stamped(stamps_ns[2], 0.2, 0.1) is None
    # 4th arrival releases sample 0 with sample 0's EXACT original stamp_ns.
    out0 = core.process_stamped(stamps_ns[3], 0.2, 0.1)
    assert out0 is not None
    assert out0[1] == stamps_ns[0]
    # 5th arrival releases sample 1 with sample 1's EXACT original stamp_ns and inflated vx.
    out1 = core.process_stamped(stamps_ns[4], 0.2, 0.1)
    assert out1 is not None
    assert out1[1] == stamps_ns[1]
    assert out1[5] > 0.2


def test_synchronizer_interpolates_gt_with_angle_wrap_and_rejects_stale():
    """Regression for PR review #1: GT interpolated to exact EKF stamp, stale/future rejected."""
    sync = recorder.TimestampedStreamSynchronizer(
        imu_enabled=True, max_wheel_age_s=0.10, max_imu_age_s=0.10, max_gt_bracket_gap_s=0.20,
    )
    # GT crosses +/-pi boundary between t=1.00 s (+178 deg) and t=1.04 s (-178 deg).
    sync.add_gt(1_000_000_000, 0.0, 0.0, math.radians(178.0), frame_id="map")
    sync.add_gt(1_040_000_000, 0.4, 0.8, math.radians(-178.0), frame_id="map")

    # Fresh wheel at 1.01 s, stale IMU at 0.80 s (> 0.10 s), EKF at 1.02 s (midpoint!).
    sync.add_wheel(1_010_000_000, 0.1, 0.0, 0.0, 0.25, 0.0, frame_id="odom", child_frame_id="base_footprint")
    sync.add_imu(800_000_000, 0.5, 0.0, frame_id="imu_link")
    sync.add_ekf(1_020_000_000, 0.2, 0.3, 0.0, 0.25, 0.0, frame_id="odom", child_frame_id="base_footprint")
    # Unbracketed trailing EKF at 1.06 s (no GT >= 1.06 s -> must NOT extrapolate).
    sync.add_ekf(1_060_000_000, 0.5, 0.6, 0.0, 0.25, 0.0, frame_id="odom", child_frame_id="base_footprint")

    rows = sync.drain_ready(final_flush=True)
    assert len(rows) == 1
    row = rows[0]
    assert row["ekf_stamp_ns"] == 1_020_000_000
    assert row["gt_stamp_ns"] == 1_020_000_000
    assert math.isclose(row["gt_x"], 0.2, abs_tol=1e-6)
    assert math.isclose(row["gt_y"], 0.4, abs_tol=1e-6)
    # Shortest-arc midpoint between +178 deg and -178 deg is +/-180 deg (pi).
    assert abs(abs(row["gt_yaw"]) - math.pi) < 1e-6
    assert row["wheel_valid"] == 1
    assert row["imu_valid"] == 0  # stale IMU excluded
    assert sync.dropped_unbracketed_gt == 1


def test_synchronizer_rejects_mismatched_frames():
    """Regression for PR review #1: coordinate frame compatibility enforcement."""
    sync = recorder.TimestampedStreamSynchronizer(imu_enabled=False)
    with pytest.raises(ValueError, match="wheel_odom frame"):
        sync.add_wheel(1_000_000_000, 0.0, 0.0, 0.0, 0.0, 0.0, frame_id="map", child_frame_id="base_footprint")
    with pytest.raises(ValueError, match="LiDAR pose frame"):
        sync.add_lidar(1_000_000_000, 0.0, 0.0, 0.0, frame_id="odom")
    with pytest.raises(ValueError, match="EKF frame"):
        sync.add_ekf(1_000_000_000, 0.0, 0.0, 0.0, 0.0, 0.0, frame_id="map", child_frame_id="base_footprint")


def test_recording_session_stops_closes_and_verifies_row_count(tmp_path):
    """Regression for PR review #2: clean stop, CSV close, and manifest row verification."""
    sync = recorder.TimestampedStreamSynchronizer(imu_enabled=False)
    base = recorder.build_manifest(
        source="gazebo_fortress", drive_id="d_close", seed=7, profile="straight",
        imu_enabled=False, lidar_pose_source="gazebo_amcl", wheel_topic="/wheel_odom",
        ekf_config="ekf_wheel_odom.yaml", wheel_mu=1.2, wheel_error_params={},
        sample_rate_hz=50.0, num_samples=0,
    )
    session = recorder.RecordingSession(tmp_path / "run1", base, sync)
    for k in range(5):
        t = 1_000_000_000 + k * 20_000_000
        sync.add_gt(t, 0.01 * k, 0.0, 0.0, frame_id="map")
        sync.add_wheel(t, 0.01 * k, 0.0, 0.0, 0.25, 0.0, frame_id="odom", child_frame_id="base_footprint")
        sync.add_ekf(t, 0.01 * k, 0.0, 0.0, 0.25, 0.0, frame_id="odom", child_frame_id="base_footprint")
    session.flush_ready()
    manifest = session.finalize()
    assert session.is_closed is True
    assert manifest["csv_row_count_verified"] is True
    assert manifest["num_samples"] == 5

    # Idempotent second finalize + ignore post-close flush.
    assert session.flush_ready() == 0
    assert session.finalize()["num_samples"] == 5

    with (tmp_path / "run1" / "streams.csv").open("r", encoding="utf-8") as fh:
        data_rows = list(csv.DictReader(fh))
    assert len(data_rows) == manifest["num_samples"] == 5

    # Tampering CSV causes verify_csv_row_count to fail loudly.
    with pytest.raises(ValueError, match="Manifest sample count mismatch"):
        recorder.verify_csv_row_count(tmp_path / "run1" / "streams.csv", 99)


def test_leakage_guard_rejects_ideal_odom():
    with pytest.raises(ValueError, match="publish_ideal_odom"):
        recorder.validate_no_ideal_odom_leak("/wheel_odom", True)
    with pytest.raises(ValueError, match="/odom"):
        recorder.validate_no_ideal_odom_leak("/odom", False)
    recorder.validate_no_ideal_odom_leak("/wheel_odom", False)
    recorder.validate_no_ideal_odom_leak("/wheel_odom_noisy", False)


def test_all_drive_profiles_cover_at_least_10_meters():
    """Regression for PR review #3: default straight & all profiles must cover >= 10 m."""
    for name in ("straight", "in_place_turns", "s_curve", "stop_and_go",
                 "umbmark_cw", "umbmark_ccw", "mixed_loop"):
        segs = drive.build_segments(name, seed=11)
        assert segs and all(d > 0 for d, _, _ in segs)
        assert drive.planned_distance_m(segs) >= 10.5, f"{name} too short: {drive.planned_distance_m(segs)}"


def test_ekf_configs_never_subscribe_to_ideal_odom():
    odom_cfg = yaml.safe_load((PKG / "config" / "ekf_wheel_odom.yaml").read_text())
    imu_cfg = yaml.safe_load((PKG / "config" / "ekf_wheel_imu.yaml").read_text())
    assert odom_cfg["ekf_filter_node"]["ros__parameters"]["odom0"] == "/wheel_odom"
    assert "imu0" not in odom_cfg["ekf_filter_node"]["ros__parameters"]
    assert imu_cfg["ekf_filter_node"]["ros__parameters"]["odom0"] == "/wheel_odom"
    assert imu_cfg["ekf_filter_node"]["ros__parameters"]["imu0"] == "/imu/data_raw"
    assert odom_cfg["ekf_filter_node"]["ros__parameters"]["use_sim_time"] is True
    assert imu_cfg["ekf_filter_node"]["ros__parameters"]["use_sim_time"] is True


def test_xacro_toggles_and_lidar_dimensions_preserved():
    xacro_text = (SIM / "urdf" / "marco_sim.urdf.xacro").read_text()
    ET.fromstring(xacro_text)
    assert 'name="publish_ideal_odom" default="true"' in xacro_text
    assert 'name="enable_sim_imu" default="false"' in xacro_text
    assert 'name="lidar_z" value="0.4845"' in xacro_text
    assert "<samples>430</samples>" in xacro_text
    assert "<min>0.03</min><max>12.0</max><resolution>0.01</resolution>" in xacro_text


def test_launch_files_compile():
    for path in (
        SIM / "launch" / "simulation.launch.py",
        PKG / "launch" / "simulation_kalman_lstm_data.launch.py",
        PKG / "launch" / "phase3_acceptance.launch.py",
        PKG / "scripts" / "wheel_error_injector.py",
        PKG / "scripts" / "kalman_lstm_drive.py",
        PKG / "scripts" / "kalman_lstm_recorder.py",
    ):
        py_compile.compile(str(path), doraise=True)


def test_fake_stm32_extended_slip_and_imu_errors():
    base_src = str(PKG.parent / "marco_base")
    if base_src not in sys.path:
        sys.path.insert(0, base_src)
    from marco_base import protocol as p
    from marco_base.fake_stm32 import FakeStm32

    fake = FakeStm32(
        wheel_radius=0.125, wheel_separation=0.460, ticks_per_rev=360,
        max_wheel_speed=0.838, longitudinal_slip_left=0.10, longitudinal_slip_right=0.10,
        imu_yaw_bias_deg=2.5, imu_yaw_drift_deg_per_s=0.5, imu_yaw_noise_deg=0.1, seed=99,
    )
    cmd = p.encode_wheel_rpm(20.0, 20.0, True)
    frames = bytearray()
    for i in range(1, 201):
        if i % 4 == 1:
            fake.write(cmd)
        frames += fake.update(i * 0.01)
    odom_frames = [
        p.decode_odometry(payload)
        for msg_id, payload in p.FrameParser().feed(bytes(frames))
        if msg_id is p.MsgId.STATE_ODOMETRY
    ]
    assert odom_frames
    assert abs(odom_frames[-1].imu_yaw_deg - 3.5) < 0.8
    wheel_dist = fake.left_ticks * (2 * math.pi * 0.125 / 360)
    assert fake.true_x < wheel_dist * 0.95
