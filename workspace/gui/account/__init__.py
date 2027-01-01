"""This system's Dorna account (the system is the account; no sign-in). Other modules use:

    from gui.account import account
    account.logged_in()      # the system has its token (no network)
    account.status()         # {logged_in, system: {id, name}, usage: {percent}, ...}, cached
    account.system()         # {id, name}: the ID it is known by, the name its user gave it
    account.allowed_types()  # None = every component type, else a set

    from gui.account import login_required   # 401 until the system has its token
"""
from .client import account  # noqa: F401
from .handlers import login_required, routes  # noqa: F401
