#!/usr/bin/env python3
import os

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import (DeclareLaunchArgument, ExecuteProcess, OpaqueFunction,
                            SetEnvironmentVariable, TimerAction)
from launch.conditions import IfCondition
from launch.substitutions import Command, LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def gazebo_environment(context, software_argument):
    env = os.environ.copy()
    software = LaunchConfiguration(software_argument).perform(context).lower() == 'true'
    if software:
        env['LIBGL_ALWAYS_SOFTWARE'] = '1'
        env.pop('MESA_D3D12_DEFAULT_ADAPTER_NAME', None)
    else:
        env.pop('LIBGL_ALWAYS_SOFTWARE', None)
        adapter = LaunchConfiguration('gazebo_gpu_adapter').perform(context)
        if adapter:
            env['MESA_D3D12_DEFAULT_ADAPTER_NAME'] = adapter
        else:
            env.pop('MESA_D3D12_DEFAULT_ADAPTER_NAME', None)
    return env


def gazebo_server(context, world):
    env = gazebo_environment(context, 'software_gazebo_server')
    models = os.path.join(os.path.dirname(os.path.dirname(world)), 'models')
    env['IGN_GAZEBO_RESOURCE_PATH'] = (
        models + ':' + env.get('IGN_GAZEBO_RESOURCE_PATH', ''))
    return [ExecuteProcess(
        cmd=['ign', 'gazebo', '-s', '-r', world], output='screen',
        additional_env=env
    )]


def gazebo_gui(context):
    if LaunchConfiguration('gazebo_gui').perform(context).lower() != 'true':
        return []
    return [TimerAction(period=3.0, actions=[ExecuteProcess(
        cmd=['ign', 'gazebo', '-g'], output='screen',
        additional_env=gazebo_environment(context, 'software_gazebo_gui')
    )])]


def _as_bool(context, name):
    return LaunchConfiguration(name).perform(context).lower() in ('true', '1', 'yes', 'on')


def _build_simulation_nodes(context, xacro_file, rviz_config):
    use_sim_time = LaunchConfiguration('use_sim_time')
    publish_ideal_odom = _as_bool(context, 'publish_ideal_odom')
    enable_sim_imu = _as_bool(context, 'enable_sim_imu')
    bridge_wheel_odom = _as_bool(context, 'bridge_wheel_odom')
    bridge_ground_truth_raw = _as_bool(context, 'bridge_ground_truth_raw')

    robot_description = ParameterValue(
        Command([
            'xacro ', xacro_file,
            ' publish_ideal_odom:=', 'true' if publish_ideal_odom else 'false',
            ' enable_sim_imu:=', 'true' if enable_sim_imu else 'false',
            ' wheel_mu:=', LaunchConfiguration('wheel_mu'),
            ' caster_mu:=', LaunchConfiguration('caster_mu'),
        ]),
        value_type=str,
    )
    rsp = Node(package='robot_state_publisher', executable='robot_state_publisher',
               parameters=[{'robot_description': robot_description, 'use_sim_time': use_sim_time}],
               output='screen')
    bridge_args = [
        '/clock@rosgraph_msgs/msg/Clock[gz.msgs.Clock',
        '/cmd_vel@geometry_msgs/msg/Twist]gz.msgs.Twist',
        '/scan@sensor_msgs/msg/LaserScan[gz.msgs.LaserScan',
        '/camera/image_raw@sensor_msgs/msg/Image[gz.msgs.Image',
        '/camera/camera_info@sensor_msgs/msg/CameraInfo[gz.msgs.CameraInfo',
        '/camera_rear/image_raw@sensor_msgs/msg/Image[gz.msgs.Image',
        '/camera_rear/camera_info@sensor_msgs/msg/CameraInfo[gz.msgs.CameraInfo',
        '/model/marco/pose@tf2_msgs/msg/TFMessage[gz.msgs.Pose_V',
        '/world/marco_test/dynamic_pose/info@tf2_msgs/msg/TFMessage[gz.msgs.Pose_V',
        '/world/marco_test/stats@ros_gz_interfaces/msg/WorldStatistics[gz.msgs.WorldStatistics',
        '/world/marco_test/model/marco/joint_state@sensor_msgs/msg/JointState[gz.msgs.Model',
    ]
    if bridge_wheel_odom:
        bridge_args.append('/wheel_odom@nav_msgs/msg/Odometry[gz.msgs.Odometry')
    if publish_ideal_odom:
        # Ideal pose-based odometry/TF only when explicitly enabled. In Kalman+LSTM
        # dataset mode (publish_ideal_odom:=false) neither is bridged, preventing
        # physical Gazebo pose leakage into EKF, AMCL, or model inputs.
        bridge_args.extend([
            '/odom@nav_msgs/msg/Odometry[gz.msgs.Odometry',
            '/tf@tf2_msgs/msg/TFMessage[gz.msgs.Pose_V',
        ])
    if bridge_ground_truth_raw:
        bridge_args.append('/ground_truth/raw@tf2_msgs/msg/TFMessage[gz.msgs.Pose_V')
    if enable_sim_imu:
        bridge_args.append('/imu/data_raw@sensor_msgs/msg/Imu[gz.msgs.IMU')

    bridge = Node(package='ros_gz_bridge', executable='parameter_bridge', output='screen',
                  arguments=bridge_args,
                  remappings=[('/world/marco_test/model/marco/joint_state', '/joint_states')])
    return [rsp, bridge]


def generate_launch_description():
    share = get_package_share_directory('marco_simulation')
    world = os.path.join(share, 'worlds', 'marco_test.sdf')
    xacro_file = os.path.join(share, 'urdf', 'marco_sim.urdf.xacro')
    rviz_config = os.path.join(share, 'config', 'marco_simulation.rviz')
    use_sim_time = LaunchConfiguration('use_sim_time')
    # Fortress discovery records can outlive a server briefly.  A per-launch
    # partition prevents a later spawn request from reaching an old world.
    ign_partition = 'marco_sim_%d' % os.getpid()

    spawn = Node(package='ros_gz_sim', executable='create', output='screen',
                 arguments=['-name', 'marco', '-topic', 'robot_description',
                            '-x', '0', '-y', '0', '-z', '0'])
    rviz = Node(package='rviz2', executable='rviz2', arguments=['-d', rviz_config],
                parameters=[{'use_sim_time': use_sim_time}],
                condition=IfCondition(LaunchConfiguration('simulation_rviz')), output='screen')
    drive = Node(package='marco_simulation', executable='visual_test_drive.py',
                 parameters=[{'use_sim_time': use_sim_time}],
                 condition=IfCondition(LaunchConfiguration('simulation_visual_test')),
                 output='screen')

    return LaunchDescription([
        SetEnvironmentVariable('IGN_PARTITION', ign_partition),
        SetEnvironmentVariable(
            'IGN_GAZEBO_RESOURCE_PATH',
            os.path.join(share, 'models') + ':' +
            os.environ.get('IGN_GAZEBO_RESOURCE_PATH', '')),
        DeclareLaunchArgument(
            'software_gazebo_server', default_value='false',
            description='Use llvmpipe software rendering for the Gazebo server only.'),
        DeclareLaunchArgument(
            'software_gazebo_gui', default_value='false',
            description='Use llvmpipe software rendering for the Gazebo GUI only.'),
        DeclareLaunchArgument(
            'gazebo_gpu_adapter', default_value='NVIDIA',
            description='MESA D3D12 adapter name for GPU-mode Gazebo processes; empty disables it.'),
        DeclareLaunchArgument(
            'gazebo_gui', default_value='true',
            description='Start the Gazebo graphical client.'),
        DeclareLaunchArgument(
            'rviz', default_value='true',
            description='Start RViz with its normal inherited renderer environment.'),
        DeclareLaunchArgument(
            'visual_test', default_value='false',
            description='Run the automatic visual driving route.'),
        DeclareLaunchArgument(
            'simulation_rviz', default_value=LaunchConfiguration('rviz'),
            description='Internal alias; defaults to rviz for backward compatibility.'),
        DeclareLaunchArgument(
            'simulation_visual_test', default_value=LaunchConfiguration('visual_test'),
            description='Internal alias; defaults to visual_test.'),
        DeclareLaunchArgument(
            'use_sim_time', default_value='true',
            description='Use the Gazebo simulation clock in ROS nodes.'),
        DeclareLaunchArgument(
            'publish_ideal_odom', default_value='true',
            description='Publish and bridge Gazebo OdometryPublisher /odom and /tf. Set false to prevent GT leakage.'),
        DeclareLaunchArgument(
            'bridge_wheel_odom', default_value='true',
            description='Bridge DiffDrive /wheel_odom from Gazebo to ROS 2.'),
        DeclareLaunchArgument(
            'bridge_ground_truth_raw', default_value='false',
            description='Bridge measurement-only /ground_truth/raw PosePublisher topic.'),
        DeclareLaunchArgument(
            'enable_sim_imu', default_value='false',
            description='Enable simulated IMU sensor on imu_link and bridge /imu/data_raw.'),
        DeclareLaunchArgument(
            'wheel_mu', default_value='1.2',
            description='Drive wheel friction coefficient mu1/mu2 in Gazebo.'),
        DeclareLaunchArgument(
            'caster_mu', default_value='0.02',
            description='Caster wheel friction coefficient mu1/mu2 in Gazebo.'),
        OpaqueFunction(function=gazebo_server, args=[world]),
        OpaqueFunction(function=_build_simulation_nodes, args=[xacro_file, rviz_config]),
        TimerAction(period=2.0, actions=[spawn]),
        TimerAction(period=4.0, actions=[rviz]),
        TimerAction(period=5.0, actions=[drive]),
        OpaqueFunction(function=gazebo_gui),
    ])
