#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_SRC="${REPO_DIR}/plugin"
PLUGIN_DST="${HOME}/.config/omarchy/plugins/lucasmotareis.audio"
MUSIC_DIR="$(xdg-user-dir MUSIC 2>/dev/null || echo "${HOME}/Music")"
KARAOKE_DIR="${MUSIC_DIR}/Karaoke"

echo "1. Criando pastas dedicadas em ${KARAOKE_DIR}..."
mkdir -p "${KARAOKE_DIR}/Originais" "${KARAOKE_DIR}/Voz-guia" "${KARAOKE_DIR}/Gravacoes"

echo "2. Instalando plugin em ${PLUGIN_DST}..."
mkdir -p "${PLUGIN_DST}"
cp -a "${PLUGIN_SRC}/." "${PLUGIN_DST}/"
rm -rf "${PLUGIN_DST}/__pycache__"

echo "Pronto! Plugin instalado e pastas criadas:"
echo "  - Originais (yt-dlp): ${KARAOKE_DIR}/Originais"
echo "  - Voz-guia + Melodia: ${KARAOKE_DIR}/Voz-guia"
echo "  - Gravações MP3:      ${KARAOKE_DIR}/Gravacoes"
