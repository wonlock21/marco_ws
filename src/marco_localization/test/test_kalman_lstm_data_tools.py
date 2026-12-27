"""Pure-Python tests for Kalman + LSTM Gazebo data collection tools."""

import importlib.util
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


def test_wheel_error_injector_scale_slip_and_delay():
    cfg = injector.WheelErrorConfig(
        seed=42, scale_error_left=0.04, scale_error_right=0.04,
        longitudinal_slip_left=0.1, longitudinal_slip_right=0.1,
        turn_slip_factor=0.15, delay_samples=2,
    )
    core = injector.WheelErrorInjectorCore(cfg)
    assert core.process(0.0, 0.0, 0.0) is not None
    assert core.process(0.02, 0.2, 0.1) is None
    assert core.process(0.04, 0.2, 0.1) is None
    delayed = core.process(0.06, 0.2, 0.1)
    assert delayed is not None
    # Inflated wheel velocity exceeds ground velocity because of slip + scale error.
    assert delayed[4] > 0.2


def test_leakage_guard_rejects_ideal_odom():
    with pytest.raises(ValueError, match="publish_ideal_odom"):
        recorder.validate_no_ideal_odom_leak("/wheel_odom", True)
    with pytest.raises(ValueError, match="/odom"):
        recorder.validate_no_ideal_odom_leak("/odom", False)
    recorder.validate_no_ideal_odom_leak("/wheel_odom", False)
    recorder.validate_no_ideal_odom_leak("/wheel_odom_noisy", False)


def test_drive_profiles_and_manifest_schema():
    for name in ("straight", "in_place_turns", "s_curve", "stop_and_go",
                 "umbmark_cw", "umbmark_ccw", "mixed_loop"):
        segs = drive.build_segments(name, seed=11)
        assert segs and all(d > 0 for d, _, _ in segs)
    manifest = recorder.build_manifest(
        source="gazebo_fortress", drive_id="d1", seed=11, profile="s_curve",
        imu_enabled=False, lidar_pose_source="gazebo_amcl", wheel_topic="/wheel_odom",
        ekf_config="ekf_wheel_odom.yaml", wheel_mu=1.0, wheel_error_params={},
        sample_rate_hz=50.0, num_samples=100,
    )
    assert manifest["schema"] == "liftant-localization-recording-v1"
    assert manifest["ground_truth_role"] == "label_and_eval_only"
    assert manifest["imu_enabled"] is False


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
    # Ensure LiDAR geometry/range/samples were never modified.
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
    import sys as _sys
    base_src = str(PKG.parent / "marco_base")
    if base_src not in _sys.path:
        _sys.path.insert(0, base_src)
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
    # Ground traveled ~10% less than ideal wheel rotation.
    wheel_dist = fake.left_ticks * (2 * math.pi * 0.125 / 360)
    assert fake.true_x < wheel_dist * 0.95
