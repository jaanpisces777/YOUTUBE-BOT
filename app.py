from modules import servers, uptime, ram, disk, cookies

@app.route("/diagnostics")
def diagnostics():
    return {
        "server_running": servers.server_running(),
        "uptime": uptime.human(),
        "ram_free_mb": ram.free_mb(),
        "disk_free_mb": disk.free_mb(),
        "cookies_present": cookies.present(),
        "cookies_valid": cookies.valid(),
        "services": servers.all_services(),
    }

@app.route("/cookies/upload", methods=["POST"])
def upload_cookies():
    return cookies.save_upload(request.files.get("file"))
