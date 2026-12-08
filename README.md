# YearRecap v2 — Tu año en video 🎬

Genera automáticamente un video conmemorativo de todo tu año a partir de tus fotos y videos (JPG, PNG, HEIC, WebP, GIF, MP4, MOV, MKV), ordenado cronológicamente por mes, con música sincronizada y una interfaz web para revisar y afinar recuerdos.

---

## Novedades en v2

- **Multi-año aislado (`recaps/<año>/`)**: cada año vive en su propia carpeta con su `input/`, `audio/`, `cache/`, `output/` y `config.json`, sin mezclar ni sobreescribir años anteriores.
- **Mucho más rápido y mejor calidad**:
  - Procesamiento en **un solo pase** por clip (se acabaron las 4–5 re-codificaciones en cadena).
  - **Render paralelo** con múltiples workers (`--workers`).
  - **Concatenación instantánea sin pérdida (`-c copy`)** para videos mensuales y el video anual.
  - **Aceleración por GPU en Linux y Windows** (`NVENC`, `VAAPI`, `QSV`, `AMF`) con detección automática y fallback seguro a CPU (`libx264`).
- **Estética renovada**:
  - **Fondo difuminado (blur)** para fotos y videos verticales en lugar de barras negras (configurable a `black`).
  - **Ken Burns suavizado** con oversampling (1.5x) y curva real `ease_in_out`.
  - **Intro y Outro del año** con estadísticas opcionales (`X días · Y recuerdos`) y separadores de mes con degradado oscuro.
- **Audio inteligente**:
  - Conserva opcionalmente el **audio original de tus videos** y aplica **ducking automático (`sidechaincompress`)** para bajar suavemente la música cuando alguien habla o se ríe en un video.
  - Alinea automáticamente la música con la Intro y el Outro, y maneja meses vacíos o canciones más cortas (loop automático).
- **Escaneo incremental seguro**: preserva siempre tus cambios manuales de fecha, orden, exclusiones y tiempos de inicio aunque agregues o borres archivos.
- **Validador Web mejorado**: modo oscuro, estadísticas en vivo, calendario anual clickeable, filtro de fechas dudosas (`file_mtime`), botón para **excluir/restaurar** clips sin borrarlos del disco, rotación EXIF en previews `.heic`, y selector del **segundo exacto** en videos (`⏱ Usar actual`).

---

## Instalación (Linux / Windows)

1. **Instala FFmpeg**:
   - Ubuntu / Debian: `sudo apt update && sudo apt install ffmpeg`
   - Arch Linux: `sudo pacman -S ffmpeg`
   - Windows: `winget install Gyan.FFmpeg`

2. **Crea tu entorno virtual e instala dependencias**:
   ```bash
   python3 -m venv venv
   source venv/bin/activate      # En Windows: .\venv\Scripts\activate
   pip install -r requirements.txt
   ```

3. **Verifica tu entorno (GPU, FFmpeg, fuentes, yt-dlp)**:
   ```bash
   python recap.py doctor
   ```

---

## Modo Wizard Web — YearRecap Studio (Recomendado) 🖥️

No necesitas recordar comandos de terminal. Lanza el Wizard completo en tu navegador con:

```bash
python recap.py ui --year 2026
```

*(Si quieres usarlo desde tu celular o laptop en la misma red Wi-Fi de casa, lánzalo en tu PC Linux con protección por clave:)*
```bash
python recap.py ui --year 2026 --host 0.0.0.0 --pin TU_CLAVE
```

El Wizard te guía en **5 pasos**:
1. **Importar y Escanear**: importa tu `.zip` del álbum de Google Fotos directo desde `~/Descargas` (en streaming para ZIPs de varios GB, leyendo metadatos `.json` de Google Takeout y omitiendo duplicados exactos por SHA-256) o arrastra fotos de WhatsApp / sueltas.
2. **Curar y Validar**: calendario interactivo, filtro por origen (`google_fotos`, `whatsapp`, `sueltas`) y fechas dudosas, drag & drop, excluir clips y elegir el segundo exacto de cada video (`⏱ Usar actual`).
3. **Estilo y Ajustes**: edita `config.json` visualmente con vista previa en vivo de tu Intro, separadores de mes y Outro.
4. **Generar Video**: renderiza todo el año o solo meses marcados con progreso en vivo (SSE), botón cancelar y reproductor embebido.
5. **Música y Final**: pega tus 12 URLs de YouTube (o sube MP3s locales), descarga con `yt-dlp`, ajusta el ducking y descarga tu video final.

### Acceso directo con doble clic en Linux (`.desktop`)
Puedes crear `~/.local/share/applications/yearrecap.desktop`:
```ini
[Desktop Entry]
Name=YearRecap Studio
Comment=Generador de video conmemorativo anual
Exec=/ruta/a/tu/yearrecap/venv/bin/python /ruta/a/tu/yearrecap/recap.py ui
Path=/ruta/a/tu/yearrecap
Terminal=true
Type=Application
Categories=AudioVideo;Video;
```

---

## Flujo por CLI paso a paso (ejemplo 2026)

### 1. Inicializa el workspace del año
```bash
python recap.py init --year 2026
```
Esto crea `recaps/2026/` con:
- `input/` → copia aquí todas tus fotos y videos de 2026 (soporta subcarpetas).
- `audio/` → guarda aquí tus canciones `01.mp3` .. `12.mp3` (o usa `urls.txt`).
- `config.json` → personaliza duraciones, textos de intro/outro, fondo `blur`/`black`, modo de audio, etc.

### 2. Escanea tus recuerdos
```bash
python recap.py scan --year 2026
```
Genera `media_assignment.json`, el calendario visual `report_visual.txt` y `report_detailed.csv`.
Si agregas más fotos después, puedes volver a correr `scan` sin miedo: **nunca sobreescribe** tus ajustes manuales.

### 3. Revisa y afina en el Validador Web
```bash
python recap.py validate --year 2026
```
Abre `http://127.0.0.1:5000`. Si lo expones en tu red local con `--host 0.0.0.0`, agrega `--pin TU_CLAVE` para proteger el acceso con contraseña.
Al darle **Guardar Cambios**, solo se invalidan los meses que realmente modificaste.

### 4. Genera el video
```bash
# Generar todo (o reanudar donde se quedó)
python recap.py build --year 2026

# Regenerar solo meses específicos (ej. Julio y Noviembre)
python recap.py build --year 2026 --months 7 11

# Forzar CPU o GPU específica en Linux
python recap.py build --year 2026 --encoder nvenc   # o vaapi / cpu
```

### 5. Descarga y mezcla la música mensual
Agrega hasta 12 URLs de YouTube (Enero a Diciembre) en `recaps/2026/urls.txt` y ejecuta:
```bash
python recap.py download-audio --year 2026
python recap.py audio --year 2026
```
Modos de `--mix`:
- `music_only` *(default)*: solo música de fondo (ideal para clips cortos de ~1.25 s).
- `duck`: la música baja automáticamente cuando un clip de video tiene audio real (requiere activar `preserve_video_audio`).
- `blend`: mezcla ambos audios a volumen constante.

### Todo en un solo comando
```bash
python recap.py run --year 2026
```

---

## Personalización (`recaps/2026/config.json`)

Al correr `init`, se genera `recaps/2026/config.json` con todos los parámetros ajustables:
- `background_mode`: `"blur"` o `"black"`
- `ken_burns_enabled`, `ken_burns_zoom_min`, `ken_burns_zoom_max`, `ken_burns_easing` (`"ease_in_out"` o `"linear"`)
- `photo_duration` (`0.8`), `video_duration` (`1.25`), `gif_max_duration` (`1.25`), `month_separator_duration` (`1.0`), `fade_duration` (`0.3`)
- `intro_enabled`, `intro_title`, `intro_subtitle`, `outro_enabled`, `outro_title`, `outro_subtitle`
- `preserve_video_audio`, `audio_mix_mode` (`"duck"` | `"blend"` | `"music_only"`), `music_volume`, `video_audio_volume`
- `video_encoder` (`"auto"` | `"cpu"` | `"nvenc"` | `"vaapi"` | `"qsv"` | `"amf"`), `max_workers`

Cualquier cambio visual invalida automáticamente el caché necesario en la siguiente corrida.

---

## Tests

```bash
pytest -v
```

*(Los scripts históricos de v1 del 2025 se conservan archivados en `attico/`.)*
