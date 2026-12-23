# GitHub Actions 持续集成

`.github/workflows/ci.yml` 在推送和 PR 时执行。工作流进入默认分支后也可手动运行。仓库管理员可在分支规则中要求 `CI required` 通过；它检查 Python 矩阵和媒体作业是否全部成功。无需推流密钥，不执行部署。

## 本地复现

在仓库根目录、独立 Python 虚拟环境运行。需要 Node.js、ShellCheck、FFmpeg（含 libx264、AAC、ffprobe）、中文字体和 qrencode。建议使用独立 Linux 测试机，不在有导播服务的机器上并行运行，避免端口及共享内存缓存冲突。

```bash
python -m pip install -r requirements.txt ruff==0.17.8
python -m pip check
python -m compileall -q switcher tools tests
ruff check --select E9,F63,F7,F82 switcher tools tests
bash -n install.sh
shellcheck tools/ci-media.sh
python -m switcher --help
python -m unittest discover -s tests -v
bash tools/ci-media.sh
```

Python 3.10、3.12、3.14 检查配置、输出协议参数和控制台脚本语法。媒体作业仅使用 3.14，在临时目录生成素材并启动回环服务。失败时先查看 `media-log`（保留 7 天）或作业安装日志。480×270、15 fps 的功能测试不代表高清实时性能，也不验证采集卡或外部推流服务。
