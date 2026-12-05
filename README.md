# 一种基于异构双端协同架构的主动视觉人脸识别与追踪系统模块

面向校园巡查、人员核验和课堂考勤的模块化主动视觉系统。项目采用 **香橙派 AI Pro 上位机与 C30D 下位机协同架构**，将人脸识别、主目标保持、双轴云台追踪、考勤记录及语音交互整合为独立视觉载荷。“小杨”是系统的交互名称。

上位机负责理解画面与处理业务，下位机负责有确定节奏的执行控制。摄像头随目标调整视向，使系统能够在识别人脸的同时保持对目标的持续观察。

| 项目 | 当前源码基线 |
| --- | --- |
| 上位机 | 2026 年 12 月 1 日开发板导出的已校验版本 |
| 下位机 | C30D 固件 1.24 |
| 串口协议 | 协议 2，兼容既有控制帧 |
| 人脸识别 | MediaPipe 478 点地标与 OpenCV SFace 128 维特征 |
| 云台执行 | 分方向补偿、微步脉冲与 1 至 3 倍有界授权配额 |

版本及本地验证信息见 [VERSION.json](VERSION.json)。

## 主要功能

| 功能 | 实现内容 |
| --- | --- |
| 人脸登记与身份确认 | 登记人员样本，进行图像质量检查、特征匹配和连续多帧身份确认 |
| 主目标保持 | 保持已选中的原目标，减少第二人进入画面时的目标抢占 |
| 主动视觉追踪 | 将最新人脸几何结果转换为控制误差，通过串口驱动双轴云台 |
| 微步分级调速 | 中心附近采用较低授权频率，较大偏移时增加有界微步配额 |
| 识别记录查看 | 查看人员资料、识别事件及关联照片 |
| 分组与考勤 | 管理班级或寝室、成员、考勤场次、签到状态及名单导出 |
| 语音与业务问答 | 唤醒词连续对话、音色与语速选择、本地数据库查询、DeepSeek 工具问答 |
| 可选安全检测 | 独立 YOLO 工作进程复用同一摄像头，按配置使用安全检测模型与资源限制 |
| 状态与恢复 | 摄像头、串口及服务状态显示，自动连接和重连，设备连接与运动授权分开管理 |

## 系统架构

```mermaid
flowchart TB
    Camera[单路 USB 摄像头] --> Latest[最新帧槽]
    subgraph Upper[香橙派 AI Pro 上位机]
        Latest --> Geometry[MediaPipe 人脸几何分析]
        Geometry --> Identity[SFace 特征与多帧身份确认]
        Geometry --> Tracking[主目标保持与最新控制发布]
        Identity --> Business[人员资料与 SQLite 考勤]
        Latest --> Safety[可选安全检测工作进程]
        Business <--> Dialogue[语音交互与受限查询工具]
    end
    Dialogue <--> Cloud[DeepSeek 云端 API]
    Tracking --> UART[UART 串口协议]
    subgraph Lower[C30D 下位机]
        UART --> Control[最新命令与超时保护]
        Control --> Microstep[微步状态机与分级配额]
        Microstep --> Servo[双轴连续旋转舵机]
    end
```

视觉分析、身份匹配、数据库写入和语音服务分别调度。跟踪优先获取新鲜的人脸几何数据，避免身份匹配或存图较慢时拖住控制发布。预览与安全检测复用既有采集链路，不重复打开摄像头。

## 核心算法与工程设计

### 人脸几何与身份特征分工

MediaPipe 地标用于几何分析、姿态与质量判断以及对齐；SFace 提取学习得到的 128 维身份特征。系统先进行质量检查，再比较归一化特征的余弦相似度。

```text
f_normalized = f / ||f||₂
g_normalized = g / ||g||₂
score = f_normalized · g_normalized
```

身份确认同时考虑候选相似度、第一与第二候选的差距，以及来自不同采集帧的连续确认次数。重复显示同一帧不会增加身份确认票数。当前配置保留 640 宽常规检测、受控 960 宽远距重试和 ROI 处理。

实现见 [人脸流水线](upper/pc_tool/denseface_upgrade/pipeline.py)、[身份匹配](upper/pc_tool/denseface_upgrade/matching.py)和[识别配置](upper/pc_tool/denseface.json)。

### 最新数据优先与主目标保持

摄像头、分析与控制链路优先消费最新数据，避免历史图像和历史误差持续排队。目标通过轨迹关联保持，后来进入的人脸不会仅因面积更大就替换原目标；界面人脸框仍显示用户名称。

目标丢失后先安全停止，并原地等待约 1 秒尝试重捕获。当前微步固件保留机械搜索和位置回中的限制，避免将无编码器的估算角当作真实位置反馈。

实现见 [摄像头服务](upper/pc_tool/app/services/camera.py)、[视觉服务](upper/pc_tool/app/services/vision.py)和[跟踪服务](upper/pc_tool/app/services/tracking.py)。

### 连续舵机微步与分级调速

连续旋转舵机在小 PWM 偏置下存在启动死区，正反方向门槛也可能不同。本项目保留已标定的分方向有效偏置，通过有界脉冲授权调节平均运动需求。

误差预测与调度倍率采用：

```text
e_pred = e + v_error × (age_ms + 80) / 1000

r = 1                         当 |e_pred| ≤ 2°
r = 1 + (|e_pred| − 2) / 3     当 2° < |e_pred| < 8°
r = 3                         当 |e_pred| ≥ 8°
```

其中，`e` 为视觉角误差，单位为度；`v_error` 为误差变化率，单位为度每秒；`age_ms` 为最新有效视觉命令年龄，单位为毫秒。`r` 表示相对参考调度的微步配额倍率，不能直接解释为已测得的机械转速倍率。

微步模式关闭积分，比例、微分和预测项参与需求计算。新配额覆盖旧配额；进入中心区域、方向反转或视觉过期时撤销不适用的授权。控制链路保留 250ms 视觉失效保护及后续 PWM 关闭逻辑。停止跟踪先撤销发布，再同步发送停止帧。

实现见 [微步调度](lower/C30D-duoji/BALANCE/micro_rate.c)、[云台控制](lower/C30D-duoji/BALANCE/gimbal.c)和[上位机串口链路](upper/pc_tool/links/gimbal_serial.py)。

### 真实数据驱动的考勤问答

考勤以分组、成员与场次为基础。开启场次时保留名单快照，同一人员同一场次重复识别只记一次签到。“未签到”“待确认”和“确认缺勤”分别处理，缺少识别记录不会自动判为缺勤。

对话按实际任务分工：

- 本地 Vosk 识别语音，说“你好小杨”唤醒后支持一段时间连续提问。
- Piper 在本地合成语音，支持音色选择、语速调节与有界缓存。
- 简单业务问题直接查询本地 SQLite 数据库。
- 复杂业务问题由 DeepSeek 选择受限查询工具，程序执行查询并校验事实，再组织回答；普通聊天使用 DeepSeek。
- 千问作为可关闭的后台意图辅助，不阻塞主回答，也不替代数据库计算人数。

典型操作是先询问“演示班这场还有谁没签到？”，继续追问“和上一场相比呢？”，再提出“把名单导出来”。条件有歧义时，程序要求补充班级或场次；文件实际写入成功后才报告导出完成。

实现见 [考勤服务](upper/pc_tool/app/services/attendance.py)、[业务查询](upper/pc_tool/app/services/business_queries.py)、[受限工具](upper/pc_tool/app/services/business_tools.py)和[查询依据展示](upper/pc_tool/app/services/business_evidence.py)。

## 代码目录

```text
youziplay2026/
├── upper/pc_tool/                  上位机项目
│   ├── app/                       图形界面与服务
│   ├── core/                      配置与协议
│   ├── denseface_upgrade/         人脸几何、身份匹配与活体检查组件
│   ├── links/                     云台和可选外设链路
│   ├── opi_host/                  数据与既有主机接口
│   ├── safety_yolov8/             可选安全检测工作进程
│   ├── scripts/                   启动、模型准备及验收工具
│   ├── tests/                     上位机回归测试
│   └── tests_safety/              安全模块测试
├── lower/C30D-duoji/               下位机项目
│   ├── BALANCE/                   云台控制与微步调度
│   ├── HARDWARE/                  串口与外设驱动
│   ├── CORE/                      芯片内核与启动文件
│   ├── FWLIB/                     芯片外设库
│   ├── FreeRTOS/                  任务调度组件
│   ├── SYSTEM/                    系统支持代码
│   └── USER/WHEELTEC.uvprojx       Keil 工程入口
├── system/                        开发板服务与桌面启动配置
├── VERSION.json                   版本及验证范围
└── README.md                      项目介绍
```

## 环境与启动

### 获取源码

```bash
git clone https://github.com/happy1256/youziplay2026.git
cd youziplay2026
```

### 准备上位机环境

主部署平台为运行 Linux 的香橙派 AI Pro，使用 USB 摄像头、双轴云台及相应音频设备。依赖按功能分开管理：

| 文件或组件 | 用途 |
| --- | --- |
| [requirements.txt](upper/pc_tool/requirements.txt) | 基础依赖清单 |
| [requirements-dense.lock.txt](upper/pc_tool/requirements-dense.lock.txt) | 现有视觉环境的依赖快照，需匹配 Python 版本和设备架构 |
| [requirements-safety.txt](upper/pc_tool/requirements-safety.txt) | 可选安全检测环境，使用独立环境管理 |
| MediaPipe 与 SFace 模型 | 人脸分析与身份特征提取 |
| Vosk 语言模型与 Piper 音色 | 本地语音识别及语音合成 |
| DeepSeek 配置 | 云端对话及复杂业务工具问答 |

已有开发板优先复用已配置好的环境。新设备需分别准备 Python 环境、模型、音频设备和可选 NPU 运行环境；基础依赖清单不能单独替代完整部署环境。

在 `upper/pc_tool` 目录内，可使用已有脚本准备或检查人脸模型：

```bash
cd upper/pc_tool

# 下载指定模型并核对文件大小与 SHA256
python scripts/dense_download_models.py

# 离线检查已有模型
python scripts/dense_download_models.py --check

# 在已就绪的 Linux 图形环境中启动
bash scripts/start.sh
```

主配置位于 [core/config.json](upper/pc_tool/core/config.json)，人脸配置位于 [denseface.json](upper/pc_tool/denseface.json)，安全检测配置位于 [safety_yolov8.json](upper/pc_tool/safety_yolov8.json)。API 密钥按配置从受保护的本地文件或既有环境设置读取。

`system` 目录保存现有开发板服务和桌面入口配置，其中包含既有部署路径。迁移时应先调整路径和解释器，再按实际启用的功能安装服务。

### 下位机工程

使用匹配 STM32 芯片与工具链配置的 Keil 环境打开：

```text
lower/C30D-duoji/USER/WHEELTEC.uvprojx
```

编译与烧录前核对目标芯片、串口接线、舵机中位和分方向标定。当前标定属于现有机械装置，换用其他舵机后需重新标定。串口用于上下位机通信，SWD 用于固件烧录。

### 基本演示流程

1. 启动软件，确认摄像头和云台链路状态。
2. 在“住户采集”登记参与者，在“面部管理”核对资料。
3. 在首页观察人脸框与姓名，按需点击“开始跟踪”，结束时点击“停止跟踪”。
4. 在“分组与考勤”创建分组、设置成员并开启场次，完成真实识别签到。
5. 查询签到名单、连续追问并导出结果；演示数据使用独立演示模式。
6. 在语音页选择音色和语速，说“你好小杨”开始交互。

## 验证结果

2026 年 12 月 5 日对本仓库对应源码进行的本地回归结果如下：

| 测试范围 | 发现项数 | 通过 | 跳过 | 失败 |
| --- | ---: | ---: | ---: | ---: |
| 上位机回归 | 772 | 757 | 15 | 0 |
| 安全模块 | 38 | 35 | 3 | 0 |
| 合计 | 810 | 792 | 18 | 0 |

另完成 207 个 Python 文件的语法解析、JSON 配置检查、Keil 工程源文件引用检查，以及 1.24 微步调度模块的主机 GCC 编译和配额、视觉过期、禁用保护测试。跳过项涉及本地平台或设备条件。

在 `upper/pc_tool` 目录执行回归测试：

```bash
python -m unittest discover -s tests -t .
python -m unittest discover -s tests_safety
```

上述结果属于代码及主机测试。真实距离识别、机械角度精度、阶跃响应和机械停稳需在相应实机条件下验收；当前角度遥测为软件估算，不能替代外部角度测量。

## 模块化扩展方向

本项目以独立视觉载荷为基础，按机械安装、供电、数据接口和任务业务开展载具适配。

| 平台 | 应用方向 | 适配工作 |
| --- | --- | --- |
| 小车 | 校园巡查、人员核验与考勤 | 复用现有业务，结合底盘与任务接口集成 |
| 船 | 岸线观察、疑似垂钓事件记录、人工复核及文明劝导 | 扩展船载安装、事件字段、复核流程和任务接口 |
| 无人机 | 航拍巡查与动物目标监测 | 按具体平台条件对接 MAVLink 或厂商支持的载荷接口，并训练、验证场景模型 |

跨载具部分为适配设计方向；本仓库提供现有视觉与云台系统源码，未包含完整无人机或无人船控制系统。

## 数据与第三方组件

仓库包含源码、测试、必要配置、依赖清单、静态标签与相关许可证。模型权重、虚拟环境、API 密钥、人员数据库、人脸模板、抓拍照片、录音和固件二进制分别管理，不随当前代码包发布。

项目基于 MediaPipe、OpenCV SFace、Vosk、Piper、千问、DeepSeek、FreeRTOS 及芯片外设库等第三方组件。工程贡献集中于异构双端协同、最新数据调度、主目标保持、连续舵机微步控制，以及考勤业务与模型工具协同；基础模型归属于各自提供方。使用与再分发时应遵守对应组件和模型的许可证。
