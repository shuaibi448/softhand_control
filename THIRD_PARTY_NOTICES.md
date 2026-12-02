# 资料与第三方来源

核对日期：2026-10-23。完整文件、下载地址、大小与SHA256记录在 `SOURCES.json`。

## 用户已有项目

| 本项目副本 | 来源 | 用途 |
|---|---|---|
| `vendor/project10/control_core.py` | `Projects/Project10_软体手控制/5.13.py` | 保留HLS协议、相对锚点语义、原限幅、连接与关力矩逻辑 |
| `vendor/project10/scservo_sdk/*.py` | Project10同名SDK目录 | 复用已有且修复过的总线协议代码 |
| `vendor/project10/config/servo_grip_config.json` | Project10当前配置（含用户未提交数据） | 读取既有动作、速度与历史资料；不自动将历史基准用作当前锚点 |
| `vendor/project10/TECHNICAL.md` | Project10技术文档 | 硬件语义与实测记录参考 |
| `vendor/vision_common_reference.py` | yolov8_共享视觉函数 | 保留参考；当前运行不依赖YOLO、torch或此参考文件 |

上述副本保留文件头；除 `control_core.py` 的下述本地补丁外，12份其他副本保持原文。原项目没有提供可用于整个新项目的统一独立LICENSE，本项目未自行改写其授权。`vision_common_reference.py`原头含AGPL-3.0声明；SDK保留其原文件头。

2026-10-23本地补丁：`control_core.py` 的 `move_to_absolute_positions()` 在反馈缺失时拒绝发送，并在最终位置发包前调用取消检查。仅修改Project16副本，未修改原Project10或SDK协议。`SOURCES.json` 的 `source_sha256` 保留原始来源哈希，`sha256` 记录修订副本，`local_modifications` 记录改动。

## 官方公开资料

- [MediaPipe Gesture Recognizer Python指南](https://developers.google.com/edge/mediapipe/solutions/vision/gesture_recognizer/python)：Tasks API、VIDEO模式与模型输入输出。
- [官方任务概览](https://developers.google.com/edge/mediapipe/solutions/vision/gesture_recognizer/index)：7类手势与21点手部结果；用于设计识别流程。
- [Google官方GitHub示例](https://github.com/google-ai-edge/mediapipe-samples/blob/main/examples/gesture_recognizer/raspberry_pi/recognize.py)：参考颜色转换、相机资源释放和手势显示。该示例头声明Apache-2.0。本项目自行实现线程、桌面界面和映射控制，没有整段复制该示例。
- [Feetech官方Arduino仓库说明](https://github.com/ftservo/FTServo_Arduino/blob/main/README.md)：用于交叉核对HLS属于协议族中的单独应用层；实际Python通信复用用户现有SDK，不把其他协议型号的寄存器套入HLS。

## 下载的资产

- 模型：`models/gesture_recognizer.task`，来源Google `mediapipe-models`，固定float16版本1，8,373,440字节。SHA256 `97952348cf6a6a4915c2ea1496b4b37ebabc50cbbf80571435643c455f2b0482`。
- 测试图：`tests/fixtures/thumb_up.jpg`，来源Google `mediapipe-assets`，仅用作本地集成测试素材；完整URL及文件哈希在清单中。
- 26个wheel：由pip解析并下载到 `downloads/`；清华镜像返回403后使用中科大镜像。直接、测试与传递依赖统一固定在 `requirements.txt`（原 requirements-dev.txt / requirements-lock.txt 已合并入内）。`downloads/` 目录已于2026-10-26删除，哈希记录保留在 `SOURCES.json`；重建依赖请联网安装（清华源，失败换中科大源）。

手势识别入口保持原有MediaPipe依赖。2026-10-28抓取工作台增加可选YOLO进程适配，见下节；没有复制torch环境或整个旧项目的无关历史。

## 2026-10-28：抓取工作台复用YOLO视觉

- `object_grasp/assets/yolov8n.pt`：从用户原 `yolov8_/ultralytics_yolov8/yolov8n.pt` 复制，权重未修改。
- `object_grasp/legacy_geometry.py`：从原 `soft_arm_vision/vision_common.py` 原样复制，保留AGPL-3.0文件头，用于已知尺寸ArUco的相机几何。
- `object_grasp/assets/ULTRALYTICS_LICENSE.txt`：原Ultralytics源码目录LICENSE的副本。权重与引用代码的许可依原来源，未另行宣称新的授权。
- 三份副本来源及SHA256见 `object_grasp/assets/SOURCES.json`。原 `vendor/vision_common_reference.py` 仍仅为历史参考，不是本次运行模块。
- 推理在既有 `yolov8_cap` 环境的独立子进程中执行。该环境为editable安装，仍只读引用原目录的Ultralytics库；本项目没有修改其源码。主MediaPipe环境未安装YOLO/torch或改依赖。

## 2026-11-03：抓取链路接入 Depth Anything V2 单目深度

- `vendor/Depth-Anything-V2/depth_anything_v2/`：从官方仓库 DepthAnything/Depth-Anything-V2（main分支）原样复制 `depth_anything_v2/` 包（`dinov2.py`、`dinov2_layers/`、`dpt.py`、`util/`，共12个Python文件），未修改源码。原仓库 LICENSE（Apache-2.0）副本在同目录。包内 DINOv2 实现源自 Meta DINOv2（Apache-2.0）；xformers 缺失时自动回退标准 attention，本项目环境未安装 xformers。
- 权重：`downloads/depth_anything_v2_vits.pth`（99,218,434字节，SHA256 `715fade13be8f229f8a70cc02066f656f2423a59effd0579197bbf57860e1378`），来源 `huggingface.co/depth-anything/Depth-Anything-V2-Small`（relative depth ViT-S）。`downloads/` 按 `.gitignore` 不入库，来源与哈希以本节为准；重建可走 hf-mirror.com。
- 模型输出为相对深度（值大=近），不含米制尺度；米制化依赖实测标定点拟合 `depth_mm = a/relative + b`（`tools/depth_probe.py`）。
- 推理在既有 `yolov8_cap` 环境（torch 2.13.0+cpu）独立子进程中执行，与YOLO桥接同模式；本项目未新增任何依赖安装。
- 旧试验相机标定已按用户要求排除，不作为可信运行资产。当前没有新的实测内参，默认不输出ArUco距离或相机XYZ，不按假定FOV/物体尺寸补值。
