import shutil

BASE = "/srv/yy"

def free_mb(path=BASE):
    try:
        return round(shutil.disk_usage(path).free / (1024 * 1024))
    except OSError:
        return None

def total_mb(path=BASE):
    try:
        return round(shutil.disk_usage(path).total / (1024 * 1024))
    except OSError:
        return None

def stats(path=BASE):
    f, t = free_mb(path), total_mb(path)
    if f is None or t is None:
        return {"free_mb": None, "total_mb": None, "used_mb": None, "percent_used": None}
    return {"free_mb": f, "total_mb": t, "used_mb": t - f,
            "percent_used": round(100 * (t - f) / t, 1) if t else 0}
