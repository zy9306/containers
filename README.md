# containers

可复用的公开容器基础镜像仓库，通过 GitHub Actions 自动构建多架构镜像并发布至
GitHub Container Registry（GHCR）。

## 可用镜像

| 镜像地址                                               | 支持平台                     | 包含内容                                 |
| ------------------------------------------------------ | ---------------------------- | ---------------------------------------- |
| `ghcr.io/zy9306/containers/caddy:2.11.4-alidns`        | `linux/amd64`, `linux/arm64` | `caddy:2.11.4` + `alidns v1.0.29`        |
| `ghcr.io/zy9306/containers/python:3.14-age-runtime`    | `linux/amd64`, `linux/arm64` | `python:3.14-slim-trixie` + `age`        |
| `ghcr.io/zy9306/containers/python:3.14-age-uv-builder` | `linux/amd64`, `linux/arm64` | `runtime` 基础镜像 + `uv` + `age-keygen` |
| `ghcr.io/zy9306/containers/sing-box:1.13.21`           | `linux/amd64`, `linux/arm64` | `debian:13-slim` + `sing-box 1.13.21`    |

同时同步推送至阿里云容器镜像服务（杭州公网，与 GHCR 同 tag 与双架构；
`image.yml` 中设置 `mirror: false` 的镜像如 `sing-box` 仅推 GHCR）：
`registry.cn-hangzhou.aliyuncs.com/zy9306/<镜像名>:<tag>`
（如 `registry.cn-hangzhou.aliyuncs.com/zy9306/python:3.14-age-runtime`）。

## 标签约定

- **浮动标签**：`3.14-age-runtime`、`3.14-age-uv-builder`，每次 `master`
  构建或每周定时重建时更新，用于跟踪上游安全补丁。
- **不可变标签**：`3.14-age-runtime-YYYYMMDD-<sha>` 与
  `3.14-age-uv-builder-YYYYMMDD-<sha>`，用于业务生产环境锁定确定版本与回滚。

## 下游使用示例

```dockerfile
ARG BUILD_BASE_IMAGE=ghcr.io/zy9306/containers/python:3.14-age-uv-builder
ARG RUNTIME_BASE_IMAGE=ghcr.io/zy9306/containers/python:3.14-age-runtime

FROM ${BUILD_BASE_IMAGE} AS build-tools
FROM ${RUNTIME_BASE_IMAGE} AS runtime-base
```

## 本地校验与构建

列出全部镜像、预览 Bake 解析结果或在本地构建（需先运行 `uv` 与 Docker）：

```sh
make list
make print IMAGE=python
make build IMAGE=python
```

## 新增基础镜像

不需要修改 GitHub Actions workflow，按目录新增声明即可：

1. 新建 `images/<name>/Dockerfile` 与 `images/<name>/image.yml`（声明 `image`、
   `platforms`、`args`、`targets`）。
2. 如同一镜像目录下有多个 Dockerfile 变体，在 `image.yml` 对应 target 下添加
   `dockerfile: Dockerfile.<variant>` 即可。
3. 运行 `make print IMAGE=<name>` 校验渲染结果，并更新本 `README.md` 中的镜像列表。

## 增量构建与跳过机制

- **路径过滤**：仅当 `images/**`、`scripts/bake.py` 或
  `.github/workflows/build.yml` 发生变更时才触发 `push` / `pull_request` 工作流。
- **目标级增量**：同一目录下包含多个 `Dockerfile` 时，仅构建改动到的目标以及受
  `image.yml` 变更影响的目标。
- **上游指纹跳过**：构建产物会写入 `io.containers.build-fingerprint` 标签（包含
  Dockerfile、上下文文件、配置与上游基础镜像 digest）；推送或每周定时重建时，若线
  上浮动标签指纹完全一致会自动跳过。如需强制重编，可在 `workflow_dispatch` 中勾
  选 `force`。

## 同步第三方镜像

除自建基础镜像外，仓库支持通过 `mirrors.yml` 或手动触发 `Mirror Upstream Images`
工作流，将第三方多架构镜像（自动剔除阿里云 ACR 不兼容的 `unknown/unknown` 清单）
直接同步到阿里云 ACR（`registry.cn-hangzhou.aliyuncs.com/zy9306/<repo>:<tag>`）：

- **清单同步**：在根目录 [mirrors.yml](mirrors.yml) 中追加镜像（如 `mysql:8.4`、
  `redis:7.2`），推送到 `master` 后仅增量同步新增或变更的条目。
- **临时同步**：在 GitHub Actions 的 `Mirror Upstream Images` 页面点击
  `Run workflow`，填写 `source`（以及可选的 `target` 与 `platforms`）即可单次搬
  运，无需修改仓库文件。
