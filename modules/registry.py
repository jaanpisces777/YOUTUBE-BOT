import logging
log = logging.getLogger("registry")

_MODULES = {}

def register(name, handler):
    _MODULES[name] = handler
    log.info("registered module: %s", name)

def find(url):
    for name, h in _MODULES.items():
        try:
            if h["matches"](url):
                return name, h
        except Exception as e:
            log.warning("module %s matches() error: %s", name, e)
    return None, None

def names():
    return list(_MODULES.keys())

def all_modules():
    return dict(_MODULES)
