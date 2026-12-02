# 视觉到绳驱舵机：选摘参考包

采集日期：2026-10-24。通过本机Clash代理127.0.0.1:7890读取公共GitHub源文件。

这是5个项目的关键文本选摘，共35个原始文件、281,621字节。不是完整可运行项目，也不是Project16运行依赖；没有执行任何下载的控制或标定脚本。

完整比较、源码链接与适配建议见[调研文档](../../docs/视觉关节到绳驱舵机_开源调研_2026-10-24.md)。固定提交、下载URL、原始字节数和SHA256见[SOURCE_MANIFEST.json](SOURCE_MANIFEST.json)。子目录保留原始文件路径、文件头和许可内容。

| 子目录 | 读什么 | 许可 |
|---|---|---|
| Chestnut-Robotics__aero-hand-open | sdk/src/aero_open_sdk/joints_to_actuations.py及摄像头重定向 | 软件Apache-2.0；硬件与文档CC BY-NC-SA 4.0，具体见原LICENSE.md |
| ruka-hand-v2__RUKA-v2 | teleop_mediapipe.py、retargeting、calibrate_motors.py | MIT |
| dexsuite__dex-retargeting | 摄像头示例、optimizer.py、kinematics_adaptor.py | MIT |
| iotdesignshop__dexhand-ble | Python/dexhand-ble.py和Arduino固件 | CC BY-NC-SA 4.0 |
| jmduea__ruka_mg996r | tendon_calibrator.py及shared/types.py | MIT；当前视觉客户端逻辑未实现 |

优先阅读Aero的“关节角→驱动量”和RUKA-v2的标定流程。它们的传动系数、默认位置、协议及硬件初始化不适用于现有HLS软体手。RUKA-v2的入口会创建真实控制器，不能作为无硬件安全示例直接导入执行。

原始第三方文件未修改。任何后续移植应继续保留相应许可及归属信息，并单独登记适配改动；本包不为不同项目重新声明统一许可证。
