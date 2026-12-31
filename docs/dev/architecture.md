# 架构边界与不变量

AhabAssistantLimbusCompany 将界面代码留在 `app/`，把自动化、配置、日志和任务逻辑留在不依赖 Qt 的底层目录。修改或新增模块前先确认归属边界，UI 主题与 Qt 翻译规则见 [UI 组件开发说明](../../assets/doc/zh/ui_components.md)，测试门槛与校验见 [测试指南](testing.md)。

## 归属边界

- **`app/`。** 负责主窗口、设置页、独立小工具窗口、`QThread` 封装、Qt 信号与翻译桥接。`app/` 可以导入 `tasks/`、`module/` 和 `utils/`。
- **`tasks/`。** 负责日常、镜牢、活动编排以及独立小工具的不含界面逻辑。`tasks/` 可以导入 `module/` 和 `utils/`，不得导入 `app/`、`PySide6` 或 `qfluentwidgets`。
- **`module/` 与 `utils/`。** 负责配置、日志、窗口控制、OCR、资源同步和更新检查。不得导入 `app/`、`PySide6` 或 `qfluentwidgets`。
- **`app/common/theme.py`。** 负责主题色板、间距、圆角与字号 token。不得导入 `app`、`tasks` 或 `module`。

分层禁令由 `tests/test_layer_boundaries.py` 通过静态 AST 校验，`app/common/theme.py` 的反向依赖禁令由 `tests/test_ui_conventions.py` 校验。

## 跨层通信与回调

`app/mediator.py` 仅用于 `app/` 内部跨页面通信。底层模块不得导入 `mediator` 或任何 Qt 对象。

非界面层需要通知界面、汇报进度、翻译日志或请求停止时，只接收由 `app/` 传入的回调函数：

- **进程级回调。** 在启动或主窗口初始化时注册一次。`main.py` 注册 `Logger(translator=translate_logger_message)` 和 `attach_ui_logging()`，`app/my_app.py` 注册 `screen.set_stop_callback()`，`app/farming_interface.py` 注册 `set_task_hooks(TaskHooks(...))`。
- **任务级回调。** 在创建单次运行实例时传入。`app/workers/update.py` 向 `module/update/check_update.py` 的 `update()` 传入 `on_progress`、`on_download_complete` 与 `on_download_finished`，`app/workers/resource_sync.py` 转发 `ResourceSyncService` 进度，`app/tools/` 窗口向 `tasks/tools/` 传入状态回调。

未注册回调时，这些字段默认为 `None`。底层模块在脱离界面运行时不得弹框，也不得擅自终止进程。需要超时或分辨率异常中止时，由调用方自行传入停止回调。

## 启动顺序与模块加载

- 应用入口统一通过 `module.config.init_config(writable=...)` 加载全局 `cfg` 与 `theme_list`，入口和业务模块不得直接调用 `cfg.load()` 或 `theme_list.load()`；只有测试或工具用自定义路径构造独立实例时，才在构造后调用一次 `load(writable)`。单个实例只能成功加载一次，重复调用 `load()` 会抛出 `RuntimeError`，防止磁盘旧值覆盖未保存的修改；以相同 `writable` 重复调用 `init_config()` 直接返回，传不同值则抛出 `RuntimeError`。导入 `module.config` 只构造对象，不读写文件、不启动 `ConfigWriter` 线程、不注册 `atexit`，也不在首次访问时自动加载，加载前读取配置会抛出 `RuntimeError`。
- `writable` 是进程级持久化权限，初始化成功后锁定，禁止同进程重复初始化时隐式切换权限。同一安装目录下只有主桌面进程使用 `writable=True`；独立工具脚本（如 `scripts/match_steam_image.py`、`app/windows_toast.py`、`app/farming_interface.py` 调试入口）、桌面分身与任务子进程使用只读模式（`writable=False`）。只读进程对缺失配置、旧版本迁移、备份恢复与主题包权重同步均仅在内存生效，不创建写盘线程或 `atexit` 钩子，不改动用户配置文件与历史备份，且拒绝报告已持久化的导入操作（外部指定路径的导出不受影响）。
- `main.py` 必须按以下顺序启动：清理 `SSLKEYLOGFILE`、`os.chdir` 切到程序目录并设置 Windows DPI 感知、挂好 `Logger(translator=translate_logger_message)` 与 `attach_ui_logging()`、检查 `pyuac` 管理员权限并完成必要提权、尝试向已有实例转发参数（转发成功直接退出）。确认当前进程为主桌面实例后再调用 `init_config(writable=True)`、读取 `zoom_scale`、创建 `QApplication` 并初始化语言与主窗口。这样既保证配置升级、备份恢复与空配置提示进入 `logs/debugLog.log` 和界面日志栏，又避免提权前进程或参数转发进程写入共享用户配置。
- 加载配置前必须先切好工作目录，配置路径在加载时按当时的工作目录解析为绝对路径，之后切换工作目录仍写回同一个文件。可写模式下，用户配置读取、升级、保存都成功后才启动 `ConfigWriter` 线程并注册 `atexit`，只读模式两者都不创建。用户配置加载失败时异常直接抛给入口，`cfg` 保持未加载状态，读取会抛出 `RuntimeError` 且不会读到默认值，也没有遗留的写盘线程，修好文件后可再次调用 `init_config()`。
- 模块顶层代码（含构造全局对象的 `__init__`）不得读取 `cfg` 或 `theme_list`，应在用到时读取。导入业务模块与主窗口模块不会触发配置读写，import 顺序不再敏感；但若在模块顶层读配置，会在入口调用 `init_config()` 之前直接抛出 `RuntimeError`。
- `app/tools/__init__.py` 必须保持空白。调用方按需直接导入 `app.tools.manager` 或 `app.tools.ui_style`，避免只取样式函数时级联加载全部小工具窗口与 OCR 模块。

## 翻译与打包边界

- `i18n/myapp_en.ts` 按类名或显式上下文匹配译文。`ProductionModule`、`UpdateThread` 与 `"Logger"` 必须保留既有上下文名，重命名或搬迁文件时不得破坏已有译文映射。
- 新增或移动包含 `tr()`、`QCoreApplication.translate()` 或 `QT_TRANSLATE_NOOP()` 的文件时，必须同步更新 `pyproject.toml` 的 `[tool.pyside6-project].files`。列表同步、`i18n/myapp_en.ts` 无未完成条目与 `pyside6-lrelease` 编译均由 `tests/test_ui_conventions.py` 校验。
- `i18n/*.qm` 为编译产物，不提交进仓库。本地开发与翻译命令见 [开发指南](../../assets/doc/zh/develop_guide.md)。
