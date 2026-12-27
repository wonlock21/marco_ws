#!/usr/bin/env python3
"""Leak-free Gazebo Fortress data collection for Kalman + LSTM localization."""

import json
import os

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import (
    DeclareLaunchArgument,
    IncludeLaunchDescription,
    OpaqueFunction,
    RegisterEventHandler,
    Shutdown,
    TimerAction,
)
from launch.conditions import IfCondition
from launch.event_handlers import OnProcessExit
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def _as_bool(context, name):
    return LaunchConfiguration(name).perform(context).lower() in ("true", "1", "yes", "on")


def _setup(context):
    sim_share = get_package_share_directory("marco_simulation")
    loc_share = get_package_share_directory("marco_localization")
    imu_enabled = _as_bool(context, "imu")
    inject_errors = _as_bool(context, "inject_errors")
    lidar_mode = LaunchConfiguration("lidar_mode").perform(context).lower()
    if lidar_mode not in ("amcl", "slam"):
        raise ValueError("lidar_mode must be 'amcl' or 'slam'")

    ekf_name = "ekf_wheel_imu.yaml" if imu_enabled else "ekf_wheel_odom.yaml"
    ekf_config = os.path.join(loc_share, "config", ekf_name)
    wheel_topic = "/wheel_odom_noisy" if inject_errors else "/wheel_odom"

    map_yaml = LaunchConfiguration("map").perform(context)
    if not map_yaml:
        map_yaml = os.path.join(loc_share, "simulation_test_maps", "marco_test", "marco_test.yaml")

    wheel_error_params = {
        "seed": int(LaunchConfiguration("seed").perform(context)),
        "scale_error_left": float(LaunchConfiguration("scale_error_left").perform(context)),
        "scale_error_right": float(LaunchConfiguration("scale_error_right").perform(context)),
        "wheel_separation_actual": float(LaunchConfiguration("wheel_separation_actual").perform(context)),
        "turn_slip_factor": float(LaunchConfiguration("turn_slip_factor").perform(context)),
        "longitudinal_slip_left": float(LaunchConfiguration("longitudinal_slip_left").perform(context)),
        "longitudinal_slip_right": float(LaunchConfiguration("longitudinal_slip_right").perform(context)),
        "linear_noise_std": float(LaunchConfiguration("linear_noise_std").perform(context)),
        "angular_noise_std": float(LaunchConfiguration("angular_noise_std").perform(context)),
    }

    sim = IncludeLaunchDescription(
        PythonLaunchDescriptionSource(os.path.join(sim_share, "launch", "simulation.launch.py")),
        launch_arguments={
            "use_sim_time": "true",
            "publish_ideal_odom": "false",
            "bridge_wheel_odom": "true",
            "bridge_ground_truth_raw": "true",
            "enable_sim_imu": "true" if imu_enabled else "false",
            "wheel_mu": LaunchConfiguration("wheel_mu"),
            "caster_mu": LaunchConfiguration("caster_mu"),
            "gazebo_gui": LaunchConfiguration("gazebo_gui"),
            "rviz": "false",
            "visual_test": "false",
            "software_gazebo_server": LaunchConfiguration("software_gazebo_server"),
            "software_gazebo_gui": LaunchConfiguration("software_gazebo_gui"),
        }.items(),
    )

    actions = [sim]
    use_sim = {"use_sim_time": True}

    if inject_errors:
        actions.append(Node(
            package="marco_localization",
            executable="wheel_error_injector.py",
            output="screen",
            parameters=[use_sim, {"input_topic": "/wheel_odom", "output_topic": "/wheel_odom_noisy",
                                  **wheel_error_params}],
        ))

    ekf = Node(
        package="robot_localization",
        executable="ekf_node",
        name="ekf_filter_node",
        output="screen",
        parameters=[ekf_config, use_sim],
        remappings=[("/wheel_odom", wheel_topic)] if inject_errors else [],
    )
    actions.append(ekf)

    truth = Node(
        package="marco_localization",
        executable="ground_truth_pose.py",
        output="screen",
        parameters=[use_sim, {"map_world_x": 0.0, "map_world_y": 0.0, "map_world_yaw": 0.0}],
    )
    actions.append(truth)

    if lidar_mode == "amcl":
        amcl_cfg = os.path.join(loc_share, "config", "amcl_sim.yaml")
        actions.extend([
            Node(package="nav2_map_server", executable="map_server", name="map_server",
                 output="screen", parameters=[amcl_cfg, use_sim, {"yaml_filename": map_yaml}]),
            Node(package="nav2_amcl", executable="amcl", name="amcl",
                 output="screen", parameters=[amcl_cfg, use_sim]),
            Node(package="nav2_lifecycle_manager", executable="lifecycle_manager",
                 name="lifecycle_manager_localization", output="screen", parameters=[amcl_cfg, use_sim]),
            TimerAction(period=8.0, actions=[
                Node(package="marco_localization", executable="amcl_initial_pose.py", output="screen",
                     parameters=[use_sim, {"initial_x": 0.0, "initial_y": 0.0, "initial_yaw": 0.0}])
            ]),
        ])
    else:
        slam_cfg = os.path.join(loc_share, "config", "slam_toolbox_sim.yaml")
        actions.append(Node(
            package="slam_toolbox", executable="async_slam_toolbox_node", name="slam_toolbox",
            output="screen", parameters=[slam_cfg, use_sim],
        ))

    recorder = Node(
        package="marco_localization",
        executable="kalman_lstm_recorder.py",
        output="screen",
        parameters=[use_sim, {
            "output_dir": LaunchConfiguration("output_dir"),
            "drive_id": LaunchConfiguration("drive_id"),
            "seed": ParameterValue(LaunchConfiguration("seed"), value_type=int),
            "profile": LaunchConfiguration("profile"),
            "imu_enabled": imu_enabled,
            "publish_ideal_odom": False,
            "wheel_topic": wheel_topic,
            "ekf_config": ekf_name,
            "lidar_mode": lidar_mode,
            "wheel_mu": ParameterValue(LaunchConfiguration("wheel_mu"), value_type=float),
            "wheel_error_json": json.dumps(wheel_error_params if inject_errors else {}),
        }],
    )
    drive = Node(
        package="marco_localization",
        executable="kalman_lstm_drive.py",
        output="screen",
        condition=IfCondition(LaunchConfiguration("auto_drive")),
        parameters=[use_sim, {
            "profile": LaunchConfiguration("profile"),
            "seed": ParameterValue(LaunchConfiguration("seed"), value_type=int),
            "speed_scale": ParameterValue(LaunchConfiguration("speed_scale"), value_type=float),
        }],
    )
    on_recorder_exit = RegisterEventHandler(
        OnProcessExit(
            target_action=recorder,
            on_exit=[Shutdown(reason="Kalman+LSTM recording completed and verified")],
        )
    )
    actions.extend([
        TimerAction(period=6.0, actions=[recorder]),
        TimerAction(period=12.0, actions=[drive]),
        on_recorder_exit,
    ])
    return actions


def generate_launch_description():
    return LaunchDescription([
        DeclareLaunchArgument("imu", default_value="false", description="Explicitly enable/disable sim IMU + ekf_wheel_imu.yaml."),
        DeclareLaunchArgument("lidar_mode", default_value="amcl", description="amcl or slam"),
        DeclareLaunchArgument("map", default_value=""),
        DeclareLaunchArgument("output_dir", default_value="/tmp/kalman_lstm_run"),
        DeclareLaunchArgument("drive_id", default_value="gazebo_run_0"),
        DeclareLaunchArgument("profile", default_value="mixed_loop"),
        DeclareLaunchArgument("seed", default_value="42"),
        DeclareLaunchArgument("speed_scale", default_value="1.0"),
        DeclareLaunchArgument("auto_drive", default_value="true"),
        DeclareLaunchArgument("wheel_mu", default_value="1.2"),
        DeclareLaunchArgument("caster_mu", default_value="0.02"),
        DeclareLaunchArgument("inject_errors", default_value="false"),
        DeclareLaunchArgument("scale_error_left", default_value="0.0"),
        DeclareLaunchArgument("scale_error_right", default_value="0.0"),
        DeclareLaunchArgument("wheel_separation_actual", default_value="0.460"),
        DeclareLaunchArgument("turn_slip_factor", default_value="0.0"),
        DeclareLaunchArgument("longitudinal_slip_left", default_value="0.0"),
        DeclareLaunchArgument("longitudinal_slip_right", default_value="0.0"),
        DeclareLaunchArgument("linear_noise_std", default_value="0.0"),
        DeclareLaunchArgument("angular_noise_std", default_value="0.0"),
        DeclareLaunchArgument("gazebo_gui", default_value="false"),
        DeclareLaunchArgument("software_gazebo_server", default_value="true"),
        DeclareLaunchArgument("software_gazebo_gui", default_value="true"),
        OpaqueFunction(function=_setup),
    ])
