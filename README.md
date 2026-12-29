# Karaoke Omarchy Plugin (`lucasmotareis.audio`)

Plugin de áudio personalizado para o **Omarchy (Quickshell / PipeWire)** focado em sessões de karaokê pelo YouTube com retorno de baixa latência, voz-guia sincronizada no fone Bluetooth, separação acelerada em GPU AMD (ROCm/MIGraphX) e gravação + mixagem da voz cantada em MP3.

## Funcionalidades

- **Retorno de microfone de baixa latência (`Karaokê LINE`)**: envia o microfone USB (Fifine) para a saída de linha (caixa de som) via PipeWire `module-loopback` (`256/48000`).
- **Voz-guia no fone Bluetooth com auto-sincronização**:
  - Reproduz o vídeo de karaokê do YouTube na caixa de som e a voz-guia no fone Bluetooth em sessões Chromium/PipeWire isoladas.
  - Alinhamento automático multi-estágio (cromagrama + curva Viterbi + correlação global de *onsets* para músicas de acordes repetitivos como *Arctic Monkeys — 505*), com ajuste de compensação de latência Bluetooth salvo por fone.
- **Preparação rápida em GPU AMD (`ROCm / MIGraphX`) com saída dupla**:
  - Baixa o MP3 original com `yt-dlp` em `~/Music/Karaoke/Originais/`.
  - Separa **`Voz-guia.flac`** e **`Instrumental.flac`** na mesma passagem usando `UVR_MDXNET_KARA_2.onnx` via `MIGraphXExecutionProvider` (com cache compilado `.mxr`, verificação automática de layout e fallback automático para CPU multi-worker).
- **Gravação sincronizada da voz cantada + Revisão e Exportação MP3**:
  - Captura limpa em 3 canais no mesmo relógio PipeWire (`FL, FR` da melodia do YouTube sem o retorno do microfone + `FC` do microfone Fifine).
  - Detecção automática de latência acústica/USB da sala em ms.
  - Janela de revisão (`KaraokeRecordingWindow.qml`) para ouvir em **Voz + Melodia**, **Só minha voz** (*a capella*) ou **Com voz-guia**, alternar entre a melodia do YouTube e o **Instrumental original** (quando compatível), ajustar volumes/latência e exportar em **MP3** (`~/Music/Karaoke/Gravacoes/`).

## Estrutura de pastas criada

```text
~/Music/Karaoke/
├── Originais/   # MP3s baixados pelo yt-dlp
├── Voz-guia/    # Stems pareados (- Voz-guia.flac e - Instrumental.flac)
└── Gravacoes/   # Mixagens finais exportadas em MP3
```

## Requisitos (Arch Linux / Omarchy)

- `pipewire`, `pipewire-pulse`, `ffmpeg`, `mpv`, `yt-dlp`, `chromium`, `python`
- Para aceleração por GPU AMD (ex.: Radeon RX 6750 XT / ROCm):
  ```bash
  sudo pacman -S --needed migraphx python-onnxruntime-opt-rocm
  ```

## Instalação

```bash
chmod +x install.sh
./install.sh
```

## Testes

```bash
python3 -B tests/test_karaoke.py
```
