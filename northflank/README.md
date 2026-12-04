# classroom-mcp на Northflank

Файлы для деплоя `classroom-mcp` на Northflank (аналогично `zxsleebu/telegram-mcp`):

    Dockerfile.northflank       -> в корень репозитория
    northflank/requirements.txt
    northflank/http_server.py
    northflank/Caddyfile
    northflank/entrypoint.sh    (chmod +x)

Апстримный `classroom_mcp.py` не трогается, поэтому rebase на новые релизы проходит чисто.

Что делает образ: один контейнер, внутри `python northflank/http_server.py` (Streamable HTTP,
stateless, слушает `127.0.0.1:8765`) и Caddy на `0.0.0.0:8080`, который пускает наружу только
путь `/<MCP_URL_SECRET>/mcp` и `/healthz`.

Переменные окружения в Northflank:

    GOOGLE_OAUTH_CLIENT_ID      client_id из client_secret.json
    GOOGLE_OAUTH_CLIENT_SECRET  (secret) client_secret из client_secret.json
    GOOGLE_REFRESH_TOKEN        (secret) refresh_token из token.json (после `classroom-mcp login`)
    MCP_URL_SECRET              (secret) openssl rand -hex 24

URL коннектора: `https://<northflank-domain>/<MCP_URL_SECRET>/mcp`
Health check: `GET /healthz` на порту `8080`
