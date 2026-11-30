import os, re, statistics
from pathlib import Path

base = Path(os.environ.get("APPDATA", "")) / "MusicLibraryManager"
perf_p = base / "performance.log"
crash_p = base / "crash.log"
lines = perf_p.read_text(encoding="utf-8", errors="replace").splitlines() if perf_p.is_file() else []

# Pegar apenas a ultima sessao (a partir do penultimo ou ultimo APP_START)
starts = [i for i, l in enumerate(lines) if "APP_START" in l]
cut = starts[-2] if len(starts) >= 2 else (starts[-1] if starts else 0)
recent = lines[cut:]

api_vals, dl_vals, tag_vals, mbps_vals = [], [], [], []
slow_tracks, jobs, matches, scans, lyrics, ui_sw = [], [], [], [], [], []
for l in recent:
    if "TRACK_OK" in l or "TRACK_SLOW" in l:
        m_api = re.search(r"api_ms=(\d+)", l)
        m_dl = re.search(r"dl_ms=(\d+)", l)
        m_tag = re.search(r"tag_ms=(\d+)", l)
        m_spd = re.search(r"mbps=([\d.]+)", l)
        if m_api and int(m_api.group(1)) > 0: api_vals.append(int(m_api.group(1)))
        if m_dl: dl_vals.append(int(m_dl.group(1)))
        if m_tag: tag_vals.append(int(m_tag.group(1)))
        if m_spd and float(m_spd.group(1)) > 0: mbps_vals.append(float(m_spd.group(1)))
        if "TRACK_SLOW" in l: slow_tracks.append(l)
    elif "JOB_START" in l or "JOB_DONE" in l or "JOB_ERR" in l: jobs.append(l)
    elif "MATCH_DONE" in l: matches.append(l)
    elif "LIB_SCAN" in l: scans.append(l)
    elif "LYRICS_LOAD" in l: lyrics.append(l)
    elif "UI_SWITCH" in l:
        m_ms = re.search(r"ms=(\d+)", l)
        if m_ms: ui_sw.append(int(m_ms.group(1)))

out = ["=== RESUMO COMPACTO DE PERFORMANCE (ULTIMAS SESSOES) ==="]
out.append(f"Faixas processadas na sessao: {len(api_vals)} | Lentas (>5s): {len(slow_tracks)}")
if api_vals:
    out.append(f"API TIDAL (api_ms) : mediana={int(statistics.median(api_vals))}ms | media={int(statistics.mean(api_vals))}ms | max={max(api_vals)}ms")
if dl_vals:
    out.append(f"Download (dl_ms)   : mediana={int(statistics.median(dl_vals))}ms | media={int(statistics.mean(dl_vals))}ms | max={max(dl_vals)}ms")
if mbps_vals:
    out.append(f"Velocidade (Mbps)  : mediana={statistics.median(mbps_vals):.1f} Mbps | media={statistics.mean(mbps_vals):.1f} Mbps | pico={max(mbps_vals):.1f} Mbps")
if ui_sw:
    out.append(f"Troca de Abas (UI) : media={statistics.mean(ui_sw):.1f}ms | max={max(ui_sw)}ms ({len(ui_sw)} trocas)")
out.append("\n--- Jobs e Conversoes Spotify (MATCH_DONE / JOB_DONE) ---")
out.extend((matches + jobs)[-12:])
out.append("\n--- Ultimos Scans de Biblioteca e Letras (LIB_SCAN / LYRICS_LOAD) ---")
out.extend((scans[-5:] + lyrics[-5:]))
if slow_tracks:
    out.append("\n--- Ultimas 5 Faixas Lentas (TRACK_SLOW) ---")
    out.extend(slow_tracks[-5:])
if crash_p.is_file():
    c_lines = crash_p.read_text(encoding="utf-8", errors="replace").splitlines()[-12:]
    out.append("\n--- Ultimas 12 linhas do crash.log ---")
    out.extend(c_lines)

report = "\n".join(out)
Path("resumo_performance_curto.txt").write_text(report, encoding="utf-8")
print(report)
