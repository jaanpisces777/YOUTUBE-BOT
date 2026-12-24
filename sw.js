@app.route("/sw.js")
def sw():
    # No service worker in this app; return empty 204 to silence 404 spam.
    return "", 204
