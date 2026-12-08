# My Local MCP

Stack centralizada de servidores **MCP (Model Context Protocol)** rodando em **Docker Compose**, com um **Proxy Reverso Nginx** unificado por path (`http://localhost/<servico>/`) e autenticação por chave de API para acessos via rede local (LAN).

---

## 🚀 Início Rápido (3 passos)

**Pré-requisitos:** [Docker](https://docs.docker.com/get-docker/) com Docker Compose v2.

### 1. Clone o repositório e crie o `.env`
```bash
git clone https://github.com/pedroleon21/my-local-mcp.git
cd my-local-mcp
cp .env.example .env
```
*(No Windows PowerShell: `Copy-Item .env.example .env`)*

### 2. Configure o `.env`
Edite o arquivo `.env` e defina pelo menos a chave de acesso da rede (`MCP_API_KEY`):
```env
# Obrigatório (gere uma chave aleatória, ex: openssl rand -hex 32)
MCP_API_KEY=sua-chave-secreta-aqui

# Exposição na rede (padrão funciona em qualquer máquina: http://<SEU_IP>:8080)
LAN_BIND_IP=0.0.0.0
LAN_PORT=8080

# Opcional — apenas se for usar o MCP do Redmine
REDMINE_URL=https://seu-redmine.exemplo.com
REDMINE_API_KEY=sua-chave-api-redmine
REDMINE_VERIFY_SSL=true

# Opcional — nome padrão do desenvolvedor no Estimador de UST
UST_DEFAULT_DEV=Seu Nome Completo
```
> 💡 **Dica:** Para usar a porta `80` também na LAN (em vez da `8080`), coloque o IP específico da sua máquina em `LAN_BIND_IP` (ex.: `192.168.1.44`) e `LAN_PORT=80`.

### 3. Suba e valide
```bash
docker compose up -d --build
```
Teste se o proxy respondeu localmente:
```bash
curl http://localhost/
```

---

## 📦 Serviços Disponíveis

| Serviço | Localhost (sem chave) | Rede / LAN (com `MCP_API_KEY`) | Endpoint MCP |
| :--- | :--- | :--- | :--- |
| **Índice do Proxy** | `http://localhost/` | `http://<LAN_IP>:<LAN_PORT>/` | — |
| **Calculadora** | `http://localhost/calc/` | `http://<LAN_IP>:<LAN_PORT>/calc/` | `/calc/mcp` *(HTTP)* |
| **Time & Timezones** | `http://localhost/time/` | `http://<LAN_IP>:<LAN_PORT>/time/` | `/time/` *(HTTP)* ou `/time/sse` *(SSE)* |
| **Redmine (Somente Leitura)** | `http://localhost/redmine/` | `http://<LAN_IP>:<LAN_PORT>/redmine/` | `/redmine/mcp` *(HTTP)* ou `/redmine/sse` *(SSE)* |
| **Estimador & Histórico UST** | `http://localhost/ust/` | `http://<LAN_IP>:<LAN_PORT>/ust/` | `/ust/mcp` *(HTTP)* ou `/ust/sse` *(SSE)* |

- **Tools do Redmine (`GET` exclusivo):** `list_issues`, `get_issue`, `search_redmine`, `list_projects`, `get_project`, `list_project_members`, `list_time_entries`, `get_metadata`.
- **Tools do Estimador UST:** `list_catalog`, `calculate_estimate`, `save_estimate`, `update_estimate`, `get_estimate_history`, `get_tracking_summary`, `render_redmine_output`, `delete_estimate`, `export_database_json`, `import_database_json` *(banco JSON persistido em `data/ust/ust_database.json`)*.

---

## 🔌 Como Configurar no Cliente MCP

### Uso na própria máquina (`localhost`, sem chave)
```json
{
  "mcpServers": {
    "calculator": {
      "serverUrl": "http://localhost/calc/mcp"
    },
    "time": {
      "serverUrl": "http://localhost/time/mcp"
    },
    "redmine": {
      "serverUrl": "http://localhost/redmine/mcp"
    },
    "ust": {
      "serverUrl": "http://localhost/ust/mcp"
    }
  }
}
```

### Uso por outro dispositivo da rede (com `MCP_API_KEY`)
Envie a chave em `Authorization: Bearer <MCP_API_KEY>` ou `X-API-Key: <MCP_API_KEY>`:
```json
{
  "mcpServers": {
    "calculator": {
      "serverUrl": "http://192.168.1.44:8080/calc/mcp",
      "headers": {
        "Authorization": "Bearer SUA_MCP_API_KEY"
      }
    }
  }
}
```

---

## 🔒 Arquitetura e Segurança

- **Isolamento interno:** apenas o `mcp-proxy` expõe portas no host. Todos os containers MCP usam apenas `expose:` dentro da rede interna `mcp-network`.
- **Localhost vs Rede:**
  - `127.0.0.1:80` → acesso local livre (sem API key), bloqueado fisicamente para a rede.
  - `${LAN_BIND_IP}:${LAN_PORT}` → acesso pela rede protegido por `MCP_API_KEY` em **100% das rotas** (inclusive `/` e `/healthz`), retornando `401 Unauthorized` sem chave válida.
- **Roteamento por path:** não requer edição do arquivo `hosts` do sistema.
- **Firewall no Windows (se outro dispositivo da LAN não conectar):** abra o PowerShell como Administrador e libere a porta escolhida apenas na rede Privada:
  ```powershell
  New-NetFirewallRule -DisplayName "MCP Proxy LAN" -Direction Inbound -Protocol TCP -LocalPort 8080 -Profile Private -Action Allow
  ```

---

## 🧩 Como Adicionar um Novo MCP

1. Adicione o serviço no [docker-compose.yml](docker-compose.yml) usando apenas `expose:` na rede `mcp-network`.
2. Crie `nginx/locations/<servico>.conf`:
   ```nginx
   location = /<servico> {
       return 301 /<servico>/;
   }

   location /<servico>/ {
       proxy_pass http://mcp-<servico>:<porta>/;
       proxy_http_version 1.1;

       proxy_set_header Connection '';
       proxy_buffering off;
       proxy_cache off;
       chunked_transfer_encoding on;

       proxy_set_header Host $host;
       proxy_set_header X-Real-IP $remote_addr;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       proxy_set_header X-Forwarded-Proto $scheme;
       proxy_set_header X-Forwarded-Prefix /<servico>;

       proxy_read_timeout 86400s;
       proxy_send_timeout 86400s;
   }
   ```
3. Atualize o índice em [nginx/templates/default.conf.template](nginx/templates/default.conf.template) e recarregue:
   ```bash
   docker compose up -d --build
   docker compose up -d --force-recreate mcp-proxy
   ```

---

## 🛠️ Comandos Úteis

```bash
# Subir ou atualizar todos os serviços
docker compose up -d --build

# Aplicar mudanças em .env ou nginx/templates
docker compose up -d --force-recreate mcp-proxy

# Recarregar apenas rotas de nginx/locations/*.conf
docker compose exec mcp-proxy nginx -s reload

# Status e logs
docker compose ps
docker compose logs -f
```
