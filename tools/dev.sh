#!/usr/bin/env bash
# 在仓库根目录运行；不自动选择文件、不隐藏未提交的修改。
set -eu
fail() { printf '%s\n' "$*" >&2; exit 1; }
[[ $(git branch --show-current) == dev ]] || fail '请先确认工作目录并切到 dev。'
[[ $(git rev-parse --abbrev-ref '@{upstream}') == origin/dev ]] || fail '上游必须为 origin/dev。'
for flag in '' '--push'; do
    case $(git remote get-url $flag --all origin) in
        https://github.com/bibotest/AAA.git|git@github.com:bibotest/AAA.git) ;;
        *) fail '远端地址不是预期的 AAA 仓库，请手动核对。' ;;
    esac
done

git status -sb
case ${1:-} in
    sync)
        state=$(git status --porcelain)
        [[ -z $state ]] || fail '有本地修改，保留现场，未拉取。'
        git pull --ff-only --no-rebase --no-autostash origin dev
        [[ $(git rev-parse HEAD) == $(git rev-parse origin/dev) ]] || fail '存在本地未发布提交，请确认。'
        ;;
    finish)
        [[ $# == 2 && $2 =~ ^(feat|fix|perf|refactor|strategy|data|test|docs|chore):[[:space:]].+ ]] || fail '请提供“类型: 中文说明”。'
        git diff --cached --quiet && fail '没有已审查并暂存的文件。'
        git diff --quiet || fail '仍有未暂存修改，请先核对。'
        untracked=$(git ls-files --others --exclude-standard)
        [[ -z $untracked ]] || fail '仍有未跟踪文件，请先核对。'
        git diff --cached --check
        git diff --cached --stat
        private=$(git ls-files -ci --exclude-from=.gitignore)
        [[ -z $private ]] || fail '暂存区含项目忽略的文件，请核对个人配置和运行数据。'
        base=$(git rev-parse HEAD)
        tree=$(git write-tree)
        [[ $base == $(git rev-parse origin/dev) ]] || fail '本地与上次同步的起点不同，停止提交。'
        python=python
        if [[ -x .venv/Scripts/python.exe ]]; then python=.venv/Scripts/python.exe
        elif [[ -x .venv/bin/python ]]; then python=.venv/bin/python; fi
        "$python" -m unittest discover -s tests -v
        [[ $(git branch --show-current) == dev && $(git rev-parse HEAD) == "$base" && $(git write-tree) == "$tree" ]] || fail '测试期间分支或暂存区变化。'
        git diff --quiet || fail '测试期间工作区变化。'
        git commit -m "$2" -m 'Co-Authored-By: Claude Code <noreply@anthropic.com>'
        commit=$(git rev-parse HEAD)
        [[ $(git show -s --format=%P "$commit") == "$base" && $(git rev-parse "$commit^{tree}") == "$tree" ]] || fail '实际提交与预期不符，未推送。'
        # 网络中断时保留已验证的本地提交。远端在开发期间变化则不发布。
        git fetch origin dev
        [[ $base == $(git rev-parse FETCH_HEAD) ]] || fail '远程起点已变化，保留本地提交，未推送。'
        git push --no-follow-tags origin "$commit:refs/heads/dev"
        remote=$(git ls-remote --exit-code origin refs/heads/dev)
        [[ ${remote%%[[:space:]]*} == "$commit" ]] || fail '请复核远端 dev 提交。'
        printf 'origin/dev: %s\n' "$commit"
        ;;
    *) fail '用法：bash tools/dev.sh sync | finish "类型: 中文说明"' ;;
esac
