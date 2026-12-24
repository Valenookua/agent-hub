#!/usr/bin/env bash
# Build ~/agent-hub/config from this repository and link it into every coding-agent harness on this machine.
#   repo config/*.md        -> ~/agent-hub/config/*.md, rendered: {{REPO}}, {{WORK_REPOS}} from ~/agent-hub/local.json
#   repo config/*.json      -> ~/agent-hub/config/*.json as symlinks (edits apply without re-running this script)
#   ~/agent-hub/config/projects/ is machine state: never in the repository, never touched here
#   built AGENTS.md         -> each harness's global instructions file
#   built skills/<name>.md  -> <harness skills dir>/<name>/SKILL.md  (harnesses need a folder per skill)
#   In ~/.agents/skills SKILL.md is a HARD link: Codex ignores a SKILL.md that is a symlink. Built files are
#   rewritten in place, which keeps hard links; editors that replace the file break them — re-run this script.
# Idempotent. Real files that would be replaced are moved to ~/agent-hub/.backup/install-<timestamp>/.
# Stale links that point into the build but whose source is gone are removed.
# Usage: bin/install.sh [--dry-run]      (AGENT_HUB overrides ~/agent-hub)
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HUB="${AGENT_HUB:-$HOME/agent-hub}"
SRC="$HUB/config"
DRY=0; [[ "${1:-}" == "--dry-run" ]] && DRY=1
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP="$HUB/.backup/install-$STAMP"

run() { if (( DRY )); then echo "  [dry] $*"; else "$@"; fi; }

backup() {  # move a real file/dir out of the way
  local p="$1" rel="${1#"$HOME"/}"
  echo "backup  $p -> .backup/install-$STAMP/$rel"
  run mkdir -p "$BACKUP/$(dirname "$rel")"; run mv "$p" "$BACKUP/$rel"
}

link() {  # link <source> <target>
  local src="$1" dst="$2"
  if [[ -L "$dst" && "$(readlink "$dst")" == "$src" ]]; then echo "ok      $dst"; return; fi
  run mkdir -p "$(dirname "$dst")"
  if [[ -L "$dst" ]]; then run rm "$dst"; elif [[ -e "$dst" ]]; then backup "$dst"; fi
  echo "link    $dst -> $src"; run ln -s "$src" "$dst"
}

OLD_SRC="$HOME/agents_config"  # links made before the move to ~/agent-hub
points_into_src() { [[ -L "$1" && ( "$(readlink "$1")" == "$SRC"/* || "$(readlink "$1")" == "$OLD_SRC"/* ) ]]; }

MARKER=".managed-by-agent-hub"
OLD_MARKER=".managed-by-agents_config"
hardlink() {  # hardlink <source file> <target file>
  local src="$1" dst="$2"
  if [[ -f "$dst" && ! -L "$dst" && "$(stat -f %i "$src")" == "$(stat -f %i "$dst")" ]]; then echo "ok      $dst"; return; fi
  if [[ -L "$dst" || -f "$dst" ]]; then run rm "$dst"; echo "relink  $dst (was stale or a symlink)"; else echo "hard    $dst => $src"; fi
  run ln "$src" "$dst"
}

# Claude Code reads $CLAUDE_CONFIG_DIR (cloak profiles), falling back to ~/.claude.
CLAUDE_DIRS=()
for d in "$HOME"/.cloak/profiles/*/; do [[ -d "$d" ]] && CLAUDE_DIRS+=("${d%/}"); done
(( ${#CLAUDE_DIRS[@]} )) || CLAUDE_DIRS=("$HOME/.claude")

INSTRUCTION_TARGETS=(
  "$HOME/.codex/AGENTS.md"                  # Codex
  "$HOME/.config/opencode/AGENTS.md"        # OpenCode
  "$HOME/.gemini/AGENTS.md"                 # Antigravity CLI
)
SKILL_DIRS=(
  "$HOME/.agents/skills"   # Codex, OpenCode
  "$HOME/.gemini/skills"   # Antigravity CLI
)
for d in "${CLAUDE_DIRS[@]}"; do
  INSTRUCTION_TARGETS+=("$d/CLAUDE.md"); SKILL_DIRS+=("$d/skills")
done

build() {  # render the repo's config into $SRC
  REPO="$REPO" HUB="$HUB" DRY="$DRY" BACKUP="$BACKUP" python3 - <<'PY'
import json, os, shutil
from pathlib import Path
repo, hub, dry = Path(os.environ["REPO"]), Path(os.environ["HUB"]), os.environ["DRY"] == "1"
src, dst = repo / "config", hub / "config"
try:
    local = json.loads((hub / "local.json").read_text())
except (OSError, ValueError):
    local = {}
work = local.get("work") or {}
# the tag work's policy: tag_policies.work, or (as before) work.forbidden_harnesses; both add up, as in the server
forbidden = list(dict.fromkeys([*work.get("forbidden_harnesses", []),
                                *((local.get("tag_policies") or {}).get("work") or {}).get("forbidden_harnesses", [])]))
parts = [("GitHub orgs " + ", ".join(f"`{o}`" for o in work.get("github_orgs", []))) if work.get("github_orgs") else "",
         ("anything under " + ", ".join(f"`{p}`" for p in work.get("paths", []))) if work.get("paths") else ""]
home = str(Path.home())
values = {"{{REPO}}": str(repo).replace(home, "~", 1),
          "{{OPENCODE}}": (lambda o: (o.get("label") or o.get("default_provider") or "no default provider")
                           + (", metered" if o.get("metered") else ""))(local.get("opencode") or {}),
          "{{WORK_FORBIDDEN}}": ", ".join(f"`{h}`" for h in forbidden) or "none",
          "{{WORK_REPOS}}": ", ".join(x for x in parts if x) or "none configured on this machine: `work` in `~/agent-hub/local.json`"}
manifest = dst / ".built"
before = set(manifest.read_text().split("\n")) - {""} if manifest.exists() else set()
built = set()
for f in sorted(src.rglob("*")):
    rel = f.relative_to(src)
    if f.is_dir() or rel.parts[0] == "projects" or f.name == ".DS_Store":
        continue
    out = dst / rel
    built.add(str(rel))
    if f.suffix == ".md":
        text = f.read_text()
        for k, v in values.items():
            text = text.replace(k, v)
        if out.is_symlink():
            print(f"unlink  {out}"); dry or out.unlink()
        if out.exists() and out.read_text() == text:
            continue
        print(f"build   {out}")
        if not dry:
            out.parent.mkdir(parents=True, exist_ok=True)
            with open(out, "r+" if out.exists() else "w") as h:  # in place: keeps the inode (hard links)
                h.seek(0); h.write(text); h.truncate()
    else:
        if out.is_symlink() and Path(os.readlink(out)) == f:
            continue
        if out.exists() and not out.is_symlink():
            b = Path(os.environ["BACKUP"]) / "config" / rel
            print(f"backup  {out} -> {b}")
            if not dry:
                b.parent.mkdir(parents=True, exist_ok=True); shutil.move(str(out), b)
        elif out.is_symlink() and not dry:
            out.unlink()
        print(f"link    {out} -> {f}")
        if not dry:
            out.parent.mkdir(parents=True, exist_ok=True); out.symlink_to(f)
for rel in sorted(before - built):  # removed from the repository since the last build
    out = dst / rel
    if out.exists() or out.is_symlink():
        print(f"remove  {out}"); dry or out.unlink()
if not dry:
    manifest.write_text("\n".join(sorted(built)) + "\n")
PY
}

echo "== Local settings =="
NEW_LOCAL=0
if [[ ! -e "$HUB/local.json" ]]; then  # first install: start from the example, the user edits it
  run mkdir -p "$HUB"
  run cp "$REPO/local.example.json" "$HUB/local.json"
  echo "new     $HUB/local.json (from local.example.json)"
  NEW_LOCAL=1
elif ! python3 -c 'import json, sys; d = json.load(open(sys.argv[1])); assert isinstance(d, dict)' "$HUB/local.json" 2>/dev/null; then
  echo "error: $HUB/local.json is not a valid JSON object; fix it and run again" >&2  # the server refuses it too
  exit 1
else
  echo "ok      $HUB/local.json"
fi

echo "== Build $SRC from $REPO/config =="
build

echo "== Command =="
link "$REPO/bin" "$HUB/bin"                       # ~/agent-hub/bin/agent keeps working for agents and docs
link "$REPO/bin/agent" "$HOME/.local/bin/agent"   # `agent` on PATH (~/.local/bin is in PATH via ~/.zshrc)

echo "== Canvas renderer (config/canvas.json) =="  # a failed or offline download never stops the install
if (( DRY )); then echo "  [dry] download, verify and unpack the pinned renderer"
elif ! AGENT_HUB="$HUB" PYTHONPATH="$REPO/lib" python3 -c 'import sys; from agenthub.report import install_renderer; ok, m = install_renderer(); print(m); sys.exit(0 if ok else 1)'; then
  echo "warning: renderer not installed; Canvas reports say so until bin/install.sh runs again"
fi

echo "== Global instructions =="
for t in "${INSTRUCTION_TARGETS[@]}"; do link "$SRC/AGENTS.md" "$t"; done

echo "== Routing table (models.md from routing.json) =="
if table=$("$REPO/bin/agent" routing --markdown); then  # stderr (a local.json warning) stays out of models.md
  TABLE="$table" python3 - "$REPO/config/models.md" <<'PY'
import os, re, sys
p = sys.argv[1]; s = open(p).read()
new = re.sub(r"(<!-- routing:begin -->\n).*?(<!-- routing:end -->)", lambda m: m.group(1) + os.environ["TABLE"] + "\n" + m.group(2), s, flags=re.S)
if new != s:
    open(p, "w").write(new); print("updated models.md")
else:
    print("ok      models.md")
PY
else
  echo "routing.json problem (see above)"
fi
build  # models.md may have changed
# work-only skills are not given to Claude Code when it is forbidden in work repositories (local.json)
CLAUDE_EXCLUDED_SKILLS=""
if HUB="$HUB" python3 -c 'import json,os,sys; d=json.load(open(os.environ["HUB"]+"/local.json")); sys.exit(0 if "claude-code" in (d.get("work") or {}).get("forbidden_harnesses", []) + ((d.get("tag_policies") or {}).get("work") or {}).get("forbidden_harnesses", []) else 1)' 2>/dev/null; then
  CLAUDE_EXCLUDED_SKILLS="tracker"
fi
echo "== Skills =="
for f in "$SRC"/skills/*.md; do
  name="$(basename "$f" .md)"
  for dir in "${SKILL_DIRS[@]}"; do
    target="$dir/$name"
    if [[ " $CLAUDE_EXCLUDED_SKILLS " == *" $name "* && "$dir" == */.cloak/profiles/*/skills || " $CLAUDE_EXCLUDED_SKILLS " == *" $name "* && "$dir" == "$HOME/.claude/skills" ]]; then
      if [[ -L "$target/SKILL.md" ]]; then run rm "$target/SKILL.md"; run rmdir "$target" 2>/dev/null || true; echo "removed $target (work-only skill)"; fi
      continue
    fi
    if [[ -L "$target" ]]; then run rm "$target"            # old layout: whole folder was a symlink
    elif [[ -e "$target" && ! -d "$target" ]]; then backup "$target"; fi
    run mkdir -p "$target"
    if [[ "$dir" == "$HOME/.agents/skills" ]]; then
      [[ -f "$target/$OLD_MARKER" ]] && run rm "$target/$OLD_MARKER"
      [[ -f "$target/$MARKER" ]] || run touch "$target/$MARKER"
      hardlink "$f" "$target/SKILL.md"
    else
      link "$f" "$target/SKILL.md"
    fi
  done
done

echo "== Cleanup of stale links =="
stale() { echo "remove  $1"; run rm -rf "$1"; }
for dir in "${SKILL_DIRS[@]}" "$HOME/.claude/skills"; do
  [[ -d "$dir" ]] || continue
  for entry in "$dir"/*; do
    [[ -e "$entry" || -L "$entry" ]] || continue
    if points_into_src "$entry" && [[ ! -e "$entry" ]]; then stale "$entry"
    elif [[ -d "$entry" && ! -L "$entry" ]] && points_into_src "$entry/SKILL.md" && [[ ! -e "$entry/SKILL.md" ]]; then stale "$entry"
    fi
  done
done
# Copilot CLI is not managed by agent-hub any more: drop the link this script made there.
if points_into_src "$HOME/.copilot/copilot-instructions.md"; then stale "$HOME/.copilot/copilot-instructions.md"; fi
# Hard-linked skills whose source file was removed (recognised by the marker file).
for entry in "$HOME"/.agents/skills/*/; do
  entry="${entry%/}"; name="$(basename "$entry")"
  [[ -f "$entry/$MARKER" && ! -f "$SRC/skills/$name.md" ]] && stale "$entry"
done
for f in "$HOME/.claude/CLAUDE.md" "$HOME"/.config/opencode/commands/*.md; do
  if points_into_src "$f" && [[ ! -e "$f" ]]; then stale "$f"; fi
done
# ~/.claude is not read while cloak profiles exist: drop links this script made there.
if [[ "${CLAUDE_DIRS[0]}" != "$HOME/.claude" ]]; then
  for f in "$HOME/.claude/CLAUDE.md" "$HOME"/.claude/skills/*; do
    if points_into_src "$f"; then stale "$f"; fi
  done
fi

(( DRY )) && echo "(dry run, nothing changed)" || echo "done"
if (( NEW_LOCAL )); then
  echo
  echo "Next: edit $HUB/local.json — it holds example values. Set your work GitHub organisations and folders,"
  echo "the harnesses forbidden there (or []), and your OpenCode provider; remove what you do not use."
  echo "Then run bin/install.sh again so the guide and skills show your settings."
fi
