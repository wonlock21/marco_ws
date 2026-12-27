#!/usr/bin/env bash
# Turnkey Gazebo Fortress + ROS 2 Humble data collection & verification suite
# for LiftAnt Kalman + LSTM localization (runs disjoint train/val/test drives
# with explicit imu:=false and imu:=true).
#
# Prerequisites (Ubuntu 22.04 + ROS 2 Humble + Gazebo Fortress):
#   source /opt/ros/humble/setup.bash
#   source ~/marco_ws/install/setup.bash
#
# Usage:
#   ros2 run marco_localization run_gazebo_kalman_lstm_suite.sh /path/to/output_root [lidar_mode]

set -euo pipefail

OUTPUT_ROOT="${1:-${HOME}/kalman_lstm_gazebo_data}"
LIDAR_MODE="${2:-amcl}"
TIMEOUT_S="${TIMEOUT_S:-240}"

run_drive() {
    local split="$1"
    local drive_id="$2"
    local profile="$3"
    local seed="$4"
    local imu="$5"
    local wheel_mu="$6"
    local inject="$7"
    local scale_l="$8"
    local scale_r="$9"
    local sep_act="${10}"
    local turn_slip="${11}"
    local long_slip="${12}"

    local out_dir="${OUTPUT_ROOT}/${split}/${drive_id}"
    echo "=== [${split}] ${drive_id} (profile=${profile}, seed=${seed}, imu:=${imu}, lidar=${LIDAR_MODE}) ==="
    timeout --signal=INT "${TIMEOUT_S}" ros2 launch marco_localization simulation_kalman_lstm_data.launch.py \
        imu:="${imu}" \
        lidar_mode:="${LIDAR_MODE}" \
        profile:="${profile}" \
        seed:="${seed}" \
        wheel_mu:="${wheel_mu}" \
        inject_errors:="${inject}" \
        scale_error_left:="${scale_l}" \
        scale_error_right:="${scale_r}" \
        wheel_separation_actual:="${sep_act}" \
        turn_slip_factor:="${turn_slip}" \
        longitudinal_slip_left:="${long_slip}" \
        longitudinal_slip_right:="${long_slip}" \
        output_dir:="${out_dir}" \
        drive_id:="${drive_id}" \
        gazebo_gui:=false || true

    python3 - "${out_dir}" <<'PY'
import csv, json, sys
from pathlib import Path
d = Path(sys.argv[1])
m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
assert m["source"] == "gazebo_fortress", m["source"]
assert m["leak_free_odom"] is True
assert m["csv_row_count_verified"] is True
with (d / "streams.csv").open("r", encoding="utf-8") as fh:
    rows = sum(1 for _ in csv.reader(fh)) - 1
assert rows == m["num_samples"] and rows > 0, (rows, m["num_samples"])
print(f"  VERIFIED {d.name}: {rows} synced rows, imu={m['imu_enabled']}, frames={m.get('frames')}")
PY
}

# Disjoint seeds across train / val / test, both imu:=false and imu:=true.
for imu in false true; do
    tag="imu_${imu}"
    # Train drives
    run_drive train "gz_train_00_straight_nom_${tag}"   straight       1001 "${imu}" 1.2  false 0.00  0.00 0.460 0.00 0.00
    run_drive train "gz_train_01_umbcw_scale_${tag}"    umbmark_cw     1002 "${imu}" 1.2  true  0.04 -0.03 0.460 0.00 0.00
    run_drive train "gz_train_02_scurve_sep_${tag}"     s_curve        1003 "${imu}" 1.0  true  0.00  0.00 0.510 0.00 0.00
    run_drive train "gz_train_03_turns_slip_${tag}"     in_place_turns 1004 "${imu}" 0.75 true  0.00  0.00 0.460 0.14 0.07
    run_drive train "gz_train_04_mixed_comb_${tag}"     mixed_loop     1005 "${imu}" 0.80 true  0.03  0.04 0.495 0.12 0.06
    run_drive train "gz_train_05_stopgo_slip_${tag}"    stop_and_go    1006 "${imu}" 0.85 true -0.03  0.02 0.440 0.10 0.08
    # Val drives
    run_drive val   "gz_val_00_umbccw_scale_${tag}"     umbmark_ccw    5001 "${imu}" 1.1  true -0.04  0.03 0.460 0.05 0.04
    run_drive val   "gz_val_01_mixed_slip_${tag}"       mixed_loop     5002 "${imu}" 0.80 true  0.02 -0.02 0.490 0.15 0.08
    # Test drives (never seen during training)
    run_drive test  "gz_test_00_straight_scale_${tag}"  straight       9001 "${imu}" 1.1  true  0.04 -0.04 0.460 0.05 0.05
    run_drive test  "gz_test_01_scurve_slip_${tag}"     s_curve        9002 "${imu}" 0.75 true  0.02  0.03 0.505 0.14 0.08
    run_drive test  "gz_test_02_umbcw_comb_${tag}"      umbmark_cw     9003 "${imu}" 0.80 true -0.03  0.04 0.495 0.12 0.07
done

echo "All Gazebo Fortress drives recorded and verified in: ${OUTPUT_ROOT}"
