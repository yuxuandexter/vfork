#!/usr/bin/env bash
# Wire the vfork MCP server and optional pstack skills into Antigravity
# and/or Claude Code. Idempotent; supports --dry-run and --status.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

PROJECT="hao-ai-lab-trc"
LOCATION="global"
CLIENT="both"
INSTALL_SKILLS=0
DRY_RUN=0
SHOW_STATUS=0
CMD_OVERRIDE=""

ANTIGRAVITY_MCP_CONFIG="${ANTIGRAVITY_MCP_CONFIG:-${HOME}/.gemini/config/mcp_config.json}"
ANTIGRAVITY_SKILLS_DIR="${ANTIGRAVITY_SKILLS_DIR:-${HOME}/.gemini/antigravity/skills}"
CLAUDE_SKILLS_DIR="${CLAUDE_SKILLS_DIR:-${HOME}/.claude/skills}"

usage() {
	cat <<'EOF'
Usage: scripts/install.sh [options]

Options:
  --project <gcp-project>      GCP project for Vertex AI (default: hao-ai-lab-trc)
  --location <loc>             Vertex AI location (default: global)
  --client <target>            Target client: antigravity | claude | both (default: both)
  --skills                     Symlink skills/* into client skill directories
  --command <path>             Override path to vfork-mcp executable
  --dry-run                    Print exact JSON/commands/symlinks without modifying disk
  --status                     Show current MCP and skill wiring, then exit
  -h, --help                   Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
	case "$1" in
		--project)
			[ "$#" -ge 2 ] || { echo "error: --project requires a value" >&2; exit 2; }
			PROJECT="$2"
			shift 2
			;;
		--location)
			[ "$#" -ge 2 ] || { echo "error: --location requires a value" >&2; exit 2; }
			LOCATION="$2"
			shift 2
			;;
		--client)
			[ "$#" -ge 2 ] || { echo "error: --client requires a value" >&2; exit 2; }
			CLIENT="$2"
			shift 2
			;;
		--command)
			[ "$#" -ge 2 ] || { echo "error: --command requires a value" >&2; exit 2; }
			CMD_OVERRIDE="$2"
			shift 2
			;;
		--skills)
			INSTALL_SKILLS=1
			shift
			;;
		--dry-run)
			DRY_RUN=1
			shift
			;;
		--status)
			SHOW_STATUS=1
			shift
			;;
		-h|--help)
			usage
			exit 0
			;;
		*)
			echo "error: unknown option: $1" >&2
			usage >&2
			exit 2
			;;
	esac
done

case "${CLIENT}" in
	antigravity|claude|both) ;;
	*)
		echo "error: --client must be one of: antigravity, claude, both (got '${CLIENT}')" >&2
		exit 2
		;;
esac

resolve_server_cmd() {
	SERVER_CMD=""
	SERVER_ARGS=()
	SERVER_FOUND=1

	if [ -n "${CMD_OVERRIDE}" ]; then
		SERVER_CMD="${CMD_OVERRIDE}"
		SERVER_ARGS=("--project" "${PROJECT}" "--location" "${LOCATION}")
		if [ ! -x "${SERVER_CMD}" ] && ! command -v "${SERVER_CMD}" >/dev/null 2>&1; then
			SERVER_FOUND=0
		fi
		return
	fi

	if [ -x "${REPO_ROOT}/.venv/bin/vfork-mcp" ]; then
		SERVER_CMD="${REPO_ROOT}/.venv/bin/vfork-mcp"
		SERVER_ARGS=("--project" "${PROJECT}" "--location" "${LOCATION}")
	elif command -v vfork-mcp >/dev/null 2>&1; then
		SERVER_CMD="$(command -v vfork-mcp)"
		SERVER_ARGS=("--project" "${PROJECT}" "--location" "${LOCATION}")
	elif [ -x "${REPO_ROOT}/.venv/bin/python" ]; then
		SERVER_CMD="${REPO_ROOT}/.venv/bin/python"
		SERVER_ARGS=("-m" "vfork.server" "--project" "${PROJECT}" "--location" "${LOCATION}")
	else
		SERVER_CMD="${REPO_ROOT}/.venv/bin/vfork-mcp"
		SERVER_ARGS=("--project" "${PROJECT}" "--location" "${LOCATION}")
		SERVER_FOUND=0
	fi
}

show_status() {
	resolve_server_cmd
	echo "=== vfork status ==="
	echo "Repo root: ${REPO_ROOT}"
	if [ "${SERVER_FOUND}" -eq 1 ]; then
		echo "Server executable: ${SERVER_CMD} (found)"
	else
		echo "Server executable: ${SERVER_CMD} (NOT installed yet; run 'python3 -m venv .venv && .venv/bin/pip install -e .')"
	fi

	echo ""
	echo "[Antigravity MCP] ${ANTIGRAVITY_MCP_CONFIG}"
	VFORK_CFG_PATH="${ANTIGRAVITY_MCP_CONFIG}" python3 - <<'PY'
import json, os, sys
path = os.environ["VFORK_CFG_PATH"]
if not os.path.exists(path):
    print("  status: config file does not exist")
    sys.exit(0)
raw = open(path, encoding="utf-8").read().strip()
if not raw:
    print("  status: config file is empty")
    sys.exit(0)
try:
    data = json.loads(raw)
except json.JSONDecodeError as exc:
    print(f"  status: invalid JSON ({exc})")
    sys.exit(0)
entry = (data.get("mcpServers") or {}).get("vfork")
if entry is None:
    print("  status: vfork not configured")
else:
    print("  status: configured")
    print("  entry: " + json.dumps(entry, indent=2).replace("\n", "\n  "))
PY

	echo ""
	echo "[Claude Code MCP]"
	if command -v claude >/dev/null 2>&1; then
		if claude mcp get vfork >/dev/null 2>&1; then
			echo "  status: configured"
			claude mcp get vfork 2>/dev/null | sed 's/^/  /'
		else
			echo "  status: vfork not configured in Claude Code"
		fi
	else
		echo "  status: 'claude' CLI not found on PATH"
	fi

	echo ""
	echo "[Skills symlinks]"
	local target_dir label linked total
	total=0
	for d in "${REPO_ROOT}"/skills/*/; do
		[ -f "${d}SKILL.md" ] && total=$((total + 1))
	done
	for pair in "Antigravity:${ANTIGRAVITY_SKILLS_DIR}" "Claude Code:${CLAUDE_SKILLS_DIR}"; do
		label="${pair%%:*}"
		target_dir="${pair#*:}"
		linked=0
		if [ -d "${target_dir}" ]; then
			for d in "${REPO_ROOT}"/skills/*/; do
				[ -f "${d}SKILL.md" ] || continue
				name="$(basename "${d}")"
				if [ -L "${target_dir}/${name}" ]; then
					linked=$((linked + 1))
				fi
			done
		fi
		echo "  ${label} (${target_dir}): ${linked}/${total} skills linked"
	done

	echo ""
	echo "[GCP ADC]"
	adc_file="${GOOGLE_APPLICATION_CREDENTIALS:-${HOME}/.config/gcloud/application_default_credentials.json}"
	if [ -f "${adc_file}" ]; then
		echo "  credentials: ${adc_file} (present)"
	else
		echo "  credentials: missing (run 'gcloud auth application-default login')"
	fi
}

configure_antigravity() {
	local args_json
	args_json="$(python3 -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "${SERVER_ARGS[@]}")"

	VFORK_CFG_PATH="${ANTIGRAVITY_MCP_CONFIG}" \
	VFORK_CMD="${SERVER_CMD}" \
	VFORK_ARGS_JSON="${args_json}" \
	VFORK_PROJECT="${PROJECT}" \
	VFORK_LOCATION="${LOCATION}" \
	VFORK_DRY_RUN="${DRY_RUN}" \
	python3 - <<'PY'
import json
import os
import tempfile
from pathlib import Path

cfg_path = Path(os.environ["VFORK_CFG_PATH"])
cmd = os.environ["VFORK_CMD"]
args = json.loads(os.environ["VFORK_ARGS_JSON"])
project = os.environ["VFORK_PROJECT"]
location = os.environ["VFORK_LOCATION"]
dry_run = os.environ["VFORK_DRY_RUN"] == "1"

data = {}
if cfg_path.exists():
    raw = cfg_path.read_text(encoding="utf-8").strip()
    if raw:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise SystemExit(f"error: {cfg_path} root must be a JSON object")

servers = data.setdefault("mcpServers", {})
if not isinstance(servers, dict):
    raise SystemExit(f"error: 'mcpServers' in {cfg_path} must be a JSON object")

servers["vfork"] = {
    "command": cmd,
    "args": args,
    "env": {
        "GOOGLE_CLOUD_PROJECT": project,
        "GOOGLE_CLOUD_QUOTA_PROJECT": project,
        "GOOGLE_CLOUD_LOCATION": location,
        "GOOGLE_GENAI_USE_VERTEXAI": "true",
    },
}

rendered = json.dumps(data, indent=2) + "\n"

if dry_run:
    print(f"[dry-run] Would merge into {cfg_path}:")
    print(rendered, end="")
else:
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mcp_config.", suffix=".tmp", dir=str(cfg_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
        os.replace(tmp_name, cfg_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    print(f"[antigravity] Updated {cfg_path} (preserved {len(servers) - 1} other server(s)).")
PY
}

configure_claude() {
	local payload_json
	payload_json="$(
		VFORK_CMD="${SERVER_CMD}" \
		VFORK_PROJECT="${PROJECT}" \
		VFORK_LOCATION="${LOCATION}" \
		python3 -c '
import json, os, sys
print(json.dumps({
    "type": "stdio",
    "command": os.environ["VFORK_CMD"],
    "args": sys.argv[1:],
    "env": {
        "GOOGLE_CLOUD_PROJECT": os.environ["VFORK_PROJECT"],
        "GOOGLE_CLOUD_QUOTA_PROJECT": os.environ["VFORK_PROJECT"],
        "GOOGLE_CLOUD_LOCATION": os.environ["VFORK_LOCATION"],
        "GOOGLE_GENAI_USE_VERTEXAI": "true",
    },
}))
' "${SERVER_ARGS[@]}"
	)"

	local cmd_parts=(claude mcp add-json -s user vfork "${payload_json}")

	if [ "${DRY_RUN}" -eq 1 ]; then
		echo "[dry-run] Would run for Claude Code:"
		printf '  '
		printf '%q ' "${cmd_parts[@]}"
		printf '\n'
		return
	fi

	if ! command -v claude >/dev/null 2>&1; then
		echo "[claude] 'claude' CLI not found on PATH. Run this once Claude Code is installed:"
		printf '  '
		printf '%q ' "${cmd_parts[@]}"
		printf '\n'
		return
	fi

	claude mcp remove -s user vfork >/dev/null 2>&1 || true
	"${cmd_parts[@]}"
	echo "[claude] Registered vfork MCP server (user scope)."
}

symlink_skills_to() {
	local label="$1"
	local dest_dir="$2"
	local created=0 updated=0 unchanged=0 skipped=0

	if [ "${DRY_RUN}" -eq 0 ]; then
		mkdir -p "${dest_dir}"
	else
		echo "[dry-run] Would symlink skills into ${dest_dir} (${label}):"
	fi

	for skill_dir in "${REPO_ROOT}"/skills/*/; do
		[ -f "${skill_dir}SKILL.md" ] || continue
		local src="${skill_dir%/}"
		local name
		name="$(basename "${src}")"
		local dst="${dest_dir}/${name}"

		if [ -L "${dst}" ]; then
			local existing
			existing="$(readlink "${dst}")"
			if [ "${existing}" = "${src}" ]; then
				unchanged=$((unchanged + 1))
				continue
			fi
			if [ "${DRY_RUN}" -eq 1 ]; then
				echo "  update: ${dst} -> ${src} (was ${existing})"
			else
				ln -sfn "${src}" "${dst}"
			fi
			updated=$((updated + 1))
		elif [ -e "${dst}" ]; then
			echo "  warn: skipping ${dst} (existing non-symlink path; remove manually to link)" >&2
			skipped=$((skipped + 1))
		else
			if [ "${DRY_RUN}" -eq 1 ]; then
				echo "  link: ${dst} -> ${src}"
			else
				ln -s "${src}" "${dst}"
			fi
			created=$((created + 1))
		fi
	done

	if [ "${DRY_RUN}" -eq 1 ]; then
		echo "  summary: ${created} new, ${updated} updated, ${unchanged} unchanged, ${skipped} skipped"
	else
		echo "[skills:${label}] Linked into ${dest_dir}: ${created} new, ${updated} updated, ${unchanged} unchanged, ${skipped} skipped."
	fi
}

if [ "${SHOW_STATUS}" -eq 1 ]; then
	show_status
	exit 0
fi

# Work around Python 3.13 + macOS skipping UF_HIDDEN editable .pth files generated by hatchling.
if [ "${DRY_RUN}" -eq 0 ] && command -v chflags >/dev/null 2>&1 && [ -d "${REPO_ROOT}/.venv" ]; then
	chflags nohidden "${REPO_ROOT}"/.venv/lib/python*/site-packages/*.pth 2>/dev/null || true
fi

resolve_server_cmd
if [ "${SERVER_FOUND}" -eq 0 ]; then
	echo "warn: ${SERVER_CMD} does not exist yet. Run 'python3 -m venv .venv && .venv/bin/pip install -e .' before starting the MCP client." >&2
fi

if [ "${CLIENT}" = "antigravity" ] || [ "${CLIENT}" = "both" ]; then
	configure_antigravity
fi

if [ "${CLIENT}" = "claude" ] || [ "${CLIENT}" = "both" ]; then
	configure_claude
fi

if [ "${INSTALL_SKILLS}" -eq 1 ]; then
	if [ "${CLIENT}" = "antigravity" ] || [ "${CLIENT}" = "both" ]; then
		symlink_skills_to "antigravity" "${ANTIGRAVITY_SKILLS_DIR}"
	fi
	if [ "${CLIENT}" = "claude" ] || [ "${CLIENT}" = "both" ]; then
		symlink_skills_to "claude" "${CLAUDE_SKILLS_DIR}"
	fi
fi
