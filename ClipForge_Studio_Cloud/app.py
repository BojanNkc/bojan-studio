def probe_duration(path):
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error",
             "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1",
             str(path)],
            stderr=subprocess.STDOUT,
            text=True
        )
        duration = float(out.strip())
        if duration > 0:
            return duration
    except Exception as e:
        print(f"FFprobe-Fehler: {e}")

    return 0
