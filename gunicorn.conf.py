# Gunicorn lee este archivo solo (aunque Render arranque con "gunicorn server:app").
# Una búsqueda consulta 8 supermercados a la vez y puede tardar ~20 s:
# con 1 worker "sync" y 30 s de límite, una búsqueda lenta bloqueaba todo.
import os

bind = "0.0.0.0:" + os.environ.get("PORT", "10000")
workers = 1            # el plan gratis tiene 512 MB; 1 proceso alcanza
worker_class = "gthread"
threads = 8            # varias búsquedas a la vez
timeout = 60
graceful_timeout = 20
keepalive = 5
accesslog = "-"
