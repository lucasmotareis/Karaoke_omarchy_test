# Karaoke Omarchy Plugin (`lucasmotareis.audio`) + MCP `karaoke-coach`

Plugin de áudio personalizado para o **Omarchy (Quickshell / PipeWire)** focado em sessões de karaokê pelo YouTube com retorno de baixa latência, voz-guia sincronizada no fone Bluetooth, separação acelerada em GPU AMD (ROCm/MIGraphX), gravação + mixagem em MP3, **perfis vocais por pessoa** (`Lucas`, `Esther`, `Kamilla`…) e um **servidor MCP + Skill para o Antigravity**.

## Funcionalidades

- **Retorno de microfone de baixa latência (`Karaokê LINE` e `Karaokê Fone`)**: envia o microfone USB (Fifine) para a saída de linha (caixa de som) ou direto para o fone com fio conectado no P2 do próprio Fifine via PipeWire `module-loopback` (`256/48000`, ~5 ms de latência, sem depender da voz-guia).
- **Voz-guia no fone Bluetooth com auto-sincronização**:
  - Reproduz o vídeo de karaokê do YouTube na caixa de som e a voz-guia no fone Bluetooth em sessões Chromium/PipeWire isoladas.
  - Alinhamento automático multi-estágio (cromagrama + curva Viterbi + correlação global de *onsets* para músicas de acordes repetitivos como *Arctic Monkeys — 505*), com compensação Bluetooth salva por fone.
- **Preparação rápida em GPU AMD (`ROCm / MIGraphX`) com saída dupla**:
  - Baixa o MP3 original com `yt-dlp` em `~/Music/Karaoke/Originais/`.
  - Separa **`Voz-guia.flac`** e **`Instrumental.flac`** na mesma passagem usando `UVR_MDXNET_KARA_2.onnx` via `MIGraphXExecutionProvider` (com cache compilado `.mxr`, verificação automática de layout e fallback para CPU multi-worker).
- **Gravação sincronizada da voz cantada + Revisão e Exportação MP3**:
  - Captura limpa em 3 canais no mesmo relógio PipeWire (`FL, FR` da melodia do YouTube sem o retorno do microfone + `FC` do microfone Fifine) + detecção automática de latência da sala em ms.
  - Janela de revisão (`KaraokeRecordingWindow.qml`) para ouvir em **Voz + Melodia**, **Só minha voz** ou **Com voz-guia**, ver o feedback DSP da música na hora e exportar em **MP3**.
- **Perfis vocais + Teste vocal guiado + Feedback offline (`KaraokeProfileWindow.qml`)**:
  - Crie perfis individuais (`Lucas`, `Esther`, `Kamilla`…) direto na janela **Voz-guia**.
  - **Teste vocal guiado em 3 passos (~35 s)** para quem ainda não gravou nenhuma música: mede ao vivo o tom natural (*casa da voz*), a nota mais grave confortável e a nota mais aguda confortável (com filtro de estabilidade de 0,5 s, barra visual `C2–C6` e nota de referência sintetizada opcional), liberando classificação vocal inicial e recomendações do catálogo na hora.
  - Motor DSP local (`karaoke_coach.py`, `C2–C6`) calcula pontuação nota-a-nota comparando com a `Voz-guia.flac` (com detecção automática de oitava), estima extensão, zona de ouro e classificação vocal cumulativa, e sugere músicas de um catálogo curado (PT/EN).
- **Servidor MCP `karaoke-coach` + Skill para o Antigravity (`mcp/`)**:
  - Servidor MCP Stdio JSON-RPC 2.0 puro em Python (zero dependências externas extras).
  - Expõe `list_profiles`, `create_profile`, `get_profile`, `list_recordings`, `analyze_recording`, `prepare_listen_clips` e `save_feedback`.
  - Permite pedir ao Antigravity *"Analisa a última música da Esther e atualiza o perfil dela"* — o agente ouve os clipes limpos, dá feedback qualitativo e salva de volta no `profile.json`, aparecendo automaticamente na janela **Perfil vocal** do Omarchy.

## Estrutura de pastas criada

```text
~/Music/Karaoke/
├── Originais/                     # MP3s baixados pelo yt-dlp (compartilhado)
├── Voz-guia/                      # Stems - Voz-guia.flac e - Instrumental.flac (compartilhado)
└── Perfis/
    └── <Nome>/
        ├── profile.json           # Mapa vocal cumulativo + recomendações + feedback IA
        ├── Gravacoes/             # MP3s salvos da pessoa
        ├── Vozes/                 # voice.flac limpo para reanálise e escuta via MCP
        └── Analises/              # JSON detalhado por música cantada
```

## Requisitos (Arch Linux / Omarchy)

- `pipewire`, `pipewire-pulse`, `ffmpeg`, `mpv`, `yt-dlp`, `chromium`, `python`, `python-numpy`, `python-scipy`
- Para aceleração por GPU AMD (ex.: Radeon RX 6750 XT / ROCm):
  ```bash
  sudo pacman -S --needed migraphx python-onnxruntime-opt-rocm
  ```

## Instalação

```bash
chmod +x install.sh
./install.sh
```

O script instala:
1. O plugin de áudio no Omarchy (`~/.config/omarchy/plugins/lucasmotareis.audio/`)
2. O plugin MCP `karaoke-coach` no Antigravity (`~/.gemini/config/plugins/karaoke-coach/`)
3. As pastas em `~/Music/Karaoke/`

## Testes

```bash
python3 -B tests/test_karaoke.py
```
