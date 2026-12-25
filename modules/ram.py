def _read_meminfo():
    info = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                info[k.strip()] = int(v.strip().split()[0])
    except OSError:
        pass
    return info

def free_mb():
    info = _read_meminfo()
    kb = info.get("MemAvailable", info.get("MemFree", 0))
    return round(kb / 1024)

def total_mb():
    return round(_read_meminfo().get("MemTotal", 0) / 1024)

def stats():
    f, t = free_mb(), total_mb()
    return {"free_mb": f, "total_mb": t, "used_mb": max(0, t - f),
            "percent_used": round(100 * (t - f) / t, 1) if t else 0}
