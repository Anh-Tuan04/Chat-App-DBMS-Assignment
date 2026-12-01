from .extensions import socketio

def init_socketio(app):
    # SOCKET_DEBUG (from .env, stored in app.config by create_app): python-socketio's own
    # logger prints every received event, every emitted event with its target room
    # (e.g. user:5), room joins and disconnects. Payloads are not printed.
    socket_debug = bool(app.config.get("SOCKET_DEBUG"))
    socketio.init_app(app, async_mode="threading", logger=socket_debug)

    # Importing the modules runs their @socketio.on decorators.
    # Without these imports, the handlers never exist.
    from .events import connection, messages, conversation, notifications  # noqa: F401