#!/usr/bin/env bash
# Print the state, or with --body the body, of the bot's last review that counts
# on a PR head.
#
# Usage:
#   bash ci/bot-review.sh --pr <number> --head <sha> [--body] [--repo <owner/name>] [--bot <login>]
#   bash ci/bot-review.sh --self-test
#
# --self-test feeds fixed review lists through a stand-in gh and runs
# docs/agents/pr-status.sh review against the same stand-in, so it never
# contacts GitHub.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

MODE=query
PR=""
HEAD=""
REPO="${GH_REPO:-${GITHUB_REPOSITORY:-}}"
BOT="${BOT_LOGIN:-cislunarspace-bot}"
FIELD=state

usage() {
    cat <<'EOF'
用法：
  bash ci/bot-review.sh --pr <PR 编号> --head <head SHA> [--body] [--repo <所有者/仓库>] [--bot <用户名>]
  bash ci/bot-review.sh --self-test
  bash ci/bot-review.sh -h|--help
EOF
}

usage_error() {
    echo "错误：${1}" >&2
    usage >&2
    exit 2
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --pr)
            [ "$#" -ge 2 ] || usage_error "--pr 需要 PR 编号"
            PR=$2
            shift 2
            ;;
        --head)
            [ "$#" -ge 2 ] || usage_error "--head 需要 40 位提交 SHA"
            HEAD=$2
            shift 2
            ;;
        --repo)
            [ "$#" -ge 2 ] || usage_error "--repo 需要 所有者/仓库"
            REPO=$2
            shift 2
            ;;
        --bot)
            [ "$#" -ge 2 ] || usage_error "--bot 需要 GitHub 用户名"
            BOT=$2
            shift 2
            ;;
        --body)
            FIELD=body
            shift
            ;;
        --self-test)
            MODE=self-test
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            usage_error "未知参数 ${1}"
            ;;
    esac
done

self_test() {
    local script="${ROOT}/ci/bot-review.sh"
    local pr=210
    local head=2d680b867ee86240886e4f202a536742fa5e3db6
    local other=8ed11669127e5e857f3d81c8ae8fe16e4fa79085
    local approved changes asked reply owner_reply null_body other_bot other_reply actual code
    local failures=0 total=0

    command -v jq >/dev/null 2>&1 || { echo "错误：--self-test 需要 jq" >&2; return 1; }

    # The trap outlives this function, so the directory lives outside it too.
    STUB_DIR=$(mktemp -d)
    trap 'rm -rf "${STUB_DIR}"' EXIT

    # The stand-in accepts exactly the calls the two scripts make. A change to
    # any of them has to reach this stand-in, so a silent mismatch is impossible.
    cat > "${STUB_DIR}/gh" <<'STUB'
#!/usr/bin/env bash
# BOT_REVIEW_REVIEWS holds the review pages, BOT_REVIEW_HEAD the PR head and
# BOT_REVIEW_PR the PR number.
set -euo pipefail

reviews="repos/example/repo/pulls/${BOT_REVIEW_PR}/reviews"
runs="repos/example/repo/actions/runs"
filter=""
previous=""
for argument in "$@"; do
    if [ "${previous}" = "--jq" ]; then
        filter=${argument}
    fi
    previous=${argument}
done

if [[ "$*" == "api ${runs}?head_sha="*"&event=workflow_dispatch&per_page=100 --jq "* ]]; then
    # 派发运行按 head 查，回答体与 gh 一致，jq 由调用方给。
    jq -r "${filter}" "${BOT_REVIEW_RUNS}"
elif [ "$*" = "api --paginate ${reviews}?per_page=100 --jq ${filter}" ]; then
    # gh applies the query to each page and streams the results.
    jq -c '.[]' "${BOT_REVIEW_REVIEWS}" | while IFS= read -r page; do
        printf '%s\n' "${page}" | jq -r "${filter}"
    done
elif [[ "$*" == "api ${reviews}/"*" --jq ${filter}" ]]; then
    id=${2##*/}
    found=$(jq -c --argjson id "${id}" '[.[][] | select(.id == $id)] | first' "${BOT_REVIEW_REVIEWS}")
    if [ -z "${found}" ] || [ "${found}" = null ]; then
        echo "gh: Not Found (HTTP 404)" >&2
        exit 1
    fi
    printf '%s\n' "${found}" | jq -r "${filter}"
elif [ "$*" = "pr view ${BOT_REVIEW_PR} --json headRefOid --jq .headRefOid" ]; then
    echo "${BOT_REVIEW_HEAD}"
else
    echo "stand-in gh: unexpected call: $*" >&2
    exit 1
fi
STUB
    chmod +x "${STUB_DIR}/gh"
    echo '{"workflow_runs": []}' > "${STUB_DIR}/runs.json"

    # review <id> <login> <state> <commit> <body>: one review as GitHub returns it.
    review() {
        jq -cn --argjson id "$1" --arg login "$2" --arg state "$3" --arg commit "$4" --arg body "$5" \
            '{id: $id, user: {login: $login}, state: $state, commit_id: $commit, body: $body}'
    }

    # serve <review>...: one page holding these reviews. The pages themselves sit
    # in an array, as the review list is paged.
    serve() {
        local page
        page=$(IFS=,; echo "$*")
        echo "[[${page}]]" > "${STUB_DIR}/reviews.json"
    }

    script_output() {
        BOT_REVIEW_PR=${pr} BOT_REVIEW_HEAD=${head} BOT_REVIEW_REVIEWS=${STUB_DIR}/reviews.json \
        GH_REPO=example/repo PATH="${STUB_DIR}:$PATH" \
            bash "${script}" --pr "${pr}" --head "${head}" "$@"
    }

    status_output() {
        BOT_REVIEW_PR=${pr} BOT_REVIEW_HEAD=${head} BOT_REVIEW_REVIEWS=${STUB_DIR}/reviews.json \
        BOT_REVIEW_RUNS=${STUB_DIR}/runs.json \
        GH_REPO=example/repo PATH="${STUB_DIR}:$PATH" \
            bash "${ROOT}/docs/agents/pr-status.sh" "${pr}" review
    }

    run_output() {
        BOT_REVIEW_PR=${pr} BOT_REVIEW_HEAD=${head} BOT_REVIEW_REVIEWS=${STUB_DIR}/reviews.json \
        BOT_REVIEW_RUNS=${STUB_DIR}/runs.json \
        GH_REPO=example/repo PATH="${STUB_DIR}:$PATH" \
            bash "${ROOT}/docs/agents/pr-status.sh" "${pr}" run
    }

    # expect_run <name> <expected run id or empty> <workflow_runs json>
    expect_run() {
        local name=$1 expected=$2 actual
        printf '%s\n' "$3" > "${STUB_DIR}/runs.json"
        actual=$(run_output) || actual="exit $?"
        report_output "${name}" "${expected}" "${actual}"
    }

    report_output() {
        total=$((total + 1))
        if [ "$2" = "$3" ]; then
            echo "[ok]   $1"
        else
            failures=$((failures + 1))
            echo "[FAIL] ${1}：预期「${2:-不输出}」，实际「${3:-不输出}」"
        fi
    }

    # expect_state <name> <expected state, empty for no output> <review>...
    expect_state() {
        local name=$1 expected=$2
        shift 2
        serve "$@"
        actual=$(script_output) || actual="exit $?"
        report_output "${name}" "${expected}" "${actual}"
    }

    # expect_body <name> <expected body> <review>...
    expect_body() {
        local name=$1 expected=$2
        shift 2
        serve "$@"
        actual=$(script_output --body) || actual="exit $?"
        report_output "${name}" "${expected}" "${actual}"
    }

    # expect_status <name> <expected exit code> <expected output lines> <review>...
    expect_status() {
        local name=$1 expected_code=$2 lines=$3 output code missing line
        shift 3
        serve "$@"
        code=0
        output=$(status_output) || code=$?
        missing=""
        while IFS= read -r line; do
            [ -n "${line}" ] || continue
            [[ "${output}" == *"${line}"* ]] || missing="${missing}「${line}」"
        done <<< "${lines}"
        if [ "${code}" = "${expected_code}" ] && [ -z "${missing}" ]; then
            total=$((total + 1))
            echo "[ok]   ${name}"
        else
            total=$((total + 1))
            failures=$((failures + 1))
            echo "[FAIL] ${name}：预期退出码 ${expected_code} 且输出含${lines}，实际退出码 ${code}，缺少${missing:-无}，输出："
            echo "${output}"
        fi
    }

    approved=$(review 1 cislunarspace-bot APPROVED "${head}" "## 结论
可以合并。")
    changes=$(review 2 cislunarspace-bot CHANGES_REQUESTED "${head}" "## 结论
改掉 1 条应改后可合并。")
    asked=$(review 3 cislunarspace-bot COMMENTED "${head}" "需要维护者决定是否保留这个参数。")
    reply=$(review 4 cislunarspace-bot COMMENTED "${head}" "")
    owner_reply=$(review 5 ouyangjiahong26 COMMENTED "${head}" "")

    expect_state "批准后跟一条线程回复，仍为批准" APPROVED "${approved}" "${owner_reply}" "${reply}"
    expect_state "批准后跟多条线程回复，仍为批准" APPROVED "${approved}" "${reply}" "${reply}"
    expect_state "线程回复在批准之前，仍为批准" APPROVED "${changes}" "${reply}" "${approved}"
    expect_state "带正文的 COMMENTED 在批准之后，未批准" COMMENTED "${approved}" "${asked}"
    expect_state "CHANGES_REQUESTED 在批准之后，未批准" CHANGES_REQUESTED "${approved}" "${changes}"
    expect_state "线程回复在 CHANGES_REQUESTED 之后，未批准" CHANGES_REQUESTED "${changes}" "${reply}"
    expect_state "DISMISSED 在批准之后，未批准" DISMISSED \
        "${approved}" "$(review 6 cislunarspace-bot DISMISSED "${head}" "可以合并。")"
    expect_state "只有线程回复，未批准" "" "${reply}"
    expect_state "head 上没有 bot 的评审，未批准" "" \
        "$(review 7 cislunarspace-bot APPROVED "${other}" "可以合并。")"
    expect_state "别人的批准不算" "" "$(review 8 ouyangjiahong26 APPROVED "${head}" "")" "${reply}"
    expect_state "正文只有空白的 COMMENTED 不算数" APPROVED \
        "${approved}" "$(review 9 cislunarspace-bot COMMENTED "${head}" " $(printf '\t') ")"
    expect_state "正文为空的 APPROVED 仍算数" APPROVED "$(review 10 cislunarspace-bot APPROVED "${head}" "")"
    expect_state "正文为空的 CHANGES_REQUESTED 仍算数" CHANGES_REQUESTED \
        "${approved}" "$(review 11 cislunarspace-bot CHANGES_REQUESTED "${head}" "")"
    expect_state "正文为空的 DISMISSED 仍算数" DISMISSED \
        "${approved}" "$(review 12 cislunarspace-bot DISMISSED "${head}" "")"
    null_body=$(jq -cn --argjson id 13 --arg commit "${head}" \
        '{id: $id, user: {login: "cislunarspace-bot"}, state: "COMMENTED", commit_id: $commit, body: null}')
    expect_state "正文为 null 的 COMMENTED 不算数" APPROVED "${approved}" "${null_body}"

    other_bot=$(review 14 other-bot APPROVED "${head}" "可以合并。")
    other_reply=$(review 15 other-bot COMMENTED "${head}" "")
    serve "${other_bot}" "${other_reply}"
    actual=$(BOT_LOGIN=other-bot script_output) || actual="exit $?"
    report_output "BOT_LOGIN 指向别的 bot 时看它的评审" APPROVED "${actual}"
    actual=$(script_output) || actual="exit $?"
    report_output "默认 bot 在同一份列表上没有算数的评审" "" "${actual}"

    # Two pages: the approval sits in the first, the reply in the second.
    echo "[[${approved}], [${reply}]]" > "${STUB_DIR}/reviews.json"
    actual=$(script_output) || actual="exit $?"
    report_output "后一页只有线程回复，仍为批准" APPROVED "${actual}"
    actual=$(script_output --body) || actual="exit $?"
    report_output "后一页只有线程回复时 --body 取前一条评审的正文" "## 结论
可以合并。" "${actual}"

    expect_body "--body 输出最后一条算数的评审的正文" "## 结论
改掉 1 条应改后可合并。" "${changes}" "${reply}"
    expect_body "没有算数的评审时 --body 不输出" "" "${reply}"

    # 派发运行的取法：只认 workflow_dispatch 事件与 ci.yml 路径，同一 head 多条取最新，
    # 都没有时输出空。改错 endpoint、事件名或路径时这三条样例会失败。
    expect_run "派发运行取当前 head 的 ci.yml" 77 \
        '{"workflow_runs": [
            {"id": 66, "event": "workflow_dispatch", "path": ".github/workflows/ci.yml", "created_at": "2026-12-01T00:00:00Z"},
            {"id": 77, "event": "workflow_dispatch", "path": ".github/workflows/ci.yml", "created_at": "2026-12-02T00:00:00Z"}
        ]}'
    expect_run "别的 workflow 的运行不算派发" 88 \
        '{"workflow_runs": [
            {"id": 99, "event": "workflow_dispatch", "path": ".github/workflows/release.yml", "created_at": "2026-12-03T00:00:00Z"},
            {"id": 88, "event": "workflow_dispatch", "path": ".github/workflows/ci.yml", "created_at": "2026-12-02T00:00:00Z"}
        ]}'
    expect_run "没有派发运行时输出空" "" '{"workflow_runs": []}'

    expect_status "pr-status.sh review 在批准后跟线程回复时通过" 0 "review=APPROVED" "${approved}" "${reply}"
    expect_status "pr-status.sh review 遇带正文的 COMMENTED 时失败并输出正文" 1 \
        $'review=COMMENTED\n需要维护者决定是否保留这个参数。' "${approved}" "${asked}"
    expect_status "pr-status.sh review 遇 CHANGES_REQUESTED 时失败并输出正文" 1 \
        $'review=CHANGES_REQUESTED\n改掉 1 条应改后可合并。' "${approved}" "${changes}"

    code=0
    GH_REPO=example/repo PATH="${STUB_DIR}:$PATH" \
        bash "${script}" --pr "${pr}" --head not-a-sha >/dev/null 2>&1 || code=$?
    total=$((total + 1))
    if [ "${code}" = 2 ]; then
        echo "[ok]   head 不是 40 位 SHA 时报用法错误"
    else
        failures=$((failures + 1))
        echo "[FAIL] head 不是 40 位 SHA 时报用法错误：预期退出码 2，实际 ${code}"
    fi

    if [ "${failures}" -gt 0 ]; then
        echo "自测失败：${failures} 个样例结果不符合预期"
        return 1
    fi
    echo "自测通过：${total} 个样例"
}

if [ "${MODE}" = self-test ]; then
    self_test
    exit $?
fi

[[ "${PR}" =~ ^[0-9]+$ ]] || usage_error "--pr 需要 PR 编号"
[[ "${HEAD}" =~ ^[0-9a-f]{40}$ ]] || usage_error "--head 需要 40 位小写十六进制的提交 SHA"
[ -n "${REPO}" ] || usage_error "缺少仓库，用 --repo 或 GH_REPO 给出"
[[ "${REPO}" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]] || usage_error "--repo 写成 所有者/仓库"
[[ "${BOT}" =~ ^[A-Za-z0-9-]+$ ]] || usage_error "--bot 的用户名只能含字母、数字与连字符"

endpoint="repos/${REPO}/pulls/${PR}/reviews"

# One line per review that counts, and the pages are streamed in order, so the
# last line is the last review that counts.
# A reply in a review thread is recorded as a COMMENTED review with an empty
# body. It carries no verdict, so these are left out. Every other review counts
# whatever its body: a later CHANGES_REQUESTED or DISMISSED has to win over an
# earlier approval.
# The arguments are validated above, so none of them can alter the jq program.
last=$(gh api --paginate "${endpoint}?per_page=100" --jq "
    [.[] | select(.user.login == \"${BOT}\" and .commit_id == \"${HEAD}\")]
    | map(select(.state != \"COMMENTED\" or ((.body // \"\") | test(\"[^[:space:]]\"))))
    | .[] | \"\(.id) \(.state)\"
" | tail -n 1)
[ -n "${last}" ] || exit 0

if [ "${FIELD}" = body ]; then
    # gh's built-in jq cannot take --slurp, and a body spans lines, so the body
    # comes from the one review named by its id instead of the streamed lines.
    gh api "${endpoint}/${last%% *}" --jq '.body // ""'
else
    echo "${last#* }"
fi
