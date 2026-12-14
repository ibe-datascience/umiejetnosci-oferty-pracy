"""Wejście WSGI (np. PythonAnywhere): ta sama aplikacja FastAPI za adapterem ASGI -> WSGI.

W pliku WSGI serwera wystarczy:
    import sys
    sys.path.insert(0, "/home/UZYTKOWNIK/pracownia-umiejetnosci")
    from wsgi import application
"""

from a2wsgi import ASGIMiddleware

from api.main import app

application = ASGIMiddleware(app)
