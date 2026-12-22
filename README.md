# 三国杀助手 (SGSHelper)

三国杀移动版 Windows 模拟器自动化桌面助手（Python + OpenCV + WebView2），支持多任务模块化扩展。

> 程序免费分享学习使用，请在下载后 24 小时内删除，切勿商用盈利。

---

## 目录结构

```text
SGSFishing/
├── windows/                 # Windows 桌面端（V2.0.0）：多模拟器直采 + 多模块桌面界面 + 混淆打包脚本
└── .github/workflows/       # Windows 离线自检与 PyInstaller 打包 CI
```

---

## 核心功能模块

### 1. 阿超钓鱼（已上线）
- **多后端极速采集（自动择优）**：
  1. **MuMu 原生共享内存直采 (`mumu_ipc`)**：直读 MuMu 12 / Nx 显存，单帧 ~1ms、无 H.264 压缩色偏、极低 CPU、支持最小化；
  2. **雷电模拟器直采 (`ldplayer`)** 与 **通用窗口直采 (`window`)**：兼容雷电 / 蓝叠 / 夜神 / 逍遥等主流模拟器；
  3. **scrcpy 视频流兜底 (`scrcpy`)**：适配真机与云手机。
- **视觉提竿（2 帧定时预测）**：宽域自动定位量条，瞄准中间红心「完美刺鱼（-20%）」。
- **预测式张力控制 + 自动调参**：在线估计单次点击增益、衰减率与链路延迟，每竿结束后自动微调张力上限并持久化。
- **全流程自动化**：抛竿 → 完美提竿 → 遛鱼 → 左右摆竿 → 爆发/终结 → 8 键斩杀 → 结算与鱼饵用完自动切换。

### 2. 竹筹每日任务（已上线）
- 停在 **「闲趣百市」** 主界面一键启动，支持分别开关 **节节糕升**、**主公爱消除** 与 **自动领奖**（与钓鱼银币兑换完全独立）：
  - **节节糕升**：自动进入普通模式，视觉追踪抓钩物品并避开坏蛋糕/炸弹，得分达 300 分后切入加速结算（丢空扣血快速结束）并返回。
  - **主公爱消除**：自动翻回首页进入第 1 关，基于 7×7 切角棋盘 5 色 HSV 识别，优先消除蓝色目标块快速通关并返回。
  - **每日领奖**：全部小游戏结束后返回「闲趣百市」统一打开顶部「领奖」弹窗，自动循环领取并上滑跨屏领完所有可领奖励，绝不误触次数购买区。

---

## 运行与打包

```bash
cd windows
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

# 启动桌面版
python app.py

# 运行离线自检
python tools/selftest.py

# PyArmor 混淆 + PyInstaller 单文件打包（输出 dist/SGSHelper.exe）
pip install -r requirements-build.txt
python build.py
```

---

## 免责声明

本项目仅供学习计算机视觉（OpenCV）、UI 自动化与控制算法研究使用，严禁用于任何商业盈利或违规用途，使用本工具产生的一切后果由使用者自行承担。

## License

[MIT](LICENSE) — 基于 `nongwoluanlai` 原作二次开发（Copyright © 2026 nongwoluanlai & [shuoleicheng1998](https://github.com/shuoleicheng1998)）。
