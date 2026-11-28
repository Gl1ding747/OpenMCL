NAME = "OpenMinecraftLauncher"
VERSION = "1.0"

USER_AGENT = "{}/{}".format(NAME, VERSION)


def user_agent(suffix=""):
    extra = (suffix or "").strip()
    if not extra:
        return USER_AGENT
    return "{} {}".format(USER_AGENT, extra)


def headers(suffix="", extra=None):
    result = {"User-Agent": user_agent(suffix)}
    if extra:
        result.update(extra)
    return result