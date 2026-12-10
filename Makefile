IMAGE ?= python
MANIFEST := images/$(IMAGE)/image.yml

.DEFAULT_GOAL := help

.PHONY: help list print build mirror-list

help: ## 显示可用命令。
	@awk 'BEGIN {FS = ":.*##"; printf "可用命令:\n"} /^[a-zA-Z0-9_-]+:.*##/ {printf "  %-10s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

list: ## 列出所有已注册的镜像目录。
	@uv run --quiet scripts/bake.py discover --all | python3 -c 'import json, sys; print("\n".join(i["dir"] for i in json.load(sys.stdin)))'

print: ## 预览指定镜像解析后的 Buildx Bake 配置（IMAGE=<名>）。
	@uv run --quiet scripts/bake.py render "$(MANIFEST)" | docker buildx bake -f - --print

build: ## 本地构建指定镜像（IMAGE=<名>，需先启动 Docker）。
	@uv run --quiet scripts/bake.py render "$(MANIFEST)" | docker buildx bake -f -

mirror-list: ## 列出所有配置在 mirrors.yml 中的上游同步镜像。
	@uv run --quiet scripts/mirror.py discover --all | python3 -c 'import json, sys; [print(i["source"], "->", i["target"], "(" + i["platforms"] + ")") for i in json.load(sys.stdin)]'
