#!/bin/bash
# Sobe a API e o Nginx; se qualquer um cair, o container encerra (o Dokploy reinicia).
uvicorn app:app --host 0.0.0.0 --port 8000 &
nginx -g 'daemon off;' &
wait -n
exit 1
