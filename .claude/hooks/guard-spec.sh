#!/bin/bash
# Registered in .claude/settings.json, so every checkout and worktree runs it. SPEC.md changes come by pull request,
# which the maintainer approves; the git hooks (when installed, as in his checkout) refuse a commit that changes it
# unless KAI_OK_SPEC=1 (tools/git-hooks/spec-guard), and a push to the public repository that holds a household term
# (tools/git-hooks/leak-guard). This asks the person before a command that sets it or skips those hooks, so no agent
# approves its own. Edits themselves don't ask: the commit is where a change is caught. Only setting it counts (export,
# env, or a prefix assignment that starts a command), not text that mentions it.
# A commit that skips the hooks asks only where it could hold a change to SPEC.md: the command names it, or the checkout
# it runs in has one not yet committed.
input=$(cat)
cmd=$(jq -r '.tool_input.command // ""' <<<"$input")
sets='(^|[;&|(])[[:space:]]*((export|env)[[:space:]]+([^[:space:]]+[[:space:]]+)*)?KAI_OK_SPEC='
skips='git[^|;&]*[[:space:]]commit[[:space:]]([^|;&]*[[:space:]])?(--no-verify|-[a-zA-Z]*n[a-zA-Z]*)([[:space:]]|$)'

ask() {
  jq -n --arg r "$1" '{hookSpecificOutput: {hookEventName: "PreToolUse", permissionDecision: "ask",
    permissionDecisionReason: $r}}'
  exit 0
}

spec_changes() {
  grep -q 'SPEC\.md' <<<"$cmd" ||
    [ -n "$(git -C "$(jq -r '.cwd // "."' <<<"$input")" status --porcelain -- ':/SPEC.md' 2>/dev/null)" ]
}

grep -Eq "$sets" <<<"$cmd" && ask "This commits a change to SPEC.md, which the maintainer approves."
grep -Eq "$skips" <<<"$cmd" && spec_changes && ask "This commit skips the check on SPEC.md, which has changes."
grep -Eq 'git[^|;&]*push[^|;&]*--no-verify' <<<"$cmd" && ask "This push skips the leak guard."
exit 0
