# StudyFlow 智学伴侣 · Android 工程（S4–S5 合规全开发版）

> 第二十届全国大学生软件创新大赛 · 赛题1 ｜ 负责人：B（CS 移动前端+UX）
> 对应《代码审查与两周开发方案_赛题1.md》1.3 / 4.2 / 4.3 / §5 验收项；S4–S5（2026-11-30~12-13）合规全开发。

## 一、工程信息

| 项 | 值 |
|---|---|
| 包名 / applicationId | `cn.csu.studyflow` |
| 工程名 | StudyFlow |
| 语言 / UI | Kotlin 2.1.20 + Jetpack Compose（Material3） |
| 构建 | Gradle 8.11.1 + Android Gradle Plugin 8.9.2（版本目录 `gradle/libs.versions.toml`） |
| JDK | 17+（本机以 OpenJDK 21.0.8 验证，源码/字节码目标保持项目现有配置） |
| minSdk / targetSdk / compileSdk | 26（Android 8.0+）/ 35 / 35 |
| 目录骨架 | `ui/`（页面）· `data/`（模型/mock/本地修正状态）· `bridge/`（五能力桥接，接口对齐 demo 的 adapters.js）· `res/`（资源） |

## 二、环境版本（本机已验证）

- Windows 11 + OpenJDK 21.0.8（`JAVA_HOME=C:\Program Files\Android\openjdk\jdk-21.0.8`）
- Android Studio（winget 安装）+ SDK 命令行工具（`C:\Android\sdk`，含 platforms;android-35 / build-tools;35.0.0 / platform-tools；放纯英文路径避免 AS 模拟器对中文路径报错）
- Gradle 发行版走**华为云镜像**并固定官方 SHA-256（`gradle/wrapper/gradle-wrapper.properties`；原腾讯镜像会返回反爬脚本而非 ZIP），依赖仓库走**阿里云镜像**（`settings.gradle.kts`）

## 三、如何构建（一条命令）

```bash
# 方式一（Windows，推荐）：一键脚本
android\build.cmd                # 只构建
android\build-and-run.cmd        # 构建 + 装进模拟器并启动（需 AVD 已启动）

# 方式二：Bash 命令行（路径按本机环境）
cd android
export JAVA_HOME='C:/Program Files/Android/openjdk/jdk-21.0.8'
export ANDROID_HOME='C:/Android/sdk'
export GRADLE_USER_HOME='C:/Android/.gradle'
./gradlew assembleDebug          # 产物见下
```

- **产物路径**：Windows 本机 `C:\Android\build\studyflow\app\outputs\apk\debug\app-debug.apk`（构建目录已移出 OneDrive，避免同步锁与中文路径；`build.cmd` / `build-and-run.cmd` 已指向此路径）；CI/其他平台为 `app/build/outputs/apk/debug/app-debug.apk`。
- 首次构建需下载依赖（几分钟），之后增量秒级。
- 换机器：`local.properties` 写 `sdk.dir=你的SDK路径`（已 gitignore），或设置 `ANDROID_HOME`；命令行构建需 JDK 17+，本机验证使用 JDK 21。
- 模拟器 AVD：本机已设 `ANDROID_AVD_HOME=C:\Android\.android`（Windows 用户名含中文时必需）。
- **Gradle 用户目录**：本机已设 `GRADLE_USER_HOME=C:\Android\.gradle`（原默认 `C:\Users\<中文用户名>\.gradle` 含中文，会致测试 Worker 的 @argfile 被 GBK 误读而 ClassNotFound；换机器中文用户名同样必设）。

## 四、CI（提交即构建 + 静态检查）

工作流 [.github/workflows/android-ci.yml](../.github/workflows/android-ci.yml)：`android/**` 变更触发 push / pull_request 时，在 GitHub Actions 上跑编译 + Lint，失败即阻断，APK 作为 artifact 上传。

## 五、模拟器启动

1. Android Studio → Device Manager → 建 Pixel 级 AVD（API 35 镜像）
2. 点 Run，或 `./gradlew installDebug`（AVD 已启动时）
3. 应看到 5 个一级入口：**首页 / 学习 / 资料 / 统计 / 我的**；手机使用 NavigationBar，Expanded 宽屏使用 NavigationRail。
4. 首页为“继续学习 + 今日任务”，待复习进入首页；计划位于“学习”，资料库/错题本位于“资料”的二级 Tab，核心能力台位于“我的 → 实验功能”。
5. 手写验证测试入口：`adb shell am start -n cn.csu.studyflow/.MainActivity --ez handwriting_test true`

## 六、本轮（S4–S5）实现内容

### 第一阶段 UI/UX 结构改造

- 一级导航调整为首页 / 学习 / 资料 / 统计 / 我的，保留旧 `chapters`、`review/{sub}`、`library/{sub}`、`kernel` 等深链兼容；一级 Tab 使用 Navigation Compose 的状态保存/恢复。
- 首页取消六入口网格，改为继续学习、今日任务、待复习、最多三个快捷操作和弱展示连续天数；完成任务后保留整行并支持 Snackbar 撤销。
- Theme.kt / Design.kt 集中维护浅深色 Material 3 色彩、语义色、字体、形状、间距与减少动画配置；我的页面可切换跟随系统/浅色/深色。
- `PageState` 统一 Loading / Content / Empty / Error / Offline 状态壳；有缓存时错误或离线提示与原内容同时保留。当前本地 Mock 页使用 Content/Empty，错误和离线状态壳已具备，但尚未接真实网络状态来源。
- 搜索只查询当前本地 Scene；统计只从现有 Mock 数据派生，周完成等无来源数据显示“待记录”，不编造学习时长或趋势。

### 修复与稳定性

- **A9** 构建产物路径统一（见第三节）；README 同步。
- **A1** 场景切换：`sceneId` 残留/改名时回退首个场景，不再 `first{}` 抛异常闪退。
- **A2** 导航：切顶层 Tab 时 `popUpTo("home")` + `restoreState`，子 Tab（如 `library/mistakes`）先回自身基路由；返回键不再在五个 Tab 间循环。
- **A14** 块级修正状态用 `rememberSaveable`（`CorrectionState`），配置变更不丢。

### 溯源与可修正（契约铁律②③）

- **A3** 溯源 P.x 可点：打开原文详情，展示文档名 / page / ord / 置信度 / 原文；AI 结论均可回溯 chunk。
- **A4** 块级修正：详情内可直接编辑块文本（本地 state），可保存、可撤销；低置信（<0.8）标黄，修正后变绿。
- **A8** `lowConfidenceModifier` 应用于资料库块卡片（整行标黄）。

### 五能力桥接（`bridge/`）

接口严格对齐 `demo/js/adapters.js` 五个 Mock：

| 接口 | 方法 | 本轮实现 | 后置说明 |
|---|---|---|---|
| `AsrAdapter` | `transcribe(audioRef, fallbackText, fallbackConf)` | stub（返回 fallback，标 degraded） | **真实语音通道后置**，不接麦克风 |
| `OcrAdapter` | `recognize(imageRef, fallbackText, fallbackConf)` | 局域网 `/ocr` 壳 + 离线降级 | 拍照/手写走系统相册与画布 |
| `LlmAdapter` | `structure(segments, noteTemplate)` | 模板 deep-copy + `/structure` 壳 | 保留每段 `src` 供溯源 |
| `RagAdapter` | `search(query, corpus)` | 局域网 `/search` + 离线空数组降级 | 字典形兼容 `_score/score` 等 |
| `CrossDeviceAdapter` | `handoff(taskState)` | mock（须显式确认触发） | OPPO 互联/碰一碰真机后置 |

- 置信度统一归一到 0..1，非数值归 0.5（落标黄区）；所有降级结果均标 `degraded`，**不伪造命中/实测数据**。
- 局域网后端默认 `http://192.168.1.100:8000`（编译期 `BuildConfig.LAN_BACKEND_HOST` 占位 IP）。真机同网段后在「核心能力台」页顶栏改成实际 IP，运行时存 `SharedPreferences`。后端默认监听 `0.0.0.0:8000`（见 `backend/README.md`）。
- 清单仅申请 `INTERNET`（局域网检索用）；ASR 后置故不申请 `RECORD_AUDIO`，采集不直接申请 `CAMERA`。

### 五项内核能力（均在移动端壳内可达）

「核心能力台」五个 Tab：① 采集（拍照/选图→OCR、手写→画布、文字录入）② 结构化理解（笔记编辑 + 保留 src）③ 知识关联（知识点关联，非文件夹 + RAG 检索）④ 错题验证（八字段 + 掌握度，本地状态）⑤ 跨设备接续（显式确认 + mock）。

### 手写质量（A11–A13）

- 贝塞尔平滑（历史点全量采样 + 过中点二次曲线）；撤销 / 清屏 / **保存**（本地草稿快照，进程内，明确标注未上传）。
- 统计口径修正：压感取整笔所有采样点平均值（不再取末点）；模式2 预测段限幅为最后一段的 25%（不再整段外推）；页内明确标注这些是采样口径、**非设备性能实测结论**。
- 真机平板压感/丢笔/工具类型仍待 S3 复核（模拟器鼠标无压感）；「保存」为进程内草稿，退出即失，真机持久化待 W3。

## 七、范围与边界（硬守恒）

- **权重公式**：`错题权重×0.4 + 章节重要度×0.2 + 群体匿名难点热度×0.2 + 遗忘曲线×0.15 + 学生自评薄弱×0.05` 是「待商量草案·数值勿改」；本工程不实现权重引擎、不做该公式的 UI。
- **后置项**：语音/ASR 真实通道、视频、关联课程均不实现（ASR 仅 stub）；课程模块分两步（关联模块第二步仅占位）；知识结构用知识点关联，不建文件夹；内核落在移动端壳内，不退化为 PC 网页 LMS；手写/拍照仅系统相册与画布，不直接申请 CAMERA/RECORD_AUDIO。
- **数据真实性**：无伪造实测数据；外部公开资料须标「外部公开资料·待核实」。
- **无障碍与动效**：第一阶段已提供关键图标 `contentDescription`、主要控件 48dp 触控目标、静态状态骨架和系统减少动画响应；TalkBack 全页面巡检、超大字体与 360×800dp 实机视觉验收仍需在设备上执行。

## 八、测试

```bash
cd android
./gradlew testDebugUnitTest    # app/src/test 下的纯 Kotlin 单测（JUnit4）
```

单测覆盖：桥接数据形状与 Models 解析，以及本阶段新增的五项一级导航标签/路由映射、页面状态缓存保留、任务完成撤销与场景隔离、块级修正去重与撤销。这些测试是纯 JVM 单测，不依赖 Android 框架类；Compose 布局与真机交互仍需设备验收。

## 九、Git

代码按模块走 feature 分支（如 `feature/android-s4s5`），文档走 master；提交带规范 message。本轮交付**不 commit、不 push**。
