#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_SRC="${REPO_DIR}/plugin"
PLUGIN_DST="${HOME}/.config/omarchy/plugins/lucasmotareis.audio"
AGY_PLUGIN_SRC="${REPO_DIR}/mcp"
AGY_PLUGIN_DST="${HOME}/.gemini/config/plugins/karaoke-coach"
MUSIC_DIR="$(xdg-user-dir MUSIC 2>/dev/null || echo "${HOME}/Music")"
KARAOKE_DIR="${MUSIC_DIR}/Karaoke"

echo "1. Criando pastas dedicadas em ${KARAOKE_DIR}..."
mkdir -p "${KARAOKE_DIR}/Originais" "${KARAOKE_DIR}/Voz-guia" "${KARAOKE_DIR}/Gravacoes" "${KARAOKE_DIR}/Perfis"

echo "2. Instalando plugin do Omarchy em ${PLUGIN_DST}..."
mkdir -p "${PLUGIN_DST}"
cp -a "${PLUGIN_SRC}/." "${PLUGIN_DST}/"
rm -rf "${PLUGIN_DST}/__pycache__"

echo "3. Instalando plugin MCP karaoke-coach do Antigravity em ${AGY_PLUGIN_DST}..."
mkdir -p "${AGY_PLUGIN_DST}"
cp -a "${AGY_PLUGIN_SRC}/." "${AGY_PLUGIN_DST}/"
chmod +x "${AGY_PLUGIN_DST}/karaoke_mcp.py"
cat > "${AGY_PLUGIN_DST}/mcp_config.json" <<EOF
{
  "mcpServers": {
    "karaoke-coach": {
      "command": "/usr/bin/python3",
      "args": ["-B", "${AGY_PLUGIN_DST}/karaoke_mcp.py"],
      "env": {
        "KARAOKE_PLUGIN_DIR": "${PLUGIN_DST}"
      }
    }
  }
}
EOF

echo
echo "Pronto! Instalado com sucesso:"
echo "  - Plugin Omarchy:     ${PLUGIN_DST}"
echo "  - Plugin Antigravity: ${AGY_PLUGIN_DST} (MCP karaoke-coach + skill)"
echo "  - Originais (yt-dlp): ${KARAOKE_DIR}/Originais"
echo "  - Voz-guia + Melodia: ${KARAOKE_DIR}/Voz-guia"
echo "  - Perfis vocais:      ${KARAOKE_DIR}/Perfis"
echo
echo "Reinicie a barra/shell do Omarchy para carregar a nova UI de Perfis."
echo "No Antigravity, inicie uma nova conversa (ou recarregue plugins) para ativar o MCP karaoke-coach."
